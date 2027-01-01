# core/api_views.py

import ipaddress
import logging
from django.conf import settings as django_settings
from django.db import models
from rest_framework import viewsets, status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.decorators import api_view, permission_classes, action
from drf_spectacular.utils import extend_schema
from .models import (
    UserAgent,
    StreamProfile,
    OutputProfile,
    CoreSettings,
    STREAM_SETTINGS_KEY,
    DVR_SETTINGS_KEY,
    NETWORK_ACCESS_KEY,
    PROXY_SETTINGS_KEY,
)
from .serializers import (
    UserAgentSerializer,
    StreamProfileSerializer,
    OutputProfileSerializer,
    CoreSettingsSerializer,
    ProxySettingsSerializer,
)

import socket
import threading
import requests
import os
import time
from django.core.cache import cache
from core.utils import dispatcharr_http_headers
from core.tasks import (
    rehash_streams,
    release_rehash_locks,
    try_acquire_rehash_locks,
)
from apps.m3u.utils import (
    UNUSABLE_M3U_HASH_KEY_MESSAGE,
    hash_key_fields,
    parse_m3u_hash_keys,
)
from apps.accounts.permissions import (
    Authenticated,
    IsAdmin,
    permissions_for_action,
)
from dispatcharr.utils import get_client_ip


logger = logging.getLogger(__name__)


class UserAgentViewSet(viewsets.ModelViewSet):
    """
    API endpoint that allows user agents to be viewed, created, edited, or deleted.
    """

    queryset = UserAgent.objects.all()
    serializer_class = UserAgentSerializer

    def get_permissions(self):
        return permissions_for_action(self)


class LockedProfileViewSet(viewsets.ModelViewSet):
    """ModelViewSet that refuses to delete a locked profile."""

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.locked:
            raise DRFValidationError("This profile is locked and cannot be deleted.")
        return super().destroy(request, *args, **kwargs)


class StreamProfileViewSet(LockedProfileViewSet):
    """
    API endpoint that allows stream profiles to be viewed, created, edited, or deleted.
    """

    queryset = StreamProfile.objects.all()
    serializer_class = StreamProfileSerializer

    def get_permissions(self):
        return permissions_for_action(self)


class OutputProfileViewSet(LockedProfileViewSet):
    """
    API endpoint that allows output profiles to be viewed, created, edited, or deleted.
    """

    queryset = OutputProfile.objects.all()
    serializer_class = OutputProfileSerializer

    def get_permissions(self):
        return permissions_for_action(self)


class CoreSettingsViewSet(viewsets.ModelViewSet):
    """
    API endpoint for editing core settings.
    This is treated as a singleton: only one instance should exist.
    """

    queryset = CoreSettings.objects.all()
    serializer_class = CoreSettingsSerializer

    def get_permissions(self):
        return permissions_for_action(self)

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        old_value = instance.value
        preacquired_locks = []
        lock_token = None
        pending_global_rehash_keys = None

        # Fail closed on a global M3U Hash Key change: acquire locks for every
        # account that would actually be rehashed (no per-account override)
        # before saving, active or inactive. Override accounts are ignored.
        if instance.key == STREAM_SETTINGS_KEY:
            new_value = request.data.get("value", {})
            if isinstance(new_value, dict) and isinstance(old_value, dict):
                old_hash = old_value.get("m3u_hash_key", "")
                new_hash = new_value.get("m3u_hash_key", "")
                # A new value the serializer will reject names no field here,
                # including a key that mixes a real field with an unknown one.
                # A corrupt stored value counts as empty, so repairing it
                # still queues a rehash.
                new_keys = []
                if isinstance(new_hash, str):
                    try:
                        new_keys = parse_m3u_hash_keys(new_hash, strict=True)
                    except ValueError:
                        new_keys = []
                old_fields = (
                    hash_key_fields(old_hash)
                    if isinstance(old_hash, str)
                    else frozenset()
                )
                # Stream.generate_hash_key sorts field names, so reordering
                # the same fields does not change hashes and must not gate
                # the save or queue a rehash.
                if new_keys and old_fields != frozenset(new_keys):
                    preacquired_locks, blocked, lock_token = try_acquire_rehash_locks(
                        account_id=None
                    )
                    if blocked:
                        return Response(
                            {
                                "detail": (
                                    "Cannot change the M3U Hash Key while one or more "
                                    "accounts that use the global default are "
                                    "refreshing. Wait for those refreshes to finish, "
                                    "then try again."
                                ),
                                "m3u_hash_key": [
                                    "One or more M3U accounts are currently "
                                    "refreshing. Try again later."
                                ],
                                "blocked_accounts": blocked,
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    pending_global_rehash_keys = new_keys

        try:
            response = super().update(request, *args, **kwargs)

            if pending_global_rehash_keys is not None:
                lock_ids = list(preacquired_locks)
                rehash_streams.delay(
                    pending_global_rehash_keys,
                    locks_preacquired=True,
                    preacquired_lock_ids=lock_ids,
                    preacquired_lock_token=lock_token,
                )
                preacquired_locks = []

            # If DVR settings changed and pre/post offsets are different, reschedule upcoming recordings
            if instance.key == DVR_SETTINGS_KEY:
                new_value = request.data.get("value", {})
                if isinstance(new_value, dict) and isinstance(old_value, dict):
                    old_pre = old_value.get("pre_offset_minutes")
                    new_pre = new_value.get("pre_offset_minutes")
                    old_post = old_value.get("post_offset_minutes")
                    new_post = new_value.get("post_offset_minutes")
                    if old_pre != new_pre or old_post != new_post:
                        try:
                            # Prefer async task if Celery is available
                            from apps.channels.tasks import reschedule_upcoming_recordings_for_offset_change
                            reschedule_upcoming_recordings_for_offset_change.delay()
                        except Exception:
                            # Fallback to synchronous implementation
                            from apps.channels.tasks import reschedule_upcoming_recordings_for_offset_change_impl
                            reschedule_upcoming_recordings_for_offset_change_impl()

            return response
        finally:
            release_rehash_locks(preacquired_locks, lock_token)

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        # If creating DVR settings with offset values, reschedule upcoming recordings
        try:
            key = request.data.get("key")
            if key == DVR_SETTINGS_KEY:
                value = request.data.get("value", {})
                if isinstance(value, dict) and ("pre_offset_minutes" in value or "post_offset_minutes" in value):
                    try:
                        from apps.channels.tasks import reschedule_upcoming_recordings_for_offset_change
                        reschedule_upcoming_recordings_for_offset_change.delay()
                    except Exception:
                        from apps.channels.tasks import reschedule_upcoming_recordings_for_offset_change_impl
                        reschedule_upcoming_recordings_for_offset_change_impl()
        except Exception:
            pass
        return response
    @action(
        detail=False,
        methods=["post"],
        url_path="check",
        permission_classes=[IsAdmin],
    )
    def check(self, request, *args, **kwargs):
        data = request.data

        if data.get("key") == NETWORK_ACCESS_KEY:
            client_ip = ipaddress.ip_address(get_client_ip(request))

            in_network = {}
            invalid = []

            value = data.get("value", {})
            for key, val in value.items():
                in_network[key] = []
                cidrs = val.split(",")
                for cidr in cidrs:
                    try:
                        network = ipaddress.ip_network(cidr)

                        if client_ip in network:
                            in_network[key] = []
                            break

                        in_network[key].append(cidr)
                    except:
                        invalid.append(cidr)

            if len(invalid) > 0:
                return Response(
                    {
                        "error": True,
                        "message": "Invalid CIDR(s)",
                        "data": invalid,
                    },
                    status=status.HTTP_200_OK,
                )

            response_data = {
                **in_network,
                "client_ip": str(client_ip)
            }
            return Response(response_data, status=status.HTTP_200_OK)

        return Response({}, status=status.HTTP_200_OK)

class ProxySettingsViewSet(viewsets.ViewSet):
    """
    API endpoint for proxy settings stored as JSON in CoreSettings.
    """
    serializer_class = ProxySettingsSerializer

    def get_permissions(self):
        return permissions_for_action(self)

    def _get_or_create_settings(self):
        """Get or create the proxy settings CoreSettings entry"""
        try:
            settings_obj = CoreSettings.objects.get(key=PROXY_SETTINGS_KEY)
            settings_data = settings_obj.value
        except CoreSettings.DoesNotExist:
            # Create default settings
            settings_data = {
                "buffering_timeout": 15,
                "buffering_speed": 1.0,
                "advanced_stream_analysis": True,
                "redis_chunk_ttl": 60,
                "channel_shutdown_delay": 0,
                "channel_init_grace_period": 60,
                "channel_client_wait_period": 5,
                "new_client_behind_seconds": 6,
                "init_min_buffer_seconds": 2,
                "init_buffer_max_wait_seconds": 3,
                "stream_startup_timeout": 8,
                "connection_timeout": 10,
                "validate_redirect_urls": True,
                "max_retries": 3,
                "stream_retry_timeout": 3,
            }
            settings_obj, created = CoreSettings.objects.get_or_create(
                key=PROXY_SETTINGS_KEY,
                defaults={
                    "name": "Proxy Settings",
                    "value": settings_data
                }
            )
        return settings_obj, settings_data

    def list(self, request):
        """Return proxy settings"""
        settings_obj, settings_data = self._get_or_create_settings()
        return Response(CoreSettings.with_proxy_setting_defaults(settings_data))

    def retrieve(self, request, pk=None):
        """Return proxy settings regardless of ID"""
        settings_obj, settings_data = self._get_or_create_settings()
        return Response(CoreSettings.with_proxy_setting_defaults(settings_data))

    def update(self, request, pk=None):
        """Update proxy settings"""
        settings_obj, current_data = self._get_or_create_settings()

        serializer = ProxySettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Update the JSON data - store as dict directly
        settings_obj.value = serializer.validated_data
        settings_obj.save()

        return Response(serializer.validated_data)

    def partial_update(self, request, pk=None):
        """Partially update proxy settings"""
        settings_obj, current_data = self._get_or_create_settings()

        # Merge current data with new data
        updated_data = {**current_data, **request.data}

        serializer = ProxySettingsSerializer(data=updated_data)
        serializer.is_valid(raise_exception=True)

        # Update the JSON data - store as dict directly
        settings_obj.value = serializer.validated_data
        settings_obj.save()

        return Response(serializer.validated_data)

    @action(
        detail=False,
        methods=['get', 'patch'],
        permission_classes=[IsAdmin],
    )
    def settings(self, request):
        """Get or update the proxy settings."""
        if request.method == 'GET':
            return self.list(request)
        elif request.method == 'PATCH':
            return self.partial_update(request)



_IP_CACHE_KEY = "dispatcharr:ip_lookup_result"
_IP_CACHE_TTL = 3600  # 1 hour
_IP_LOCK_KEY = "dispatcharr:ip_lookup_lock"
_IP_VERIFY_INTERVAL = 60  # re-verify the public IP at most once per minute


def _lookup_ip_geo(public_ip, headers):
    """Resolve country_code, country_name, and city for public_ip with fallbacks."""
    try:
        r = requests.get(
            f"https://ipapi.co/{public_ip}/json/",
            headers=headers,
            timeout=5,
        )
        if r.status_code == requests.codes.ok:
            geo = r.json()
            if geo.get("country_code"):
                return geo.get("country_code"), geo.get("country_name"), geo.get("city")
    except Exception as e:
        logger.warning(f"ipapi.co geo lookup failed: {e}")

    try:
        r = requests.get(
            "http://ip-api.com/json/",
            headers=headers,
            timeout=5,
        )
        if r.status_code == requests.codes.ok:
            geo = r.json()
            if geo.get("countryCode"):
                return geo.get("countryCode"), geo.get("country"), geo.get("city")
    except Exception as e:
        logger.warning(f"ip-api.com geo lookup failed: {e}")

    try:
        params = {"ip": public_ip}
        api_key = os.environ.get("IP2LOCATION_API_KEY", "").strip()
        if api_key:
            params["key"] = api_key
        r = requests.get(
            "https://api.ip2location.io/",
            params=params,
            headers=headers,
            timeout=5,
        )
        if r.status_code == requests.codes.ok:
            geo = r.json()
            if geo.get("country_code"):
                return geo.get("country_code"), geo.get("country_name"), geo.get("city_name")
    except Exception as e:
        logger.error(f"Error during geo lookup: {e}")

    return None, None, None


def _perform_ip_lookup():
    """Run IP and geolocation lookups in a background thread and cache the result."""
    public_ip = None
    local_ip = None
    country_code = None
    country_name = None
    city = None

    ip_headers = dispatcharr_http_headers(content_type=None)

    try:
        r = requests.get(
            "https://api64.ipify.org?format=json",
            headers=ip_headers,
            timeout=5,
        )
        r.raise_for_status()
        public_ip = r.json().get("ip")
    except requests.RequestException:
        pass

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("203.0.113.1", 80))
            local_ip = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        pass

    try:
        ipaddress.ip_address(public_ip)
    except (ValueError, TypeError):
        public_ip = None

    if public_ip:
        country_code, country_name, city = _lookup_ip_geo(public_ip, ip_headers)

    result = {
        "public_ip": public_ip,
        "local_ip": local_ip,
        "country_code": country_code,
        "country_name": country_name,
        "city": city,
    }
    # On a failed re-check, keep the last known IP and only bump verified_at
    # so retries stay rate-limited. Store and push on success, or on the first
    # lookup (including a negative result, so the frontend skeleton resolves).
    # verified_at stays cache-only and is omitted from websocket payloads.
    cached = cache.get(_IP_CACHE_KEY)
    should_store = public_ip is not None or cached is None
    payload = result if should_store else cached
    cache.set(_IP_CACHE_KEY, {**payload, "verified_at": time.time()}, _IP_CACHE_TTL)
    cache.delete(_IP_LOCK_KEY)

    if should_store:
        from core.utils import send_websocket_update
        send_websocket_update("updates", "update", {"type": "ip_lookup_complete", **result})


@extend_schema(
    description="Endpoint for environment details",
)
@api_view(["GET"])
@permission_classes([Authenticated])
def environment(request):
    from dispatcharr.safe_mode import safe_mode_status
    public_ip = None
    local_ip = None
    country_code = None
    country_name = None
    city = None
    ip_lookup_pending = False

    ip_lookup_env_disabled = not getattr(django_settings, "ENABLE_IP_LOOKUP", True)
    ip_lookup_db_enabled = CoreSettings.get_system_settings().get("enable_ip_lookup", True)
    ip_lookup_enabled = not ip_lookup_env_disabled and ip_lookup_db_enabled

    if ip_lookup_enabled:
        cached = cache.get(_IP_CACHE_KEY)
        if cached is not None:
            public_ip = cached.get("public_ip")
            local_ip = cached.get("local_ip")
            country_code = cached.get("country_code")
            country_name = cached.get("country_name")
            city = cached.get("city")
            # Serve cache immediately; re-check in the background when stale
            # (missing verified_at counts as stale). Websocket push updates clients.
            stale = time.time() - cached.get("verified_at", 0) > _IP_VERIFY_INTERVAL
            if stale and cache.add(_IP_LOCK_KEY, True, 30):
                threading.Thread(target=_perform_ip_lookup, daemon=True).start()
        else:
            if cache.add(_IP_LOCK_KEY, True, 30):
                threading.Thread(target=_perform_ip_lookup, daemon=True).start()
            ip_lookup_pending = True

    # Get environment mode and TLS status from settings
    postgres_ssl = getattr(django_settings, "POSTGRES_SSL", False)

    return Response(
        {
            "authenticated": True,
            "public_ip": public_ip,
            "local_ip": local_ip,
            "country_code": country_code,
            "country_name": country_name,
            "city": city,
            "ip_lookup_enabled": ip_lookup_enabled,
            "ip_lookup_env_disabled": ip_lookup_env_disabled,
            "ip_lookup_pending": ip_lookup_pending,
            "env_mode": os.getenv("DISPATCHARR_ENV", "aio"),
            **safe_mode_status(),
            "redis_tls": getattr(
                django_settings,
                "REDIS_TLS_STATUS",
                {"enabled": False, "verify": False, "mtls": False},
            ),
            "postgres_tls": {
                "enabled": postgres_ssl,
                "ssl_mode": getattr(django_settings, "POSTGRES_SSL_MODE", "verify-full") if postgres_ssl else None,
                "mtls": bool(getattr(django_settings, "POSTGRES_SSL_CERT", "") and getattr(django_settings, "POSTGRES_SSL_KEY", "")),
            },
        }
    )


@extend_schema(
    description="Get application version information",
)
@api_view(["GET"])
@permission_classes([AllowAny])
def version(request):
    # Import version information
    from version import __version__, __timestamp__

    return Response(
        {
            "version": __version__,
            "timestamp": __timestamp__,
        }
    )


@extend_schema(
    description="Trigger rehashing of all streams",
)
@api_view(["POST"])
@permission_classes([IsAdmin])
def rehash_streams_endpoint(request):
    """Trigger the rehash streams task"""
    preacquired_locks = []
    lock_token = None
    try:
        # Get the current hash keys from settings
        hash_keys = parse_m3u_hash_keys(CoreSettings.get_m3u_hash_key())
        if not hash_keys:
            return Response(
                {
                    "success": False,
                    "message": UNUSABLE_M3U_HASH_KEY_MESSAGE,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        preacquired_locks, blocked, lock_token = try_acquire_rehash_locks(account_id=None)
        if blocked:
            return Response(
                {
                    "success": False,
                    "message": (
                        "Stream rehash blocked: one or more M3U accounts that use "
                        "the global hash key are currently refreshing. Try again "
                        "after those refreshes finish."
                    ),
                    "blocked_accounts": blocked,
                },
                status=status.HTTP_409_CONFLICT,
            )

        lock_ids = list(preacquired_locks)
        task = rehash_streams.delay(
            hash_keys,
            locks_preacquired=True,
            preacquired_lock_ids=lock_ids,
            preacquired_lock_token=lock_token,
        )
        preacquired_locks = []

        return Response({
            "success": True,
            "message": "Stream rehashing task has been queued",
            "task_id": task.id
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Error triggering rehash streams: {e}")
        return Response({
            "success": False,
            "message": f"Error triggering rehash: {str(e)}"
        }, status=status.HTTP_400_BAD_REQUEST)
    finally:
        release_rehash_locks(preacquired_locks, lock_token)


# ─────────────────────────────
# Timezone List API
# ─────────────────────────────
class TimezoneListView(APIView):
    """
    API endpoint that returns all available timezones supported by pytz.
    Returns a list of timezone names grouped by region for easy selection.
    This is a general utility endpoint that can be used throughout the application.
    """

    def get_permissions(self):
        return [Authenticated()]

    @extend_schema(
        description="Get list of all supported timezones",
    )
    def get(self, request):
        import pytz

        # Get all common timezones (excludes deprecated ones)
        all_timezones = sorted(pytz.common_timezones)

        # Group by region for better UX
        grouped = {}
        for tz in all_timezones:
            if '/' in tz:
                region = tz.split('/')[0]
                if region not in grouped:
                    grouped[region] = []
                grouped[region].append(tz)
            else:
                # Handle special zones like UTC, GMT, etc.
                if 'Other' not in grouped:
                    grouped['Other'] = []
                grouped['Other'].append(tz)

        return Response({
            'timezones': all_timezones,
            'grouped': grouped,
            'count': len(all_timezones)
        })


# ─────────────────────────────
# System Events API
# ─────────────────────────────
@api_view(['GET'])
@permission_classes([IsAdmin])
def get_system_events(request):
    """
    Get recent system events (channel start/stop, buffering, client connections, etc.)

    Query Parameters:
        limit: Number of events to return per page (default: 100, max: 1000)
        offset: Number of events to skip (for pagination, default: 0)
        event_type: Filter by specific event type (optional)
    """
    from core.models import SystemEvent

    try:
        # Get pagination params
        limit = min(int(request.GET.get('limit', 100)), 1000)
        offset = int(request.GET.get('offset', 0))

        # Newest first. id breaks ties when timestamps match.
        events = SystemEvent.objects.order_by('-timestamp', '-id')

        # Filter by event_type if provided
        event_type = request.GET.get('event_type')
        if event_type:
            events = events.filter(event_type=event_type)

        # Get total count before applying pagination
        total_count = events.count()

        # Apply offset and limit for pagination
        events = events[offset:offset + limit]

        # Serialize the data
        events_data = [{
            'id': event.id,
            'event_type': event.event_type,
            'event_type_display': event.get_event_type_display(),
            'timestamp': event.timestamp.isoformat(),
            'channel_id': str(event.channel_id) if event.channel_id else None,
            'channel_name': event.channel_name,
            'details': event.details
        } for event in events]

        return Response({
            'events': events_data,
            'count': len(events_data),
            'total': total_count,
            'offset': offset,
            'limit': limit
        })

    except Exception as e:
        logger.error(f"Error fetching system events: {e}")
        return Response({
            'error': 'Failed to fetch system events'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────
# System Notifications API
# ─────────────────────────────
from .models import SystemNotification, NotificationDismissal
from .serializers import SystemNotificationSerializer, NotificationDismissalSerializer
from django.utils import timezone as dj_timezone


class SystemNotificationViewSet(viewsets.ModelViewSet):
    """
    API endpoint for system notifications.
    Users can view active notifications and dismiss them.
    Admins can create and manage notifications.
    """
    serializer_class = SystemNotificationSerializer

    def get_permissions(self):
        # Every signed-in user can read and dismiss their own notifications.
        # Anything not listed here (create, update, partial_update, destroy,
        # and any action added later) is admin only.
        if self.action in (
            "list",
            "retrieve",
            "dismiss",
            "dismiss_all",
            "unread_count",
        ):
            return [IsAuthenticated()]
        return [IsAdmin()]

    def get_queryset(self):
        """
        Return notifications based on user permissions.
        Filter out expired and dismissed notifications for regular users.
        Evaluate conditions for developer notifications.
        """
        from core.developer_notifications import evaluate_conditions
        from django.core.cache import cache

        user = self.request.user
        now = dj_timezone.now()

        queryset = SystemNotification.objects.filter(is_active=True)

        # Filter out expired notifications
        queryset = queryset.filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now)
        )

        # Filter admin-only notifications for non-admins
        if getattr(user, 'user_level', 0) < 10:
            queryset = queryset.filter(admin_only=False)

        # For developer notifications, evaluate conditions
        # Cache the evaluation per notification to avoid repeated condition checks
        notifications_to_exclude = []
        developer_notifications = queryset.filter(source=SystemNotification.Source.DEVELOPER)

        for notification in developer_notifications:
            action_data = notification.action_data or {}
            conditions = action_data.get('condition', [])

            if not conditions:
                continue

            # Cache key based on notification ID and current settings
            # Cache for 5 minutes to balance freshness with performance
            cache_key = f'dev_notif_condition_{notification.id}_{user.id}'
            should_show = cache.get(cache_key)

            if should_show is None:
                should_show = evaluate_conditions(conditions, user)
                cache.set(cache_key, should_show, timeout=300)  # 5 minutes

            if not should_show:
                notifications_to_exclude.append(notification.id)

        if notifications_to_exclude:
            queryset = queryset.exclude(id__in=notifications_to_exclude)

        return queryset

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['request'] = self.request
        return context

    def list(self, request):
        """
        List all active notifications for the current user.
        Optionally filter by dismissed status.
        """
        queryset = self.get_queryset()

        # Optional: filter out already dismissed notifications
        include_dismissed = request.query_params.get('include_dismissed', 'false').lower() == 'true'
        if not include_dismissed:
            dismissed_ids = NotificationDismissal.objects.filter(
                user=request.user
            ).values_list('notification_id', flat=True)
            queryset = queryset.exclude(id__in=dismissed_ids)

        serializer = self.get_serializer(queryset, many=True)
        return Response({
            'notifications': serializer.data,
            'count': len(serializer.data),
            'unread_count': queryset.count()
        })

    @action(detail=True, methods=['post'], url_path='dismiss')
    def dismiss(self, request, pk=None):
        """Dismiss a notification for the current user."""
        notification = self.get_object()
        action_taken = request.data.get('action_taken', None)

        dismissal, created = NotificationDismissal.objects.get_or_create(
            user=request.user,
            notification=notification,
            defaults={'action_taken': action_taken}
        )

        if not created and action_taken:
            dismissal.action_taken = action_taken
            dismissal.save()

        if notification.source == SystemNotification.Source.PLUGIN_MANIFEST:
            from apps.plugins.manifest_messages import dismiss_message
            dismiss_message(request.user, notification.action_data.get("manifest_message_id"))

        return Response({
            'success': True,
            'message': 'Notification dismissed',
            'notification_key': notification.notification_key
        })

    @action(detail=False, methods=['post'], url_path='dismiss-all')
    def dismiss_all(self, request):
        """Dismiss all notifications for the current user."""
        notifications = self.get_queryset()

        # Get notifications not yet dismissed
        dismissed_ids = NotificationDismissal.objects.filter(
            user=request.user
        ).values_list('notification_id', flat=True)
        to_dismiss = notifications.exclude(id__in=dismissed_ids)

        # Create dismissals for all
        dismissals = [
            NotificationDismissal(user=request.user, notification=n)
            for n in to_dismiss
        ]
        NotificationDismissal.objects.bulk_create(dismissals, ignore_conflicts=True)
        for notification in to_dismiss.filter(source=SystemNotification.Source.PLUGIN_MANIFEST):
            from apps.plugins.manifest_messages import dismiss_message
            dismiss_message(request.user, notification.action_data.get("manifest_message_id"))

        return Response({
            'success': True,
            'dismissed_count': len(dismissals)
        })

    @action(detail=False, methods=['get'], url_path='count')
    def unread_count(self, request):
        """Get count of unread notifications."""
        queryset = self.get_queryset()
        dismissed_ids = NotificationDismissal.objects.filter(
            user=request.user
        ).values_list('notification_id', flat=True)
        unread_count = queryset.exclude(id__in=dismissed_ids).count()

        return Response({
            'unread_count': unread_count
        })

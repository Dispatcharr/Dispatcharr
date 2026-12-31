# core/serializers.py
import ipaddress

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from dispatcharr.utils import validate_proxy_auth_header
from apps.m3u.utils import UNUSABLE_M3U_HASH_KEY_MESSAGE, parse_m3u_hash_keys
from .models import (
    CoreSettings,
    UserAgent,
    StreamProfile,
    OutputProfile,
    DVR_SETTINGS_KEY,
    EPG_DAYS_LIMIT,
    EPG_HISTORY_MAX_DAYS_DEFAULT,
    EPG_HISTORY_MIN_DAYS_DEFAULT,
    EPG_SETTINGS_KEY,
    HDHR_TUNER_COUNT_MAX,
    NETWORK_ACCESS_KEY,
    PROXY_SETTINGS_KEY,
    STREAM_SETTINGS_KEY,
    SYSTEM_SETTINGS_KEY,
    REVERSE_PROXY_AUTH_KEY,
)
from .utils import clamp_int

from dispatcharr.log_collector import (
    DEFAULT_LOG_KEEP,
    DEFAULT_LOG_MB,
    MAX_LOG_KEEP,
    MAX_LOG_MB,
)


class UserAgentSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserAgent
        fields = [
            "id",
            "name",
            "user_agent",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        ]


def _update_profile(serializer, instance, validated_data):
    """Save a profile and turn a locked-profile rejection into a 400."""
    try:
        return serializers.ModelSerializer.update(serializer, instance, validated_data)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(exc.messages)


class StreamProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = StreamProfile
        fields = [
            "id",
            "name",
            "command",
            "parameters",
            "is_active",
            "user_agent",
            "locked",
        ]
        read_only_fields = ["locked"]

    def update(self, instance, validated_data):
        return _update_profile(self, instance, validated_data)


class OutputProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = OutputProfile
        fields = ["id", "name", "command", "parameters", "is_active", "locked"]
        read_only_fields = ["locked"]

    def update(self, instance, validated_data):
        return _update_profile(self, instance, validated_data)


def _clamp_epg_history_fields(value):
    """Clamp guide-history day fields in place.

    The reader also clamps, so a bad stored value cannot change behavior. Doing
    it on write keeps the saved row equal to what the settings page will show.
    """
    if not isinstance(value, dict):
        return
    if "epg_history_max_days" in value:
        value["epg_history_max_days"] = clamp_int(
            value["epg_history_max_days"],
            EPG_HISTORY_MAX_DAYS_DEFAULT,
            0,
            EPG_DAYS_LIMIT,
        )
    if "epg_history_min_days" in value:
        max_days = clamp_int(
            value.get("epg_history_max_days"),
            EPG_HISTORY_MAX_DAYS_DEFAULT,
            0,
            EPG_DAYS_LIMIT,
        )
        value["epg_history_min_days"] = min(
            clamp_int(
                value["epg_history_min_days"],
                EPG_HISTORY_MIN_DAYS_DEFAULT,
                0,
                EPG_DAYS_LIMIT,
            ),
            max_days,
        )
    if "epg_default_prev_days" in value:
        max_days = clamp_int(
            value.get("epg_history_max_days"),
            EPG_HISTORY_MAX_DAYS_DEFAULT,
            0,
            EPG_DAYS_LIMIT,
        )
        value["epg_default_prev_days"] = clamp_int(
            value["epg_default_prev_days"], 0, 0, max_days
        )
    if "epg_default_days" in value:
        value["epg_default_days"] = clamp_int(
            value["epg_default_days"], 0, 0, EPG_DAYS_LIMIT
        )


def _clamp_stream_settings_fields(value):
    """Clamp stream settings numeric fields on write (in-place)."""
    if not isinstance(value, dict) or "hdhr_tuner_count" not in value:
        return
    raw = value["hdhr_tuner_count"]
    if raw is None or isinstance(raw, bool):
        value["hdhr_tuner_count"] = 0
    else:
        value["hdhr_tuner_count"] = clamp_int(raw, 0, 0, HDHR_TUNER_COUNT_MAX)


class CoreSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = CoreSettings
        fields = "__all__"

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.key == PROXY_SETTINGS_KEY:
            data["value"] = CoreSettings.with_proxy_setting_defaults(data.get("value"))
        return data

    def validate(self, attrs):
        key = attrs.get("key")
        if key is None and self.instance is not None:
            key = self.instance.key
        if key == PROXY_SETTINGS_KEY and isinstance(attrs.get("value"), dict):
            proxy_serializer = ProxySettingsSerializer(data=attrs["value"])
            if not proxy_serializer.is_valid():
                raise serializers.ValidationError({"value": proxy_serializer.errors})
            attrs["value"] = proxy_serializer.validated_data
        # The group is saved as one object, so a create, or any write of
        # ``value``, must carry a usable hash key with only known fields.
        if key == STREAM_SETTINGS_KEY and (self.instance is None or "value" in attrs):
            value = attrs.get("value")
            raw = value.get("m3u_hash_key") if isinstance(value, dict) else None
            keys = []
            message = UNUSABLE_M3U_HASH_KEY_MESSAGE
            if isinstance(raw, str):
                try:
                    keys = parse_m3u_hash_keys(raw, strict=True)
                except ValueError as exc:
                    message = str(exc)
            if not keys:
                raise serializers.ValidationError(
                    {"value": {"m3u_hash_key": [message]}}
                )
            attrs["value"] = {**value, "m3u_hash_key": ",".join(keys)}
        return attrs

    def create(self, validated_data):
        if validated_data.get("key") == EPG_SETTINGS_KEY:
            _clamp_epg_history_fields(validated_data.get("value"))
        if validated_data.get("key") == STREAM_SETTINGS_KEY:
            _clamp_stream_settings_fields(validated_data.get("value"))
        return super().create(validated_data)

    def update(self, instance, validated_data):
        if instance.key == NETWORK_ACCESS_KEY:
            errors = False
            invalid = {}
            value = validated_data.get("value")
            for key, val in value.items():
                cidrs = val.split(",")
                for cidr in cidrs:
                    try:
                        ipaddress.ip_network(cidr)
                    except:
                        errors = True
                        if key not in invalid:
                            invalid[key] = []
                        invalid[key].append(cidr)

            if errors:
                # Perform CIDR validation
                raise serializers.ValidationError(
                    {
                        "message": "Invalid CIDRs",
                        "value": invalid,
                    }
                )

        # The UI constrains these; the raw API is the gap, and a bad payload wedges the log collector.
        if instance.key == SYSTEM_SETTINGS_KEY:
            value = validated_data.get("value")
            if isinstance(value, dict):
                if "log_max_mb" in value:
                    value["log_max_mb"] = clamp_int(
                        value["log_max_mb"], DEFAULT_LOG_MB, 1, MAX_LOG_MB
                    )
                if "log_keep" in value:
                    value["log_keep"] = clamp_int(
                        value["log_keep"], DEFAULT_LOG_KEEP, 2, MAX_LOG_KEEP
                    )
                if "log_persist" in value:
                    value["log_persist"] = value["log_persist"] is not False
                if "log_redact" in value:
                    value["log_redact"] = value["log_redact"] is not False

        if instance.key == EPG_SETTINGS_KEY:
            _clamp_epg_history_fields(validated_data.get("value"))

        if instance.key == STREAM_SETTINGS_KEY:
            _clamp_stream_settings_fields(validated_data.get("value"))

        if instance.key == REVERSE_PROXY_AUTH_KEY:
            value = validated_data.get("value") or {}
            header = (value.get("header") or "").strip()
            if value.get("enabled") and not header:
                raise serializers.ValidationError(
                    {"message": "A header name is required to enable reverse proxy auth."}
                )
            if header and not validate_proxy_auth_header(header):
                raise serializers.ValidationError(
                    {
                        "message": (
                            "Invalid header name. Use letters, digits and dashes "
                            "only (for example X-Forwarded-User)."
                        ),
                        "value": header,
                    }
                )
            value["header"] = header
            value["enabled"] = bool(value.get("enabled"))

        # Sanitize series_rules when DVR settings are saved through the
        # generic settings API (e.g. Settings page round-trip) to prevent
        # corrupted non-dict entries from persisting.
        if instance.key == DVR_SETTINGS_KEY:
            value = validated_data.get("value")
            if isinstance(value, dict) and "series_rules" in value:
                rules = value["series_rules"]
                value["series_rules"] = (
                    [r for r in rules if isinstance(r, dict)]
                    if isinstance(rules, list)
                    else []
                )

        result = super().update(instance, validated_data)

        # Note: Cache invalidation and notification sync is handled by post_save signal
        # in core/signals.py to ensure it happens even if settings are updated elsewhere

        return result

class ProxySettingsSerializer(serializers.Serializer):
    """Serializer for proxy settings stored as JSON in CoreSettings"""
    buffering_timeout = serializers.IntegerField(min_value=0, max_value=300)
    buffering_speed = serializers.FloatField(min_value=0.1, max_value=10.0)
    advanced_stream_analysis = serializers.BooleanField(required=False, default=True)
    redis_chunk_ttl = serializers.IntegerField(min_value=10, max_value=3600)
    channel_shutdown_delay = serializers.IntegerField(min_value=0, max_value=300)
    channel_init_grace_period = serializers.IntegerField(min_value=0, max_value=300)
    channel_client_wait_period = serializers.IntegerField(min_value=0, max_value=300, required=False, default=6)
    new_client_behind_seconds = serializers.IntegerField(min_value=0, max_value=120, required=False, default=6)
    init_min_buffer_seconds = serializers.IntegerField(min_value=0, max_value=120, required=False, default=2)
    init_buffer_max_wait_seconds = serializers.IntegerField(min_value=0, max_value=120, required=False, default=3)
    stream_startup_timeout = serializers.IntegerField(min_value=1, max_value=120, required=False, default=8)
    connection_timeout = serializers.IntegerField(min_value=1, max_value=120, required=False, default=10)
    validate_redirect_urls = serializers.BooleanField(required=False, default=True)
    max_retries = serializers.IntegerField(min_value=1, max_value=10, required=False, default=3)
    stream_retry_timeout = serializers.IntegerField(min_value=0, max_value=30, required=False, default=3)

    def validate_buffering_timeout(self, value):
        if value < 0 or value > 300:
            raise serializers.ValidationError("Buffering timeout must be between 0 and 300 seconds")
        return value

    def validate_buffering_speed(self, value):
        if value < 0.1 or value > 10.0:
            raise serializers.ValidationError("Buffering speed must be between 0.1 and 10.0")
        return value

    def validate_redis_chunk_ttl(self, value):
        if value < 10 or value > 3600:
            raise serializers.ValidationError("Redis chunk TTL must be between 10 and 3600 seconds")
        return value

    def validate_channel_shutdown_delay(self, value):
        if value < 0 or value > 300:
            raise serializers.ValidationError("Channel shutdown delay must be between 0 and 300 seconds")
        return value

    def validate_channel_init_grace_period(self, value):
        if value < 0 or value > 300:
            raise serializers.ValidationError(
                "Channel initialization timeout must be between 0 and 300 seconds"
            )
        return value

    def validate_channel_client_wait_period(self, value):
        if value < 0 or value > 300:
            raise serializers.ValidationError(
                "Client connect grace period must be between 0 and 300 seconds"
            )
        return value

    def validate_new_client_behind_seconds(self, value):
        if value < 0 or value > 120:
            raise serializers.ValidationError("New client buffer must be between 0 and 120 seconds")
        return value

    def validate_stream_startup_timeout(self, value):
        if value < 1 or value > 120:
            raise serializers.ValidationError(
                "Stream startup timeout must be between 1 and 120 seconds"
            )
        return value

    def validate_connection_timeout(self, value):
        if value < 1 or value > 120:
            raise serializers.ValidationError(
                "Stream idle timeout must be between 1 and 120 seconds"
            )
        return value

    def validate_max_retries(self, value):
        if value < 1 or value > 10:
            raise serializers.ValidationError("Max retries must be between 1 and 10")
        return value

    def validate_stream_retry_timeout(self, value):
        if value < 0 or value > 30:
            raise serializers.ValidationError("Stream retry timeout must be between 0 and 30 seconds")
        return value


class SystemNotificationSerializer(serializers.ModelSerializer):
    """Serializer for system notifications."""
    is_dismissed = serializers.SerializerMethodField()

    class Meta:
        from .models import SystemNotification
        model = SystemNotification
        fields = [
            'id',
            'notification_key',
            'notification_type',
            'priority',
            'title',
            'message',
            'action_data',
            'is_active',
            'admin_only',
            'expires_at',
            'created_at',
            'is_dismissed',
            'source',
        ]
        read_only_fields = ['created_at']

    def get_is_dismissed(self, obj):
        """Check if the current user has dismissed this notification."""
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            return obj.dismissals.filter(user=request.user).exists()
        return False


class NotificationDismissalSerializer(serializers.ModelSerializer):
    """Serializer for notification dismissals."""

    class Meta:
        from .models import NotificationDismissal
        model = NotificationDismissal
        fields = ['id', 'notification', 'dismissed_at', 'action_taken']
        read_only_fields = ['dismissed_at']

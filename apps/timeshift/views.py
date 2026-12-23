"""Catch-up (timeshift) proxy with multi-provider failover."""

import json
import logging
import secrets
import threading
import time
from collections import namedtuple
from urllib.parse import urlencode

import requests
from django.core.cache import cache
from django.db import close_old_connections
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotFound,
    HttpResponseRedirect,
    JsonResponse,
    StreamingHttpResponse,
)
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework_simplejwt.authentication import JWTAuthentication
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from apps.accounts.authentication import ApiKeyAuthentication, QueryParamJWTAuthentication
from apps.accounts.xc_auth import authorize_xc_client
from apps.channels.access import get_channel_for_user
from apps.channels.utils import get_channel_catchup_streams, is_catchup_enabled
from apps.m3u.connection_pool import (
    pool_has_capacity_for_profile,
    release_profile_slot,
    reserve_profile_slot,
)
from apps.m3u.models import M3UAccount, M3UAccountProfile
from apps.m3u.credentials import get_transformed_credentials
from apps.proxy.live_proxy.config_helper import ConfigHelper
from apps.proxy.live_proxy.constants import ChannelMetadataField, ChannelState
from apps.timeshift.redis_keys import (
    TimeshiftRedisKeys,
    mint_session_id,
    programme_media_id,
    stats_channel_id as make_stats_channel_id,
    virtual_channel_id as make_virtual_channel_id,
)

stats_channel_id = make_stats_channel_id
from dispatcharr.utils import get_client_ip
from apps.proxy.ts_psi import find_ts_sync
from apps.proxy.utils import (
    _timeshift_stop_channel_id,
    check_user_stream_limits,
    get_user_active_connections,
)
from core.utils import (
    ACCEPT_MPEGTS,
    RedisClient,
    _is_gevent_monkey_patched,
    dispatcharr_user_agent,
)
from dispatcharr.utils import network_access_allowed

from .helpers import (
    TimeshiftCredentials,
    build_timeshift_candidate_urls,
    build_timeshift_redirect_url,
    client_timeshift_url_layout,
    convert_timestamp_to_provider_tz,
    order_catchup_streams_for_timestamp,
    parse_catchup_timestamp,
    resolve_catchup_duration,
)
from .sessions import catchup_session_exists, delete_catchup_session, resolve_catchup_playback
from .stats import (
    EOF_PROBE_TAIL_BYTES,
    resolve_stats_playback_fields,
    seed_stream_stats_metadata,
)

logger = logging.getLogger(__name__)

CLIENT_TTL_SECONDS = 60
_STATS_DISCONNECT_GRACE_SECONDS = 5  # VOD-style grace before dropping stats on disconnect.
_STATS_RECONNECT_SETTLE_SECONDS = 1.5  # Brief pause before arming grace (XC reconnects fast).
_STATS_GRACE_MIN_YIELDED_BYTES = 65536  # Ignore parallel startup probes that die immediately.
_STATS_GRACE_MIN_ELAPSED_SECONDS = 2.0
# Atomically drop the grace key only when its value still matches *token*.
_CLAIM_STATS_GRACE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""
_MATCH_SCORE_THRESHOLD = 8  # client_ip (5) + client_user_agent (3)
_STOP_REASON_REUSE = "reuse"
_STOP_REASON_HOP = "hop"
_STOP_REASON_ADMIN = "admin"
_STOP_REASON_LIMIT = "limit"
_TERMINAL_STOP_REASONS = frozenset({
    _STOP_REASON_HOP, _STOP_REASON_ADMIN, _STOP_REASON_LIMIT,
})


def _finalize_timeshift_response(response):
    """Release ORM database connections before returning to the client."""
    close_old_connections()
    return response


def timeshift_proxy(request, username, password, duration, timestamp, channel_id):
    """Proxy an XC catch-up request to the provider with multi-stream failover.

    URL shape (XC catch-up clients, matches provider PATH form):
        ``/timeshift/{user}/{pass}/{duration}/{start}/{channel_id}.ts``
        ``duration``: programme length in minutes from the client's guide.
        ``timestamp``: UTC programme start (``YYYY-MM-DD:HH-MM`` or XC colon form
            ``YYYY-MM-DD:HH:MM:SS``).
        ``channel_id``: Dispatcharr ``Channel.id`` (often with a ``.ts`` suffix).

    Session handling (``?session_id=``):
        First request with no ``session_id`` and no matching pool entry → if the
        channel's effective stream profile is Redirect, ``302`` to a provider
        timeshift URL mirroring this request's PATH/QUERY shape
        (capacity-checked, no session mint); otherwise ``301`` with a minted
        ``session_id``. Reconnects that omit ``session_id`` but fingerprint-match
        an in-flight or idle pool entry for the same viewer are served
        immediately (no redirect). Reuse ``session_id`` for all range/seek
        requests in a programme.
    """
    return _timeshift_proxy_impl(
        request, username, password, timestamp, channel_id,
        client_duration_hint=duration,
    )


def timeshift_proxy_query(request):
    """Proxy an XC catch-up request submitted in QUERY layout.

    URL shape (XC catch-up clients): ``/streaming/timeshift.php?username=...
    &password=...&stream=<Channel.id>&start=<UTC programme start>&duration=<minutes>``.
    ``duration`` is preferred over EPG when present (same as the PATH form).
    ``utc`` is accepted in place of ``start``: the M3U ``catchup-source``
    uses it, and "shift"-style players set ``?utc=<epoch>`` on their own.
    """
    username = request.GET.get("username", "")
    password = request.GET.get("password", "")
    timestamp = request.GET.get("start") or request.GET.get("utc", "")
    channel_id = request.GET.get("stream", "")
    if not (username and password and timestamp and channel_id):
        return _finalize_timeshift_response(
            HttpResponseBadRequest("Missing required parameters")
        )
    return _timeshift_proxy_impl(
        request, username, password, timestamp, channel_id,
        client_duration_hint=request.GET.get("duration"),
    )


def _timeshift_proxy_impl(
    request, username, password, timestamp, channel_id, client_duration_hint=None,
):
    raw_id = channel_id[:-3] if channel_id.endswith(".ts") else channel_id

    user, error = authorize_xc_client(request, username, password, "XC_API")
    if error is not None:
        return _finalize_timeshift_response(error)

    try:
        channel_pk = int(raw_id)
    except (ValueError, TypeError):
        close_old_connections()
        raise Http404("Channel not found") from None

    channel = get_channel_for_user(user, id=channel_pk)
    if channel is None:
        # Same as XC live: missing and inaccessible both look like not found.
        close_old_connections()
        raise Http404("Channel not found")

    return _serve_catchup(
        request, user, channel, timestamp,
        client_duration_hint=client_duration_hint,
    )


@extend_schema(
    description=(
        "Stream catch-up (TV archive) MPEG-TS for a channel.\n\n"
        "**Recommended (native apps):** call ``POST /api/catchup/sessions/`` "
        "with a JWT or API key to obtain a ``playback_url`` containing "
        "``session_id`` only. Pass that URL to the video player without an "
        "``?token=`` required. The session binds the programme ``start`` "
        "time server-side.\n\n"
        "**Legacy / direct auth:** supply ``start`` (programme UTC start "
        "time) plus ``Authorization: Bearer``, ``X-API-Key``, or "
        "``?token=<jwt>``. Optionally include a client ``session_id`` for "
        "provider pooling.\n\n"
        "**No ``session_id`` and no pool match:** when the channel's effective "
        "stream profile is Redirect, the server responds with **302** to a "
        "capacity-checked provider timeshift URL (PATH layout for this "
        "native endpoint). Otherwise **301** with a minted ``session_id`` "
        "(direct-auth / first play only).\n\n"
        "**``session_id`` omitted but pool match:** when the same viewer "
        "reconnects (e.g. IPTV fast-forward) and fingerprint-matches an "
        "existing pool entry, the stream is served on that request with no "
        "redirect round trip.\n\n"
        "**Plain GET (no ``Range``):** upstream archive is streamed from byte "
        "0 with ``Content-Length`` when the provider reports file size "
        "(provider-faithful behaviour for XC-style IPTV clients)."
    ),
    parameters=[
        OpenApiParameter(
            name="session_id",
            type=OpenApiTypes.STR,
            location=OpenApiParameter.QUERY,
            required=False,
            description=(
                "Playback session from ``POST /api/catchup/sessions/`` or a "
                "prior **301** redirect. When present, JWT is optional. Reuse "
                "for all range/seek requests during the same programme. "
                "May be omitted on reconnect when the server adopts a "
                "fingerprint-matched pool entry."
            ),
        ),
        OpenApiParameter(
            name="start",
            type=OpenApiTypes.STR,
            location=OpenApiParameter.QUERY,
            required=False,
            description=(
                "Programme start time in UTC. Required for direct-auth "
                "playback (no API session). Ignored when ``session_id`` was "
                "issued by ``POST /api/catchup/sessions/``."
            ),
        ),
        OpenApiParameter(
            name="token",
            type=OpenApiTypes.STR,
            location=OpenApiParameter.QUERY,
            required=False,
            description=(
                "JWT access token when Authorization headers are unavailable. "
                "Not needed when using an API playback session."
            ),
        ),
    ],
    responses={
        200: {
            "description": (
                "MPEG-TS stream. Partial content (``206``) when the client "
                "sent ``Range``. Full-file ``200`` on plain GET includes "
                "``Content-Length`` when the upstream archive size is known."
            ),
        },
        301: {
            "description": (
                "Redirect to the same URL with a server-minted ``session_id`` "
                "when the client did not supply one, no fingerprint-matched "
                "pool entry exists, and Redirect is not the default stream "
                "profile (first play / direct-auth only)."
            ),
        },
        302: {
            "description": (
                "Redirect to a provider timeshift URL when Redirect is the "
                "default stream profile, the client did not supply a "
                "``session_id``, and no fingerprint-matched pool entry exists. "
                "No Dispatcharr session is minted."
            ),
        },
        401: {"description": "Missing or expired authentication / session."},
        403: {"description": "Network denied or session/user mismatch."},
        404: {"description": "Channel not found or not accessible."},
        503: {
            "description": (
                "No capacity or provider URL available (including Redirect "
                "handoff when every catch-up profile is at capacity)."
            ),
        },
    },
    tags=["proxy"],
)
@api_view(["GET"])
@authentication_classes([JWTAuthentication, ApiKeyAuthentication, QueryParamJWTAuthentication])
@permission_classes([AllowAny])
def catchup_proxy(request, channel_id):
    """Native API catch-up playback for a channel."""
    if not network_access_allowed(request, "STREAMS"):
        return _finalize_timeshift_response(
            JsonResponse({"error": "Forbidden"}, status=403)
        )

    auth_user = (
        request.user
        if getattr(request, "user", None) and request.user.is_authenticated
        else None
    )

    session_id = request.GET.get("session_id")
    timestamp = request.GET.get("start")
    user = auth_user
    # Direct-auth clients may pass ?duration=; API sessions store their own.
    client_duration_hint = request.GET.get("duration")

    # Valid API session already authorized this user+channel at mint time.
    session_channel = None
    if session_id:
        resolved = resolve_catchup_playback(session_id, channel_id)
        if resolved is None:
            if auth_user is None:
                return _finalize_timeshift_response(
                    JsonResponse(
                        {"error": "Invalid or expired playback session"},
                        status=401,
                    )
                )
        else:
            session_user, bound_start, bound_duration, session_channel = resolved
            if auth_user is not None and auth_user.id != session_user.id:
                return _finalize_timeshift_response(HttpResponseForbidden("Access denied"))
            user = session_user
            timestamp = bound_start
            if bound_duration is not None:
                client_duration_hint = bound_duration

    if user is None:
        return _finalize_timeshift_response(
            JsonResponse({"error": "Authentication required"}, status=401)
        )

    if not network_access_allowed(request, "STREAMS", user):
        return _finalize_timeshift_response(
            JsonResponse({"error": "Forbidden"}, status=403)
        )

    if session_channel is not None:
        channel = session_channel
    else:
        # JWT / direct-auth path: visibility still applies every request.
        channel = get_channel_for_user(user, uuid=channel_id)
        if channel is None:
            # Same as XC live: missing and inaccessible both look like not found.
            close_old_connections()
            raise Http404("Channel not found")

    if not timestamp:
        return _finalize_timeshift_response(HttpResponseBadRequest("Missing start parameter"))

    return _serve_catchup(
        request, user, channel, timestamp,
        client_duration_hint=client_duration_hint,
    )


def _serve_catchup(request, user, channel, timestamp, client_duration_hint=None):
    """Shared catch-up proxy logic for XC and native API entry points.

    ``client_duration_hint`` is a programme length in minutes supplied by the
    client (XC PATH duration segment, QUERY ``duration=``, or a native
    session's stored duration). When usable it is preferred over EPG;
    otherwise EPG is used, falling back to ``DEFAULT_DURATION_MINUTES``.
    A ``DURATION_BUFFER_MINUTES`` pad is applied either way for provider lag.
    """
    if not is_catchup_enabled(user=user):
        return _finalize_timeshift_response(
            HttpResponseForbidden("Catch-up is disabled")
        )

    if parse_catchup_timestamp(timestamp) is None:
        return _finalize_timeshift_response(HttpResponseBadRequest("Invalid timestamp"))

    catchup_streams = get_channel_catchup_streams(channel)
    if not catchup_streams:
        return _finalize_timeshift_response(
            HttpResponseBadRequest("Timeshift not supported for this channel")
        )

    catchup_streams = order_catchup_streams_for_timestamp(catchup_streams, timestamp)

    debug = logger.isEnabledFor(logging.DEBUG)

    # Client hint preferred; else EPG (UTC); else DEFAULT_DURATION_MINUTES.
    # Provider TZ conversion for the start timestamp is per-attempt below.
    duration_minutes = resolve_catchup_duration(
        channel, timestamp, client_hint=client_duration_hint,
    )

    safe_ts = timestamp.replace(":", "-").replace("/", "-")
    client_ip = get_client_ip(request)
    client_user_agent = request.META.get("HTTP_USER_AGENT", "") or ""
    range_header = request.META.get("HTTP_RANGE")
    channel_logo_id = getattr(channel, "logo_id", None)

    redis_client = RedisClient.get_client()

    # One provider slot per session_id, not per programme.
    media_id = programme_media_id(channel.id, safe_ts)

    session_id = request.GET.get("session_id")
    if not session_id:
        matched = _find_matching_pool_session(
            redis_client,
            media_id=media_id,
            channel_id=channel.id,
            user_id=user.id,
            client_ip=client_ip,
            client_user_agent=client_user_agent,
            include_busy=True,
        )
        if matched:
            if debug:
                logger.debug(
                    "Timeshift session adopt: reusing %s for %s",
                    matched, request.path,
                )
            session_id = matched
        else:
            # No pool match: Redirect hands the client a provider URL (mirroring
            # their PATH/QUERY shape) instead of minting a Dispatcharr session.
            # Honors the channel's effective stream profile (channel override,
            # then channel profile, then system default), matching live.
            # Established session_id requests keep proxying below.
            if channel.get_stream_profile().is_redirect():
                provider_url = _select_catchup_redirect_url(
                    catchup_streams,
                    timestamp=timestamp,
                    duration_minutes=duration_minutes,
                    layout=client_timeshift_url_layout(request),
                    redis_client=redis_client,
                    user=user,
                )
                if not provider_url:
                    logger.error(
                        "Timeshift redirect: no capacity/URL for channel %s",
                        channel.name,
                    )
                    return _finalize_timeshift_response(
                        HttpResponse("No available stream", status=503)
                    )
                logger.info(
                    "Timeshift redirect: handing off to provider URL for channel %s",
                    channel.name,
                )
                return _finalize_timeshift_response(
                    HttpResponseRedirect(provider_url)
                )

            logger.debug("Timeshift session redirect: %s (new session)", request.path)
            return _finalize_timeshift_response(_redirect_with_new_session(request))

    session_entry = _get_pool_entry(redis_client, session_id)
    if session_entry and not _pool_entry_owned_by_user(session_entry, user.id):
        logger.info(
            "Timeshift: rejecting foreign session_id for user %s", user.id,
        )
        return _finalize_timeshift_response(_redirect_with_new_session(request))

    # Stable client identity for stats, stop keys, and the provider pool.
    effective_session_id = session_id
    client_id = session_id

    # Fingerprint-match when this session_id has no pool yet (e.g. after 301).
    # Do not adopt an idle exact-media pool: that is a duplicate reconnect to a
    # programme slot the viewer just left, not a programme hop.
    if not session_entry:
        matched = _find_matching_pool_session(
            redis_client,
            media_id=media_id,
            channel_id=channel.id,
            user_id=user.id,
            client_ip=client_ip,
            client_user_agent=client_user_agent,
            include_busy=True,
            fresh_session=True,
        )
        if matched:
            logger.info(
                "Timeshift fingerprint matched session %s for %s",
                matched, session_id,
            )
            effective_session_id = matched
            client_id = matched

    if debug:
        if effective_session_id != session_id:
            logger.debug(
                "Timeshift request: channel=%s media=%s session=%s "
                "effective=%s user=%s range=%s ip=%s",
                channel.name, media_id, session_id, effective_session_id,
                user.id, range_header or "(none)", client_ip,
            )
        else:
            logger.debug(
                "Timeshift request: channel=%s media=%s session=%s "
                "user=%s range=%s ip=%s",
                channel.name, media_id, effective_session_id, user.id,
                range_header or "(none)", client_ip,
            )

    # Displace this user's prior catch-up on other positions of this channel.
    _terminate_previous_timeshift_sessions(
        redis_client, user, channel.id, media_id, effective_session_id,
    )

    if not check_user_stream_limits(user, client_id, media_id=media_id):
        return _finalize_timeshift_response(HttpResponseForbidden("Stream limit exceeded"))

    _touch_stats_on_session_request(redis_client, channel.id, effective_session_id)

    if effective_session_id == session_id:
        pool = _snapshot_from_entry(session_entry)
    else:
        pool = _pool_snapshot(redis_client, effective_session_id)
    pool_exists = pool is not None
    pool_busy = pool["busy"] if pool else False
    pool_content_length = pool["content_length"] if pool else None
    busy_serving_range = pool["serving_range"] if pool else None
    pool_media_id = None
    if pool and pool.get("entry"):
        pool_media_id = pool["entry"].get("media_id")
    elif session_entry:
        pool_media_id = session_entry.get("media_id")
    probe_length = pool_content_length

    scrub_displacement = (
        pool_exists
        and _should_displace_busy_pool(
            range_header,
            probe_length,
            busy_serving_range,
            pool_media_id=pool_media_id,
            media_id=media_id,
        )
    )
    acquired = None
    if pool_exists:
        if not pool_busy:
            acquired = _acquire_idle_pool_session(
                redis_client, effective_session_id, user_id=user.id,
            )
            if acquired is None:
                # The idle entry cannot be reused (its profile is full or gone).
                # Drop it so a new session can fail over to another profile
                # instead of colliding with it.
                _discard_idle_pool_session(redis_client, effective_session_id)
                pool_exists = False
        elif _should_preempt_for_programme_change(
            redis_client, effective_session_id, pool_media_id, media_id,
            user=user,
        ):
            acquired = _try_reacquire_idle_pool(
                redis_client, effective_session_id,
                user_id=user.id, user=user,
            )
        elif _should_preempt_plain_reconnect(
            range_header,
            pool_exists=pool_exists,
            pool_busy=pool_busy,
            pool_media_id=pool_media_id,
            media_id=media_id,
        ):
            acquired = _try_reacquire_idle_pool(
                redis_client, effective_session_id,
                user_id=user.id, user=user,
            )
        elif scrub_displacement:
            acquired = _try_reacquire_idle_pool(
                redis_client, effective_session_id,
                user_id=user.id, user=user,
            )

    last_response = None
    decisive_accounts = set()

    if acquired is not None:
        descriptor, profile, hold = acquired
        reuse_release_cb = _make_release_once(redis_client, effective_session_id, hold)
        try:
            reuse_response = _stream_reused_session(
                redis_client,
                session_id=effective_session_id,
                descriptor=descriptor,
                profile=profile,
                release_cb=reuse_release_cb,
                channel=channel,
                media_id=media_id,
                safe_ts=safe_ts,
                timestamp=timestamp,
                duration_minutes=duration_minutes,
                client_id=client_id,
                client_ip=client_ip,
                client_user_agent=client_user_agent,
                range_header=range_header,
                channel_logo_id=channel_logo_id,
                user=user,
                debug=debug,
            )
        except Exception:
            reuse_release_cb(discard_if_idle=True)
            raise
        if reuse_response is not None and reuse_response.status_code < 400:
            # Streaming: the generator's close path drops the hold.
            return _finalize_timeshift_response(reuse_response)
        if reuse_response is not None and (
            getattr(reuse_response, "timeshift_passthrough", False) is True
        ):
            # 416 etc.: drop the hold, keep the idle entry, no failover.
            reuse_release_cb()
            return _finalize_timeshift_response(reuse_response)
        # No stream opened: drop the hold and the entry (last hold) and fail over.
        reuse_release_cb(discard_if_idle=True)
        if reuse_response is not None:
            last_response = reuse_response
            if getattr(reuse_response, "timeshift_decisive", False):
                try:
                    decisive_accounts.add(int(descriptor["account_id"]))
                except (ValueError, TypeError):
                    pass

    if pool_exists and pool_busy and acquired is None:
        probe_entry = None
        if pool and pool.get("entry"):
            probe_entry = pool["entry"]
        elif session_entry:
            probe_entry = session_entry
        probe_response = _try_serve_busy_eof_probe(
            redis_client=redis_client,
            session_id=effective_session_id,
            entry=probe_entry,
            range_header=range_header,
            probe_length=probe_length,
            debug=debug,
        )
        if probe_response is not None:
            return probe_response
        logger.debug(
            "Timeshift: deferring busy session %s range=%s media=%s pool_media=%s",
            effective_session_id, range_header or "(none)", media_id, pool_media_id,
        )
        return _finalize_timeshift_response(HttpResponse("Stream slot busy", status=503))

    capacity_blocked = False
    for catchup_stream in catchup_streams:
        m3u_account = catchup_stream.m3u_account
        if m3u_account is not None and m3u_account.id in decisive_accounts:
            continue

        target, blocked = _prepare_catchup_stream_attempt(
            catchup_stream,
            timestamp=timestamp,
            redis_client=redis_client,
            reserve=True,
        )
        if blocked:
            capacity_blocked = True
        if target is None:
            continue

        m3u_account = target.m3u_account
        reserved_profile = target.profile
        stream_id_value = target.stream_id_value
        provider_tz_name = target.provider_tz_name
        provider_timestamp = target.provider_timestamp

        pool_hold = _create_pool_session(
            redis_client,
            session_id=effective_session_id,
            media_id=media_id,
            user_id=user.id,
            client_ip=client_ip,
            client_user_agent=client_user_agent,
            account_id=m3u_account.id,
            profile_id=reserved_profile.id,
            stream_id=stream_id_value,
            dispatcharr_stream_id=target.catchup_stream.id,
            provider_timestamp=provider_timestamp,
            provider_tz_name=provider_tz_name,
        )
        if not pool_hold:
            try:
                release_profile_slot(reserved_profile.id, redis_client)
            except Exception as exc:
                logger.warning(
                    "Timeshift slot release failed after pool race on profile %s: %s",
                    reserved_profile.id, exc,
                )
            logger.debug(
                "Timeshift: pool entry already exists for session %s, deferring",
                effective_session_id,
            )
            return _finalize_timeshift_response(
                HttpResponse("Stream slot busy", status=503)
            )
        release_cb = _make_release_once(
            redis_client, effective_session_id, pool_hold
        )

        try:
            response = _attempt_timeshift_stream(
                m3u_account=m3u_account,
                profile=reserved_profile,
                stream_id_value=stream_id_value,
                provider_timestamp=provider_timestamp,
                provider_tz_name=provider_tz_name,
                duration_minutes=duration_minutes,
                channel=channel,
                safe_ts=safe_ts,
                timestamp=timestamp,
                client_id=client_id,
                client_ip=client_ip,
                client_user_agent=client_user_agent,
                range_header=range_header,
                channel_logo_id=channel_logo_id,
                user=user,
                redis_client=redis_client,
                debug=debug,
                release_cb=release_cb,
                pool_session_id=effective_session_id,
                stats_stream_id=target.catchup_stream.id,
                stream_stats=target.catchup_stream.stream_stats,
            )
        except Exception:
            release_cb(discard_if_idle=True)
            close_old_connections()
            raise
        if response.status_code < 400:
            # Streaming: the generator's close path drops this request's hold via release_cb.
            return _finalize_timeshift_response(response)

        if getattr(response, "timeshift_passthrough", False) is True:
            # 416 etc.: drop the hold, keep the idle entry, no failover.
            release_cb()
            return _finalize_timeshift_response(response)

        # Real failure: drop the hold and the entry (last hold) and fail over.
        release_cb(discard_if_idle=True)
        last_response = response
        if getattr(response, "timeshift_decisive", False):
            decisive_accounts.add(m3u_account.id)
        logger.warning(
            "Timeshift attempt failed (HTTP %d%s) on account %s for channel %s, "
            "trying next catch-up stream",
            response.status_code,
            ", decisive: skipping this account's other streams"
            if m3u_account.id in decisive_accounts else "",
            m3u_account.id, channel.name,
        )

    if last_response is not None:
        return _finalize_timeshift_response(last_response)
    if capacity_blocked:
        return _finalize_timeshift_response(
            HttpResponse("No available stream slot", status=503)
        )
    return _finalize_timeshift_response(
        HttpResponseBadRequest("Cannot build timeshift URL")
    )


# Per-client pool (session_id from 301 redirect or inline adopt when ?session_id=
# is dropped on reconnect). Fingerprint-match when ?session_id= is absent.
_POOL_ENTRY_TTL = 10 * 60  # Refreshed on playback GET and active-stream heartbeats.
_STREAM_READ_INACTIVITY_SECONDS = CLIENT_TTL_SECONDS  # Shorter than pool TTL; data should flow.
_POOL_IDLE_TTL = CLIENT_TTL_SECONDS  # Must match CLIENT_TTL_SECONDS (stats + fingerprint agree).
# Releases wait longer than the pool lock's 10s expiry, so a worker that died
# inside a critical section cannot make a stream skip giving its slot back.
_POOL_RELEASE_LOCK_WAIT_SECONDS = 12
# Attempts to drop a hold when Redis errors out mid-transaction.
_POOL_RELEASE_ATTEMPTS = 3
# Each stream holding a pool entry owns one ``hold:<token>`` field on it. The
# entry holds a profile slot exactly while at least one hold field exists, and
# a stream can only add or drop its own token, so an entry that was discarded
# and recreated cannot be touched by a stream from before.
_HOLD_FIELD_PREFIX = "hold:"
# Near-EOF duration probes (~10000 MPEG-TS packets / 1.88MB). Shared with stats.
_EOF_PROBE_TAIL_BYTES = EOF_PROBE_TAIL_BYTES
_EOF_PROBE_UNKNOWN_LENGTH_MIN = 100_000_000


def _pool_key(session_id):
    return TimeshiftRedisKeys.pool(session_id)


def _hold_field(hold):
    return f"{_HOLD_FIELD_PREFIX}{hold}"


def _is_hold_field(field):
    if isinstance(field, bytes):
        field = field.decode(errors="replace")
    return field.startswith(_HOLD_FIELD_PREFIX)


def _pool_active_streams(fields):
    """Number of streams holding an entry, from its field names or the entry dict."""
    return sum(1 for field in (fields or ()) if _is_hold_field(field))


def _pool_entry_active(entry):
    """True when at least one stream holds the entry (and so its profile slot)."""
    return _pool_active_streams(entry) > 0


def _hold_recorded(redis_client, key, hold):
    """Whether *hold* is on the entry: True or False, or None if Redis cannot say."""
    try:
        return redis_client.hget(key, _hold_field(hold)) is not None
    except Exception:
        return None


def _stats_disconnect_grace_key(stats_channel_id, client_id):
    return TimeshiftRedisKeys.stats_grace(stats_channel_id, client_id)


_STATS_GRACE_DEADLINE_FIELD = "stats_grace_deadline"
_STATS_GRACE_DISCONNECTED_AT_FIELD = "stats_grace_disconnected_at"


def _clear_stats_grace_schedule(redis_client, stats_channel_id, client_id):
    if redis_client is None:
        return
    try:
        redis_client.delete(_stats_disconnect_grace_key(stats_channel_id, client_id))
        client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
        redis_client.hdel(
            client_key,
            _STATS_GRACE_DEADLINE_FIELD,
            _STATS_GRACE_DISCONNECTED_AT_FIELD,
        )
    except Exception as exc:
        logger.debug("Timeshift stats grace cancel failed: %s", exc)


def _cancel_stats_disconnect_grace(redis_client, stats_channel_id, client_id):
    _clear_stats_grace_schedule(redis_client, stats_channel_id, client_id)


def _pool_session_exists(redis_client, session_id):
    if redis_client is None or not session_id:
        return False
    try:
        return bool(redis_client.exists(_pool_key(session_id)))
    except Exception:
        return False


def _pool_session_busy(redis_client, session_id):
    """True while a stream holds the session's pool entry."""
    if redis_client is None or not session_id:
        return False
    try:
        fields = redis_client.hkeys(_pool_key(session_id))
    except Exception:
        return False
    return _pool_active_streams(fields) > 0


def _should_schedule_stats_disconnect_grace(
    total_yielded,
    elapsed_secs,
    *,
    stopped_for_reuse,
    redis_client=None,
    client_id=None,
):
    if stopped_for_reuse:
        return False
    if _is_timeshift_startup_probe(total_yielded, elapsed_secs):
        return False
    # XC duplicate requests often return 503 and reset the first connection
    # within ~1s while the idle pool entry waits for the retry.
    if (
        elapsed_secs < _STATS_GRACE_MIN_ELAPSED_SECONDS
        and redis_client is not None
        and client_id
        and _pool_session_exists(redis_client, client_id)
    ):
        return False
    return True


def _is_timeshift_startup_probe(total_yielded, elapsed_secs):
    """XC often probes several programme URLs in parallel; losers die quickly."""
    return (
        total_yielded < _STATS_GRACE_MIN_YIELDED_BYTES
        and elapsed_secs < _STATS_GRACE_MIN_ELAPSED_SECONDS
    )


def _stats_client_reconnected(
    redis_client, stats_channel_id, client_id, *, disconnected_at,
):
    """Return True when a new playback request superseded this disconnect."""
    if _pool_session_busy(redis_client, client_id):
        return True
    client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
    try:
        last_active = redis_client.hget(client_key, "last_active")
        if last_active:
            if isinstance(last_active, bytes):
                last_active = last_active.decode()
            # Strict ``>``: the disconnect path heartbeats stats immediately
            # before arming grace, so equality means no reconnect yet.
            if float(last_active) > float(disconnected_at):
                return True
    except (TypeError, ValueError):
        pass
    return False


def _grace_token_claimed(redis_client, grace_key, token):
    if redis_client is None:
        return False
    try:
        current = redis_client.get(grace_key)
        if isinstance(current, bytes):
            current = current.decode()
        return current == token
    except Exception:
        return False


def _complete_expired_stats_grace(redis_client, stats_channel_id, client_id):
    """Run disconnect cleanup when the grace deadline has already passed.

    uWSGI workers often cannot keep a daemon thread alive after the streaming
    response closes, so heartbeats and reconnect touches also drive this path.
    """
    if redis_client is None or not client_id:
        return
    client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
    try:
        deadline_raw = redis_client.hget(client_key, _STATS_GRACE_DEADLINE_FIELD)
        if not deadline_raw:
            return
        if isinstance(deadline_raw, bytes):
            deadline_raw = deadline_raw.decode()
        if time.time() < float(deadline_raw):
            return
        grace_key = _stats_disconnect_grace_key(stats_channel_id, client_id)
        token = redis_client.get(grace_key)
        if token is None:
            redis_client.hdel(
                client_key,
                _STATS_GRACE_DEADLINE_FIELD,
                _STATS_GRACE_DISCONNECTED_AT_FIELD,
            )
            return
        if isinstance(token, bytes):
            token = token.decode()
        disconnected_raw = redis_client.hget(
            client_key, _STATS_GRACE_DISCONNECTED_AT_FIELD,
        )
        if disconnected_raw is None:
            disconnected_at = (
                float(deadline_raw)
                - _STATS_RECONNECT_SETTLE_SECONDS
                - _STATS_DISCONNECT_GRACE_SECONDS
            )
        else:
            if isinstance(disconnected_raw, bytes):
                disconnected_raw = disconnected_raw.decode()
            disconnected_at = float(disconnected_raw)
        _run_stats_disconnect_grace(
            redis_client, stats_channel_id, client_id, token,
            disconnected_at=disconnected_at,
        )
    except Exception as exc:
        logger.debug("Timeshift stats grace finalize failed: %s", exc)


def _touch_stats_on_session_request(redis_client, channel_id, session_id):
    """Keep an in-flight stats card alive while XC reconnects the same session."""
    if redis_client is None or not session_id:
        return
    stats_channel_id = make_stats_channel_id(channel_id, session_id)
    client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, session_id)
    try:
        if not redis_client.exists(client_key):
            return
        _cancel_stats_disconnect_grace(redis_client, stats_channel_id, session_id)
        _complete_expired_stats_grace(redis_client, stats_channel_id, session_id)
        now = str(time.time())
        client_set_key = TimeshiftRedisKeys.clients(stats_channel_id)
        metadata_key = TimeshiftRedisKeys.channel_metadata(stats_channel_id)
        pipe = redis_client.pipeline(transaction=False)
        pipe.hset(client_key, "last_active", now)
        pipe.expire(client_key, CLIENT_TTL_SECONDS)
        pipe.expire(client_set_key, CLIENT_TTL_SECONDS)
        pipe.expire(metadata_key, CLIENT_TTL_SECONDS)
        pipe.execute()
        programme_vid = redis_client.hget(client_key, "programme_vid")
        if isinstance(programme_vid, bytes):
            programme_vid = programme_vid.decode()
        _refresh_active_session_redis_ttl(
            redis_client, session_id, programme_vid,
        )
    except Exception as exc:
        logger.debug("Timeshift stats touch failed: %s", exc)


def _run_stats_disconnect_grace(
    redis_client, stats_channel_id, client_id, token, *, disconnected_at,
):
    """Drop stats after the grace window unless a reconnect cancelled *token*."""
    if redis_client is None:
        return
    grace_key = _stats_disconnect_grace_key(stats_channel_id, client_id)
    try:
        claimed = redis_client.eval(
            _CLAIM_STATS_GRACE_LUA, 1, grace_key, token,
        )
        if not claimed:
            return
        if _pool_session_busy(redis_client, client_id):
            return
        if _stats_client_reconnected(
            redis_client, stats_channel_id, client_id,
            disconnected_at=disconnected_at,
        ):
            return
        client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
        programme_vid = redis_client.hget(client_key, "programme_vid")
        if isinstance(programme_vid, bytes):
            programme_vid = programme_vid.decode()
        _unregister_stats_client(redis_client, stats_channel_id, client_id)
        _cleanup_all_stream_generations(redis_client, client_id)
        api_session_ended = _finalize_playback_session_auth(redis_client, client_id)
        if api_session_ended:
            _discard_idle_pool_session(redis_client, client_id)
        else:
            # Keep idle pool fingerprint for XC players that drop ?session_id=.
            key = _pool_key(client_id)
            try:
                if redis_client.exists(key):
                    redis_client.expire(key, _POOL_IDLE_TTL)
            except Exception as exc:
                logger.debug("Timeshift pool idle TTL refresh failed: %s", exc)
        _trigger_timeshift_stats_update(redis_client)
    except Exception as exc:
        logger.warning("Timeshift delayed stats unregister failed: %s", exc)


def _finalize_playback_session_auth(redis_client, session_id):
    """Drop tokenless API session auth once viewing has genuinely ended.

    Returns ``True`` when an API session record existed and was deleted.
    """
    if redis_client is None or not session_id:
        return False
    if not catchup_session_exists(session_id, redis_client=redis_client):
        return False
    delete_catchup_session(session_id, redis_client=redis_client)
    return True


def _spawn_background_task(func):
    """Run *func* on a gevent greenlet (uWSGI) or a non-daemon thread.

    Gated on monkey-patching, not gevent importability: in unpatched
    processes (Celery prefork, tests) a spawned greenlet may never be
    scheduled because nothing yields to the hub.
    """
    if _is_gevent_monkey_patched():
        import gevent
        gevent.spawn(func)
        return
    thread = threading.Thread(target=func, daemon=False)
    thread.start()


def _schedule_stats_disconnect_grace(redis_client, stats_channel_id, client_id):
    if redis_client is None:
        return
    token = secrets.token_hex(8)
    grace_key = _stats_disconnect_grace_key(stats_channel_id, client_id)
    disconnected_at = time.time()
    grace_deadline = (
        disconnected_at
        + _STATS_RECONNECT_SETTLE_SECONDS
        + _STATS_DISCONNECT_GRACE_SECONDS
    )
    ttl = int(
        _STATS_RECONNECT_SETTLE_SECONDS + _STATS_DISCONNECT_GRACE_SECONDS + 2,
    )
    client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
    try:
        pipe = redis_client.pipeline(transaction=False)
        pipe.setex(grace_key, ttl, token)
        pipe.hset(
            client_key,
            mapping={
                _STATS_GRACE_DEADLINE_FIELD: str(grace_deadline),
                _STATS_GRACE_DISCONNECTED_AT_FIELD: str(disconnected_at),
            },
        )
        pipe.execute()
    except Exception as exc:
        logger.warning("Timeshift stats grace schedule failed: %s", exc)
        return

    def _delayed_unregister():
        time.sleep(_STATS_RECONNECT_SETTLE_SECONDS)
        if not _grace_token_claimed(redis_client, grace_key, token):
            return
        if _stats_client_reconnected(
            redis_client, stats_channel_id, client_id,
            disconnected_at=disconnected_at,
        ):
            try:
                redis_client.delete(grace_key)
            except Exception:
                pass
            return
        time.sleep(_STATS_DISCONNECT_GRACE_SECONDS)
        _run_stats_disconnect_grace(
            redis_client, stats_channel_id, client_id, token,
            disconnected_at=disconnected_at,
        )

    _spawn_background_task(_delayed_unregister)


def _trigger_timeshift_stats_update(redis_client):
    """Push catch-up stats to websocket listeners after real connection changes."""
    if redis_client is None:
        return

    def _send():
        try:
            from apps.timeshift.stats import build_timeshift_stats_data
            from core.utils import send_websocket_update

            stats = build_timeshift_stats_data(redis_client)
            send_websocket_update(
                "updates",
                "update",
                {
                    "success": True,
                    "type": "timeshift_stats",
                    "stats": json.dumps(stats),
                },
            )
        except Exception as exc:
            logger.debug("Failed to trigger timeshift stats update: %s", exc)

    _spawn_background_task(_send)


def _parse_range_start(range_header):
    """Return the byte offset from a ``Range: bytes=START-`` header, or None."""
    parsed = _parse_client_range(range_header)
    if parsed is None:
        return None
    return parsed[0]


def _parse_client_range(range_header):
    """Return ``(start, end)`` from a client Range header; ``end`` may be None."""
    if not range_header or not range_header.startswith("bytes="):
        return None
    range_part = range_header[6:]
    if "-" not in range_part:
        return None
    start_str, end_str = range_part.split("-", 1)
    try:
        start = int(start_str) if start_str else 0
    except (TypeError, ValueError):
        return None
    if not end_str:
        return start, None
    try:
        return start, int(end_str)
    except (TypeError, ValueError):
        return None


def _parse_content_range_header(content_range):
    """Parse ``Content-Range: bytes START-END/TOTAL``."""
    if not content_range or not content_range.startswith("bytes "):
        return None
    body = content_range[6:]
    if "/" not in body:
        return None
    range_part, total_part = body.rsplit("/", 1)
    if "-" not in range_part:
        return None
    start_str, end_str = range_part.split("-", 1)
    try:
        start = int(start_str) if start_str else 0
        end = int(end_str) if end_str else None
        total = None if total_part == "*" else int(total_part)
    except (TypeError, ValueError):
        return None
    return {"start": start, "end": end, "total": total}


def _extract_representation_length(upstream_response):
    """Return the full archived file size from upstream response headers."""
    if upstream_response is None:
        return None
    parsed = _parse_content_range_header(
        upstream_response.headers.get("Content-Range", ""),
    )
    if parsed is not None:
        # ``bytes START-END/*`` only describes this chunk. Do not treat the
        # chunk Content-Length as the archive size.
        return parsed.get("total")
    content_length = upstream_response.headers.get("Content-Length")
    if content_length:
        try:
            return int(content_length)
        except (TypeError, ValueError):
            return None
    return None


def _build_downstream_length_headers(
    *,
    range_header,
    status_code,
    representation_length,
    upstream_content_range,
    upstream_content_length,
    streaming=False,
):
    """Build RFC 7230/7233 length headers for the downstream IPTV client."""
    headers = {"Accept-Ranges": "bytes"}
    parsed_upstream = (
        _parse_content_range_header(upstream_content_range)
        if upstream_content_range else None
    )

    if representation_length is None and parsed_upstream:
        representation_length = parsed_upstream.get("total")

    if status_code == 206:
        # Trust upstream partial headers; peek bytes are forwarded verbatim.
        if upstream_content_range:
            headers["Content-Range"] = upstream_content_range
        elif range_header and representation_length is not None:
            client_range = _parse_client_range(range_header)
            if client_range:
                start, end = client_range
                if end is None:
                    end = representation_length - 1
                else:
                    end = min(end, representation_length - 1)
                headers["Content-Range"] = (
                    f"bytes {start}-{end}/{representation_length}"
                )
        if upstream_content_length:
            headers["Content-Length"] = str(upstream_content_length)
        elif parsed_upstream and parsed_upstream.get("end") is not None:
            up_start = parsed_upstream["start"]
            up_end = parsed_upstream["end"]
            headers["Content-Length"] = str(up_end - up_start + 1)
        return headers

    # Plain GET streaming 200: match provider/CDN Content-Length (clients use
    # it for archive duration; omitting it breaks FF reconnect playback).
    if streaming and status_code == 200 and not range_header:
        if representation_length is not None:
            headers["Content-Length"] = str(representation_length)
        elif upstream_content_length:
            headers["Content-Length"] = str(upstream_content_length)
        return headers

    # Omit Content-Length on other streaming full-file responses (seeks may preempt).
    if not streaming:
        if representation_length is not None:
            headers["Content-Length"] = str(representation_length)
        elif upstream_content_length:
            headers["Content-Length"] = str(upstream_content_length)

    return headers


def _is_near_eof_probe(range_header, content_length=None):
    """True for tail/duration probes IPTV clients fire during startup."""
    start = _parse_range_start(range_header)
    if start is None:
        return False
    if content_length is not None:
        try:
            total = int(content_length)
        except (TypeError, ValueError):
            total = None
        else:
            return start >= max(0, total - _EOF_PROBE_TAIL_BYTES)
    return start >= _EOF_PROBE_UNKNOWN_LENGTH_MIN


def _should_displace_busy_pool(
    range_header,
    content_length,
    busy_serving_range,
    *,
    pool_media_id,
    media_id,
):
    """True when a busy pooled slot should be recycled for this request."""
    if pool_media_id is not None and str(pool_media_id) != str(media_id):
        # Programme hops use _should_preempt_for_programme_change, not displacement.
        return False
    return _should_displace_busy_playback(
        range_header, content_length, busy_serving_range,
    )


def _should_preempt_for_programme_change(
    redis_client, session_id, pool_media_id, media_id, *, user=None,
):
    """True when the viewer moved to a different start on the same session.

    XC clients often rebuild the catch-up URL with a new ``start`` while keeping
    ``session_id``. During active playback that must always preempt the
    in-flight stream (heartbeats keep ``last_activity`` fresh, so the old ~2s
    startup-probe window was returning 503 on every seek).
    """
    if pool_media_id is None or str(pool_media_id) == str(media_id):
        return False
    if user is not None and _session_has_active_timeshift_stream(user, session_id):
        return True
    try:
        last_activity = float(
            _get_pool_entry(redis_client, session_id).get("last_activity") or 0
        )
    except (TypeError, ValueError):
        last_activity = 0
    # Parallel startup probes with no live stream yet: ignore brief media churn.
    return (time.time() - last_activity) >= _STATS_GRACE_MIN_ELAPSED_SECONDS


def _try_reacquire_idle_pool(redis_client, session_id, *, user_id, user):
    """Stop the in-flight stream and take over its pooled session.

    The new request joins the pool while the stopped stream winds down, so the
    provider slot stays reserved across the swap. If that stream already ended,
    the pool is idle and the acquire reserves a fresh slot.
    """
    _preempt_playback_streams(redis_client, session_id, user)
    return _acquire_idle_pool_session(
        redis_client, session_id, user_id=user_id, handoff=True,
    )


def _is_full_restart_range(range_header):
    """True when the request means restart from byte 0 (provider-style reopen).

    Matches plain GET (no Range) and open-ended ``bytes=0-``. Mid-file seeks
    and near-EOF duration probes are not restarts.
    """
    if not range_header:
        return True
    parsed = _parse_client_range(range_header)
    if parsed is None:
        return False
    start, end = parsed
    return start == 0 and end is None


def _should_preempt_plain_reconnect(
    range_header, *, pool_exists, pool_busy, pool_media_id, media_id,
):
    """True when a full-file restart should reclaim a busy same-programme pool.

    IPTV clients often close the HTTP connection and reopen the same programme
    URL with no Range, or with ``Range: bytes=0-``. Providers answer that with
    a full response from byte 0, not an internal resume.
    """
    if not _is_full_restart_range(range_header):
        return False
    if not pool_exists or not pool_busy:
        return False
    if pool_media_id is not None and str(pool_media_id) != str(media_id):
        return False
    return True


def _should_displace_busy_playback(
    range_header, content_length=None, busy_serving_range=None,
):
    """True when this request should stop the in-flight stream (actual scrub)."""
    if not range_header:
        return False
    start = _parse_range_start(range_header)
    if start is None:
        return False
    if _is_near_eof_probe(range_header, content_length):
        return False
    if start == 0:
        # Only displace a known full-file probe; unknown busy context is not a scrub.
        return busy_serving_range == "none"
    return True


def _cap_open_ended_range(range_header, max_span_bytes):
    """Limit an open-ended ``bytes=START-`` Range to at most ``max_span_bytes``."""
    parsed = _parse_client_range(range_header)
    if parsed is None:
        return range_header
    start, end = parsed
    if end is not None or max_span_bytes is None or max_span_bytes <= 0:
        return range_header
    return f"bytes={start}-{start + int(max_span_bytes) - 1}"


def _try_serve_busy_eof_probe(
    *,
    redis_client,
    session_id,
    entry,
    range_header,
    probe_length,
    debug=False,
):
    """Serve a near-EOF duration probe via cached CDN without preempting playback.

    Returns a response, or ``None`` to fall through to busy ``503``.
    No pool/stats/profile side effects. Caps open-ended Ranges so a probe
    cannot pull the remainder of a multi-GB archive.
    """
    if not entry or not range_header:
        return None
    if not _is_near_eof_probe(range_header, probe_length):
        return None

    final_url = entry.get("final_url")
    if isinstance(final_url, bytes):
        final_url = final_url.decode()
    if not final_url:
        return None

    content_length = _pool_int_field(entry.get("content_length"))
    effective_range = _cap_open_ended_range(range_header, _EOF_PROBE_TAIL_BYTES)

    user_agent = entry.get("provider_user_agent") or ""
    if isinstance(user_agent, bytes):
        user_agent = user_agent.decode()

    try:
        upstream = _open_upstream(
            final_url, user_agent, effective_range, allow_redirects=False,
        )
    except Exception as exc:
        logger.debug(
            "Timeshift EOF probe CDN open failed session=%s: %s",
            session_id, exc,
        )
        return None

    if upstream.status_code == 416:
        try:
            upstream.close()
        except Exception:
            pass
        total = content_length
        if total is None:
            total = _pool_int_field(probe_length)
        response = HttpResponse(status=416)
        response["Accept-Ranges"] = "bytes"
        if total is not None:
            response["Content-Range"] = f"bytes */{int(total)}"
        if debug:
            logger.debug(
                "Timeshift EOF probe 416: session=%s client_range=%s cdn_range=%s",
                session_id, range_header, effective_range,
            )
        return _finalize_timeshift_response(response)

    if upstream.status_code not in (200, 206):
        try:
            upstream.close()
        except Exception:
            pass
        logger.debug(
            "Timeshift EOF probe CDN rejected session=%s status=%s",
            session_id, getattr(upstream, "status_code", None),
        )
        return None

    content_type = upstream.headers.get("Content-Type", "video/mp2t")
    status = upstream.status_code
    content_range = upstream.headers.get("Content-Range", "") or None

    client_headers = _build_downstream_length_headers(
        range_header=range_header,
        status_code=status,
        representation_length=_extract_representation_length(upstream),
        upstream_content_range=content_range,
        upstream_content_length=upstream.headers.get("Content-Length"),
        streaming=True,
    )

    chunk_size = max(ConfigHelper.chunk_size(), 262144)
    closed = {"done": False}

    def _finish():
        if closed["done"]:
            return
        closed["done"] = True
        try:
            upstream.close()
        except Exception:
            pass

    def _generator():
        try:
            while True:
                try:
                    chunk = upstream.raw.read(chunk_size)
                except Exception:
                    break
                if not chunk:
                    break
                yield chunk
        except GeneratorExit:
            pass
        finally:
            _finish()

    if debug:
        logger.debug(
            "Timeshift EOF probe pass-through: session=%s client_range=%s "
            "cdn_range=%s status=%d",
            session_id, range_header, effective_range, status,
        )

    stream_iter = _SlotReleasingStream(_generator(), _finish)
    response = StreamingHttpResponse(
        stream_iter,
        content_type=content_type,
        status=status,
    )
    response["X-Accel-Buffering"] = "no"
    for header_name, header_value in client_headers.items():
        response[header_name] = header_value
    return _finalize_timeshift_response(response)


def _score_pool_fingerprint(entry, client_ip, client_user_agent):
    """Score IP/UA overlap for fingerprint adoption (user and media pre-filtered)."""
    score = 0
    if entry.get("client_ip") and entry.get("client_ip") == client_ip:
        score += 5
    if entry.get("client_user_agent") and entry.get("client_user_agent") == client_user_agent:
        score += 3
    return score


# How long a client may keep the session-mint 301. Same bound as VOD: long
# enough for a programme, short enough that a stale session_id does not stick
# forever in a browser redirect cache.
CATCHUP_SESSION_REDIRECT_CACHE_SECONDS = 6 * 3600


def _redirect_with_session(request, session_id):
    """301 to the same catch-up URL with ``session_id`` in the query string.

    Client-cacheable (``private, max-age=...``) so later Range requests stay on
    this session. Auth remains on the Location (XC credentials or a native
    ``token``), so this redirect is never ``no-store``.
    """
    query_params = {k: request.GET.getlist(k) for k in request.GET}
    query_params["session_id"] = [session_id]
    redirect_url = f"{request.path}?{urlencode(query_params, doseq=True)}"
    return HttpResponse(
        status=301,
        headers={
            "Location": redirect_url,
            "Cache-Control": (
                f"private, max-age={CATCHUP_SESSION_REDIRECT_CACHE_SECONDS}"
            ),
        },
    )


def _redirect_with_new_session(request):
    return _redirect_with_session(request, mint_session_id())


_CatchupProviderTarget = namedtuple(
    "_CatchupProviderTarget",
    (
        "catchup_stream",
        "m3u_account",
        "profile",
        "stream_id_value",
        "provider_tz_name",
        "provider_timestamp",
    ),
)


def _prepare_catchup_stream_attempt(
    catchup_stream, *, timestamp, redis_client, reserve=True, profile=None,
):
    """Resolve one catch-up stream to a profile and provider timestamp.

    Shared by the proxy failover loop (default ``reserve=True``) and Redirect
    handoff (``reserve=False``, capacity check only). Defaults to reserving
    a slot, matching the historical proxy behaviour; Redirect opts out.

    Returns:
        ``(_CatchupProviderTarget, False)`` on success.
        ``(None, True)`` when the account is XC-usable but every profile is
        at capacity (or every reserve failed).
        ``(None, False)`` when the stream should be skipped (non-XC, missing
        stream_id, or no active default profile).

    When *reserve* is True, ``target.profile`` holds a reserved slot that the
    caller must release if the attempt does not keep streaming.
    """
    m3u_account = catchup_stream.m3u_account
    if m3u_account is None or m3u_account.account_type != "XC":
        return None, False

    stream_id_value = (catchup_stream.custom_properties or {}).get("stream_id")
    if stream_id_value is None:
        return None, False

    m3u_profiles = list(m3u_account.profiles.filter(is_active=True))
    default_profile = next((p for p in m3u_profiles if p.is_default), None)
    if default_profile is None and profile is None:
        logger.debug(
            "Timeshift: account %s has no active default profile, skipping",
            m3u_account.id,
        )
        return None, False
    timezone_profile = default_profile or profile
    profile_walk = [profile] if profile is not None else [default_profile] + [
        p for p in m3u_profiles if not p.is_default
    ]

    # Providers index archives in their own timezone (from server_info on auth).
    # Use the default profile's server_info even if a non-default profile wins
    # the capacity walk (same as the historical proxy path).
    provider_tz_name = None
    _server_info = (timezone_profile.custom_properties or {}).get("server_info") or {}
    if isinstance(_server_info, dict):
        provider_tz_name = _server_info.get("timezone")
    provider_timestamp = convert_timestamp_to_provider_tz(timestamp, provider_tz_name)

    selected_profile = None
    for profile in profile_walk:
        if redis_client is None:
            selected_profile = profile
            break
        if reserve:
            reserved, _count, reason = reserve_profile_slot(profile, redis_client)
            if reserved:
                selected_profile = profile
                break
            logger.info(
                "Timeshift: profile %s %s on account %s, trying next profile",
                profile.id, reason or "unavailable", m3u_account.id,
            )
        elif pool_has_capacity_for_profile(profile, redis_client):
            selected_profile = profile
            break
        else:
            logger.info(
                "Timeshift: profile %s at capacity on account %s, trying next",
                profile.id, m3u_account.id,
            )

    if selected_profile is None:
        logger.warning(
            "Timeshift: all profiles at capacity on account %s",
            m3u_account.id,
        )
        return None, True

    return (
        _CatchupProviderTarget(
            catchup_stream=catchup_stream,
            m3u_account=m3u_account,
            profile=selected_profile,
            stream_id_value=stream_id_value,
            provider_tz_name=provider_tz_name,
            provider_timestamp=provider_timestamp,
        ),
        False,
    )


def _select_catchup_redirect_url(
    catchup_streams, *, timestamp, duration_minutes, layout, redis_client, user=None,
):
    """Pick a capacity-ok catch-up stream and build one provider URL.

    Uses the same stream/profile walk as the proxy path, but only checks
    capacity (no slot reserve). URL layout mirrors the client's XC PATH vs
    QUERY request.
    """
    from apps.m3u.utils import get_allowed_m3u_profiles

    allowed_m3u_profiles = get_allowed_m3u_profiles(user)
    attempts = (
        (
            (catchup_stream, profile)
            for catchup_stream in catchup_streams
            for profile in allowed_m3u_profiles.get(catchup_stream.m3u_account_id, [])
        )
        if allowed_m3u_profiles is not None
        else ((catchup_stream, None) for catchup_stream in catchup_streams)
    )
    for catchup_stream, profile in attempts:
        target, _capacity_blocked = _prepare_catchup_stream_attempt(
            catchup_stream,
            timestamp=timestamp,
            redis_client=redis_client,
            reserve=False,
            profile=profile,
        )
        if target is None:
            continue

        try:
            server_url, xc_username, xc_password = get_transformed_credentials(
                target.m3u_account, target.profile
            )
        except Exception as exc:
            logger.warning(
                "Timeshift redirect: credentials failed for account %s: %s",
                target.m3u_account.id, exc,
            )
            continue
        if not (server_url and xc_username and xc_password):
            continue

        creds = TimeshiftCredentials(server_url, xc_username, xc_password)
        return build_timeshift_redirect_url(
            creds,
            target.stream_id_value,
            target.provider_timestamp,
            duration_minutes,
            layout,
        )

    return None


def _pool_entry_owned_by_user(entry, user_id):
    """True when *entry* is unclaimed or owned by *user_id*."""
    if not entry or not entry.get("profile_id"):
        return True
    owner = entry.get("user_id")
    if owner is None or owner == "":
        return False
    return str(owner) == str(user_id)


def _find_matching_pool_session(
    redis_client, *, media_id, user_id, client_ip, client_user_agent,
    channel_id=None, include_busy=False, fresh_session=False,
):
    """Find a pooled session for the same viewer.

    Prefers an exact *media_id* match, then any in-flight or idle session on
    the same channel so XC programme hops can recover a dropped ``session_id``.

    When *fresh_session* is True (request carries a new ``session_id`` with no
    pool entry yet), skip idle exact-media matches so a spurious reconnect to
    the same programme slot does not revive a session the player abandoned.
    Busy exact-media matches are kept for in-programme scrub preemption.
    """
    if redis_client is None:
        return None
    channel_prefix = f"{channel_id}_" if channel_id is not None else None
    matches = []
    try:
        cursor = 0
        while True:
            cursor, keys = redis_client.scan(
                cursor, match=TimeshiftRedisKeys.pool_scan_pattern(), count=100,
            )
            for key in keys:
                try:
                    data = redis_client.hgetall(key)
                    if not data:
                        continue
                    if not include_busy and _pool_entry_active(data):
                        continue
                    if str(data.get("user_id") or "") != str(user_id):
                        continue
                    stored_media = str(data.get("media_id") or "")
                    if stored_media == str(media_id):
                        exact_match = True
                    elif channel_prefix and stored_media.startswith(channel_prefix):
                        exact_match = False
                    else:
                        continue
                    if (
                        fresh_session
                        and exact_match
                        and not _pool_entry_active(data)
                    ):
                        continue
                    session_id = key.rsplit(":", 1)[-1]
                    score = _score_pool_fingerprint(
                        data, client_ip, client_user_agent,
                    )
                    if score >= _MATCH_SCORE_THRESHOLD:
                        last_activity = float(data.get("last_activity") or "0")
                        matches.append(
                            (session_id, score, last_activity, exact_match),
                        )
                except Exception as exc:
                    logger.debug("Timeshift pool scan skip %s: %s", key, exc)
            if cursor == 0:
                break
    except Exception as exc:
        logger.warning("Timeshift idle session search failed: %s", exc)
        return None

    if not matches:
        return None
    matches.sort(key=lambda item: (item[3], item[1], item[2]), reverse=True)
    best = matches[0][0]
    logger.debug(
        "Timeshift %s match: session=%s score=%s media=%s exact=%s",
        "pool" if include_busy else "idle",
        best, matches[0][1], media_id, matches[0][3],
    )
    return best


def _get_pool_entry(redis_client, session_id):
    if redis_client is None or not session_id:
        return {}
    try:
        return redis_client.hgetall(_pool_key(session_id)) or {}
    except Exception:
        return {}


def _snapshot_from_entry(entry):
    if not entry:
        return None
    busy = _pool_entry_active(entry)
    return {
        "entry": entry,
        "busy": busy,
        "serving_range": (entry.get("serving_range") or "none") if busy else None,
        "content_length": entry.get("content_length"),
    }


def _pool_snapshot(redis_client, session_id):
    """Single HGETALL view of pool state for request handling."""
    return _snapshot_from_entry(_get_pool_entry(redis_client, session_id))


def _store_pool_serving_range(redis_client, session_id, range_header):
    if redis_client is None or not session_id:
        return
    start = _parse_range_start(range_header)
    if not range_header:
        serving_range = "none"
    elif start == 0:
        serving_range = "start"
    else:
        serving_range = "range"
    try:
        redis_client.hset(_pool_key(session_id), "serving_range", serving_range)
    except Exception as exc:
        logger.debug("Timeshift pool serving_range store failed: %s", exc)


def _update_pool_position(
    redis_client, session_id, *, media_id, provider_timestamp, keep_archive=False,
):
    """Move a reused session's descriptor to the position actually served.

    When *keep_archive* is false this request opens a new provider file, so
    drop the cached CDN URL and sizes even if ``media_id`` already matched
    (a prior seek can update the id before the new file is stored).
    """
    if redis_client is None or not session_id:
        return
    key = _pool_key(session_id)
    try:
        with _pool_lock(redis_client, session_id):
            entry = redis_client.hgetall(key)
            if not entry:
                # Entry vanished (Redis restart/eviction): writing here would
                # resurrect a partial, TTL-less hash that wedges the session.
                return
            redis_client.hset(key, mapping={
                "media_id": str(media_id),
                "provider_timestamp": str(provider_timestamp),
            })
            if not keep_archive:
                redis_client.hdel(
                    key,
                    "content_length",
                    "serving_range",
                    "final_url",
                    "archive_anchor_ts",
                )
    except Exception as exc:
        logger.debug("Timeshift pool position update failed: %s", exc)


def _store_pool_content_length(redis_client, session_id, upstream_response):
    if redis_client is None or not session_id or upstream_response is None:
        return
    content_length = _extract_representation_length(upstream_response)
    if content_length is None:
        return
    try:
        redis_client.hset(
            _pool_key(session_id), "content_length", str(content_length),
        )
    except Exception as exc:
        logger.debug("Timeshift pool content_length store failed: %s", exc)


def _store_pool_final_url(redis_client, session_id, final_url):
    """Persist the post-redirect CDN URL for VOD-style reconnect reuse."""
    if redis_client is None or not session_id or not final_url:
        return
    try:
        redis_client.hset(_pool_key(session_id), "final_url", str(final_url))
    except Exception as exc:
        logger.debug("Timeshift pool final_url store failed: %s", exc)


def _store_pool_provider_user_agent(redis_client, session_id, user_agent):
    """Snapshot the resolved account User-Agent for this playback session."""
    if redis_client is None or not session_id:
        return
    key = _pool_key(session_id)
    try:
        if redis_client.exists(key):
            redis_client.hset(key, "provider_user_agent", str(user_agent or ""))
    except Exception as exc:
        logger.debug("Timeshift pool provider User-Agent store failed: %s", exc)


def _clear_pool_final_url(redis_client, session_id):
    if redis_client is None or not session_id:
        return
    try:
        redis_client.hdel(_pool_key(session_id), "final_url")
    except Exception as exc:
        logger.debug("Timeshift pool final_url clear failed: %s", exc)


def _pool_int_field(value):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, bytes):
            value = value.decode()
        return int(value)
    except (TypeError, ValueError):
        return None


def _ensure_pool_archive_anchor(
    redis_client, session_id, *, timestamp, force=False,
):
    """Remember the catch-up start that minted this session's CDN file."""
    if redis_client is None or not session_id or not timestamp:
        return
    key = _pool_key(session_id)
    try:
        if not force and redis_client.hget(key, "archive_anchor_ts"):
            return
        redis_client.hset(key, "archive_anchor_ts", str(timestamp))
    except Exception as exc:
        logger.debug("Timeshift pool archive anchor store failed: %s", exc)


def _archive_anchor_differs(descriptor, requested_timestamp):
    """True when this request's start is not the open archive's start.

    XC clients rebuild ``/timeshift/.../<new_start>/...`` and keep
    ``session_id``. A different start must open the provider again. The
    provider positions the archive. ``Content-Length`` is not a reliable map
    from time to bytes while a programme is still airing: some panels
    advertise the full window, others only the bytes written so far.

    False when the start matches, or when there is no anchor to compare.
    """
    if not descriptor or not requested_timestamp:
        return False
    anchor_raw = descriptor.get("archive_anchor_ts")
    if isinstance(anchor_raw, bytes):
        anchor_raw = anchor_raw.decode()
    requested_dt = parse_catchup_timestamp(requested_timestamp)
    anchor_dt = parse_catchup_timestamp(anchor_raw) if anchor_raw else None
    if requested_dt is None or anchor_dt is None:
        return False
    return abs((requested_dt - anchor_dt).total_seconds()) >= 1.0


def _pool_lock(redis_client, session_id, *, blocking_timeout=5):
    return redis_client.lock(
        TimeshiftRedisKeys.pool_lock(session_id),
        timeout=10,
        blocking_timeout=blocking_timeout,
    )


def _lock_still_held(lock):
    """False only when *lock* reports that its lease has run out."""
    owned = getattr(lock, "owned", None)
    if owned is None:
        return True
    try:
        return bool(owned())
    except Exception:
        return False


def _load_pool_profile(profile_id):
    """Profile row with the relations a slot reservation reads, or None if gone.

    Loaded before the pool lock is taken: reserving a slot reads the account and
    its server group, and a database lookup must not run while the lock is held.
    """
    try:
        return M3UAccountProfile.objects.select_related(
            "m3u_account__server_group",
        ).get(id=int(profile_id))
    except (M3UAccountProfile.DoesNotExist, TypeError, ValueError):
        return None


def _acquire_idle_pool_session(
    redis_client, session_id, *, user_id=None, handoff=False,
):
    """Take a hold on a pooled session; return ``(descriptor, profile, hold)``.

    Every stream holding an entry owns one ``hold:<token>`` field on it, and the
    entry owns a profile slot exactly while it has a hold. The stream that adds
    the first hold reserves the slot; later holders share it. So an idle entry
    always reserves a new slot, whether this is a plain reuse or a handoff after
    the previous stream already ended.

    When *handoff* is True this request may join an entry whose stream is still
    running (it is being displaced). Otherwise a running entry is refused.
    The caller passes the returned *hold* token back when it drops its hold.
    """
    if redis_client is None or not session_id:
        return None
    key = _pool_key(session_id)
    try:
        peek = redis_client.hgetall(key)
        if not peek or not peek.get("profile_id"):
            return None
        if user_id is not None and not _pool_entry_owned_by_user(peek, user_id):
            return None
        if _pool_entry_active(peek) and not handoff:
            return None
        profile = _load_pool_profile(peek["profile_id"])
    except Exception as exc:
        logger.warning("Timeshift pool acquire failed for %s: %s", session_id, exc)
        return None
    if profile is None:
        # The entry's profile row is gone. Drop the entry once nothing holds it.
        _discard_idle_pool_session(redis_client, session_id)
        return None

    hold = secrets.token_hex(8)
    result = None
    try:
        with _pool_lock(redis_client, session_id) as lock:
            data = redis_client.hgetall(key)
            if str(data.get("profile_id") or "") != str(profile.id):
                return None
            if user_id is not None and not _pool_entry_owned_by_user(data, user_id):
                return None
            active = _pool_entry_active(data)
            if active and not handoff:
                return None
            reserved_here = False
            if not active:
                reserved, _count, _reason = reserve_profile_slot(profile, redis_client)
                if not reserved:
                    return None
                reserved_here = True
            if not _lock_still_held(lock):
                # The lease ran out while this ran, so the state read above may
                # be stale: the stream it showed running can have ended and
                # freed the slot. Recording a hold on it would leave the hold
                # without a slot, so back out instead.
                logger.warning(
                    "Timeshift pool lock for %s expired before the hold was "
                    "recorded", session_id,
                )
                if reserved_here:
                    _release_pool_profile_slot(redis_client, profile.id)
                return None
            try:
                pipe = redis_client.pipeline(transaction=True)
                pipe.hset(key, mapping={
                    _hold_field(hold): "1",
                    "last_activity": str(time.time()),
                })
                pipe.expire(key, _POOL_ENTRY_TTL)
                pipe.execute()
            except Exception:
                # The reply can be lost after Redis committed, so look before
                # deciding. A slot freed under a hold that did land would be
                # taken from another stream, so when unsure keep it reserved.
                recorded = _hold_recorded(redis_client, key, hold)
                if recorded is False:
                    if reserved_here:
                        _release_pool_profile_slot(redis_client, profile.id)
                    raise
                if recorded is None:
                    logger.error(
                        "Timeshift hold on %s could not be confirmed, so its "
                        "profile slot is left reserved", session_id,
                    )
                    raise
                logger.warning(
                    "Timeshift hold on %s was recorded although Redis reported "
                    "an error, keeping it", session_id,
                )
            result = (dict(data), profile, hold)
    except Exception as exc:
        logger.warning("Timeshift pool acquire failed for %s: %s", session_id, exc)
    return result


def _create_pool_session(
    redis_client,
    *,
    session_id,
    media_id,
    user_id,
    client_ip,
    client_user_agent,
    account_id,
    profile_id,
    stream_id,
    dispatcharr_stream_id,
    provider_timestamp,
    provider_tz_name=None,
):
    """Register an already-reserved slot for this client session.

    The new entry starts with one hold, the creating stream's. Returns that
    hold's token, or ``None`` when the entry could not be created, in which case
    the caller still owns the reserved slot and must release it. If Redis
    errors out and the write cannot be confirmed either way, the entry is
    treated as created: freeing the slot under an entry that exists would take
    it from another stream, while keeping it reserved only leaks it.
    """
    if redis_client is None or not session_id:
        return None
    key = _pool_key(session_id)
    now = str(time.time())
    hold = secrets.token_hex(8)
    created = False
    try:
        with _pool_lock(redis_client, session_id) as lock:
            if redis_client.exists(key):
                return None
            if not _lock_still_held(lock):
                return None
            pipe = redis_client.pipeline(transaction=True)
            pipe.hset(key, mapping={
                "media_id": str(media_id),
                "user_id": str(user_id),
                "client_ip": str(client_ip or ""),
                "client_user_agent": str(client_user_agent or ""),
                "account_id": str(account_id),
                "profile_id": str(profile_id),
                "stream_id": str(stream_id),
                "dispatcharr_stream_id": str(dispatcharr_stream_id),
                "provider_timestamp": str(provider_timestamp),
                "provider_tz_name": str(provider_tz_name or ""),
                _hold_field(hold): "1",
                "last_activity": now,
            })
            pipe.expire(key, _POOL_ENTRY_TTL)
            pipe.execute()
            created = True
    except Exception as exc:
        logger.warning("Timeshift pool create failed for %s: %s", session_id, exc)
        if not created and _hold_recorded(redis_client, key, hold) is not False:
            created = True
    return hold if created else None


_active_upstream_lock = threading.Lock()
_active_upstreams = {}


def _active_upstream_key(virtual_channel_id, client_id):
    return f"{virtual_channel_id}:{client_id}"


def _register_active_upstream(virtual_channel_id, client_id, upstream):
    if not virtual_channel_id or not client_id or upstream is None:
        return
    key = _active_upstream_key(virtual_channel_id, client_id)
    with _active_upstream_lock:
        _active_upstreams[key] = upstream


def _unregister_active_upstream(virtual_channel_id, client_id):
    if not virtual_channel_id or not client_id:
        return
    key = _active_upstream_key(virtual_channel_id, client_id)
    with _active_upstream_lock:
        _active_upstreams.pop(key, None)


def _close_active_upstream(virtual_channel_id, client_id):
    """Close an in-worker upstream socket so a scrub preempt unblocks immediately."""
    if not virtual_channel_id or not client_id:
        return
    key = _active_upstream_key(virtual_channel_id, client_id)
    with _active_upstream_lock:
        upstream = _active_upstreams.pop(key, None)
    if upstream is None:
        return
    try:
        upstream.close()
    except Exception:
        pass


def _iter_upstream_with_stop(
    upstream,
    chunk_size,
    redis_client,
    stop_key,
    stream_generation,
    peek_data=None,
    *,
    inactivity_timeout=_STREAM_READ_INACTIVITY_SECONDS,
):
    """Yield upstream bytes, polling the stop key before each blocking read."""
    last_data_at = time.time()
    if peek_data:
        should_stop, _ = _stream_stop_requested(
            redis_client, stop_key, stream_generation,
        )
        if should_stop:
            try:
                upstream.close()
            except Exception:
                pass
            return
        last_data_at = time.time()
        yield peek_data
    raw = upstream.raw
    while True:
        if (
            inactivity_timeout is not None
            and time.time() - last_data_at >= inactivity_timeout
        ):
            logger.info(
                "Timeshift upstream inactive for %ss, closing stream",
                inactivity_timeout,
            )
            try:
                upstream.close()
            except Exception:
                pass
            break
        should_stop, _ = _stream_stop_requested(
            redis_client, stop_key, stream_generation,
        )
        if should_stop:
            try:
                upstream.close()
            except Exception:
                pass
            break
        try:
            chunk = raw.read(chunk_size)
        except requests.exceptions.ReadTimeout:
            # Per-chunk read timeout: loop back to check stop (live-proxy pattern).
            continue
        except Exception:
            break
        if not chunk:
            break
        last_data_at = time.time()
        yield chunk


def _release_pool_profile_slot(redis_client, profile_id):
    """Give one profile slot back.

    Returns whether the counter update landed. A failure is logged and
    swallowed: callers record the pool change first, so a failure leaks the
    slot instead of freeing one that another stream still holds.
    """
    if profile_id in (None, ""):
        return False
    try:
        released = release_profile_slot(int(profile_id), redis_client)
    except Exception as exc:
        logger.warning(
            "Timeshift slot release failed for profile %s: %s", profile_id, exc
        )
        return False
    if not released:
        logger.error(
            "Timeshift slot release for profile %s did not land; the slot may "
            "stay reserved until restart",
            profile_id,
        )
    return bool(released)


def _drop_hold(redis_client, key, field, *, last, discard, lock=None):
    """Remove one hold field, and on the last hold idle or delete the entry.

    One transaction, so the entry never shows a hold without its idle state.
    Redis can error out after committing, so a failure is resolved by reading
    the field back, and the write is retried only while the hold is still
    there. Returns True once the hold is gone.

    A retry stops if *lock* is no longer owned: another request may already
    be changing the entry, and a late drop must not rewrite that state.
    """
    for _attempt in range(_POOL_RELEASE_ATTEMPTS):
        if lock is not None and not _lock_still_held(lock):
            try:
                if redis_client.hget(key, field) is None:
                    return True
            except Exception:
                pass
            return False
        try:
            pipe = redis_client.pipeline(transaction=True)
            if last and discard:
                pipe.delete(key)
            else:
                pipe.hdel(key, field)
                pipe.hset(key, "last_activity", str(time.time()))
                if last:
                    pipe.expire(key, _POOL_IDLE_TTL)
            pipe.execute()
            return True
        except Exception as exc:
            try:
                if redis_client.hget(key, field) is None:
                    return True
            except Exception:
                pass
            logger.warning("Timeshift hold release attempt failed for %s: %s", key, exc)
    return False


def _release_pool_session(redis_client, session_id, hold, *, discard_if_idle=False):
    """Drop one stream's hold on a pooled session; the last hold frees the slot.

    Only *hold*, the token this stream was given, is touched. A hold that is
    already gone (released before, or the entry was discarded and recreated)
    is ignored, so a repeated or late release can never free a slot that
    another stream is using. The slot is freed after the hold is recorded as
    dropped, and under the pool lock so a request that finds the entry idle can
    reserve it again without waiting on this release.

    With *discard_if_idle* the entry is deleted instead of left idle when this
    was the last hold, for an attempt that failed and should not be reused.
    """
    if redis_client is None or not session_id or not hold:
        return
    key = _pool_key(session_id)
    field = _hold_field(hold)
    try:
        with _pool_lock(
            redis_client, session_id,
            blocking_timeout=_POOL_RELEASE_LOCK_WAIT_SECONDS,
        ) as lock:
            data = redis_client.hgetall(key)
            if field not in data:
                return
            if not _lock_still_held(lock):
                logger.error(
                    "Timeshift hold on %s was not released because the pool "
                    "lock expired, so its profile slot stays reserved",
                    session_id,
                )
                return
            last = _pool_active_streams(data) == 1
            if not _drop_hold(
                redis_client, key, field, last=last, discard=discard_if_idle,
                lock=lock,
            ):
                logger.error(
                    "Timeshift hold on %s could not be released, so its profile "
                    "slot stays reserved", session_id,
                )
                return
            if last:
                if not _lock_still_held(lock):
                    logger.error(
                        "Timeshift hold on %s was dropped after the pool lock "
                        "expired, so its profile slot stays reserved",
                        session_id,
                    )
                    return
                _release_pool_profile_slot(redis_client, data.get("profile_id"))
    except Exception as exc:
        logger.error(
            "Timeshift pool release failed for %s, its profile slot may stay "
            "reserved: %s", session_id, exc,
        )


def _refresh_pool_session_ttl(redis_client, session_id):
    """Extend pool metadata TTL while a session is actively streaming."""
    if redis_client is None or not session_id:
        return
    key = _pool_key(session_id)
    try:
        fields = redis_client.hkeys(key)
        if not fields:
            return
        ttl = _POOL_ENTRY_TTL if _pool_active_streams(fields) else _POOL_IDLE_TTL
        pipe = redis_client.pipeline(transaction=False)
        pipe.hset(key, "last_activity", str(time.time()))
        pipe.expire(key, ttl)
        pipe.execute()
    except Exception as exc:
        logger.debug("Timeshift pool TTL refresh failed: %s", exc)


def _refresh_active_session_redis_ttl(
    redis_client, session_id, programme_vid=None,
):
    """Keep pool, stream generation, and API session auth alive during playback."""
    if redis_client is None or not session_id:
        return
    _refresh_pool_session_ttl(redis_client, session_id)
    if programme_vid:
        gen_key = _stream_generation_key(programme_vid, session_id)
        try:
            if redis_client.exists(gen_key):
                redis_client.expire(gen_key, _POOL_ENTRY_TTL)
        except Exception as exc:
            logger.debug("Timeshift stream generation TTL refresh failed: %s", exc)
    if catchup_session_exists(session_id, redis_client=redis_client):
        from .sessions import touch_catchup_session
        touch_catchup_session(session_id, redis_client=redis_client)


def _discard_idle_pool_session(redis_client, session_id):
    """Delete a pool entry only while no stream holds it.

    An idle entry owns no profile slot, so nothing is released. An entry some
    stream still holds is left alone: its holders release it themselves.
    """
    if redis_client is None or not session_id:
        return
    key = _pool_key(session_id)
    try:
        with _pool_lock(redis_client, session_id) as lock:
            if not _lock_still_held(lock):
                return
            if not _pool_entry_active(redis_client.hkeys(key)):
                redis_client.delete(key)
    except Exception as exc:
        logger.warning("Timeshift idle pool discard failed for %s: %s", session_id, exc)


def _make_release_once(redis_client, session_id, hold):
    """Return a callback that drops this stream's hold on the pool exactly once.

    The hold is dropped at most once however many paths reach the callback (a
    failed attempt, the stream generator, the response-close backup). The guard
    is locked because those paths can run on different threads. The callback
    takes ``discard_if_idle`` for a failed attempt, see ``_release_pool_session``.
    """
    state = {"done": False}
    state_lock = threading.Lock()

    def _release(*, discard_if_idle=False):
        with state_lock:
            if state["done"]:
                return
            state["done"] = True
        _release_pool_session(
            redis_client, session_id, hold, discard_if_idle=discard_if_idle,
        )

    return _release


def _stream_generation_key(virtual_channel_id, client_id):
    return TimeshiftRedisKeys.stream_generation(virtual_channel_id, client_id)


def _current_stream_generation(redis_client, virtual_channel_id, client_id):
    if redis_client is None:
        return 0
    try:
        gen = redis_client.get(_stream_generation_key(virtual_channel_id, client_id))
        return int(gen) if gen else 0
    except (TypeError, ValueError):
        return 0


def _allocate_stream_generation(redis_client, virtual_channel_id, client_id):
    if redis_client is None:
        return 1
    key = _stream_generation_key(virtual_channel_id, client_id)
    try:
        generation = int(redis_client.incr(key))
        redis_client.expire(key, _POOL_ENTRY_TTL)  # Refreshed on each seek/new stream.
        try:
            redis_client.delete(
                TimeshiftRedisKeys.client_stop(virtual_channel_id, client_id),
            )
        except Exception:
            pass
        return generation
    except Exception:
        return 1


def _cleanup_stream_generation(redis_client, virtual_channel_id, client_id):
    """Delete the per-programme generation counter once a viewer is gone."""
    if redis_client is None or not virtual_channel_id or not client_id:
        return
    try:
        redis_client.delete(_stream_generation_key(virtual_channel_id, client_id))
    except Exception as exc:
        logger.debug("Timeshift stream generation cleanup failed: %s", exc)


def _cleanup_all_stream_generations(redis_client, client_id):
    """Drop every programme-scoped generation counter for one viewer."""
    if redis_client is None or not client_id:
        return
    pattern = TimeshiftRedisKeys.stream_generation_scan_pattern(client_id)
    try:
        cursor = 0
        while True:
            cursor, keys = redis_client.scan(cursor, match=pattern, count=100)
            if keys:
                redis_client.delete(*keys)
            if cursor == 0:
                break
    except Exception as exc:
        logger.debug("Timeshift stream generation scan cleanup failed: %s", exc)


def _set_client_stop(redis_client, virtual_channel_id, client_id, reason):
    if redis_client is None:
        return
    stop_key = TimeshiftRedisKeys.client_stop(virtual_channel_id, client_id)
    if reason == _STOP_REASON_REUSE:
        try:
            gen = redis_client.get(_stream_generation_key(virtual_channel_id, client_id))
            cancel_through = int(gen) if gen else 1
        except (TypeError, ValueError):
            cancel_through = 1
        redis_client.setex(stop_key, 60, str(cancel_through))
    else:
        redis_client.setex(stop_key, 60, reason)


def _stream_stop_requested(redis_client, stop_key, stream_generation):
    """Return ``(should_stop, stopped_for_reuse)`` for this stream generation."""
    if redis_client is None or not stop_key:
        return False, False
    try:
        value = redis_client.get(stop_key)
    except Exception:
        return False, False
    if value is None:
        return False, False
    if isinstance(value, bytes):
        value = value.decode()
    if value == _STOP_REASON_REUSE:
        return True, True
    if value.isdigit():
        cancel_through = int(value)
        return stream_generation <= cancel_through, True
    if value in _TERMINAL_STOP_REASONS:
        return True, False
    return False, False


def _session_has_active_timeshift_stream(user, session_id):
    """True when *session_id* still has a registered timeshift stats client."""
    if user is None or not session_id:
        return False
    try:
        for conn in get_user_active_connections(user.id):
            if conn.get("type") != "timeshift":
                continue
            if conn.get("client_id") == session_id:
                return True
    except Exception:
        return False
    return False


def _preempt_playback_streams(redis_client, session_id, user):
    """Stop in-flight streams for this client session only."""
    if redis_client is None or not session_id or user is None:
        return
    try:
        for conn in get_user_active_connections(user.id):
            if conn.get("type") != "timeshift":
                continue
            if conn.get("client_id") != session_id:
                continue
            conn_media_id = str(conn.get("media_id") or "")
            old_client_id = conn.get("client_id")
            stop_target = _timeshift_stop_channel_id(
                redis_client, conn_media_id, old_client_id,
            )
            logger.debug(
                "Timeshift preempt: stopping client %s on %s for reuse",
                old_client_id, stop_target,
            )
            _set_client_stop(
                redis_client, stop_target, old_client_id, _STOP_REASON_REUSE,
            )
            _close_active_upstream(stop_target, old_client_id)
    except Exception as exc:
        logger.warning("Timeshift preempt failed: %s", exc)


def _terminate_previous_timeshift_sessions(
    redis_client, user, channel_id, current_media_id, current_session_id,
):
    """Displace this user's other catch-up positions on the same channel."""
    if redis_client is None or user is None:
        return
    channel_prefix = f"{channel_id}_"
    displaced = False
    try:
        for conn in get_user_active_connections(user.id):
            if conn.get("type") != "timeshift":
                continue
            conn_media_id = str(conn.get("media_id") or "")
            old_client_id = conn.get("client_id")
            if conn.get("client_id") == current_session_id:
                # Programme hops for the same session are handled by pool
                # displacement; stats stay on the stable per-session channel id.
                continue
            if not conn_media_id.startswith(channel_prefix):
                continue
            if conn_media_id.startswith(f"{current_media_id}_") or conn_media_id == current_media_id:
                continue
            stats_channel_id = make_stats_channel_id(channel_id, old_client_id)
            logger.info(
                "Timeshift takeover: displacing session %s on %s",
                old_client_id, stats_channel_id,
            )
            stop_target = _timeshift_stop_channel_id(
                redis_client, stats_channel_id, old_client_id,
                fallback=conn_media_id,
            )
            _unregister_stats_client(redis_client, stats_channel_id, old_client_id)
            displaced = True
            _set_client_stop(
                redis_client, stop_target, old_client_id, _STOP_REASON_HOP,
            )
        if displaced:
            _trigger_timeshift_stats_update(redis_client)
    except Exception as exc:
        logger.warning("Timeshift takeover check failed: %s", exc)


def _attempt_timeshift_stream(
    *,
    m3u_account,
    profile,
    stream_id_value,
    provider_timestamp,
    provider_tz_name,
    duration_minutes,
    channel,
    safe_ts,
    timestamp,
    client_id,
    client_ip,
    client_user_agent,
    range_header,
    channel_logo_id,
    user,
    redis_client,
    debug,
    release_cb=None,
    pool_session_id=None,
    stats_stream_id=None,
    stream_stats=None,
    final_url=None,
):
    """Build the provider URL set for one (account, profile, stream) and stream it."""
    server_url, xc_username, xc_password = get_transformed_credentials(
        m3u_account, profile
    )
    if not (server_url and xc_username and xc_password):
        return HttpResponse(
            "Credential transform failed for selected M3U profile",
            status=503,
        )
    creds = TimeshiftCredentials(server_url, xc_username, xc_password)
    candidate_urls = build_timeshift_candidate_urls(
        creds, stream_id_value, provider_timestamp, duration_minutes
    )

    try:
        user_agent = m3u_account.get_user_agent_string()
    except Exception:
        user_agent = dispatcharr_user_agent()
    _store_pool_provider_user_agent(
        redis_client, pool_session_id, user_agent,
    )

    virtual_channel_id = make_virtual_channel_id(
        channel.id, safe_ts, stream_id_value,
    )
    stats_channel_id = make_stats_channel_id(channel.id, client_id)

    if debug:
        logger.debug(
            "Timeshift attempt: channel=%s ts=%s (provider tz=%s -> %s) "
            "account=%s profile=%s provider_sid=%s vid=%s client=%s range=%s "
            "cdn=%s",
            channel.name, timestamp, provider_tz_name, provider_timestamp,
            m3u_account.id, profile.id, stream_id_value,
            virtual_channel_id, client_id, range_header or "(none)",
            "cached" if final_url else "portal",
        )

    return _stream_from_provider(
        candidate_urls=candidate_urls,
        user_agent=user_agent,
        range_header=range_header,
        virtual_channel_id=virtual_channel_id,
        stats_channel_id=stats_channel_id,
        client_id=client_id,
        client_ip=client_ip,
        client_user_agent=client_user_agent,
        user=user,
        channel_display_name=channel.name,
        timestamp_utc=timestamp,
        channel_logo_id=channel_logo_id,
        m3u_profile_id=profile.id,
        debug=debug,
        account_id=m3u_account.id,
        redis_client=redis_client,
        release_cb=release_cb,
        pool_session_id=pool_session_id,
        channel_id=channel.id,
        channel_uuid=channel.uuid,
        stats_stream_id=stats_stream_id,
        stream_stats=stream_stats,
        duration_minutes=duration_minutes,
        final_url=final_url,
    )


def _stream_reused_session(
    redis_client,
    *,
    session_id,
    descriptor,
    profile,
    release_cb,
    channel,
    media_id,
    safe_ts,
    timestamp,
    duration_minutes,
    client_id,
    client_ip,
    client_user_agent,
    range_header,
    channel_logo_id,
    user,
    debug,
):
    """Stream a pooled session this request just took a hold on.

    *release_cb* drops that hold. A streaming response drops it when the stream
    ends; for any other outcome, including ``None`` when the pooled account no
    longer exists, and for an exception, the caller drops it.
    """
    try:
        m3u_account = M3UAccount.objects.select_related("user_agent").get(
            id=int(descriptor["account_id"])
        )
    except (M3UAccount.DoesNotExist, ValueError, TypeError):
        return None

    # Serve the requested position, not the pool entry's original anchor.
    provider_tz_name = descriptor.get("provider_tz_name") or None
    if provider_tz_name:
        provider_tz_name = str(provider_tz_name)
    if not provider_tz_name:
        server_info = (profile.custom_properties or {}).get("server_info") or {}
        if isinstance(server_info, dict):
            provider_tz_name = server_info.get("timezone")
    provider_timestamp = convert_timestamp_to_provider_tz(timestamp, provider_tz_name)

    prior_media_id = descriptor.get("media_id")
    if isinstance(prior_media_id, bytes):
        prior_media_id = prior_media_id.decode()
    media_changed = str(prior_media_id or "") != str(media_id)

    raw_final_url = descriptor.get("final_url")
    if isinstance(raw_final_url, bytes):
        raw_final_url = raw_final_url.decode()

    if media_changed or _archive_anchor_differs(descriptor, timestamp):
        # New start: mint a fresh portal/CDN URL. Retargeting an old CDN token
        # onto a new start path often still serves the prior programme (the
        # token is bound to the archive that minted it).
        keep_archive = False
        final_url = None
        if debug:
            logger.debug(
                "Timeshift session re-anchor: session=%s %s -> %s "
                "(new start, portal)",
                session_id, prior_media_id, media_id,
            )
    else:
        keep_archive = True
        final_url = raw_final_url or None

    _update_pool_position(
        redis_client, session_id,
        media_id=media_id, provider_timestamp=provider_timestamp,
        keep_archive=keep_archive,
    )

    raw_stream_id = descriptor.get("dispatcharr_stream_id")
    if isinstance(raw_stream_id, bytes):
        raw_stream_id = raw_stream_id.decode()
    stats_stream_id = None
    if raw_stream_id:
        try:
            stats_stream_id = int(raw_stream_id)
        except (TypeError, ValueError):
            stats_stream_id = None

    return _attempt_timeshift_stream(
        m3u_account=m3u_account,
        profile=profile,
        stream_id_value=descriptor["stream_id"],
        provider_timestamp=provider_timestamp,
        provider_tz_name=provider_tz_name,
        duration_minutes=duration_minutes,
        channel=channel,
        safe_ts=safe_ts,
        timestamp=timestamp,
        client_id=client_id,
        client_ip=client_ip,
        client_user_agent=client_user_agent,
        range_header=range_header,
        channel_logo_id=channel_logo_id,
        user=user,
        redis_client=redis_client,
        debug=debug,
        release_cb=release_cb,
        pool_session_id=session_id,
        stats_stream_id=stats_stream_id,
        final_url=final_url,
    )


class _SlotReleasingStream:
    """Iterator wrapper that closes the generator when WSGI closes the response."""

    def __init__(self, generator, on_close):
        self._generator = generator
        self._on_close = on_close

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._generator)

    def close(self):
        try:
            self._generator.close()
        finally:
            self._on_close()  # Backup if generator finally never ran.


def _register_stats_client(
    redis_client,
    stats_channel_id,
    client_id,
    client_ip,
    client_user_agent,
    user,
    *,
    channel_display_name,
    timestamp_utc,
    primary_url,
    channel_logo_id=None,
    m3u_profile_id=None,
    programme_vid=None,
    channel_id,
    channel_uuid,
    stats_stream_id=None,
    stream_stats=None,
    range_start=None,
    representation_length=None,
    programme_duration_secs=None,
    emit_stats_update=False,
):
    """Write Redis keys so catch-up viewers appear on ``/stats``."""
    if redis_client is None:
        return
    _cancel_stats_disconnect_grace(redis_client, stats_channel_id, client_id)
    client_set_key = TimeshiftRedisKeys.clients(stats_channel_id)
    client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
    metadata_key = TimeshiftRedisKeys.channel_metadata(stats_channel_id)
    now = str(time.time())
    try:
        existing_connected_at = redis_client.hget(client_key, "connected_at")
        existing_init_time = redis_client.hget(
            metadata_key, ChannelMetadataField.INIT_TIME,
        )
        existing_programme_start = redis_client.hget(client_key, "programme_start")
        existing_position_anchor = redis_client.hget(client_key, "position_anchor_at")
        existing_playback_base = redis_client.hget(client_key, "playback_base_secs")
        existing_programme_vid = redis_client.hget(client_key, "programme_vid")
    except Exception:
        existing_connected_at = None
        existing_init_time = None
        existing_programme_start = None
        existing_position_anchor = None
        existing_playback_base = None
        existing_programme_vid = None
    if isinstance(existing_programme_vid, bytes):
        existing_programme_vid = existing_programme_vid.decode()
    notify_stats_update = existing_connected_at is None
    if (
        programme_vid
        and existing_programme_vid
        and programme_vid != existing_programme_vid
    ):
        notify_stats_update = True
        _cleanup_stream_generation(redis_client, existing_programme_vid, client_id)
    playback_base_secs, position_anchor_at = resolve_stats_playback_fields(
        timestamp_utc=timestamp_utc,
        existing_programme_start=existing_programme_start,
        existing_position_anchor=existing_position_anchor,
        existing_playback_base=existing_playback_base,
        range_start=range_start,
        representation_length=representation_length,
        programme_duration_secs=programme_duration_secs,
        now=now,
    )
    client_payload = {
        "user_agent": client_user_agent or "unknown",
        "ip_address": client_ip,
        "connected_at": existing_connected_at or now,
        "last_active": now,
        "user_id": str(user.id) if user is not None else "0",
        "username": user.username if user is not None else "unknown",
        "programme_start": timestamp_utc,
        "position_anchor_at": position_anchor_at,
    }
    if playback_base_secs is not None:
        client_payload["playback_base_secs"] = str(playback_base_secs)
    if programme_vid:
        client_payload["programme_vid"] = programme_vid
    metadata_payload = {
        ChannelMetadataField.STATE: ChannelState.ACTIVE,
        ChannelMetadataField.INIT_TIME: existing_init_time or now,
        ChannelMetadataField.CHANNEL_ID: str(channel_id),
        ChannelMetadataField.CHANNEL_UUID: str(channel_uuid),
        ChannelMetadataField.CHANNEL_NAME: channel_display_name or "Timeshift",
        ChannelMetadataField.STREAM_NAME: f"Catch-up @ {timestamp_utc} UTC" if timestamp_utc else "Catch-up",
        ChannelMetadataField.URL: _redact_url(primary_url) if primary_url else "",
    }
    if channel_logo_id is not None:
        metadata_payload[ChannelMetadataField.LOGO_ID] = str(channel_logo_id)
    if m3u_profile_id is not None:
        metadata_payload[ChannelMetadataField.M3U_PROFILE] = str(m3u_profile_id)
    seed_stream_stats_metadata(
        redis_client,
        metadata_key,
        metadata_payload,
        stats_stream_id=stats_stream_id,
        stream_stats=stream_stats,
    )
    try:
        pipe = redis_client.pipeline(transaction=False)
        pipe.hset(client_key, mapping=client_payload)
        if playback_base_secs is None:
            pipe.hdel(client_key, "playback_base_secs")
        # Fresh proxy reanchor clears client-reported pause; EOF probes keep
        # the prior anchor and therefore leave ``paused`` alone.
        if str(position_anchor_at) == str(now):
            pipe.hdel(client_key, "paused")
        pipe.expire(client_key, CLIENT_TTL_SECONDS)
        pipe.sadd(client_set_key, client_id)
        pipe.expire(client_set_key, CLIENT_TTL_SECONDS)
        pipe.hset(metadata_key, mapping=metadata_payload)
        pipe.expire(metadata_key, CLIENT_TTL_SECONDS)
        pipe.execute()
        if emit_stats_update and notify_stats_update:
            _trigger_timeshift_stats_update(redis_client)
    except Exception as exc:
        logger.warning("Timeshift stats register failed: %s", exc)


def _heartbeat_stats_client(
    redis_client, stats_channel_id, client_id, bytes_delta=0, *,
    pool_session_id=None, programme_vid=None,
):
    if redis_client is None:
        return
    client_set_key = TimeshiftRedisKeys.clients(stats_channel_id)
    client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
    metadata_key = TimeshiftRedisKeys.channel_metadata(stats_channel_id)
    try:
        if not redis_client.exists(client_key):
            return
        _complete_expired_stats_grace(redis_client, stats_channel_id, client_id)
        pipe = redis_client.pipeline(transaction=False)
        pipe.hset(client_key, "last_active", str(time.time()))
        pipe.expire(client_key, CLIENT_TTL_SECONDS)
        pipe.expire(client_set_key, CLIENT_TTL_SECONDS)
        if bytes_delta > 0:
            pipe.hincrby(metadata_key, ChannelMetadataField.TOTAL_BYTES, bytes_delta)
        pipe.expire(metadata_key, CLIENT_TTL_SECONDS)
        pipe.execute()
        if programme_vid is None:
            programme_vid = redis_client.hget(client_key, "programme_vid")
            if isinstance(programme_vid, bytes):
                programme_vid = programme_vid.decode()
        _refresh_active_session_redis_ttl(
            redis_client, pool_session_id or client_id, programme_vid,
        )
    except Exception as exc:
        logger.debug("Timeshift stats heartbeat failed: %s", exc)


def _unregister_stats_client(redis_client, stats_channel_id, client_id):
    if redis_client is None:
        return
    client_set_key = TimeshiftRedisKeys.clients(stats_channel_id)
    client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, client_id)
    metadata_key = TimeshiftRedisKeys.channel_metadata(stats_channel_id)
    try:
        redis_client.srem(client_set_key, client_id)
        redis_client.delete(client_key)
        if (redis_client.scard(client_set_key) or 0) == 0:
            redis_client.delete(client_set_key)
            redis_client.delete(metadata_key)
    except Exception as exc:
        logger.warning("Timeshift stats unregister failed: %s", exc)


def _open_upstream(url, user_agent, range_header, *, allow_redirects=True):
    """Open upstream HTTP.

    Portal URLs need ``allow_redirects=True`` (XC → CDN). Cached CDN
    ``final_url`` values use ``allow_redirects=False`` so reconnects do not
    mint a new provider timeshift lock/token.
    """
    # identity: raw peek bytes are not gzip-transparent.
    headers = {
        "Accept": ACCEPT_MPEGTS,
        "Accept-Encoding": "identity",
    }
    if user_agent:
        headers["User-Agent"] = user_agent
    if range_header:
        headers["Range"] = range_header
    return requests.get(
        url,
        headers=headers,
        stream=True,
        timeout=(
            ConfigHelper.connection_timeout(),
            ConfigHelper.chunk_timeout(),
        ),
        allow_redirects=allow_redirects,
    )


_FORMAT_CACHE_TTL = 3600  # 1 hour


def _get_cached_format_index(account_id):
    """Index of the URL shape that last worked for this account, or None."""
    if account_id is None:
        return None
    return cache.get(TimeshiftRedisKeys.format_cache(account_id))


def _set_cached_format_index(account_id, index):
    if account_id is None:
        return
    cache.set(TimeshiftRedisKeys.format_cache(account_id), index, _FORMAT_CACHE_TTL)


def _passthrough_response(status, content_range=None):
    """A terminal response handed straight to the client (no streaming).

    Marked so the failover loop and reuse path return it verbatim instead of
    cascading other URL shapes or failing over to another provider.
    """
    response = HttpResponse(status=status)
    if content_range:
        response["Content-Range"] = content_range
    response["Accept-Ranges"] = "bytes"
    response.timeshift_passthrough = True
    return response


def _stream_from_provider(
    *,
    candidate_urls,
    user_agent,
    range_header,
    virtual_channel_id,
    stats_channel_id=None,
    client_id,
    client_ip,
    client_user_agent,
    user,
    channel_display_name,
    timestamp_utc,
    channel_logo_id,
    m3u_profile_id,
    debug,
    account_id=None,
    redis_client=None,
    release_cb=None,
    pool_session_id=None,
    channel_id=None,
    channel_uuid=None,
    stats_stream_id=None,
    stream_stats=None,
    duration_minutes=None,
    final_url=None,
):
    """Try each upstream URL until one returns streamable MPEG-TS.

    When ``final_url`` is set (cached post-redirect CDN URL from a prior
    request in this session), try it first with redirects disabled (same
    pattern as VOD) so Range reconnects do not mint a new portal token.

    Sets ``timeshift_decisive`` on auth/ban-class failures (401/403/406) so the
    failover loop skips the rest of that account's streams. ``release_cb`` drops
    this request's hold when the streaming response is closed; the provider slot
    is freed only when the last hold on the pool ends.
    """
    chunk_size = max(ConfigHelper.chunk_size(), 262144)
    if release_cb is None:
        release_cb = lambda **_kwargs: None  # noqa: E731
    if stats_channel_id is None:
        stats_channel_id = virtual_channel_id

    cached_index = _get_cached_format_index(account_id)
    if cached_index is not None and 0 <= cached_index < len(candidate_urls):
        ordered_urls = [candidate_urls[cached_index]] + [
            u for i, u in enumerate(candidate_urls) if i != cached_index
        ]
        original_indices = [cached_index] + [
            i for i in range(len(candidate_urls)) if i != cached_index
        ]
    else:
        ordered_urls = list(candidate_urls)
        original_indices = list(range(len(candidate_urls)))

    # (url, allow_redirects, cached_final, format_index_or_None)
    attempts = []
    if final_url:
        attempts.append((final_url, False, True, None))
    for url, orig_idx in zip(ordered_urls, original_indices):
        attempts.append((url, True, False, orig_idx))

    # Peek for MPEG-TS sync; some providers return HTTP 200 with PHP/HTML errors.
    upstream = None
    last_status = None
    last_url = attempts[0][0] if attempts else ""
    winning_index = None
    used_cached_final = False
    decisive_failure = False
    for url, follow_redirects, cached_final, orig_idx in attempts:
        try:
            response = _open_upstream(
                url, user_agent, range_header, allow_redirects=follow_redirects,
            )
        except requests.exceptions.RequestException as exc:
            if cached_final:
                logger.warning(
                    "Timeshift cached CDN unreachable (%s): %s; falling back to portal",
                    _redact_url(url), type(exc).__name__,
                )
                _clear_pool_final_url(redis_client, pool_session_id)
                continue
            logger.error(
                "Timeshift provider unreachable (%s): %s",
                _redact_url(url), type(exc).__name__,
            )
            return _finalize_timeshift_response(
                HttpResponseBadRequest("Provider connection error")
            )
        last_status = response.status_code
        last_url = getattr(response, "url", None) or url
        cascade_label = "cdn" if cached_final else (orig_idx if orig_idx is not None else "?")
        if debug:
            logger.debug(
                "Timeshift cascade[%s]: status=%d type=%s url=%s",
                cascade_label, response.status_code,
                response.headers.get("Content-Type", "?"),
                _redact_url(url),
            )
        if response.status_code == 416:
            # Range Not Satisfiable: a seek/tail probe past EOF. Hand it back to
            # the client verbatim. Byte offsets are file-specific, so trying
            # other URL shapes or failing over to another provider is pointless
            # and only multiplies upstream connections.
            content_range = response.headers.get("Content-Range")
            response.close()
            return _finalize_timeshift_response(_passthrough_response(416, content_range))
        if response.status_code in (200, 206):
            peek = response.raw.read(1024)
            content_type = response.headers.get("Content-Type", "")
            # 206 may start mid-packet; accept before sync probe trims peek bytes.
            is_partial = response.status_code == 206 and bool(range_header)
            if is_partial and peek and "html" not in content_type and "json" not in content_type:
                response._peek_data = peek
                upstream = response
                winning_index = orig_idx
                used_cached_final = cached_final
                break
            sync_offset = find_ts_sync(peek) if peek else -1
            if sync_offset >= 0:
                response._peek_data = peek[sync_offset:]
                upstream = response
                winning_index = orig_idx
                used_cached_final = cached_final
                break
            snippet = peek[:200].decode("utf-8", errors="replace") if peek else "(empty)"
            logger.warning(
                "Timeshift upstream returned %d but no TS sync in first %d "
                "bytes (likely PHP error): %s, url=%s",
                response.status_code,
                len(peek) if peek else 0,
                snippet.replace("\n", " ")[:120],
                _redact_url(url),
            )
            response.close()
            if cached_final:
                _clear_pool_final_url(redis_client, pool_session_id)
            last_status = 404  # Treat as soft rejection for cascade
            continue
        response.close()
        if cached_final:
            # Expired/rotated CDN token; clear and retry portal shapes.
            logger.info(
                "Timeshift cached CDN returned %d, clearing final_url for session %s",
                response.status_code, pool_session_id,
            )
            _clear_pool_final_url(redis_client, pool_session_id)
            continue
        # Auth/ban-class statuses stop trying more shapes on this account; 5xx does not.
        code = response.status_code
        if code in (401, 403, 406) or 300 <= code < 400:
            decisive_failure = True
            break

    if winning_index is not None:
        _set_cached_format_index(account_id, winning_index)

    if upstream is None:
        logger.error("Timeshift upstream rejected: status=%s url=%s",
                     last_status, _redact_url(last_url))
        # Map 404/403 to meaningful client responses; other failures stay 400.
        if last_status == 404:
            failure = HttpResponseNotFound("Catch-up not available yet")
        elif last_status == 403:
            failure = HttpResponseForbidden("Provider denied access")
        else:
            failure = HttpResponseBadRequest("Provider error")
        failure.timeshift_decisive = decisive_failure
        return _finalize_timeshift_response(failure)

    content_type = upstream.headers.get("Content-Type", "video/mp2t")
    content_range = upstream.headers.get("Content-Range", "")
    status = upstream.status_code

    _store_pool_content_length(redis_client, pool_session_id, upstream)
    _store_pool_serving_range(redis_client, pool_session_id, range_header)
    # Capture post-redirect CDN URL for reconnects (VOD final_url pattern).
    resolved_url = getattr(upstream, "url", None) or last_url
    if resolved_url:
        _store_pool_final_url(redis_client, pool_session_id, resolved_url)
    # Portal opens mint a new archive file. Cached CDN reuse keeps the anchor.
    _ensure_pool_archive_anchor(
        redis_client,
        pool_session_id,
        timestamp=timestamp_utc,
        force=not used_cached_final,
    )

    representation_length = _extract_representation_length(upstream)
    if representation_length is None and redis_client and pool_session_id:
        cached_length = redis_client.hget(
            _pool_key(pool_session_id), "content_length",
        )
        if cached_length is not None:
            try:
                if isinstance(cached_length, bytes):
                    cached_length = cached_length.decode()
                representation_length = int(cached_length)
            except (TypeError, ValueError):
                representation_length = None

    client_length_headers = _build_downstream_length_headers(
        range_header=range_header,
        status_code=status,
        representation_length=representation_length,
        upstream_content_range=content_range or None,
        upstream_content_length=upstream.headers.get("Content-Length"),
        streaming=True,
    )

    programme_duration_secs = None
    if duration_minutes:
        programme_duration_secs = float(duration_minutes) * 60.0

    stats_range_start = _parse_range_start(range_header)
    _register_stats_client(
        redis_client,
        stats_channel_id,
        client_id,
        client_ip,
        client_user_agent,
        user,
        channel_display_name=channel_display_name,
        timestamp_utc=timestamp_utc,
        primary_url=last_url,
        channel_logo_id=channel_logo_id,
        m3u_profile_id=m3u_profile_id,
        programme_vid=virtual_channel_id,
        channel_id=channel_id,
        channel_uuid=channel_uuid,
        stats_stream_id=stats_stream_id,
        stream_stats=stream_stats,
        range_start=stats_range_start,
        representation_length=representation_length,
        programme_duration_secs=programme_duration_secs,
        emit_stats_update=True,
    )

    peek_data = getattr(upstream, "_peek_data", None)
    _register_active_upstream(virtual_channel_id, client_id, upstream)

    session_closed = {"done": False}

    def _finish_session(*, close_upstream=False):
        if session_closed["done"]:
            return
        session_closed["done"] = True
        _unregister_active_upstream(virtual_channel_id, client_id)
        if close_upstream:
            try:
                upstream.close()
            except Exception:
                pass
        # Drops only this stream's hold on the pool. Whether the profile slot
        # is freed is decided by the pool's hold count, not by whether a
        # replacement stream took over.
        release_cb()

    def stream_generator():
        last_heartbeat = time.time()
        bytes_since_heartbeat = 0
        total_yielded = 0
        loop_start = time.time()
        stop_key = TimeshiftRedisKeys.client_stop(virtual_channel_id, client_id)
        stream_generation = _allocate_stream_generation(
            redis_client, virtual_channel_id, client_id,
        )
        stream_started_logged = False
        stopped_for_reuse = False
        try:
            for data in _iter_upstream_with_stop(
                upstream, chunk_size, redis_client, stop_key,
                stream_generation, peek_data=peek_data,
            ):
                if not data:
                    continue
                if debug and not stream_started_logged:
                    stream_started_logged = True
                    logger.debug(
                        "Timeshift stream started: client=%s vid=%s range=%s status=%d gen=%d",
                        client_id, virtual_channel_id, range_header or "(none)",
                        status, stream_generation,
                    )
                yield data
                bytes_since_heartbeat += len(data)
                total_yielded += len(data)

                now = time.time()
                should_stop, is_reuse = _stream_stop_requested(
                    redis_client, stop_key, stream_generation,
                )
                if should_stop:
                    logger.info("Timeshift client %s received stop signal", client_id)
                    stopped_for_reuse = is_reuse
                    if not is_reuse:
                        redis_client.delete(stop_key)
                    break
                # Refresh stats every 5 seconds.
                if now - last_heartbeat >= 5:
                    if debug and total_yielded > 0:
                        elapsed = now - loop_start
                        mbps = (total_yielded * 8) / elapsed / 1_000_000 if elapsed > 0 else 0
                        logger.debug(
                            "Timeshift streaming: client=%s range=%s total=%d bytes "
                            "in %.1fs (%.2f Mbps avg)",
                            client_id, range_header or "(none)",
                            total_yielded, elapsed, mbps,
                        )
                    _heartbeat_stats_client(
                        redis_client, stats_channel_id, client_id,
                        bytes_delta=bytes_since_heartbeat,
                        pool_session_id=pool_session_id or client_id,
                        programme_vid=virtual_channel_id,
                    )
                    last_heartbeat = now
                    bytes_since_heartbeat = 0
        except GeneratorExit:
            pass
        except Exception:
            logger.exception("Timeshift stream loop error")
        finally:
            elapsed = time.time() - loop_start
            if bytes_since_heartbeat > 0:
                _heartbeat_stats_client(
                    redis_client, stats_channel_id, client_id,
                    bytes_delta=bytes_since_heartbeat,
                    pool_session_id=pool_session_id or client_id,
                    programme_vid=virtual_channel_id,
                )
            if debug and total_yielded > 0:
                mbps = (total_yielded * 8) / elapsed / 1_000_000 if elapsed > 0 else 0
                logger.debug(
                    "Timeshift disconnect: vid=%s client=%s yielded=%d bytes in %.1fs (%.2f Mbps avg)",
                    virtual_channel_id, client_id, total_yielded, elapsed, mbps,
                )
            if redis_client and redis_client.exists(stop_key):
                should_stop, is_reuse = _stream_stop_requested(
                    redis_client, stop_key, stream_generation,
                )
                if should_stop:
                    if not stopped_for_reuse:
                        stopped_for_reuse = is_reuse
                    if not is_reuse:
                        redis_client.delete(stop_key)
            if (
                not stopped_for_reuse
                and redis_client
                and stream_generation
                < _current_stream_generation(
                    redis_client, virtual_channel_id, client_id,
                )
            ):
                # Newer stream generation took over (seek handoff).
                stopped_for_reuse = True
            if not stopped_for_reuse:
                if not _is_timeshift_startup_probe(total_yielded, elapsed):
                    _cleanup_stream_generation(
                        redis_client, virtual_channel_id, client_id,
                    )
                if _should_schedule_stats_disconnect_grace(
                    total_yielded,
                    elapsed,
                    stopped_for_reuse=stopped_for_reuse,
                    redis_client=redis_client,
                    client_id=client_id,
                ):
                    _schedule_stats_disconnect_grace(
                        redis_client, stats_channel_id, client_id,
                    )
            # A replacement stream (seek handoff) holds the pool too, so this
            # release leaves the profile slot with it.
            _finish_session(close_upstream=True)

    def _finish_session_backup():
        _finish_session(close_upstream=True)

    stream_iter = _SlotReleasingStream(stream_generator(), _finish_session_backup)
    response = StreamingHttpResponse(
        stream_iter,
        content_type=content_type,
        status=status,
    )
    response["X-Accel-Buffering"] = "no"  # avoid nginx throttling the stream
    for header_name, header_value in client_length_headers.items():
        response[header_name] = header_value
    return _finalize_timeshift_response(response)


def _redact_url(url):
    """Truncate *url* to ``scheme://host/...`` for safe logging (drops credentials)."""
    if not url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" in rest:
        rest = rest.split("@", 1)[1]
    host = rest.split("/", 1)[0]
    return f"{scheme}://{host}/..."

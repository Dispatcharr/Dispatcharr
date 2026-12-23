"""
VOD (Video on Demand) proxy views for handling movie and series streaming.
Supports M3U profiles for authentication and URL transformation.
"""

import time
import random
import logging
import requests
from urllib.parse import urlencode
from django.db import close_old_connections
from django.http import JsonResponse, Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from apps.vod.models import Movie, Series, Episode, M3UMovieRelation, M3UEpisodeRelation
from apps.vod.utils import is_vod_movies_enabled, is_vod_series_enabled
from apps.m3u.models import M3UAccountProfile
from apps.proxy.vod_proxy.multi_worker_connection_manager import (
    MultiWorkerVODConnectionManager,
    RedisBackedVODConnection,
    SESSION_SETTLE_SECONDS,
    get_vod_client_stop_key,
    infer_content_type_from_url,
    session_user_id,
)
from .utils import get_client_info, vod_error_response
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from apps.accounts.models import User
from apps.accounts.permissions import IsAdmin
from apps.accounts.xc_auth import authorize_xc_client
from rest_framework_simplejwt.authentication import JWTAuthentication
from apps.accounts.authentication import ApiKeyAuthentication, QueryParamJWTAuthentication
from apps.proxy.utils import check_user_stream_limits, user_limit_evicts_oldest_stream
from dispatcharr.utils import network_access_allowed
from core.utils import ACCEPT_MEDIA, dispatcharr_user_agent, RedisClient

logger = logging.getLogger(__name__)

# RFC 9209 section 2.3.12: the intermediary has no connection left to the next
# hop. The first item names this proxy with a deployment alias (section 2), so
# the header says nothing about the product, the provider, or other viewers.
PROXY_STATUS_CONNECTION_LIMIT = "media-gateway; error=connection_limit_reached"


class _AtConnectionLimit:
    """
    Falsy result of a selection that failed only because of connection limits.

    Callers that only need to know nothing was selected can treat it like the
    ``None`` returned for any other failure. ``blocked`` holds what was at a
    limit: profiles from ``_get_m3u_profile``, ``(relation, profile)`` pairs
    from ``_select_vod_stream``.
    """

    def __init__(self, blocked):
        self.blocked = tuple(blocked)

    def __bool__(self):
        return False


_request_times = {}


def _parse_preferred_vod_params(request):
    """Parse optional m3u_account_id / stream_id query params for provider selection."""
    preferred_m3u_account_id = request.GET.get("m3u_account_id")
    preferred_stream_id = request.GET.get("stream_id")

    if preferred_m3u_account_id:
        try:
            preferred_m3u_account_id = int(preferred_m3u_account_id)
        except (ValueError, TypeError):
            logger.warning(
                "[VOD-PARAM] Invalid m3u_account_id parameter: %s",
                preferred_m3u_account_id,
            )
            preferred_m3u_account_id = None

    if preferred_stream_id:
        logger.info("[VOD-PARAM] Preferred stream ID: %s", preferred_stream_id)

    return preferred_m3u_account_id, preferred_stream_id


def _parse_timeshift_params(request):
    """Return ``(utc_start, utc_end, offset)`` from the query string.

    Several client spellings are accepted for each. All three are empty for an
    ordinary movie or episode request.
    """
    utc_start = request.GET.get('utc_start') or request.GET.get('start') or request.GET.get('playliststart')
    utc_end = request.GET.get('utc_end') or request.GET.get('end') or request.GET.get('playlistend')
    offset = request.GET.get('offset') or request.GET.get('seek') or request.GET.get('t')

    # VLC specific timeshift parameters
    if not utc_start and not offset:
        if 'timestamp' in request.GET:
            offset = request.GET.get('timestamp')
        elif 'time' in request.GET:
            offset = request.GET.get('time')

    return utc_start, utc_end, offset


def _content_type_for_obj(content_obj):
    """Map a resolved content object to the Redis connection content_type string."""
    if isinstance(content_obj, Movie):
        return "movie"
    return "episode"


def _find_resumable_vod_session(
    content_type,
    content_id,
    preferred_m3u_account_id,
    preferred_stream_id,
    client_ip,
    client_user_agent,
    user,
    utc_start=None,
    utc_end=None,
    offset=None,
    wait_for_active=False,
):
    """
    Return the session_id a request without one should resume, or None.

    Used before minting a new session or Redirecting, so a reconnect that
    omitted session_id resumes the viewer's existing proxy session instead of
    starting a new provider hop. The viewer is matched on content, user, client
    address, and user agent.

    An idle session is resumed as is, with no wait: it holds no provider slot
    and no client, so taking it disturbs nobody. When several are idle the most
    recently active one is taken.

    Only when no idle session matches does ``wait_for_active`` matter. Sessions
    of the same viewer that still have a stream running then get a moment to
    close, and the first one that does is resumed. That is what a client that
    seeks by starting a new connection from the original URL needs. Which
    running session is the previous connection cannot be known, so all of them
    are watched. A running session is never joined.

    When the user's limits make a new stream end their oldest one, a lone
    running session is also told to stop so the wait does not depend on the
    client. With several running sessions none is told to stop, since one of
    them may belong to another device and the limits end the oldest stream
    when the new session starts.
    """
    content_obj, _relation, _candidates = _get_content_and_relation(
        content_type, content_id, preferred_m3u_account_id, preferred_stream_id
    )
    if not content_obj:
        return None

    try:
        manager = MultiWorkerVODConnectionManager.get_instance()
        matches = manager.find_matching_sessions(
            content_type=_content_type_for_obj(content_obj),
            content_uuid=str(content_obj.uuid),
            client_ip=client_ip,
            client_user_agent=client_user_agent,
            user_id=session_user_id(user),
            utc_start=utc_start,
            utc_end=utc_end,
            offset=offset,
            include_active=wait_for_active,
        )
        if not matches:
            return None

        # Idle first from the scan. Re-check Redis before taking one: another
        # request may have started a stream on it since the scan.
        idle = [match.session_id for match in matches if not match.active]
        running = [match.session_id for match in matches if match.active]
        still_idle = []
        for session_id in idle:
            if RedisBackedVODConnection(
                session_id, manager.redis_client
            ).has_active_streams():
                running.append(session_id)
            else:
                still_idle.append(session_id)
        if still_idle:
            return still_idle[0]

        # HEAD never waits on a stream that is still running.
        if not running or not wait_for_active:
            return None

        logger.info(
            "[VOD-SESSION] Waiting up to %ss for one of %s to close before resuming it",
            SESSION_SETTLE_SECONDS,
            running,
        )
        resumed = manager.wait_for_any_session_idle(
            running,
            signal_stop=len(running) == 1 and user_limit_evicts_oldest_stream(user),
        )
        if resumed is None:
            logger.info(
                "[VOD-SESSION] %s still active, not resuming any of them", running
            )
        return resumed
    except Exception as e:
        logger.warning("[VOD-SESSION] Session resume failed: %s", e)
        return None


# How long a client may keep the session-mint 301. Long enough for a long
# playback; short enough that a stale session_id does not stick forever in a
# browser redirect cache.
VOD_SESSION_REDIRECT_CACHE_SECONDS = 6 * 3600


def _session_redirect_cache_control(request):
    """Cache-Control for the redirect that puts a session id in the URL.

    This 301 is how later Range requests stay on one session, so it must be
    cacheable by the client (``private, max-age=...``). ``no-store`` /
    ``no-cache`` would force every reopen back to the bare URL and a new mint.

    Exception: a request that carried ``?token=`` (browser player auth). The
    Location drops the token, so a stored copy would replay anonymously and is
    never stored.
    """
    if "token" in request.GET:
        return "no-store"
    return f"private, max-age={VOD_SESSION_REDIRECT_CACHE_SECONDS}"


def _vod_session_path_redirect(request, session_id, profile_id=None, user=None):
    """
    301 to the same VOD URL with session_id in the path (or XC query string).

    Used for both newly minted sessions and adopted idle-session matches so the
    client carries session_id on subsequent Range/seek requests.
    """
    query_params = dict(request.GET)
    query_params.pop("session_id", None)
    query_params.pop("token", None)

    is_vod_proxy_path = request.path.startswith("/proxy/vod/")

    if is_vod_proxy_path:
        path_parts = request.path.rstrip("/").split("/")
        if profile_id:
            new_path = f"{'/'.join(path_parts)}/{session_id}/{profile_id}/"
        else:
            new_path = f"{'/'.join(path_parts)}/{session_id}"

        if query_params:
            redirect_url = f"{new_path}?{urlencode(query_params, doseq=True)}"
        else:
            redirect_url = new_path
    else:
        query_params["session_id"] = session_id
        redirect_url = f"{request.path}?{urlencode(query_params, doseq=True)}"

    logger.info("[VOD-SESSION] Redirecting to path-based URL: %s", redirect_url)

    if user:
        try:
            _r = RedisClient.get_client()
            if _r:
                _r.set(f"vod_session_user:{session_id}", user.id, ex=300)
        except Exception:
            pass

    return HttpResponse(
        status=301,
        headers={
            "Location": redirect_url,
            "Cache-Control": _session_redirect_cache_control(request),
        },
    )


def _select_vod_stream(
    content_type,
    content_id,
    preferred_m3u_account_id=None,
    preferred_stream_id=None,
    profile_id=None,
    session_id=None,
    allowed_m3u_profiles=None,
):
    """
    Resolve content to a provider URL and M3U profile.

    Walks relations in priority order and prefers profiles with spare pool
    capacity. Redirect and proxy both use this selection; Redirect simply does
    not reserve/hold a slot after picking a URL.

    Returns a dict with content_obj, m3u_account, m3u_profile, current_connections,
    and final_stream_url; or a falsy result when nothing usable is found:
    _AtConnectionLimit when connection limits kept every candidate out, None
    otherwise.
    """
    content_obj, relation, candidates = _get_content_and_relation(
        content_type, content_id, preferred_m3u_account_id, preferred_stream_id
    )
    if not content_obj or not relation:
        return None

    ordered = _order_candidates(candidates, relation)
    if allowed_m3u_profiles is not None:
        candidate_profiles = [
            (cand, selected_profile)
            for cand in ordered
            for selected_profile in allowed_m3u_profiles.get(cand.m3u_account_id, [])
        ]
    else:
        candidate_profiles = [(cand, None) for cand in ordered]

    at_limit = []  # (relation, profile) pairs kept out only by a connection limit
    other_failure = False
    for cand, selected_profile in candidate_profiles:
        cand_account = cand.m3u_account

        restrict_to_profile_ids = (
            {p.id for p in allowed_m3u_profiles.get(cand.m3u_account_id, [])}
            if allowed_m3u_profiles is not None
            else None
        )
        profile_result = _get_m3u_profile(
            cand_account,
            selected_profile.id if selected_profile else profile_id,
            session_id,
            restrict_to_profile_ids=restrict_to_profile_ids,
        )
        if not profile_result or not profile_result[0]:
            if isinstance(profile_result, _AtConnectionLimit):
                at_limit.extend((cand, p) for p in profile_result.blocked)
            else:
                other_failure = True
            logger.warning(
                "[VOD-FAILOVER] Account %s at capacity or has no profile, trying next",
                cand_account.name,
            )
            continue

        m3u_profile, current_connections = profile_result
        final_stream_url = _build_vod_stream_url(cand, m3u_profile, content_type)
        if not final_stream_url or not final_stream_url.startswith(
            ("http://", "https://")
        ):
            other_failure = True
            if final_stream_url:
                logger.warning(
                    "[VOD-FAILOVER] Invalid stream URL from account %s profile %s: %s",
                    cand_account.name,
                    getattr(m3u_profile, "id", None),
                    final_stream_url,
                )
            continue

        logger.info(
            "[VOD-FAILOVER] Selected account %s (priority %s)",
            cand_account.name,
            cand_account.priority,
        )
        return {
            "content_obj": content_obj,
            "m3u_account": cand_account,
            "m3u_profile": m3u_profile,
            "current_connections": current_connections,
            "final_stream_url": final_stream_url,
        }

    if at_limit and not other_failure:
        return _AtConnectionLimit(at_limit)
    return None


def _is_sendable_url(url):
    """
    True for an http(s) URL that requests would agree to send.

    Parsed locally by the client playback uses, so a missing host or a bad port
    counts as it would at playback. Nothing is sent.
    """
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        requests.Request("GET", url).prepare()
    except (requests.RequestException, ValueError):
        return False
    return True


def _no_stream_response(content_type, selection):
    """
    503 for a proxied title that no provider can serve right now.

    When connection limits are the only obstacle, the response also carries the
    RFC 9209 connection-limit signal, so a client can tell "all connections are
    in use" from any other failure. Every profile at a limit must also yield an
    address playback could be sent to, so a provider that would still fail once
    a slot frees up is never reported as busy. Nothing here reads a counter or
    contacts a provider. Status and body are the same either way.
    """
    response = HttpResponse("No available stream", status=503)
    try:
        limit_only = isinstance(selection, _AtConnectionLimit) and all(
            _is_sendable_url(_build_vod_stream_url(relation, profile, content_type))
            for relation, profile in selection.blocked
        )
    except Exception:
        limit_only = False
    if limit_only:
        response["Proxy-Status"] = PROXY_STATUS_CONNECTION_LIMIT
        # Lets a browser player on another origin read this one field.
        response["Access-Control-Expose-Headers"] = "Proxy-Status"
    return response


def _get_content_and_relation(content_type, content_id, preferred_m3u_account_id=None, preferred_stream_id=None):
    """Get the content object and its M3U relation"""
    try:
        logger.info(f"[CONTENT-LOOKUP] Looking up {content_type} with UUID {content_id}")
        if preferred_m3u_account_id:
            logger.info(f"[CONTENT-LOOKUP] Preferred M3U account ID: {preferred_m3u_account_id}")
        if preferred_stream_id:
            logger.info(f"[CONTENT-LOOKUP] Preferred stream ID: {preferred_stream_id}")

        if content_type == 'movie':
            content_obj = Movie.objects.filter(uuid=content_id).first()
            if content_obj is None and preferred_stream_id:
                # UUIDs are regenerated when process_movie_batch
                # (apps/vod/tasks.py) creates duplicate vod_movie records
                # during refresh. stream_id is stable (unique per
                # (m3u_account, stream_id)) so it's a safe fallback for
                # previously-cached external player URLs. Strictest-match
                # first: prefer the requested account, then any active
                # account by priority (matches the existing
                # relation-selection ordering below).
                rel = None
                if preferred_m3u_account_id:
                    rel = (
                        M3UMovieRelation.objects
                        .filter(stream_id=preferred_stream_id,
                                m3u_account_id=preferred_m3u_account_id,
                                m3u_account__is_active=True)
                        .select_related('movie', 'm3u_account__user_agent')
                        .first()
                    )
                if rel is None:
                    rel = (
                        M3UMovieRelation.objects
                        .filter(stream_id=preferred_stream_id,
                                m3u_account__is_active=True)
                        .select_related('movie', 'm3u_account__user_agent')
                        .order_by('-m3u_account__priority', 'id')
                        .first()
                    )
                if rel is not None:
                    content_obj = rel.movie
                    logger.warning(
                        f"[STREAMID-FALLBACK] Movie UUID {content_id} not "
                        f"found; resolved via stream_id "
                        f"{preferred_stream_id} -> movie uuid "
                        f"{content_obj.uuid} (provider: "
                        f"{rel.m3u_account.name})"
                    )
            if content_obj is None:
                raise Http404(
                    f"Movie not found by uuid {content_id} "
                    f"or stream_id {preferred_stream_id}"
                )
            logger.info(f"[CONTENT-FOUND] Movie: {content_obj.name} (ID: {content_obj.id})")

            # Materialise the active relations once (single DB hit), ordered by
            # priority. Selection below is done in memory, and the full ordered
            # list is returned so the caller can fail over without re-querying.
            candidates = list(
                content_obj.m3u_relations
                .filter(m3u_account__is_active=True)
                .select_related('m3u_account__user_agent')
                .order_by('-m3u_account__priority', 'id')
            )

            if preferred_stream_id:
                specific_relation = next(
                    (r for r in candidates if str(r.stream_id) == str(preferred_stream_id)), None)
                if specific_relation:
                    logger.info(f"[STREAM-SELECTED] Using specific stream: {specific_relation.stream_id} from provider: {specific_relation.m3u_account.name}")
                    return content_obj, specific_relation, candidates
                else:
                    logger.warning(f"[STREAM-FALLBACK] Preferred stream ID {preferred_stream_id} not found, falling back to account/priority selection")

            if preferred_m3u_account_id:
                specific_relation = next(
                    (r for r in candidates if r.m3u_account_id == preferred_m3u_account_id), None)
                if specific_relation:
                    logger.info(f"[PROVIDER-SELECTED] Using preferred provider: {specific_relation.m3u_account.name}")
                    return content_obj, specific_relation, candidates
                else:
                    logger.warning(f"[PROVIDER-FALLBACK] Preferred M3U account {preferred_m3u_account_id} not found, using highest priority")

            relation = candidates[0] if candidates else None
            if relation:
                logger.info(f"[PROVIDER-SELECTED] Using provider: {relation.m3u_account.name} (priority: {relation.m3u_account.priority})")

            return content_obj, relation, candidates

        elif content_type == 'episode':
            content_obj = Episode.objects.filter(uuid=content_id).first()
            if content_obj is None and preferred_stream_id:
                # Same rationale as the movie branch above: episode UUIDs
                # are regenerated when process_series_batch creates
                # duplicate vod_episode records during refresh.
                rel = None
                if preferred_m3u_account_id:
                    rel = (
                        M3UEpisodeRelation.objects
                        .filter(stream_id=preferred_stream_id,
                                m3u_account_id=preferred_m3u_account_id,
                                m3u_account__is_active=True)
                        .select_related('episode', 'm3u_account__user_agent')
                        .first()
                    )
                if rel is None:
                    rel = (
                        M3UEpisodeRelation.objects
                        .filter(stream_id=preferred_stream_id,
                                m3u_account__is_active=True)
                        .select_related('episode', 'm3u_account__user_agent')
                        .order_by('-m3u_account__priority', 'id')
                        .first()
                    )
                if rel is not None:
                    content_obj = rel.episode
                    logger.warning(
                        f"[STREAMID-FALLBACK] Episode UUID {content_id} not "
                        f"found; resolved via stream_id "
                        f"{preferred_stream_id} -> episode uuid "
                        f"{content_obj.uuid} (provider: "
                        f"{rel.m3u_account.name})"
                    )
            if content_obj is None:
                raise Http404(
                    f"Episode not found by uuid {content_id} "
                    f"or stream_id {preferred_stream_id}"
                )
            logger.info(f"[CONTENT-FOUND] Episode: {content_obj.name} (ID: {content_obj.id}, Series: {content_obj.series.name})")

            # Materialise the active relations once (single DB hit), ordered by
            # priority. Selection below is done in memory, and the full ordered
            # list is returned so the caller can fail over without re-querying.
            candidates = list(
                content_obj.m3u_relations
                .filter(m3u_account__is_active=True)
                .select_related('m3u_account__user_agent')
                .order_by('-m3u_account__priority', 'id')
            )

            if preferred_stream_id:
                specific_relation = next(
                    (r for r in candidates if str(r.stream_id) == str(preferred_stream_id)), None)
                if specific_relation:
                    logger.info(f"[STREAM-SELECTED] Using specific stream: {specific_relation.stream_id} from provider: {specific_relation.m3u_account.name}")
                    return content_obj, specific_relation, candidates
                else:
                    logger.warning(f"[STREAM-FALLBACK] Preferred stream ID {preferred_stream_id} not found, falling back to account/priority selection")

            if preferred_m3u_account_id:
                specific_relation = next(
                    (r for r in candidates if r.m3u_account_id == preferred_m3u_account_id), None)
                if specific_relation:
                    logger.info(f"[PROVIDER-SELECTED] Using preferred provider: {specific_relation.m3u_account.name}")
                    return content_obj, specific_relation, candidates
                else:
                    logger.warning(f"[PROVIDER-FALLBACK] Preferred M3U account {preferred_m3u_account_id} not found, using highest priority")

            relation = candidates[0] if candidates else None
            if relation:
                logger.info(f"[PROVIDER-SELECTED] Using provider: {relation.m3u_account.name} (priority: {relation.m3u_account.priority})")

            return content_obj, relation, candidates

        elif content_type == 'series':
            # For series, get the first episode
            series = get_object_or_404(Series, uuid=content_id)
            logger.info(f"[CONTENT-FOUND] Series: {series.name} (ID: {series.id})")
            episode = series.episodes.first()
            if not episode:
                logger.error(f"[CONTENT-ERROR] No episodes found for series {series.name}")
                return None, None, []

            logger.info(f"[CONTENT-FOUND] First episode: {episode.name} (ID: {episode.id})")

            # Materialise once (single DB hit), ordered by priority; select in memory.
            candidates = list(
                episode.m3u_relations
                .filter(m3u_account__is_active=True)
                .select_related('m3u_account__user_agent')
                .order_by('-m3u_account__priority', 'id')
            )

            if preferred_stream_id:
                specific_relation = next(
                    (r for r in candidates if str(r.stream_id) == str(preferred_stream_id)), None)
                if specific_relation:
                    logger.info(f"[STREAM-SELECTED] Using specific stream: {specific_relation.stream_id} from provider: {specific_relation.m3u_account.name}")
                    return episode, specific_relation, candidates
                else:
                    logger.warning(f"[STREAM-FALLBACK] Preferred stream ID {preferred_stream_id} not found, falling back to account/priority selection")

            if preferred_m3u_account_id:
                specific_relation = next(
                    (r for r in candidates if r.m3u_account_id == preferred_m3u_account_id), None)
                if specific_relation:
                    logger.info(f"[PROVIDER-SELECTED] Using preferred provider: {specific_relation.m3u_account.name}")
                    return episode, specific_relation, candidates
                else:
                    logger.warning(f"[PROVIDER-FALLBACK] Preferred M3U account {preferred_m3u_account_id} not found, using highest priority")

            relation = candidates[0] if candidates else None
            if relation:
                logger.info(f"[PROVIDER-SELECTED] Using provider: {relation.m3u_account.name} (priority: {relation.m3u_account.priority})")

            return episode, relation, candidates
        else:
            logger.error(f"[CONTENT-ERROR] Invalid content type: {content_type}")
            return None, None, []

    except Exception as e:
        logger.error(f"Error getting content object: {e}")
        return None, None, []

def _order_candidates(candidates, preferred_relation=None):
    """In-memory ordering helper (no DB access).

    `candidates` is the already-materialised, priority-ordered list of active
    relations produced by _get_content_and_relation(). This helper only moves
    the preferred relation to the front and removes duplicates, so the initial
    connection path hits the database exactly once.
    """
    if not candidates:
        return [preferred_relation] if preferred_relation else []
    if preferred_relation is not None:
        return [preferred_relation] + [
            r for r in candidates if r.id != preferred_relation.id
        ]
    return list(candidates)

def _build_vod_stream_url(relation, m3u_profile, content_type):
    """
    Build a VOD provider URL using the same credential resolution as Live/catchup.

    XC relations use relation.get_stream_url(profile), which applies
    get_transformed_credentials(). Failed transforms and non-XC accounts
    return None.
    """
    account = relation.m3u_account
    if getattr(account, "account_type", None) != "XC":
        return None

    if content_type not in ("movie", "series", "episode"):
        logger.error("[VOD-URL] Unsupported VOD content_type: %s", content_type)
        return None

    url = relation.get_stream_url(m3u_profile)
    if url:
        logger.info(
            "[VOD-URL] Built XC URL from transformed credentials for profile %s",
            getattr(m3u_profile, "id", None),
        )
    return url


def _get_m3u_profile(m3u_account, profile_id, session_id=None, restrict_to_profile_ids=None):
    """Get appropriate M3U profile for streaming using Redis-based viewer counts

    Args:
        m3u_account: M3UAccount instance
        profile_id: Optional specific profile ID requested
        session_id: Optional session ID to check for existing connections
        restrict_to_profile_ids: When set, only these profile IDs on this account
            may be selected (session reuse and capacity fallback included). Used
            for the Redirect-mode allowlist so a full/unavailable allowed profile
            never falls back to a profile the caller isn't permitted to use.

    Returns:
        tuple: (M3UAccountProfile, current_connections), or a falsy result if no
        profile found: _AtConnectionLimit holding the profiles tried when an
        unrestricted selection finds each one at a connection limit, None
        otherwise
    """
    try:
        from apps.m3u.connection_pool import (
            get_profile_connection_count,
            pool_capacity_for_profile,
            pool_has_capacity_for_profile,
        )
        redis_client = RedisClient.get_client()

        if not redis_client:
            logger.warning("Redis not available, selecting the requested or default profile")
            profile_filters = {
                "m3u_account": m3u_account,
                "is_active": True,
            }
            if restrict_to_profile_ids is not None:
                profile_filters["id__in"] = restrict_to_profile_ids
            if profile_id:
                profile_filters["id"] = profile_id
            else:
                profile_filters["is_default"] = True
            selected_profile = M3UAccountProfile.objects.filter(
                **profile_filters
            ).select_related('m3u_account__user_agent').first()
            if not selected_profile and restrict_to_profile_ids is not None:
                # Requested/default profile isn't in the allowlist; fall back to
                # any allowed profile on this account rather than failing outright.
                profile_filters.pop("id", None)
                profile_filters.pop("is_default", None)
                selected_profile = M3UAccountProfile.objects.filter(
                    **profile_filters
                ).select_related('m3u_account__user_agent').first()
            return (selected_profile, 0) if selected_profile else None

        # Check if this session already has an active connection
        if session_id:
            persistent_connection_key = f"vod_persistent_connection:{session_id}"
            connection_data = redis_client.hgetall(persistent_connection_key)

            if connection_data:
                existing_profile_id = connection_data.get('m3u_profile_id')
                if existing_profile_id:
                    try:
                        if (
                            restrict_to_profile_ids is not None
                            and int(existing_profile_id) not in restrict_to_profile_ids
                        ):
                            raise M3UAccountProfile.DoesNotExist
                        existing_profile = M3UAccountProfile.objects.select_related(
                            'm3u_account__user_agent'
                        ).get(
                            id=int(existing_profile_id),
                            m3u_account=m3u_account,
                            is_active=True
                        )
                        # Get current connections for logging
                        profile_connections_key = f"profile_connections:{existing_profile.id}"
                        current_connections = int(redis_client.get(profile_connections_key) or 0)

                        logger.info(f"[PROFILE-SELECTION] Session {session_id} reusing existing profile {existing_profile.id}: {current_connections}/{existing_profile.max_streams} connections")
                        return (existing_profile, current_connections)
                    except (M3UAccountProfile.DoesNotExist, ValueError):
                        logger.warning(f"[PROFILE-SELECTION] Session {session_id} has invalid or disallowed profile ID {existing_profile_id}, selecting new profile")
                    except Exception as e:
                        logger.warning(f"[PROFILE-SELECTION] Error checking existing profile for session {session_id}: {e}")
                else:
                    logger.debug(
                        f"[PROFILE-SELECTION] Session {session_id} exists but has no profile ID stored"
                    )

        # If specific profile requested, try to use it
        if profile_id and (
            restrict_to_profile_ids is None or profile_id in restrict_to_profile_ids
        ):
            try:
                profile = M3UAccountProfile.objects.select_related(
                    'm3u_account__user_agent'
                ).get(
                    id=profile_id,
                    m3u_account=m3u_account,
                    is_active=True
                )
                current_connections = get_profile_connection_count(profile, redis_client)

                if pool_has_capacity_for_profile(profile, redis_client):
                    logger.info(f"[PROFILE-SELECTION] Using requested profile {profile.id}: {current_connections}/{profile.max_streams} connections")
                    return (profile, current_connections)
                logger.warning(f"[PROFILE-SELECTION] Requested profile {profile.id} is at capacity: {current_connections}/{profile.max_streams}")
            except M3UAccountProfile.DoesNotExist:
                logger.warning(f"[PROFILE-SELECTION] Requested profile {profile_id} not found")

        # Get active profiles ordered by priority (default first)
        m3u_profiles = M3UAccountProfile.objects.filter(
            m3u_account=m3u_account,
            is_active=True
        ).select_related('m3u_account__user_agent')
        if restrict_to_profile_ids is not None:
            m3u_profiles = m3u_profiles.filter(id__in=restrict_to_profile_ids)

        default_profile = m3u_profiles.filter(is_default=True).first()
        if not default_profile:
            if restrict_to_profile_ids is not None:
                # No allowed profile is flagged default; fall through to
                # capacity-order the allowed set instead of failing outright.
                profiles = list(m3u_profiles)
                if not profiles:
                    logger.error(f"[PROFILE-SELECTION] No allowed profile found for M3U account {m3u_account.id}")
                    return None
            else:
                logger.error(f"[PROFILE-SELECTION] No default profile found for M3U account {m3u_account.id}")
                return None
        else:
            # Check profiles in order: default first, then others
            profiles = [default_profile] + list(m3u_profiles.filter(is_default=False))

        unavailable = set()
        for profile in profiles:
            current_connections = get_profile_connection_count(profile, redis_client)

            capacity = pool_capacity_for_profile(profile, redis_client)
            if capacity == "available":
                logger.info(f"[PROFILE-SELECTION] Selected profile {profile.id} ({profile.name}): {current_connections}/{profile.max_streams} connections")
                return (profile, current_connections)
            else:
                unavailable.add(capacity)
                logger.debug(
                    f"[PROFILE-SELECTION] Profile {profile.id} unavailable "
                    f"(profile={current_connections}/{profile.max_streams})"
                )

        logger.error(f"[PROFILE-SELECTION] All profiles at capacity for M3U account {m3u_account.id}, rejecting request")
        # The Redirect allowlist never reports a limit, so it keeps plain None.
        if unavailable == {"full"} and restrict_to_profile_ids is None:
            return _AtConnectionLimit(profiles)
        return None

    except Exception as e:
        logger.error(f"Error getting M3U profile: {e}")
        return None

def _user_from_vod_request(request, user=None):
    """Prefer an explicit user, then an authenticated request.user, else None."""
    if user is None and hasattr(request, "user") and request.user.is_authenticated:
        return request.user
    return user


def _vod_playback_allowed(content_type, user):
    """True when *user* is allowed to play this proxy content_type."""
    if content_type == "movie":
        return is_vod_movies_enabled(user=user)
    if content_type in ("series", "episode"):
        return is_vod_series_enabled(user=user)
    return True


@api_view(["GET"])
@authentication_classes([JWTAuthentication, ApiKeyAuthentication, QueryParamJWTAuthentication])
@permission_classes([AllowAny])
def stream_vod(
    request,
    content_type,
    content_id,
    session_id=None,
    profile_id=None,
    user=None,
    *,
    check_network=True,
):
    """
    Stream VOD content (movies or series episodes) with session-based connection reuse

    Args:
        content_type: 'movie', 'series', or 'episode'
        content_id: ID of the content
        session_id: Optional session ID from URL path (for persistent connections)
        profile_id: Optional M3U profile ID for authentication
        check_network: When False, skip the STREAMS allowlist. XC movie/episode
            entry points call authorize_xc_client (XC_API) first, then pass
            False so STREAMS is not required as well.
    """
    if check_network and not network_access_allowed(request, "STREAMS"):
        return JsonResponse({"error": "Forbidden"}, status=403)
    user = _user_from_vod_request(request, user)
    if not _vod_playback_allowed(content_type, user):
        return JsonResponse({"error": "Forbidden"}, status=403)
    logger.info(f"[VOD-REQUEST] Starting VOD stream request: {content_type}/{content_id}, session: {session_id}, profile: {profile_id}")
    logger.info(f"[VOD-REQUEST] Full request path: {request.get_full_path()}")
    logger.info(f"[VOD-REQUEST] Request method: {request.method}")
    logger.info(f"[VOD-REQUEST] Request headers: {dict(request.headers)}")

    try:
        client_ip, client_user_agent = get_client_info(request)

        utc_start, utc_end, offset = _parse_timeshift_params(request)

        # Session ID now comes from URL path parameter
        # Remove legacy query parameter extraction since we're using path-based routing

        # Extract Range header for seeking support
        range_header = request.META.get('HTTP_RANGE')

        logger.info(f"[VOD-TIMESHIFT] Timeshift params - utc_start: {utc_start}, utc_end: {utc_end}, offset: {offset}")
        logger.info(f"[VOD-SESSION] Session ID: {session_id}")

        # Log all query parameters for debugging
        if request.GET:
            logger.debug(f"[VOD-PARAMS] All query params: {dict(request.GET)}")

        if range_header:
            logger.info(f"[VOD-RANGE] Range header: {range_header}")

            # Parse the range to understand what position VLC is seeking to
            try:
                if 'bytes=' in range_header:
                    range_part = range_header.replace('bytes=', '')
                    if '-' in range_part:
                        start_byte, end_byte = range_part.split('-', 1)
                        if start_byte:
                            start_pos_mb = int(start_byte) / (1024 * 1024)
                            logger.info(f"[VOD-SEEK] Seeking to byte position: {start_byte} (~{start_pos_mb:.1f} MB)")
                            if int(start_byte) > 0:
                                logger.info(f"[VOD-SEEK] *** ACTUAL SEEK DETECTED *** Position: {start_pos_mb:.1f} MB")
                        else:
                            logger.info("[VOD-SEEK] Open-ended range request (from start)")
                        if end_byte:
                            end_pos_mb = int(end_byte) / (1024 * 1024)
                            logger.info(f"[VOD-SEEK] End position: {end_byte} bytes (~{end_pos_mb:.1f} MB)")
            except Exception as e:
                logger.warning(f"[VOD-SEEK] Could not parse range header: {e}")

            # Simple seek detection - track rapid requests
            current_time = time.time()
            request_key = f"{client_ip}:{content_type}:{content_id}"

            if request_key in _request_times:
                time_diff = current_time - _request_times[request_key]
                if time_diff < 5.0:
                    logger.info(f"[VOD-SEEK] Rapid request detected ({time_diff:.1f}s) - likely seeking")

            _request_times[request_key] = current_time
        else:
            logger.info(f"[VOD-RANGE] No Range header - full content request")

        logger.info(f"[VOD-CLIENT] Client info - IP: {client_ip}, User-Agent: {client_user_agent[:50]}...")

        from core.models import CoreSettings

        preferred_m3u_account_id, preferred_stream_id = _parse_preferred_vod_params(
            request
        )

        # First request (no session_id): resume the viewer's own session when
        # there is one, otherwise decide Redirect vs mint. A reconnect, or a
        # seek made by starting a new connection from the original URL, should
        # keep using the session it belongs to rather than hopping to the
        # provider or minting a second session that would need a second
        # provider slot. Resuming redirects the client to that session's own
        # URL, so later Range/seek requests keep targeting the right session.
        if not session_id:
            resumed_session_id = _find_resumable_vod_session(
                content_type,
                content_id,
                preferred_m3u_account_id,
                preferred_stream_id,
                client_ip,
                client_user_agent,
                user,
                utc_start=utc_start,
                utc_end=utc_end,
                offset=offset,
                wait_for_active=True,
            )
            if resumed_session_id:
                logger.info(
                    "[VOD-SESSION] Resuming session %s (skip Redirect/mint)",
                    resumed_session_id,
                )
                return _vod_session_path_redirect(
                    request, resumed_session_id, profile_id=profile_id, user=user
                )

            if CoreSettings.is_default_stream_profile_redirect():
                # 301 to provider (no session mint, no slot hold, no probe).
                # Capacity still gates provider selection.
                from apps.m3u.utils import get_allowed_m3u_profiles

                selected = _select_vod_stream(
                    content_type,
                    content_id,
                    preferred_m3u_account_id,
                    preferred_stream_id,
                    profile_id,
                    allowed_m3u_profiles=get_allowed_m3u_profiles(user),
                )
                if not selected:
                    logger.error(
                        "[VOD-REDIRECT] No provider URL for %s %s",
                        content_type,
                        content_id,
                    )
                    return HttpResponse("No available stream", status=503)
                logger.info(
                    "[VOD-REDIRECT] Redirecting to provider URL: %s",
                    selected["final_stream_url"],
                )
                close_old_connections()
                return HttpResponseRedirect(selected["final_stream_url"])

            new_session_id = f"vod_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
            logger.info(f"[VOD-SESSION] Creating new session: {new_session_id}")
            return _vod_session_path_redirect(
                request, new_session_id, profile_id=profile_id, user=user
            )

        # Resolve user from Redis session mapping when the streaming request
        # arrives without auth credentials (token was stripped from redirect URL).
        # Only needed on the first streaming request - skip if connection already exists.
        if user is None:
            try:
                _r = RedisClient.get_client()
                if _r and not _r.exists(f"vod_persistent_connection:{session_id}"):
                    stored_uid = _r.get(f"vod_session_user:{session_id}")
                    if stored_uid:
                        user = User.objects.filter(id=int(stored_uid)).first()
            except Exception:
                pass

        if user:
            if not check_user_stream_limits(user, session_id, media_id=content_id):
                return JsonResponse(
                    {"error": f"Stream limit exceeded ({user.stream_limit} concurrent streams allowed)"},
                    status=429
                )

        selected = _select_vod_stream(
            content_type,
            content_id,
            preferred_m3u_account_id,
            preferred_stream_id,
            profile_id,
            session_id,
        )
        if not selected:
            logger.error(
                "[VOD-ERROR] No available provider with capacity for %s %s",
                content_type,
                content_id,
            )
            return _no_stream_response(content_type, selected)

        content_obj = selected["content_obj"]
        m3u_account = selected["m3u_account"]
        m3u_profile = selected["m3u_profile"]
        current_connections = selected["current_connections"]
        final_stream_url = selected["final_stream_url"]

        logger.info(f"[VOD-CONTENT] Found content: {getattr(content_obj, 'name', 'Unknown')}")
        logger.info(f"[VOD-ACCOUNT] Using M3U account: {m3u_account.name}")
        logger.info(f"[VOD-URL] Final stream URL: {final_stream_url}")
        logger.info(
            f"[VOD-PROFILE] Using M3U profile: {m3u_profile.id} "
            f"(max_streams: {m3u_profile.max_streams}, current: {current_connections})"
        )

        # Get connection manager (Redis-backed for multi-worker support)
        connection_manager = MultiWorkerVODConnectionManager.get_instance()

        # Release ORM checkout before returning a long-lived StreamingHttpResponse.
        close_old_connections()

        # Stream the content with session-based connection reuse
        logger.info("[VOD-STREAM] Calling connection manager to stream content")
        response = connection_manager.stream_content_with_session(
            session_id=session_id,
            content_obj=content_obj,
            stream_url=final_stream_url,
            m3u_profile=m3u_profile,
            client_ip=client_ip,
            client_user_agent=client_user_agent,
            request=request,
            utc_start=utc_start,
            utc_end=utc_end,
            offset=offset,
            range_header=range_header,
            user=user,
        )

        logger.info(f"[VOD-SUCCESS] Stream response created successfully, type: {type(response)}")
        return response

    except Exception as e:
        logger.error(f"[VOD-EXCEPTION] Error streaming {content_type} {content_id}: {e}", exc_info=True)
        return vod_error_response(e)

@api_view(["HEAD"])
@authentication_classes([JWTAuthentication, ApiKeyAuthentication, QueryParamJWTAuthentication])
@permission_classes([AllowAny])
def head_vod(request, content_type, content_id, session_id=None, profile_id=None):
    """
    Handle HEAD requests for FUSE filesystem integration

    Returns content length and session URL header for subsequent GET requests
    """
    if not network_access_allowed(request, "STREAMS"):
        return JsonResponse({"error": "Forbidden"}, status=403)
    user = _user_from_vod_request(request)
    if not _vod_playback_allowed(content_type, user):
        return JsonResponse({"error": "Forbidden"}, status=403)

    logger.info(f"[VOD-HEAD] HEAD request: {content_type}/{content_id}, session: {session_id}, profile: {profile_id}")

    try:
        # Get client info for M3U profile selection
        client_ip, client_user_agent = get_client_info(request)
        logger.info(f"[VOD-HEAD] Client info - IP: {client_ip}, User-Agent: {client_user_agent[:50] if client_user_agent else 'None'}...")

        from core.models import CoreSettings

        preferred_m3u_account_id, preferred_stream_id = _parse_preferred_vod_params(
            request
        )

        utc_start, utc_end, offset = _parse_timeshift_params(request)

        # Like GET, a bare URL looks for the viewer's own idle session first so
        # FUSE's HEAD then GET stay on the same id. A HEAD holds no stream, so
        # it never waits on a running one. With Redirect and no match, hop to
        # the provider; otherwise mint a session for the metadata response.
        if not session_id:
            matched_session_id = _find_resumable_vod_session(
                content_type,
                content_id,
                preferred_m3u_account_id,
                preferred_stream_id,
                client_ip,
                client_user_agent,
                user,
                utc_start=utc_start,
                utc_end=utc_end,
                offset=offset,
            )
            if (
                not matched_session_id
                and CoreSettings.is_default_stream_profile_redirect()
            ):
                from apps.m3u.utils import get_allowed_m3u_profiles

                selected = _select_vod_stream(
                    content_type,
                    content_id,
                    preferred_m3u_account_id,
                    preferred_stream_id,
                    profile_id,
                    allowed_m3u_profiles=get_allowed_m3u_profiles(user),
                )
                if not selected:
                    logger.error(
                        "[VOD-HEAD] No provider URL for redirect %s %s",
                        content_type,
                        content_id,
                    )
                    return HttpResponse("No available stream", status=503)
                logger.info(
                    "[VOD-HEAD] Redirecting to provider URL: %s",
                    selected["final_stream_url"],
                )
                return HttpResponseRedirect(selected["final_stream_url"])

            path_parts = request.path.rstrip('/').split('/')
            if matched_session_id:
                logger.info(
                    "[VOD-HEAD] Adopting idle session %s (skip Redirect/mint)",
                    matched_session_id,
                )
                session_id = matched_session_id
            else:
                session_id = f"vod_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
                logger.info(f"[VOD-HEAD] Creating new session for HEAD: {session_id}")

            if profile_id:
                session_url = f"{'/'.join(path_parts)}/{session_id}/{profile_id}/"
            else:
                session_url = f"{'/'.join(path_parts)}/{session_id}"
        else:
            # Session already in URL, construct the current session URL
            session_url = request.path
            logger.info(f"[VOD-HEAD] Using existing session: {session_id}")

        selected = _select_vod_stream(
            content_type,
            content_id,
            preferred_m3u_account_id,
            preferred_stream_id,
            profile_id,
            session_id,
        )
        if not selected:
            logger.error(
                "[VOD-HEAD] No available provider with capacity for %s %s",
                content_type,
                content_id,
            )
            return _no_stream_response(content_type, selected)

        content_obj = selected["content_obj"]
        m3u_account = selected["m3u_account"]
        m3u_profile = selected["m3u_profile"]
        final_stream_url = selected["final_stream_url"]

        # Make a small range GET request to get content length since providers don't support HEAD
        # We'll use a tiny range to minimize data transfer but get the headers we need
        # Use M3U account's user agent as primary, client user agent as fallback
        m3u_user_agent = (
            m3u_account.get_user_agent_string() if m3u_account else None
        )
        headers = {
            'User-Agent': m3u_user_agent or client_user_agent or dispatcharr_user_agent(),
            'Accept': ACCEPT_MEDIA,
            'Range': 'bytes=0-1',  # Request only first 2 bytes
        }

        logger.info(f"[VOD-HEAD] Making small range GET request to provider: {final_stream_url}")
        response = requests.get(final_stream_url, headers=headers, timeout=30, allow_redirects=True, stream=True)

        # Check for range support - should be 206 for partial content
        if response.status_code == 206:
            # Parse Content-Range header to get total file size
            content_range = response.headers.get('Content-Range', '')
            if content_range:
                # Content-Range: bytes 0-1/1234567890
                total_size = content_range.split('/')[-1]
                logger.info(f"[VOD-HEAD] Got file size from Content-Range: {total_size}")
            else:
                logger.warning(f"[VOD-HEAD] No Content-Range header in 206 response")
                total_size = response.headers.get('Content-Length', '0')
        elif response.status_code == 200:
            # Server doesn't support range requests, use Content-Length from full response
            total_size = response.headers.get('Content-Length', '0')
            logger.info(f"[VOD-HEAD] Server doesn't support ranges, got Content-Length: {total_size}")
        else:
            logger.error(f"[VOD-HEAD] Provider GET request failed: {response.status_code}")
            return HttpResponse("Provider error", status=response.status_code)

        # Close the small range request - we don't need to keep this connection
        response.close()

        # Store the total content length in Redis for the persistent connection to use
        try:
            r = RedisClient.get_client()
            content_length_key = f"vod_content_length:{session_id}"
            r.set(content_length_key, total_size, ex=1800)  # Store for 30 minutes
            logger.info(f"[VOD-HEAD] Stored total content length {total_size} for session {session_id}")
        except Exception as e:
            logger.error(f"[VOD-HEAD] Failed to store content length in Redis: {e}")

        # HEAD only reports length and the session URL. The first GET creates
        # the persistent connection.
        provider_content_type = response.headers.get('Content-Type')

        if provider_content_type:
            content_type_header = provider_content_type
            logger.info(f"[VOD-HEAD] Using provider Content-Type: {content_type_header}")
        else:
            # Provider didn't send Content-Type, infer from URL
            inferred_content_type = infer_content_type_from_url(final_stream_url)
            if inferred_content_type:
                content_type_header = inferred_content_type
                logger.info(f"[VOD-HEAD] Provider missing Content-Type, inferred from URL: {content_type_header}")
            else:
                content_type_header = 'video/mp4'
                logger.info(f"[VOD-HEAD] No Content-Type from provider and could not infer from URL, using default: {content_type_header}")

        logger.info(f"[VOD-HEAD] Provider response - Total Size: {total_size}, Type: {content_type_header}")

        # Create response with content length and session URL header
        head_response = HttpResponse()
        head_response['Content-Length'] = total_size
        head_response['Content-Type'] = content_type_header
        head_response['Accept-Ranges'] = 'bytes'

        # Custom header with session URL for FUSE
        head_response['X-Session-URL'] = session_url
        head_response['X-Dispatcharr-Session'] = session_id

        logger.info(f"[VOD-HEAD] Returning HEAD response with session URL: {session_url}")
        return head_response

    except Exception as e:
        logger.error(f"[VOD-HEAD] Error in HEAD request: {e}", exc_info=True)
        return vod_error_response(e, prefix="HEAD error")

def build_vod_stats_data(redis_client):
    """
    Build the full VOD stats payload (with DB lookups) from Redis connection data.
    Returns a dict: {'vod_connections': [...], 'total_connections': N, 'timestamp': T}
    Used by both the vod_stats API view and the WebSocket push in _do_vod_stats_update.
    """
    try:
        # Get all VOD persistent connections (consolidated data)
        pattern = "vod_persistent_connection:*"
        cursor = 0
        connections = []
        current_time = time.time()

        while True:
            cursor, keys = redis_client.scan(cursor, match=pattern, count=100)

            for key in keys:
                try:
                    connection_data = redis_client.hgetall(key)

                    if connection_data:
                        # Extract session ID from key
                        session_id = key.replace('vod_persistent_connection:', '')

                        # Decode Redis hash data
                        combined_data = {}
                        for k, v in connection_data.items():
                            combined_data[k] = v

                        # Get content info from the connection data (using correct field names)
                        content_type = combined_data.get('content_obj_type', 'unknown')
                        content_uuid = combined_data.get('content_uuid', 'unknown')
                        client_id = session_id

                        # Get content info with enhanced metadata
                        content_name = "Unknown"
                        content_metadata = {}
                        try:
                            if content_type == 'movie':
                                content_obj = Movie.objects.select_related('logo').get(uuid=content_uuid)
                                content_name = content_obj.name

                                # Get duration from content object
                                duration_secs = None
                                if hasattr(content_obj, 'duration_secs') and content_obj.duration_secs:
                                    duration_secs = content_obj.duration_secs

                                # If we don't have duration_secs, try to calculate it from file size and position data
                                if not duration_secs:
                                    file_size_bytes = int(combined_data.get('total_content_size', 0))
                                    last_seek_byte = int(combined_data.get('last_seek_byte', 0))
                                    last_seek_percentage = float(combined_data.get('last_seek_percentage', 0.0))

                                    # Calculate position if we have the required data
                                    if file_size_bytes and file_size_bytes > 0 and last_seek_percentage > 0:
                                        # If we know the seek percentage and current time position, we can estimate duration
                                        # But we need to know the current time position in seconds first
                                        # For now, let's use a rough estimate based on file size and typical bitrates
                                        # This is a fallback - ideally duration should be in the database
                                        estimated_duration = 6000  # 100 minutes as default for movies
                                        duration_secs = estimated_duration

                                content_metadata = {
                                    'year': content_obj.year,
                                    'rating': content_obj.rating,
                                    'genre': content_obj.genre,
                                    'duration_secs': duration_secs,
                                    'description': content_obj.description,
                                    'logo_url': content_obj.logo.url if content_obj.logo else None,
                                    'tmdb_id': content_obj.tmdb_id,
                                    'imdb_id': content_obj.imdb_id
                                }
                            elif content_type == 'episode':
                                content_obj = Episode.objects.select_related('series', 'series__logo').get(uuid=content_uuid)
                                content_name = f"{content_obj.series.name} - {content_obj.name}"

                                # Get duration from content object
                                duration_secs = None
                                if hasattr(content_obj, 'duration_secs') and content_obj.duration_secs:
                                    duration_secs = content_obj.duration_secs

                                # If we don't have duration_secs, estimate for episodes
                                if not duration_secs:
                                    estimated_duration = 2400  # 40 minutes as default for episodes
                                    duration_secs = estimated_duration

                                content_metadata = {
                                    'series_name': content_obj.series.name,
                                    'episode_name': content_obj.name,
                                    'season_number': content_obj.season_number,
                                    'episode_number': content_obj.episode_number,
                                    'air_date': content_obj.air_date.isoformat() if content_obj.air_date else None,
                                    'rating': content_obj.rating,
                                    'duration_secs': duration_secs,
                                    'description': content_obj.description,
                                    'logo_url': content_obj.series.logo.url if content_obj.series.logo else None,
                                    'series_year': content_obj.series.year,
                                    'series_genre': content_obj.series.genre,
                                    'tmdb_id': content_obj.tmdb_id,
                                    'imdb_id': content_obj.imdb_id
                                }
                        except:
                            pass

                        # Get M3U profile information
                        m3u_profile_info = {}
                        m3u_profile_id = combined_data.get('m3u_profile_id')
                        if m3u_profile_id:
                            try:
                                from apps.m3u.models import M3UAccountProfile

                                profile = M3UAccountProfile.objects.select_related('m3u_account__user_agent').get(id=m3u_profile_id)
                                m3u_profile_info = {
                                    'profile_name': profile.name,
                                    'account_name': profile.m3u_account.name,
                                    'account_id': profile.m3u_account.id,
                                    'max_streams': profile.m3u_account.max_streams,
                                    'm3u_profile_id': int(m3u_profile_id),
                                }
                            except Exception as e:
                                logger.warning(f"Could not fetch M3U profile {m3u_profile_id}: {e}")

                        # Also try to get profile info from stored data if database lookup fails
                        if not m3u_profile_info and combined_data.get('m3u_profile_name'):
                            m3u_profile_info = {
                                'profile_name': combined_data.get('m3u_profile_name', 'Unknown Profile'),
                                'm3u_profile_id': combined_data.get('m3u_profile_id'),
                                'account_name': 'Unknown Account'  # We don't store account name directly
                            }

                        # Calculate estimated current position based on seek percentage or last known position
                        last_known_position = int(combined_data.get('position_seconds', 0))
                        last_position_update = combined_data.get('last_position_update')
                        last_seek_percentage = float(combined_data.get('last_seek_percentage', 0.0))
                        last_seek_timestamp = float(combined_data.get('last_seek_timestamp', 0.0))
                        estimated_position = last_known_position

                        # If we have seek percentage and content duration, calculate position from that
                        if last_seek_percentage > 0 and content_metadata.get('duration_secs'):
                            try:
                                duration_secs = int(content_metadata['duration_secs'])
                                # Calculate position from seek percentage
                                seek_position = int((last_seek_percentage / 100) * duration_secs)

                                # If we have a recent seek timestamp, add elapsed time since seek
                                if last_seek_timestamp > 0:
                                    elapsed_since_seek = current_time - last_seek_timestamp
                                    # Add elapsed time but don't exceed content duration
                                    estimated_position = min(
                                        seek_position + int(elapsed_since_seek),
                                        duration_secs
                                    )
                                else:
                                    estimated_position = seek_position
                            except (ValueError, TypeError):
                                pass
                        elif last_position_update and content_metadata.get('duration_secs'):
                            # Fallback: use time-based estimation from position_seconds
                            try:
                                update_timestamp = float(last_position_update)
                                elapsed_since_update = current_time - update_timestamp
                                # Add elapsed time to last known position, but don't exceed content duration
                                estimated_position = min(
                                    last_known_position + int(elapsed_since_update),
                                    int(content_metadata['duration_secs'])
                                )
                            except (ValueError, TypeError):
                                # If timestamp parsing fails, fall back to last known position
                                estimated_position = last_known_position

                        connection_info = {
                            'content_type': content_type,
                            'content_uuid': content_uuid,
                            'content_name': content_name,
                            'content_metadata': content_metadata,
                            'm3u_profile': m3u_profile_info,
                            'client_id': client_id,
                            'client_ip': combined_data.get('client_ip', 'Unknown'),
                            'user_id': combined_data.get('user_id', '0'),
                            'user_agent': combined_data.get('client_user_agent', 'Unknown'),
                            'connected_at': combined_data.get('created_at'),
                            'last_activity': combined_data.get('last_activity'),
                            'm3u_profile_id': m3u_profile_id,
                            'position_seconds': estimated_position,  # Use estimated position
                            'last_known_position': last_known_position,  # Include raw position for debugging
                            'last_position_update': last_position_update,  # Include timestamp for frontend use
                            'bytes_sent': int(combined_data.get('bytes_sent', 0)),
                            # Seek/range information for position calculation and frontend display
                            'last_seek_byte': int(combined_data.get('last_seek_byte', 0)),
                            'last_seek_percentage': float(combined_data.get('last_seek_percentage', 0.0)),
                            'total_content_size': int(combined_data.get('total_content_size', 0)),
                            'last_seek_timestamp': float(combined_data.get('last_seek_timestamp', 0.0))
                        }

                        # Calculate connection duration
                        duration_calculated = False
                        if connection_info['connected_at']:
                            try:
                                connected_time = float(connection_info['connected_at'])
                                duration = current_time - connected_time
                                connection_info['duration'] = int(duration)
                                duration_calculated = True
                            except:
                                pass

                        # Fallback: use last_activity if connected_at is not available
                        if not duration_calculated and connection_info['last_activity']:
                            try:
                                last_activity_time = float(connection_info['last_activity'])
                                # Estimate connection duration using client_id timestamp if available
                                if connection_info['client_id'].startswith('vod_'):
                                    # Extract timestamp from client_id (format: vod_timestamp_random)
                                    parts = connection_info['client_id'].split('_')
                                    if len(parts) >= 2:
                                        client_start_time = float(parts[1]) / 1000.0  # Convert ms to seconds
                                        duration = current_time - client_start_time
                                        connection_info['duration'] = int(duration)
                                        duration_calculated = True
                            except:
                                pass

                        # Final fallback
                        if not duration_calculated:
                            connection_info['duration'] = 0

                        connections.append(connection_info)

                except Exception as e:
                    logger.error(f"Error processing connection key {key}: {e}")

            if cursor == 0:
                break

        # Group connections by content
        content_stats = {}
        for conn in connections:
            content_key = f"{conn['content_type']}:{conn['content_uuid']}"
            if content_key not in content_stats:
                content_stats[content_key] = {
                    'content_type': conn['content_type'],
                    'content_name': conn['content_name'],
                    'content_uuid': conn['content_uuid'],
                    'content_metadata': conn['content_metadata'],
                    'connection_count': 0,
                    'connections': []
                }
            content_stats[content_key]['connection_count'] += 1
            content_stats[content_key]['connections'].append(conn)

        return {
            'vod_connections': list(content_stats.values()),
            'total_connections': len(connections),
            'timestamp': current_time
        }

    except Exception as e:
        logger.error(f"Error building VOD stats: {e}")
        return {'vod_connections': [], 'total_connections': 0, 'timestamp': time.time()}
    finally:
        close_old_connections()


@api_view(["GET"])
@permission_classes([IsAdmin])
def vod_stats(request):
    """Get current VOD connection statistics"""
    try:
        connection_manager = MultiWorkerVODConnectionManager.get_instance()
        redis_client = connection_manager.redis_client

        if not redis_client:
            return JsonResponse({'error': 'Redis not available'}, status=500)

        return JsonResponse(build_vod_stats_data(redis_client))

    except Exception as e:
        logger.error(f"Error getting VOD stats: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@api_view(["POST"])
@permission_classes([IsAdmin])
def stop_vod_client(request):
    """Stop a specific VOD client connection using stop signal mechanism"""
    try:
        # Parse request body
        import json
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        client_id = data.get('client_id')
        if not client_id:
            return JsonResponse({'error': 'No client_id provided'}, status=400)

        logger.info(f"Request to stop VOD client: {client_id}")

        # Get Redis client
        connection_manager = MultiWorkerVODConnectionManager.get_instance()
        redis_client = connection_manager.redis_client

        if not redis_client:
            return JsonResponse({'error': 'Redis not available'}, status=500)

        # Check if connection exists
        connection_key = f"vod_persistent_connection:{client_id}"
        connection_data = redis_client.hgetall(connection_key)
        if not connection_data:
            logger.warning(f"VOD connection not found: {client_id}")
            return JsonResponse({'error': 'Connection not found'}, status=404)

        # Set a stop signal key that the worker will check
        stop_key = get_vod_client_stop_key(client_id)
        redis_client.setex(stop_key, 60, "true")  # 60 second TTL

        logger.info(f"Set stop signal for VOD client: {client_id}")

        return JsonResponse({
            'message': 'VOD client stop signal sent',
            'client_id': client_id,
            'stop_key': stop_key
        })

    except Exception as e:
        logger.error(f"Error stopping VOD client: {e}", exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)

@api_view(["GET"])
@permission_classes([AllowAny])
def stream_xc_movie(request, username, password, stream_id, extension):
    from apps.vod.models import M3UMovieRelation

    session_id = request.GET.get('session_id')
    profile_id = request.GET.get('profile_id')

    user, error = authorize_xc_client(request, username, password, "XC_API")
    if error is not None:
        return error

    if not is_vod_movies_enabled(user=user):
        return JsonResponse({"error": "Forbidden"}, status=403)

    # Users with movie access get it from all active M3U accounts
    filters = {"movie_id": stream_id, "m3u_account__is_active": True}

    try:
        # Order by account priority to get the best relation when multiple exist
        movie_relation = M3UMovieRelation.objects.select_related('movie').filter(**filters).order_by('-m3u_account__priority', 'id').first()
        if not movie_relation:
            return JsonResponse({"error": "Movie not found"}, status=404)
    except (M3UMovieRelation.DoesNotExist, M3UMovieRelation.MultipleObjectsReturned):
        return JsonResponse({"error": "Movie not found"}, status=404)

    return stream_vod(
        request._request,
        'movie',
        movie_relation.movie.uuid,
        session_id,
        profile_id,
        user,
        check_network=False,
    )

@api_view(["GET"])
@permission_classes([AllowAny])
def stream_xc_episode(request, username, password, stream_id, extension):
    from apps.vod.models import M3UEpisodeRelation

    session_id = request.GET.get('session_id')
    profile_id = request.GET.get('profile_id')

    user, error = authorize_xc_client(request, username, password, "XC_API")
    if error is not None:
        return error

    if not is_vod_series_enabled(user=user):
        return JsonResponse({"error": "Forbidden"}, status=403)

    # Users with series access get episodes from all active M3U accounts
    filters = {"episode_id": stream_id, "m3u_account__is_active": True}

    episode_relation = M3UEpisodeRelation.objects.select_related('episode').filter(**filters).order_by('-m3u_account__priority', 'id').first()
    if not episode_relation:
        return JsonResponse({"error": "Episode not found"}, status=404)

    return stream_vod(
        request._request,
        'episode',
        episode_relation.episode.uuid,
        session_id,
        profile_id,
        user,
        check_network=False,
    )

"""
Enhanced VOD Connection Manager with Redis-based connection sharing for multi-worker environments
"""

import time
import json
import logging
import threading
import requests
import os
import mimetypes
from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import urlparse
from typing import Optional, Dict, Any, NamedTuple

from gevent import Timeout as GeventTimeout, monkey
from urllib3.exceptions import ProtocolError
from urllib3.util import Timeout
from django.http import StreamingHttpResponse, HttpResponse
from core.utils import ACCEPT_MEDIA, RedisClient
from apps.vod.models import Movie, Episode
from apps.m3u.models import M3UAccountProfile
from apps.proxy.vod_proxy.utils import UNKNOWN_CLIENT, vod_error_response

logger = logging.getLogger("vod_proxy")


class _ClosingVODStream:
    """Stream iterator that also runs ``on_close`` when the response is closed.

    Closing a generator that never started runs none of its body, so the
    ``finally`` that drops this request's active_streams reservation never runs.
    ``on_close`` covers that case; it is a no-op once the body has started.
    """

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
            self._on_close()


# Mid-stream upstream failures that warrant a transparent Range reopen.
_UPSTREAM_RETRY_EXCEPTIONS = (
    requests.exceptions.ReadTimeout,
    requests.exceptions.ConnectTimeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    ProtocolError,
)

# Consecutive failed reopens before giving up. Successful chunks reset the count.
_MAX_CONSECUTIVE_UPSTREAM_RETRIES = 3

# Both providers share the startup budget. The read timeout limits
# inactivity while waiting for one provider's response headers.
STARTUP_BUDGET = 20.0
HEADER_TIMEOUT = 10.0

# Window for a session's previous connection to close. It is how long an idle
# session's state outlives its last stream (so a reconnect can rejoin it) and
# how long a new request from the same viewer waits for a connection that is
# still closing before it starts a session of its own.
SESSION_SETTLE_SECONDS = 1
_SETTLE_POLL_SECONDS = 0.05

# A stop signalled to hand a session over only matters while that stream is
# still running, so it expires quickly instead of lingering for a later reuse.
_HANDOFF_STOP_TTL_SECONDS = 5

# Chunks between checks of the stop signal. At 8 KiB per chunk this is 256 KiB,
# about 0.4 s at 5 Mbps, so a handoff still finishes inside the one-second
# settle window without hitting Redis on every few chunks.
_STOP_CHECK_INTERVAL_CHUNKS = 32
# Chunks between refreshes of the session's activity and byte counters.
_STATE_REFRESH_INTERVAL_CHUNKS = 100

# user_id stored on sessions that have no authenticated user.
ANONYMOUS_USER_ID = "unknown"


class SessionMatch(NamedTuple):
    """An earlier session of the same viewer on the same content."""

    session_id: str
    active: bool


def session_user_id(user):
    """The user_id stored on a session for ``user``, or the anonymous marker if none."""
    return str(user.id) if user else ANONYMOUS_USER_ID


def _client_identity(stored, current):
    """True when both sides name the same client, and that name is a real one.

    ``get_client_info`` stores ``UNKNOWN_CLIENT`` when the address or user agent
    is missing. Two such requests are not the same client, so that value never
    matches, any more than an empty one does.
    """
    return bool(stored and stored != UNKNOWN_CLIENT and stored == current)


def _session_matches(data, client_ip, client_user_agent, utc_start, utc_end, offset):
    """True when an earlier session was opened by the same kind of request.

    ``data`` is the session hash, already known to be for the same content and
    user. The client address and user agent must both be real and equal, and
    so must the timeshift fields, which are all empty for an ordinary movie
    or episode.

    Idle and active resumes both need every field to match, so the settle
    window after one viewer stops cannot hand that session to another viewer.
    """
    stored_client_ip = data.get('client_ip', '')
    stored_user_agent = data.get('client_user_agent', '')
    return bool(
        _client_identity(stored_client_ip, client_ip)
        and _client_identity(stored_user_agent, client_user_agent)
        and data.get('utc_start', '') == (utc_start or "")
        and data.get('utc_end', '') == (utc_end or "")
        and data.get('offset', '') == (str(offset) if offset else "")
    )


def _retryable_open_error(error):
    """Retry a peer reset or read timeout while waiting for headers."""
    if isinstance(error, requests.ReadTimeout):
        return True

    # Exclude subclasses such as ProxyError, SSLError and ConnectTimeout.
    if type(error) is not requests.ConnectionError:
        return False

    # urllib3 wraps RemoteDisconnected (a ConnectionResetError) in
    # ProtocolError. Check the exception types, not the message text.
    for arg in error.args:
        causes = arg.args if isinstance(arg, ProtocolError) else (arg,)
        if any(isinstance(cause, ConnectionResetError) for cause in causes):
            return True
    return False


# Atomic active_streams mutations. These run as Redis Lua so INCR/DECR never
# contend with the session metadata lock used for ownership, seek info, and
# get_stream header updates. One EVALSHA round-trip each.
_LUA_INCR_ACTIVE_STREAMS = """
-- vod_incr_as
local key = KEYS[1]
local activity = ARGV[1]
if redis.call('EXISTS', key) == 0 then
  return 0
end
local new_count = redis.call('HINCRBY', key, 'active_streams', 1)
redis.call('HSET', key, 'last_activity', activity, 'joined', '1')
return new_count
"""

# Keep the session ID and active_streams reservation across the switch.
# A sibling can join and leave before we check the count, so also check
# the marker set by the first increment.
_LUA_REBIND_STARTUP = """
-- vod_rebind_startup
local key = KEYS[1]
local state = redis.call(
  'HMGET', key, 'created_at', 'worker_id', 'm3u_profile_id',
  'active_streams', 'request_count', 'bytes_sent', 'joined'
)
-- The Redis client may replay the command after a lost reply.
if state[1] == ARGV[1] and state[3] == ARGV[4] then
  return 1
end
-- Match the creator and original profile, then check for any use.
if state[1] ~= ARGV[1] or state[2] ~= ARGV[2] or state[3] ~= ARGV[3]
   or state[4] ~= '1' or state[5] ~= '0' or state[6] ~= '0' or state[7] then
  return 0
end
redis.call(
  'HSET', key, 'm3u_profile_id', ARGV[4],
  'stream_url', ARGV[5], 'headers', ARGV[6]
)
return 1
"""

_LUA_DECR_ACTIVE_STREAMS = """
-- vod_decr_as
local key = KEYS[1]
local activity = ARGV[1]
if redis.call('EXISTS', key) == 0 or
   (ARGV[2] ~= '' and redis.call('HGET', key, 'created_at') ~= ARGV[2]) then
  return {-1, 0}
end
local current = tonumber(redis.call('HGET', key, 'active_streams') or '0')
if current <= 0 then
  return {0, 0}
end
local new_count = current - 1
redis.call('HSET', key, 'active_streams', new_count, 'last_activity', activity)
return {1, new_count}
"""

_LUA_CLEANUP_IF_IDLE = """
-- vod_cleanup_idle
local conn_key = KEYS[1]
if redis.call('EXISTS', conn_key) == 0 then
  return 1
end
if ARGV[1] ~= '' and redis.call('HGET', conn_key, 'created_at') ~= ARGV[1] then
  return 0
end
local current = tonumber(redis.call('HGET', conn_key, 'active_streams') or '0')
if current > 0 then
  return 0
end
-- Delete only the session hash. Do not DEL the metadata lock: another worker
-- may hold it for ownership/seek updates, and removing it would let a late
-- HSET recreate a zombie session without a coherent active_streams field.
redis.call('DEL', conn_key)
return 1
"""

# Metadata HSET only when the session hash still exists. Prevents a worker that
# held the metadata lock across idle cleanup from recreating a zombie hash.
_LUA_META_SAVE_IF_EXISTS = """
-- vod_meta_save_if_exists
local key = KEYS[1]
local ttl = tonumber(ARGV[1])
if redis.call('EXISTS', key) == 0 then
  return 0
end
for i = 2, #ARGV, 2 do
  redis.call('HSET', key, ARGV[i], ARGV[i + 1])
end
if ttl and ttl > 0 then
  redis.call('EXPIRE', key, ttl)
end
return 1
"""

# Cache register_script handles per redis client (EVALSHA thereafter).
_vod_script_cache: Dict[int, Dict[str, Any]] = {}


def get_vod_client_stop_key(client_id):
    """Get the Redis key for signaling a VOD client to stop"""
    return f"vod_proxy:client:{client_id}:stop"


def infer_content_type_from_url(url: str) -> Optional[str]:
    """
    Infer MIME type from file extension in URL

    Args:
        url: The stream URL

    Returns:
        MIME type string or None if cannot be determined
    """
    try:
        parsed_url = urlparse(url)
        path = parsed_url.path

        # Extract file extension
        _, ext = os.path.splitext(path)
        ext = ext.lower()

        # Common video format mappings
        video_mime_types = {
            '.mp4': 'video/mp4',
            '.mkv': 'video/x-matroska',
            '.avi': 'video/x-msvideo',
            '.mov': 'video/quicktime',
            '.wmv': 'video/x-ms-wmv',
            '.flv': 'video/x-flv',
            '.webm': 'video/webm',
            '.m4v': 'video/x-m4v',
            '.3gp': 'video/3gpp',
            '.ts': 'video/mp2t',
            '.m3u8': 'application/x-mpegURL',
            '.mpg': 'video/mpeg',
            '.mpeg': 'video/mpeg',
        }

        if ext in video_mime_types:
            logger.debug(f"Inferred content type '{video_mime_types[ext]}' from extension '{ext}' in URL: {url}")
            return video_mime_types[ext]

        # Fallback to mimetypes module
        mime_type, _ = mimetypes.guess_type(path)
        if mime_type and mime_type.startswith('video/'):
            logger.debug(f"Inferred content type '{mime_type}' using mimetypes for URL: {url}")
            return mime_type

        logger.debug(f"Could not infer content type from URL: {url}")
        return None

    except Exception as e:
        logger.warning(f"Error inferring content type from URL '{url}': {e}")
        return None


class SerializableConnectionState:
    """Serializable connection state that can be stored in Redis"""

    def __init__(self, session_id: str, stream_url: str, headers: dict,
                 content_length: str = None, content_type: str = None,
                 final_url: str = None, m3u_profile_id: int = None,
                 # Session metadata fields (previously stored in vod_session key)
                 content_obj_type: str = None, content_uuid: str = None,
                 content_name: str = None, client_ip: str = None,
                 client_user_agent: str = None, utc_start: str = None,
                 utc_end: str = None, offset: str = None,
                 worker_id: str = None, connection_type: str = "redis_backed", user_id: str = ANONYMOUS_USER_ID):
        self.session_id = session_id
        self.stream_url = stream_url
        self.headers = headers
        self.content_length = content_length
        self.content_type = content_type
        self.final_url = final_url
        self.m3u_profile_id = m3u_profile_id  # Store M3U profile ID for connection counting
        self.last_activity = time.time()
        self.request_count = 0
        self.active_streams = 0
        self.user_id = user_id

        # Session metadata (consolidated from vod_session key)
        self.content_obj_type = content_obj_type
        self.content_uuid = content_uuid
        self.content_name = content_name
        self.client_ip = client_ip
        self.client_user_agent = client_user_agent
        self.utc_start = utc_start or ""
        self.utc_end = utc_end or ""
        self.offset = offset or ""
        self.worker_id = worker_id
        self.connection_type = connection_type
        self.created_at = time.time()

        # Additional tracking fields
        self.bytes_sent = 0
        self.position_seconds = 0

        # Range/seek tracking for position calculation
        self.last_seek_byte = 0
        self.last_seek_percentage = 0.0
        self.total_content_size = 0
        self.last_seek_timestamp = 0.0

    def to_dict(self):
        """Convert to dictionary for Redis storage"""
        return {
            'session_id': self.session_id or '',
            'stream_url': self.stream_url or '',
            'headers': json.dumps(self.headers or {}),
            'content_length': str(self.content_length) if self.content_length is not None else '',
            'content_type': self.content_type or '',
            'final_url': self.final_url or '',
            'm3u_profile_id': str(self.m3u_profile_id) if self.m3u_profile_id is not None else '',
            'last_activity': str(self.last_activity),
            'request_count': str(self.request_count),
            'active_streams': str(self.active_streams),
            # Session metadata
            'content_obj_type': self.content_obj_type or '',
            'content_uuid': self.content_uuid or '',
            'content_name': self.content_name or '',
            'client_ip': self.client_ip or '',
            'client_user_agent': self.client_user_agent or '',
            'utc_start': self.utc_start or '',
            'utc_end': self.utc_end or '',
            'offset': self.offset or '',
            'worker_id': self.worker_id or '',
            'connection_type': self.connection_type or 'redis_backed',
            'created_at': str(self.created_at),
            # Additional tracking fields
            'bytes_sent': str(self.bytes_sent),
            'position_seconds': str(self.position_seconds),
            # Range/seek tracking
            'last_seek_byte': str(self.last_seek_byte),
            'last_seek_percentage': str(self.last_seek_percentage),
            'total_content_size': str(self.total_content_size),
            'last_seek_timestamp': str(self.last_seek_timestamp),
            'user_id': str(self.user_id),
        }

    @classmethod
    def from_dict(cls, data: dict):
        """Create from dictionary loaded from Redis"""
        obj = cls(
            session_id=data['session_id'],
            stream_url=data['stream_url'],
            headers=json.loads(data['headers']) if data['headers'] else {},
            content_length=data.get('content_length') if data.get('content_length') else None,
            content_type=data.get('content_type') or None,
            final_url=data.get('final_url') if data.get('final_url') else None,
            m3u_profile_id=int(data.get('m3u_profile_id')) if data.get('m3u_profile_id') else None,
            # Session metadata
            content_obj_type=data.get('content_obj_type') or None,
            content_uuid=data.get('content_uuid') or None,
            content_name=data.get('content_name') or None,
            client_ip=data.get('client_ip') or None,
            client_user_agent=data.get('client_user_agent') or data.get('user_agent') or None,
            utc_start=data.get('utc_start') or '',
            utc_end=data.get('utc_end') or '',
            offset=data.get('offset') or '',
            worker_id=data.get('worker_id') or None,
            connection_type=data.get('connection_type', 'redis_backed'),
            user_id=data.get('user_id', ANONYMOUS_USER_ID)
        )
        obj.last_activity = float(data.get('last_activity', time.time()))
        obj.request_count = int(data.get('request_count', 0))
        obj.active_streams = int(data.get('active_streams', 0))
        obj.created_at = float(data.get('created_at', time.time()))
        # Additional tracking fields
        obj.bytes_sent = int(data.get('bytes_sent', 0))
        obj.position_seconds = int(data.get('position_seconds', 0))
        # Range/seek tracking
        obj.last_seek_byte = int(data.get('last_seek_byte', 0))
        obj.last_seek_percentage = float(data.get('last_seek_percentage', 0.0))
        obj.total_content_size = int(data.get('total_content_size', 0))
        obj.last_seek_timestamp = float(data.get('last_seek_timestamp', 0.0))
        return obj


class RedisBackedVODConnection:
    """Redis-backed VOD connection that can be accessed from any worker"""

    def __init__(self, session_id: str, redis_client=None):
        self.session_id = session_id
        self.redis_client = redis_client or RedisClient.get_client()
        self.connection_key = f"vod_persistent_connection:{session_id}"
        self.lock_key = f"vod_connection_lock:{session_id}"
        self.local_session = None  # Local requests session
        self.local_response = None  # Local current response
        self._created_at = None

    def _close_local_http(self, extra_response=None):
        """Close this worker's provider HTTP handles. Does not touch Redis."""
        seen = set()
        for http_resp in (extra_response, self.local_response):
            if http_resp is None or id(http_resp) in seen:
                continue
            seen.add(id(http_resp))
            try:
                http_resp.close()
            except Exception:
                pass
        self.local_response = None
        if self.local_session:
            try:
                self.local_session.close()
            except Exception:
                pass
            self.local_session = None

    def _get_connection_state(self) -> Optional[SerializableConnectionState]:
        """Get connection state from Redis"""
        if not self.redis_client:
            return None

        try:
            data = self.redis_client.hgetall(self.connection_key)
            if not data:
                return None

            # Convert bytes keys/values to strings if needed
            if isinstance(list(data.keys())[0], bytes):
                data = {k: v for k, v in data.items()}

            return SerializableConnectionState.from_dict(data)
        except Exception as e:
            logger.error(f"[{self.session_id}] Error getting connection state from Redis: {e}")
            return None

    def _save_connection_state(self, state: SerializableConnectionState,
                               include_active_streams: bool = False):
        """Save connection state to Redis.

        By default omits ``active_streams`` so metadata writes (ownership,
        seek info, get_stream headers) cannot clobber the atomic counter
        maintained by ``increment_active_streams`` / ``decrement_*``.
        Pass ``include_active_streams=True`` only when creating a new session.

        Metadata saves are applied only if the session hash still exists, so a
        late write after idle cleanup cannot recreate a zombie session.
        """
        if not self.redis_client:
            return False

        try:
            data = state.to_dict()
            if not include_active_streams:
                data.pop('active_streams', None)

            # Log the data being saved for debugging
            logger.trace(f"[{self.session_id}] Saving connection state: {data}")

            # Verify all values are valid for Redis
            for key, value in data.items():
                if value is None:
                    logger.error(f"[{self.session_id}] None value found for key '{key}' - this should not happen")
                    return False

            if include_active_streams:
                # Session creation: key may not exist yet.
                self.redis_client.hset(self.connection_key, mapping=data)
                self.redis_client.expire(self.connection_key, 3600)
                return True

            # Flat field/value list for Lua: TTL, then pairs
            args = ['3600']
            for field, value in data.items():
                args.extend([str(field), str(value)])

            saved = int(
                self._vod_scripts()['meta_save'](
                    keys=[self.connection_key],
                    args=args,
                )
                or 0
            )
            if not saved:
                logger.debug(
                    f"[{self.session_id}] Skipped metadata save; session no longer exists"
                )
                return False
            return True
        except Exception as e:
            logger.error(f"[{self.session_id}] Error saving connection state to Redis: {e}")
            return False

    def _acquire_lock(self, timeout: int = 10) -> bool:
        """Acquire distributed lock for session metadata operations.

        Not used for active_streams accounting; that is Redis-atomic via Lua.
        """
        if not self.redis_client:
            return False

        try:
            return bool(
                self.redis_client.set(self.lock_key, "locked", nx=True, ex=timeout)
            )
        except Exception as e:
            logger.error(f"[{self.session_id}] Error acquiring lock: {e}")
            return False

    def _release_lock(self):
        """Release distributed lock"""
        if not self.redis_client:
            return

        try:
            self.redis_client.delete(self.lock_key)
        except Exception as e:
            logger.error(f"[{self.session_id}] Error releasing lock: {e}")

    def _vod_scripts(self) -> Dict[str, Any]:
        """Lazily register Lua scripts once per Redis client (EVALSHA thereafter)."""
        client = self.redis_client
        cache_key = id(client)
        cached = _vod_script_cache.get(cache_key)
        if cached is None:
            cached = {
                'incr': client.register_script(_LUA_INCR_ACTIVE_STREAMS),
                'decr': client.register_script(_LUA_DECR_ACTIVE_STREAMS),
                'cleanup': client.register_script(_LUA_CLEANUP_IF_IDLE),
                'meta_save': client.register_script(_LUA_META_SAVE_IF_EXISTS),
            }
            _vod_script_cache[cache_key] = cached
        return cached

    def create_connection(self, stream_url: str, headers: dict, m3u_profile_id: int = None,
                         # Session metadata (consolidated from vod_session key)
                         content_obj_type: str = None, content_uuid: str = None,
                         content_name: str = None, client_ip: str = None,
                         client_user_agent: str = None, utc_start: str = None,
                         utc_end: str = None, offset: str = None,
                         worker_id: str = None, user=None):
        """Create Redis connection state.

        Returns ``"created"`` (hash written with active_streams=1),
        ``"exists"`` (caller must HINCRBY), or ``False`` on lock/write failure.
        """
        if not self._acquire_lock():
            # Creator writes the hash before releasing the lock, so a lock miss
            # after that write should join, not fail as a hard error.
            if self._get_connection_state():
                logger.info(
                    f"[{self.session_id}] Connection exists after lock miss"
                )
                return "exists"
            logger.warning(f"[{self.session_id}] Could not acquire lock for connection creation")
            return False

        try:
            # Check if connection already exists
            existing_state = self._get_connection_state()
            if existing_state:
                logger.info(f"[{self.session_id}] Connection already exists in Redis")
                return "exists"

            # Create new connection state with consolidated session metadata
            state = SerializableConnectionState(
                session_id=self.session_id,
                stream_url=stream_url,
                headers=headers,
                m3u_profile_id=m3u_profile_id,
                # Session metadata
                content_obj_type=content_obj_type,
                content_uuid=content_uuid,
                content_name=content_name,
                client_ip=client_ip,
                client_user_agent=client_user_agent,
                utc_start=utc_start,
                utc_end=utc_end,
                offset=offset,
                worker_id=worker_id,
                user_id=session_user_id(user)
            )
            # Seed 1 so the profile slot is never held while the session looks idle.
            state.active_streams = 1
            success = self._save_connection_state(state, include_active_streams=True)

            if success:
                self._created_at = str(state.created_at)
                logger.info(
                    f"[{self.session_id}] Created new connection state in Redis "
                    f"with consolidated session metadata"
                )
                return "created"

            return False
        finally:
            self._release_lock()

    def rebind_startup(self, worker_id, old_profile_id, alternate):
        """Switch providers only while the creator owns the session alone."""
        if self._created_at is None:
            return False

        # Don't forward authorization or origin hints to another account.
        headers = {
            'Accept': ACCEPT_MEDIA,
            'User-Agent': alternate['m3u_account'].get_user_agent_string(),
        }
        return bool(
            self.redis_client.eval(
                _LUA_REBIND_STARTUP,
                1,
                self.connection_key,
                self._created_at,
                worker_id,
                old_profile_id,
                alternate['m3u_profile'].id,
                alternate['final_stream_url'],
                json.dumps(headers),
            )
        )

    def get_stream(self, range_header: str = None, *, deadline=None):
        """Get stream with optional range header - works across workers"""
        # Get connection state from Redis
        state = self._get_connection_state()
        if not state:
            logger.error(f"[{self.session_id}] No connection state found in Redis")
            return None

        # Update activity and increment request count
        state.last_activity = time.time()
        state.request_count += 1

        response = None
        try:
            # Create local session if needed
            if not self.local_session:
                self.local_session = requests.Session()

            # Prepare headers
            headers = state.headers.copy()
            if range_header:
                # Validate range against content length if available
                if state.content_length:
                    validated_range = self._validate_range_header(range_header, int(state.content_length))
                    if validated_range is None:
                        logger.warning(f"[{self.session_id}] Range not satisfiable: {range_header}")
                        return None
                    range_header = validated_range

                headers['Range'] = range_header
                logger.info(f"[{self.session_id}] Setting Range header: {range_header}")

            # Use final URL if available, otherwise original URL
            target_url = state.final_url if state.final_url else state.stream_url
            allow_redirects = not state.final_url  # Only follow redirects if we don't have final URL

            logger.info(f"[{self.session_id}] Making request #{state.request_count} to {'final' if state.final_url else 'original'} URL")

            timeout = (10, 10)
            guard = nullcontext()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise requests.Timeout("VOD startup deadline expired")

                # Redirects and slow headers can reset socket timeouts.
                # In gevent, apply the deadline only until headers arrive.
                if monkey.is_module_patched("socket"):
                    timeout = (10, HEADER_TIMEOUT)
                    guard = GeventTimeout(
                        remaining,
                        requests.Timeout("VOD startup deadline expired"),
                    )
                else:
                    timeout = Timeout(
                        total=remaining, connect=10, read=HEADER_TIMEOUT
                    )

            with guard:
                response = self.local_session.get(
                    target_url,
                    headers=headers,
                    stream=True,
                    timeout=timeout,
                    allow_redirects=allow_redirects,
                )

            # If the cached final_url returned an error (e.g. an ephemeral dispatcharr session
            # that has since expired), clear it and retry from the original stream_url.
            if response.status_code >= 400 and state.final_url:
                logger.warning(
                    f"[{self.session_id}] Cached final_url returned {response.status_code}, "
                    f"clearing and retrying from stream_url"
                )
                response.close()
                state.final_url = None
                response = self.local_session.get(
                    state.stream_url,
                    headers=headers,
                    stream=True,
                    timeout=(10, 10),
                    allow_redirects=True
                )

            response.raise_for_status()

            # Update state with response info on first request
            if state.request_count == 1:
                if not state.content_length:
                    # Try to get full file size from Content-Range header first (for range requests)
                    content_range = response.headers.get('content-range')
                    if content_range and '/' in content_range:
                        try:
                            # Parse "bytes 0-1023/12653476926" to get total size
                            total_size = content_range.split('/')[-1]
                            if total_size.isdigit():
                                state.content_length = total_size
                                logger.debug(f"[{self.session_id}] Got full file size from Content-Range: {total_size}")
                            else:
                                # Fallback to Content-Length for partial size
                                state.content_length = response.headers.get('content-length')
                        except Exception as e:
                            logger.warning(f"[{self.session_id}] Error parsing Content-Range: {e}")
                            state.content_length = response.headers.get('content-length')
                    else:
                        # No Content-Range, use Content-Length (for non-range requests)
                        state.content_length = response.headers.get('content-length')

                logger.debug(f"[{self.session_id}] Response headers received: {dict(response.headers)}")

                if not state.content_type:  # This will be True for None, '', or any falsy value
                    # Get content type from provider response headers
                    provider_content_type = (response.headers.get('content-type') or
                                           response.headers.get('Content-Type') or
                                           response.headers.get('CONTENT-TYPE'))

                    if provider_content_type:
                        logger.debug(f"[{self.session_id}] Using provider Content-Type: '{provider_content_type}'")
                        state.content_type = provider_content_type
                    else:
                        # Provider didn't send Content-Type, infer from URL extension
                        inferred_content_type = infer_content_type_from_url(state.stream_url)
                        if inferred_content_type:
                            logger.info(f"[{self.session_id}] Provider missing Content-Type, inferred from URL: '{inferred_content_type}'")
                            state.content_type = inferred_content_type
                        else:
                            logger.debug(f"[{self.session_id}] No Content-Type from provider and could not infer from URL, using default: 'video/mp4'")
                            state.content_type = 'video/mp4'
                else:
                    logger.debug(f"[{self.session_id}] Content-Type already set in state: {state.content_type}")
                if not state.final_url:
                    state.final_url = response.url

                logger.info(f"[{self.session_id}] Updated connection state: length={state.content_length}, type={state.content_type}")

            # Metadata-only save: active_streams is omitted so concurrent Lua
            # INCR/DECR cannot be overwritten by this get_stream header update.
            if self._acquire_lock():
                try:
                    self._save_connection_state(state)
                finally:
                    self._release_lock()
            else:
                # Still persist headers without the lock; counter field is excluded.
                logger.warning(f"[{self.session_id}] Could not acquire lock for get_stream state save")
                self._save_connection_state(state)

            self.local_response = response
            return response

        except Exception as e:
            logger.error(f"[{self.session_id}] Error establishing connection: {e}")
            # Local HTTP only. Caller still owns Redis reservations and must roll them back.
            self._close_local_http(extra_response=response)
            raise

    def _validate_range_header(self, range_header: str, content_length: int):
        """Validate range header against content length"""
        try:
            if not range_header or not range_header.startswith('bytes='):
                return range_header

            range_part = range_header.replace('bytes=', '')
            if '-' not in range_part:
                return range_header

            start_str, end_str = range_part.split('-', 1)

            # Parse start byte
            if start_str:
                start_byte = int(start_str)
                if start_byte >= content_length:
                    return None  # Not satisfiable
            else:
                start_byte = 0

            # Parse end byte
            if end_str:
                end_byte = int(end_str)
                if end_byte >= content_length:
                    end_byte = content_length - 1
            else:
                end_byte = content_length - 1

            # Ensure start <= end
            if start_byte > end_byte:
                return None

            return f"bytes={start_byte}-{end_byte}"

        except (ValueError, IndexError) as e:
            logger.warning(f"[{self.session_id}] Could not validate range header {range_header}: {e}")
            return range_header

    def increment_active_streams(self):
        """Atomically increment active_streams via Redis Lua (no session lock).

        Returns new active_streams count, or 0 on failure / missing session.
        """
        if not self.redis_client:
            return 0

        try:
            new_count = int(
                self._vod_scripts()['incr'](
                    keys=[self.connection_key],
                    args=[str(time.time())],
                )
                or 0
            )
            if new_count <= 0:
                logger.warning(f"[{self.session_id}] INCR-AS failed: no state")
                return 0
            logger.debug(f"[{self.session_id}] INCR-AS -> {new_count}")
            return new_count
        except Exception as e:
            logger.error(f"[{self.session_id}] INCR-AS failed: {e}")
            return 0

    def decrement_active_streams(self):
        """Atomically decrement active_streams via Redis Lua (no session lock)."""
        success, _has_remaining = self.decrement_active_streams_and_check()
        return success

    def decrement_active_streams_and_check(self):
        """Atomically decrement active_streams and report whether any remain.

        Uses a single Redis Lua script so the decrement + zero-check cannot
        race with other workers, and does not take the session metadata lock
        (so concurrent range-request metadata updates cannot block teardown).

        Returns:
            (True, False)  - decremented successfully, no streams remain
            (True, True)   - decremented successfully, other streams still active
            (False, False) - no state, or active_streams already 0
        """
        if not self.redis_client:
            return False, False

        try:
            result = self._vod_scripts()['decr'](
                keys=[self.connection_key],
                args=[str(time.time()), self._created_at or ''],
            )
            # redis-py returns [success_flag, new_count]
            success_flag = int(result[0])
            new_count = int(result[1])

            if success_flag < 0:
                logger.warning(f"[{self.session_id}] DECR-AS-CHECK failed: no state")
                return False, False
            if success_flag == 0:
                logger.warning(
                    f"[{self.session_id}] DECR-AS-CHECK failed: active_streams already 0"
                )
                return False, False

            logger.debug(f"[{self.session_id}] DECR-AS -> {new_count}")
            return True, new_count > 0
        except Exception as e:
            logger.error(f"[{self.session_id}] DECR-AS-CHECK failed: {e}")
            # Fail closed on remaining=True only for unexpected errors so we do
            # not double-release the profile slot; callers still log loudly.
            return False, True

    def has_active_streams(self) -> bool:
        """Check if connection has any active streams (single HGET, not full hash)."""
        if not self.redis_client:
            return False
        try:
            val = self.redis_client.hget(self.connection_key, 'active_streams')
            return int(val or 0) > 0
        except Exception as e:
            logger.error(f"[{self.session_id}] Error reading active_streams: {e}")
            return False

    def get_active_streams_count(self) -> int:
        """Return current active_streams from Redis (0 if missing)."""
        if not self.redis_client:
            return 0
        try:
            val = self.redis_client.hget(self.connection_key, 'active_streams')
            return int(val or 0)
        except Exception:
            return 0

    def get_headers(self):
        """Get headers for response"""
        state = self._get_connection_state()
        if state:
            return {
                'content_length': state.content_length,
                'content_type': state.content_type or 'video/mp4',
                'final_url': state.final_url
            }
        return {}

    def get_session_metadata(self):
        """Get session metadata from consolidated connection state"""
        state = self._get_connection_state()
        if state:
            return {
                'content_obj_type': state.content_obj_type,
                'content_uuid': state.content_uuid,
                'content_name': state.content_name,
                'client_ip': state.client_ip,
                'client_user_agent': state.client_user_agent,
                'utc_start': state.utc_start,
                'utc_end': state.utc_end,
                'offset': state.offset,
                'worker_id': state.worker_id,
                'connection_type': state.connection_type,
                'created_at': state.created_at,
                'last_activity': state.last_activity,
                'm3u_profile_id': state.m3u_profile_id,
                'bytes_sent': state.bytes_sent,
                'position_seconds': state.position_seconds,
                'active_streams': state.active_streams,
                'request_count': state.request_count,
                # Range/seek tracking
                'last_seek_byte': state.last_seek_byte,
                'last_seek_percentage': state.last_seek_percentage,
                'total_content_size': state.total_content_size,
                'last_seek_timestamp': state.last_seek_timestamp
            }
        return {}

    def cleanup(self, connection_manager=None, current_worker_id=None):
        """Smart cleanup based on worker ownership and active streams"""
        self._close_local_http()

        # Get current connection state to check ownership and active streams
        state = self._get_connection_state()

        if not state:
            logger.info(f"[{self.session_id}] No connection state found - local cleanup only")
            return

        # Fast path: active streams present; leave Redis session intact
        if state.active_streams > 0:
            if current_worker_id and state.worker_id == current_worker_id:
                logger.info(f"[{self.session_id}] Active streams present ({state.active_streams}) and we own them - local cleanup only")
            else:
                logger.info(f"[{self.session_id}] Active streams present ({state.active_streams}) but owned by worker {state.worker_id} - local cleanup only")
            return

        # No active streams: atomically delete only if still idle (Lua).
        # Avoids racing a reconnect INCR between HGET and DEL without holding
        # the metadata lock across the whole check.
        if not self.redis_client:
            logger.info(f"[{self.session_id}] No Redis client - local cleanup only")
            return

        try:
            deleted = int(
                self._vod_scripts()['cleanup'](
                    keys=[self.connection_key],
                    args=[self._created_at or ''],
                )
                or 0
            )
            if not deleted:
                logger.info(
                    f"[{self.session_id}] Active streams present during cleanup - skipping Redis delete"
                )
                return

            logger.info(f"[{self.session_id}] Cleaned up Redis keys (verified no active streams)")

            # Decrement profile connections if we have the state and connection manager
            if state.m3u_profile_id and connection_manager:
                connection_manager._decrement_profile_connections(state.m3u_profile_id)
                logger.info(f"[{self.session_id}] Profile connection count decremented for profile {state.m3u_profile_id}")
            else:
                if not state.m3u_profile_id:
                    logger.warning(f"[{self.session_id}] No profile ID in connection state - cannot decrement profile connections")
                elif not connection_manager:
                    logger.warning(f"[{self.session_id}] No connection manager provided - cannot decrement profile connections")

        except Exception as e:
            logger.error(f"[{self.session_id}] Error cleaning up Redis state: {e}")


# Modify the VODConnectionManager to use Redis-backed connections
class MultiWorkerVODConnectionManager:
    """Enhanced VOD Connection Manager that works across multiple uwsgi workers"""

    _instance = None

    @classmethod
    def get_instance(cls):
        """Get the singleton instance"""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        self.redis_client = RedisClient.get_client()
        self.connection_ttl = 3600  # 1 hour TTL for connections
        self.session_ttl = 1800  # 30 minutes TTL for sessions
        self.worker_id = self._get_worker_id()
        logger.info(f"MultiWorkerVODConnectionManager initialized for worker {self.worker_id}")

    def _get_worker_id(self):
        """Get unique worker ID for this process"""
        import os
        import socket
        try:
            # Use combination of hostname and PID for unique worker ID
            return f"{socket.gethostname()}-{os.getpid()}"
        except:
            import random
            return f"worker-{random.randint(1000, 9999)}"

    def _get_profile_connections_key(self, profile_id: int) -> str:
        """Get Redis key for tracking connections per profile - STANDARDIZED with TS proxy"""
        return f"profile_connections:{profile_id}"

    @staticmethod
    def _range_start_byte(range_header: str = None) -> int:
        """Absolute start offset from a Range header, or 0."""
        if not range_header or "bytes=" not in range_header:
            return 0
        try:
            start_str = range_header.replace("bytes=", "").split("-", 1)[0]
            return int(start_str) if start_str else 0
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _resume_range_header(range_header: str, absolute_offset: int) -> str:
        """Build a Range header continuing at absolute_offset, keeping any end bound."""
        end = ""
        if range_header and range_header.startswith("bytes=") and "-" in range_header:
            end = range_header.replace("bytes=", "").split("-", 1)[1]
        if end:
            return f"bytes={absolute_offset}-{end}"
        return f"bytes={absolute_offset}-"

    def _check_and_reserve_profile_slot(self, m3u_profile) -> bool:
        """
        Atomically check and reserve a connection slot for the given profile.

        Returns:
            bool: True if slot was reserved (or unlimited), False if at capacity
        """
        from apps.m3u.connection_pool import reserve_profile_slot

        try:
            reserved, new_count, _failure_reason = reserve_profile_slot(
                m3u_profile, self.redis_client
            )
            if reserved:
                logger.info(
                    f"[PROFILE-RESERVE] Profile {m3u_profile.id} slot reserved: "
                    f"{new_count}/{m3u_profile.max_streams}"
                )
            else:
                logger.info(
                    f"[PROFILE-RESERVE] Profile {m3u_profile.id} at capacity: "
                    f"{new_count}/{m3u_profile.max_streams}"
                )
            return reserved

        except Exception as e:
            logger.error(f"Error reserving profile slot: {e}")
            return False

    def _rewrite_session_profile_id(self, redis_connection, old_id, new_id, client_id=""):
        """Bind the session hash to new_id if it still points at old_id."""
        if redis_connection is None:
            return
        try:
            if not redis_connection._acquire_lock():
                return
            try:
                state = redis_connection._get_connection_state()
                if state and (not state.m3u_profile_id or state.m3u_profile_id == old_id):
                    state.m3u_profile_id = new_id
                    redis_connection._save_connection_state(state)
            finally:
                redis_connection._release_lock()
        except Exception as e:
            logger.warning(
                f"[{client_id}] Failed to rewrite dead stored profile to {new_id}: {e}"
            )

    def _resolve_effective_profile(
        self,
        existing_state,
        fallback_profile,
        *,
        client_id: str = "",
        redis_connection=None,
        rewrite_dead: bool = False,
    ):
        """Pick the profile this session's slot must use.

        Prefers the profile already bound on the session hash so reserve and
        teardown always target the same counter. rewrite_dead is only for the
        caller that is taking the 0→1 slot: fall back to the view's pick and
        rewrite the hash. A sibling must keep the stored id even if the row
        is gone, so last-out releases the original holder's counter.
        """
        stored_id = existing_state.m3u_profile_id if existing_state else None
        if not stored_id or stored_id == fallback_profile.id:
            return fallback_profile

        try:
            return M3UAccountProfile.objects.select_related("m3u_account").get(
                id=stored_id, is_active=True
            )
        except M3UAccountProfile.DoesNotExist:
            if rewrite_dead:
                logger.warning(
                    f"[{client_id}] Session's stored profile {stored_id} "
                    f"is no longer valid; using {fallback_profile.id} instead"
                )
                self._rewrite_session_profile_id(
                    redis_connection, stored_id, fallback_profile.id, client_id
                )
                return fallback_profile
            logger.warning(
                f"[{client_id}] Session's stored profile {stored_id} "
                f"is no longer valid; keeping stored id for teardown"
            )
            return SimpleNamespace(id=stored_id, name=f"deleted-{stored_id}")

    def _trigger_vod_stats_update(self):
        """Trigger a VOD stats WebSocket update in a background thread."""
        threading.Thread(target=self._do_vod_stats_update, daemon=True).start()

    def _send_vod_event(self, event_type, session_id, content_name, content_uuid, client_ip, user_id, username=None):
        """Send a vod_started or vod_stopped WebSocket event, log a system event, then update stats."""
        try:
            from core.utils import send_websocket_update, log_system_event
            if not self.redis_client:
                return

            send_websocket_update(
                "updates",
                "update",
                {
                    "type": event_type,
                    "content_name": content_name,
                    "content_uuid": content_uuid,
                    "client_ip": client_ip,
                    "user_id": user_id,
                }
            )

            system_event_type = 'vod_start' if event_type == 'vod_started' else 'vod_stop'
            try:
                log_system_event(
                    system_event_type,
                    content_name=content_name,
                    content_uuid=content_uuid,
                    client_ip=client_ip,
                    username=username,
                )
            except Exception as e:
                logger.error(f"Could not log system event {system_event_type}: {e}")

            self._trigger_vod_stats_update()

        except Exception as e:
            logger.error(f"Failed to send {event_type}: {e}")

    def _do_vod_stats_update(self):
        """Collect active VOD connections (with full DB metadata) and push via WebSocket."""
        try:
            from core.utils import send_websocket_update
            from apps.proxy.vod_proxy.views import build_vod_stats_data
            if not self.redis_client:
                return

            stats = build_vod_stats_data(self.redis_client)

            send_websocket_update(
                "updates",
                "update",
                {
                    "type": "vod_stats",
                    "stats": json.dumps(stats)
                }
            )
        except Exception as e:
            logger.error(f"Failed to trigger VOD stats update: {e}")

    def _decrement_profile_connections(self, m3u_profile_id: int):
        """Decrement profile and shared pool connection counters."""
        from apps.m3u.connection_pool import release_profile_slot

        try:
            release_profile_slot(m3u_profile_id, self.redis_client)
            profile_key = self._get_profile_connections_key(m3u_profile_id)
            new_count = int(self.redis_client.get(profile_key) or 0)
            logger.info(f"[PROFILE-DECR] Profile {m3u_profile_id} connections: {new_count}")
            return new_count
        except Exception as e:
            logger.error(f"Error decrementing profile connections: {e}")
            return None

    def _rollback_setup_reservations(
        self,
        redis_connection,
        *,
        profile_id,
        profile_reserved: bool,
        active_reserved: bool,
        client_id: str = "",
        cleanup_session: bool = True,
    ) -> bool:
        """Undo setup reservations if the generator never starts.

        The caller whose DECR hits zero releases the shared profile slot.
        profile_reserved covers a private slot when this caller never took
        an active_streams reservation, or when DECR is a no-op (hash gone / 0).
        (False, True) from DECR is a Redis-error sentinel: do not release.

        Hash cleanup is delayed 1s so a reconnect can join. The profile
        slot is released immediately on hit-0.
        """
        release_profile = False
        conn = redis_connection
        if active_reserved and conn is None and client_id:
            # Idle-match INCR can land before redis_connection is assigned.
            conn = RedisBackedVODConnection(client_id, self.redis_client)

        if active_reserved and conn:
            try:
                decremented, has_remaining = conn.decrement_active_streams_and_check()
                if decremented:
                    release_profile = not has_remaining
                elif profile_reserved and not has_remaining:
                    # DECR no-op (gone or already 0). (False, True) fails closed.
                    release_profile = True
            except Exception as e:
                logger.error(
                    f"[{client_id}] Error rolling back active_streams during setup: {e}"
                )
                release_profile = False
        elif profile_reserved:
            # Failed before taking an active_streams reservation.
            release_profile = True

        if conn:
            # Provider HTTP is process-local and is not reused on reconnect.
            conn._close_local_http()

        if release_profile:
            self._decrement_profile_connections(profile_id)
            if cleanup_session and conn:
                # 1s settle window; cleanup() is a no-op if a reconnect INCRs first.
                def delayed_cleanup():
                    time.sleep(SESSION_SETTLE_SECONDS)
                    try:
                        logger.info(
                            f"[{client_id}] Worker {self.worker_id} - "
                            f"Checking for smart cleanup after setup rollback"
                        )
                        # Do not pass connection_manager: profile already released.
                        conn.cleanup(current_worker_id=self.worker_id)
                    except Exception as e:
                        logger.error(
                            f"[{client_id}] Error cleaning up session during "
                            f"setup rollback: {e}"
                        )

                cleanup_thread = threading.Thread(target=delayed_cleanup)
                cleanup_thread.daemon = True
                cleanup_thread.start()
            return True
        return False

    def _switch_startup_provider(
        self, connection, current, select_alternate, deadline
    ):
        """Reserve the alternate before releasing the original slot."""
        if time.monotonic() >= deadline:
            return None

        alternate = select_alternate()
        if not alternate or time.monotonic() >= deadline:
            return None

        profile = alternate['m3u_profile']
        if not self._check_and_reserve_profile_slot(profile):
            return None

        switched = False
        try:
            if time.monotonic() < deadline:
                switched = connection.rebind_startup(
                    self.worker_id, current.id, alternate
                )
        finally:
            # Teardown will release the slot still bound to the session.
            self._decrement_profile_connections(
                current.id if switched else profile.id
            )
        return profile if switched else None

    def stream_content_with_session(
        self,
        session_id,
        content_obj,
        stream_url,
        m3u_profile,
        client_ip,
        client_user_agent,
        request,
        utc_start=None,
        utc_end=None,
        offset=None,
        range_header=None,
        user=None,
        select_alternate=None,
    ):
        """Stream content with Redis-backed persistent connection"""

        # Generate client ID
        content_type = "movie" if isinstance(content_obj, Movie) else "episode"
        content_uuid = str(content_obj.uuid)
        content_name = content_obj.name if hasattr(content_obj, 'name') else str(content_obj)
        client_id = session_id

        # Reservations to undo if setup fails before the generator runs
        profile_connections_incremented = False
        active_streams_reserved = False
        redis_connection = None
        existing_state = None
        session_is_new = False
        # Profile actually reserved/decremented for this request. Starts as the
        # view's freshly-selected profile; a joined session overrides this to
        # its own stored profile below so reserve and teardown always agree.
        effective_profile = m3u_profile

        logger.info(f"[{client_id}] Worker {self.worker_id} - Redis-backed streaming request for {content_type} {content_name}")

        try:
            # Prefer the session_id in the URL. The bare-URL path already chose
            # it (resume or mint) and redirected here; scanning for another
            # fingerprint match would only risk adopting the wrong idle hash.
            # Match only when that session is gone (expired settle window, or a
            # client still holding a stale id), then mint under session_id if
            # nothing matches.
            idle_stream_count = 0
            matching_session_id = None
            redis_connection = RedisBackedVODConnection(session_id, self.redis_client)
            existing_state = redis_connection._get_connection_state()

            if existing_state:
                logger.info(
                    f"[{client_id}] Worker {self.worker_id} - Using session from URL"
                )
                effective_session_id = session_id
            else:
                matching_session_id = self.find_matching_idle_session(
                    content_type=content_type,
                    content_uuid=content_uuid,
                    client_ip=client_ip,
                    client_user_agent=client_user_agent,
                    user_id=session_user_id(user),
                    utc_start=utc_start,
                    utc_end=utc_end,
                    offset=offset,
                )
                if matching_session_id:
                    logger.info(
                        f"[{client_id}] Worker {self.worker_id} - "
                        f"URL session missing; adopting idle session "
                        f"{matching_session_id}"
                    )
                    effective_session_id = matching_session_id
                    client_id = matching_session_id

                    # Reserve immediately so cleanup cannot delete the hash
                    # between the match and the create/reuse path below.
                    temp_connection = RedisBackedVODConnection(
                        effective_session_id, self.redis_client
                    )
                    idle_stream_count = temp_connection.increment_active_streams()
                    if idle_stream_count:
                        logger.info(
                            f"[{client_id}] Reserved idle session - "
                            f"incremented active streams"
                        )
                        active_streams_reserved = True
                        redis_connection = temp_connection
                        existing_state = redis_connection._get_connection_state()
                    else:
                        logger.warning(
                            f"[{client_id}] Failed to reserve idle session - "
                            f"falling back to new session"
                        )
                        effective_session_id = session_id
                        matching_session_id = None
                        idle_stream_count = 0
                        redis_connection = RedisBackedVODConnection(
                            effective_session_id, self.redis_client
                        )
                        existing_state = None
                else:
                    logger.info(
                        f"[{client_id}] Worker {self.worker_id} - "
                        f"No matching idle session; creating under URL session"
                    )
                    effective_session_id = session_id

            if matching_session_id and not existing_state:
                # Idle INCR succeeded but the hash is unreadable. Do not create
                # a second active_streams reservation on the same session.
                logger.error(
                    f"[{client_id}] Idle session reserved but hash is missing"
                )
                if active_streams_reserved:
                    redis_connection.decrement_active_streams()
                    active_streams_reserved = False
                return HttpResponse("Failed to create connection", status=500)

            if not existing_state:
                logger.info(f"[{client_id}] Worker {self.worker_id} - Creating new Redis-backed connection")

                # Atomically check and reserve a profile connection slot (INCR-first)
                if not self._check_and_reserve_profile_slot(m3u_profile):
                    logger.warning(f"[{client_id}] Profile {m3u_profile.name} connection limit exceeded")
                    if active_streams_reserved:
                        redis_connection.decrement_active_streams()
                        active_streams_reserved = False
                    return HttpResponse("Connection limit exceeded for profile", status=429)
                profile_connections_incremented = True

                # Apply timeshift parameters
                modified_stream_url = self._apply_timeshift_parameters(stream_url, utc_start, utc_end, offset)

                # Prepare headers for provider request
                headers = {'Accept': ACCEPT_MEDIA}
                # Use M3U account's user-agent for provider requests, not client's user-agent
                headers['User-Agent'] = m3u_profile.m3u_account.get_user_agent_string()
                logger.info(
                    f"[{client_id}] Using M3U account user-agent: {headers['User-Agent']}"
                )
                # Forward auth and origin hints. Keep our media Accept; a player
                # Accept (often */* or text/html) would undo it.
                important_headers = ['authorization', 'referer', 'origin']
                for header_name in important_headers:
                    django_header = f'HTTP_{header_name.upper().replace("-", "_")}'
                    if hasattr(request, 'META') and django_header in request.META:
                        headers[header_name] = request.META[django_header]

                # Create connection state in Redis with consolidated session metadata.
                create_result = redis_connection.create_connection(
                    stream_url=modified_stream_url,
                    headers=headers,
                    m3u_profile_id=m3u_profile.id,
                    # Session metadata (consolidated from separate vod_session key)
                    content_obj_type=content_type,
                    content_uuid=content_uuid,
                    content_name=content_name,
                    client_ip=client_ip,
                    client_user_agent=client_user_agent,
                    utc_start=utc_start,
                    utc_end=utc_end,
                    offset=str(offset) if offset else None,
                    worker_id=self.worker_id,
                    user=user
                )
                if create_result is False:
                    logger.error(f"[{client_id}] Worker {self.worker_id} - Failed to create Redis connection")
                    # Roll back the profile slot reservation since connection failed
                    self._decrement_profile_connections(m3u_profile.id)
                    profile_connections_incremented = False
                    return HttpResponse("Failed to create connection", status=500)

                if create_result == "created":
                    active_streams_reserved = True
                    session_is_new = True
                else:
                    # Another worker won the create race. INCR first so we
                    # know whether we took 0→1 (must hold a slot) or joined
                    # as a sibling (drop our view reserve).
                    new_count = redis_connection.increment_active_streams()
                    if new_count == 0:
                        logger.error(
                            f"[{client_id}] Failed to reserve active_streams after create race"
                        )
                        self._decrement_profile_connections(m3u_profile.id)
                        profile_connections_incremented = False
                        return HttpResponse("Failed to create connection", status=500)
                    active_streams_reserved = True
                    raced_state = redis_connection._get_connection_state()
                    effective_profile = self._resolve_effective_profile(
                        raced_state,
                        m3u_profile,
                        client_id=client_id,
                        redis_connection=redis_connection,
                        rewrite_dead=(new_count == 1),
                    )
                    if new_count > 1:
                        # Sibling already holds the profile slot. Drop the
                        # view-profile reserve we took before create.
                        self._decrement_profile_connections(m3u_profile.id)
                        profile_connections_incremented = False
                    elif effective_profile.id != m3u_profile.id:
                        # 0→1 on a session bound to a different profile: swap.
                        self._decrement_profile_connections(m3u_profile.id)
                        if not self._check_and_reserve_profile_slot(effective_profile):
                            logger.warning(
                                f"[{client_id}] Profile {effective_profile.name} "
                                f"connection limit exceeded after create race"
                            )
                            redis_connection.decrement_active_streams()
                            active_streams_reserved = False
                            profile_connections_incremented = False
                            return HttpResponse(
                                "Connection limit exceeded for profile", status=429
                            )

                logger.info(f"[{client_id}] Worker {self.worker_id} - Created consolidated connection with session metadata")
            else:
                logger.info(f"[{client_id}] Worker {self.worker_id} - Using existing Redis-backed connection")

                # Claim active_streams before get_stream so a concurrent
                # GeneratorExit cannot see 0 and release the profile slot.
                if matching_session_id:
                    effective_profile = self._resolve_effective_profile(
                        existing_state,
                        m3u_profile,
                        client_id=client_id,
                        redis_connection=redis_connection,
                        rewrite_dead=(idle_stream_count == 1),
                    )
                    if idle_stream_count == 1:
                        if not self._check_and_reserve_profile_slot(effective_profile):
                            logger.warning(f"[{client_id}] Profile {effective_profile.name} connection limit exceeded on session reuse")
                            redis_connection.decrement_active_streams()
                            active_streams_reserved = False
                            return HttpResponse("Connection limit exceeded for profile", status=429)
                        profile_connections_incremented = True
                else:
                    new_count = redis_connection.increment_active_streams()
                    if new_count == 0:
                        logger.error(f"[{client_id}] Failed to increment active streams")
                        return HttpResponse("Failed to reserve stream", status=500)
                    # The provider may have changed before our INCR.
                    existing_state = redis_connection._get_connection_state()
                    effective_profile = self._resolve_effective_profile(
                        existing_state,
                        m3u_profile,
                        client_id=client_id,
                        redis_connection=redis_connection,
                        rewrite_dead=(new_count == 1),
                    )
                    if new_count == 1:
                        # 0→1: previous teardown already released the profile slot.
                        if not self._check_and_reserve_profile_slot(effective_profile):
                            logger.warning(f"[{client_id}] Profile {effective_profile.name} connection limit exceeded on reconnect")
                            redis_connection.decrement_active_streams()
                            return HttpResponse("Connection limit exceeded for profile", status=429)
                        profile_connections_incremented = True
                        active_streams_reserved = True
                    else:
                        # Sibling already holds the profile slot.
                        active_streams_reserved = True

                # Transfer ownership to current worker and update session activity
                if redis_connection._acquire_lock():
                    try:
                        state = redis_connection._get_connection_state()
                        if state:
                            old_worker = state.worker_id
                            state.last_activity = time.time()
                            state.worker_id = self.worker_id  # Transfer ownership to current worker
                            redis_connection._save_connection_state(state)

                            if old_worker != self.worker_id:
                                logger.info(f"[{client_id}] Ownership transferred from worker {old_worker} to {self.worker_id}")
                            else:
                                logger.debug(f"[{client_id}] Worker {self.worker_id} retaining ownership")
                    finally:
                        redis_connection._release_lock()

            if session_is_new and select_alternate is not None:
                deadline = time.monotonic() + STARTUP_BUDGET
                try:
                    upstream_response = redis_connection.get_stream(
                        range_header, deadline=deadline
                    )
                except requests.RequestException as error:
                    if not _retryable_open_error(error):
                        raise

                    profile = self._switch_startup_provider(
                        redis_connection,
                        effective_profile,
                        select_alternate,
                        deadline,
                    )
                    if profile is None:
                        raise

                    effective_profile = profile
                    logger.info(
                        f"[{client_id}] Retrying VOD startup "
                        f"on profile {profile.id}"
                    )
                    upstream_response = redis_connection.get_stream(
                        range_header, deadline=deadline
                    )
            else:
                upstream_response = redis_connection.get_stream(range_header)

            if upstream_response is None:
                logger.warning(f"[{client_id}] Worker {self.worker_id} - Range not satisfiable")
                self._rollback_setup_reservations(
                    redis_connection,
                    profile_id=effective_profile.id,
                    profile_reserved=profile_connections_incremented,
                    active_reserved=active_streams_reserved,
                    client_id=client_id,
                    # Keep the idle hash for seek/retry (416).
                    cleanup_session=False,
                )
                return HttpResponse("Requested Range Not Satisfiable", status=416)

            # Get connection headers
            connection_headers = redis_connection.get_headers()

            # Set by the generator's first statement. If it never runs, the
            # response closer is the only thing left to release active_streams.
            body_started = {"value": False}
            # close() can run more than once. The second must not DECR a sibling.
            unstarted_released = {"done": False}

            # Create streaming generator
            def stream_generator():
                stream_decremented = False
                profile_decremented = False
                stop_signal_detected = False
                try:
                    # From here the generator's own teardown owns active_streams.
                    body_started["value"] = True
                    logger.info(f"[{client_id}] Worker {self.worker_id} - Starting Redis-backed stream")

                    # vod_started only for sessions this request created
                    if session_is_new:
                        threading.Thread(
                            target=self._send_vod_event,
                            args=(
                                'vod_started', client_id, content_name,
                                content_uuid, client_ip,
                                str(user.id) if user else '0',
                                user.username if user else None
                            ),
                            daemon=True
                        ).start()
                    else:
                        logger.debug(f"[{client_id}] Active streams already incremented in connection reuse path")

                    bytes_sent = 0
                    chunk_count = 0
                    consecutive_upstream_failures = 0
                    range_start = self._range_start_byte(range_header)
                    current_upstream = upstream_response
                    resume_range = range_header

                    # Get the stop signal key for this client
                    stop_key = get_vod_client_stop_key(client_id)

                    while True:
                        try:
                            if current_upstream is None:
                                current_upstream = redis_connection.get_stream(
                                    resume_range
                                )
                                if current_upstream is None:
                                    raise ConnectionError(
                                        f"Upstream reopen returned no stream "
                                        f"for {resume_range}"
                                    )

                            for chunk in current_upstream.iter_content(chunk_size=8192):
                                if chunk:
                                    yield chunk
                                    bytes_sent += len(chunk)
                                    chunk_count += 1
                                    # Data flowing again: clear the consecutive failure streak.
                                    consecutive_upstream_failures = 0

                                    # Poll for a stop signal often, so a viewer handing this
                                    # session over to a new connection is not kept waiting.
                                    if chunk_count % _STOP_CHECK_INTERVAL_CHUNKS == 0:
                                        if self.redis_client and self.redis_client.exists(stop_key):
                                            logger.info(f"[{client_id}] Worker {self.worker_id} - Stop signal detected, terminating stream")
                                            self.redis_client.delete(stop_key)
                                            stop_signal_detected = True
                                            break

                                    if chunk_count % _STATE_REFRESH_INTERVAL_CHUNKS == 0:
                                        logger.debug(f"Client: [{client_id}] Worker: {self.worker_id} sent {chunk_count} chunks for VOD: {content_name}")
                                        if redis_connection._acquire_lock():
                                            try:
                                                state = redis_connection._get_connection_state()
                                                if state:
                                                    state.last_activity = time.time()
                                                    state.bytes_sent = bytes_sent
                                                    redis_connection._save_connection_state(state)
                                            finally:
                                                redis_connection._release_lock()

                            # Natural EOF or stop signal: leave the retry loop.
                            break

                        except _UPSTREAM_RETRY_EXCEPTIONS as upstream_err:
                            consecutive_upstream_failures += 1
                            if consecutive_upstream_failures > _MAX_CONSECUTIVE_UPSTREAM_RETRIES:
                                logger.error(
                                    f"[{client_id}] Upstream failed {consecutive_upstream_failures} "
                                    f"times in a row; closing stream for client reconnect: "
                                    f"{upstream_err}"
                                )
                                redis_connection._close_local_http(
                                    extra_response=current_upstream
                                )
                                return

                            absolute_offset = range_start + bytes_sent
                            resume_range = self._resume_range_header(
                                range_header, absolute_offset
                            )
                            logger.warning(
                                f"[{client_id}] Upstream interrupted ({upstream_err}); "
                                f"reopening at {resume_range} "
                                f"(attempt {consecutive_upstream_failures}/"
                                f"{_MAX_CONSECUTIVE_UPSTREAM_RETRIES})"
                            )
                            redis_connection._close_local_http(
                                extra_response=current_upstream
                            )
                            current_upstream = None

                    if stop_signal_detected:
                        logger.info(f"[{client_id}] Worker {self.worker_id} - Stream stopped by signal: {bytes_sent} bytes sent")
                    else:
                        logger.info(f"[{client_id}] Worker {self.worker_id} - Redis-backed stream completed: {bytes_sent} bytes sent")
                    stream_decremented, has_remaining = redis_connection.decrement_active_streams_and_check()

                    # Schedule smart cleanup if no active streams after normal completion
                    if stream_decremented and not has_remaining and not profile_decremented:
                        # Decrement profile counter immediately; don't defer to daemon thread.
                        # Use this request's own resolved profile (not a fresh Redis read)
                        # so it always matches whatever was actually reserved above.
                        profile_id = effective_profile.id
                        if profile_id:
                            self._decrement_profile_connections(profile_id)
                            profile_decremented = True
                            logger.info(f"[{client_id}] Profile counter decremented for profile {profile_id} on normal completion")

                        def delayed_cleanup():
                            time.sleep(SESSION_SETTLE_SECONDS)
                            # Re-check active_streams: a seeking/reconnecting client may
                            # have incremented it within the settle window.
                            if not redis_connection.has_active_streams():
                                self._send_vod_event(
                                    'vod_stopped', client_id, content_name,
                                    content_uuid, client_ip,
                                    str(user.id) if user else '0',
                                    user.username if user else None
                                )
                            logger.info(f"[{client_id}] Worker {self.worker_id} - Checking for smart cleanup after normal completion")
                            redis_connection.cleanup(current_worker_id=self.worker_id)

                        cleanup_thread = threading.Thread(target=delayed_cleanup)
                        cleanup_thread.daemon = True
                        cleanup_thread.start()

                except GeneratorExit:
                    logger.info(f"[{client_id}] Worker {self.worker_id} - Client disconnected from Redis-backed stream")
                    if not stream_decremented:
                        stream_decremented, has_remaining = redis_connection.decrement_active_streams_and_check()
                    else:
                        has_remaining = redis_connection.has_active_streams()

                    # Schedule smart cleanup if this stream's DECR left none remaining
                    if stream_decremented and not has_remaining and not profile_decremented:
                        # Decrement profile counter immediately; don't defer to daemon thread.
                        profile_id = effective_profile.id
                        if profile_id:
                            self._decrement_profile_connections(profile_id)
                            profile_decremented = True
                            logger.info(f"[{client_id}] Profile counter decremented for profile {profile_id} on client disconnect")

                        def delayed_cleanup():
                            time.sleep(SESSION_SETTLE_SECONDS)
                            # Re-check active_streams: a seeking/reconnecting client may
                            # have incremented it within the settle window.
                            if not redis_connection.has_active_streams():
                                self._send_vod_event(
                                    'vod_stopped', client_id, content_name,
                                    content_uuid, client_ip,
                                    str(user.id) if user else '0',
                                    user.username if user else None
                                )
                            logger.info(f"[{client_id}] Worker {self.worker_id} - Checking for smart cleanup after client disconnect")
                            redis_connection.cleanup(current_worker_id=self.worker_id)

                        cleanup_thread = threading.Thread(target=delayed_cleanup)
                        cleanup_thread.daemon = True
                        cleanup_thread.start()

                except Exception as e:
                    logger.error(f"[{client_id}] Worker {self.worker_id} - Error in Redis-backed stream: {e}")
                    if not stream_decremented:
                        stream_decremented, has_remaining = redis_connection.decrement_active_streams_and_check()
                    else:
                        has_remaining = redis_connection.has_active_streams()

                    # Decrement profile counter only when this stream's DECR hit zero
                    if stream_decremented and not has_remaining and not profile_decremented:
                        profile_id = effective_profile.id
                        if profile_id:
                            self._decrement_profile_connections(profile_id)
                            profile_decremented = True
                            logger.info(f"[{client_id}] Profile counter decremented for profile {profile_id} on stream error")

                        def delayed_cleanup():
                            time.sleep(SESSION_SETTLE_SECONDS)
                            logger.info(f"[{client_id}] Worker {self.worker_id} - Checking for smart cleanup after stream error")
                            # Do not pass connection_manager: profile already released.
                            redis_connection.cleanup(current_worker_id=self.worker_id)

                        cleanup_thread = threading.Thread(target=delayed_cleanup)
                        cleanup_thread.daemon = True
                        cleanup_thread.start()

                finally:
                    # This request's provider HTTP is never shared with a reconnect.
                    redis_connection._close_local_http()
                    if not stream_decremented:
                        stream_decremented, has_remaining = redis_connection.decrement_active_streams_and_check()
                        if stream_decremented and not has_remaining and not profile_decremented:
                            profile_id = effective_profile.id
                            if profile_id:
                                self._decrement_profile_connections(profile_id)
                                profile_decremented = True
                                logger.info(f"[{client_id}] Profile counter decremented for profile {profile_id} in finally block")

                            # Delayed cleanup: wait out the settle window for seeking clients to reconnect
                            # before closing the provider connection and Redis keys.
                            # cleanup() atomically re-checks active_streams (Lua), so a
                            # reconnecting client that increments active_streams in
                            # time will prevent Redis key deletion.
                            def delayed_cleanup():
                                time.sleep(SESSION_SETTLE_SECONDS)
                                logger.info(f"[{client_id}] Worker {self.worker_id} - Checking for smart cleanup in finally block")
                                # No connection_manager; profile already decremented above
                                redis_connection.cleanup(current_worker_id=self.worker_id)

                            cleanup_thread = threading.Thread(target=delayed_cleanup)
                            cleanup_thread.daemon = True
                            cleanup_thread.start()

            def release_unstarted_active_streams():
                """Drop this request's active_streams when the body never ran."""
                if body_started["value"] or unstarted_released["done"]:
                    return
                unstarted_released["done"] = True
                # get_stream already opened provider HTTP. The generator finally
                # is the usual closer, and it does not run here. This handle is
                # local to this request, so a sibling's connection stays up.
                redis_connection._close_local_http()
                decremented, has_remaining = redis_connection.decrement_active_streams_and_check()
                if not (decremented and not has_remaining):
                    return
                profile_id = effective_profile.id
                if profile_id:
                    self._decrement_profile_connections(profile_id)
                    logger.info(
                        f"[{client_id}] Profile counter decremented for profile "
                        f"{profile_id} on response close before stream start"
                    )

                def delayed_cleanup():
                    time.sleep(SESSION_SETTLE_SECONDS)
                    # vod_started is only sent when the body runs, so a session
                    # this request created was never announced.
                    if not session_is_new and not redis_connection.has_active_streams():
                        self._send_vod_event(
                            'vod_stopped', client_id, content_name,
                            content_uuid, client_ip,
                            str(user.id) if user else '0',
                            user.username if user else None
                        )
                    logger.info(
                        f"[{client_id}] Worker {self.worker_id} - "
                        f"Checking for smart cleanup after unstarted response close"
                    )
                    redis_connection.cleanup(current_worker_id=self.worker_id)

                threading.Thread(target=delayed_cleanup, daemon=True).start()

            # Create streaming response
            response = StreamingHttpResponse(
                streaming_content=_ClosingVODStream(
                    stream_generator(), release_unstarted_active_streams
                ),
                content_type=connection_headers.get('content_type', 'video/mp4')
            )

            # Set appropriate status code
            response.status_code = 206 if range_header else 200

            # Set required headers
            response['Cache-Control'] = 'no-cache'
            response['Pragma'] = 'no-cache'
            response['X-Content-Type-Options'] = 'nosniff'
            response['Connection'] = 'keep-alive'
            response['X-Worker-ID'] = self.worker_id  # Identify which worker served this

            if connection_headers.get('content_length'):
                response['Accept-Ranges'] = 'bytes'

                # For range requests, Content-Length should be the partial content size, not full file size
                if range_header and 'bytes=' in range_header:
                    try:
                        range_part = range_header.replace('bytes=', '')
                        if '-' in range_part:
                            start_byte, end_byte = range_part.split('-', 1)
                            start = int(start_byte) if start_byte else 0

                            # Get the FULL content size from the connection state (from initial request)
                            state = redis_connection._get_connection_state()
                            if state and state.content_length:
                                full_content_size = int(state.content_length)
                                end = int(end_byte) if end_byte else full_content_size - 1

                                # Calculate partial content size for Content-Length header
                                partial_content_size = end - start + 1
                                response['Content-Length'] = str(partial_content_size)

                                # Content-Range should show full file size per HTTP standards
                                content_range = f"bytes {start}-{end}/{full_content_size}"
                                response['Content-Range'] = content_range
                                logger.info(f"[{client_id}] Worker {self.worker_id} - Set Content-Range: {content_range}, Content-Length: {partial_content_size}")

                                # Store range information for the VOD stats API to calculate position
                                if start > 0:
                                    try:
                                        position_percentage = (start / full_content_size) * 100
                                        current_timestamp = time.time()

                                        # Update the Redis connection state with seek information
                                        if redis_connection._acquire_lock():
                                            try:
                                                # Refresh state in case it changed
                                                state = redis_connection._get_connection_state()
                                                if state:
                                                    # Store range/seek information for stats API
                                                    state.last_seek_byte = start
                                                    state.last_seek_percentage = position_percentage
                                                    state.total_content_size = full_content_size
                                                    state.last_seek_timestamp = current_timestamp
                                                    state.last_activity = current_timestamp
                                                    redis_connection._save_connection_state(state)
                                                    logger.info(f"[{client_id}] *** SEEK INFO STORED *** {position_percentage:.1f}% at byte {start:,}/{full_content_size:,} (timestamp: {current_timestamp})")
                                            finally:
                                                redis_connection._release_lock()
                                        else:
                                            logger.warning(f"[{client_id}] Could not acquire lock to update seek info")
                                    except Exception as pos_e:
                                        logger.error(f"[{client_id}] Error storing seek info: {pos_e}")
                            else:
                                # Fallback to partial content size if full size not available
                                partial_size = int(connection_headers['content_length'])
                                end = int(end_byte) if end_byte else partial_size - 1
                                content_range = f"bytes {start}-{end}/{partial_size}"
                                response['Content-Range'] = content_range
                                response['Content-Length'] = str(end - start + 1)
                                logger.warning(f"[{client_id}] Using partial content size for Content-Range (full size not available): {content_range}")
                    except Exception as e:
                        logger.warning(f"[{client_id}] Worker {self.worker_id} - Could not set Content-Range: {e}")
                        response['Content-Length'] = connection_headers['content_length']
                else:
                    # For non-range requests, use the full content length
                    response['Content-Length'] = connection_headers['content_length']

            logger.info(f"[{client_id}] Worker {self.worker_id} - Redis-backed response ready (status: {response.status_code})")
            return response

        except Exception as e:
            logger.error(f"[{client_id}] Worker {self.worker_id} - Error in Redis-backed stream_content_with_session: {e}", exc_info=True)

            if profile_connections_incremented or active_streams_reserved:
                logger.info(
                    f"[{client_id}] Connection error during setup. Rolling back reservations: "
                    f"profile_reserved={profile_connections_incremented} "
                    f"active_reserved={active_streams_reserved}"
                )
                self._rollback_setup_reservations(
                    redis_connection,
                    profile_id=effective_profile.id,
                    profile_reserved=profile_connections_incremented,
                    active_reserved=active_streams_reserved,
                    client_id=client_id,
                    cleanup_session=True,
                )

            return vod_error_response(e)

    def _apply_timeshift_parameters(self, original_url, utc_start=None, utc_end=None, offset=None):
        """Apply timeshift parameters to URL"""
        if not any([utc_start, utc_end, offset]):
            return original_url

        try:
            from urllib.parse import urlparse, urlunparse, parse_qs, urlencode

            parsed_url = urlparse(original_url)
            query_params = parse_qs(parsed_url.query)
            path = parsed_url.path

            logger.info(f"Applying timeshift parameters: utc_start={utc_start}, utc_end={utc_end}, offset={offset}")

            # Add timeshift parameters
            if utc_start:
                query_params['utc_start'] = [utc_start]
                query_params['start'] = [utc_start]
                logger.info(f"Added utc_start/start parameter: {utc_start}")

            if utc_end:
                query_params['utc_end'] = [utc_end]
                query_params['end'] = [utc_end]
                logger.info(f"Added utc_end/end parameter: {utc_end}")

            if offset:
                try:
                    offset_seconds = int(offset)
                    query_params['offset'] = [str(offset_seconds)]
                    query_params['seek'] = [str(offset_seconds)]
                    query_params['t'] = [str(offset_seconds)]
                    logger.info(f"Added offset/seek/t parameter: {offset_seconds}")
                except ValueError:
                    logger.warning(f"Invalid offset value: {offset}")

            # Handle special catchup URL patterns
            if utc_start:
                try:
                    from datetime import datetime
                    import re

                    # Parse the UTC start time
                    start_dt = datetime.fromisoformat(utc_start.replace('Z', '+00:00'))

                    # Check for catchup URL patterns like /catchup/YYYY-MM-DD/HH-MM-SS/
                    catchup_pattern = r'/catchup/\d{4}-\d{2}-\d{2}/\d{2}-\d{2}-\d{2}/'
                    if re.search(catchup_pattern, path):
                        # Replace the date/time in the path
                        date_part = start_dt.strftime('%Y-%m-%d')
                        time_part = start_dt.strftime('%H-%M-%S')

                        path = re.sub(catchup_pattern, f'/catchup/{date_part}/{time_part}/', path)
                        logger.info(f"Modified catchup path: {path}")
                except Exception as e:
                    logger.warning(f"Could not parse timeshift date: {e}")

            # Reconstruct URL
            new_query = urlencode(query_params, doseq=True)
            modified_url = urlunparse((
                parsed_url.scheme,
                parsed_url.netloc,
                path,
                parsed_url.params,
                new_query,
                parsed_url.fragment
            ))

            logger.info(f"Modified URL: {modified_url}")
            return modified_url

        except Exception as e:
            logger.error(f"Error applying timeshift parameters: {e}")
            return original_url

    def cleanup_persistent_connection(self, session_id: str):
        """Clean up a specific Redis-backed persistent connection"""
        logger.info(f"[{session_id}] Cleaning up Redis-backed persistent connection")

        redis_connection = RedisBackedVODConnection(session_id, self.redis_client)
        redis_connection.cleanup(connection_manager=self)

        # The cleanup method now handles all Redis keys including session data

    def cleanup_stale_persistent_connections(self, max_age_seconds: int = 1800):
        """Clean up stale Redis-backed persistent connections"""
        if not self.redis_client:
            return

        try:
            logger.info(f"Cleaning up Redis-backed connections older than {max_age_seconds} seconds")

            # Find all persistent connection keys
            pattern = "vod_persistent_connection:*"
            cursor = 0
            cleanup_count = 0
            current_time = time.time()

            while True:
                cursor, keys = self.redis_client.scan(cursor, match=pattern, count=100)

                for key in keys:
                    try:
                        # Get connection state
                        data = self.redis_client.hgetall(key)
                        if not data:
                            continue

                        # Convert bytes to strings if needed
                        if isinstance(list(data.keys())[0], bytes):
                            data = {k: v for k, v in data.items()}

                        last_activity = float(data.get('last_activity', 0))
                        active_streams = int(data.get('active_streams', 0))

                        # Clean up if stale and no active streams
                        if (current_time - last_activity > max_age_seconds) and active_streams == 0:
                            session_id = key.replace('vod_persistent_connection:', '')
                            logger.info(f"Cleaning up stale connection: {session_id}")

                            # Clean up connection and related keys
                            redis_connection = RedisBackedVODConnection(session_id, self.redis_client)
                            redis_connection.cleanup(connection_manager=self)
                            cleanup_count += 1

                    except Exception as e:
                        logger.error(f"Error processing connection key {key}: {e}")
                        continue

                if cursor == 0:
                    break

            if cleanup_count > 0:
                logger.info(f"Cleaned up {cleanup_count} stale Redis-backed connections")
            else:
                logger.debug("No stale Redis-backed connections found")

        except Exception as e:
            logger.error(f"Error during Redis-backed connection cleanup: {e}")

    def create_connection(self, content_type: str, content_uuid: str, content_name: str,
                         client_id: str, client_ip: str, user_agent: str,
                         m3u_profile: M3UAccountProfile) -> bool:
        """Create connection tracking in Redis (same as original but for Redis-backed connections)"""
        if not self.redis_client:
            logger.error("Redis client not available for VOD connection tracking")
            return False

        try:
            # Check profile connection limits
            profile_connections_key = f"profile_connections:{m3u_profile.id}"
            current_connections = self.redis_client.get(profile_connections_key)
            max_connections = getattr(m3u_profile, 'max_connections', 3)  # Default to 3

            if current_connections and int(current_connections) >= max_connections:
                logger.warning(f"Profile {m3u_profile.name} connection limit exceeded ({current_connections}/{max_connections})")
                return False

            # Create connection tracking
            connection_key = f"vod_proxy:connection:{content_type}:{content_uuid}:{client_id}"
            content_connections_key = f"vod_proxy:content:{content_type}:{content_uuid}:connections"

            # Check if connection already exists
            if self.redis_client.exists(connection_key):
                logger.info(f"Connection already exists for {client_id} - {content_type} {content_name}")
                self.redis_client.hset(connection_key, "last_activity", str(time.time()))
                return True

            # Connection data
            connection_data = {
                "content_type": content_type,
                "content_uuid": content_uuid,
                "content_name": content_name,
                "client_id": client_id,
                "client_ip": client_ip,
                "user_agent": user_agent,
                "m3u_profile_id": m3u_profile.id,
                "m3u_profile_name": m3u_profile.name,
                "connected_at": str(time.time()),
                "last_activity": str(time.time()),
                "bytes_sent": "0",
                "position_seconds": "0"
            }

            # Use pipeline for atomic operations
            pipe = self.redis_client.pipeline()
            pipe.hset(connection_key, mapping=connection_data)
            pipe.expire(connection_key, self.connection_ttl)
            pipe.incr(profile_connections_key)
            pipe.sadd(content_connections_key, client_id)
            pipe.expire(content_connections_key, self.connection_ttl)
            pipe.execute()

            logger.info(f"Created Redis-backed VOD connection: {client_id} for {content_type} {content_name}")
            return True

        except Exception as e:
            logger.error(f"Error creating Redis-backed connection: {e}")
            return False

    def remove_connection(self, content_type: str, content_uuid: str, client_id: str):
        """Remove connection tracking from Redis"""
        if not self.redis_client:
            return

        try:
            connection_key = f"vod_proxy:connection:{content_type}:{content_uuid}:{client_id}"
            content_connections_key = f"vod_proxy:content:{content_type}:{content_uuid}:connections"

            # Get connection data to find profile
            connection_data = self.redis_client.hgetall(connection_key)
            if connection_data:
                # Convert bytes to strings if needed
                if isinstance(list(connection_data.keys())[0], bytes):
                    connection_data = {k: v for k, v in connection_data.items()}

                profile_id = connection_data.get('m3u_profile_id')
                if profile_id:
                    profile_connections_key = f"profile_connections:{profile_id}"
                    current_count = int(self.redis_client.get(profile_connections_key) or 0)

                    # Use pipeline for atomic operations
                    pipe = self.redis_client.pipeline()
                    pipe.delete(connection_key)
                    pipe.srem(content_connections_key, client_id)
                    if current_count > 0:
                        pipe.decr(profile_connections_key)
                    pipe.execute()

                    logger.info(f"Removed Redis-backed connection: {client_id}")

        except Exception as e:
            logger.error(f"Error removing Redis-backed connection: {e}")

    def update_connection_activity(self, content_type: str, content_uuid: str,
                                 client_id: str, bytes_sent: int):
        """Update connection activity in Redis"""
        if not self.redis_client:
            return

        try:
            connection_key = f"vod_proxy:connection:{content_type}:{content_uuid}:{client_id}"
            pipe = self.redis_client.pipeline()
            pipe.hset(connection_key, mapping={
                "last_activity": str(time.time()),
                "bytes_sent": str(bytes_sent)
            })
            pipe.expire(connection_key, self.connection_ttl)
            pipe.execute()
        except Exception as e:
            logger.error(f"Error updating connection activity: {e}")

    def find_matching_sessions(self, content_type: str, content_uuid: str,
                               client_ip: str, client_user_agent: str, user_id: str,
                               utc_start=None, utc_end=None, offset=None,
                               include_active: bool = False) -> list[SessionMatch]:
        """Every earlier session of this viewer on this content, best first.

        The content and the user must match, and the rest of the fingerprint
        (address, user agent, timeshift) must match as well. A session that
        still has a stream running is only listed when ``include_active`` is
        set.

        Idle sessions come first, most recently active first. An idle session
        holds no provider slot and no client, and its stored provider URL is
        kept only for the settle window so that it can be handed back, so it is
        the one to take. Running sessions follow, also most recently active
        first, and are never taken: they can only be waited on.
        """
        if not self.redis_client:
            return []

        try:
            prefix = 'vod_persistent_connection:'
            cursor = 0
            matching_sessions = []

            while True:
                cursor, keys = self.redis_client.scan(cursor, match=f'{prefix}*', count=100)

                for key in keys:
                    # Content and user first, on their own: sessions of other
                    # titles or users then cost one small read, not the full hash.
                    stored_type, stored_uuid, stored_user = self.redis_client.hmget(
                        key, 'content_obj_type', 'content_uuid', 'user_id'
                    )
                    if (stored_type, stored_uuid) != (content_type, content_uuid):
                        continue
                    if (stored_user or ANONYMOUS_USER_ID) != user_id:
                        continue

                    connection_data = self.redis_client.hgetall(key)
                    if not connection_data:
                        continue

                    active = int(connection_data.get('active_streams') or 0) > 0
                    if active and not include_active:
                        continue

                    if not _session_matches(
                        connection_data, client_ip, client_user_agent,
                        utc_start, utc_end, offset
                    ):
                        continue

                    matching_sessions.append({
                        'session_id': key[len(prefix):],
                        'active': active,
                        'last_activity': float(connection_data.get('last_activity') or 0),
                    })

                if cursor == 0:
                    break

            matching_sessions.sort(key=lambda m: (m['active'], -m['last_activity']))
            if matching_sessions:
                best_match = matching_sessions[0]
                logger.info(
                    f"Found {len(matching_sessions)} matching Redis-backed session(s), best is "
                    f"{'active' if best_match['active'] else 'idle'}: {best_match['session_id']}"
                )
            return [SessionMatch(m['session_id'], m['active']) for m in matching_sessions]

        except Exception as e:
            logger.error(f"Error finding matching sessions: {e}")
            return []

    def find_matching_idle_session(self, content_type: str, content_uuid: str,
                                   client_ip: str, client_user_agent: str, user_id: str,
                                   utc_start=None, utc_end=None, offset=None) -> Optional[str]:
        """Find an idle session of this viewer on this content to resume."""
        matches = self.find_matching_sessions(
            content_type, content_uuid, client_ip, client_user_agent, user_id,
            utc_start=utc_start, utc_end=utc_end, offset=offset,
        )
        return matches[0].session_id if matches else None

    def wait_for_any_session_idle(self, session_ids: list[str],
                                  signal_stop: bool = False) -> Optional[str]:
        """Wait up to the settle window for one of these sessions to go idle.

        Returns the id of the first session found with no stream running, or
        None if every one of them is still streaming when the window ends.
        Which of several sessions is the viewer's previous connection cannot be
        known, so all of them are watched and whichever closes is taken.

        With ``signal_stop`` each listed session's stream is told to stop, so
        a viewer replacing it does not wait for its client to drop the
        connection. Callers should only pass ``signal_stop`` when the list is
        a single session that limits will end (the viewer's lone running
        match at their stream limit). Leaving the key behind on timeout is
        intentional in that case: the old stream should still stop.

        Sleeps are gevent-patched in production, so other greenlets on the same
        worker keep running; only this request pays the settle latency.
        """
        connections = {
            session_id: RedisBackedVODConnection(session_id, self.redis_client)
            for session_id in session_ids
        }

        def first_idle():
            return next(
                (sid for sid, conn in connections.items() if not conn.has_active_streams()),
                None,
            )

        idle = first_idle()
        if idle is not None:
            return idle

        if signal_stop:
            for session_id in session_ids:
                self.redis_client.setex(
                    get_vod_client_stop_key(session_id), _HANDOFF_STOP_TTL_SECONDS, "true"
                )

        deadline = time.monotonic() + SESSION_SETTLE_SECONDS
        while time.monotonic() < deadline:
            time.sleep(_SETTLE_POLL_SECONDS)
            idle = first_idle()
            if idle is not None:
                if signal_stop:
                    # The stream that would have read the signal is gone. Do
                    # not leave it behind to stop a stream that resumes this session.
                    self.redis_client.delete(get_vod_client_stop_key(idle))
                return idle
        return None

    def get_session_info(self, session_id: str) -> Optional[dict]:
        """Get session information from consolidated connection state (compatibility method)"""
        if not self.redis_client:
            return None

        try:
            redis_connection = RedisBackedVODConnection(session_id, self.redis_client)
            return redis_connection.get_session_metadata()
        except Exception as e:
            logger.error(f"Error getting session info for {session_id}: {e}")
            return None

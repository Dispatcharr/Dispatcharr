import copy
import json
import redis
import logging
import time
import os
import threading
import uuid
from collections import namedtuple
from pathlib import Path
import re

from random import uniform

from django.conf import settings
from redis.exceptions import ConnectionError, TimeoutError
from core.redis_connection import RedisUrlError, build_redis_client
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.validators import URLValidator
from django.core.exceptions import ValidationError
import gc

_REDIS_TLS_HINT = " (TLS is enabled — verify certificate paths and that Redis is configured for TLS)"

logger = logging.getLogger(__name__)

# Import the command detector
from .command_utils import is_management_command


def dispatcharr_user_agent():
    """Return the standard Dispatcharr User-Agent string (Dispatcharr/{version})."""
    from version import __version__
    return f'Dispatcharr/{__version__}'


def dispatcharr_dvr_user_agent(recording_id):
    """Return the User-Agent string used by DVR FFmpeg clients for a recording."""
    return f'Dispatcharr-DVR/recording-{recording_id}'


# Prefer typed Accept values over the requests default (*/*) so CDNs/WAFs see
# a real client. Keep a low-priority wildcard so odd providers still work.
# Advertise only what each client path can actually consume.
ACCEPT_JSON = 'application/json'
ACCEPT_IMAGE = 'image/*, */*;q=0.1'
ACCEPT_MPEGTS = (
    'video/MP2T, '
    'application/octet-stream, '
    '*/*;q=0.1'
)
# Live HLS proxy: playlist labels plus TS/segment types the player may pull.
# Not the same as ACCEPT_M3U (provider channel-list refreshes).
ACCEPT_HLS = (
    'application/vnd.apple.mpegurl, '
    'application/x-mpegurl, '
    'audio/x-mpegurl, '
    'video/MP2T, '
    'video/*, '
    'application/octet-stream, '
    '*/*;q=0.1'
)
ACCEPT_MEDIA = (
    'video/*, '
    'audio/*, '
    'application/octet-stream, '
    '*/*;q=0.1'
)
ACCEPT_ZIP = (
    'application/zip, '
    'application/octet-stream, '
    '*/*;q=0.1'
)
# Provider M3U account refreshes: plaintext channel lists (Content-Encoding
# still decompresses). Includes text/plain and audio/mpegurl; not for live HLS.
ACCEPT_M3U = (
    'application/vnd.apple.mpegurl, '
    'application/x-mpegurl, '
    'audio/x-mpegurl, '
    'audio/mpegurl, '
    'text/plain, '
    '*/*;q=0.1'
)
# XMLTV refreshes: guide XML plus compressed containers fetch_xmltv extracts.
ACCEPT_XMLTV = (
    'application/xml, '
    'text/xml, '
    'application/gzip, '
    'application/x-gzip, '
    'application/zip, '
    'application/x-xz, '
    '*/*;q=0.1'
)


def dispatcharr_http_headers(
    *,
    token=None,
    content_type='application/json',
    accept=ACCEPT_JSON,
    route_to=None,
):
    """
    Build HTTP headers for outbound Dispatcharr requests.

    content_type=None omits Content-Type (e.g. simple GET proxies).
    accept=None omits Accept (rare; prefer the ACCEPT_* constants in this
    module). token is included when authenticating with Schedules Direct.
    route_to is an optional Schedules Direct load-balancer steer value
    (e.g. "debug"); only set when coordinated with Schedules Direct support.
    """
    headers = {'User-Agent': dispatcharr_user_agent()}
    if content_type:
        headers['Content-Type'] = content_type
    if accept:
        headers['Accept'] = accept
    if token:
        headers['token'] = token
    if route_to:
        headers['RouteTo'] = route_to
    return headers


def natural_sort_key(text):
    """
    Convert a string into a list of string and number chunks for natural sorting.
    "PPV 10" becomes ['PPV ', 10] so it sorts correctly with "PPV 2".

    This function enables natural/alphanumeric sorting where numbers within strings
    are treated as actual numbers rather than strings.

    Args:
        text (str): The text to convert for sorting

    Returns:
        list: A list of strings and integers for proper sorting

    Example:
        >>> sorted(['PPV 1', 'PPV 10', 'PPV 2'], key=natural_sort_key)
        ['PPV 1', 'PPV 2', 'PPV 10']
    """
    def convert(chunk):
        return int(chunk) if chunk.isdigit() else chunk.lower()

    return [convert(c) for c in re.split('([0-9]+)', text)]


def custom_properties_as_dict(value):
    """
    Normalize a JSONField-backed custom_properties value into a dict.

    Historical rows (TextField era and early JSONField migration) may store a
    JSON-encoded string instead of an object. API clients can also submit a
    string value because JSONField accepts any JSON type. Call this before
    reading or merging custom_properties.
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            logger.warning(
                "custom_properties stored as non-JSON string; ignoring: %r",
                value[:100],
            )
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if value is None:
        return {}
    return {}


def ensure_custom_properties_dict(value):
    """
    Return a dict for read/merge/bulk-write paths. Dict values pass through
    without re-parsing. Use model ``save()`` (not this) as the canonical
    normalizer for ORM writes that go through ``save()``.
    """
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    return custom_properties_as_dict(value)


def clamp_int(value, default, lo, hi):
    """Coerce a settings value to an int within [lo, hi], falling back to default on garbage."""
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def is_uuid(value):
    """True when ``uuid.UUID`` can parse ``str(value)``.

    Live proxy ids are either a channel UUID or a stream-preview worker id
    built from a stream hash. Use this to tell them apart without a lookup.
    """
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def truncate_with_warning(value, max_length, *, label):
    """Clamp a string to ``max_length``, logging a warning when truncated.

    Used for provider-supplied CharField values (logo names, stream names,
    EPG titles, etc.) so oversized input cannot abort bulk inserts with
    ``value too long for type character varying(...)``.

    ``max_length`` and ``label`` are required. Pass the model field limit
    (e.g. ``Logo._meta.get_field("name").max_length``) and a short label
    for log context (e.g. ``"Logo name"``).
    """
    if value is None:
        return value
    if not isinstance(value, str):
        value = str(value)
    if len(value) <= max_length:
        return value
    logger.warning(
        "%s too long (%s > %s), truncating: %s...",
        label,
        len(value),
        max_length,
        value[:80],
    )
    return value[:max_length]


class RedisClient:
    _client = None
    _buffer = None
    _pubsub_client = None
    _netloc = None
    _lock = threading.Lock()

    @classmethod
    def _init_client(cls, decode_responses=True, max_retries=5, retry_interval=1, max_retry_interval=None, no_socket_timeout=False, disable_persistence=True, exponential_backoff=True, backoff_jitter=False):
        # Connection settings do not change between retries. Read them once so the
        # retry handlers can always see ssl_params, including when setup itself fails.
        ssl_params = {}
        try:
            redis_host = os.environ.get("REDIS_HOST", getattr(settings, 'REDIS_HOST', 'localhost'))
            redis_port = int(os.environ.get("REDIS_PORT", getattr(settings, 'REDIS_PORT', 6379)))
            redis_db = int(os.environ.get("REDIS_DB", getattr(settings, 'REDIS_DB', 0)))
            redis_password = os.environ.get("REDIS_PASSWORD", getattr(settings, 'REDIS_PASSWORD', None))
            redis_user = os.environ.get("REDIS_USER", getattr(settings, 'REDIS_USER', None))
            redis_url = os.environ.get("REDIS_URL", getattr(settings, 'REDIS_URL', ''))

            # Use standardized settings, consistent with the defaults from settings.py
            socket_timeout = None if no_socket_timeout else getattr(settings, 'REDIS_SOCKET_TIMEOUT', 60)
            socket_connect_timeout = getattr(settings, 'REDIS_SOCKET_CONNECT_TIMEOUT', 5)
            health_check_interval = getattr(settings, 'REDIS_HEALTH_CHECK_INTERVAL', 15)
            socket_keepalive = getattr(settings, 'REDIS_SOCKET_KEEPALIVE', True)
            retry_on_timeout = getattr(settings, 'REDIS_RETRY_ON_TIMEOUT', True)
            max_connections = int(getattr(settings, 'REDIS_MAX_CONNECTIONS', 50))
            pool_timeout = float(getattr(settings, 'REDIS_POOL_TIMEOUT', 20))

            # TLS params from settings (empty dict when TLS is disabled)
            ssl_params = getattr(settings, 'REDIS_SSL_PARAMS', {})

            client_kwargs = dict(
                redis_url=redis_url,
                host=redis_host,
                port=redis_port,
                db=redis_db,
                username=redis_user,
                password=redis_password,
                ssl_params=ssl_params,
                socket_timeout=socket_timeout,
                socket_connect_timeout=socket_connect_timeout,
                socket_keepalive=socket_keepalive,
                health_check_interval=health_check_interval,
                retry_on_timeout=retry_on_timeout,
                max_connections=max_connections,
                pool_timeout=pool_timeout,
                decode_responses=decode_responses,
            )

        except Exception as e:
            _tls_hint = _REDIS_TLS_HINT if ssl_params else ""
            logger.error(f"Unexpected error connecting to Redis: {e}{_tls_hint}")
            return None

        retry_count = 0
        while retry_count < max_retries:
            try:
                # A blank REDIS_URL is treated as unset inside build_redis_client.
                client, location = build_redis_client(**client_kwargs)

                # Validate connection with ping
                client.ping()

                if disable_persistence:

                    # Disable persistence on first connection - improves performance
                    # Only try to disable if not in a read-only environment
                    try:
                        client.config_set('save', '')  # Disable RDB snapshots
                        client.config_set('appendonly', 'no')  # Disable AOF logging

                        # Close idle clients after REDIS_IDLE_TIMEOUT seconds with
                        # no commands (0 = disabled). Blocked Celery BRPOP waiters
                        # are exempt. Best-effort: managed Redis may reject CONFIG SET.
                        idle_timeout = int(getattr(settings, 'REDIS_IDLE_TIMEOUT', 300))
                        if idle_timeout > 0:
                            client.config_set('timeout', str(idle_timeout))

                        # Disable protected mode when in debug mode
                        if os.environ.get('DISPATCHARR_DEBUG', '').lower() == 'true':
                            client.config_set('protected-mode', 'no')  # Disable protected mode in debug
                            logger.warning("Redis protected mode disabled for debug environment")

                        logger.trace("Redis persistence disabled for better performance")
                    except redis.exceptions.ResponseError as e:
                        # Improve error handling for Redis configuration errors
                        if "OOM" in str(e):
                            logger.error(f"Redis OOM during configuration: {e}")
                            # Try to increase maxmemory as an emergency measure
                            try:
                                client.config_set('maxmemory', '768mb')
                                logger.warning("Applied emergency Redis memory increase to 768MB")
                            except Exception:
                                logger.debug("Emergency Redis maxmemory increase failed", exc_info=True)
                        else:
                            logger.error(f"Redis configuration error: {e}")

                cls._netloc = location
                logger.debug(f"Connected to Redis at {cls._netloc}")

                return client

            except RedisUrlError:
                logger.error("Ill-formatted REDIS_URL: Unable to parse connection string parameters")
                return None

            except (ConnectionError, TimeoutError) as e:
                retry_count += 1
                _tls_hint = _REDIS_TLS_HINT if ssl_params else ""
                if retry_count >= max_retries:
                    logger.error(f"Failed to connect to Redis after {max_retries} attempts: {e}{_tls_hint}")
                    return None
                else:
                    if max_retry_interval is not None:
                        wait_time = min(retry_interval * (2 ** (retry_count - 1)) if exponential_backoff else retry_interval, max_retry_interval)
                    else:
                        wait_time = retry_interval * (2 ** (retry_count - 1)) if exponential_backoff else retry_interval

                    if backoff_jitter:
                        wait_time += uniform(0, 0.5 * wait_time)

                    logger.warning(f"Redis connection failed. Retrying in {wait_time}s... ({retry_count}/{max_retries})")
                    time.sleep(wait_time)

            except Exception as e:
                _tls_hint = _REDIS_TLS_HINT if ssl_params else ""
                logger.error(f"Unexpected error connecting to Redis: {e}{_tls_hint}")
                return None

        return None

    @classmethod
    def _get_cached(cls, attr, **kwargs):
        """Return the cached client for attr, creating it once under _lock."""
        client = getattr(cls, attr)
        if client is None:
            with cls._lock:
                client = getattr(cls, attr)
                if client is None:
                    client = cls._init_client(**kwargs)
                    # A failed connect stays None so the next caller can retry.
                    if client is not None:
                        setattr(cls, attr, client)
        return client

    @classmethod
    def get_client(cls, max_retries=5, retry_interval=1, max_retry_interval = None, disable_persistence = True):
        """Get Redis client optimized for non-binary data (decoded responses)"""
        return cls._get_cached(
            "_client",
            decode_responses=True,
            max_retries=max_retries,
            retry_interval=retry_interval,
            max_retry_interval=max_retry_interval,
            disable_persistence=disable_persistence,
        )

    @classmethod
    def get_buffer(cls, max_retries=5, retry_interval=1, max_retry_interval = None, disable_persistence = True):
        """Get Redis client optimized for binary data (no decoding)"""
        return cls._get_cached(
            "_buffer",
            decode_responses=False,
            max_retries=max_retries,
            retry_interval=retry_interval,
            max_retry_interval=max_retry_interval,
            disable_persistence=disable_persistence,
        )

    @classmethod
    def get_pubsub_client(cls, max_retries=5, retry_interval=1, max_retry_interval = None, disable_persistence = False):
        """Get Redis client optimized for PubSub operations (no socket timeout)"""
        return cls._get_cached(
            "_pubsub_client",
            decode_responses=True,
            max_retries=max_retries,
            retry_interval=retry_interval,
            max_retry_interval=max_retry_interval,
            no_socket_timeout=True,
            disable_persistence=disable_persistence,
        )

    @classmethod
    def get_test_client(cls, max_retries = 30, retry_interval = 2, max_retry_interval = None, decode_responses = False, disable_persistence = False):
        """Get Redis test client for wait_for_redis script (no decoding, no persistence disabling, no exponential retry intervals)"""
        return cls._init_client(decode_responses=False, max_retries=max_retries, retry_interval=retry_interval, max_retry_interval = max_retry_interval, exponential_backoff=False, disable_persistence=disable_persistence)

    @classmethod
    def get_net_location(cls):
        return cls._netloc

def acquire_task_lock(task_name, id):
    """Acquire a lock to prevent concurrent task execution."""
    redis_client = RedisClient.get_client()
    lock_id = f"task_lock_{task_name}_{id}"

    # Use the Redis SET command with NX (only set if not exists) and EX (set expiration)
    lock_acquired = redis_client.set(lock_id, "locked", ex=300, nx=True)

    if not lock_acquired:
        logger.info(f"Lock for {task_name} and id={id} already acquired. Task will not proceed.")

    return lock_acquired

def release_task_lock(task_name, id):
    """Release the lock after task execution."""
    redis_client = RedisClient.get_client()
    lock_id = f"task_lock_{task_name}_{id}"

    # Remove the lock
    redis_client.delete(lock_id)


def acquire_owned_task_lock(task_name, id):
    """Acquire a task lock with a unique owner, or return None if held."""
    token = uuid.uuid4().hex
    client = RedisClient.get_client()
    if client.set(f"task_lock_{task_name}_{id}", token, ex=300, nx=True):
        return token
    logger.info("Lock for %s and id=%s already acquired.", task_name, id)
    return None


def renew_owned_task_lock(task_name, id, token, ttl=300):
    return bool(RedisClient.get_client().eval(
        """if redis.call('GET', KEYS[1]) == ARGV[1] then
            return redis.call('EXPIRE', KEYS[1], ARGV[2])
        end
        return 0""",
        1, f"task_lock_{task_name}_{id}", token, ttl,
    ))


def release_owned_task_lock(task_name, id, token):
    return RedisClient.get_client().eval(
        """if redis.call('GET', KEYS[1]) == ARGV[1] then
            return redis.call('DEL', KEYS[1])
        end
        return 0""",
        1, f"task_lock_{task_name}_{id}", token,
    )


def is_task_lock_held(task_name, id):
    """Return True when another worker holds the task lock (read-only check)."""
    redis_client = RedisClient.get_client()
    if redis_client is None:
        return False
    lock_id = f"task_lock_{task_name}_{id}"
    return bool(redis_client.exists(lock_id))


class TaskLockRenewer:
    """Periodically renews a Redis task lock to prevent expiry during long-running tasks.

    Use as a context manager after acquiring a lock:

        if acquire_task_lock("my_task", task_id):
            with TaskLockRenewer("my_task", task_id):
                # ... long-running work ...
            release_task_lock("my_task", task_id)

    A daemon thread extends the lock TTL at regular intervals so that
    slow downloads or large parsing jobs don't lose their lock mid-operation.
    """

    def __init__(self, task_name, id, ttl=300, renewal_interval=120, expected_value=None):
        self.task_name = task_name
        self.id = id
        self.ttl = ttl
        self.renewal_interval = renewal_interval
        self.expected_value = expected_value
        self.lock_id = f"task_lock_{task_name}_{id}"
        self._stop_event = threading.Event()
        self._thread = None

    def _renew_loop(self):
        """Background loop that extends the lock TTL until stopped."""
        while not self._stop_event.wait(self.renewal_interval):
            try:
                if self.expected_value is not None:
                    if not renew_owned_task_lock(
                        self.task_name, self.id, self.expected_value, self.ttl
                    ):
                        logger.warning("Lock %s lost, stopping renewal", self.lock_id)
                        break
                    continue
                redis_client = RedisClient.get_client()
                current = redis_client.get(self.lock_id)
                if isinstance(current, bytes):
                    current = current.decode()
                if current is None:
                    # Lock was deleted externally (e.g. manual release). Stop renewing.
                    logger.warning(
                        f"Lock {self.lock_id} no longer exists, stopping renewal"
                    )
                    break
                if self.expected_value is not None and current != self.expected_value:
                    logger.warning(
                        f"Lock {self.lock_id} is held by another owner, stopping renewal"
                    )
                    break
                redis_client.expire(self.lock_id, self.ttl)
                logger.debug(
                    f"Renewed lock {self.lock_id} TTL to {self.ttl}s"
                )
            except Exception as e:
                logger.error(f"Error renewing lock {self.lock_id}: {e}")

    def start(self):
        """Start the background renewal thread."""
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._renew_loop, daemon=True,
            name=f"lock-renew-{self.task_name}-{self.id}"
        )
        self._thread.start()
        return self

    def stop(self):
        """Stop the renewal thread."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self._thread = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()
        return False


def _is_gevent_monkey_patched():
    try:
        import gevent.monkey
        return gevent.monkey.is_module_patched('threading')
    except Exception:
        return False


def _cooperative_yield():
    """Yield to the gevent hub during CPU-bound loops (no-op otherwise)."""
    if not _is_gevent_monkey_patched():
        return
    try:
        import gevent
        gevent.sleep(0)
    except ImportError:
        pass


def _is_celery_worker_context():
    """True when executing inside an active Celery task (prefork worker)."""
    try:
        from celery import current_task
        request = getattr(current_task, 'request', None)
        return bool(request and getattr(request, 'id', None))
    except Exception:
        return False


def _should_use_sync_websocket_send():
    """
    Use synchronous Redis delivery when gevent is monkey-patched but no gevent
    hub is driving the process — e.g. Celery prefork workers that inherit
    gevent patching from uWSGI imports. gevent.spawn in that context schedules
    coroutines that never run.
    """
    return _is_gevent_monkey_patched() and _is_celery_worker_context()


def _gevent_ws_send(group_name, message):
    """
    Publishes a WebSocket group message synchronously through Redis.

    gevent's monkey-patching removes select.epoll, which breaks asyncio event
    loop creation in threadpool threads. This function replicates channels_redis
    4.x group_send directly via a sync Redis client, avoiding asyncio entirely.

    Matches channels_redis 4.x defaults: prefix="asgi", expiry=60,
    group_expiry=86400, msgpack serializer with 12-byte random prefix.
    """
    try:
        import msgpack
        redis = RedisClient.get_buffer()  # decode_responses=False for binary values

        prefix = "asgi"
        group_expiry = 86400
        channel_expiry = 60
        rand_len = 12

        group_key = f"{prefix}:group:{group_name}"
        now = time.time()

        redis.zremrangebyscore(group_key, 0, now - group_expiry)
        raw = redis.zrange(group_key, 0, -1)
        if not raw:
            return

        channels = [m.decode('utf-8') if isinstance(m, bytes) else m for m in raw]

        # Group channels by non-local name (prefix up to and including "!") so
        # specific channels sharing a prefix share one Redis sorted-set key.
        nonlocal_map = {}
        for ch in channels:
            pos = ch.find("!")
            nl = ch[:pos + 1] if pos >= 0 else ch
            nonlocal_map.setdefault(nl, []).append(ch)

        pipe = redis.pipeline(transaction=False)
        for nl, chs in nonlocal_map.items():
            channel_key = prefix + nl
            msg = dict(message)
            msg["__asgi_channel__"] = chs
            serialized = os.urandom(rand_len) + msgpack.packb(msg)
            pipe.zadd(channel_key, {serialized: now})
            pipe.expire(channel_key, channel_expiry)
        pipe.execute()
    except Exception as e:
        logger.warning(f"Failed to send WebSocket update: {e}")


def send_websocket_update_sync(group_name, event_type, data):
    """Send a WebSocket group message synchronously via Redis (channels_redis wire format)."""
    message = {'type': event_type, 'data': data}
    _gevent_ws_send(group_name, message)


def send_websocket_update(group_name, event_type, data, collect_garbage=False):
    """
    Sends a WebSocket group message.

    In gevent-patched uWSGI workers, asyncio event loop creation fails because
    monkey-patching removes select.epoll. For those contexts a synchronous Redis
    path is used instead, matching the channels_redis 4.x wire format.

    Celery prefork workers may inherit gevent monkey-patching without a running
    gevent hub; in that case gevent.spawn would never execute, so delivery is
    synchronous via Redis instead.
    """
    message = {'type': event_type, 'data': data}

    if _should_use_sync_websocket_send():
        _gevent_ws_send(group_name, message)
    elif _is_gevent_monkey_patched():
        import gevent
        gevent.spawn(_gevent_ws_send, group_name, message)
    else:
        # Not gevent-patched (plain Celery, tests) — use asyncio channel layer
        try:
            async_to_sync(get_channel_layer().group_send)(group_name, message)
        except Exception as e:
            logger.warning(f"Failed to send WebSocket update: {e}")

    if collect_garbage:
        gc.collect()

def send_websocket_event(event, success, data):
    """Acquire a lock to prevent concurrent task execution."""
    data_payload = {"success": success, "type": event}
    if data:
        # Make a copy to avoid modifying the original
        data_payload.update(data)

    # Use the standardized function
    send_websocket_update('updates', 'update', data_payload)

    # Help garbage collection by clearing references
    data_payload = None

# Add memory monitoring utilities
def get_memory_usage():
    """Returns current memory usage in MB"""
    import psutil
    process = psutil.Process(os.getpid())
    return process.memory_info().rss / (1024 * 1024)

def monitor_memory_usage(func):
    """Decorator to monitor memory usage before and after function execution"""
    def wrapper(*args, **kwargs):
        import gc
        # Force garbage collection before measuring
        gc.collect()

        # Get initial memory usage
        start_mem = get_memory_usage()
        logger.debug(f"Memory usage before {func.__name__}: {start_mem:.2f} MB")

        # Call the original function
        result = func(*args, **kwargs)

        # Force garbage collection before measuring again
        gc.collect()

        # Get final memory usage
        end_mem = get_memory_usage()
        logger.debug(f"Memory usage after {func.__name__}: {end_mem:.2f} MB (Change: {end_mem - start_mem:.2f} MB)")

        return result
    return wrapper

def trim_c_allocator_heap():
    """Return unused C heap pages to the OS where supported (glibc malloc_trim)."""
    try:
        import ctypes
        import ctypes.util

        libc_name = ctypes.util.find_library("c")
        if not libc_name:
            return False
        libc = ctypes.CDLL(libc_name)
        if not hasattr(libc, "malloc_trim"):
            return False
        libc.malloc_trim(0)
        return True
    except Exception:
        logger.debug("malloc_trim unavailable or failed", exc_info=True)
        return False


def cleanup_memory(log_usage=False, force_collection=True, trim_heap=False):
    """
    Comprehensive memory cleanup function to reduce memory footprint

    Args:
        log_usage: Whether to log memory usage before and after cleanup
        force_collection: Whether to force garbage collection
        trim_heap: Return freed C heap pages to the OS. Only use after DB
            connections are closed (e.g. Celery task_postrun).
    """
    logger.trace("Starting memory cleanup django memory cleanup")
    # Skip logging if log level is not set to debug or more verbose (like trace)
    current_log_level = logger.getEffectiveLevel()
    if not current_log_level <= logging.DEBUG:
        log_usage = False
    if log_usage:
        try:
            import psutil
            process = psutil.Process()
            before_mem = process.memory_info().rss / (1024 * 1024)
            logger.debug(f"Memory before cleanup: {before_mem:.2f} MB")
        except (ImportError, Exception) as e:
            logger.debug(f"Error getting memory usage: {e}")

    # Clear any object caches from Django ORM
    from django.db import connection, reset_queries
    reset_queries()

    # Force garbage collection
    if force_collection:
        # Run full collection
        gc.collect(generation=2)
        # Clear cyclic references
        gc.collect(generation=0)

    if log_usage:
        try:
            import psutil
            process = psutil.Process()
            after_mem = process.memory_info().rss / (1024 * 1024)
            logger.debug(f"Memory after cleanup: {after_mem:.2f} MB (change: {after_mem-before_mem:.2f} MB)")
        except (ImportError, Exception):
            pass
    if trim_heap:
        trim_c_allocator_heap()
    logger.trace("Memory cleanup complete for django")


def spawn_memory_trim(close_connections=False):
    """Reclaim a request's heap pages: GC, then return freed C pages to the OS.

    On gevent uWSGI workers the trim runs in a spawned greenlet so it never
    blocks the caller; Celery prefork workers (no gevent hub) run it inline.
    Set close_connections=True when called from a streaming generator's teardown
    so the pooled DB connection is released first.
    """
    def _run():
        cleanup_memory(force_collection=True, trim_heap=True)

    if close_connections:
        from django.db import close_old_connections
        close_old_connections()

    if _is_gevent_monkey_patched():
        import gevent
        gevent.spawn(_run)
    else:
        _run()


def safe_upload_path(filename: str, base_dir) -> str:
    """Return a safe absolute path for an uploaded file within base_dir.

    Strips all directory components from *filename* and verifies the resolved
    path stays inside *base_dir*.  Raises ValueError on path traversal attempts.
    """
    safe_name = Path(filename).name
    base = Path(base_dir).resolve()
    file_path = (base / safe_name).resolve()
    if not file_path.is_relative_to(base):
        raise ValueError("Invalid filename.")
    return str(file_path)


def resolve_safe_local_data_path(path: str, allowed_roots=("/data/logos",)):
    """Return a realpath under one of *allowed_roots*, or None if unsafe.

    Rejects path traversal (``/data/../etc/passwd``), symlinks that escape
    the allowlisted roots, and non-``/data`` paths. Used by logo cache
    endpoints that must remain AllowAny for player clients.
    """
    if not path or not isinstance(path, str):
        return None
    if not path.startswith("/data"):
        return None
    try:
        real = Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    for root in allowed_roots:
        try:
            root_real = Path(root).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if real == root_real or real.is_relative_to(root_real):
            return str(real)
    return None


def is_protected_path(file_path):
    """
    Determine if a file path is in a protected directory that shouldn't be deleted.

    Args:
        file_path (str): The file path to check

    Returns:
        bool: True if the path is protected, False otherwise
    """
    if not file_path:
        return False

    # List of protected directory prefixes
    protected_dirs = [
        '/data/epgs',     # EPG files mapped from host
        '/data/uploads',   # User uploaded files
        '/data/m3us'       # M3U files mapped from host
    ]

    # Check if the path starts with any protected directory
    for protected_dir in protected_dirs:
        if file_path.startswith(protected_dir):
            return True

    return False

def validate_flexible_url(value):
    """
    Custom URL validator that accepts URLs with hostnames that aren't FQDNs.
    This allows URLs like "http://hostname/" which
    Django's standard URLValidator rejects.
    """
    if not value:
        return  # Allow empty values since the field is nullable

    # Create a standard Django URL validator
    url_validator = URLValidator()

    try:
        # First try the standard validation
        url_validator(value)
    except ValidationError as e:
        # If standard validation fails, check if it's a non-FQDN hostname
        import re

        # More flexible pattern for non-FQDN hostnames with paths
        # Matches: http://hostname, https://hostname/, http://hostname:port/path/to/file.xml, rtp://192.168.2.1,  rtsp://192.168.178.1, udp://239.0.0.1:1234
        # Also matches FQDNs for rtsp/rtp/udp protocols: rtsp://FQDN/path?query=value
        # Also supports authentication: rtsp://user:pass@hostname/path
        non_fqdn_pattern = r'^(rts?p|https?|udp)://([a-zA-Z0-9_\-\.]+:[^\s@]+@)?([a-zA-Z0-9]([a-zA-Z0-9_\-\.]{0,61}[a-zA-Z0-9])?|[0-9.]+)?(\:[0-9]+)?(/[^\s]*)?$'
        non_fqdn_match = re.match(non_fqdn_pattern, value)

        if non_fqdn_match:
            return  # Accept non-FQDN hostnames and rtsp/rtp/udp URLs with optional authentication

        # If it doesn't match our flexible patterns, raise the original error
        raise ValidationError("Enter a valid URL.")


def _connect_profile_used(channel_obj, channel_id):
    """Return the Stream Profile name Connect should report for a channel event.

    Stats reads the Stream Profile from live channel metadata. Playback stores
    that same id when the channel starts. ``M3URedisKeys.channel_profile`` holds
    the M3U account profile assignment, which is a different id space, so Connect
    must not treat it as a Stream Profile id.
    """
    from apps.proxy.live_proxy.constants import ChannelMetadataField
    from apps.proxy.live_proxy.redis_keys import RedisKeys
    from core.models import StreamProfile

    if channel_id:
        try:
            redis = RedisClient.get_client()
            raw = redis.hget(
                RedisKeys.channel_metadata(str(channel_id)),
                ChannelMetadataField.STREAM_PROFILE,
            )
            if isinstance(raw, bytes):
                raw = raw.decode()
            if raw not in (None, ""):
                profile = StreamProfile.objects.filter(id=int(raw)).first()
                if profile:
                    return profile.name
        except Exception:
            pass

    if channel_obj is not None:
        try:
            profile = channel_obj.get_stream_profile()
            name = getattr(profile, "name", None)
            if isinstance(name, str) and name:
                return name
        except Exception:
            return None
    return None


def dispatch_event_system(event_type, channel_id=None, channel_name=None, **details):
    from django.db import close_old_connections

    try:
        from apps.connect.utils import trigger_event
        from apps.channels.models import Channel, Stream
        from apps.m3u.redis_keys import M3URedisKeys
        from core.utils import RedisClient

        payload = dict(details)

        channel_obj = None
        if channel_id:
            payload["channel_id"] = str(channel_id)
            try:
                channel_obj = Channel.objects.get(uuid=channel_id)
                payload["channel_name"] = channel_obj.name
            except Exception:
                payload["channel_name"] = channel_name or None
        else:
            payload["channel_name"] = channel_name or None

        # Resolve current stream info
        stream_id = details.get("stream_id")
        stream_obj = None
        if not stream_id and channel_obj:
            try:
                redis = RedisClient.get_client()
                sid = redis.get(M3URedisKeys.channel_stream(channel_obj.id))
                if sid:
                    stream_id = int(sid)
            except Exception:
                stream_id = None

        if stream_id:
            try:
                stream_obj = Stream.objects.get(id=stream_id)
            except Exception:
                stream_obj = None

        # Populate stream details
        payload["stream_id"] = stream_id
        payload["stream_name"] = getattr(stream_obj, "name", None)
        payload["stream_url"] = getattr(stream_obj, "url", None)

        # Channel URL: use stream URL as best-effort
        payload["channel_url"] = payload.get("stream_url")

        # Provider name from M3U account
        provider_name = None
        try:
            if stream_obj and stream_obj.m3u_account:
                provider_name = stream_obj.m3u_account.name
        except Exception:
            provider_name = None
        payload["provider_name"] = provider_name

        payload["profile_used"] = _connect_profile_used(channel_obj, channel_id)

        # remove empty keys (keep falsy values such as speed=0.0)
        for k in list(payload.keys()):
            if payload[k] is None or payload[k] == "":
                del payload[k]

        trigger_event(event_type, payload)

    except Exception:
        # Don't fail main path if connect dispatch fails
        pass
    finally:
        if _should_use_sync_websocket_send() or _is_gevent_monkey_patched():
            close_old_connections()


def _dispatch_system_event_integrations(
    event_type, channel_id=None, channel_name=None, **details
):
    """
    Run Connect subscriptions and plugin event hooks without blocking the caller.

    On gevent uWSGI workers, dispatch runs in a spawned greenlet so slow webhooks,
    scripts, or plugin handlers cannot stall live-proxy teardown or streaming paths.
    Celery prefork workers (gevent patched but no hub) run synchronously instead.
    """

    def _run():
        try:
            dispatch_event_system(
                event_type,
                channel_id=channel_id,
                channel_name=channel_name,
                **details,
            )
        except Exception as e:
            logger.error(
                "Failed to dispatch Connect/plugin handlers for event %s: %s",
                event_type,
                e,
            )

    if _should_use_sync_websocket_send():
        _run()
    elif _is_gevent_monkey_patched():
        import gevent

        gevent.spawn(_run)
    else:
        _run()


_SystemEvent = namedtuple("_SystemEvent", "event_type channel_id channel_name details")

# Upper bound on events waiting for the writer. Far above any real burst; it only
# fills when the database has stalled, and then new events are dropped, not queued
# without limit.
_SYSTEM_EVENT_QUEUE_SIZE = 1000
# Events written per round of database work when a burst has queued up.
_SYSTEM_EVENT_BATCH_SIZE = 50
_SYSTEM_EVENT_DROP_LOG_INTERVAL = 10.0


def _system_events_use_gevent_writer():
    """True where a queued system event will actually be written (uWSGI gevent workers).

    Celery workers can inherit gevent patching without a running hub, so a
    greenlet queued there would never run. Tests and management commands are not
    patched at all. Both write inline.
    """
    return _is_gevent_monkey_patched() and not _is_celery_worker_context()


class _SystemEventWriter:
    """One greenlet per process that persists queued system events.

    Bounded on purpose. A single writer holds at most one pooled DB connection,
    and only while it is writing, so a burst of events cannot compete with
    request handlers for the small per-worker connection pool the way one
    spawned greenlet per event would. Events are written in the order they were
    logged, and events that pile up while a write is in flight go out together.
    """

    def __init__(self):
        self._pid = None
        self._queue = None
        self._greenlet = None
        self._dropped = 0
        self._last_drop_log = None

    def submit(self, event):
        """Queue an event for the writer without touching the database."""
        import gevent.queue

        queue = self._ensure_running()
        try:
            queue.put_nowait(event)
        except gevent.queue.Full:
            self._note_dropped()

    def _ensure_running(self):
        import gevent
        import gevent.queue

        pid = os.getpid()
        if self._queue is None or self._pid != pid:
            # First use, or a forked worker: the parent's queue and greenlet do
            # not run in this process.
            self._queue = gevent.queue.Queue(maxsize=_SYSTEM_EVENT_QUEUE_SIZE)
            self._greenlet = None
            self._pid = pid
        if self._greenlet is None or self._greenlet.dead:
            self._greenlet = gevent.spawn(self._run, self._queue)
        return self._queue

    def _note_dropped(self):
        self._dropped += 1
        now = time.monotonic()
        if (
            self._last_drop_log is None
            or now - self._last_drop_log >= _SYSTEM_EVENT_DROP_LOG_INTERVAL
        ):
            logger.warning(
                "System event queue is full (%d); dropped %d event(s)",
                _SYSTEM_EVENT_QUEUE_SIZE,
                self._dropped,
            )
            self._dropped = 0
            self._last_drop_log = now

    @staticmethod
    def _run(queue):
        import gevent.queue

        while True:
            batch = [queue.get()]
            while len(batch) < _SYSTEM_EVENT_BATCH_SIZE:
                try:
                    batch.append(queue.get_nowait())
                except gevent.queue.Empty:
                    break
            try:
                _write_system_events(batch)
            except Exception:
                # _write_system_events already contains database errors. This
                # only guarantees that nothing can end the writer.
                logger.exception("System event writer failed")


_system_event_writer = _SystemEventWriter()


def _insert_system_events(events):
    """Insert events and return the ones that were stored.

    A batch goes in with one statement. If that fails, events are retried one at
    a time so a single malformed event (bad UUID, detail that is not JSON) does
    not cost the rest of its batch.
    """
    from core.models import SystemEvent

    def _row(event):
        return SystemEvent(
            event_type=event.event_type,
            channel_id=event.channel_id,
            channel_name=event.channel_name,
            details=event.details,
        )

    if len(events) > 1:
        try:
            SystemEvent.objects.bulk_create([_row(event) for event in events])
            return list(events)
        except Exception as e:
            logger.warning(
                "Batch insert of %d system events failed (%s); retrying individually",
                len(events),
                e,
            )

    stored = []
    for event in events:
        try:
            SystemEvent.objects.create(
                event_type=event.event_type,
                channel_id=event.channel_id,
                channel_name=event.channel_name,
                details=event.details,
            )
            stored.append(event)
        except Exception as e:
            logger.error(f"Failed to log system event {event.event_type}: {e}")
    return stored


def _trim_system_events():
    """Delete events beyond the configured max_system_events history."""
    from core.models import SystemEvent, CoreSettings

    # Get max events from settings (default 100)
    try:
        max_events = int(
            CoreSettings.get_system_settings().get("max_system_events", 100) or 100
        )
    except Exception:
        max_events = 100

    # Delete old events beyond the limit (keep it efficient with a single query)
    total_count = SystemEvent.objects.count()
    if total_count > max_events:
        # Get the ID of the event at the cutoff point
        cutoff_event = SystemEvent.objects.values_list('id', flat=True)[max_events]
        # Delete all events with ID less than cutoff (older events)
        SystemEvent.objects.filter(id__lt=cutoff_event).delete()


def _write_system_events(events):
    """Persist events, trim the history, then hand them to Connect and plugins."""
    from django.db import close_old_connections

    try:
        stored = _insert_system_events(events)

        # Connect integrations and plugin event hooks (non-blocking on gevent uWSGI)
        for event in stored:
            _dispatch_system_event_integrations(
                event.event_type,
                channel_id=event.channel_id,
                channel_name=event.channel_name,
                **event.details,
            )

        if stored:
            _trim_system_events()

    except Exception as e:
        # Don't let event logging break the main application
        logger.error(f"Failed to log system events: {e}")
    finally:
        # geventpool keeps checked-out connections until close(); release promptly
        # when logging from proxy greenlets/threads outside a normal request cycle.
        if _is_gevent_monkey_patched():
            close_old_connections()


def log_system_event(event_type, channel_id=None, channel_name=None, **details):
    """
    Log a system event and maintain the configured max history.

    Safe to call from any hot path (request handlers, streaming generators, the
    stream manager thread). On uWSGI gevent workers the event is queued and
    written by a background greenlet, so the caller never waits on the database
    and the call cannot raise. The event time is when it was written, which is
    normally immediately. Celery workers, management commands and tests write
    inline.

    Args:
        event_type: Type of event (e.g., 'channel_start', 'client_connect')
        channel_id: Optional UUID of the channel
        channel_name: Optional name of the channel
        **details: Additional details to store in the event (stored as JSON)

    Example:
        log_system_event('channel_start', channel_id=uuid, channel_name='CNN',
                        stream_url='http://...', user='admin')
    """
    if _system_events_use_gevent_writer():
        try:
            # Snapshot so later changes by the caller cannot alter a queued event.
            try:
                queued_details = copy.deepcopy(details)
            except Exception:
                queued_details = details
            _system_event_writer.submit(
                _SystemEvent(event_type, channel_id, channel_name, queued_details)
            )
            return
        except Exception as e:
            # Queueing failed; fall back to writing here rather than losing the event.
            logger.error(f"Could not queue system event {event_type}: {e}")

    _write_system_events([_SystemEvent(event_type, channel_id, channel_name, details)])


def _send_async(channel_layer, group, message):
    """Send a channel layer group message without blocking the gevent hub."""
    def _do():
        try:
            async_to_sync(channel_layer.group_send)(group, message)
        except Exception as e:
            logger.warning(f"Failed WebSocket group_send to '{group}': {e}")

    try:
        import gevent.monkey
        if gevent.monkey.is_module_patched("threading"):
            import gevent
            gevent.spawn(_gevent_ws_send, group, message)
            return
    except Exception:
        pass
    _do()


# Admin inbox notices when auth rate limiting trips. Cooldown is shared across
# workers via the default Redis cache so spray does not refill the bell;
# deleting the row clears dismissals so a later window can notify again.
XC_AUTH_LOCKOUT_NOTICE_KEY = "xc-auth-lockout"
XC_AUTH_LOCKOUT_COOLDOWN_CACHE_KEY = "xc_auth_lockout_notice_cooldown"
XC_AUTH_LOCKOUT_COOLDOWN_SECONDS = 3600

LOGIN_RATE_LIMIT_NOTICE_KEY = "login-rate-limit"
LOGIN_RATE_LIMIT_COOLDOWN_CACHE_KEY = "login_rate_limit_notice_cooldown"
LOGIN_RATE_LIMIT_COOLDOWN_SECONDS = 3600

API_KEY_AUTH_LOCKOUT_NOTICE_KEY = "api-key-auth-lockout"
API_KEY_AUTH_LOCKOUT_COOLDOWN_CACHE_KEY = "api_key_auth_lockout_notice_cooldown"
API_KEY_AUTH_LOCKOUT_COOLDOWN_SECONDS = 3600


def _notify_auth_lockout_inbox(
    *,
    notification_key,
    cooldown_cache_key,
    cooldown_seconds,
    title,
    message,
):
    """Create or refresh a cooldown-gated auth lockout admin inbox notice.

    Claims the cooldown with ``cache.add`` first so overlapping trips produce
    one notice. If creating the row fails after the claim, the cooldown key is
    cleared so a later attempt can try again. Returns the notification when
    one was created, otherwise None.
    """
    from django.core.cache import cache

    from core.models import SystemNotification

    if not cache.add(cooldown_cache_key, True, timeout=cooldown_seconds):
        return None

    try:
        SystemNotification.objects.filter(notification_key=notification_key).delete()
        notification = SystemNotification.objects.create(
            notification_key=notification_key,
            notification_type=SystemNotification.NotificationType.WARNING,
            priority=SystemNotification.Priority.HIGH,
            source=SystemNotification.Source.SYSTEM,
            title=title,
            message=message,
            action_data={
                "action_url": "/stats",
                "action_text": "Open Stats",
            },
            is_active=True,
            admin_only=True,
        )
    except Exception:
        cache.delete(cooldown_cache_key)
        raise

    send_websocket_notification(notification)
    return notification


def notify_xc_auth_lockout_inbox():
    """Create or refresh the cooldown-gated XC lockout admin inbox notice."""
    return _notify_auth_lockout_inbox(
        notification_key=XC_AUTH_LOCKOUT_NOTICE_KEY,
        cooldown_cache_key=XC_AUTH_LOCKOUT_COOLDOWN_CACHE_KEY,
        cooldown_seconds=XC_AUTH_LOCKOUT_COOLDOWN_SECONDS,
        title="XC authentication rate limit triggered",
        message=(
            "One or more clients were temporarily locked out after too many "
            "failed XC credential attempts. Check System Events on the Stats "
            "page for IP addresses and details."
        ),
    )


def notify_login_rate_limit_inbox():
    """Create or refresh the cooldown-gated JWT/admin login lockout notice."""
    return _notify_auth_lockout_inbox(
        notification_key=LOGIN_RATE_LIMIT_NOTICE_KEY,
        cooldown_cache_key=LOGIN_RATE_LIMIT_COOLDOWN_CACHE_KEY,
        cooldown_seconds=LOGIN_RATE_LIMIT_COOLDOWN_SECONDS,
        title="Login rate limit triggered",
        message=(
            "One or more clients were temporarily locked out after too many "
            "login attempts (JWT, reverse-proxy headers, or Django admin). Check "
            "System Events on the Stats page for IP addresses and details."
        ),
    )


def notify_api_key_auth_lockout_inbox():
    """Create or refresh the cooldown-gated API-key lockout admin inbox notice."""
    return _notify_auth_lockout_inbox(
        notification_key=API_KEY_AUTH_LOCKOUT_NOTICE_KEY,
        cooldown_cache_key=API_KEY_AUTH_LOCKOUT_COOLDOWN_CACHE_KEY,
        cooldown_seconds=API_KEY_AUTH_LOCKOUT_COOLDOWN_SECONDS,
        title="API key authentication rate limit triggered",
        message=(
            "One or more clients were temporarily locked out after too many "
            "failed API key attempts. Check System Events on the Stats page "
            "for IP addresses and details."
        ),
    )


def send_websocket_notification(notification):
    """
    Send a system notification to all connected WebSocket clients.

    Args:
        notification: A SystemNotification model instance or dict with notification data

    Example:
        from core.models import SystemNotification
        notification = SystemNotification.create_version_notification('0.19.0', 'https://...')
        send_websocket_notification(notification)
    """
    try:
        channel_layer = get_channel_layer()

        # Convert model instance to dict if needed
        if hasattr(notification, 'id'):
            notification_data = {
                'id': notification.id,
                'notification_key': notification.notification_key,
                'notification_type': notification.notification_type,
                'priority': notification.priority,
                'title': notification.title,
                'message': notification.message,
                'action_data': notification.action_data,
                'is_active': notification.is_active,
                'admin_only': notification.admin_only,
                'source': notification.source,
                'created_at': notification.created_at.isoformat() if notification.created_at else None,
            }
        else:
            notification_data = notification

        _send_async(
            channel_layer,
            'updates',
            {
                'type': 'update',
                'data': {
                    'type': 'system_notification',
                    'notification': notification_data,
                }
            }
        )
        logger.debug(f"Sent WebSocket notification: {notification_data.get('title', 'Unknown')}")
    except Exception as e:
        logger.error(f"Failed to send WebSocket notification: {e}")


def get_host_and_port(request):
    """
    Returns (host, port) for building absolute URIs.
    - Prefers X-Forwarded-Host/X-Forwarded-Port only from a trusted proxy.
    - Falls back to Host header (explicit port wins; bare Host means scheme default).
    - Returns None for port if using standard ports (80/443) to omit from URLs.
    """
    from dispatcharr.utils import request_from_trusted_proxy

    host, port, _scheme = _resolve_host_port_scheme(
        request, request_from_trusted_proxy(request)
    )
    return host, port


def _resolve_host_port_scheme(request, trust_forwarded):
    """Shared (host, port, scheme) resolution for get_host_and_port /
    build_absolute_uri_with_port, taking a precomputed trust_forwarded so
    callers needing both host/port and scheme don't redo the trusted-proxy
    and scheme checks."""
    scheme = _request_scheme(request, trust_forwarded=trust_forwarded)
    standard_port = "443" if scheme == "https" else "80"

    # 1. Try X-Forwarded-Host (may include port) when the peer is trusted
    if trust_forwarded:
        xfh = request.META.get("HTTP_X_FORWARDED_HOST")
        if xfh:
            if ":" in xfh:
                host, port = xfh.split(":", 1)
                if port == standard_port:
                    return host, None, scheme
                return host, port, scheme
            else:
                host = xfh

            port = request.META.get("HTTP_X_FORWARDED_PORT")
            if port:
                return host, (None if port == standard_port else port), scheme
            if request.META.get("HTTP_X_FORWARDED_PROTO"):
                return host, None, scheme

    # 2. Try Host header
    raw_host = request.get_host()
    if ":" in raw_host:
        host, port = raw_host.split(":", 1)
        return host, (None if port == standard_port else port), scheme
    else:
        host = raw_host

    # 3. Trusted X-Forwarded-Port when Host has no port (e.g. public :8443)
    if trust_forwarded:
        port = request.META.get("HTTP_X_FORWARDED_PORT")
        if port:
            return host, (None if port == standard_port else port), scheme

    # Bare Host implies the scheme default port (80/443); omit it from URLs.
    return host, None, scheme


def _request_scheme(request, *, trust_forwarded: bool) -> str:
    """Return the URL scheme, honoring forwarded proto only for trusted peers.

    Django's ``request.scheme`` also consults ``SECURE_PROXY_SSL_HEADER``, so
    for untrusted peers we fall back to the raw WSGI scheme and ignore
    ``X-Forwarded-Proto``.
    """
    if trust_forwarded:
        forwarded = (request.META.get("HTTP_X_FORWARDED_PROTO") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
        return request.scheme
    get_scheme = getattr(request, "_get_scheme", None)
    if callable(get_scheme):
        return get_scheme()
    return "http"


def build_absolute_uri_with_port(request, path):
    """
    Build an absolute URI with optional port.
    Port is omitted from URL if None (standard port for scheme).
    Forwarded scheme is used only when the peer is a trusted proxy.
    """
    from dispatcharr.utils import request_from_trusted_proxy

    trust_forwarded = request_from_trusted_proxy(request)
    host, port, scheme = _resolve_host_port_scheme(request, trust_forwarded)
    if port:
        return f"{scheme}://{host}:{port}{path}"
    return f"{scheme}://{host}{path}"


def send_notification_dismissed(notification_key):
    """
    Notify all connected clients that a notification was dismissed.
    Useful for syncing dismissal state across multiple browser tabs/sessions.

    Args:
        notification_key: The unique key of the dismissed notification
    """
    try:
        channel_layer = get_channel_layer()

        _send_async(
            channel_layer,
            'updates',
            {
                'type': 'update',
                'data': {
                    'type': 'notification_dismissed',
                    'notification_key': notification_key,
                }
            }
        )
    except Exception as e:
        logger.error(f"Failed to send notification dismissed event: {e}")

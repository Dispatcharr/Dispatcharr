"""Stream connection management for TS proxy"""

import functools
import threading
import time
import socket
import requests
import subprocess
import gevent
import re
from contextlib import contextmanager
from django.db import connection, close_old_connections
from apps.proxy.config import TSConfig as Config
from apps.proxy.ts_psi import find_ts_sync
from apps.channels.models import Channel
from ..utils import log_system_event
from .ingest_lag import (
    ADOPT_CUSHION_SECONDS,
    CLUSTER_GAP_SECONDS,
    JOIN_DENSE_SAMPLE_SECONDS,
    IngestLagTracker,
)
from ..ts_clock import (
    last_clock_on_pid_with_offset,
    sample_media_clock,
    sample_media_clock_for_relock,
)
from ..utils import detect_stream_type, get_logger, signal_process_tree
from ..redis_keys import RedisKeys
from ..constants import ChannelState, StreamType, ChannelMetadataField
from ..config_helper import ConfigHelper
from ..url_utils import get_alternate_streams, get_stream_info_for_switch, get_stream_object
from ..utils import expand_random_user_agent, resolve_channel_display_name
from core.utils import is_uuid

logger = get_logger()


def _present(**fields):
    """Drop unset fields so system events do not persist (or display) null values."""
    return {key: value for key, value in fields.items() if value is not None}


def _holds_switch_lock(method):
    """Run a StreamManager method while no other switch on the channel is running."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._switch_lock:
            return method(self, *args, **kwargs)
    return wrapper


class StreamManager:
    """Manages a connection to a TS stream without using raw sockets"""

    # Distinct from a missing stream id (None), which can still time out once.
    _NO_BUFFERING_TIMEOUT_ERROR = object()
    # Advanced stream analysis state. None means the feature is off, and
    # __init__ replaces it only when the setting is on.
    ingest_lag = None
    # VLC has no end-of-probe marker. Buffer its stream info and write the DB
    # once stderr has been quiet this long, and again when the reader exits.
    _VLC_DB_FLUSH_DELAY = 1.5

    def __init__(
        self,
        channel_id,
        url,
        buffer,
        user_agent=None,
        transcode=False,
        stream_id=None,
        worker_id=None,
        channel_name=None,
    ):
        # Basic properties
        self.channel_id = channel_id
        # Prefer caller/Redis name so construction never checks out a geventpool slot.
        redis_client = getattr(buffer, "redis_client", None)
        self.channel_name = resolve_channel_display_name(
            channel_id, channel_name=channel_name, redis_client=redis_client
        )
        self.url = url
        self.buffer = buffer
        self.running = True
        self.connected = False
        self.retry_count = 0
        self.max_retries = ConfigHelper.max_retries()
        self._retry_window_seconds = ConfigHelper.retry_window_seconds()
        self._last_failure_time = None
        self._stable_connection_threshold = ConfigHelper.stable_connection_threshold()
        self.current_response = None
        self.current_session = None
        self.url_switching = False
        self.url_switch_start_time = 0
        self.url_switch_timeout = ConfigHelper.url_switch_timeout()
        self.switch_refused = False
        # One switch at a time, so the counted profile and the playing URL
        # always come from the same switch.
        self._switch_lock = threading.RLock()
        self.buffering = False
        self.buffering_timeout = ConfigHelper.buffering_timeout()
        self.buffering_speed = ConfigHelper.buffering_speed()
        self.advanced_stream_analysis = ConfigHelper.advanced_stream_analysis()
        self.buffering_start_time = None
        self._buffering_state_written_at = 0.0
        self._last_buffering_event_at = None
        self._last_buffering_event_stream_id = None
        # Next buffering-timeout failover attempt after a failed switch.
        # Never cleared: a later episode only times out once this has passed.
        self._buffering_failover_retry_at = 0
        # connection_start_time already judged stable for this connection.
        self._stable_noted_connection_start = None
        # Stream id for which a buffering_timeout channel_error was already logged.
        # Lets each stalled stream emit once without repeating on every stats line.
        self.buffering_timeout_error_stream_id = self._NO_BUFFERING_TIMEOUT_ERROR
        # Store worker_id for ownership checks
        self.worker_id = worker_id
        # Tracker, timers, and the socket hook only when advanced stream analysis
        # is on. The off path must not allocate or sample PTS.
        if self.advanced_stream_analysis:
            self.new_client_behind_seconds = ConfigHelper.new_client_behind_seconds()
            self.cushion_trip_seconds = IngestLagTracker.cushion_trip_seconds(
                self.new_client_behind_seconds
            )
            self._init_ingest_lag_state()
            if buffer is not None:
                buffer.enable_media_index(True)
                buffer.on_packets_received = self._on_packets_received

        # Sockets used for transcode jobs
        self.socket = None
        self.transcode = transcode
        self.transcode_process = None

        # User agent for connection
        self.user_agent = user_agent or Config.DEFAULT_USER_AGENT

        # Stream health monitoring. True until this connection delivers a chunk.
        self.last_data_time = time.time()
        self._connection_awaiting_data = True
        # Set when a startup switch finds no other stream to move to.
        self._startup_failover_exhausted = False
        self.healthy = True
        self.health_check_interval = ConfigHelper.get('HEALTH_CHECK_INTERVAL', 5)
        self.chunk_size = ConfigHelper.chunk_size()

        # Recovery flags the health monitor raises for the main loop.
        self.needs_reconnect = False
        self.needs_stream_switch = False
        self.last_health_action_time = 0

        # Add to your __init__ method
        self._buffer_check_timers = []
        self._init_buffer_promoted = False
        self.stopping = False
        self.stop_requested = False

        # Add tracking for tried streams and current stream
        self.current_stream_id = stream_id
        self.tried_stream_ids = set()

        # Full-list exhaustion wraps (capped by MAX_STREAM_SWITCHES).
        self._failover_rotation_passes = 0
        self._rotation_cooldown_until = None
        self._had_successful_connection = False

        if stream_id:
            self.tried_stream_ids.add(stream_id)
            logger.info(f"Initialized stream manager for channel {buffer.channel_id} with stream ID {stream_id}")
        else:
            # Try to get stream ID from Redis metadata if available
            if hasattr(buffer, 'redis_client') and buffer.redis_client:
                try:
                    metadata_key = RedisKeys.channel_metadata(channel_id)

                    # Log all metadata for debugging purposes
                    metadata = buffer.redis_client.hgetall(metadata_key)
                    if metadata:
                        logger.debug(f"Redis metadata for channel {channel_id}: {metadata}")

                    # Try to get stream_id specifically
                    stream_id_bytes = buffer.redis_client.hget(metadata_key, "stream_id")
                    if stream_id_bytes:
                        self.current_stream_id = int(stream_id_bytes)
                        self.tried_stream_ids.add(self.current_stream_id)
                        logger.info(f"Loaded stream ID {self.current_stream_id} from Redis for channel {buffer.channel_id}")
                    else:
                        logger.warning(f"No stream_id found in Redis for channel {channel_id}. "
                                     f"Stream switching will rely on URL comparison to avoid selecting the same stream.")
                except Exception as e:
                    logger.warning(f"Error loading stream ID from Redis: {e}")
            else:
                logger.warning(f"Unable to get stream ID for channel {channel_id}. "
                             f"Stream switching will rely on URL comparison to avoid selecting the same stream.")

        logger.info(f"Initialized stream manager for channel {buffer.channel_id}")

        self.transcode_process_active = False

        # Track stream command for efficient log parser routing
        self.stream_command = None
        self.parser_type = None  # Will be set when transcode process starts

        # Add tracking for data throughput
        self.bytes_processed = 0
        self.last_bytes_update = time.time()

        # Cached result of the pipelined Redis ownership audit (hot read path).
        self._ownership_cache_valid_until = 0.0
        self._ownership_cached = True
        self._OWNERSHIP_CHECK_INTERVAL = 1.0
        self.bytes_update_interval = 5  # Update Redis every 5 seconds

        # Add stderr reader thread property
        self.stderr_reader_thread = None
        self.ffmpeg_input_phase = True  # Track if we're still reading input info
        # Fields parsed during the current FFmpeg input probe, written to the DB
        # once. Reset for every new process by _begin_probe().
        self._probe_db_stats = {}
        self._probe_stats_flushed = False
        self._probe_stream_id = None
        # True only between a VLC audio ES pid line and its language line.
        self._vlc_audio_lang_pending = False
        self._probe_generation = 0
        self._vlc_db_flush_timer = None

        # Add HTTP reader thread property
        self.http_reader = None

        # Output bitrate smoothing / throttled DB persistence
        self._smoothed_output_bitrate = None
        self._last_bitrate_db_save_time = 0
        self._bitrate_db_save_interval = 30  # seconds between DB writes
        self._bitrate_warmup_samples = 10   # discard first N samples while EMA stabilizes (~5s)

    def _create_session(self):
        """Create and configure requests session with optimal settings"""
        session = requests.Session()

        # Configure session headers
        session.headers.update({
            'User-Agent': self.user_agent,
            'Connection': 'keep-alive'
        })

        # Set up connection pooling for better performance
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=1,     # Single connection for this stream
            pool_maxsize=1,         # Max size of connection pool
            max_retries=3,          # Auto-retry for failed requests
            pool_block=False        # Don't block when pool is full
        )

        # Apply adapter to both HTTP and HTTPS
        session.mount('http://', adapter)
        session.mount('https://', adapter)

        return session

    def _record_connection_failure(self):
        """Record a failure; reset the counter if the last one was long ago."""
        now = time.time()
        if (
            self._last_failure_time is not None
            and (now - self._last_failure_time) > self._retry_window_seconds
        ):
            self.retry_count = 0
        self._last_failure_time = now
        self.retry_count += 1
        return self.retry_count

    def _clear_connection_failure_history(self):
        self.retry_count = 0
        self._last_failure_time = None

    def _note_stable_connection(self):
        """Reset stream-switch bookkeeping after sustained successful playback."""
        if self.current_stream_id:
            self.tried_stream_ids = {self.current_stream_id}
        else:
            self.tried_stream_ids.clear()
        self._failover_rotation_passes = 0
        self._rotation_cooldown_until = None

    def _note_stable_before_buffering(self):
        """Reset failover rotation if this connection was stable before buffering.

        Same rule as the run loop's post-close path, measured to buffering
        onset. Once per connection so later retries keep their throttle.
        Returns True if the rotation state was reset.
        """
        buffering_start = self.buffering_start_time
        if buffering_start is None:
            return False

        connection_start = getattr(self, 'connection_start_time', 0)
        if not connection_start:
            return False
        if getattr(self, '_stable_noted_connection_start', None) == connection_start:
            return False

        healthy_for = buffering_start - connection_start
        if healthy_for < self._stable_connection_threshold:
            return False

        self._stable_noted_connection_start = connection_start
        logger.info(
            f"Stream was stable for {healthy_for:.1f} seconds before buffering, "
            f"resetting switch rotation state for channel: {self.channel_id}"
        )
        self._note_stable_connection()
        return True

    def _sleep_interruptible(self, seconds):
        """Sleep in short slices so stop/shutdown can abort a cooldown wait."""
        deadline = time.time() + seconds
        while time.time() < deadline:
            if not self.running or self.stop_requested:
                return False
            gevent.sleep(min(0.5, max(0.0, deadline - time.time())))
        return self.running and not self.stop_requested

    def _rotation_cooldown_remaining(self):
        """Seconds left on an armed rotation cooldown, or None if none is pending."""
        cooldown_until = getattr(self, '_rotation_cooldown_until', None)
        if cooldown_until is None:
            return None
        return max(0.0, cooldown_until - time.time())

    def _try_next_stream_with_cooldown(self, reason=None):
        """Try next stream; if a wrap cooldown was armed, wait here then retry once.

        Only call from the stream manager run loop. Do not call from the stderr
        reader / buffering-timeout path, which must stay non-blocking.
        """
        if self._try_next_stream(reason=reason):
            return True

        remaining = self._rotation_cooldown_remaining()
        if remaining is None:
            return False

        stream_before = self.current_stream_id
        if remaining > 0:
            logger.warning(
                f"Waiting {remaining:.1f}s before wrapping failover for channel "
                f"{self.channel_id}"
            )
            if not self._sleep_interruptible(remaining):
                return False

        # Buffering-timeout (stderr thread) may already have wrapped while we slept.
        if self.current_stream_id != stream_before:
            return True

        return self._try_next_stream(reason=reason)

    def _wait_for_existing_processes_to_close(self, timeout=5.0):
        """Wait for existing processes/connections to fully close before establishing new ones"""
        start_time = time.time()

        while time.time() - start_time < timeout:
            # Check if transcode process is still running
            if self.transcode_process and self.transcode_process.poll() is None:
                logger.debug(f"Waiting for existing transcode process to terminate for channel {self.channel_id}")
                gevent.sleep(0.1)
                continue

            # Check if HTTP connections are still active
            if self.current_response or self.current_session:
                logger.debug(f"Waiting for existing HTTP connections to close for channel {self.channel_id}")
                gevent.sleep(0.1)
                continue

            # Check if socket is still active
            if self.socket:
                logger.debug(f"Waiting for existing socket to close for channel {self.channel_id}")
                gevent.sleep(0.1)
                continue

            # All processes/connections are closed
            logger.debug(f"All existing processes closed for channel {self.channel_id}")
            return True

        # Timeout reached
        logger.warning(f"Timeout waiting for existing processes to close for channel {self.channel_id} after {timeout}s")
        return False

    def _invalidate_ownership_cache(self):
        self._ownership_cache_valid_until = 0.0

    @staticmethod
    def _decode_redis_value(value):
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode()
        return value

    def _disconnect_shutdown_ready(self, disconnect_value):
        """True when last-client disconnect has passed the configured shutdown delay."""
        if not disconnect_value:
            return False

        shutdown_delay = ConfigHelper.channel_shutdown_delay()
        if shutdown_delay <= 0:
            return True

        disconnect_value = self._decode_redis_value(disconnect_value)
        try:
            disconnect_time = float(disconnect_value)
        except (ValueError, TypeError):
            return False
        return (time.time() - disconnect_time) >= shutdown_delay

    def _evaluate_ownership_from_redis(self, redis_client):
        """Single pipelined Redis round-trip for the full ownership audit."""
        stop_key = RedisKeys.channel_stopping(self.channel_id)
        metadata_key = RedisKeys.channel_metadata(self.channel_id)
        clients_key = RedisKeys.clients(self.channel_id)
        owner_key = RedisKeys.channel_owner(self.channel_id)
        disconnect_key = RedisKeys.last_client_disconnect(self.channel_id)

        pipe = redis_client.pipeline(transaction=False)
        pipe.exists(stop_key)
        pipe.exists(metadata_key)
        pipe.scard(clients_key)
        pipe.get(owner_key)
        pipe.get(disconnect_key)
        pipe.hget(metadata_key, ChannelMetadataField.STATE)
        (
            stop_exists,
            metadata_exists,
            client_count,
            current_owner,
            disconnect_value,
            state_raw,
        ) = pipe.execute()

        if stop_exists:
            return False

        if not metadata_exists:
            logger.warning(
                f"Channel {self.channel_id} metadata removed from Redis - stopping upstream"
            )
            return False

        client_count = client_count or 0
        state = self._decode_redis_value(state_raw)
        current_owner = self._decode_redis_value(current_owner)

        if current_owner and current_owner != self.worker_id:
            logger.warning(
                f"Channel {self.channel_id} is owned by worker {current_owner}, "
                f"not this worker {self.worker_id} - stopping upstream"
            )
            return False

        if not current_owner:
            # Owner key can be briefly missing during setup; keep the upstream
            # for any PRE_ACTIVE state so init is not aborted mid-flight.
            if client_count == 0 and state not in ChannelState.PRE_ACTIVE:
                logger.warning(
                    f"Channel {self.channel_id} has no owner and no clients - stopping upstream"
                )
                return False
            return True

        # Only skip the disconnect timer during startup. BUFFERING is mid-stream,
        # so it uses the same timer as ACTIVE.
        if (
            client_count == 0
            and state not in ChannelState.STARTUP
            and self._disconnect_shutdown_ready(disconnect_value)
        ):
            logger.info(
                f"Channel {self.channel_id} disconnect shutdown ready - stopping upstream"
            )
            return False

        return True

    def _still_owner(self, *, force=False):
        """Return True while this worker should keep the upstream connection open."""
        if self.stopping or self.stop_requested:
            return False

        if not self.worker_id:
            return True

        redis_client = getattr(self.buffer, 'redis_client', None)
        if not redis_client:
            return True

        now = time.time()
        if not force and now < self._ownership_cache_valid_until:
            return self._ownership_cached

        try:
            result = self._evaluate_ownership_from_redis(redis_client)
            self._ownership_cached = result
            self._ownership_cache_valid_until = now + self._OWNERSHIP_CHECK_INTERVAL
            return result
        except Exception as e:
            logger.debug(f"Ownership check failed for channel {self.channel_id}: {e}")
            return True

    def _upstream_may_continue(self):
        """
        Per-chunk gate for the hot read path.

        Local stop flags are checked every chunk. The coordinated-teardown Redis
        flag is checked every chunk (one EXISTS). The full ownership audit is
        pipelined and cached for ~1s — enough for loop boundaries while avoiding
        6+ Redis round-trips per chunk during steady streaming.
        """
        if self.stopping or self.stop_requested or not self.running:
            return False
        if self.buffer is not None and self.buffer.stopping:
            return False

        redis_client = getattr(self.buffer, 'redis_client', None)
        if redis_client and self.worker_id:
            try:
                if redis_client.exists(RedisKeys.channel_stopping(self.channel_id)):
                    self._ownership_cached = False
                    self._ownership_cache_valid_until = 0.0
                    return False
            except Exception as e:
                logger.debug(
                    f"Channel stopping check failed for {self.channel_id}: {e}"
                )

        return self._still_owner()

    def _ensure_owner_or_stop(self):
        if self._still_owner(force=True):
            return True

        logger.warning(
            f"Stream manager for channel {self.channel_id} failed its ownership check "
            f"(worker {self.worker_id}) - stopping upstream"
        )
        self.stop()
        return False

    def run(self):
        """Main execution loop using HTTP streaming with improved connection handling and stream switching"""
        # Add a stop flag to the class properties
        self.stop_requested = False
        # Add tracking for stream switching attempts
        stream_switch_attempts = 0
        # Get max stream switches from config using the helper method
        max_stream_switches = ConfigHelper.max_stream_switches()  # Prevent infinite switching loops

        try:


            # Start health monitor thread
            health_thread = threading.Thread(target=self._monitor_health, daemon=True)
            health_thread.start()

            logger.info(f"Starting stream for URL: {self.url} for channel {self.channel_id}")

            # Main stream switching loop - we'll try different streams if needed
            while self.running and stream_switch_attempts <= max_stream_switches:
                close_old_connections()
                if not self._ensure_owner_or_stop():
                    break
                # Check for stuck switching state
                if self.url_switching and time.time() - self.url_switch_start_time > self.url_switch_timeout:
                    logger.warning(f"URL switching state appears stuck for channel {self.channel_id} "
                                 f"({time.time() - self.url_switch_start_time:.1f}s > {self.url_switch_timeout}s timeout). "
                                 f"Resetting switching state.")
                    self._reset_url_switching_state()

                # NEW: Check for health monitor recovery requests
                if hasattr(self, 'needs_reconnect') and self.needs_reconnect and not self.url_switching:
                    logger.info(f"Health monitor requested reconnect for channel {self.channel_id}")
                    self.needs_reconnect = False

                    # Attempt reconnect without changing streams
                    if self._attempt_reconnect():
                        logger.info(f"Health-requested reconnect successful for channel {self.channel_id}")
                        self._clear_connection_failure_history()
                        continue  # Go back to main loop
                    else:
                        logger.warning(f"Health-requested reconnect failed, will try stream switch for channel {self.channel_id}")
                        self.needs_stream_switch = True

                if hasattr(self, 'needs_stream_switch') and self.needs_stream_switch and not self.url_switching:
                    logger.info(f"Health monitor requested stream switch for channel {self.channel_id}")
                    self.needs_stream_switch = False

                    if self._try_next_stream_with_cooldown(reason='health_monitor'):
                        logger.info(f"Health-requested stream switch successful for channel {self.channel_id}")
                        stream_switch_attempts += 1
                        self._clear_connection_failure_history()
                        continue  # Go back to main loop with new stream
                    else:
                        logger.error(f"Health-requested stream switch failed for channel {self.channel_id}")
                        self._clear_connection_failure_history()
                        # Nowhere to switch to. Stop using the short startup clock for
                        # this URL so a slow first byte is not cut off every few seconds.
                        self._startup_failover_exhausted = True
                        # Continue with normal flow

                # Check stream type before connecting
                self.stream_type = detect_stream_type(self.url)
                if self.transcode == False and self.stream_type in (StreamType.HLS, StreamType.RTSP, StreamType.UDP):
                    stream_type_name = "HLS" if self.stream_type == StreamType.HLS else ("RTSP/RTP" if self.stream_type == StreamType.RTSP else "UDP")
                    logger.info(f"Detected {stream_type_name} stream: {self.url} for channel {self.channel_id}")
                    logger.info(f"{stream_type_name} streams require FFmpeg for channel {self.channel_id}")
                    # Enable transcoding for HLS, RTSP/RTP, and UDP streams
                    self.transcode = True
                    # We'll override the stream profile selection with ffmpeg in the transcoding section
                    self.force_ffmpeg = True
                url_failed = False
                if self.url_switching:
                    logger.debug(f"Skipping connection attempt during URL switch for channel {self.channel_id}")
                    gevent.sleep(0.1)
                    continue
                # Connection retry loop for current URL
                while (
                    self.running
                    and self.retry_count < self.max_retries
                    and not url_failed
                    and not self.needs_stream_switch
                ):
                    if not self._ensure_owner_or_stop():
                        break

                    attempt = self.retry_count + 1
                    logger.info(
                        f"Connection attempt {attempt}/{self.max_retries} "
                        f"for URL: {self.url} for channel {self.channel_id}"
                    )

                    # Handle connection based on whether we transcode or not
                    connection_result = False
                    try:
                        if self.transcode:
                            connection_result = self._establish_transcode_connection()
                        else:
                            connection_result = self._establish_http_connection()

                        if connection_result:
                            # Store connection start time to measure success duration
                            connection_start_time = time.time()
                            self._had_successful_connection = True

                            # Log reconnection event if this is a retry (not first attempt)
                            if self.retry_count > 0:
                                try:
                                    log_system_event(
                                        'channel_reconnect',
                                        channel_id=self.channel_id,
                                        channel_name=self.channel_name,
                                        attempt=attempt,
                                        max_attempts=self.max_retries,
                                        **_present(stream_id=self.current_stream_id),
                                    )
                                except Exception as e:
                                    logger.error(f"Could not log reconnection event: {e}")

                            # Successfully connected - read stream data until disconnect/error
                            self._process_stream_data()
                            # If we get here, the connection was closed/failed

                            connection_duration = time.time() - connection_start_time
                            stable_threshold = self._stable_connection_threshold

                            if self.needs_stream_switch:
                                logger.info(f"Stream needs to switch after {connection_duration:.1f} seconds for channel: {self.channel_id}")
                                break  # Exit to switch streams
                            if connection_duration >= stable_threshold:
                                logger.info(
                                    f"Stream was stable for {connection_duration:.1f} seconds, "
                                    f"resetting switch rotation state for channel: {self.channel_id}"
                                )
                                self._note_stable_connection()
                                stream_switch_attempts = 0

                        # Connection failed or ended - decide what to do next
                        if self.stop_requested or not self.running:
                            # Normal shutdown requested
                            return

                        if self.needs_reconnect:
                            # Health monitor asked for a same-URL reconnect. Clear the
                            # flag and tear the old socket down so the next establish
                            # does not orphan the reader thread, then fall through to
                            # the normal failure accounting. Repeated health reconnects
                            # count toward max_retries like any other URL failure.
                            self.needs_reconnect = False
                            logger.info(
                                f"Health monitor requested reconnect for channel: {self.channel_id}"
                            )
                            self._close_socket()

                        self.connected = False
                        failures = self._record_connection_failure()

                        if failures >= self.max_retries:
                            url_failed = True
                            logger.warning(
                                f"Maximum retry attempts ({self.max_retries}) reached for URL: {self.url} "
                                f"for channel: {self.channel_id}"
                            )

                            # Log connection error event
                            try:
                                log_system_event(
                                    'channel_error',
                                    channel_id=self.channel_id,
                                    channel_name=self.channel_name,
                                    error_type='connection_failed',
                                    attempts=self.max_retries,
                                    **_present(
                                        stream_id=self.current_stream_id,
                                        url=self.url[:100] if self.url else None,
                                    ),
                                )
                            except Exception as e:
                                logger.error(f"Could not log connection error event: {e}")
                        else:
                            # Wait with exponential backoff before retrying
                            timeout = min(.25 * failures, 3)  # Cap at 3 seconds
                            logger.info(
                                f"Reconnecting in {timeout} seconds... "
                                f"(attempt {failures}/{self.max_retries}) "
                                f"for channel: {self.channel_id}"
                            )
                            gevent.sleep(timeout)

                    except Exception as e:
                        logger.error(f"Connection error on channel: {self.channel_id}: {e}", exc_info=True)
                        self.connected = False
                        failures = self._record_connection_failure()

                        if failures >= self.max_retries:
                            url_failed = True

                            # Log connection error event with exception details
                            try:
                                log_system_event(
                                    'channel_error',
                                    channel_id=self.channel_id,
                                    channel_name=self.channel_name,
                                    error_type='connection_exception',
                                    attempts=self.max_retries,
                                    **_present(
                                        stream_id=self.current_stream_id,
                                        error_message=str(e)[:200] or None,
                                        url=self.url[:100] if self.url else None,
                                    ),
                                )
                            except Exception as log_error:
                                logger.error(f"Could not log connection error event: {log_error}")
                        else:
                            # Wait with exponential backoff before retrying
                            timeout = min(.25 * failures, 3)  # Cap at 3 seconds
                            logger.info(
                                f"Reconnecting in {timeout} seconds after error... "
                                f"(attempt {failures}/{self.max_retries}) "
                                f"for channel: {self.channel_id}"
                            )
                            gevent.sleep(timeout)

                # If URL failed and we're still running, try switching to another stream
                if url_failed and self.running:
                    logger.info(f"URL {self.url} failed after {self.retry_count} attempts, trying next stream for channel: {self.channel_id}")

                    # Try to switch to next stream (wait out wrap cooldown in this thread)
                    switch_result = self._try_next_stream_with_cooldown(reason='max_retries_exceeded')
                    if switch_result:
                        # Successfully switched to a new stream, continue with the new URL
                        stream_switch_attempts += 1
                        logger.info(f"Successfully switched to new URL: {self.url} (switch attempt {stream_switch_attempts}/{max_stream_switches}) for channel: {self.channel_id}")
                        self._clear_connection_failure_history()
                        # Continue outer loop with new URL - DON'T add a break statement here
                    else:
                        # No more streams to try
                        logger.error(f"Failed to find alternative streams after {stream_switch_attempts} attempts for channel: {self.channel_id}")
                        break
                elif not self.running:
                    # Normal shutdown was requested
                    break

        except Exception as e:
            logger.error(f"Stream error: {e}", exc_info=True)
        finally:
            try:
                from ..server import ProxyServer
                ProxyServer.get_instance()._live_stream_managers.pop(self.channel_id, None)
            except Exception:
                pass

            # Enhanced cleanup in the finally block
            self.connected = False

            # Explicitly cancel all timers
            for timer in list(self._buffer_check_timers):
                try:
                    if timer and timer.is_alive():
                        timer.cancel()
                except Exception:
                    pass

            self._buffer_check_timers.clear()

            # Make sure transcode process is terminated
            if self.transcode_process_active:
                logger.info(f"Ensuring transcode process is terminated in finally block for channel: {self.channel_id}")
                self._close_socket()

            # Close all connections
            self._close_all_connections()

            # Deliberate stops already coordinate cleanup through stop_channel;
            # do not recreate its stopping key or mark a clean shutdown as failed.
            # On failure, transition to ERROR so clients stop waiting. Ownership may have
            # expired during retries, so fall back to a state guard when no
            # owner exists — but never clobber a new owner's active stream.
            if not self.stop_requested and getattr(self.buffer, 'redis_client', None):
                try:
                    metadata_key = RedisKeys.channel_metadata(self.channel_id)
                    owner_key = RedisKeys.channel_owner(self.channel_id)
                    current_owner = self._decode_redis_value(
                        self.buffer.redis_client.get(owner_key)
                    )

                    is_owner = (
                        current_owner
                        and self.worker_id
                        and current_owner == self.worker_id
                    )
                    no_owner = current_owner is None

                    should_update = is_owner
                    if not should_update and no_owner:
                        current_state = self._decode_redis_value(
                            self.buffer.redis_client.hget(
                                metadata_key, ChannelMetadataField.STATE
                            )
                        )
                        should_update = current_state in ChannelState.PRE_ACTIVE
                        if not should_update and current_state:
                            logger.info(
                                f"Channel {self.channel_id} has no owner but "
                                f"state is {current_state} — skipping ERROR update"
                            )

                    if should_update:
                        if self.tried_stream_ids and len(self.tried_stream_ids) > 0:
                            error_message = f"All {len(self.tried_stream_ids)} stream options failed"
                        else:
                            error_message = f"Connection failed after {self.max_retries} attempts"

                        update_data = {
                            ChannelMetadataField.STATE: ChannelState.ERROR,
                            ChannelMetadataField.STATE_CHANGED_AT: str(time.time()),
                            ChannelMetadataField.ERROR_MESSAGE: error_message,
                            ChannelMetadataField.ERROR_TIME: str(time.time())
                        }
                        self.buffer.redis_client.hset(metadata_key, mapping=update_data)
                        logger.info(
                            f"Updated channel {self.channel_id} state to ERROR "
                            f"in Redis after stream failure "
                            f"(owner={'self' if is_owner else 'expired'})"
                        )

                        # Signal clients to disconnect
                        stop_key = RedisKeys.channel_stopping(self.channel_id)
                        self.buffer.redis_client.setex(stop_key, 60, "true")
                except Exception as e:
                    logger.error(f"Failed to update channel state in Redis: {e} for channel {self.channel_id}", exc_info=True)

            # Close database connection for this thread
            try:
                connection.close()
            except Exception:
                pass

            logger.info(f"Stream manager stopped for channel {self.channel_id}")

    def _establish_transcode_connection(self):
        """Establish a connection using transcoding"""
        try:
            logger.debug(f"Building transcode command for channel {self.channel_id}")

            # Check if we already have a running transcode process
            if self.transcode_process and self.transcode_process.poll() is None:
                logger.info(f"Existing transcode process found for channel {self.channel_id}, closing before establishing new connection")
                self._close_socket()

                # Wait for the process to fully terminate
                if not self._wait_for_existing_processes_to_close():
                    logger.error(f"Failed to close existing transcode process for channel {self.channel_id}")
                    return False

            # Also check for any lingering HTTP connections
            if self.current_response or self.current_session:
                logger.debug(f"Closing existing HTTP connections before establishing transcode connection for channel {self.channel_id}")
                self._close_connection()

            try:
                channel = get_stream_object(self.channel_id)

                # Use FFmpeg specifically for HLS streams
                if hasattr(self, 'force_ffmpeg') and self.force_ffmpeg:
                    from core.models import FFMPEG_PROFILE_NAME, StreamProfile
                    try:
                        stream_profile = StreamProfile.get_locked(FFMPEG_PROFILE_NAME)
                        logger.info("Using FFmpeg stream profile for unsupported proxy content (HLS/RTSP/UDP)")
                    except StreamProfile.DoesNotExist:
                        # Fall back to channel's profile if FFmpeg not found
                        stream_profile = channel.get_stream_profile()
                        logger.warning(f"FFmpeg profile not found, using channel default profile for channel: {self.channel_id}")
                else:
                    stream_profile = channel.get_stream_profile()

                # Build and start transcode command. Channel rows use override-aware
                # name/tvg_id; stream preview workers use the stream's own fields.
                if isinstance(channel, Channel):
                    profile_channel_name = channel.get_effective_name()
                    profile_tvg_id = channel.get_effective_tvg_id()
                else:
                    profile_channel_name = channel.name
                    profile_tvg_id = channel.tvg_id
                attempt_user_agent = expand_random_user_agent(self.user_agent)
                self.transcode_cmd = stream_profile.build_command(
                    self.url,
                    attempt_user_agent,
                    channel.id,
                    channel_name=profile_channel_name,
                    tvg_id=profile_tvg_id,
                )

                # Store stream command for efficient log parser routing
                self.stream_command = stream_profile.command
                # Map actual commands to parser types for direct routing
                command_to_parser = {
                    'ffmpeg': 'ffmpeg',
                    'cvlc': 'vlc',
                    'vlc': 'vlc',
                    'streamlink': 'streamlink'
                }
                self.parser_type = command_to_parser.get(self.stream_command.lower())
                if self.parser_type:
                    logger.debug(f"Using {self.parser_type} parser for log parsing (command: {self.stream_command})")
                else:
                    logger.debug(f"Unknown stream command '{self.stream_command}', will use auto-detection for log parsing")

                # For UDP streams, remove any user_agent parameters from the command
                if hasattr(self, 'stream_type') and self.stream_type == StreamType.UDP:
                    # Filter out any arguments that contain the user_agent value or related headers
                    self.transcode_cmd = [arg for arg in self.transcode_cmd if attempt_user_agent not in arg and 'user-agent' not in arg.lower() and 'user_agent' not in arg.lower()]
                    logger.debug(f"Removed user_agent parameters from UDP stream command for channel: {self.channel_id}")
            finally:
                # Release the pool slot before posix_spawn or before returning on profile errors.
                close_old_connections()

            logger.debug(f"Starting transcode process: {self.transcode_cmd} for channel: {self.channel_id}")

            import os as _os
            import shutil as _shutil
            import signal as _signal
            import time as _time

            relay_read, relay_write = _os.pipe()
            stderr_read, stderr_write = _os.pipe()
            # Parent read ends are nonblocking so fetch_chunk / stderr select+read
            # cannot freeze the gevent hub if an fd is closed and reused mid-wait.
            _os.set_blocking(relay_read, False)
            _os.set_blocking(stderr_read, False)
            self.socket = _os.fdopen(relay_read, 'rb', buffering=0)
            _stderr_read_transferred = False
            try:
                _t0 = _time.monotonic()

                # os.posix_spawn does not call pthread_atfork handlers, making
                # it safe to call directly from the hub's greenlet.  All
                # fork()-based approaches (subprocess.Popen, whether called
                # from the greenlet or a threadpool thread) hang in gevent's
                # _before_fork atfork handler indefinitely under gevent+uWSGI.
                #
                # setsid=True puts the child in its own session/process group
                # so stop can signal the whole tree (profile scripts that start
                # ffmpeg/vlc, etc.) without touching Dispatcharr's process group.
                _executable = _shutil.which(self.transcode_cmd[0]) or self.transcode_cmd[0]
                _pid = _os.posix_spawn(
                    _executable,
                    self.transcode_cmd,
                    _os.environ,
                    file_actions=[
                        (_os.POSIX_SPAWN_OPEN, 0, '/dev/null', _os.O_RDONLY, 0),
                        (_os.POSIX_SPAWN_DUP2, relay_write, 1),
                        (_os.POSIX_SPAWN_DUP2, stderr_write, 2),
                        (_os.POSIX_SPAWN_CLOSE, relay_write),
                        (_os.POSIX_SPAWN_CLOSE, stderr_write),
                    ],
                    setsid=True,
                )
                logger.debug(
                    f"posix_spawn completed in {_time.monotonic() - _t0:.3f}s "
                    f"pid={_pid} for channel {self.channel_id}"
                )

                _stderr_file = _os.fdopen(stderr_read, 'rb', buffering=0)
                _stderr_read_transferred = True

                class _SpawnedProcess:
                    """Minimal Popen-compatible wrapper for a posix_spawn'd process."""
                    stdin = None
                    stdout = None

                    def __init__(self):
                        self.pid = _pid
                        self.returncode = None
                        self.stderr = _stderr_file

                    def _reap(self, status):
                        if _os.WIFEXITED(status):
                            self.returncode = _os.WEXITSTATUS(status)
                        elif _os.WIFSIGNALED(status):
                            self.returncode = -_os.WTERMSIG(status)
                        else:
                            self.returncode = -1

                    def poll(self):
                        if self.returncode is not None:
                            return self.returncode
                        try:
                            rpid, status = _os.waitpid(self.pid, _os.WNOHANG)
                            if rpid:
                                self._reap(status)
                        except ChildProcessError:
                            self.returncode = -1
                        return self.returncode

                    def wait(self, timeout=None):
                        if self.returncode is not None:
                            return self.returncode
                        import gevent as _gevent
                        deadline = _time.monotonic() + timeout if timeout is not None else None
                        while True:
                            try:
                                rpid, status = _os.waitpid(self.pid, _os.WNOHANG)
                            except ChildProcessError:
                                self.returncode = -1
                                return self.returncode
                            if rpid:
                                self._reap(status)
                                return self.returncode
                            if deadline is not None and _time.monotonic() >= deadline:
                                raise subprocess.TimeoutExpired(self.pid, timeout)
                            _gevent.sleep(0.01)

                    def kill(self):
                        signal_process_tree(self.pid, _signal.SIGKILL)

                    def terminate(self):
                        signal_process_tree(self.pid, _signal.SIGTERM)

                self.transcode_process = _SpawnedProcess()
            except Exception:
                if not _stderr_read_transferred:
                    _os.close(stderr_read)
                raise
            finally:
                _os.close(relay_write)
                _os.close(stderr_write)

            # Reset probe state for this process, then start the stderr reader
            self._begin_probe()
            self._start_stderr_reader()

            # Set flag that transcoding process is active
            self.transcode_process_active = True

            # Every open, including a same-URL reconnect, gets its own startup clock.
            self._arm_startup_no_data_clock()
            self.connected = True

            # Set connection start time for stability tracking
            self.connection_start_time = time.time()

            # Set channel state to waiting for clients
            self._set_waiting_for_clients()

            return True
        except Exception as e:
            logger.error(f"Error establishing transcode connection for channel: {self.channel_id}: {e}", exc_info=True)
            self._close_socket()
            return False

    def _start_stderr_reader(self):
        """Start a thread to read stderr from the transcode process"""
        if self.transcode_process and self.transcode_process.stderr:
            self.stderr_reader_thread = threading.Thread(
                target=self._read_stderr,
                daemon=True  # Use daemon thread so it doesn't block program exit
            )
            self.stderr_reader_thread.start()
            logger.debug(f"Started stderr reader thread for channel {self.channel_id}")

    def _read_stderr(self):
        """Read and log ffmpeg stderr output with real-time stats parsing"""
        import os as _os
        import select as _select
        import gevent

        try:
            stderr = self.transcode_process.stderr
            if not stderr:
                return
            stderr_fd = stderr.fileno()
            buf = b""

            while self.running and self.transcode_process and self.transcode_process.stderr:
                try:
                    ready, _, _ = _select.select([stderr_fd], [], [], 1.0)
                    if not ready:
                        if not self.running or not self.transcode_process:
                            break
                        continue

                    # _close_socket closes this file object while we wait. The
                    # cached fd number may already belong to another channel's
                    # pipe, and reading it would take that channel's bytes.
                    if stderr.closed:
                        break

                    try:
                        chunk = _os.read(stderr_fd, 4096)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        break

                    # Yield to the hub after each read so fetch_chunk and other
                    # greenlets can run. Without this, the byte-at-a-time loop
                    # monopolises the event loop during ffmpeg startup output,
                    # starving the data reader and preventing the buffer from filling.
                    gevent.sleep(0)

                    buf += chunk

                    while True:
                        cr = buf.find(b'\r')
                        nl = buf.find(b'\n')
                        if cr == -1 and nl == -1:
                            if len(buf) > 1024 and b"frame=" not in buf:
                                line_text = buf.decode('utf-8', errors='ignore').strip()
                                if line_text:
                                    self._log_stderr_content(line_text)
                                buf = b""
                            break
                        if cr != -1 and (nl == -1 or cr < nl):
                            line, buf = buf[:cr], buf[cr + 1:]
                        else:
                            line, buf = buf[:nl], buf[nl + 1:]
                        line_text = line.decode('utf-8', errors='ignore').strip()
                        if not line_text:
                            continue
                        if "frame=" in line_text:
                            self._parse_ffmpeg_stats(line_text)
                        self._log_stderr_content(line_text)

                except Exception as e:
                    logger.error(f"Error reading stderr for channel {self.channel_id}: {e}")
                    break

            if buf.strip():
                try:
                    remaining_text = buf.decode('utf-8', errors='ignore').strip()
                    if remaining_text:
                        if "frame=" in remaining_text:
                            self._parse_ffmpeg_stats(remaining_text)
                        self._log_stderr_content(remaining_text)
                except Exception as e:
                    logger.debug(f"Error processing remaining stderr buffer: {e}")

        except Exception as e:
            try:
                logger.error(f"Error in stderr reader thread for channel {self.channel_id}: {e}")
            except:
                pass
        finally:
            try:
                # Skip if a newer reader owns the probe state (the old thread
                # outlived the join timeout), or it would flush the new probe.
                if threading.current_thread() is self.stderr_reader_thread:
                    self._cancel_vlc_db_flush()
                    if self.parser_type == "vlc":
                        # VLC never prints Output #, so the reader exit is the
                        # last chance to persist what the idle timer has not.
                        self._write_probe_stats()
                    elif self.ffmpeg_input_phase:
                        # FFmpeg probe ended before Output #.
                        self._flush_probe_stats()
            except Exception:
                logger.debug(
                    f"Error flushing probe stats for channel {self.channel_id}",
                    exc_info=True,
                )
            close_old_connections()

    def _begin_probe(self):
        """Reset per-process probe state. Call once for every new process.

        A stream switch or reconnect reuses this manager, so probe state must
        not carry over: a stale flushed flag would skip the next flush, and
        stale fields or Redis audio would be attributed to the new stream.
        """
        from ..services.channel_service import ChannelService

        self._cancel_vlc_db_flush()
        self._probe_generation += 1
        self._probe_db_stats = {}
        self._probe_stats_flushed = False
        # Bind the probe to the stream it started on; current_stream_id may
        # already point at a different stream when a late flush runs.
        self._probe_stream_id = self.current_stream_id
        self._vlc_audio_lang_pending = False
        ChannelService.reset_audio_streams(self.channel_id)

    def _remember_probe_fields(self, parsed_fields):
        """Fold one parsed line into the stats waiting for a DB flush."""
        if not parsed_fields:
            return
        from ..services.channel_service import ChannelService

        if "audio_streams" in parsed_fields:
            # Each audio line rewrites the summary from the current best
            # track. Drop what an earlier line left so a field the new best
            # track lacks (a language, say) does not outlive its track.
            for key in ChannelService.AUDIO_SUMMARY_FIELDS:
                self._probe_db_stats.pop(key, None)
        self._probe_db_stats.update(parsed_fields)

    def _write_probe_stats(self):
        """Write the buffered probe fields. Safe to call more than once."""
        stats = dict(self._probe_db_stats)
        stream_id = self._probe_stream_id
        if not stats or not stream_id:
            return
        from ..services.channel_service import ChannelService
        ChannelService.flush_probe_stats(stream_id, stats)

    def _flush_probe_stats(self):
        """Write this FFmpeg probe's fields to the DB at most once."""
        if self._probe_stats_flushed:
            return
        self._probe_stats_flushed = True
        self._write_probe_stats()

    def _cancel_vlc_db_flush(self):
        timer = self._vlc_db_flush_timer
        if timer is not None:
            timer.cancel()
            self._vlc_db_flush_timer = None

    def _schedule_vlc_db_flush(self):
        """Write VLC probe stats once stderr goes quiet.

        VLC has no end-of-probe marker and logs the video size only after the
        first decoded frame, which can be seconds after the PMT lines. So the
        write is repeatable: a late line schedules another one.
        """
        self._cancel_vlc_db_flush()
        generation = self._probe_generation
        timer = threading.Timer(
            self._VLC_DB_FLUSH_DELAY,
            self._flush_vlc_probe_stats,
            args=(generation,),
        )
        timer.daemon = True
        self._vlc_db_flush_timer = timer
        timer.start()

    def _flush_vlc_probe_stats(self, generation):
        """Idle-timer callback. A newer probe owns the buffer, so skip it."""
        if generation != self._probe_generation:
            return
        try:
            self._write_probe_stats()
        except Exception:
            logger.debug(
                f"Error flushing VLC probe stats for channel {self.channel_id}",
                exc_info=True,
            )
        finally:
            close_old_connections()

    def _vlc_language_accepted(self, content_lower, stream_type):
        """True when this line is the `found language` of an audio ES.

        VLC's TS demux logs an ISO-639 language for every elementary stream
        (audio, subtitle, video) on the line after that ES's PMT line
        (`* pid=N type=0x..`). Only the language that follows an audio ES
        belongs to an audio track, so each PMT line opens or closes the window.
        """
        if "found language:" in content_lower:
            accepted = self._vlc_audio_lang_pending
            self._vlc_audio_lang_pending = False
            return accepted
        if "ts demux" in content_lower and "type=" in content_lower and "pid=" in content_lower:
            self._vlc_audio_lang_pending = stream_type == "vlc_audio"
        return False

    def _log_stderr_content(self, content):
        """Log stderr content from FFmpeg with appropriate log levels"""
        try:
            content = content.strip()
            if not content:
                return

            # Convert to lowercase for easier matching
            content_lower = content.lower()
            # A new Input # starts (or restarts) the probe. Do not reopen it
            # just because a later line mentions "decoder": that word shows up
            # in output-side errors and would let output Audio lines overwrite
            # the probed codec (for example ac3 -> pcm_s16le).
            if content_lower.startswith('input #'):
                self.ffmpeg_input_phase = True
            # Track FFmpeg phases - once we see output info, we're past input phase.
            # Flush probed codec stats to DB once here instead of on every line.
            leaving_input_phase = False
            if content_lower.startswith('output #') or 'encoder' in content_lower:
                # Only Output # means the input probe is complete. Other
                # "encoder" lines just stop us from parsing output streams.
                leaving_input_phase = (
                    self.ffmpeg_input_phase and content_lower.startswith('output #')
                )
                self.ffmpeg_input_phase = False

            # Route to appropriate parser based on known command type
            from ..services.log_parsers import LogParserFactory
            from ..services.channel_service import ChannelService

            if leaving_input_phase:
                self._flush_probe_stats()

            parse_result = None
            stream_type = None

            # If we know the parser type, use direct routing for efficiency
            if self.parser_type:
                # Get the appropriate parser and check what it can parse
                parser = LogParserFactory._parsers.get(self.parser_type)
                if parser:
                    stream_type = parser.can_parse(content)
                    if stream_type == 'vlc_input_failed':
                        logger.warning(
                            f"VLC could not open input for channel {self.channel_id}: {content}"
                        )
                        self.connected = False
                        self._close_socket()
                    elif stream_type:
                        # Parser can handle this line, parse it directly
                        parsed_data = LogParserFactory.parse(stream_type, content)
                        if parsed_data:
                            parse_result = (stream_type, parsed_data)
            else:
                # Unknown command type - use auto-detection as fallback
                parse_result = LogParserFactory.auto_parse(content)
                if parse_result:
                    stream_type = parse_result[0]

            accept_language = self._vlc_language_accepted(content_lower, stream_type)
            if parse_result and "found language:" in content_lower and not accept_language:
                # A subtitle or video language. Nothing to store, and skipping
                # it avoids a pointless Redis and DB write.
                parse_result = None

            if parse_result:
                stream_type, parsed_data = parse_result
                # For FFmpeg, only parse during input phase. Probe lines update
                # Redis immediately; DB is flushed when input phase ends above.
                if stream_type in ('video', 'audio', 'input'):
                    # FFmpeg: Redis now, one DB write when the input probe
                    # ends. Lines after that are output-side and ignored.
                    if self.ffmpeg_input_phase:
                        parsed_fields = ChannelService.parse_and_store_stream_info(
                            self.channel_id,
                            content,
                            stream_type,
                            self.current_stream_id,
                            parsed_data=parsed_data,
                            persist_db=False,
                            accept_language=accept_language,
                        )
                        self._remember_probe_fields(parsed_fields)
                elif self.parser_type == 'vlc' and stream_type in ('vlc_audio', 'vlc_video'):
                    # Buffer probe lines and write once the log goes quiet.
                    parsed_fields = ChannelService.parse_and_store_stream_info(
                        self.channel_id,
                        content,
                        stream_type,
                        self.current_stream_id,
                        parsed_data=parsed_data,
                        persist_db=False,
                        accept_language=accept_language,
                    )
                    self._remember_probe_fields(parsed_fields)
                    self._schedule_vlc_db_flush()
                else:
                    # Streamlink reports a stream once, so write it now.
                    ChannelService.parse_and_store_stream_info(
                        self.channel_id,
                        content,
                        stream_type,
                        self.current_stream_id,
                        parsed_data=parsed_data,
                        persist_db=True,
                        accept_language=accept_language,
                    )

            # Determine log level based on content
            if any(keyword in content_lower for keyword in ['error', 'failed', 'cannot', 'invalid', 'corrupt']):
                logger.error(f"Stream process error for channel {self.channel_id}: {content}")
            elif any(keyword in content_lower for keyword in ['warning', 'deprecated', 'ignoring']):
                logger.warning(f"Stream process warning for channel {self.channel_id}: {content}")
            elif content.startswith('frame=') or 'fps=' in content or 'speed=' in content:
                # Stats lines - log at trace level to avoid spam
                logger.trace(f"Stream stats for channel {self.channel_id}: {content}")
            elif any(keyword in content_lower for keyword in ['input', 'output', 'stream', 'video', 'audio']):
                # Stream info - log at info level
                logger.info(f"Stream info for channel {self.channel_id}: {content}")
            else:
                # Everything else at debug level
                logger.debug(f"Stream process output for channel {self.channel_id}: {content}")

        except Exception as e:
            logger.error(f"Error logging stderr content for channel {self.channel_id}: {e}")

    # While armed, re-check recent delivery rate on this cadence. Under
    # threshold (or already buffering) poll faster so confirm/recovery can
    # clear a false slow latch before buffering_timeout.
    _INGEST_GAP_POLL_SECONDS = 1.0
    _INGEST_GAP_POLL_FAST_SECONDS = 0.25
    # Adaptive PTS sample cadence: every packet for a short join open /
    # after a gap, then ease toward the target. Unarmed catch-up uses a
    # tighter target so a long dump is still visible without scanning every
    # socket read on a continuous feed. Armed steady state is 100ms.
    _INGEST_SAMPLE_TARGET = 0.10
    _INGEST_JOIN_SAMPLE_TARGET = 0.05
    _INGEST_SAMPLE_MAX = 0.25
    _INGEST_SAMPLE_ADAPT = 0.2
    # Sample-driven evaluation is capped here. The settle timer and the gap
    # poll always evaluate, and a finished burst or timeline break forces one,
    # so decisions (which hold for 1s or more) lose nothing.
    _INGEST_EVAL_MIN_SECONDS = 0.25
    # The Current Speed badge needs no more than one Redis write per second.
    _INGEST_SPEED_PUBLISH_MIN_SECONDS = 1.0
    # While latched, re-assert the BUFFERING label this often so another
    # writer (for example a cancelled shutdown) cannot leave it stale.
    _BUFFERING_STATE_REFRESH_SECONDS = 1.0
    # Instance __init__ replaces these. Class defaults cover tests that build
    # a manager with __new__ and call _update_buffering_state directly.
    _buffering_state_written_at = 0.0
    _last_buffering_event_at = None
    _last_buffering_event_stream_id = None
    _buffering_failover_retry_at = 0
    _stable_noted_connection_start = None

    def _init_ingest_lag_state(self):
        """Create the MPEG-TS ingest lag tracker and timers."""
        self.ingest_lag = IngestLagTracker(adopt_floor=ADOPT_CUSHION_SECONDS)
        self._ingest_timer = None
        self._ingest_gap_timer = None
        self._ingest_last_sample_wall = None
        self._ingest_last_eval_wall = None
        # 0 = every packet; climbs toward _INGEST_SAMPLE_TARGET after arm.
        self._ingest_sample_interval = 0.0
        self._last_published_ingest_speed = None
        self._last_ingest_speed_publish_wall = None
        self._last_published_cushion_remaining = None
        self._evaluating_ingest = False
        self._buffering_failover_running = False

    def _ingest_sample_target(self, tracker):
        """Sample spacing once the dense join open is over."""
        if tracker.is_armed:
            return self._INGEST_SAMPLE_TARGET
        return self._INGEST_JOIN_SAMPLE_TARGET

    def _ingest_sample_due(self, tracker, wall):
        """Adaptive gate: dense at join open / after gaps, then back off.

        Successful samples ease the interval toward the join or steady-state
        target. A cluster-sized quiet always forces a sample and resets the
        interval so the next burst is fully visible again.
        """
        last = self._ingest_last_sample_wall
        if last is None:
            return True
        gap = wall - last
        if gap >= CLUSTER_GAP_SECONDS:
            return True
        if not tracker.is_armed:
            # Dense only for the opening slice so a short dump is measured.
            # Continuous catch-up then uses the join cadence, not every read.
            elapsed = tracker.join_wall_elapsed(wall)
            if elapsed is None or elapsed < JOIN_DENSE_SAMPLE_SECONDS:
                return True
        return gap >= self._ingest_sample_interval

    def _adapt_ingest_sample_interval(self, tracker, *, after_gap=False):
        """Move sample spacing toward the join or armed target, or reopen after a gap."""
        if after_gap:
            self._ingest_sample_interval = 0.0
            return
        if not tracker.is_armed:
            elapsed = tracker.join_wall_elapsed(self._ingest_last_sample_wall)
            if elapsed is None or elapsed < JOIN_DENSE_SAMPLE_SECONDS:
                self._ingest_sample_interval = 0.0
                return
        cur = self._ingest_sample_interval
        target = self._ingest_sample_target(tracker)
        alpha = self._INGEST_SAMPLE_ADAPT
        nxt = (1.0 - alpha) * cur + alpha * target
        self._ingest_sample_interval = min(self._INGEST_SAMPLE_MAX, max(0.0, nxt))

    def _on_packets_received(self, packet_data, wall=None):
        """Follow the MPEG-TS media clock for packets just formed from the socket.

        ``wall`` is stamped when that socket payload arrived, before Redis work.
        Mid-burst samples only update the open cluster; cushion burn is decided
        when a burst settles (and while idle after that). Runs on the reading
        greenlet, outside the buffer lock.
        """
        tracker = self.ingest_lag
        if tracker is None:
            return
        if wall is None:
            wall = time.time()
        if not self._ingest_sample_due(tracker, wall):
            return
        last = self._ingest_last_sample_wall
        after_gap = last is not None and (wall - last) >= CLUSTER_GAP_SECONDS
        armed_before = tracker.is_armed
        released_clock = False
        # The buffer frames packets from the first byte received. A source that
        # starts mid-packet or sends a text preamble stays off the real packet
        # boundary, where payload bytes parse as clocks that never repeat.
        skew = max(0, find_ts_sync(packet_data))
        clock_data = packet_data[skew:] if skew else packet_data
        pid = tracker.locked_pid
        media_offset = None
        if pid is None:
            media, kind, pid = sample_media_clock(clock_data)
        else:
            kind = tracker.locked_kind
            media, media_offset = last_clock_on_pid_with_offset(
                clock_data, pid, kind
            )
            # After a PTS jump the old PID may be gone. Relock onto whatever
            # clock this batch actually carries instead of sampling nothing
            # until reconnect.
            if media is None and tracker.clock_loose:
                former = pid
                alt_media, alt_kind, alt_pid = sample_media_clock_for_relock(
                    clock_data, former_pid=former
                )
                if alt_media is not None:
                    if alt_pid != former or alt_kind != kind:
                        # A different clock PID starts a new timeline.
                        tracker.reset()
                        released_clock = True
                    media, kind, pid = alt_media, alt_kind, alt_pid
                    media_offset = None
        if media is None:
            # A clockless read must not consume the sample slot, or the next
            # packet (the one that has the PTS) would be skipped.
            return
        self._ingest_last_sample_wall = wall
        finished_cluster = tracker.observe(wall, media, kind, pid)
        # Hard PTS discontinuity or PID relock after a jump disarms without
        # _reset_ingest_lag. Clear the latch and stale cushion so a healthy new
        # timeline is not stuck until buffering timeout. Clear media scores
        # before noting this sample so the new clock is not wiped with the old.
        timeline_break = released_clock or (
            armed_before and not tracker.is_armed
        )
        if timeline_break:
            if self.buffering:
                self._update_buffering_state(False)
            self._clear_published_ingest_stats()
            if self.buffer is not None:
                self.buffer.clear_media_scores()
        # Hand this sample to the chunk buffer as the clock for the chunk it
        # lands in. It is already the locked clock, and already parsed.
        if self.buffer is not None:
            if media_offset is not None:
                media_offset += skew
            self.buffer.note_media_clock(
                media,
                append_len=len(packet_data),
                offset_in_append=media_offset,
            )
        self._adapt_ingest_sample_interval(tracker, after_gap=after_gap)
        self._arm_ingest_quiet_timer()
        # Publish speed as soon as we have intervals (including join catch-up),
        # and keep the 1s poll for silence / refresh.
        has_rate = tracker.has_rate
        if has_rate or tracker.is_armed:
            self._arm_ingest_gap_timer()
        self._evaluate_after_sample(
            tracker, wall, force=finished_cluster or timeline_break
        )

    def _evaluate_after_sample(self, tracker, wall, force=False):
        """Run the decision after a sample, capped for continuous feeds.

        A continuous feed samples about ten times a second, and the decision
        holds for a second or more, so ``_INGEST_EVAL_MIN_SECONDS`` apart is
        plenty. A finished burst or a timeline break (``force``) always runs.
        """
        if not force:
            if not tracker.has_rate:
                return
            last = self._ingest_last_eval_wall
            if last is not None and (wall - last) < self._INGEST_EVAL_MIN_SECONDS:
                return
        self._ingest_last_eval_wall = wall
        self._evaluate_ingest_lag(now=wall)

    def _arm_ingest_quiet_timer(self):
        """Settle a burst when it goes quiet instead of when the next one arrives."""
        if self._ingest_timer is not None or self.stopping:
            return
        self._ingest_timer = gevent.spawn_later(CLUSTER_GAP_SECONDS, self._on_ingest_quiet)

    def _on_ingest_quiet(self):
        self._ingest_timer = None
        if self.stopping or not self.running:
            return
        tracker = self.ingest_lag
        deadline = tracker.quiet_deadline
        if deadline is None:
            if tracker.is_armed:
                self._arm_ingest_gap_timer()
            return
        now = time.time()
        if now < deadline:
            self._ingest_timer = gevent.spawn_later(deadline - now, self._on_ingest_quiet)
            return
        if tracker.settle(now):
            self._evaluate_ingest_lag()
        if tracker.is_armed:
            self._arm_ingest_gap_timer()

    def _ingest_gap_poll_delay(self, tracker, now=None):
        """Faster polls while cushion debt is rising or already buffering."""
        if self.buffering:
            return self._INGEST_GAP_POLL_FAST_SECONDS
        eval_now = time.time() if now is None else now
        debt = tracker.cushion_debt(now=eval_now)
        # Speed up once any real debt is on the board (quarter of the trip line).
        if debt >= IngestLagTracker.cushion_clear_seconds(self.cushion_trip_seconds):
            return self._INGEST_GAP_POLL_FAST_SECONDS
        return self._INGEST_GAP_POLL_SECONDS

    def _arm_ingest_gap_timer(self):
        """Poll delivery rate; speed up while under threshold / buffering."""
        if self.stopping or not self.running or self._ingest_gap_timer is not None:
            return
        tracker = self.ingest_lag
        if not tracker.is_armed and not tracker.has_rate:
            return
        delay = self._ingest_gap_poll_delay(tracker)
        self._ingest_gap_timer = gevent.spawn_later(delay, self._on_ingest_gap_poll)

    def _cancel_ingest_gap_timer(self):
        timer = self._ingest_gap_timer
        if timer is None:
            return
        try:
            timer.kill()
        except Exception:
            pass
        self._ingest_gap_timer = None

    def _on_ingest_gap_poll(self):
        self._ingest_gap_timer = None
        if self.stopping or not self.running:
            return
        tracker = self.ingest_lag
        if not tracker.is_armed and not tracker.has_rate:
            return
        now = time.time()
        tracker.project_silence(now)
        self._evaluate_ingest_lag(now=now)
        self._arm_ingest_gap_timer()

    def _persist_join_prebuffer_if_pending(self, tracker):
        """Save the join dump cushion on the stream when it is measured or adopted.

        It is the record of how far behind live the provider starts us. The
        write runs in its own greenlet so the read loop never waits on the
        database, and it is attempted once per measurement.
        """
        if not tracker.join_prebuffer_pending or tracker.prebuffer is None:
            return
        stream_id = self.current_stream_id
        if not stream_id:
            return
        seconds = round(float(tracker.prebuffer), 2)
        tracker.mark_join_prebuffer_persisted()
        gevent.spawn(self._write_join_prebuffer, stream_id, seconds)

    def _write_join_prebuffer(self, stream_id, seconds):
        try:
            from ..services.channel_service import ChannelService

            ChannelService._update_stream_stats_in_db(
                stream_id, join_prebuffer_seconds=seconds
            )
        except Exception as e:
            logger.debug(
                f"Could not persist join prebuffer for channel {self.channel_id}: {e}"
            )

    def _evaluate_ingest_lag(self, now=None):
        """Publish recent ingest speed and apply the buffering decision."""
        if self.stopping or self._evaluating_ingest:
            return
        self._evaluating_ingest = True
        try:
            tracker = self.ingest_lag
            eval_now = time.time() if now is None else now
            self._persist_join_prebuffer_if_pending(tracker)
            # Long-window delivery rate for the badge only. Trips use debt.
            speed = tracker.recent_speed(now=eval_now)
            trip = self.cushion_trip_seconds
            if speed is not None:
                # Badge reads this Redis field. Skip unchanged values, and write
                # no more than once a second: a continuous feed lands about
                # four evaluations a second and the long-window ratio drifts
                # with every one.
                rounded = round(float(speed), 3)
                last_publish = self._last_ingest_speed_publish_wall
                if rounded != self._last_published_ingest_speed and (
                    last_publish is None
                    or eval_now - last_publish >= self._INGEST_SPEED_PUBLISH_MIN_SECONDS
                ):
                    self._update_ffmpeg_stats_in_redis(speed, None, None, None)
                    self._last_published_ingest_speed = rounded
                    self._last_ingest_speed_publish_wall = eval_now

            # Quiet settle / arm already seats debt. Ensure it before publish
            # so the budget badge is not one tick late.
            if tracker.rate_ready(now=eval_now):
                tracker.ensure_debt_anchor()
            # Redis writes yield. A PTS discontinuity on the reader greenlet can
            # clear the latch and disarm during that yield, and a channel stop
            # can begin, so the decision is made only after those publishes.
            self._publish_cushion_remaining(tracker, now=eval_now)
            if self.stopping:
                return

            empty_for = None
            if self.buffering:
                recovered = tracker.is_recovered(trip, now=eval_now)
                # No debt anchor yet: cannot judge recovery, but stay latched so
                # Buffering Timeout still runs in _update_buffering_state.
                decision = True if recovered is None else not recovered
            else:
                # Unarmed after a discontinuity: do not open a new episode from
                # a poll that started on the old timeline.
                if not tracker.is_armed:
                    return
                slow = tracker.is_slow(trip, now=eval_now)
                if slow is None:
                    return
                decision = slow
                if decision:
                    empty_for = tracker.empty_for_seconds(now=eval_now)
            # Badge speed is context, not the trip cause. empty_for is how long
            # the New Client Buffer stayed empty before this latch.
            self._update_buffering_state(
                decision,
                speed=speed,
                empty_for=empty_for,
                failover_async=True,
            )
        finally:
            self._evaluating_ingest = False

    def _reset_ingest_lag(self, publish=True):
        """Forget ingest history and end a buffering episode after a switch, reconnect, or stop.

        ``publish=False`` is for stop: it only drops local state. Channel
        teardown has already deleted the Redis metadata hash, so any write
        here would recreate it as a stateless orphan.

        A same-URL PTS discontinuity does not come through here. That path
        disarms in the tracker and unlatches from ``_on_packets_received``.
        """
        tracker = self.ingest_lag
        if tracker is None:
            # Feature off: no tracker, timers, or published speed to clear, but
            # FFmpeg speed may still have latched buffering.
            self._end_buffering_episode(publish)
            return
        timer = self._ingest_timer
        if timer is not None:
            try:
                timer.kill()
            except Exception:
                pass
            self._ingest_timer = None
        self._cancel_ingest_gap_timer()
        self._ingest_last_sample_wall = None
        self._ingest_last_eval_wall = None
        self._ingest_sample_interval = 0.0
        tracker.reset()
        if self.buffer is not None:
            self.buffer.clear_media_scores()
        self._end_buffering_episode(publish)
        if publish:
            self._clear_published_ingest_stats()

    def _end_buffering_episode(self, publish):
        """Unlatch buffering so the next connection gets its own timeout."""
        if not publish:
            self.buffering = False
            self.buffering_start_time = None
        elif self.buffering:
            self._update_buffering_state(False)

    def _clear_published_ingest_stats(self):
        """Drop published ingest speed/budget so the card cannot show a prior timeline."""
        self._last_published_ingest_speed = None
        self._last_ingest_speed_publish_wall = None
        self._last_published_cushion_remaining = None
        try:
            if hasattr(self.buffer, "redis_client") and self.buffer.redis_client:
                metadata_key = RedisKeys.channel_metadata(self.channel_id)
                self.buffer.redis_client.hdel(
                    metadata_key,
                    ChannelMetadataField.FFMPEG_SPEED,
                    ChannelMetadataField.CUSHION_REMAINING,
                )
        except Exception as e:
            logger.debug(f"Could not clear ingest stats for channel {self.channel_id}: {e}")

    def _update_buffering_state(
        self,
        is_buffering,
        speed=None,
        empty_for=None,
        failover_async=False,
    ):
        """Enter, leave, or deepen buffering and optionally failover.

        Shared by the FFmpeg stats path and MPEG-TS ingest detection.
        ``failover_async`` spawns the next-stream attempt so the reader
        greenlet is not blocked on URL switch work. ``empty_for`` is seconds
        the New Client Buffer stayed empty before an advanced stream analysis trip.
        """
        switched_after_buffering_timeout = False
        was_buffering = self.buffering
        if is_buffering:
            if self.buffering:
                now = time.time()
                if self.buffering_start_time is None:
                    self.buffering_start_time = now
                else:
                    buffering_duration = now - self.buffering_start_time
                    if (
                        buffering_duration > self.buffering_timeout
                        and now >= getattr(self, "_buffering_failover_retry_at", 0)
                        # A switch underway is already replacing this stream.
                        and not self.url_switching
                    ):
                        if failover_async and self._buffering_failover_running:
                            # An attempt is already in flight. Do not log or
                            # spawn again until it finishes and sets the retry.
                            switched_after_buffering_timeout = True
                        else:
                            logger.error(
                                f"Buffering timeout reached for channel {self.channel_id} "
                                f"after {buffering_duration:.1f} seconds"
                            )
                            failed_stream_id = self.current_stream_id
                            previous_stream = {}
                            self._note_stable_before_buffering()
                            if failover_async:
                                # Ingest detection evaluates several times a second.
                                # Hold the retry gate for this attempt so later
                                # evaluations do not log or spawn until it ends.
                                self._buffering_failover_running = True
                                self._buffering_failover_retry_at = (
                                    now + self.buffering_timeout
                                )
                                gevent.spawn(
                                    self._buffering_timeout_failover,
                                    buffering_duration,
                                    failed_stream_id,
                                    previous_stream,
                                )
                                switched_after_buffering_timeout = True
                            else:
                                switched_after_buffering_timeout = (
                                    self._attempt_buffering_failover(
                                        buffering_duration,
                                        failed_stream_id,
                                        previous_stream,
                                    )
                                )
            else:
                self.buffering = True
                now = time.time()
                self.buffering_start_time = now
                since_last = None
                if (
                    self._last_buffering_event_at is not None
                    and self._last_buffering_event_stream_id
                    == self.current_stream_id
                ):
                    since_last = round(now - self._last_buffering_event_at, 1)
                empty_for_rounded = (
                    None if empty_for is None else round(float(empty_for), 2)
                )
                speed_rounded = None if speed is None else round(float(speed), 3)
                logger.warning(
                    f"Buffering started for channel {self.channel_id}"
                    + (f" - speed: {speed_rounded:.3f}x" if speed_rounded is not None else "")
                    + (
                        f" - empty for {empty_for_rounded:.2f}s"
                        if empty_for_rounded is not None
                        else ""
                    )
                )
                try:
                    log_system_event(
                        "channel_buffering",
                        channel_id=self.channel_id,
                        channel_name=self.channel_name,
                        **_present(
                            stream_id=self.current_stream_id,
                            speed=speed_rounded,
                            empty_for=empty_for_rounded,
                            since_last_buffering=since_last,
                        ),
                    )
                except Exception as e:
                    logger.error(f"Could not log buffering event: {e}")
                self._last_buffering_event_at = now
                self._last_buffering_event_stream_id = self.current_stream_id

            # Re-check the latch: logging the event can yield, and a
            # discontinuity may have cleared it before this write.
            if not switched_after_buffering_timeout and self.buffering:
                if not was_buffering:
                    if self.advanced_stream_analysis:
                        logger.debug(
                            f"Ingest cushion empty on channel {self.channel_id}"
                            " - buffering detected"
                        )
                    else:
                        logger.debug(
                            f"FFmpeg speed on channel {self.channel_id} is below "
                            f"{self.buffering_speed}"
                            + (f" ({speed:.2f}x)" if speed is not None else "")
                            + " - buffering detected"
                        )
                # Written on the first trip and then refreshed about once a
                # second, not on every call (ingest evaluates several times a
                # second).
                now = time.time()
                if (
                    not was_buffering
                    or now - self._buffering_state_written_at
                    >= self._BUFFERING_STATE_REFRESH_SECONDS
                ):
                    self._write_channel_state(ChannelState.BUFFERING)
                    self._buffering_state_written_at = now
        else:
            if self.buffering:
                logger.info(
                    f"Buffering ended for channel {self.channel_id}"
                    + (f" - speed: {speed:.2f}x" if speed is not None else "")
                )
                self.buffering = False
                self.buffering_start_time = None
                self.buffering_timeout_error_stream_id = self._NO_BUFFERING_TIMEOUT_ERROR
                self._write_channel_state(ChannelState.ACTIVE)

    def _write_channel_state(self, state):
        """Write the channel state to Redis unless the channel is being stopped.

        ``stop_channel`` deletes the metadata hash before it stops this
        manager. A late write would recreate the hash as a stateless orphan
        that still reads as a running channel, or overwrite STOPPING.
        """
        if self.stopping:
            return
        redis_client = getattr(self.buffer, "redis_client", None)
        if not redis_client:
            return
        redis_client.hset(
            RedisKeys.channel_metadata(self.channel_id),
            ChannelMetadataField.STATE,
            state,
        )

    def _after_buffering_failover(self, buffering_duration, failed_stream_id, previous_stream):
        logger.info(
            f"Switched to next stream for channel {self.channel_id} after buffering timeout"
        )
        self.buffering = False
        self.buffering_start_time = None
        self.buffering_timeout_error_stream_id = self._NO_BUFFERING_TIMEOUT_ERROR
        # update_url (inside _try_next_stream) already reset the ingest tracker
        # for the new stream. A second reset here could wipe a join measurement
        # the new connection has already started.
        self._write_channel_state(ChannelState.ACTIVE)
        try:
            log_system_event(
                "channel_failover",
                channel_id=self.channel_id,
                channel_name=self.channel_name,
                reason="buffering_timeout",
                duration=buffering_duration,
                **_present(
                    previous_stream_id=failed_stream_id,
                    previous_stream_name=previous_stream.get("stream_name"),
                    previous_provider_name=previous_stream.get("provider_name"),
                    stream_id=self.current_stream_id,
                ),
            )
        except Exception as e:
            logger.error(f"Could not log failover event: {e}")

    def _buffering_timeout_no_stream(self, failed_stream_id):
        logger.error(
            f"Failed to switch to next stream for channel {self.channel_id} after buffering timeout"
        )
        # Space the next attempt one Buffering Timeout away. Leave
        # buffering_start_time alone: it is the true onset used for stall
        # duration and the stability check.
        self._buffering_failover_retry_at = time.time() + self.buffering_timeout
        if self.buffering_timeout_error_stream_id != failed_stream_id:
            try:
                log_system_event(
                    "channel_error",
                    channel_id=self.channel_id,
                    channel_name=self.channel_name,
                    error_type="buffering_timeout",
                    **_present(stream_id=failed_stream_id),
                )
            except Exception as e:
                logger.error(f"Could not log buffering timeout error event: {e}")
            self.buffering_timeout_error_stream_id = failed_stream_id

    def _attempt_buffering_failover(self, buffering_duration, failed_stream_id, previous_stream):
        """Fail over from a stream that buffered too long.

        Returns False only when no other stream could be switched to.
        """
        switched = self._try_next_stream(
            reason="buffering_timeout", previous_stream_info=previous_stream
        )
        if self.stopping or previous_stream.get("superseded"):
            # No failover to report. A switch that replaced the stalled stream
            # ended its episode, so any buffering now belongs to the new one.
            return True
        if switched:
            self._after_buffering_failover(
                buffering_duration, failed_stream_id, previous_stream
            )
        else:
            self._buffering_timeout_no_stream(failed_stream_id)
            return False
        return True

    def _buffering_timeout_failover(self, buffering_duration, failed_stream_id, previous_stream):
        try:
            self._attempt_buffering_failover(
                buffering_duration, failed_stream_id, previous_stream
            )
        finally:
            self._buffering_failover_running = False

    def _parse_ffmpeg_stats(self, stats_line):
        """Parse FFmpeg stats line and extract speed, fps, and bitrate"""
        try:
            # Example FFmpeg stats line:
            # frame= 1234 fps= 30 q=28.0 size=    2048kB time=00:00:41.33 bitrate= 406.1kbits/s speed=1.02x

            # Extract speed (e.g., "speed=1.02x")
            speed_match = re.search(r'speed=\s*([0-9.]+)x?', stats_line)
            ffmpeg_speed = float(speed_match.group(1)) if speed_match else None

            # Extract fps (e.g., "fps= 30")
            fps_match = re.search(r'fps=\s*([0-9.]+)', stats_line)
            ffmpeg_fps = float(fps_match.group(1)) if fps_match else None

            # Extract bitrate (e.g., "bitrate= 406.1kbits/s")
            bitrate_match = re.search(r'bitrate=\s*([0-9.]+(?:\.[0-9]+)?)\s*([kmg]?)bits/s', stats_line, re.IGNORECASE)
            ffmpeg_output_bitrate = None
            if bitrate_match:
                bitrate_value = float(bitrate_match.group(1))
                unit = bitrate_match.group(2).lower()
                # Convert to kbps
                if unit == 'm':
                    bitrate_value *= 1000
                elif unit == 'g':
                    bitrate_value *= 1000000
                # If no unit or 'k', it's already in kbps
                ffmpeg_output_bitrate = bitrate_value

            # Calculate actual FPS
            actual_fps = None
            if ffmpeg_fps is not None and ffmpeg_speed is not None and ffmpeg_speed > 0:
                actual_fps = ffmpeg_fps / ffmpeg_speed
            # Advanced stream analysis owns buffering. Otherwise FFmpeg
            # speed= is still the signal, and its value is published.
            publish_speed = None if self.advanced_stream_analysis else ffmpeg_speed
            if any(x is not None for x in [publish_speed, ffmpeg_fps, actual_fps, ffmpeg_output_bitrate]):
                self._update_ffmpeg_stats_in_redis(
                    publish_speed, ffmpeg_fps, actual_fps, ffmpeg_output_bitrate
                )

                # Update local EMA and periodically flush to database
                if ffmpeg_output_bitrate is not None and self.current_stream_id:
                    if self._bitrate_warmup_samples > 0:
                        # Discard early samples from the EMA
                        self._bitrate_warmup_samples -= 1
                    else:
                        if self._smoothed_output_bitrate is None:
                            self._smoothed_output_bitrate = ffmpeg_output_bitrate
                        else:
                            self._smoothed_output_bitrate = 0.9 * self._smoothed_output_bitrate + 0.1 * ffmpeg_output_bitrate

                        now = time.time()
                        if now - self._last_bitrate_db_save_time >= self._bitrate_db_save_interval:
                            from ..services.channel_service import ChannelService
                            ChannelService._update_stream_stats_in_db(
                                self.current_stream_id,
                                ffmpeg_output_bitrate=round(self._smoothed_output_bitrate, 1)
                            )
                            self._last_bitrate_db_save_time = now

            # Fix the f-string formatting
            actual_fps_str = f"{actual_fps:.1f}" if actual_fps is not None else "N/A"
            ffmpeg_output_bitrate_str = f"{ffmpeg_output_bitrate:.1f}" if ffmpeg_output_bitrate is not None else "N/A"
            logger.debug(f"FFmpeg stats for channel {self.channel_id}: - Speed: {ffmpeg_speed}x, FFmpeg FPS: {ffmpeg_fps}, "
                        f"Actual FPS: {actual_fps_str}, "
                        f"Output Bitrate: {ffmpeg_output_bitrate_str} kbps")
            # Advanced stream analysis owns buffering. Otherwise FFmpeg
            # speed= is still the signal (including buffering-timeout failover,
            # stable-connection reset, and one-timeout retry spacing).
            if not self.advanced_stream_analysis:
                if ffmpeg_speed is not None and ffmpeg_speed < self.buffering_speed:
                    self._update_buffering_state(
                        True, speed=ffmpeg_speed, failover_async=False
                    )
                elif ffmpeg_speed is not None and ffmpeg_speed >= self.buffering_speed:
                    self._update_buffering_state(
                        False, speed=ffmpeg_speed, failover_async=False
                    )

        except Exception as e:
            logger.debug(f"Error parsing FFmpeg stats: {e}")

    def _publish_cushion_remaining(self, tracker, now=None):
        """Publish New Client Buffer runway left for the live card budget badge."""
        if self.stopping or not tracker.has_debt_anchor:
            return
        behind = float(self.new_client_behind_seconds or 0)
        if behind <= 0:
            # behind=0 starts at live; show a 1s synthetic budget around the floor trip.
            behind = IngestLagTracker.cushion_trip_seconds(0) * 2
        debt = float(tracker.cushion_debt(now=now))
        remaining = max(0.0, behind - debt)
        rounded = round(remaining, 1)
        if rounded == self._last_published_cushion_remaining:
            return
        redis_client = getattr(self.buffer, "redis_client", None)
        if not redis_client:
            self._last_published_cushion_remaining = rounded
            return
        try:
            metadata_key = RedisKeys.channel_metadata(self.channel_id)
            redis_client.hset(
                metadata_key,
                ChannelMetadataField.CUSHION_REMAINING,
                str(rounded),
            )
            self._last_published_cushion_remaining = rounded
        except Exception as e:
            logger.debug(
                f"Could not publish cushion remaining for channel {self.channel_id}: {e}"
            )

    def _update_ffmpeg_stats_in_redis(self, speed, fps, actual_fps, output_bitrate):
        """Update FFmpeg / ingest performance stats in Redis metadata."""
        try:
            if hasattr(self.buffer, 'redis_client') and self.buffer.redis_client:
                metadata_key = RedisKeys.channel_metadata(self.channel_id)
                update_data = {
                    ChannelMetadataField.FFMPEG_STATS_UPDATED: str(time.time())
                }

                if speed is not None:
                    update_data[ChannelMetadataField.FFMPEG_SPEED] = str(round(speed, 3))

                if fps is not None:
                    update_data[ChannelMetadataField.FFMPEG_FPS] = str(round(fps, 1))

                if actual_fps is not None:
                    update_data[ChannelMetadataField.ACTUAL_FPS] = str(round(actual_fps, 1))

                if output_bitrate is not None:
                    update_data[ChannelMetadataField.FFMPEG_OUTPUT_BITRATE] = str(round(output_bitrate, 1))

                self.buffer.redis_client.hset(metadata_key, mapping=update_data)

        except Exception as e:
            logger.error(f"Error updating FFmpeg stats in Redis: {e}")


    def _establish_http_connection(self):
        """Establish HTTP connection using thread-based reader (same as transcode path)"""
        try:
            logger.debug(f"Using HTTP streamer thread to connect to stream: {self.url}")

            # Check if we already have active HTTP connections
            if self.current_response or self.current_session:
                logger.info(f"Existing HTTP connection found for channel {self.channel_id}, closing before establishing new connection")
                self._close_connection()

                # Wait for connections to fully close
                if not self._wait_for_existing_processes_to_close():
                    logger.error(f"Failed to close existing HTTP connections for channel {self.channel_id}")
                    return False

            # Also check for any lingering transcode processes
            if self.transcode_process and self.transcode_process.poll() is None:
                logger.debug(f"Closing existing transcode process before establishing HTTP connection for channel {self.channel_id}")
                self._close_socket()

            # Use HTTPStreamReader to fetch stream and pipe to a readable file descriptor
            # This allows us to use the same fetch_chunk() path as transcode
            from .http_streamer import HTTPStreamReader

            # Create and start the HTTP stream reader
            self.http_reader = HTTPStreamReader(
                url=self.url,
                user_agent=expand_random_user_agent(self.user_agent),
                chunk_size=self.chunk_size
            )

            # Start the reader thread and get the read end of the pipe
            pipe_fd = self.http_reader.start()

            # Wrap the file descriptor in a file object (same as transcode stdout)
            import os
            self.socket = os.fdopen(pipe_fd, 'rb', buffering=0)
            self._arm_startup_no_data_clock()
            self.connected = True
            self.healthy = True

            logger.info(f"Successfully started HTTP streamer thread for channel {self.channel_id}")

            # Store connection start time for stability tracking
            self.connection_start_time = time.time()

            # Set channel state to waiting for clients
            self._set_waiting_for_clients()

            return True

        except Exception as e:
            logger.error(f"Error establishing HTTP connection for channel {self.channel_id}: {e}", exc_info=True)
            self._close_socket()
            return False

    def _update_bytes_processed(self, chunk_size):
        """Update the total bytes processed in Redis metadata"""
        if not self._upstream_may_continue():
            return

        try:
            # Update local counter
            self.bytes_processed += chunk_size

            # Only update Redis periodically to reduce overhead
            now = time.time()
            if now - self.last_bytes_update >= self.bytes_update_interval:
                if hasattr(self.buffer, 'redis_client') and self.buffer.redis_client:
                    # Update channel metadata with total bytes
                    metadata_key = RedisKeys.channel_metadata(self.channel_id)

                    # Use hincrby to atomically increment the total_bytes field
                    self.buffer.redis_client.hincrby(metadata_key, ChannelMetadataField.TOTAL_BYTES, self.bytes_processed)

                    # Reset local counter after updating Redis
                    self.bytes_processed = 0
                    self.last_bytes_update = now

                    logger.debug(f"Updated {ChannelMetadataField.TOTAL_BYTES} in Redis for channel {self.channel_id}")
        except Exception as e:
            logger.error(f"Error updating bytes processed: {e}")

    def _process_stream_data(self):
        """Process stream data until disconnect or error - unified path for both transcode and HTTP"""
        try:
            # Both transcode and HTTP now use the same subprocess/socket approach
            # This gives us perfect control: check flags between chunks, timeout just returns False
            while (self.running and self.connected and not self.stop_requested
                   and not self.needs_stream_switch and not self.needs_reconnect):
                if self.fetch_chunk():
                    self.last_data_time = time.time()
                    if self._connection_is_awaiting_data():
                        self._connection_awaiting_data = False
                        self._startup_failover_exhausted = False
                else:
                    # fetch_chunk() returned False - could be timeout, no data, or error
                    if not self.running:
                        break
                    # Brief sleep before retry to avoid tight loop
                    gevent.sleep(0.1)
        except Exception as e:
            logger.error(f"Error processing stream data for channel {self.channel_id}: {e}", exc_info=True)

        # If we exit the loop, connection is closed or failed
        self.connected = False

    def _close_all_connections(self):
        """Close all connection resources"""
        if self.socket or self.transcode_process:
            try:
                self._close_socket()
            except Exception as e:
                logger.debug(f"Error closing socket for channel {self.channel_id}: {e}")

        if self.current_response:
            try:
                self.current_response.close()
            except Exception as e:
                logger.debug(f"Error closing response for channel {self.channel_id}: {e}")

        if self.current_session:
            try:
                self.current_session.close()
            except Exception as e:
                logger.debug(f"Error closing session for channel {self.channel_id}: {e}")

        # Clear references
        self.socket = None
        self.current_response = None
        self.current_session = None
        self.transcode_process = None

    def stop(self):
        """Stop the stream manager and cancel all timers"""
        logger.info(f"Stopping stream manager for channel {self.channel_id}")

        self.stopping = True
        self._invalidate_ownership_cache()
        if self.buffer is not None:
            self.buffer.stopping = True
        # Local state only: stop_channel has already deleted the Redis metadata.
        self._reset_ingest_lag(publish=False)
        from ..init_buffer import clear_depth_error_log

        clear_depth_error_log(self.channel_id)

        # Cancel all buffer check timers
        for timer in list(self._buffer_check_timers):
            try:
                if timer and timer.is_alive():
                    timer.cancel()
            except Exception as e:
                logger.error(f"Error canceling buffer check timer for channel {self.channel_id}: {e}")

        self._buffer_check_timers.clear()

        # Set the flag first
        self.stop_requested = True

        # Close any active response connection
        if hasattr(self, 'current_response') and self.current_response:  # CORRECT NAME
            try:
                self.current_response.close()  # CORRECT NAME
            except Exception:
                pass

        # Also close the session
        if hasattr(self, 'current_session') and self.current_session:
            try:
                self.current_session.close()
            except Exception:
                pass

        # Explicitly close socket/transcode resources
        self._close_socket()

        # Set running to false to ensure thread exits
        self.running = False

        # Flush the final bitrate to DB on stop only if warmup completed and we have
        # a meaningful EMA. Short previews / channel hops that die during warmup do NOT
        # write anything, preserving any previously correct value in the database.
        if self._smoothed_output_bitrate is not None and self.current_stream_id:
            final_bitrate = self._smoothed_output_bitrate
            try:
                from ..services.channel_service import ChannelService
                ChannelService._update_stream_stats_in_db(
                    self.current_stream_id,
                    ffmpeg_output_bitrate=round(final_bitrate, 1)
                )
            except Exception as e:
                logger.debug(f"Error flushing final bitrate to DB for channel {self.channel_id}: {e}")

    @contextmanager
    def claim_switch(self):
        """Yield True while holding the switch lock, or False if a switch is running."""
        claimed = self._switch_lock.acquire(blocking=False)
        try:
            yield claimed
        finally:
            if claimed:
                self._switch_lock.release()

    @_holds_switch_lock
    def update_url(self, new_url, stream_id=None, m3u_profile_id=None, reason=None,
                   previous_stream_name=None, previous_provider_name=None, channel=None):
        """Update stream URL and reconnect with proper cleanup for both HTTP and transcode sessions.

        reason (buffering_timeout, max_retries_exceeded, health_monitor or manual;
        recorded as unknown when omitted) is stored on the stream_switch system
        event. previous_stream_name and
        previous_provider_name describe the stream being left; failover passes
        them from the alternate-stream lookup, while manual switches fall back
        to the stream_name still held in the channel metadata hash.

        Returns False without touching the running connection when the new
        profile's connection slot cannot be taken. switch_refused is then True
        if the profile had no free connection. Read it before releasing a
        claim_switch(), or a later switch may reset it. Also returns False,
        after closing the current connection, when the channel stops during
        the switch.
        """
        self.switch_refused = False
        if new_url == self.url:
            logger.info(f"URL unchanged: {new_url}")
            return False

        if previous_stream_name is None and hasattr(self.buffer, 'redis_client') and self.buffer.redis_client:
            try:
                previous_stream_name = self._decode_redis_value(
                    self.buffer.redis_client.hget(
                        RedisKeys.channel_metadata(self.channel_id),
                        ChannelMetadataField.STREAM_NAME,
                    )
                )
            except Exception:
                previous_stream_name = None

        logger.info(f"Switching stream URL from {self.url} to {new_url} for channel {self.channel_id}")

        from django.db import connection

        # Take the new profile's slot before closing anything, so a refused
        # switch leaves the current stream playing.
        if stream_id and m3u_profile_id:
            try:
                if channel is None:
                    channel = Channel.objects.get(uuid=self.channel_id)
                if not channel.update_stream_profile(m3u_profile_id, stream_id=stream_id):
                    self.switch_refused = True
                    return False

            except Exception as e:
                logger.error(f"Error updating stream profile for channel {self.channel_id}: {e}")
                return False

            finally:
                # Always close database connection after profile update
                try:
                    connection.close()
                except Exception:
                    pass

        # CRITICAL: Set a flag to prevent immediate reconnection with old URL
        self.url_switching = True
        self.url_switch_start_time = time.time()

        try:
            # Check which type of connection we're using and close it properly
            if self.transcode or self.socket:
                logger.debug(f"Closing transcode process before URL change for channel {self.channel_id}")
                self._close_socket()
            else:
                logger.debug(f"Closing HTTP connection before URL change for channel {self.channel_id}")
                self._close_connection()

            # A stop does not wait for switches. Going on would write buffer keys
            # back after its cleanup and log a switch for a stopped channel.
            if self.stopping:
                return False

            # Update URL and reset connection state
            old_url = self.url
            self.url = new_url
            self.connected = False
            # A new URL is a new place to try, so the short startup clock applies again.
            self._startup_failover_exhausted = False

            # Reset bitrate EMA on every URL change so stale data never carries over
            self._smoothed_output_bitrate = None
            self._last_bitrate_db_save_time = 0
            self._bitrate_warmup_samples = 10

            # Update stream ID if provided
            previous_stream_id = self.current_stream_id
            if stream_id:
                self.current_stream_id = stream_id
                # Add stream ID to tried streams for proper tracking
                self.tried_stream_ids.add(stream_id)
                logger.info(
                    f"Updated stream ID from {previous_stream_id} to {stream_id} "
                    f"for channel {self.channel_id}"
                )
                # New stream gets its own buffering_timeout channel_error chance
                if stream_id != previous_stream_id:
                    self.buffering_timeout_error_stream_id = self._NO_BUFFERING_TIMEOUT_ERROR

            # Reset retry counter to allow immediate reconnect
            self._clear_connection_failure_history()

            # Flush the last old-source packets to Redis, record the discontinuity
            # sidecar index, and arm in-band discontinuity_indicator stamping on
            # the first packet of each PID from the new source (ISO 13818-1 /
            # FFmpeg initial_discontinuity). Replaces a bare local reset that
            # discarded complete packets still sitting in the write buffer.
            try:
                self.buffer.mark_discontinuity()
            except Exception as e:
                logger.warning(f"Failed to mark buffer discontinuity: {e}")
                try:
                    self.buffer.reset_buffer_position()
                except Exception as e2:
                    logger.warning(f"Failed to reset buffer position: {e2}")
            self._reset_ingest_lag()

            # The writes above yield, so a stop may have started since.
            if self.stopping:
                return False

            # Log stream switch event
            try:
                log_system_event(
                    'stream_switch',
                    channel_id=self.channel_id,
                    channel_name=self.channel_name,
                    reason=reason or "unknown",
                    **_present(
                        previous_stream_id=previous_stream_id,
                        previous_stream_name=previous_stream_name,
                        previous_provider_name=previous_provider_name,
                        stream_id=stream_id,
                        new_url=new_url[:100] if new_url else None,
                    ),
                )
            except Exception as e:
                logger.error(f"Could not log stream switch event: {e}")

            return True
        except Exception as e:
            logger.error(f"Error during URL update for channel {self.channel_id}: {e}", exc_info=True)
            return False
        finally:
            # Always reset the URL switching flag when done, whether successful or not
            self.url_switching = False
            logger.info(f"Stream switch completed for channel {self.channel_id}")

    def should_retry(self) -> bool:
        """Check if connection retry is allowed"""
        return self.retry_count < self.max_retries

    def _connection_is_awaiting_data(self):
        return getattr(self, '_connection_awaiting_data', True)

    def _startup_switch_enabled(self):
        """True while this connection is silent and another stream may still be tried.

        Once a startup switch finds nowhere to go, the short startup clock is
        off until a new URL is selected or this URL sends data.
        """
        return (
            self._connection_is_awaiting_data()
            and not getattr(self, '_startup_failover_exhausted', False)
        )

    def _arm_startup_no_data_clock(self):
        """Start the per-connection no-data clock.

        Used for a new URL and for a same-URL reconnect. A reconnect that
        stays silent switches at stream_startup_timeout instead of waiting
        out the health-action cooldown.
        """
        self.last_data_time = time.time()
        self._connection_awaiting_data = True
        self.healthy = True
        self.needs_stream_switch = False
        self._init_buffer_promoted = False
        self._clear_init_min_buffer_clock()

    def _clear_init_min_buffer_clock(self):
        """Drop the shared advanced stream analysis init max-wait anchor for this channel."""
        channel_id = getattr(self, "channel_id", None)
        redis_client = getattr(getattr(self, "buffer", None), "redis_client", None)
        if not channel_id or not redis_client:
            return
        try:
            redis_client.hdel(
                RedisKeys.channel_metadata(channel_id),
                ChannelMetadataField.INIT_MIN_BUFFER_REACHED_AT,
            )
        except Exception as e:
            logger.debug(
                f"Could not clear init buffer clock for channel {channel_id}: {e}"
            )

    def _startup_no_data_switch_due(self, now=None):
        """True when this connection has sent nothing past stream_startup_timeout."""
        if not self.connected or self.url_switching or not self._startup_switch_enabled():
            return False
        now = time.time() if now is None else now
        return (now - self.last_data_time) > ConfigHelper.stream_startup_timeout()

    def _request_startup_stream_switch(self, now=None):
        """Ask the main loop to try the next stream. One request per attempt."""
        if self.needs_stream_switch or self.url_switching or not self.running:
            return False
        now = time.time() if now is None else now
        timeout = ConfigHelper.stream_startup_timeout()
        silent_for = now - self.last_data_time
        if self.healthy:
            logger.warning(
                f"Stream unhealthy for channel {self.channel_id} - no data for "
                f"{silent_for:.1f}s (stream startup timeout {timeout}s)"
            )
            self.healthy = False
        logger.info(
            f"Requesting stream switch for channel {self.channel_id} "
            f"after {silent_for:.1f}s with no startup data"
        )
        self.needs_stream_switch = True
        self.last_health_action_time = now
        return True

    def _health_inactivity_threshold(self):
        """How long without data before marking the stream unhealthy.

        A connection that has not sent data yet uses stream_startup_timeout and
        requests a switch as soon as that elapses. After this connection has
        sent data, connection_timeout applies and the multi-check debounce
        still gates recovery. If no other stream is left to try, an empty
        channel buffer waits the full channel_init_grace_period instead.
        """
        if not self.connected:
            return ConfigHelper.connection_timeout()
        if self._startup_switch_enabled():
            return ConfigHelper.stream_startup_timeout()
        if self._connection_is_awaiting_data() and getattr(self.buffer, 'index', 0) == 0:
            return ConfigHelper.channel_init_grace_period()
        return ConfigHelper.connection_timeout()

    def _health_poll_interval(self, now):
        """Wake at the startup deadline instead of waiting out a full health tick."""
        if (
            self.connected
            and self._startup_switch_enabled()
            and not self.needs_stream_switch
            and not self.url_switching
        ):
            remaining = (self.last_data_time + ConfigHelper.stream_startup_timeout()) - now
            if remaining > 0:
                return min(self.health_check_interval, remaining)
            return 0.05
        return self.health_check_interval

    def _monitor_health(self):
        """Monitor stream health and set flags for the main loop to handle recovery"""
        consecutive_unhealthy_checks = 0
        max_unhealthy_checks = 3
        action_cooldown = 30  # Prevent rapid recovery attempts

        while self.running:
            try:
                now = time.time()
                inactivity_duration = now - self.last_data_time
                awaiting_startup = self.connected and self._startup_switch_enabled()
                timeout_threshold = self._health_inactivity_threshold()

                # No bytes yet: switch at stream_startup_timeout. Do not wait
                # for the mid-stream 3-check debounce.
                if awaiting_startup and inactivity_duration > timeout_threshold:
                    self._request_startup_stream_switch(now)
                    consecutive_unhealthy_checks = 0
                elif inactivity_duration > timeout_threshold and self.connected:
                    if self.healthy:
                        logger.warning(f"Stream unhealthy for channel {self.channel_id} - no data for {inactivity_duration:.1f}s")
                        self.healthy = False

                    consecutive_unhealthy_checks += 1

                    # Only set flags if enough time has passed since last action
                    if (consecutive_unhealthy_checks >= max_unhealthy_checks and
                        now - self.last_health_action_time > action_cooldown):

                        # Calculate stability to decide on action type
                        connection_start_time = getattr(self, 'connection_start_time', 0)
                        stable_time = self.last_data_time - connection_start_time if connection_start_time > 0 else 0

                        if stable_time >= 30:  # Stream was stable, try reconnect first
                            if not self.needs_reconnect:
                                logger.info(f"Setting reconnect flag for stable stream (stable for {stable_time:.1f}s) for channel {self.channel_id}")
                                self.needs_reconnect = True
                                self.last_health_action_time = now
                        else:
                            # Stream wasn't stable, suggest stream switch
                            if not self.needs_stream_switch:
                                logger.info(f"Setting stream switch flag for unstable stream (stable for {stable_time:.1f}s) for channel {self.channel_id}")
                                self.needs_stream_switch = True
                                self.last_health_action_time = now

                        consecutive_unhealthy_checks = 0 # Reset after setting flag

                elif self.connected and not self.healthy:
                    # Auto-recover health when data resumes
                    logger.info(f"Stream health restored for channel {self.channel_id} - data resumed after {inactivity_duration:.1f}s")
                    self.healthy = True
                    consecutive_unhealthy_checks = 0
                    # Clear recovery flags when healthy again
                    self.needs_reconnect = False
                    self.needs_stream_switch = False

                if self.healthy:
                    consecutive_unhealthy_checks = 0

            except Exception as e:
                logger.error(f"Error in health monitor: {e}")

            gevent.sleep(self._health_poll_interval(time.time()))

    def _attempt_reconnect(self):
        """Attempt to reconnect to the current stream"""
        try:
            logger.info(f"Attempting reconnect to current stream for channel {self.channel_id}")

            # Don't try to reconnect if we're already switching URLs
            if self.url_switching:
                logger.info(f"URL switching already in progress, skipping reconnect for channel {self.channel_id}")
                return False

            # Set a flag to prevent concurrent operations
            if hasattr(self, 'reconnecting') and self.reconnecting:
                logger.info(f"Reconnect already in progress, skipping for channel {self.channel_id}")
                return False

            self.reconnecting = True

            try:
                # Close existing connection and wait for it to fully terminate
                if self.transcode or self.socket:
                    logger.debug(f"Closing transcode process before reconnect for channel {self.channel_id}")
                    self._close_socket()
                else:
                    logger.debug(f"Closing HTTP connection before reconnect for channel {self.channel_id}")
                    self._close_connection()

                # Wait for all processes to fully close before attempting reconnect
                if not self._wait_for_existing_processes_to_close():
                    logger.warning(f"Some processes may still be running during reconnect for channel {self.channel_id}")

                self.connected = False
                # Same-URL reconnect is a new bitstream arrival. Drop the old
                # PID lock and cushion so the next burst is measured cleanly.
                self._reset_ingest_lag()

                # Attempt to establish a new connection using the same URL
                connection_result = False
                if self.transcode:
                    connection_result = self._establish_transcode_connection()
                else:
                    connection_result = self._establish_http_connection()

                if connection_result:
                    self.connection_start_time = time.time()
                    logger.info(f"Reconnect successful for channel {self.channel_id}")

                    # Log reconnection event
                    try:
                        log_system_event(
                            'channel_reconnect',
                            channel_id=self.channel_id,
                            channel_name=self.channel_name,
                            reason='health_monitor',
                            **_present(stream_id=self.current_stream_id),
                        )
                    except Exception as e:
                        logger.error(f"Could not log reconnection event: {e}")

                    return True
                else:
                    logger.warning(f"Reconnect failed for channel {self.channel_id}")
                    return False

            finally:
                self.reconnecting = False

        except Exception as e:
            logger.error(f"Error in reconnect attempt for channel {self.channel_id}: {e}", exc_info=True)
            self.reconnecting = False
            return False

    def reset_failover_rotation_state(self):
        """Clear tried-stream / wrap bookkeeping after a manual stream change."""
        self.tried_stream_ids = set()
        self._failover_rotation_passes = 0
        self._rotation_cooldown_until = None

    def _close_connection(self):
        """Close HTTP connection resources"""
        # Close response if it exists
        if hasattr(self, 'current_response') and self.current_response:
            try:
                self.current_response.close()
            except Exception as e:
                logger.debug(f"Error closing response for channel {self.channel_id}: {e}")
            self.current_response = None

        # Close session if it exists
        if hasattr(self, 'current_session') and self.current_session:
            try:
                self.current_session.close()
            except Exception as e:
                logger.debug(f"Error closing session for channel {self.channel_id}: {e}")
            self.current_session = None

    def _close_socket(self):
        """Close socket and transcode resources as needed"""
        # First try to use _close_connection for HTTP resources
        if self.current_response or self.current_session:
            self._close_connection()

        # Stop HTTP reader thread if it exists
        if hasattr(self, 'http_reader') and self.http_reader:
            try:
                logger.debug(f"Stopping HTTP reader thread for channel {self.channel_id}")
                self.http_reader.stop()
                self.http_reader = None
            except Exception as e:
                logger.debug(f"Error stopping HTTP reader for channel {self.channel_id}: {e}")

        # Kill proc before closing self.socket. Closing relay_read while the stream
        # OS thread is blocked in select() on it does not reliably wake that select()
        # on Linux. Killing ffmpeg closes its relay_write, sending EOF to the stream
        # thread naturally. We close self.socket afterward as cleanup only.
        proc = self.transcode_process
        self.transcode_process = None  # claim early so concurrent greenlets skip this block
        if proc:
            try:
                logger.debug(f"Killing transcode process for channel {self.channel_id}")
                proc.kill()

                # Give it a very short time to die
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    logger.error(f"Failed to kill transcode process even with force for channel {self.channel_id}")
            except Exception as e:
                logger.debug(f"Error terminating transcode process for channel {self.channel_id}: {e}")

                # Final attempt: try to kill directly
                try:
                    proc.kill()
                except Exception as e:
                    logger.error(f"Final kill attempt failed for channel {self.channel_id}: {e}")

        # Close relay socket after proc death; stream thread has already unblocked via EOF.
        if self.socket:
            try:
                self.socket.close()
            except Exception as e:
                logger.debug(f"Error closing socket for channel {self.channel_id}: {e}")

        if proc:
            # Explicitly close all subprocess pipes to prevent file descriptor leaks
            try:
                if proc.stdin:
                    proc.stdin.close()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                logger.debug(f"Closed all subprocess pipes for channel {self.channel_id}")
            except Exception as e:
                logger.debug(f"Error closing subprocess pipes for channel {self.channel_id}: {e}")

            # Join stderr reader thread to ensure it's fully terminated
            if hasattr(self, 'stderr_reader_thread') and self.stderr_reader_thread and self.stderr_reader_thread.is_alive():
                try:
                    logger.debug(f"Waiting for stderr reader thread to terminate for channel {self.channel_id}")
                    stderr_join_timeout = 0.25 if self.stopping else 2.0
                    self.stderr_reader_thread.join(timeout=stderr_join_timeout)
                    if self.stderr_reader_thread.is_alive():
                        logger.warning(f"Stderr reader thread did not terminate within timeout for channel {self.channel_id}")
                except Exception as e:
                    logger.debug(f"Error joining stderr reader thread for channel {self.channel_id}: {e}")
                finally:
                    self.stderr_reader_thread = None

            self.transcode_process_active = False

            # Clear transcode active key in Redis if available
            if hasattr(self.buffer, 'redis_client') and self.buffer.redis_client:
                try:
                    transcode_key = RedisKeys.transcode_active(self.channel_id)
                    self.buffer.redis_client.delete(transcode_key)
                    logger.debug(f"Cleared transcode active flag for channel {self.channel_id}")
                except Exception as e:
                    logger.debug(f"Error clearing transcode flag for channel {self.channel_id}: {e}")
        self.socket = None
        self.connected = False
        # Cancel any remaining buffer check timers
        for timer in list(self._buffer_check_timers):
            try:
                if timer and timer.is_alive():
                    timer.cancel()
                    logger.debug(f"Cancelled buffer check timer during socket close for channel {self.channel_id}")
            except Exception as e:
                logger.debug(f"Error canceling timer during socket close for channel {self.channel_id}: {e}")

        self._buffer_check_timers = []

    def fetch_chunk(self):
        """Fetch data from socket with timeout handling"""
        if not self.connected or not self.socket:
            return False

        try:
            # Set timeout for chunk reads. Until this connection sends data,
            # wake at stream_startup_timeout so the read loop can switch
            # without sitting through a full chunk timeout past the deadline.
            chunk_timeout = ConfigHelper.chunk_timeout()
            if self._startup_switch_enabled() and not self.needs_stream_switch:
                if self._startup_no_data_switch_due():
                    self._request_startup_stream_switch()
                    return False
                remaining = (
                    self.last_data_time + ConfigHelper.stream_startup_timeout()
                ) - time.time()
                if remaining > 0:
                    chunk_timeout = min(chunk_timeout, remaining)

            try:
                # Handle different socket types with timeout
                if hasattr(self.socket, 'recv'):
                    # Standard socket - set timeout
                    original_timeout = self.socket.gettimeout()
                    self.socket.settimeout(chunk_timeout)
                    chunk = self.socket.recv(Config.CHUNK_SIZE)
                    self.socket.settimeout(original_timeout)  # Restore original timeout
                else:
                    # Non-socket file object (io.FileIO from os.fdopen) - use raw
                    # fd + os.read to stay cooperative under gevent.
                    #
                    # Critical: capture the FileIO identity before select yields.
                    # A concurrent stop can close this fd while another channel in
                    # the same worker gets the same number from os.pipe(). Reading
                    # without re-checking would either steal that channel's bytes
                    # or (on a blocking fd) hang the whole worker forever.
                    import select as _select
                    import os as _os

                    sock = self.socket
                    try:
                        fd = sock.fileno()
                    except (ValueError, OSError):
                        self.connected = False
                        return False

                    try:
                        ready, _, _ = _select.select([fd], [], [], chunk_timeout)
                    except (ValueError, OSError):
                        self.connected = False
                        return False

                    # Stop closed or replaced the FileIO while we waited. The
                    # fd number may already belong to another channel's pipe.
                    if self.socket is not sock or sock.closed:
                        return False

                    if not ready:
                        logger.debug(f"Chunk read timeout ({chunk_timeout}s) for channel {self.channel_id}")
                        return False

                    try:
                        chunk = _os.read(fd, Config.CHUNK_SIZE)
                    except BlockingIOError:
                        # Nonblocking pipe, select was stale or raced with a drain.
                        return False
                    except OSError as e:
                        logger.warning(f"Read error for channel {self.channel_id}: {e}")
                        self.connected = False
                        return False

            except socket.timeout:
                # Socket timeout occurred
                logger.debug(f"Socket timeout ({chunk_timeout}s) for channel {self.channel_id}")
                return False

            if not chunk:
                # Connection closed by server
                logger.warning(f"Server closed connection for channel {self.channel_id}")
                self._close_socket()
                self.connected = False
                return False

            if not self._upstream_may_continue():
                self.stop()
                return False

            # Track chunk size before adding to buffer
            chunk_size = len(chunk)
            self._update_bytes_processed(chunk_size)

            # Add directly to buffer without TS-specific processing
            index_before = getattr(self.buffer, "index", 0)
            success = self.buffer.add_chunk(chunk)
            if (
                success
                and getattr(self, "advanced_stream_analysis", False)
                and not getattr(self, "_init_buffer_promoted", False)
                and getattr(self.buffer, "index", 0) != index_before
            ):
                # Catch-up dumps can meet stream-time depth between 0.5s polls.
                try:
                    self._evaluate_init_buffer(schedule_retry=False)
                except Exception as e:
                    logger.error(
                        f"Error checking init buffer for channel {self.channel_id}: {e}"
                    )

            if success and hasattr(self.buffer, 'redis_client') and self.buffer.redis_client:
                last_data_key = RedisKeys.last_data(self.buffer.channel_id)
                self.buffer.redis_client.set(last_data_key, str(time.time()), ex=60)

            return True

        except (socket.timeout, socket.error) as e:
            # Socket error
            logger.error(f"Socket error: {e}")
            self._close_socket()
            self.connected = False
            return False

        except Exception as e:
            logger.error(f"Error in fetch_chunk: {e}")
            return False

    def _set_waiting_for_clients(self):
        """Set channel state to waiting for clients AFTER the init buffer gate is met."""
        try:
            if hasattr(self.buffer, 'channel_id') and hasattr(self.buffer, 'redis_client'):
                channel_id = self.buffer.channel_id
                redis_client = self.buffer.redis_client

                if channel_id and redis_client:
                    current_time = str(time.time())
                    metadata_key = RedisKeys.channel_metadata(channel_id)

                    # Check current state first
                    current_state = None
                    try:
                        metadata = redis_client.hgetall(metadata_key)
                        state_field = ChannelMetadataField.STATE
                        if metadata and state_field in metadata:
                            current_state = metadata[state_field]
                    except Exception as e:
                        logger.error(f"Error checking current state: {e}")

                    # Only update if not already past connecting
                    if not current_state or current_state in [ChannelState.INITIALIZING, ChannelState.CONNECTING]:
                        from ..init_buffer import channel_init_buffer_ready

                        # Readiness is Redis index / media scores, not local index.
                        ready, status = channel_init_buffer_ready(
                            channel_id, redis_client, stream_manager=self
                        )
                        if not ready:
                            # Not enough buffer yet - set to connecting state if not already
                            if current_state != ChannelState.CONNECTING:
                                update_data = {
                                    ChannelMetadataField.STATE: ChannelState.CONNECTING,
                                    ChannelMetadataField.STATE_CHANGED_AT: current_time
                                }
                                redis_client.hset(metadata_key, mapping=update_data)
                                logger.info(
                                    f"Channel {channel_id} connected but waiting for "
                                    f"init buffer to fill ({status.progress_label()})"
                                )

                            self._schedule_init_buffer_retry()
                            return False

                        from ..services.channel_service import ChannelService

                        result = ChannelService.promote_channel_when_buffer_ready(
                            channel_id, init_status=status
                        )
                        return self._finish_init_promote(
                            redis_client,
                            result,
                            schedule_retry=True,
                        )
                    else:
                        logger.debug(
                            f"Not changing state: channel {channel_id} already "
                            f"in {current_state} state"
                        )
                        # Latch so later chunk publishes skip readiness work.
                        self._init_buffer_promoted = True
                        self._cancel_buffer_check_timers()
        except Exception as e:
            logger.error(f"Error setting waiting for clients state for channel {channel_id}: {e}")

    def _cancel_buffer_check_timers(self):
        for timer in list(self._buffer_check_timers):
            try:
                if timer and timer.is_alive():
                    timer.cancel()
            except Exception:
                pass
        self._buffer_check_timers.clear()

    def _schedule_init_buffer_retry(self):
        """Arm one 0.5s poll; tracked so stop/failover can cancel it."""
        if not self.running or getattr(self, "stopping", False):
            return
        timer = threading.Timer(0.5, self._check_buffer_and_set_state)
        timer.daemon = True
        timer.start()
        self._buffer_check_timers = [
            t for t in self._buffer_check_timers if t.is_alive()
        ]
        self._buffer_check_timers.append(timer)

    def _init_gate_still_pending(self, redis_client):
        """True while Redis state still expects init buffer fill."""
        channel_id = getattr(self, "channel_id", None)
        if not channel_id or not redis_client:
            return True
        try:
            state_raw = redis_client.hget(
                RedisKeys.channel_metadata(channel_id),
                ChannelMetadataField.STATE,
            )
            if not state_raw:
                return True
            state = (
                state_raw.decode() if isinstance(state_raw, bytes) else state_raw
            )
            return state in (
                ChannelState.INITIALIZING,
                ChannelState.CONNECTING,
            )
        except Exception:
            return True

    def _finish_init_promote(self, redis_client, result, *, schedule_retry):
        """Latch on success (or when init is over); keep polling on a transient miss.

        ``promote_channel_when_buffer_ready`` can return None while Redis blips
        or another worker races the state. Giving up forever would leave the
        channel stuck in connecting until the init grace timeout. If state has
        already left initializing/connecting, latch instead: there is nothing
        left for this owner path to do.
        """
        if result is not None:
            self._init_buffer_promoted = True
            self._cancel_buffer_check_timers()
            return True

        if not self._init_gate_still_pending(redis_client):
            self._init_buffer_promoted = True
            self._cancel_buffer_check_timers()
            logger.debug(
                f"Init buffer promote skipped for channel {self.channel_id}: "
                f"state already past connecting"
            )
            return True

        logger.debug(
            f"Init buffer ready for channel {self.channel_id} but promote "
            f"returned nothing; will retry"
        )
        if schedule_retry:
            self._schedule_init_buffer_retry()
        return False

    def _evaluate_init_buffer(self, *, schedule_retry):
        """Promote when the init gate is met.

        ``schedule_retry`` is for the quiet poll. Chunk publishes pass False so
        a burst does not stack extra timers; the poll still covers a stream
        that stops sending while the max-wait clock is running.
        """
        if getattr(self, "_init_buffer_promoted", False):
            return True
        if not self.running or getattr(self, 'stopping', False) or getattr(self, 'reconnecting', False):
            logger.debug(
                f"Buffer check aborted - channel {self.buffer.channel_id} "
                f"is stopping or reconnecting"
            )
            return False

        self._buffer_check_timers = [t for t in self._buffer_check_timers if t.is_alive()]

        if not (hasattr(self.buffer, 'channel_id') and hasattr(self.buffer, 'redis_client')):
            return False

        channel_id = self.buffer.channel_id
        redis_client = self.buffer.redis_client

        if not self._init_gate_still_pending(redis_client):
            self._init_buffer_promoted = True
            self._cancel_buffer_check_timers()
            return True

        from ..init_buffer import channel_init_buffer_ready

        ready, status = channel_init_buffer_ready(
            channel_id, redis_client, stream_manager=self
        )
        if ready:
            from ..services.channel_service import ChannelService

            # Promote directly: avoid a second readiness pass through
            # _set_waiting_for_clients (state is still connecting).
            result = ChannelService.promote_channel_when_buffer_ready(
                channel_id, init_status=status
            )
            return self._finish_init_promote(
                redis_client,
                result,
                schedule_retry=schedule_retry,
            )

        if schedule_retry:
            logger.debug(
                f"Init buffer filling for channel {channel_id}: "
                f"{status.progress_label()}"
            )
            self._schedule_init_buffer_retry()
        return False

    def _check_buffer_and_set_state(self):
        """Poll init buffer readiness and promote when the gate is met."""
        try:
            return self._evaluate_init_buffer(schedule_retry=True)
        except Exception as e:
            logger.error(f"Error in buffer check for channel {self.channel_id}: {e}")
            return False

    def _try_next_stream(self, reason=None, previous_stream_info=None):
        """
        Try to switch to the next available stream for this channel.
        Will iterate through multiple alternate streams if needed to find one with a different URL.

        Args:
            reason: Why the switch is happening; recorded on the stream_switch
                system event and in the channel metadata hash.
            previous_stream_info: Optional dict that receives the outgoing
                stream's stream_name and provider_name for event attribution,
                and superseded=True when a stop or another switch got in before
                this attempt started, so it tried nothing.

        Returns:
            bool: True if the failing stream has been replaced, False otherwise
        """
        failing_url = self.url
        with self._switch_lock:
            if self.stopping or self.url != failing_url:
                if previous_stream_info is not None:
                    previous_stream_info["superseded"] = True
                return not self.stopping
            return self._switch_to_alternate_stream(reason, previous_stream_info)

    def _switch_to_alternate_stream(self, reason, previous_stream_info):
        """The body of _try_next_stream, run while holding the switch lock."""
        if previous_stream_info is None:
            previous_stream_info = {}
        try:
            logger.info(f"Trying to find alternative stream for channel {self.channel_id}, current stream ID: {self.current_stream_id}")

            # Loaded once and handed to each step. Stream previews have no channel.
            channel = (
                Channel.objects.filter(uuid=self.channel_id).first()
                if is_uuid(self.channel_id)
                else None
            )

            # Get alternate streams excluding the current one
            alternate_streams = get_alternate_streams(
                self.channel_id,
                self.current_stream_id,
                current_stream_info=previous_stream_info,
                channel=channel,
            )
            logger.info(f"Found {len(alternate_streams)} potential alternate streams for channel {self.channel_id}")

            # Filter out streams we've already tried
            untried_streams = [s for s in alternate_streams if s['stream_id'] not in self.tried_stream_ids]
            if untried_streams:
                ids_to_try = ', '.join([str(s['stream_id']) for s in untried_streams])
                logger.info(f"Found {len(untried_streams)} untried streams for channel {self.channel_id}: [{ids_to_try}]")
            else:
                logger.warning(f"No untried streams available for channel {self.channel_id}, tried: {self.tried_stream_ids}")

            if not untried_streams:
                if not alternate_streams:
                    return False

                # Cold start: keep fail-fast behavior before any successful connect.
                if not getattr(self, '_had_successful_connection', False):
                    logger.warning(
                        f"All alternate streams tried during startup for channel "
                        f"{self.channel_id}; not wrapping"
                    )
                    return False

                max_switches = ConfigHelper.max_stream_switches()
                rotation_passes = getattr(self, '_failover_rotation_passes', 0)
                if rotation_passes >= max_switches:
                    logger.warning(
                        f"All alternate streams exhausted and rotation limit "
                        f"({max_switches}) reached for channel {self.channel_id}"
                    )
                    return False

                now = time.time()
                cooldown_until = getattr(self, '_rotation_cooldown_until', None)
                if cooldown_until is None:
                    cooldown = ConfigHelper.failover_rotation_cooldown()
                    self._failover_rotation_passes = rotation_passes + 1
                    self._rotation_cooldown_until = now + cooldown
                    logger.warning(
                        f"All streams tried for channel {self.channel_id}; "
                        f"arming {cooldown}s wrap cooldown "
                        f"(rotation pass {self._failover_rotation_passes}/{max_switches})"
                    )
                    return False

                if now < cooldown_until:
                    return False

                # Cooldown elapsed: allow another pass after the current stream (wraps).
                self._rotation_cooldown_until = None
                if self.current_stream_id:
                    self.tried_stream_ids = {self.current_stream_id}
                else:
                    self.tried_stream_ids.clear()

                untried_streams = [
                    s for s in alternate_streams
                    if s['stream_id'] not in self.tried_stream_ids
                ]
                if not untried_streams:
                    logger.warning(
                        f"No streams available to wrap to for channel {self.channel_id}"
                    )
                    return False

                ids_to_try = ', '.join([str(s['stream_id']) for s in untried_streams])
                logger.info(
                    f"Wrapping failover for channel {self.channel_id}; "
                    f"next untried streams: [{ids_to_try}]"
                )

            for next_stream in untried_streams:
                stream_id = next_stream['stream_id']
                profile_id = next_stream['profile_id']  # This is the M3U profile ID we need

                # Add to tried streams
                self.tried_stream_ids.add(stream_id)

                # Get stream info including URL using the profile_id we already have
                logger.info(f"Trying next stream ID {stream_id} with profile ID {profile_id} for channel {self.channel_id}")
                stream_info = get_stream_info_for_switch(
                    self.channel_id, stream_id, profile_id, channel=channel
                )

                if 'error' in stream_info or not stream_info.get('url'):
                    logger.error(f"Error getting info for stream {stream_id} for channel {self.channel_id}: {stream_info.get('error', 'No URL')}")
                    continue  # Try next stream instead of giving up

                # Update URL and user agent
                new_url = stream_info['url']
                new_user_agent = stream_info['user_agent']
                new_transcode = stream_info['transcode']

                # Check if the new URL is the same as current URL
                # This can happen when current_stream_id is None and we accidentally select the same stream
                if new_url == self.url:
                    logger.warning(f"Stream ID {stream_id} generates the same URL as current stream ({new_url}). "
                                 f"Skipping this stream and trying next alternative.")
                    continue  # Try next stream instead of giving up

                logger.info(f"Switching from URL {self.url} to {new_url} for channel {self.channel_id}")

                # Just update the URL, don't stop the channel or release resources
                switch_result = self.update_url(
                    new_url, stream_id, profile_id, reason=reason,
                    previous_stream_name=previous_stream_info.get('stream_name'),
                    previous_provider_name=previous_stream_info.get('provider_name'),
                    channel=channel,
                )
                # A stop can start at any point during a switch, and its cleanup
                # removes this channel's keys. Write no more, try no other stream.
                if self.stopping:
                    return False
                if not switch_result:
                    logger.error(f"Failed to update URL for stream ID {stream_id} for channel {self.channel_id}")
                    continue  # Try next stream

                # Update stream ID tracking
                self.current_stream_id = stream_id

                # Store the new user agent and transcode settings
                self.user_agent = new_user_agent
                self.transcode = new_transcode

                # Update stream metadata in Redis - use the profile_id we got from get_alternate_streams
                if hasattr(self.buffer, 'redis_client') and self.buffer.redis_client:
                    metadata_key = RedisKeys.channel_metadata(self.channel_id)
                    metadata_update = {
                        ChannelMetadataField.URL: new_url,
                        ChannelMetadataField.USER_AGENT: new_user_agent,
                        ChannelMetadataField.STREAM_PROFILE: stream_info['stream_profile'],
                        ChannelMetadataField.M3U_PROFILE: str(profile_id),  # Use the profile_id from get_alternate_streams
                        ChannelMetadataField.STREAM_ID: str(stream_id),
                        ChannelMetadataField.STREAM_SWITCH_TIME: str(time.time()),
                        # redis-py rejects None; unknown is the safety when callers omit reason
                        ChannelMetadataField.STREAM_SWITCH_REASON: reason or "unknown",
                    }
                    # Keep the hash's stream_name current so the next switch attributes correctly
                    if stream_info.get('stream_name'):
                        metadata_update[ChannelMetadataField.STREAM_NAME] = stream_info['stream_name']
                    self.buffer.redis_client.hset(metadata_key, mapping=metadata_update)

                    # Log the switch
                    logger.info(f"Stream metadata updated for channel {self.channel_id} to stream ID {stream_id} with M3U profile {profile_id}")

                logger.info(f"Successfully switched to stream ID {stream_id} with URL {new_url} for channel {self.channel_id}")
                return True

            # If we get here, we tried all streams but none worked
            logger.error(f"Tried {len(untried_streams)} alternate streams but none were suitable for channel {self.channel_id}")
            return False

        except Exception as e:
            logger.error(f"Error trying next stream for channel {self.channel_id}: {e}", exc_info=True)
            return False

    # Add a new helper method to safely reset the URL switching state
    def _reset_url_switching_state(self):
        """Safely reset the URL switching state if it gets stuck"""
        self.url_switching = False
        self.url_switch_start_time = 0
        logger.info(f"Reset URL switching state for channel {self.channel_id}")

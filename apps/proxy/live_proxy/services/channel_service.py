"""
Channel service layer for handling business logic related to channel operations.
This separates business logic from HTTP handling in views.
"""

import logging
import time
import json
import uuid
import gevent
from django.db import close_old_connections
from apps.channels.models import Channel, Stream
from apps.m3u.redis_keys import M3URedisKeys
from core.utils import is_uuid
from ..server import ProxyServer
from ..redis_keys import RedisKeys
from ..constants import (
    EventType,
    ChannelState,
    ChannelMetadataField,
    SwitchOutcome,
    REDIS_TTL_MEDIUM,
)
from ..config_helper import ConfigHelper
from ..url_utils import (
    NO_CAPACITY_ERROR,
    SWITCH_IN_PROGRESS_ERROR,
    get_stream_info_for_switch,
)
from .log_parsers import (
    LogParserFactory,
    decode_audio_streams,
    merge_audio_track,
    select_best_audio_track,
)

logger = logging.getLogger("live_proxy")

STREAM_SWITCH_CONFIRM_TIMEOUT = 15  # transcode teardown can take several seconds
STREAM_SWITCH_POLL_INTERVAL = 0.1

class ChannelService:
    """Service class for channel operations"""

    @staticmethod
    def mark_channel_stopping(channel_id, broadcast=False):
        """Mark a channel as stopping in Redis so all uWSGI workers converge on teardown."""
        proxy_server = ProxyServer.get_instance()
        if not proxy_server.redis_client:
            return False

        try:
            metadata_key = RedisKeys.channel_metadata(channel_id)
            if proxy_server.redis_client.exists(metadata_key):
                proxy_server.redis_client.hset(metadata_key, mapping={
                    ChannelMetadataField.STATE: ChannelState.STOPPING,
                    ChannelMetadataField.STATE_CHANGED_AT: str(time.time()),
                })

            stop_key = RedisKeys.channel_stopping(channel_id)
            proxy_server.redis_client.setex(stop_key, 60, "true")

            if broadcast:
                ChannelService._publish_channel_stop_event(channel_id)
            return True
        except Exception as e:
            logger.error(f"Error marking channel {channel_id} as stopping: {e}")
            return False

    @staticmethod
    def is_shutdown_pending(channel_id):
        """True while the post-disconnect shutdown delay has started but stop has not run."""
        proxy_server = ProxyServer.get_instance()
        if not proxy_server.redis_client:
            return False

        delay = ConfigHelper.channel_shutdown_delay()
        if delay <= 0:
            return False

        disconnect_value = proxy_server.redis_client.get(
            RedisKeys.last_client_disconnect(channel_id)
        )
        if not disconnect_value:
            return False

        try:
            disconnect_time = float(disconnect_value)
        except (ValueError, TypeError):
            return False

        return (time.time() - disconnect_time) < delay

    @staticmethod
    def is_channel_teardown_active(channel_id):
        """True when a coordinated channel stop is in progress (visible to all workers)."""
        proxy_server = ProxyServer.get_instance()
        if channel_id in proxy_server._stopping_channels:
            return True

        if not proxy_server.redis_client:
            return False

        if proxy_server.redis_client.exists(RedisKeys.channel_stopping(channel_id)):
            return True

        metadata_key = RedisKeys.channel_metadata(channel_id)
        state = proxy_server.redis_client.hget(metadata_key, ChannelMetadataField.STATE)
        if state:
            state_str = state.decode() if isinstance(state, bytes) else state
            if state_str == ChannelState.STOPPING:
                return True

        return False

    @staticmethod
    def is_channel_unavailable_for_new_clients(channel_id):
        """Reject new stream requests only while coordinated teardown is active."""
        return ChannelService.is_channel_teardown_active(channel_id)

    @staticmethod
    def cancel_pending_shutdown(channel_id):
        """
        Abort the post-disconnect grace timer when a client reconnects.

        Clears the disconnect timestamp and any leaked stopping markers. When
        upstream is still active but the last client released its profile slot
        during the grace window, re-reserve the slot from Redis metadata.

        Does not run during coordinated stop_channel() — clearing teardown
        markers mid-stop would leave clients attached to upstream that is
        about to be torn down.
        """
        proxy_server = ProxyServer.get_instance()
        if not proxy_server.redis_client:
            return False

        if channel_id in proxy_server._stopping_channels:
            return False

        disconnect_key = RedisKeys.last_client_disconnect(channel_id)
        had_pending = bool(proxy_server.redis_client.exists(disconnect_key))
        in_grace = had_pending or ChannelService.is_shutdown_pending(channel_id)

        if not in_grace:
            return False

        try:
            proxy_server.redis_client.delete(disconnect_key)

            metadata_key = RedisKeys.channel_metadata(channel_id)
            state = proxy_server.redis_client.hget(
                metadata_key, ChannelMetadataField.STATE
            )
            if state:
                state_str = state.decode() if isinstance(state, bytes) else state
                if state_str == ChannelState.STOPPING:
                    proxy_server.redis_client.hset(metadata_key, mapping={
                        ChannelMetadataField.STATE: ChannelState.ACTIVE,
                        ChannelMetadataField.STATE_CHANGED_AT: str(time.time()),
                    })

            stop_key = RedisKeys.channel_stopping(channel_id)
            if proxy_server.redis_client.exists(stop_key):
                proxy_server.redis_client.delete(stop_key)

            # Slot recovery needs a Channel row; a stream preview has none.
            if is_uuid(channel_id) and ChannelService._channel_proxy_is_active(
                proxy_server.redis_client, channel_id
            ):
                from apps.channels.models import Channel

                channel = Channel.objects.filter(uuid=channel_id).first()
                if channel and not proxy_server.redis_client.get(
                    M3URedisKeys.channel_stream(channel.id)
                ):
                    sid, pid, error, slot_reserved = channel.get_stream()
                    if error:
                        logger.warning(
                            f"Could not re-reserve stream for {channel_id} "
                            f"after shutdown cancel: {error}"
                        )
                    elif slot_reserved and sid and pid:
                        proxy_server.redis_client.hset(metadata_key, mapping={
                            ChannelMetadataField.STREAM_ID: str(sid),
                            ChannelMetadataField.M3U_PROFILE: str(pid),
                        })
                        logger.info(
                            f"Re-reserved profile slot for {channel_id} "
                            f"(stream={sid}, profile={pid})"
                        )
        finally:
            close_old_connections()

        return True

    @staticmethod
    def _channel_proxy_is_active(redis_client, channel_id):
        """True when live proxy metadata shows this channel is still running."""
        metadata_key = RedisKeys.channel_metadata(channel_id)
        if not redis_client.exists(metadata_key):
            return False
        state = redis_client.hget(metadata_key, ChannelMetadataField.STATE)
        if state is None:
            return False
        if isinstance(state, bytes):
            state = state.decode()
        return state in (
            ChannelState.ACTIVE,
            ChannelState.WAITING_FOR_CLIENTS,
            ChannelState.BUFFERING,
            ChannelState.INITIALIZING,
            ChannelState.CONNECTING,
        )

    @staticmethod
    def promote_channel_when_buffer_ready(channel_id, init_status=None):
        """
        Promote channel state once the initial buffer threshold is met.

        - connecting/initializing + buffer ready + clients -> active
        - connecting/initializing + buffer ready + no clients -> waiting_for_clients
        - waiting_for_clients + clients -> active

        ``init_status`` is an optional ``InitBufferStatus`` from a readiness
        check the caller already ran, so promote can skip a second Redis pass.

        Returns the resulting state, or None when no promotion applies.
        """
        proxy_server = ProxyServer.get_instance()
        redis_client = proxy_server.redis_client
        if not redis_client:
            return None

        metadata_key = RedisKeys.channel_metadata(channel_id)
        state_raw = redis_client.hget(metadata_key, ChannelMetadataField.STATE)
        if not state_raw:
            return None

        state = state_raw.decode() if isinstance(state_raw, bytes) else state_raw
        if state == ChannelState.ACTIVE:
            return ChannelState.ACTIVE

        if state == ChannelState.WAITING_FOR_CLIENTS:
            ready_raw = redis_client.hget(
                metadata_key, ChannelMetadataField.CONNECTION_READY_TIME
            )
            if not ready_raw:
                return None
            client_count = redis_client.scard(RedisKeys.clients(channel_id)) or 0
            if client_count <= 0:
                return ChannelState.WAITING_FOR_CLIENTS
            proxy_server.update_channel_state(
                channel_id,
                ChannelState.ACTIVE,
                {"clients_at_activation": str(client_count)},
            )
            return ChannelState.ACTIVE

        if state not in (ChannelState.INITIALIZING, ChannelState.CONNECTING):
            return None

        status = init_status
        if status is None or not status.ready:
            stream_manager = None
            managers = getattr(proxy_server, "stream_managers", None)
            if isinstance(managers, dict):
                stream_manager = managers.get(channel_id)

            from ..init_buffer import channel_init_buffer_ready

            ready, status = channel_init_buffer_ready(
                channel_id, redis_client, stream_manager=stream_manager
            )
            if not ready:
                return None

        buffer_index = status.buffer_index
        client_count = redis_client.scard(RedisKeys.clients(channel_id)) or 0
        new_state = (
            ChannelState.ACTIVE if client_count > 0 else ChannelState.WAITING_FOR_CLIENTS
        )
        current_time = str(time.time())
        extra = {
            ChannelMetadataField.CONNECTION_READY_TIME: current_time,
            ChannelMetadataField.BUFFER_CHUNKS: str(buffer_index),
        }
        if new_state == ChannelState.ACTIVE:
            extra["clients_at_activation"] = str(client_count)

        proxy_server.update_channel_state(channel_id, new_state, extra)
        logger.info(
            f"Channel {channel_id} init buffer ready "
            f"({status.progress_label()}) -> {new_state} (clients={client_count})"
        )
        return new_state

    @staticmethod
    def initialize_channel(channel_id, stream_url, user_agent, transcode=False, stream_profile_value=None, stream_id=None, m3u_profile_id=None, channel_name=None, stream_name=None):
        """
        Initialize a channel with the given parameters.

        Args:
            channel_id: UUID of the channel
            stream_url: URL of the stream
            user_agent: User agent for the stream connection
            transcode: Whether to transcode the stream
            stream_profile_value: Stream profile value to store in metadata
            stream_id: ID of the stream being used
            m3u_profile_id: ID of the M3U profile being used
            channel_name: Channel name (avoids DB lookup if already known)
            stream_name: Stream name (avoids DB lookup if already known)

        Returns:
            bool: Success status
        """
        proxy_server = ProxyServer.get_instance()

        try:
            if stream_id and proxy_server.redis_client:
                metadata_key = RedisKeys.channel_metadata(channel_id)
                # Check if metadata already exists
                if proxy_server.redis_client.exists(metadata_key):
                    # Just update the existing metadata with stream_id
                    proxy_server.redis_client.hset(metadata_key, ChannelMetadataField.STREAM_ID, str(stream_id))
                    logger.info(f"Pre-set stream ID {stream_id} in Redis for channel {channel_id}")
                else:
                    # Create initial metadata with essential values
                    initial_metadata = {
                        ChannelMetadataField.STREAM_ID: str(stream_id),
                        "temp_init": str(time.time())
                    }
                    proxy_server.redis_client.hset(metadata_key, mapping=initial_metadata)
                    proxy_server.redis_client.expire(metadata_key, REDIS_TTL_MEDIUM)
                    logger.info(f"Created initial metadata with stream_id {stream_id} for channel {channel_id}")

                # Verify the stream_id was set
                stream_id_value = proxy_server.redis_client.hget(metadata_key, ChannelMetadataField.STREAM_ID)
                if stream_id_value:
                    logger.debug(f"Verified stream_id {stream_id_value} is now set in Redis")
                else:
                    logger.error(f"Failed to set stream_id {stream_id} in Redis before initialization")

            if not channel_name:
                try:
                    # Same override-aware value the stream view passes when it
                    # already has the channel loaded; one query with the join.
                    channel = (
                        Channel.objects.select_related("override")
                        .filter(uuid=channel_id)
                        .first()
                    )
                    if channel is not None:
                        channel_name = channel.get_effective_name()
                except Exception as e:
                    logger.warning(f"Failed to load channel name for {channel_id}: {e}")
            if not stream_name and stream_id:
                try:
                    stream_name = Stream.objects.filter(id=stream_id).values_list(
                        'name', flat=True
                    ).first()
                except Exception as e:
                    logger.warning(f"Failed to load stream name for {stream_id}: {e}")

            # Now proceed with channel initialization
            success = proxy_server.initialize_channel(
                stream_url,
                channel_id,
                user_agent,
                transcode,
                stream_id,
                channel_name=channel_name,
                stream_name=stream_name,
            )

            # Store additional metadata if initialization was successful
            if success and proxy_server.redis_client:
                metadata_key = RedisKeys.channel_metadata(channel_id)
                update_data = {}
                if stream_profile_value:
                    update_data[ChannelMetadataField.STREAM_PROFILE] = stream_profile_value
                if stream_id:
                    update_data[ChannelMetadataField.STREAM_ID] = str(stream_id)
                if m3u_profile_id:
                    update_data[ChannelMetadataField.M3U_PROFILE] = str(m3u_profile_id)
                if channel_name:
                    update_data[ChannelMetadataField.CHANNEL_NAME] = channel_name
                if stream_name:
                    update_data[ChannelMetadataField.STREAM_NAME] = stream_name

                if update_data:
                    proxy_server.redis_client.hset(metadata_key, mapping=update_data)

            return success
        finally:
            close_old_connections()

    @staticmethod
    def apply_manual_switch(manager, channel_id, new_url, user_agent=None, stream_id=None,
                            m3u_profile_id=None, stream_name=None, channel=None):
        """Apply a requested switch on the worker that runs the channel.

        Refused while another switch is running. The switch lock is held until
        the metadata is written, so metadata always describes the latest switch.

        Returns a SwitchOutcome.
        """
        with manager.claim_switch() as claimed:
            if not claimed:
                logger.info(f"Stream switch already in progress for channel {channel_id}")
                return SwitchOutcome.BUSY

            old_url = manager.url
            url_changed = new_url != old_url
            if url_changed:
                success = manager.update_url(
                    new_url, stream_id, m3u_profile_id, reason='manual', channel=channel
                )
                logger.info(f"Stream URL change from {old_url} to {new_url}, result: {success}")
            else:
                # The connection stays open, but the request can name another
                # stream or profile, and the connection count follows it.
                success = manager.reassign_stream(stream_id, m3u_profile_id, channel=channel)
                logger.info(f"Channel {channel_id} already using URL {new_url}, result: {success}")

            # A stop does not wait for switches. Writing metadata now would bring
            # back keys its cleanup has already removed.
            if manager.stopping:
                return SwitchOutcome.FAILED

            # A refused switch changed nothing, so its metadata is left alone.
            if not success and manager.switch_refused:
                return SwitchOutcome.REFUSED

            if success:
                manager.reset_failover_rotation_state()

            try:
                if success:
                    ChannelService._update_channel_metadata(
                        channel_id, new_url, user_agent, stream_id, m3u_profile_id,
                        stream_name,
                        switch_reason='manual' if url_changed else None,
                        manager=manager,
                    )
                else:
                    # Describe whichever URL the manager will actually reconnect to.
                    ChannelService._update_channel_metadata(
                        channel_id, manager.url, manager=manager
                    )
            except Exception as e:
                logger.error(f"Error updating Redis metadata: {e}", exc_info=True)

            if success and not manager.stopping:
                return SwitchOutcome.SWITCHED
            return SwitchOutcome.FAILED

    @staticmethod
    def _record_switch_outcome(result, outcome):
        """Put a SwitchOutcome into a change_stream_url result."""
        result['success'] = outcome == SwitchOutcome.SWITCHED
        if outcome == SwitchOutcome.BUSY:
            result.update(status='error', message=SWITCH_IN_PROGRESS_ERROR, http_status=409)
        elif outcome == SwitchOutcome.REFUSED:
            result.update(status='error', message=NO_CAPACITY_ERROR)

    @staticmethod
    def change_stream_url(channel_id, new_url=None, user_agent=None, target_stream_id=None, m3u_profile_id=None, stream_name=None, channel=None):
        """
        Change the URL of an existing stream.

        Args:
            channel_id: UUID of the channel
            new_url: New stream URL (optional if target_stream_id is provided)
            user_agent: Optional user agent to update
            target_stream_id: Optional target stream ID to switch to
            m3u_profile_id: Optional M3U profile ID to update
            channel: The Channel for channel_id, when the caller already loaded it

        Returns:
            dict: Result information including success status and diagnostics
        """
        proxy_server = ProxyServer.get_instance()

        # If no direct URL is provided but a target stream is, get URL from target stream
        stream_id = None
        if not new_url and target_stream_id:
            stream_info = get_stream_info_for_switch(channel_id, target_stream_id, channel=channel)
            if 'error' in stream_info:
                return {
                    'status': 'error',
                    'message': stream_info['error']
                }
            new_url = stream_info['url']
            user_agent = stream_info['user_agent']
            stream_id = target_stream_id
            stream_name = stream_info.get('stream_name')
            # Extract M3U profile ID from stream info if available
            if 'm3u_profile_id' in stream_info:
                m3u_profile_id = stream_info['m3u_profile_id']
                logger.info(f"Found M3U profile ID {m3u_profile_id} for stream ID {stream_id}")
        elif target_stream_id:
            # If we have both URL and target_stream_id, use the target_stream_id
            stream_id = target_stream_id

        # Check if channel exists
        in_local_managers = channel_id in proxy_server.stream_managers
        in_local_buffers = channel_id in proxy_server.stream_buffers

        # The channel's keys are only needed to recover it when this worker does
        # not hold it. SCAN walks the keyspace in batches, so Redis is not blocked.
        # It runs before the existence check, which can delete them.
        has_redis_keys = None
        if proxy_server.redis_client and not (in_local_managers or in_local_buffers):
            try:
                # any() stops scanning at the first match.
                has_redis_keys = any(proxy_server.redis_client.scan_iter(
                    match=f"live:*:{channel_id}*", count=1000
                ))
            except Exception as e:
                logger.error(f"Error checking Redis keys: {e}")

        # Check if channel exists using standard method
        channel_exists = proxy_server.check_if_channel_exists(channel_id)

        # Log detailed diagnostics
        logger.info(f"Channel {channel_id} diagnostics: "
                   f"in_local_managers={in_local_managers}, "
                   f"in_local_buffers={in_local_buffers}, "
                   f"has_redis_keys={has_redis_keys}, "
                   f"channel_exists={channel_exists}")

        if not channel_exists:
            # Try to recover if Redis keys exist but channel check failed
            if has_redis_keys:
                logger.warning(f"Channel {channel_id} not detected but Redis keys exist. Forcing initialization.")
                proxy_server.initialize_channel(new_url, channel_id, user_agent)
                result = {
                    'status': 'recovered',
                    'message': 'Channel was recovered and initialized'
                }
            else:
                logger.error(f"Channel {channel_id} not found in any worker or Redis")
                return {
                    'status': 'error',
                    'message': 'Channel not found',
                    'diagnostics': {
                        'in_local_managers': in_local_managers,
                        'in_local_buffers': in_local_buffers,
                        'has_redis_keys': has_redis_keys,
                    }
                }
        else:
            result = {'status': 'success'}

        # If we're the owner, update directly
        if proxy_server.am_i_owner(channel_id) and channel_id in proxy_server.stream_managers:
            logger.info(f"This worker is the owner, changing stream URL for channel {channel_id}")
            outcome = ChannelService.apply_manual_switch(
                proxy_server.stream_managers[channel_id], channel_id, new_url,
                user_agent, stream_id, m3u_profile_id, stream_name, channel=channel,
            )
            result.update({'direct_update': True, 'worker_id': proxy_server.worker_id})
            ChannelService._record_switch_outcome(result, outcome)
        else:
            # Not the owner: publish the switch event. The owner will update metadata
            # after the actual switch attempt succeeds (or roll back on failure).
            # All needed info (url, user_agent, stream_id, m3u_profile_id) is carried
            # in the pubsub message, so there is no reason to pre-write metadata here.
            logger.debug(f"This worker is not the owner, publishing stream switch event for channel {channel_id}")
            if proxy_server.redis_client:
                switch_id = uuid.uuid4().hex
                status_key = RedisKeys.switch_status(channel_id, switch_id)

                ChannelService._publish_stream_switch_event(
                    channel_id, new_url, user_agent, stream_id, m3u_profile_id,
                    stream_name, switch_id,
                )

                outcome = None
                deadline = time.time() + STREAM_SWITCH_CONFIRM_TIMEOUT
                while time.time() < deadline:
                    try:
                        outcome = proxy_server.redis_client.get(status_key)
                    except Exception as e:
                        logger.warning(f"Error polling switch status for channel {channel_id}: {e}")
                        break
                    if outcome:
                        break
                    gevent.sleep(STREAM_SWITCH_POLL_INTERVAL)

                result.update({
                    'direct_update': False,
                    'event_published': True,
                    'worker_id': proxy_server.worker_id
                })
                ChannelService._record_switch_outcome(result, outcome)

                if outcome == SwitchOutcome.FAILED:
                    result['message'] = 'Owner worker failed to switch stream'
                elif not outcome:
                    result['confirmed'] = False
                    result['message'] = (
                        f'Stream switch was not confirmed by the channel owner '
                        f'within {STREAM_SWITCH_CONFIRM_TIMEOUT}s'
                    )
                    logger.error(
                        f"Stream switch for channel {channel_id} not confirmed within "
                        f"{STREAM_SWITCH_CONFIRM_TIMEOUT}s (owner may be down or still switching)"
                    )
            else:
                result.update({
                    'direct_update': False,
                    'event_published': False,
                    'success': False,
                    'error': 'Redis not available for pubsub'
                })

        return result

    @staticmethod
    def stop_channel(channel_id):
        """
        Stop a channel and release all resources.

        Args:
            channel_id: UUID of the channel

        Returns:
            dict: Result information including previous state if available
        """
        proxy_server = ProxyServer.get_instance()

        # Check if channel exists
        channel_exists = proxy_server.check_if_channel_exists(channel_id)
        if not channel_exists:
            logger.warning(f"Channel {channel_id} not found in any worker or Redis")
            return {'status': 'error', 'message': 'Channel not found'}

        # Get channel state information for result
        channel_info = None
        if proxy_server.redis_client:
            metadata_key = RedisKeys.channel_metadata(channel_id)
            try:
                metadata = proxy_server.redis_client.hgetall(metadata_key)
                if metadata and 'state' in metadata:
                    channel_info = {"state": metadata['state']}
            except Exception as e:
                logger.error(f"Error fetching channel state: {e}")

        # Claim the stop before writing the stopping marker. A duplicate that
        # re-marked could recreate the stopping key after the running stop has
        # cleaned Redis, blocking new clients until the key's TTL expires.
        claim = proxy_server.claim_channel_stop(channel_id)
        if claim is None:
            logger.debug(f"Stop already in progress for channel {channel_id}, ignoring duplicate request")
            return {
                'status': 'success',
                'message': 'Channel stop already in progress',
                'channel_id': channel_id,
                'previous_state': channel_info,
                'model_released': False,
                'local_stop_result': None
            }

        # Mark stopping in Redis and notify all workers before local teardown.
        # stop_channel() releases profile slots via _clean_redis_keys() before Redis deletion.
        try:
            if proxy_server.redis_client:
                ChannelService.mark_channel_stopping(channel_id, broadcast=True)
                logger.info(f"Marked channel {channel_id} stopping and broadcast stop to all workers")
        except BaseException:
            proxy_server.release_channel_stop_claim(channel_id, claim)
            raise
        # stop_channel() releases the claim in its finally block.
        local_result = proxy_server.stop_channel(channel_id, claim=claim)

        return {
            'status': 'success',
            'message': 'Channel stop request sent',
            'channel_id': channel_id,
            'previous_state': channel_info,
            'model_released': bool(local_result),
            'local_stop_result': local_result
        }

    @staticmethod
    def stop_channels(channel_uuids):
        """Best-effort stop for each channel UUID. Never raises.

        Used before optional/manual deletes and automated M3U cleanup so proxy
        teardown runs outside Django's delete atomic block.
        """
        for channel_uuid in channel_uuids:
            if not channel_uuid:
                continue
            try:
                ChannelService.stop_channel(str(channel_uuid))
            except Exception as e:
                logger.warning(
                    "Failed to stop proxy session for channel %s: %s",
                    channel_uuid,
                    e,
                )

    @staticmethod
    def stop_client(channel_id, client_id):
        """
        Stop a specific client connection.

        Args:
            channel_id: UUID of the channel
            client_id: ID of the client to stop

        Returns:
            dict: Result information
        """
        logger.info(f"Request to stop client {client_id} on channel {channel_id}")
        proxy_server = ProxyServer.get_instance()

        # Set a Redis key for immediate detection
        key_set = False
        if proxy_server.redis_client:
            stop_key = RedisKeys.client_stop(channel_id, client_id)
            try:
                proxy_server.redis_client.setex(stop_key, 30, "true")  # 30 second TTL
                logger.info(f"Set stop key for client {client_id}")
                key_set = True
            except Exception as e:
                logger.error(f"Error setting client stop key: {e}")

        # Check if channel exists
        channel_exists = proxy_server.check_if_channel_exists(channel_id)
        if not channel_exists:
            logger.warning(f"Channel {channel_id} not found")
            return {
                'status': 'error',
                'message': 'Channel not found',
                'stop_key_set': key_set
            }

        # Try to stop locally if client is on this worker
        local_client_stopped = False
        if channel_id in proxy_server.client_managers:
            client_manager = proxy_server.client_managers[channel_id]
            with client_manager.lock:
                if client_id in client_manager.clients:
                    client_manager.remove_client(client_id)
                    local_client_stopped = True
                    logger.info(f"Client {client_id} stopped locally on channel {channel_id}")

        # If client wasn't found locally, broadcast stop event for other workers
        event_published = False
        if not local_client_stopped and proxy_server.redis_client:
            try:
                ChannelService._publish_client_stop_event(channel_id, client_id)
                event_published = True
                logger.info(f"Published stop request for client {client_id} on channel {channel_id}")
            except Exception as e:
                logger.error(f"Error publishing client stop event: {e}")

        return {
            'status': 'success',
            'message': 'Client stop request processed',
            'channel_id': channel_id,
            'client_id': client_id,
            'locally_processed': local_client_stopped,
            'stop_key_set': key_set,
            'event_published': event_published
        }

    @staticmethod
    def validate_channel_state(channel_id):
        """
        Validate if a channel is in a healthy state and has an active owner.

        Args:
            channel_id: UUID of the channel

        Returns:
            tuple: (valid, state, owner, details) - validity status, current state, owner, and diagnostic info
        """
        proxy_server = ProxyServer.get_instance()

        if not proxy_server.redis_client:
            return False, None, None, {"error": "Redis not available"}

        try:
            metadata_key = RedisKeys.channel_metadata(channel_id)
            if not proxy_server.redis_client.exists(metadata_key):
                return False, None, None, {"error": "No channel metadata"}

            metadata = proxy_server.redis_client.hgetall(metadata_key)

            # Extract state and owner
            state = metadata.get(ChannelMetadataField.STATE, 'unknown')
            owner = metadata.get(ChannelMetadataField.OWNER, 'unknown')

            # Valid states indicate channel is running properly
            valid_states = [ChannelState.ACTIVE, ChannelState.WAITING_FOR_CLIENTS, ChannelState.CONNECTING]

            if state not in valid_states:
                return False, state, owner, {"error": f"Invalid state: {state}"}

            # Check if owner is still active
            owner_heartbeat_key = RedisKeys.worker_heartbeat(owner)
            owner_alive = proxy_server.redis_client.exists(owner_heartbeat_key)

            if not owner_alive:
                return False, state, owner, {"error": "Owner not active"}

            # Check for recent activity
            last_data_key = RedisKeys.last_data(channel_id)
            last_data = proxy_server.redis_client.get(last_data_key)

            details = {
                "state": state,
                "owner": owner,
                "owner_alive": owner_alive
            }

            if last_data:
                last_data_time = float(last_data)
                data_age = time.time() - last_data_time
                details["last_data_age"] = data_age

                # If no data for too long, consider invalid
                if data_age > 30:  # 30 seconds threshold
                    return False, state, owner, {"error": f"No data for {data_age:.1f}s", **details}

            return True, state, owner, details

        except Exception as e:
            logger.error(f"Error validating channel state: {e}", exc_info=True)
            return False, None, None, {"error": f"Exception: {str(e)}"}

    # Audio fields taken from the best track. Every audio line rewrites them
    # as a set, so a field the best track lacks must be cleared, not kept. The
    # Redis field names equal the keys used in Stream.stream_stats.
    AUDIO_SUMMARY_FIELDS = (
        ChannelMetadataField.AUDIO_CODEC,
        ChannelMetadataField.SAMPLE_RATE,
        ChannelMetadataField.AUDIO_CHANNELS,
        ChannelMetadataField.AUDIO_BITRATE,
        ChannelMetadataField.AUDIO_LANGUAGE,
    )

    # Audio fields dropped from the channel's Redis metadata when a new probe
    # begins, so the previous stream's audio is never shown for the next one.
    _PROBE_AUDIO_REDIS_FIELDS = AUDIO_SUMMARY_FIELDS + (
        ChannelMetadataField.AUDIO_STREAMS,
    )

    @staticmethod
    def parse_and_store_stream_info(
        channel_id,
        stream_info_line,
        stream_type="video",
        stream_id=None,
        parsed_data=None,
        persist_db=True,
        accept_language=False,
    ):
        """
        Parse stream info from FFmpeg/VLC/Streamlink logs and store in Redis/DB.

        ``parsed_data`` may be supplied by the caller to avoid parsing twice.
        When ``persist_db`` is False (FFmpeg input-phase probe lines), only Redis
        is updated. The returned dict is what the caller should flush to the DB
        once, and it contains only fields parsed on this line.

        ``accept_language`` lets a VLC ``found language`` line attach to the
        audio track just announced. See ``merge_audio_track``.
        """
        try:
            if parsed_data is None:
                parsed_data = LogParserFactory.parse(stream_type, stream_info_line)

            if not parsed_data:
                return None

            audio_fields = {}
            audio_track = parsed_data.get("audio_track")
            if stream_type in ("audio", "vlc_audio") and audio_track:
                audio_fields = ChannelService._merge_and_select_audio(
                    channel_id, audio_track, accept_language=accept_language
                )

            # Update Redis (live cards) with parsed data
            ChannelService._update_stream_info_in_redis(
                channel_id,
                parsed_data.get('video_codec'),
                parsed_data.get('resolution'),
                parsed_data.get('width'),
                parsed_data.get('height'),
                parsed_data.get('source_fps'),
                parsed_data.get('pixel_format'),
                parsed_data.get('video_bitrate'),
                audio_fields.get('audio_codec'),
                audio_fields.get('sample_rate'),
                audio_fields.get('audio_channels'),
                audio_fields.get('audio_bitrate'),
                parsed_data.get('stream_type'),
                audio_language=audio_fields.get('audio_language'),
                audio_streams=audio_fields.get('audio_streams'),
            )

            db_stats = {
                "video_codec": parsed_data.get('video_codec'),
                "resolution": parsed_data.get('resolution'),
                "source_fps": parsed_data.get('source_fps'),
                "pixel_format": parsed_data.get('pixel_format'),
                "video_bitrate": parsed_data.get('video_bitrate'),
                "stream_type": parsed_data.get('stream_type'),
            }
            db_stats.update(audio_fields)
            db_stats = {
                key: value for key, value in db_stats.items() if value is not None
            }

            if persist_db and stream_id and db_stats:
                ChannelService._update_stream_stats_in_db(stream_id, **db_stats)

            return db_stats

        except Exception as e:
            logger.debug(f"Error parsing {stream_type} stream info: {e}")
            return None

    @staticmethod
    def flush_probe_stats(stream_id, stats):
        """Write the fields gathered during one input probe (FFmpeg or VLC)."""
        if not stream_id or not stats:
            return False
        return ChannelService._update_stream_stats_in_db(stream_id, **stats)

    @staticmethod
    def _load_audio_streams(channel_id):
        """Load the in-progress audio track list from Redis."""
        try:
            proxy_server = ProxyServer.get_instance()
            if proxy_server.redis_client:
                raw = proxy_server.redis_client.hget(
                    RedisKeys.channel_metadata(channel_id),
                    ChannelMetadataField.AUDIO_STREAMS,
                )
                return decode_audio_streams(raw) or []
        except Exception as e:
            logger.debug(f"Error loading audio streams from Redis: {e}")

        return []

    @staticmethod
    def reset_audio_streams(channel_id):
        """Drop Redis audio fields when a new stream probe begins.

        Redis metadata is per channel, so without this a stream switch would
        merge the new stream's tracks into the previous stream's list.
        """
        try:
            proxy_server = ProxyServer.get_instance()
            if proxy_server.redis_client and channel_id:
                proxy_server.redis_client.hdel(
                    RedisKeys.channel_metadata(channel_id),
                    *ChannelService._PROBE_AUDIO_REDIS_FIELDS,
                )
        except Exception as e:
            logger.debug(f"Error resetting Redis audio streams: {e}")

    @staticmethod
    def _merge_and_select_audio(channel_id, audio_track, accept_language=False):
        """
        Merge one audio PID into the session list and return summary fields
        taken from the best track (richest layout, then bitrate).

        Returns an empty dict when the line produced no track (for example a
        language line with no audio track to attach it to), so nothing is
        stored for it.
        """
        tracks = merge_audio_track(
            ChannelService._load_audio_streams(channel_id),
            audio_track,
            accept_language=accept_language,
        )
        if not tracks:
            return {}
        best = select_best_audio_track(tracks)
        return {
            "audio_streams": tracks,
            "audio_codec": best.get("audio_codec"),
            "audio_channels": best.get("audio_channels"),
            "audio_bitrate": best.get("audio_bitrate"),
            "sample_rate": best.get("sample_rate"),
            "audio_language": best.get("audio_language"),
        }

    @staticmethod
    def _update_stream_info_in_redis(
        channel_id,
        codec,
        resolution,
        width,
        height,
        fps,
        pixel_format,
        video_bitrate,
        audio_codec=None,
        sample_rate=None,
        channels=None,
        audio_bitrate=None,
        input_format=None,
        audio_language=None,
        audio_streams=None,
    ):
        """Update stream info in Redis metadata"""
        try:
            proxy_server = ProxyServer.get_instance()
            if not proxy_server.redis_client:
                return False

            metadata_key = RedisKeys.channel_metadata(channel_id)
            update_data = {
                ChannelMetadataField.STREAM_INFO_UPDATED: str(time.time())
            }

            # Video info
            if codec is not None:
                update_data[ChannelMetadataField.VIDEO_CODEC] = str(codec)

            if resolution is not None:
                update_data[ChannelMetadataField.RESOLUTION] = str(resolution)

            if width is not None:
                update_data[ChannelMetadataField.WIDTH] = str(width)

            if height is not None:
                update_data[ChannelMetadataField.HEIGHT] = str(height)

            if fps is not None:
                update_data[ChannelMetadataField.SOURCE_FPS] = str(round(fps, 2))

            if pixel_format is not None:
                update_data[ChannelMetadataField.PIXEL_FORMAT] = str(pixel_format)

            if video_bitrate is not None:
                update_data[ChannelMetadataField.VIDEO_BITRATE] = str(round(video_bitrate, 1))

            # Audio info (summary = best track; audio_streams keeps every PID)
            audio_summary = {
                ChannelMetadataField.AUDIO_CODEC: audio_codec,
                ChannelMetadataField.SAMPLE_RATE: sample_rate,
                ChannelMetadataField.AUDIO_CHANNELS: channels,
                ChannelMetadataField.AUDIO_BITRATE: (
                    None if audio_bitrate is None else round(audio_bitrate, 1)
                ),
                ChannelMetadataField.AUDIO_LANGUAGE: audio_language,
            }
            for field, value in audio_summary.items():
                if value is not None:
                    update_data[field] = str(value)

            if audio_streams is not None:
                update_data[ChannelMetadataField.AUDIO_STREAMS] = json.dumps(audio_streams)
                # The summary is rewritten as a set from the current best
                # track. Clear what it lacks so a previous best track's
                # language or codec cannot linger beside the new one.
                stale_fields = [
                    field for field, value in audio_summary.items() if value is None
                ]
                if stale_fields:
                    proxy_server.redis_client.hdel(metadata_key, *stale_fields)

            if input_format is not None:
                update_data[ChannelMetadataField.STREAM_TYPE] = str(input_format)

            proxy_server.redis_client.hset(metadata_key, mapping=update_data)
            return True

        except Exception as e:
            logger.error(f"Error updating stream info in Redis: {e}")
            return False

    @staticmethod
    def _update_stream_stats_in_db(stream_id, **stats):
        """Update stream stats in database"""
        try:
            from apps.channels.models import Stream
            from django.utils import timezone

            stream = Stream.objects.get(id=stream_id)

            # Get existing stats or create new dict
            current_stats = dict(stream.stream_stats or {})

            # Update with new stats
            for key, value in stats.items():
                if value is not None:
                    current_stats[key] = value

            # When a full audio_streams list is written, drop summary keys the
            # best track did not provide so stale values cannot linger.
            if "audio_streams" in stats:
                for key in ChannelService.AUDIO_SUMMARY_FIELDS:
                    if stats.get(key) is None:
                        current_stats.pop(key, None)

            # Save updated stats and timestamp
            stream.stream_stats = current_stats
            stream.stream_stats_updated_at = timezone.now()
            stream.save(update_fields=['stream_stats', 'stream_stats_updated_at'])

            logger.debug(f"Updated stream stats in database for stream {stream_id}: {stats}")
            return True

        except Exception as e:
            logger.error(f"Error updating stream stats in database for stream {stream_id}: {e}")
            return False

        finally:
            # Release geventpool checkout after ORM.
            close_old_connections()

    # Helper methods for Redis operations

    @staticmethod
    def _update_channel_metadata(
        channel_id, url, user_agent=None, stream_id=None, m3u_profile_id=None,
        stream_name=None, switch_reason=None, manager=None,
    ):
        """Update channel metadata in Redis.

        Writes nothing if manager, the channel's StreamManager, is stopping.
        """
        try:
            proxy_server = ProxyServer.get_instance()

            if not proxy_server.redis_client:
                return False

            metadata_key = RedisKeys.channel_metadata(channel_id)

            # First check if the key exists and what type it is
            key_type = proxy_server.redis_client.type(metadata_key)
            logger.debug(f"Redis key {metadata_key} is of type: {key_type}")

            # Build metadata update dict
            metadata = {ChannelMetadataField.URL: url}
            if user_agent:
                metadata[ChannelMetadataField.USER_AGENT] = user_agent
            if stream_id:
                metadata[ChannelMetadataField.STREAM_ID] = str(stream_id)
                if not stream_name:
                    try:
                        from apps.channels.models import Stream
                        stream_name = Stream.objects.filter(id=stream_id).values_list('name', flat=True).first()
                    except Exception as e:
                        logger.warning(f"Failed to update stream name in Redis for stream {stream_id}: {e}")
                if stream_name:
                    metadata[ChannelMetadataField.STREAM_NAME] = stream_name
            if m3u_profile_id:
                metadata[ChannelMetadataField.M3U_PROFILE] = str(m3u_profile_id)

            # Also update the stream switch time field
            metadata[ChannelMetadataField.STREAM_SWITCH_TIME] = str(time.time())
            if switch_reason:
                metadata[ChannelMetadataField.STREAM_SWITCH_REASON] = switch_reason

            # The reads above yield, so a stop may have started since. Its
            # cleanup removes these keys.
            if manager is not None and manager.stopping:
                return False

            # Use the appropriate method based on the key type
            if key_type == 'hash':
                proxy_server.redis_client.hset(metadata_key, mapping=metadata)
            elif key_type == 'none':  # Key doesn't exist yet
                proxy_server.redis_client.hset(metadata_key, mapping=metadata)
            else:
                # If key exists with wrong type, delete it and recreate
                proxy_server.redis_client.delete(metadata_key)
                proxy_server.redis_client.hset(metadata_key, mapping=metadata)

            logger.debug(f"Updated metadata for channel {channel_id} in Redis")
            return True
        finally:
            close_old_connections()

    @staticmethod
    def _publish_stream_switch_event(channel_id, new_url, user_agent=None, stream_id=None, m3u_profile_id=None, stream_name=None, switch_id=None):
        """Publish a stream switch event to Redis pubsub"""
        proxy_server = ProxyServer.get_instance()

        if not proxy_server.redis_client:
            return False

        switch_request = {
            "event": EventType.STREAM_SWITCH,
            "channel_id": str(channel_id),
            "url": new_url,
            "user_agent": user_agent,
            "stream_id": stream_id,
            "m3u_profile_id": m3u_profile_id,
            "stream_name": stream_name,
            "switch_id": switch_id,
            "requester": proxy_server.worker_id,
            "timestamp": time.time()
        }

        proxy_server.redis_client.publish(
            RedisKeys.events_channel(channel_id),
            json.dumps(switch_request)
        )

        return True

    @staticmethod
    def _publish_channel_stop_event(channel_id):
        """Publish a channel stop event to Redis pubsub"""
        proxy_server = ProxyServer.get_instance()

        if not proxy_server.redis_client:
            return False

        stop_request = {
            "event": EventType.CHANNEL_STOP,
            "channel_id": str(channel_id),
            "requester_worker_id": proxy_server.worker_id,
            "timestamp": time.time()
        }

        proxy_server.redis_client.publish(
            RedisKeys.events_channel(channel_id),
            json.dumps(stop_request)
        )

        logger.info(f"Published channel stop event for {channel_id}")
        return True

    @staticmethod
    def _publish_client_stop_event(channel_id, client_id):
        """Publish a client stop event to Redis pubsub"""
        proxy_server = ProxyServer.get_instance()

        if not proxy_server.redis_client:
            return False

        stop_request = {
            "event": EventType.CLIENT_STOP,
            "channel_id": str(channel_id),
            "client_id": client_id,
            "requester_worker_id": proxy_server.worker_id,
            "timestamp": time.time()
        }

        proxy_server.redis_client.publish(
            RedisKeys.events_channel(channel_id),
            json.dumps(stop_request)
        )
        return True

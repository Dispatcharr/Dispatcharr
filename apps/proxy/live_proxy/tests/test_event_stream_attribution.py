"""Live-proxy runtime events must say which stream they relate to.

channel_buffering, channel_failover, channel_reconnect, channel_error and
stream_switch are logged from the StreamManager, which already tracks
current_stream_id. These tests pin the attribution fields on each event and
the reason recorded for stream switches.
"""
import threading
from unittest.mock import ANY, MagicMock, patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.constants import ChannelMetadataField
from apps.proxy.live_proxy.input.manager import StreamManager
from apps.proxy.live_proxy.redis_keys import RedisKeys
from apps.proxy.live_proxy.tests.test_buffering_state_recovery import (
    CHANNEL_ID,
    _DictRedis,
    _make_stream_manager,
)


def _calls_for(mock_log, event_type):
    return [c for c in mock_log.call_args_list if c.args and c.args[0] == event_type]


class BufferingEventAttributionTests(SimpleTestCase):
    def test_buffering_start_names_current_stream(self):
        sm = _make_stream_manager(_DictRedis())
        sm.buffering = False
        sm.buffering_start_time = None
        sm.current_stream_id = 100

        with patch("apps.proxy.live_proxy.input.manager.log_system_event") as mock_log:
            sm._update_buffering_state(True, speed=0.5)

        (call,) = _calls_for(mock_log, "channel_buffering")
        self.assertEqual(call.kwargs["channel_id"], CHANNEL_ID)
        self.assertEqual(call.kwargs["stream_id"], 100)
        self.assertEqual(call.kwargs["speed"], 0.5)

    def test_buffering_start_includes_empty_for_and_speed_context(self):
        sm = _make_stream_manager(_DictRedis())
        sm.buffering = False
        sm.buffering_start_time = None
        sm.current_stream_id = 100

        with patch("apps.proxy.live_proxy.input.manager.log_system_event") as mock_log:
            sm._update_buffering_state(True, speed=0.94, empty_for=1.18)

        (call,) = _calls_for(mock_log, "channel_buffering")
        self.assertEqual(call.kwargs["speed"], 0.94)
        self.assertEqual(call.kwargs["empty_for"], 1.18)
        self.assertNotIn("since_last_buffering", call.kwargs)

    def test_since_last_buffering_is_set_on_a_second_trip_for_the_same_stream(self):
        sm = _make_stream_manager(_DictRedis())
        sm.buffering = False
        sm.buffering_start_time = None
        sm.current_stream_id = 100
        clock = [1_000.0]

        with patch("apps.proxy.live_proxy.input.manager.time") as mock_time, patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            mock_time.time.side_effect = lambda: clock[0]
            sm._update_buffering_state(True, speed=0.8, empty_for=1.0)
            sm.buffering = False
            sm.buffering_start_time = None
            clock[0] = 1_045.5
            sm._update_buffering_state(True, speed=0.7, empty_for=1.25)

        calls = _calls_for(mock_log, "channel_buffering")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("since_last_buffering", calls[0].kwargs)
        self.assertEqual(calls[1].kwargs["since_last_buffering"], 45.5)
        self.assertEqual(calls[1].kwargs["empty_for"], 1.25)
        self.assertEqual(calls[1].kwargs["speed"], 0.7)

    def test_since_last_buffering_is_omitted_when_the_stream_changed(self):
        sm = _make_stream_manager(_DictRedis())
        sm.buffering = False
        sm.buffering_start_time = None
        sm.current_stream_id = 100

        with patch("apps.proxy.live_proxy.input.manager.log_system_event") as mock_log:
            sm._update_buffering_state(True, speed=0.8)
            sm.buffering = False
            sm.buffering_start_time = None
            sm.current_stream_id = 200
            sm._update_buffering_state(True, speed=0.9)

        calls = _calls_for(mock_log, "channel_buffering")
        self.assertNotIn("since_last_buffering", calls[1].kwargs)

    def test_buffering_timeout_failover_names_failed_and_new_stream(self):
        sm = _make_stream_manager(_DictRedis())
        sm.current_stream_id = 100

        def fake_switch(reason=None, previous_stream_info=None):
            previous_stream_info.update(stream_name="Feed A", provider_name="Provider")
            sm.current_stream_id = 200
            return True

        with patch.object(
            StreamManager, "_try_next_stream", side_effect=fake_switch
        ) as try_next, patch(
            "apps.proxy.live_proxy.input.manager.time"
        ) as mock_time, patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            mock_time.time.return_value = 10.0
            sm._update_buffering_state(True, speed=0.5)

        self.assertEqual(try_next.call_args.kwargs["reason"], "buffering_timeout")
        (call,) = _calls_for(mock_log, "channel_failover")
        self.assertEqual(call.kwargs["channel_id"], CHANNEL_ID)
        self.assertEqual(call.kwargs["previous_stream_id"], 100)
        self.assertEqual(call.kwargs["previous_stream_name"], "Feed A")
        self.assertEqual(call.kwargs["previous_provider_name"], "Provider")
        self.assertEqual(call.kwargs["stream_id"], 200)
        self.assertEqual(call.kwargs["reason"], "buffering_timeout")
        self.assertEqual(call.kwargs["duration"], 10.0)
        self.assertEqual(_calls_for(mock_log, "channel_error"), [])

    def test_failover_omits_previous_names_when_stalled_stream_not_captured(self):
        sm = _make_stream_manager(_DictRedis())
        sm.current_stream_id = 100

        def fake_switch(reason=None, previous_stream_info=None):
            sm.current_stream_id = 200
            return True

        with patch.object(
            StreamManager, "_try_next_stream", side_effect=fake_switch
        ), patch("apps.proxy.live_proxy.input.manager.time") as mock_time, patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            mock_time.time.return_value = 10.0
            sm._update_buffering_state(True, speed=0.5)

        (call,) = _calls_for(mock_log, "channel_failover")
        self.assertEqual(call.kwargs["previous_stream_id"], 100)
        self.assertNotIn("previous_stream_name", call.kwargs)
        self.assertNotIn("previous_provider_name", call.kwargs)

    @patch.object(StreamManager, "_try_next_stream", return_value=False)
    def test_buffering_timeout_without_switch_logs_error_against_stalled_stream(
        self, _try_next
    ):
        sm = _make_stream_manager(_DictRedis())
        sm.current_stream_id = 100

        with patch("apps.proxy.live_proxy.input.manager.time") as mock_time, patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            mock_time.time.return_value = 10.0
            sm._update_buffering_state(True, speed=0.5)

        (call,) = _calls_for(mock_log, "channel_error")
        self.assertEqual(call.kwargs["channel_id"], CHANNEL_ID)
        self.assertEqual(call.kwargs["stream_id"], 100)
        self.assertEqual(call.kwargs["error_type"], "buffering_timeout")
        self.assertEqual(_calls_for(mock_log, "stream_switch"), [])
        self.assertEqual(_calls_for(mock_log, "channel_failover"), [])
        self.assertTrue(sm.buffering)

    @patch.object(StreamManager, "_try_next_stream", return_value=False)
    def test_buffering_timeout_error_is_logged_once_per_stall(self, try_next):
        sm = _make_stream_manager(_DictRedis())
        sm.current_stream_id = 100
        clock = [10.0]

        with patch("apps.proxy.live_proxy.input.manager.time") as mock_time, patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            mock_time.time.side_effect = lambda: clock[0]

            sm._update_buffering_state(True, speed=0.5)
            clock[0] = 11.0
            sm._update_buffering_state(True, speed=0.5)
            clock[0] = 11.5
            sm._update_buffering_state(True, speed=0.5)
            self.assertEqual(len(_calls_for(mock_log, "channel_error")), 1)
            # The 11.5 line falls inside the retry window opened by the 11.0 attempt.
            self.assertEqual(try_next.call_count, 2)

            clock[0] = 12.0
            sm._update_buffering_state(False, speed=1.0)
            self.assertFalse(sm.buffering)
            clock[0] = 13.0
            sm._update_buffering_state(True, speed=0.5)
            clock[0] = 15.0
            sm._update_buffering_state(True, speed=0.5)

        errors = _calls_for(mock_log, "channel_error")
        self.assertEqual(len(errors), 2)
        for call in errors:
            self.assertEqual(call.kwargs["stream_id"], 100)
            self.assertEqual(call.kwargs["error_type"], "buffering_timeout")

    @patch.object(StreamManager, "_try_next_stream", return_value=False)
    def test_buffering_timeout_error_fires_again_for_new_stream(self, _try_next):
        sm = _make_stream_manager(_DictRedis())
        sm.current_stream_id = 100
        clock = [10.0]

        with patch("apps.proxy.live_proxy.input.manager.time") as mock_time, patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            mock_time.time.side_effect = lambda: clock[0]

            sm._update_buffering_state(True, speed=0.5)
            self.assertEqual(len(_calls_for(mock_log, "channel_error")), 1)
            self.assertEqual(sm.buffering_timeout_error_stream_id, 100)

            sm.current_stream_id = 200
            sm.buffering_start_time = 0.0
            clock[0] = 11.0
            sm._update_buffering_state(True, speed=0.5)

        errors = _calls_for(mock_log, "channel_error")
        self.assertEqual([c.kwargs["stream_id"] for c in errors], [100, 200])
        self.assertEqual(sm.buffering_timeout_error_stream_id, 200)

    @patch.object(StreamManager, "_try_next_stream", return_value=False)
    def test_buffering_timeout_error_logs_once_when_stream_id_is_missing(
        self, _try_next
    ):
        sm = _make_stream_manager(_DictRedis())
        sm.current_stream_id = None
        clock = [10.0]

        with patch("apps.proxy.live_proxy.input.manager.time") as mock_time, patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            mock_time.time.side_effect = lambda: clock[0]
            sm._update_buffering_state(True, speed=0.5)
            clock[0] = 11.0
            sm._update_buffering_state(True, speed=0.5)

        errors = _calls_for(mock_log, "channel_error")
        self.assertEqual(len(errors), 1)
        self.assertNotIn("stream_id", errors[0].kwargs)
        self.assertEqual(errors[0].kwargs["error_type"], "buffering_timeout")


def _make_switchable_manager(current_stream_id=100, url="http://current", redis_client=None):
    sm = StreamManager.__new__(StreamManager)
    sm.channel_id = CHANNEL_ID
    sm.channel_name = "Test Channel"
    sm.url = url
    sm._switch_lock = threading.RLock()
    sm.user_agent = "ua"
    sm.transcode = False
    sm.socket = None
    sm.connected = True
    sm.running = True
    sm.stopping = False
    sm.current_stream_id = current_stream_id
    sm.tried_stream_ids = {current_stream_id} if current_stream_id else set()
    sm.url_switching = False
    sm.url_switch_start_time = None
    sm.url_switch_timeout = 20
    sm.buffering = False
    sm.buffering_start_time = None
    sm._smoothed_output_bitrate = None
    sm._last_bitrate_db_save_time = 0
    sm._bitrate_warmup_samples = 10
    sm._had_successful_connection = True
    sm._failover_rotation_passes = 0
    sm._rotation_cooldown_until = None
    sm._startup_failover_exhausted = False
    sm._connection_awaiting_data = False
    sm.buffering_timeout_error_stream_id = StreamManager._NO_BUFFERING_TIMEOUT_ERROR
    sm._init_ingest_lag_state()
    sm.buffer = MagicMock()
    sm.buffer.redis_client = redis_client if redis_client is not None else _DictRedis()
    sm.buffer.channel_id = CHANNEL_ID
    sm.buffer.mark_discontinuity = MagicMock()
    return sm


STREAM_INFO = {
    "url": "http://next",
    "user_agent": "ua",
    "transcode": False,
    "stream_profile": 1,
    "stream_name": "Feed B",
}


class StreamSwitchEventAttributionTests(SimpleTestCase):
    @patch.object(StreamManager, "_clear_connection_failure_history")
    @patch.object(StreamManager, "_close_connection")
    @patch("apps.channels.models.Channel.objects")
    def test_manual_switch_reads_previous_name_from_metadata_hash(
        self, channel_objects, _close, _clear
    ):
        redis = MagicMock()
        redis.hget.return_value = b"Feed A"
        sm = _make_switchable_manager(current_stream_id=100, redis_client=redis)

        with patch("django.db.connection"), patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            self.assertTrue(sm.update_url("http://next", 200, 7, reason="manual"))

        redis.hget.assert_called_once_with(
            RedisKeys.channel_metadata(CHANNEL_ID), ChannelMetadataField.STREAM_NAME
        )
        (call,) = _calls_for(mock_log, "stream_switch")
        self.assertEqual(call.kwargs["channel_id"], CHANNEL_ID)
        self.assertEqual(call.kwargs["previous_stream_id"], 100)
        self.assertEqual(call.kwargs["previous_stream_name"], "Feed A")
        self.assertNotIn("previous_provider_name", call.kwargs)
        self.assertEqual(call.kwargs["stream_id"], 200)
        self.assertEqual(call.kwargs["reason"], "manual")
        self.assertEqual(sm.current_stream_id, 200)

    @patch.object(StreamManager, "_clear_connection_failure_history")
    @patch.object(StreamManager, "_close_connection")
    @patch("apps.channels.models.Channel.objects")
    def test_update_url_prefers_supplied_previous_names(self, channel_objects, _close, _clear):
        redis = MagicMock()
        sm = _make_switchable_manager(current_stream_id=100, redis_client=redis)

        with patch("django.db.connection"), patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            sm.update_url(
                "http://next", 200, 7, reason="buffering_timeout",
                previous_stream_name="Feed A", previous_provider_name="Provider",
            )

        redis.hget.assert_not_called()
        (call,) = _calls_for(mock_log, "stream_switch")
        self.assertEqual(call.kwargs["previous_stream_name"], "Feed A")
        self.assertEqual(call.kwargs["previous_provider_name"], "Provider")

    @patch("apps.proxy.live_proxy.input.manager.get_stream_info_for_switch", return_value=STREAM_INFO)
    @patch("apps.proxy.live_proxy.input.manager.get_alternate_streams")
    @patch.object(StreamManager, "update_url", return_value=True)
    @patch("apps.channels.models.Channel.objects")
    def test_try_next_stream_passes_skipped_stream_names_and_records_reason(
        self, _channel_objects, mock_update, mock_alts, _mock_info
    ):
        sm = _make_switchable_manager(current_stream_id=100)

        def alternates(channel_id, current_stream_id, current_stream_info=None, channel=None):
            current_stream_info.update(stream_name="Feed A", provider_name="Provider")
            return [{"stream_id": 200, "profile_id": 7}]

        mock_alts.side_effect = alternates

        self.assertTrue(sm._try_next_stream(reason="buffering_timeout"))

        mock_update.assert_called_once_with(
            "http://next", 200, 7, reason="buffering_timeout",
            previous_stream_name="Feed A", previous_provider_name="Provider",
            channel=ANY,
        )
        metadata = sm.buffer.redis_client.hashes[RedisKeys.channel_metadata(CHANNEL_ID)]
        self.assertEqual(metadata[ChannelMetadataField.STREAM_SWITCH_REASON], "buffering_timeout")
        self.assertEqual(metadata[ChannelMetadataField.STREAM_ID], "200")
        self.assertEqual(metadata[ChannelMetadataField.STREAM_NAME], "Feed B")

    @patch("apps.proxy.live_proxy.input.manager.get_stream_info_for_switch", return_value=STREAM_INFO)
    @patch("apps.proxy.live_proxy.input.manager.get_alternate_streams")
    @patch.object(StreamManager, "update_url", return_value=True)
    @patch("apps.channels.models.Channel.objects")
    def test_try_next_stream_records_unknown_when_reason_omitted(
        self, _channel_objects, mock_update, mock_alts, _mock_info
    ):
        sm = _make_switchable_manager(current_stream_id=100)
        mock_alts.return_value = [{"stream_id": 200, "profile_id": 7}]

        self.assertTrue(sm._try_next_stream())

        metadata = sm.buffer.redis_client.hashes[RedisKeys.channel_metadata(CHANNEL_ID)]
        self.assertEqual(metadata[ChannelMetadataField.STREAM_SWITCH_REASON], "unknown")

    @patch.object(StreamManager, "_clear_connection_failure_history")
    @patch.object(StreamManager, "_close_connection")
    @patch("apps.channels.models.Channel.objects")
    def test_stream_switch_omits_previous_names_when_unavailable(
        self, channel_objects, _close, _clear
    ):
        redis = MagicMock()
        redis.hget.return_value = None
        sm = _make_switchable_manager(current_stream_id=100, redis_client=redis)

        with patch("django.db.connection"), patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            self.assertTrue(sm.update_url("http://next", 200, 7, reason="manual"))

        (call,) = _calls_for(mock_log, "stream_switch")
        self.assertEqual(call.kwargs["previous_stream_id"], 100)
        self.assertNotIn("previous_stream_name", call.kwargs)
        self.assertNotIn("previous_provider_name", call.kwargs)

    @patch.object(StreamManager, "_clear_connection_failure_history")
    @patch.object(StreamManager, "_close_connection")
    @patch("apps.channels.models.Channel.objects")
    def test_update_url_without_reason_logs_unknown(
        self, channel_objects, _close, _clear
    ):
        sm = _make_switchable_manager(current_stream_id=100)

        with patch("django.db.connection"), patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ) as mock_log:
            self.assertTrue(sm.update_url("http://next", 200, 7))

        (call,) = _calls_for(mock_log, "stream_switch")
        self.assertEqual(call.kwargs["reason"], "unknown")
        self.assertIs(
            sm.buffering_timeout_error_stream_id,
            StreamManager._NO_BUFFERING_TIMEOUT_ERROR,
        )

    @patch.object(StreamManager, "_clear_connection_failure_history")
    @patch.object(StreamManager, "_close_connection")
    @patch("apps.channels.models.Channel.objects")
    def test_update_url_clears_buffering_timeout_error_guard_for_new_stream(
        self, channel_objects, _close, _clear
    ):
        sm = _make_switchable_manager(current_stream_id=100)
        sm.buffering_timeout_error_stream_id = 100

        with patch("django.db.connection"), patch(
            "apps.proxy.live_proxy.input.manager.log_system_event"
        ):
            self.assertTrue(sm.update_url("http://next", 200, 7, reason="manual"))

        self.assertIs(
            sm.buffering_timeout_error_stream_id,
            StreamManager._NO_BUFFERING_TIMEOUT_ERROR,
        )

    @patch.object(StreamManager, "_try_next_stream", return_value=True)
    def test_cooldown_wrapper_propagates_reason(self, mock_try_next):
        sm = _make_switchable_manager(current_stream_id=100)

        self.assertTrue(sm._try_next_stream_with_cooldown(reason="health_monitor"))

        mock_try_next.assert_called_once_with(reason="health_monitor")


class AlternateStreamSkipTests(SimpleTestCase):
    @patch("apps.proxy.live_proxy.url_utils.close_old_connections")
    @patch("core.utils.RedisClient.get_client", return_value=None)
    @patch("apps.channels.models.Stream.objects")
    @patch("apps.proxy.live_proxy.url_utils.Channel.objects")
    def test_skip_captures_current_stream_name_and_provider(
        self, channel_objects, stream_objects, _redis, _close
    ):
        current = MagicMock()
        current.id = 100
        current.name = "Feed A"
        current.m3u_account.name = "Provider A"

        profile = MagicMock()
        profile.id = 7
        profile.is_default = True
        alternate = MagicMock()
        alternate.id = 200
        alternate.name = "Feed B"
        alternate.m3u_account.is_active = True
        alternate.m3u_account.profiles.select_related.return_value.filter.return_value = [
            profile
        ]

        streams_qs = MagicMock()
        streams_qs.__iter__ = lambda self: iter([current, alternate])
        channel = MagicMock()
        channel.streams.select_related.return_value.order_by.return_value = streams_qs
        channel_objects.filter.return_value.first.return_value = channel

        from apps.proxy.live_proxy.url_utils import get_alternate_streams

        info = {}
        result = get_alternate_streams(CHANNEL_ID, current_stream_id=100, current_stream_info=info)

        self.assertEqual([s["stream_id"] for s in result], [200])
        self.assertEqual(info, {"stream_name": "Feed A", "provider_name": "Provider A"})
        channel.streams.select_related.assert_called_once_with("m3u_account")
        stream_objects.get.assert_not_called()
        stream_objects.filter.assert_not_called()

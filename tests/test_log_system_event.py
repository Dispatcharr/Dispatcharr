"""Tests for log_system_event: queued writes, Connect/plugin dispatch, DB cleanup."""

from unittest.mock import MagicMock, patch

import gevent
from django.test import SimpleTestCase

from core import utils
from core.utils import _SystemEvent


class LogSystemEventDispatchTests(SimpleTestCase):
    @patch("django.db.close_old_connections")
    @patch("core.utils._dispatch_system_event_integrations")
    @patch("core.models.SystemEvent.objects")
    @patch("core.models.CoreSettings.objects")
    def test_log_system_event_dispatches_integrations_and_closes_db(
        self, mock_core_settings, mock_system_event, mock_dispatch, mock_close
    ):
        mock_system_event.count.return_value = 1
        mock_core_settings.filter.return_value.first.return_value = None

        from core.utils import log_system_event

        # Inline write on a patched process: the writer path is covered below.
        with patch(
            "core.utils._system_events_use_gevent_writer", return_value=False
        ), patch("core.utils._is_gevent_monkey_patched", return_value=True):
            log_system_event("channel_start", channel_id="abc", channel_name="Test")

        mock_system_event.create.assert_called_once()
        mock_dispatch.assert_called_once_with(
            "channel_start",
            channel_id="abc",
            channel_name="Test",
        )
        mock_close.assert_called_once()

    @patch("django.db.close_old_connections")
    @patch("apps.connect.utils.trigger_event")
    def test_integration_dispatch_closes_db_on_sync_path(
        self, mock_trigger, mock_close
    ):
        from core.utils import _dispatch_system_event_integrations

        with patch("core.utils._should_use_sync_websocket_send", return_value=True):
            _dispatch_system_event_integrations("client_connect", channel_id="abc")

        mock_trigger.assert_called_once()
        mock_close.assert_called_once()

    @patch("core.utils.dispatch_event_system")
    def test_integration_dispatch_spawns_on_gevent_uwsgi(
        self, mock_dispatch
    ):
        from core.utils import _dispatch_system_event_integrations

        with patch("core.utils._should_use_sync_websocket_send", return_value=False), patch(
            "core.utils._is_gevent_monkey_patched", return_value=True
        ), patch("gevent.spawn") as mock_spawn:
            _dispatch_system_event_integrations("channel_stop", channel_id="abc")

        mock_spawn.assert_called_once()
        mock_dispatch.assert_not_called()


class SystemEventsUseWriterTests(SimpleTestCase):
    def _decide(self, patched, celery):
        with patch("core.utils._is_gevent_monkey_patched", return_value=patched), patch(
            "core.utils._is_celery_worker_context", return_value=celery
        ):
            return utils._system_events_use_gevent_writer()

    def test_uwsgi_gevent_worker_uses_writer(self):
        self.assertTrue(self._decide(patched=True, celery=False))

    def test_celery_worker_with_inherited_patching_writes_inline(self):
        # A greenlet queued without a running hub would never be written.
        self.assertFalse(self._decide(patched=True, celery=True))

    def test_unpatched_process_writes_inline(self):
        self.assertFalse(self._decide(patched=False, celery=False))
        self.assertFalse(self._decide(patched=False, celery=True))


class SystemEventWriterTests(SimpleTestCase):
    """Queued path: the caller returns immediately and one writer drains in order."""

    def setUp(self):
        # Fresh writer per test so no queue or greenlet leaks between tests.
        self.writer = utils._SystemEventWriter()
        patcher = patch.object(utils, "_system_event_writer", self.writer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._stop_writer)

        use_writer = patch.object(
            utils, "_system_events_use_gevent_writer", return_value=True
        )
        use_writer.start()
        self.addCleanup(use_writer.stop)

    def _stop_writer(self):
        if self.writer._greenlet is not None:
            self.writer._greenlet.kill(block=True)

    @staticmethod
    def _log(event_type="channel_start", **kwargs):
        utils.log_system_event(event_type, **kwargs)

    def test_event_is_queued_and_written_after_the_caller_returns(self):
        with patch.object(utils, "_write_system_events") as write:
            self._log(channel_id="abc", channel_name="CNN", stream_id=7)

            write.assert_not_called()
            gevent.sleep(0.05)

        write.assert_called_once_with(
            [_SystemEvent("channel_start", "abc", "CNN", {"stream_id": 7})]
        )

    def test_events_logged_together_are_written_in_order_as_one_batch(self):
        batches = []
        with patch.object(
            utils, "_write_system_events", side_effect=batches.append
        ):
            for n in range(3):
                self._log(f"event_{n}")
            gevent.sleep(0.05)

        self.assertEqual(
            [[e.event_type for e in batch] for batch in batches],
            [["event_0", "event_1", "event_2"]],
        )

    def test_batch_size_is_capped(self):
        batches = []
        with patch.object(utils, "_SYSTEM_EVENT_BATCH_SIZE", 2), patch.object(
            utils, "_write_system_events", side_effect=batches.append
        ):
            for n in range(5):
                self._log(f"event_{n}")
            gevent.sleep(0.05)

        self.assertEqual([len(batch) for batch in batches], [2, 2, 1])
        self.assertEqual(
            [e.event_type for batch in batches for e in batch],
            [f"event_{n}" for n in range(5)],
        )

    def test_details_are_snapshotted_when_the_event_is_logged(self):
        details = {"streams": [1, 2]}
        with patch.object(utils, "_write_system_events") as write:
            self._log(**details)
            details["streams"].append(3)
            gevent.sleep(0.05)

        queued = write.call_args.args[0][0]
        self.assertEqual(queued.details, {"streams": [1, 2]})

    def test_full_queue_drops_events_without_blocking_the_caller(self):
        written = []
        with patch.object(utils, "_SYSTEM_EVENT_QUEUE_SIZE", 2), patch.object(
            utils, "_write_system_events", side_effect=written.extend
        ):
            with self.assertLogs("core.utils", level="WARNING") as logs:
                for n in range(5):
                    self._log(f"event_{n}")
            gevent.sleep(0.05)

        self.assertEqual([e.event_type for e in written], ["event_0", "event_1"])
        self.assertIn("dropped", logs.output[0])

    def test_writer_keeps_running_after_a_failed_write(self):
        written = []

        def flaky(batch):
            if not written:
                written.append("failed")
                raise RuntimeError("boom")
            written.extend(e.event_type for e in batch)

        with patch.object(utils, "_write_system_events", side_effect=flaky):
            self._log("first")
            gevent.sleep(0.05)
            self._log("second")
            gevent.sleep(0.05)

        self.assertEqual(written, ["failed", "second"])
        self.assertFalse(self.writer._greenlet.dead)

    def test_a_forked_process_starts_its_own_queue_and_writer(self):
        with patch.object(utils, "_write_system_events"):
            self._log("before_fork")
            parent_queue, parent_greenlet = self.writer._queue, self.writer._greenlet

            self.writer._pid = -1  # pretend the writer state came from the parent
            self._log("after_fork")

            self.assertIsNot(self.writer._queue, parent_queue)
            self.assertIsNot(self.writer._greenlet, parent_greenlet)
            parent_greenlet.kill(block=True)

    def test_a_dead_writer_is_restarted_by_the_next_event(self):
        with patch.object(utils, "_write_system_events") as write:
            self._log("first")
            gevent.sleep(0.01)
            self.writer._greenlet.kill(block=True)

            self._log("second")
            gevent.sleep(0.05)

        self.assertEqual(
            [call.args[0][0].event_type for call in write.call_args_list],
            ["first", "second"],
        )

    def test_queueing_failure_falls_back_to_an_inline_write(self):
        with patch.object(self.writer, "submit", side_effect=RuntimeError("no hub")), patch.object(
            utils, "_write_system_events"
        ) as write:
            self._log("channel_start", channel_id="abc")

        write.assert_called_once_with(
            [_SystemEvent("channel_start", "abc", None, {})]
        )


class SystemEventInlineTests(SimpleTestCase):
    def test_inline_context_writes_before_returning_and_starts_no_writer(self):
        writer = utils._SystemEventWriter()
        with patch.object(utils, "_system_event_writer", writer), patch.object(
            utils, "_system_events_use_gevent_writer", return_value=False
        ), patch.object(utils, "_write_system_events") as write:
            utils.log_system_event("login_failed", user="admin")

        write.assert_called_once_with(
            [_SystemEvent("login_failed", None, None, {"user": "admin"})]
        )
        self.assertIsNone(writer._queue)
        self.assertIsNone(writer._greenlet)


class WriteSystemEventsTests(SimpleTestCase):
    def setUp(self):
        self.first = _SystemEvent("channel_start", "abc", "A", {"n": 1})
        self.second = _SystemEvent("channel_stop", "def", "B", {"n": 2})

    @patch("core.utils._trim_system_events")
    @patch("core.utils._dispatch_system_event_integrations")
    @patch("core.utils._insert_system_events")
    def test_only_stored_events_are_dispatched_and_history_is_trimmed_once(
        self, mock_insert, mock_dispatch, mock_trim
    ):
        mock_insert.return_value = [self.second]

        utils._write_system_events([self.first, self.second])

        mock_dispatch.assert_called_once_with(
            "channel_stop", channel_id="def", channel_name="B", n=2
        )
        mock_trim.assert_called_once_with()

    @patch("core.utils._trim_system_events")
    @patch("core.utils._dispatch_system_event_integrations")
    @patch("core.utils._insert_system_events", return_value=[])
    def test_nothing_is_dispatched_or_trimmed_when_nothing_was_stored(
        self, _insert, mock_dispatch, mock_trim
    ):
        utils._write_system_events([self.first])

        mock_dispatch.assert_not_called()
        mock_trim.assert_not_called()

    @patch("django.db.close_old_connections")
    @patch("core.utils._insert_system_events", side_effect=RuntimeError("db down"))
    def test_database_failure_is_contained_and_connections_are_released(
        self, _insert, mock_close
    ):
        with patch("core.utils._is_gevent_monkey_patched", return_value=True):
            with self.assertLogs("core.utils", level="ERROR"):
                utils._write_system_events([self.first])

        mock_close.assert_called_once()


class InsertSystemEventsTests(SimpleTestCase):
    @patch("core.models.SystemEvent.objects")
    def test_single_event_is_created_without_a_batch_insert(self, mock_objects):
        event = _SystemEvent("channel_start", "abc", "A", {"n": 1})

        stored = utils._insert_system_events([event])

        self.assertEqual(stored, [event])
        mock_objects.create.assert_called_once_with(
            event_type="channel_start", channel_id="abc", channel_name="A", details={"n": 1}
        )
        mock_objects.bulk_create.assert_not_called()

    @patch("core.models.SystemEvent.objects")
    def test_batch_is_inserted_with_one_statement(self, mock_objects):
        events = [_SystemEvent(f"event_{n}", None, None, {}) for n in range(3)]

        stored = utils._insert_system_events(events)

        self.assertEqual(stored, events)
        mock_objects.bulk_create.assert_called_once()
        self.assertEqual(len(mock_objects.bulk_create.call_args.args[0]), 3)
        mock_objects.create.assert_not_called()

    @patch("core.models.SystemEvent.objects")
    def test_one_bad_event_does_not_cost_the_rest_of_its_batch(self, mock_objects):
        good = _SystemEvent("channel_start", "abc", "A", {})
        bad = _SystemEvent("channel_stop", "not-a-uuid", "B", {})
        mock_objects.bulk_create.side_effect = ValueError("bad batch")
        mock_objects.create.side_effect = [ValueError("bad row"), MagicMock()]

        with self.assertLogs("core.utils", level="WARNING"):
            stored = utils._insert_system_events([bad, good])

        self.assertEqual(stored, [good])
        self.assertEqual(mock_objects.create.call_count, 2)

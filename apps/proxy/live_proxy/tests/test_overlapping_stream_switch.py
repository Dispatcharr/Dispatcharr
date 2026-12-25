"""Overlapping teardowns of one input must not touch each other's pipe (#2143).

libev aborts the whole uWSGI worker when a pipe is closed in the same event
loop pass in which the stream greenlet starts to select() on it. _close_socket()
yields while it waits for the transcode process to die, so a second switch, a
failover or a stop can run in the middle of it.
"""
import os
import threading
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.input.manager import StreamManager

MANAGER = "apps.proxy.live_proxy.input.manager"
CHUNK_TIMEOUT = "apps.proxy.live_proxy.config_helper.ConfigHelper.chunk_timeout"


class _DyingProcess:
    """Transcode process whose wait() runs a callback, like a greenlet yield."""

    stdin = stdout = stderr = None

    def __init__(self, during_wait=lambda: None):
        self.during_wait = during_wait
        self.kills = 0

    def kill(self):
        self.kills += 1

    def wait(self, timeout=None):
        self.during_wait()
        return -9


class _PipeTestCase(SimpleTestCase):
    def open_pipe(self):
        r, w = os.pipe()
        sock = os.fdopen(r, "rb", buffering=0)
        self.addCleanup(os.close, w)
        self.addCleanup(sock.close)
        return sock

    def make_manager(self, **overrides):
        buffer = MagicMock()
        buffer.redis_client = None
        with patch(f"{MANAGER}.ConfigHelper.advanced_stream_analysis", return_value=False):
            sm = StreamManager(
                "test-channel", "http://old", buffer, transcode=True,
                stream_id=1, channel_name="Test Channel",
            )
        sm.connected = True
        for key, value in overrides.items():
            setattr(sm, key, value)
        return sm


class OverlappingCloseTests(_PipeTestCase):
    def test_second_close_leaves_the_pipe_to_the_first(self):
        """The first caller closes the pipe, and only after the process is dead."""
        sock = self.open_pipe()
        closed_during_wait = []

        def second_caller():
            sm._close_socket()
            closed_during_wait.append(sock.closed)

        proc = _DyingProcess(second_caller)
        sm = self.make_manager(socket=sock, transcode_process=proc)

        sm._close_socket()

        self.assertEqual(closed_during_wait, [False])
        self.assertTrue(sock.closed)
        self.assertEqual(proc.kills, 1)

    def test_late_close_leaves_a_newer_connection_alone(self):
        """The main loop can reconnect while an older close is still waiting."""
        old, new = self.open_pipe(), self.open_pipe()
        sm = self.make_manager(socket=old)
        sm.transcode_process = _DyingProcess(lambda: setattr(sm, "socket", new))

        sm._close_socket()

        self.assertTrue(old.closed)
        self.assertFalse(new.closed)
        self.assertIs(sm.socket, new)

    def test_stop_during_a_switch_leaves_the_pipe_to_the_switch(self):
        sock = self.open_pipe()
        closed_after_stop = []

        def stop_channel():
            sm.stop()
            closed_after_stop.append(sock.closed)

        sm = self.make_manager(socket=sock, transcode_process=_DyingProcess(stop_channel))

        with patch(f"{MANAGER}.log_system_event"):
            self.assertTrue(sm.update_url("http://next"))

        self.assertEqual(closed_after_stop, [False])
        self.assertTrue(sock.closed)
        self.assertFalse(sm.running)

    def test_http_reader_is_stopped_once_and_a_newer_one_is_kept(self):
        reader, newer = MagicMock(), MagicMock()

        def overlap():
            if reader.stop.call_count == 1:
                sm._close_socket()
                sm.http_reader = newer

        reader.stop.side_effect = overlap
        sm = self.make_manager(http_reader=reader)

        sm._close_socket()

        reader.stop.assert_called_once_with()
        newer.stop.assert_not_called()
        self.assertIs(sm.http_reader, newer)

    def _fetch_with_close_during_select(self, outcome):
        """Run fetch_chunk() with a _close_socket() call landing inside select()."""
        sock = self.open_pipe()
        sm = self.make_manager(socket=sock)
        closed_during_select = []

        def close_during_select(rlist, _w, _x, _timeout):
            sm._close_socket()
            closed_during_select.append(sock.closed)
            return outcome(rlist)

        with patch("select.select", side_effect=close_during_select), \
                patch("os.read") as mock_read, \
                patch(CHUNK_TIMEOUT, return_value=1.0), \
                patch.object(sm, "_startup_switch_enabled", return_value=False):
            self.assertFalse(sm.fetch_chunk())

        self.assertEqual(closed_during_select, [False])
        self.assertTrue(sock.closed)
        self.assertIsNone(sm._selecting_socket)
        mock_read.assert_not_called()

    def test_reader_closes_the_pipe_it_is_waiting_on(self):
        """A close with no process to wait for never yields to the reader."""
        self._fetch_with_close_during_select(lambda rlist: (rlist, [], []))

    def test_reader_closes_a_claimed_pipe_when_select_fails(self):
        def fail(_rlist):
            raise OSError("select failed")

        self._fetch_with_close_during_select(fail)


class OverlappingUpdateUrlTests(_PipeTestCase):
    def _overlap(self, first_url, second_url):
        """Start a second update_url() while the first is inside _close_socket()."""
        sm = self.make_manager()
        first_closing, second_calling = threading.Event(), threading.Event()
        release = threading.Event()
        closes, results = [], {}

        def slow_close():
            closes.append(sm.url)
            if len(closes) == 1:
                first_closing.set()
                release.wait(5)

        def switch(name, url, stream_id):
            if name == "second":
                second_calling.set()
            results[name] = sm.update_url(url, stream_id, reason=name)

        with patch.object(sm, "_close_socket", side_effect=slow_close), \
                patch("apps.channels.models.Channel.objects"), \
                patch("django.db.connection"), \
                patch(f"{MANAGER}.log_system_event") as mock_log:
            first = threading.Thread(
                target=switch, args=("first", first_url, 2), daemon=True)
            second = threading.Thread(
                target=switch, args=("second", second_url, 3), daemon=True)
            try:
                first.start()
                self.assertTrue(first_closing.wait(5))
                second.start()
                self.assertTrue(second_calling.wait(5))
                # Without the lock the second call reaches slow_close() here.
                second.join(0.3)
                closes_while_first_ran = len(closes)
            finally:
                release.set()
                first.join(5)
                if second.ident is not None:
                    second.join(5)

        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(closes_while_first_ran, 1)
        return sm, results, closes, mock_log

    def test_same_url_is_switched_once(self):
        sm, results, closes, mock_log = self._overlap("http://next", "http://next")

        # The second caller asked for this URL and it is now in use.
        self.assertEqual(results, {"first": True, "second": True})
        self.assertEqual(closes, ["http://old"])
        self.assertEqual(mock_log.call_count, 1)
        self.assertEqual(sm.url, "http://next")

    def test_different_urls_are_switched_in_turn(self):
        sm, results, closes, _log = self._overlap("http://next", "http://other")

        self.assertEqual(results, {"first": True, "second": True})
        self.assertEqual(closes, ["http://old", "http://next"])
        self.assertEqual(sm.url, "http://other")
        self.assertFalse(sm.url_switching)

    def test_unchanged_url_is_still_refused(self):
        sm = self.make_manager()

        self.assertFalse(sm.update_url("http://old"))

    def test_gives_up_when_another_switch_is_stuck(self):
        sm = self.make_manager(url_switch_timeout=0.05)
        sm._url_switch_lock.acquire()

        with patch.object(sm, "_close_socket") as close_socket:
            self.assertFalse(sm.update_url("http://next"))

        close_socket.assert_not_called()
        self.assertEqual(sm.url, "http://old")

    def test_a_failed_switch_does_not_block_the_next_one(self):
        sm = self.make_manager()

        with patch.object(sm, "_close_socket", side_effect=[RuntimeError("boom"), None]), \
                patch(f"{MANAGER}.log_system_event"):
            self.assertFalse(sm.update_url("http://next"))
            self.assertTrue(sm.update_url("http://next"))

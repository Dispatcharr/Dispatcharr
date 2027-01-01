"""Closing and opening the upstream connection from more than one thread."""

import os
import threading
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.input.manager import StreamManager


class _DyingProcess:
    stdin = None
    stdout = None
    stderr = None

    def __init__(self, during_wait=None):
        self.during_wait = during_wait
        self.kills = 0
        self.killed = False

    def kill(self):
        self.kills += 1
        self.killed = True

    def wait(self, timeout=None):
        if self.during_wait is not None:
            self.during_wait()
        return -9

    def poll(self):
        return -9 if self.killed else None


def _make_manager():
    buffer = MagicMock()
    buffer.redis_client = None
    with patch(
        "apps.proxy.live_proxy.input.manager.ConfigHelper.advanced_stream_analysis",
        return_value=False,
    ):
        manager = StreamManager(
            "test-channel",
            "http://old",
            buffer,
            transcode=True,
            stream_id=1,
            channel_name="Test Channel",
        )
    manager.connected = True
    return manager


class CloseSocketClaimTests(SimpleTestCase):
    def _pipe(self):
        read_fd, write_fd = os.pipe()
        sock = os.fdopen(read_fd, "rb", buffering=0)
        self.addCleanup(sock.close)
        self.addCleanup(os.close, write_fd)
        return sock

    def _start_held_close(self, manager):
        """Run a close on another thread and hold it inside proc.wait()."""
        started = threading.Event()
        release = threading.Event()

        def hold_wait():
            started.set()
            release.wait(timeout=2)

        sock = self._pipe()
        proc = _DyingProcess(during_wait=hold_wait)
        manager.socket = sock
        manager.transcode_process = proc
        closer = threading.Thread(target=manager._close_socket)
        closer.start()
        self.assertTrue(started.wait(timeout=2))

        def finish():
            release.set()
            closer.join(timeout=2)
            self.assertFalse(closer.is_alive())

        return proc, sock, finish

    def test_transcode_reconnect_replaces_an_exited_process_left_attached(self):
        manager = _make_manager()
        old_sock = self._pipe()
        manager.socket = old_sock
        exited = _DyingProcess()
        exited.killed = True
        manager.transcode_process = exited
        stream = MagicMock()
        profile = stream.get_stream_profile.return_value
        profile.build_command.return_value = ["/bin/sleep", "30"]
        profile.command = "sleep"

        with patch(
            "apps.proxy.live_proxy.input.manager.get_stream_object",
            return_value=stream,
        ), patch(
            "apps.proxy.live_proxy.input.manager.close_old_connections"
        ), patch.object(manager, "_set_waiting_for_clients"):
            connected = manager._establish_transcode_connection()
        self.addCleanup(manager._close_socket)

        self.assertTrue(connected)
        self.assertTrue(old_sock.closed)
        self.assertIsNone(manager.transcode_process.poll())

    def test_http_reconnect_replaces_a_reader_left_attached(self):
        manager = _make_manager()
        old_sock = self._pipe()
        old_reader = MagicMock()
        manager.socket = old_sock
        manager.http_reader = old_reader
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, write_fd)

        with patch(
            "apps.proxy.live_proxy.input.http_streamer.HTTPStreamReader"
        ) as reader_class, patch.object(manager, "_set_waiting_for_clients"):
            reader_class.return_value.start.return_value = read_fd
            connected = manager._establish_http_connection()
        self.addCleanup(manager._close_socket)

        self.assertTrue(connected)
        old_reader.stop.assert_called_once()
        self.assertTrue(old_sock.closed)
        self.assertIs(manager.http_reader, reader_class.return_value)

    def test_concurrent_closes_kill_the_process_once(self):
        manager = _make_manager()
        proc, sock, finish = self._start_held_close(manager)

        manager._close_socket()
        self.assertFalse(sock.closed)
        finish()

        self.assertEqual(proc.kills, 1)
        self.assertTrue(sock.closed)
        self.assertFalse(manager.connected)
        self.assertFalse(manager._close_in_progress)

    def test_reconnect_wait_stays_until_the_claimed_process_is_killed(self):
        manager = _make_manager()
        proc, _sock, finish = self._start_held_close(manager)

        self.assertIsNone(manager.transcode_process)
        self.assertIsNone(manager.socket)
        self.assertFalse(manager._wait_for_existing_processes_to_close(timeout=0.25))
        finish()

        self.assertTrue(manager._wait_for_existing_processes_to_close(timeout=1))
        self.assertEqual(proc.kills, 1)

    def test_nothing_is_attached_while_a_close_is_running(self):
        manager = _make_manager()
        _proc, _sock, finish = self._start_held_close(manager)

        self.assertFalse(
            manager._publish_connection(self._pipe(), proc=_DyingProcess())
        )
        finish()

        self.assertIsNone(manager.transcode_process)
        self.assertIsNone(manager.socket)

    def test_stop_while_the_command_is_built_kills_the_spawned_process(self):
        manager = _make_manager()
        stream = MagicMock()
        profile = stream.get_stream_profile.return_value
        profile.command = "sleep"

        def stop_then_build(*args, **kwargs):
            manager.stopping = True
            return ["/bin/sleep", "30"]

        profile.build_command.side_effect = stop_then_build

        with patch(
            "apps.proxy.live_proxy.input.manager.get_stream_object",
            return_value=stream,
        ), patch(
            "apps.proxy.live_proxy.input.manager.close_old_connections"
        ), patch.object(
            manager, "_kill_and_close", wraps=manager._kill_and_close
        ) as cleanup:
            self.assertFalse(manager._establish_transcode_connection())

        proc, sock = cleanup.call_args.args
        self.assertIsNotNone(proc.poll())
        self.assertTrue(sock.closed)
        self.assertIsNone(manager.transcode_process)
        self.assertIsNone(manager.socket)

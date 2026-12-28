import logging
import threading
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.plugins.context import plugin_has_capability, running_as_plugin
from apps.plugins.service_runner import PluginServiceRunner


class PluginServiceRunnerTests(SimpleTestCase):
    def setUp(self):
        self.runner = PluginServiceRunner(logging.getLogger(__name__), stop_timeout=0.1)

    def test_target_receives_stop_event_and_plugin_context(self):
        started = threading.Event()
        observed = []

        def target(stop_event):
            observed.append(plugin_has_capability("persistent_service"))
            started.set()
            stop_event.wait()

        with running_as_plugin(
            "example",
            capabilities=["persistent_service"],
            manifest_schema_version=2,
        ):
            service = self.runner.start("example", target)

        self.assertTrue(started.wait(1))
        self.assertEqual(observed, [True])
        self.runner.stop("example")
        self.assertFalse(service.thread.is_alive())

    def test_rejects_second_running_service_for_plugin(self):
        started = threading.Event()

        def target(stop_event):
            started.set()
            stop_event.wait()

        self.runner.start("example", target)
        self.assertTrue(started.wait(1))
        with self.assertRaisesRegex(RuntimeError, "already has a running"):
            self.runner.start("example", target)
        self.runner.stop("example")

    def test_stop_is_idempotent(self):
        started = threading.Event()

        def target(stop_event):
            started.set()
            stop_event.wait()

        service = self.runner.start("example", target)
        self.assertTrue(started.wait(1))
        self.runner.stop("example")
        self.runner.stop("example")
        self.assertFalse(service.thread.is_alive())

    def test_request_stop_is_nonblocking_and_reports_live_thread(self):
        started = threading.Event()
        finish = threading.Event()

        def target(stop_event):
            started.set()
            stop_event.wait()
            finish.wait()

        service = self.runner.start("example", target)
        self.assertTrue(started.wait(1))
        try:
            self.runner.request_stop("example")
            self.assertTrue(self.runner.is_alive("example"))
            self.assertTrue(service.stop_event.is_set())
        finally:
            finish.set()
            service.thread.join(1)
        self.assertFalse(self.runner.is_alive("example"))

    def test_thread_start_failure_leaves_no_unjoinable_service(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start thread")):
            with self.assertRaisesRegex(RuntimeError, "cannot start thread"):
                self.runner.start("example", lambda stop: stop.wait())
        self.runner.stop("example")
        self.assertIsNone(self.runner.state("example"))

    def test_unexpected_service_failure_is_isolated(self):
        def target(_stop_event):
            raise RuntimeError("boom")

        with self.assertLogs("apps.plugins.tests.test_service_runner", level="ERROR"):
            service = self.runner.start("example", target)
            service.thread.join(1)
        self.assertFalse(service.thread.is_alive())
        self.assertEqual(self.runner.state("example"), "failed")

    def test_system_exit_marks_service_failed(self):
        def target(_stop_event):
            raise SystemExit(1)

        with self.assertLogs("apps.plugins.tests.test_service_runner", level="ERROR"):
            service = self.runner.start("example", target)
            service.thread.join(1)
        self.assertFalse(service.thread.is_alive())
        self.assertEqual(self.runner.state("example"), "failed")

    def test_timed_out_service_blocks_replacement_until_thread_exits(self):
        started = threading.Event()
        finish = threading.Event()

        def target(_stop_event):
            started.set()
            finish.wait(2)

        service = self.runner.start("example", target)
        self.assertTrue(started.wait(1))
        self.runner.stop("example")
        self.assertEqual(self.runner.state("example"), "stopping")
        with self.assertRaises(RuntimeError):
            self.runner.start("example", target)
        finish.set()
        service.thread.join(1)
        self.assertEqual(self.runner.state("example"), "stopped")

"""Best-effort web preference must not replace the primary lease."""

import sys
import types
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.plugins.loader import LoadedPlugin, PluginManager
from apps.plugins.leadership_preference import LeadershipPreference
from dispatcharr import process_role


class LeadershipPreferenceTests(SimpleTestCase):
    def setUp(self):
        self.pm = PluginManager()
        self.pm._leader_redis_client = MagicMock(return_value=None)
        self.plugin = LoadedPlugin(key="example", name="example", instance=MagicMock(), loaded=True)
        self.pm.try_acquire_leadership = MagicMock(return_value=True)
        self.pm.extend_leadership = MagicMock(return_value=True)
        self.pm._preferred_candidate = MagicMock(return_value=None)
        self.pm._transition_to_leader = MagicMock()

    def tick(self, now, web=False):
        with patch("apps.plugins.loader.is_web", return_value=web), \
             patch("apps.plugins.loader.time.monotonic", return_value=now):
            self.pm._tick_plugin_leadership("example", self.plugin)

    def test_web_acquires_immediately_fallback_waits(self):
        self.tick(0)
        self.tick(19)
        self.pm.try_acquire_leadership.assert_not_called()
        self.tick(20)
        self.pm.try_acquire_leadership.assert_called_once_with("example")
        self.pm.try_acquire_leadership.reset_mock()
        self.tick(21, web=True)
        self.pm.try_acquire_leadership.assert_called_once_with("example")

    def test_candidate_delays_fallback_but_disappearance_restores_it(self):
        self.pm._preferred_candidate.return_value = b"web"
        self.tick(0)
        self.tick(30)
        self.pm.try_acquire_leadership.assert_not_called()
        self.pm._preferred_candidate.return_value = None
        self.tick(31)
        self.pm.try_acquire_leadership.assert_called_once()

    def test_stable_candidate_requests_stop_and_waits_for_service(self):
        self.pm._leadership_state["example"] = "leader"
        self.pm._preferred_candidate.return_value = b"web"
        self.pm._service_runner = MagicMock()
        self.pm._service_runner.state.return_value = "running"
        self.pm._service_runner.is_alive.return_value = True
        self.pm._release_plugin_leadership = MagicMock()
        self.tick(0)
        self.tick(29)
        self.pm._service_runner.request_stop.assert_not_called()
        self.tick(30)
        self.pm._service_runner.request_stop.assert_called_once_with("example")
        self.tick(40)
        self.pm._release_plugin_leadership.assert_not_called()
        self.pm._service_runner.is_alive.return_value = False
        self.tick(50)
        self.pm._release_plugin_leadership.assert_called_once_with("example", self.plugin)
        self.pm.extend_leadership.assert_called()

    def test_candidate_change_resets_stability(self):
        self.pm._leadership_state["example"] = "leader"
        self.pm._preferred_candidate.return_value = b"first"
        self.pm._service_runner = MagicMock()
        self.pm._service_runner.state.return_value = "running"
        self.tick(0)
        self.pm._preferred_candidate.return_value = b"second"
        self.tick(29)
        self.tick(30)
        self.pm._service_runner.request_stop.assert_not_called()

    def test_candidate_disappears_after_stop_request(self):
        self.pm._leadership_state["example"] = "leader"
        self.pm._preferred_candidate.return_value = b"web"
        self.pm._service_runner = MagicMock()
        self.pm._service_runner.state.return_value = "running"
        self.pm._service_runner.is_alive.return_value = True
        self.pm._release_plugin_leadership = MagicMock()
        self.tick(0)
        self.tick(30)
        self.pm._preferred_candidate.return_value = None
        self.pm._service_runner.is_alive.return_value = False
        self.tick(40)
        self.pm._release_plugin_leadership.assert_called_once()
        self.tick(41)
        self.pm.try_acquire_leadership.assert_not_called()

    def test_web_role_is_pid_scoped(self):
        with patch.object(process_role, "_web_pid", 100), \
             patch.object(process_role.os, "getpid", return_value=101):
            self.assertFalse(process_role.is_web())

    def test_uwsgi_master_registers_postfork_without_becoming_web(self):
        uwsgi = types.ModuleType("uwsgi")
        uwsgi.worker_id = lambda: 0
        decorators = types.ModuleType("uwsgidecorators")
        decorators.postfork = MagicMock()
        with patch.object(process_role, "_web_pid", None), \
             patch.dict(sys.modules, {"uwsgi": uwsgi, "uwsgidecorators": decorators}):
            process_role.activate_web()
            self.assertFalse(process_role.is_web())
            decorators.postfork.assert_called_once_with(process_role.activate_web)

    def test_old_candidate_cannot_remove_new_owner(self):
        client = MagicMock()
        preference = LeadershipPreference(30)
        client.eval.return_value = 0
        preference.withdraw(client, "example", "old-owner")
        args = client.eval.call_args.args
        self.assertIn("redis.call('GET', KEYS[1]) == ARGV[1]", args[0])
        self.assertEqual(args[1:], (1, "plugin:example:preferred:v1", "old-owner"))

    def test_web_leader_is_not_preempted(self):
        self.pm._leadership_state["example"] = "leader"
        self.pm._service_runner = MagicMock()
        self.pm._service_runner.state.return_value = None
        self.tick(0, web=True)
        self.tick(100, web=True)
        self.pm._service_runner.request_stop.assert_not_called()
        self.pm.extend_leadership.assert_called()

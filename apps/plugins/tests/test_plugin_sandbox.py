import errno
import fcntl
import os
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.plugins.context import running_as_plugin
from apps.plugins.loader import (
    LoadedPlugin, PluginManager, _plugin_module_contexts, _register_plugin_module_context,
)
from apps.plugins.sandbox import _plugin_open, plugin_builtins, stable_plugin_data_path


class PluginSandboxTests(SimpleTestCase):
    def test_plugin_flock_imports_retry_contention(self):
        for version in (0, 1, 2):
            for statement in ("import fcntl\nflock = fcntl.flock", "from fcntl import flock"):
                with self.subTest(version=version, statement=statement):
                    namespace = {
                        "__builtins__": plugin_builtins("example", "/data/plugins/example"),
                    }
                    with running_as_plugin("example", manifest_schema_version=version):
                        exec(statement, namespace)
                    for mode in (fcntl.LOCK_EX, fcntl.LOCK_SH):
                        with patch("fcntl.flock", side_effect=[BlockingIOError(errno.EAGAIN, "busy"), None]) as flock:
                            with patch("apps.plugins.sandbox.time.sleep") as sleep:
                                namespace["flock"](123, mode)
                        self.assertEqual(flock.call_count, 2)
                        flock.assert_called_with(123, mode | fcntl.LOCK_NB)
                        sleep.assert_called_once_with(0.05)

    def test_plugin_nonblocking_flock_and_unlock(self):
        with tempfile.TemporaryFile() as lock_file:
            for version in (0, 1, 2):
                values = plugin_builtins("example", "/data/plugins/example")
                module = values["__import__"]("fcntl")
                with self.subTest(version=version):
                    module.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    module.flock(lock_file, fcntl.LOCK_UN)
                    module.flock(lock_file, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    module.flock(lock_file, fcntl.LOCK_UN)

    def test_flock_guard_survives_import_outside_plugin_context_and_thread(self):
        values = plugin_builtins("example", "/data/plugins/example")
        calls = []

        def target():
            values["__import__"]("fcntl").flock(123, fcntl.LOCK_EX)

        with patch("fcntl.flock", side_effect=lambda fd, flags: calls.append((fd, flags))):
            thread = threading.Thread(target=target)
            thread.start()
            thread.join()
        self.assertEqual(calls, [(123, fcntl.LOCK_EX | fcntl.LOCK_NB)])

    def test_host_flock_is_unchanged(self):
        with tempfile.TemporaryFile() as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            fcntl.flock(lock_file, fcntl.LOCK_UN)

    def test_plugin_source_loader_wraps_flock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "plugin.py")
            with open(path, "w", encoding="utf-8") as source:
                source.write("from fcntl import flock, LOCK_EX\n")
            module_name = "_test_guarded_plugin_flock"
            _register_plugin_module_context("example", directory, "example", (), 1)
            try:
                module = PluginManager.__new__(PluginManager)._load_module_from_path(
                    module_name, path, is_package=False, plugin_key="example",
                    plugin_path=directory, storage_key="example", capabilities=(),
                    manifest_schema_version=1,
                )
                with patch("fcntl.flock") as flock:
                    module.flock(-1, module.LOCK_EX)
                flock.assert_called_once_with(-1, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                sys.modules.pop(module_name, None)
                _plugin_module_contexts.pop(directory, None)

    def test_flock_preserves_nonblocking_contention_and_other_errors(self):
        module = plugin_builtins("example", "/data/plugins/example")["__import__"]("fcntl")
        for mode, error in (
            (fcntl.LOCK_EX | fcntl.LOCK_NB, BlockingIOError(errno.EAGAIN, "busy")),
            (fcntl.LOCK_EX, OSError(errno.EBADF, "bad descriptor")),
        ):
            with self.subTest(mode=mode), patch("fcntl.flock", side_effect=error) as flock:
                with patch("apps.plugins.sandbox.time.sleep") as sleep:
                    with self.assertRaises(OSError) as raised:
                        module.flock(123, mode)
                self.assertIs(raised.exception, error)
                flock.assert_called_once()
                sleep.assert_not_called()

    def test_contended_plugin_flock_yields_to_gevent(self):
        code = """
from gevent import monkey
monkey.patch_all()
import fcntl
import tempfile
import gevent
from apps.plugins.sandbox import plugin_builtins

with tempfile.NamedTemporaryFile() as first, open(first.name, "r+") as second:
    fcntl.flock(first, fcntl.LOCK_EX)
    def release():
        gevent.sleep(0.1)
        fcntl.flock(first, fcntl.LOCK_UN)
    greenlet = gevent.spawn(release)
    plugin_fcntl = plugin_builtins("example", "/data/plugins/example")["__import__"]("fcntl")
    plugin_fcntl.flock(second, fcntl.LOCK_EX)
    assert greenlet.ready()
    plugin_fcntl.flock(second, fcntl.LOCK_UN)
"""
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_plugin_storage_writes_are_allowed(self):
        open_for_plugin = _plugin_open("example", "/data/plugins/example")
        with patch("apps.plugins.sandbox.builtins.open") as open_mock:
            with running_as_plugin("example"):
                open_for_plugin("/data/plugins/example/output.txt", "w")
        open_mock.assert_called_once()

    def test_version_stable_storage_writes_are_allowed(self):
        open_for_plugin = _plugin_open(
            "example_plugin_1_2_3",
            "/data/plugins/example_plugin_1_2_3",
            "example_plugin",
        )
        with patch("apps.plugins.sandbox.require_plugin_capability") as require:
            with patch("apps.plugins.sandbox.builtins.open") as open_mock:
                with running_as_plugin("example_plugin_1_2_3"):
                    open_for_plugin("/data/plugins/_data/example_plugin/cache.json", "w")
        require.assert_not_called()
        open_mock.assert_called_once()

    def test_other_plugin_storage_requires_capability(self):
        open_for_plugin = _plugin_open(
            "example_plugin_1_2_3",
            "/data/plugins/example_plugin_1_2_3",
            "example_plugin",
        )
        with patch("apps.plugins.sandbox.require_plugin_capability") as require:
            with patch("apps.plugins.sandbox.builtins.open") as open_mock:
                with running_as_plugin("example_plugin_1_2_3"):
                    open_for_plugin("/data/plugins/_data/other/output.txt", "w")
        require.assert_called_once_with("filesystem_write")
        open_mock.assert_called_once()

    def test_stable_storage_uses_the_plugin_install_parent(self):
        open_for_plugin = _plugin_open("example", "/custom/plugins/example", "example")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require:
            with patch("apps.plugins.sandbox.builtins.open") as open_mock:
                with running_as_plugin("example"):
                    open_for_plugin("/custom/plugins/_data/example/output.txt", "w")
        require.assert_not_called()
        open_mock.assert_called_once()

    def test_default_plugins_directory_is_not_allowed_for_custom_installs(self):
        open_for_plugin = _plugin_open("example", "/custom/plugins/example", "example")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require:
            with patch("apps.plugins.sandbox.builtins.open") as open_mock:
                with running_as_plugin("example"):
                    open_for_plugin("/data/plugins/example/output.txt", "w")
        require.assert_called_once_with("filesystem_write")
        open_mock.assert_called_once()

    def test_unsafe_storage_key_does_not_expand_the_allowlist(self):
        open_for_plugin = _plugin_open("example", "/data/plugins/example", "../outside")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require:
            with patch("apps.plugins.sandbox.builtins.open") as open_mock:
                with running_as_plugin("example"):
                    open_for_plugin("/data/plugins/_data/outside/output.txt", "w")
        require.assert_called_once_with("filesystem_write")
        open_mock.assert_called_once()

    def test_stable_storage_path_uses_the_canonical_key(self):
        self.assertEqual(
            stable_plugin_data_path(
                "example_1_2_3",
                "/data/plugins/example_1_2_3",
                "example",
            ),
            "/data/plugins/_data/example",
        )

    def test_external_writes_require_capability(self):
        open_for_plugin = _plugin_open("example", "/data/plugins/example")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require:
            with patch("apps.plugins.sandbox.builtins.open") as open_mock:
                with running_as_plugin("example"):
                    open_for_plugin("/tmp/output.txt", "w")
        require.assert_called_once_with("filesystem_write")
        open_mock.assert_called_once()

    def test_selected_top_level_imports_remain_guarded(self):
        values = plugin_builtins("example", "/data/plugins/example")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require, patch(
            "subprocess.run"
        ), patch("requests.get"):
            with running_as_plugin("example"):
                values["__import__"]("subprocess").run(["true"])
                values["__import__"]("requests").get("https://example.com")

        require.assert_any_call("subprocess")
        require.assert_any_call("outbound_network")

    def test_urllib_request_import_forms_remain_guarded(self):
        values = plugin_builtins("example", "/data/plugins/example")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require, patch(
            "urllib.request.urlopen"
        ):
            with running_as_plugin("example"):
                values["__import__"]("urllib.request", fromlist=("urlopen",)).urlopen("https://example.com")
                values["__import__"]("urllib.request").request.urlopen("https://example.com")

        self.assertEqual(require.call_count, 2)
        require.assert_called_with("outbound_network")

    def test_socket_and_http_client_helpers_remain_guarded(self):
        values = plugin_builtins("example", "/data/plugins/example")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require, patch(
            "socket.create_connection"
        ), patch("http.client.HTTPConnection"):
            with running_as_plugin("example"):
                values["__import__"]("socket").create_connection(("example.com", 443))
                values["__import__"]("http.client", fromlist=("HTTPConnection",)).HTTPConnection("example.com")

        self.assertEqual(require.call_count, 2)
        require.assert_called_with("outbound_network")

    def test_socket_context_manager_closes_and_keeps_capability_checks(self):
        values = plugin_builtins("example", "/data/plugins/example")
        with patch("apps.plugins.sandbox.require_plugin_capability") as require, patch(
            "socket.socket"
        ) as socket_factory:
            with running_as_plugin("example"):
                proxy = values["__import__"]("socket").socket()
                with proxy as sock:
                    self.assertIs(sock, proxy)
                    sock.bind(("127.0.0.1", 0))
                    sock.listen()
                    sock.connect(("127.0.0.1", 1234))
                socket_factory.return_value.close.assert_called_once_with()

        self.assertEqual(
            [call.args[0] for call in require.call_args_list],
            ["network_listener", "network_listener", "outbound_network"],
        )

    def test_socket_context_manager_closes_on_exception(self):
        values = plugin_builtins("example", "/data/plugins/example")
        with running_as_plugin("example"):
            proxy = values["__import__"]("socket").socket()
            with self.assertRaisesRegex(ValueError, "failure"):
                with proxy as sock:
                    self.assertGreaterEqual(sock.fileno(), 0)
                    raise ValueError("failure")
            self.assertEqual(proxy.fileno(), -1)

    def test_socket_context_manager_does_not_bypass_denied_capability(self):
        values = plugin_builtins("example", "/data/plugins/example")
        with patch("apps.plugins.sandbox.require_plugin_capability", side_effect=PermissionError), patch(
            "socket.socket"
        ) as socket_factory:
            with running_as_plugin("example"), self.assertRaises(PermissionError):
                with values["__import__"]("socket").socket() as sock:
                    sock.connect(("127.0.0.1", 1234))
            socket_factory.return_value.connect.assert_not_called()
            socket_factory.return_value.close.assert_called_once_with()

    def test_thread_inherits_plugin_context(self):
        values = plugin_builtins("example", "/data/plugins/example")
        plugin = LoadedPlugin(key="example", name="Example", manifest_schema_version=2)
        errors = []

        def target():
            try:
                values["__import__"]("subprocess").run(["true"])
            except Exception as exc:
                errors.append(exc)

        with patch("apps.plugins.loader.PluginManager.get") as get_manager, patch("subprocess.run"):
            get_manager.return_value.get_plugin.return_value = plugin
            with running_as_plugin("example"):
                thread = values["__import__"]("threading").Thread(target=target)
                thread.start()
                thread.join()

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], PermissionError)

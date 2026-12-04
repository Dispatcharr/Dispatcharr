"""Reload-token handling must converge across workers.

Reacting to a stale .reload_token must reload locally without re-touching the
token. Re-touching turns every consumer into a producer and causes a permanent
force-reload ping-pong under multi-worker uWSGI.
"""

import fcntl
import builtins
import contextlib
import importlib
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.plugins.loader import LoadedPlugin, PluginManager, PluginReloadLockError, _plugin_reload_lock


class PluginReloadTokenTests(SimpleTestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="dispatcharr-plugins-")
        self._env = patch.dict(os.environ, {"DISPATCHARR_PLUGINS_DIR": self._tmpdir})
        self._env.start()
        self._configs = patch("apps.plugins.loader.PluginConfig.objects.all", return_value=[])
        self._configs.start()

    def tearDown(self):
        self._env.stop()
        self._configs.stop()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _make_worker(self) -> PluginManager:
        return PluginManager()

    def _pin_token_mtime(self, worker: PluginManager, age_seconds: float = 60.0) -> float:
        """Write the token file with an older mtime so a retouch is detectable."""
        worker._touch_reload_token()
        pinned = time.time() - age_seconds
        os.utime(worker._reload_token_path, (pinned, pinned))
        return worker._get_reload_token()

    def test_reacting_to_stale_token_does_not_retouch(self):
        """Consuming a reload signal must not re-broadcast it."""
        worker = self._make_worker()
        seed = self._pin_token_mtime(worker)
        self.assertGreater(seed, 0.0)

        # Process has never observed this token (fresh worker after a reload).
        worker._last_reload_token = 0.0
        worker._discovery_completed = False

        worker.discover_plugins(sync_db=False, use_cache=True)

        self.assertEqual(
            worker._get_reload_token(),
            seed,
            "reacting to a stale reload token must not bump .reload_token",
        )
        self.assertEqual(worker._last_reload_token, seed)

    def test_stale_token_still_force_reloads_locally(self):
        """A stale token must still purge/reload modules in this process."""
        worker = self._make_worker()
        self._pin_token_mtime(worker)
        worker._last_reload_token = 0.0
        worker._discovery_completed = False

        with patch.object(worker, "_touch_reload_token") as mock_touch:
            with patch.object(
                worker, "_discover_plugins_impl", return_value={}
            ) as mock_impl:
                worker.discover_plugins(sync_db=False, use_cache=True)

        mock_touch.assert_not_called()
        mock_impl.assert_called_once()
        self.assertTrue(mock_impl.call_args.kwargs["force_reload"])

    def test_explicit_force_reload_touches_token(self):
        """Caller-requested force_reload must broadcast to other workers."""
        worker = self._make_worker()
        seed = self._pin_token_mtime(worker)
        worker._last_reload_token = seed
        worker._discovery_completed = True

        worker.discover_plugins(sync_db=False, force_reload=True)

        self.assertGreater(worker._get_reload_token(), seed)
        self.assertEqual(worker._last_reload_token, worker._get_reload_token())

    def test_multi_worker_stale_reactions_converge(self):
        """Two workers reacting to one broadcast must not ping-pong forever."""
        worker_a = self._make_worker()
        worker_b = self._make_worker()

        # Legitimate broadcast (install/update/reload API), pinned so any
        # later consumer retouch is visible in mtime comparisons.
        worker_a.discover_plugins(sync_db=False, force_reload=True)
        broadcast = self._pin_token_mtime(worker_a)
        worker_a._last_reload_token = broadcast
        worker_a._discovery_completed = True

        # Worker B has not seen the broadcast yet.
        worker_b._last_reload_token = 0.0
        worker_b._discovery_completed = False

        # Alternate discoveries as connect-event dispatch would across workers.
        for _ in range(5):
            worker_a.discover_plugins(sync_db=False, use_cache=True)
            worker_b.discover_plugins(sync_db=False, use_cache=True)

        self.assertEqual(worker_a._get_reload_token(), broadcast)
        self.assertEqual(worker_b._get_reload_token(), broadcast)
        self.assertEqual(worker_a._last_reload_token, broadcast)
        self.assertEqual(worker_b._last_reload_token, broadcast)

    def test_cache_hit_skips_discovery_after_convergence(self):
        """Steady-state connect events must not re-enter discovery."""
        worker = self._make_worker()
        worker.discover_plugins(sync_db=False, force_reload=True)

        with patch.object(
            worker, "_discover_plugins_impl", return_value={}
        ) as mock_impl:
            worker.discover_plugins(sync_db=False, use_cache=True)
            worker.discover_plugins(sync_db=False, use_cache=True)

        mock_impl.assert_not_called()

    def test_single_plugin_reload_broadcasts_after_local_replacement(self):
        worker = self._make_worker()
        plugin_dir = os.path.join(self._tmpdir, "Example Plugin")
        os.makedirs(plugin_dir)
        with open(os.path.join(plugin_dir, "plugin.py"), "w", encoding="utf-8"):
            pass
        seed = self._pin_token_mtime(worker)
        worker._last_reload_token = seed
        replacement = LoadedPlugin(key="example_plugin", name="Example Plugin")

        with patch.object(worker, "stop_plugin"), patch.object(
            worker,
            "_load_and_merge_plugin_entry",
            return_value=(replacement, "example_package", None),
        ), patch.object(worker, "_sync_db_with_registry"):
            self.assertTrue(worker.reload_plugin("example_plugin"))

        self.assertGreater(worker._get_reload_token(), seed)
        self.assertEqual(worker._last_reload_token, worker._get_reload_token())

    def test_reload_lock_excludes_another_process_per_plugin(self):
        def can_lock(key, shared=False):
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
            path = os.path.join(self._tmpdir, f".plugin-reload-{digest}.lock")
            code = (
                "import fcntl, sys\n"
                "with open(sys.argv[1], 'a') as f:\n"
                "    try:\n"
                "        fcntl.flock(f.fileno(), int(sys.argv[2]) | fcntl.LOCK_NB)\n"
                "    except BlockingIOError:\n"
                "        sys.exit(1)\n"
            )
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            return subprocess.run([sys.executable, "-c", code, path, str(mode)], check=False).returncode == 0

        with _plugin_reload_lock(self._tmpdir, "example"):
            self.assertFalse(can_lock("example"))
            self.assertTrue(can_lock("other"))
        self.assertTrue(can_lock("example"))

        with _plugin_reload_lock(self._tmpdir, "example", shared=True):
            self.assertTrue(can_lock("example", shared=True))
            self.assertFalse(can_lock("example"))
        self.assertTrue(can_lock("example"))

    def test_reload_lock_released_after_exception(self):
        with self.assertRaisesRegex(ValueError, "failed"):
            with _plugin_reload_lock(self._tmpdir, "example"):
                raise ValueError("failed")
        with _plugin_reload_lock(self._tmpdir, "example"):
            pass

    def test_existing_read_only_lock_still_excludes_other_processes(self):
        digest = hashlib.sha256(b"example").hexdigest()
        path = os.path.join(self._tmpdir, f".plugin-reload-{digest}.lock")
        with open(path, "w", encoding="utf-8"):
            pass
        inode = os.stat(path).st_ino
        real_open = builtins.open

        def deny_write(file, mode="r", *args, **kwargs):
            if file == path and mode == "a":
                raise PermissionError("read only")
            return real_open(file, mode, *args, **kwargs)

        with patch("builtins.open", side_effect=deny_write):
            with _plugin_reload_lock(self._tmpdir, "example"):
                with real_open(path, "r", encoding="utf-8") as other:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(os.stat(path).st_ino, inode)

    def test_unreadable_lock_fails_closed(self):
        with _plugin_reload_lock(self._tmpdir, "example"):
            pass
        with patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(PluginReloadLockError, "web and Celery"):
                with _plugin_reload_lock(self._tmpdir, "example"):
                    self.fail("must not run without the lock")

    @skipUnless(sys.platform == "linux" and os.geteuid() == 0, "requires Linux and a second UID")
    def test_linux_cross_uid_lock_permissions_and_exclusion(self):
        os.chmod(self._tmpdir, 0o755)
        digest = hashlib.sha256(b"example").hexdigest()
        lock_path = os.path.join(self._tmpdir, f".plugin-reload-{digest}.lock")
        with _plugin_reload_lock(self._tmpdir, "example"):
            pass
        inode = os.stat(lock_path).st_ino
        code = '''
import django, os, sys
django.setup()
from apps.plugins.loader import _plugin_reload_lock, PluginReloadLockError
try:
    with _plugin_reload_lock(sys.argv[1], sys.argv[2], wait=False):
        print(os.geteuid())
except BlockingIOError:
    sys.exit(3)
except PluginReloadLockError:
    sys.exit(4)
'''

        def attempt(key="example"):
            return subprocess.run(
                [sys.executable, "-c", code, self._tmpdir, key],
                user=65534, group=65534, capture_output=True, text=True, timeout=20,
                env=dict(os.environ, DISPATCHARR_SKIP_PLUGIN_AUTODISCOVERY="1"),
            )

        result = attempt()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("65534", result.stdout)
        with _plugin_reload_lock(self._tmpdir, "example"):
            self.assertEqual(attempt().returncode, 3)
        self.assertEqual(os.stat(lock_path).st_ino, inode)
        os.chmod(lock_path, 0o600)
        self.assertEqual(attempt().returncode, 4)  # Existing unreadable lock.
        self.assertEqual(attempt("missing").returncode, 4)  # Unwritable directory.

    def test_action_holds_shared_lock_only_during_execution(self):
        worker = self._make_worker()
        digest = hashlib.sha256(b"example").hexdigest()
        path = os.path.join(self._tmpdir, f".plugin-reload-{digest}.lock")

        def run_action(*args):
            with open(path, "a", encoding="utf-8") as lock_file:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return {"status": "ok"}

        with patch.object(worker, "_run_action", side_effect=run_action):
            self.assertEqual(worker.run_action("example", "run"), {"status": "ok"})
        with _plugin_reload_lock(self._tmpdir, "example"):
            pass

    def test_action_retries_a_revision_changed_before_shared_lock(self):
        worker = self._make_worker()
        peer = self._make_worker()
        worker.discover_plugins(sync_db=False)
        changed = False

        @contextlib.contextmanager
        def lock(directory, key, **kwargs):
            nonlocal changed
            if kwargs.get("shared") and not changed:
                changed = True
                peer._touch_reload_token(keys=[key])
            with _plugin_reload_lock(directory, key, **kwargs):
                yield

        with patch("apps.plugins.loader._plugin_reload_lock", side_effect=lock), patch.object(
            worker, "_run_action", return_value={"status": "ok"}
        ) as action:
            self.assertEqual(worker.run_action("example", "run"), {"status": "ok"})
        action.assert_called_once()
        self.assertEqual(worker._applied_reload_state, peer._read_reload_state())

    def test_unloading_namespace_subpackage_after_parent_is_safe(self):
        """Namespace paths can fail after their parent is removed from sys.modules."""
        worker = self._make_worker()
        package_name = "_dispatcharr_plugin_test_namespace"
        subpackage_name = f"{package_name}.pws"
        os.makedirs(os.path.join(self._tmpdir, "pws"))
        worker._ensure_namespace_package(package_name, self._tmpdir)
        importlib.import_module(subpackage_name)

        try:
            worker._unload_path_modules(self._tmpdir)

            self.assertNotIn(package_name, sys.modules)
            self.assertNotIn(subpackage_name, sys.modules)
        finally:
            for name in list(sys.modules):
                if name == package_name or name.startswith(f"{package_name}."):
                    sys.modules.pop(name, None)

"""An unrelated plugin mutation must leave a live exporter available."""
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection, transaction
from django.test import TransactionTestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.plugins.api_views import PluginImportAPIView, PluginEnabledAPIView, PluginDeleteAPIView
from apps.plugins.loader import PluginManager
from apps.plugins.models import PluginConfig


EXPORTER = '''
import socket

class Plugin:
    name = "Exporter"
    def __init__(self):
        self.server = None
        self.starts = 0
        self.losses = 0

    def on_leader_acquired(self, context):
        self.starts += 1
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(0.05)
        self.server = server
        self.port = server.getsockname()[1]
        def serve(stop):
            try:
                while not stop.is_set():
                    try:
                        client, _ = server.accept()
                    except socket.timeout:
                        continue
                    with client:
                        client.recv(4096)
                        client.sendall(b"HTTP/1.0 200 OK\\r\\n\\r\\nmetric 1\\n")
            finally:
                server.close()
        context["start_service"](serve)

    def on_leader_lost(self, context):
        self.losses += 1
        self.server = None
'''


class LeaseStore:
    def __init__(self):
        self.owners = {}

    def set(self, key, owner, **kwargs):
        if key in self.owners:
            return False
        self.owners[key] = owner
        return True

    def eval(self, script, count, key, *args):
        if count != 1:
            return 1  # Advisory health publication.
        if self.owners.get(key) != args[0]:
            return 0
        if "DEL" in script:
            del self.owners[key]
        return 1


class TargetedRefreshTests(TransactionTestCase):
    def setUp(self):
        preferred = patch("apps.plugins.loader.is_web", return_value=True)
        preferred.start()
        self.addCleanup(preferred.stop)
        advertisement = patch.object(PluginManager, "_advertise_candidate")
        advertisement.start()
        self.addCleanup(advertisement.stop)
        self.root = tempfile.mkdtemp(prefix="targeted-plugin-refresh-")
        self.env = patch.dict(os.environ, {"DISPATCHARR_PLUGINS_DIR": self.root})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.leases = LeaseStore()
        self.workers = [PluginManager(), PluginManager()]
        for index, worker in enumerate(self.workers):
            worker.worker_id = f"worker-{index}"
            worker._leader_redis_client = lambda: self.leases
            self.addCleanup(worker.release_all_leaderships)
        self.write_plugin("exporter", EXPORTER)
        PluginConfig.objects.create(key="exporter", enabled=True, ever_enabled=True)
        for worker in self.workers:
            worker.discover_plugins(sync_db=False)
        self.workers[0]._leadership_tick()
        self.exporter = self.workers[0].get_plugin("exporter")
        self.follower = self.workers[1].get_plugin("exporter")
        self.assert_exporter_available()

    def write_plugin(self, key, code="class Plugin:\n    name = 'Other'\n"):
        path = os.path.join(self.root, key)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "plugin.py"), "w", encoding="utf-8") as source:
            source.write(code)

    def assert_exporter_available(self):
        self.assertIs(self.workers[0].get_plugin("exporter"), self.exporter)
        self.assertIs(self.workers[1].get_plugin("exporter"), self.follower)
        instance = self.exporter.instance
        self.assertEqual(instance.starts, 1)
        self.assertEqual(instance.losses, 0)
        with socket.create_connection(("127.0.0.1", instance.port), timeout=1) as client:
            client.sendall(b"GET /metrics HTTP/1.0\r\n\r\n")
            self.assertIn(b"metric 1", client.recv(4096))

    def catch_up(self):
        for worker in self.workers:
            worker._leadership_tick()
        self.assert_exporter_available()

    def request(self, view, method, key=None, data=None):
        request = getattr(APIRequestFactory(), method)("/api/plugins/", data=data or {})
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, user_level=10))
        with patch.object(PluginManager, "get", return_value=self.workers[1]), patch(
            "apps.accounts.permissions.network_access_allowed", return_value=True
        ):
            return view.as_view()(request, **({"key": key} if key else {}))

    def import_other(self, overwrite=False):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("other/plugin.py", "class Plugin:\n    name = 'Other'\n")
        upload = SimpleUploadedFile("other.zip", archive.getvalue(), content_type="application/zip")
        response = self.request(PluginImportAPIView, "post", data={"file": upload, "overwrite": overwrite})
        self.assertEqual(response.status_code, 200, response.data)

    def test_zip_install_update_enable_disable_reload_delete_preserve_live_service(self):
        self.import_other()
        self.catch_up()
        response = self.request(PluginEnabledAPIView, "post", "other", {"enabled": True})
        self.assertEqual(response.status_code, 200, response.data)
        self.catch_up()
        self.import_other(overwrite=True)
        self.catch_up()
        self.assertTrue(self.workers[1].reload_plugin("other"))
        self.catch_up()
        response = self.request(PluginEnabledAPIView, "post", "other", {"enabled": False})
        self.assertEqual(response.status_code, 200, response.data)
        self.catch_up()
        response = self.request(PluginDeleteAPIView, "delete", "other")
        self.assertEqual(response.status_code, 200, response.data)
        self.catch_up()

    def test_multiple_pending_changes_and_missed_token(self):
        for key in ("first", "second"):
            self.write_plugin(key)
            PluginConfig.objects.create(key=key, enabled=True, ever_enabled=True)
            self.workers[1].discover_plugins(sync_db=False, changed_keys=[key])
        os.unlink(self.workers[0]._reload_token_path)
        self.catch_up()
        self.assertIsNotNone(self.workers[0].get_plugin("first").instance)
        self.assertIsNotNone(self.workers[0].get_plugin("second").instance)

    def test_install_in_another_process_preserves_live_service(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires a shared PostgreSQL test database")
        code = '''
import django, os
django.setup()
from apps.plugins.loader import PluginManager
from apps.plugins.models import PluginConfig
worker = PluginManager()
worker.discover_plugins(sync_db=False)
path = os.path.join(worker.plugins_dir, "other")
os.makedirs(path)
with open(os.path.join(path, "plugin.py"), "w") as source:
    source.write("class Plugin: pass\\n")
PluginConfig.objects.create(key="other", enabled=True, ever_enabled=True)
worker.discover_plugins(sync_db=False, changed_keys=["other"])
'''
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
            env=dict(os.environ, POSTGRES_DB=connection.settings_dict["NAME"],
                     DISPATCHARR_SKIP_PLUGIN_AUTODISCOVERY="1"),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.catch_up()
        self.assertIsNotNone(self.workers[0].get_plugin("other").instance)

    def test_deleted_plugin_and_reinstall_are_seen_by_delayed_worker(self):
        self.write_plugin("other")
        PluginConfig.objects.create(key="other", enabled=True, ever_enabled=True)
        self.workers[1].discover_plugins(sync_db=False, changed_keys=["other"])
        self.catch_up()
        old = self.workers[0].get_plugin("other")
        shutil.rmtree(os.path.join(self.root, "other"))
        PluginConfig.objects.filter(key="other").delete()
        self.workers[1].discover_plugins(sync_db=False, changed_keys=["other"])
        self.write_plugin("other")
        PluginConfig.objects.create(key="other", enabled=True, ever_enabled=True)
        self.workers[1].discover_plugins(sync_db=False, changed_keys=["other"])
        self.catch_up()
        self.assertIsNot(self.workers[0].get_plugin("other"), old)

    def test_explicit_all_reload_restarts_exporter(self):
        self.workers[0].discover_plugins(sync_db=False, force_reload=True)
        self.assertEqual(self.exporter.instance.losses, 1)
        self.workers[0]._leadership_tick()
        replacement = self.workers[0].get_plugin("exporter")
        self.assertIsNot(replacement, self.exporter)
        self.assertEqual(replacement.instance.starts, 1)

    def test_restart_discovers_current_plugins_without_replacing_other_workers(self):
        self.import_other()
        self.catch_up()
        worker = PluginManager()
        worker.discover_plugins(sync_db=False)
        self.assertIsNotNone(worker.get_plugin("other"))
        self.assert_exporter_available()

    def test_rollback_does_not_publish_and_local_registry_recovers(self):
        self.write_plugin("other")
        PluginConfig.objects.create(key="other", enabled=True, ever_enabled=True)
        self.workers[1].discover_plugins(sync_db=False, changed_keys=["other"])
        self.catch_up()
        state = self.workers[1]._read_reload_state()
        with self.assertRaisesRegex(ValueError, "rollback"):
            with transaction.atomic():
                PluginConfig.objects.filter(key="other").update(enabled=False)
                self.workers[1].discover_plugins(sync_db=False, changed_keys=["other"])
                self.assertIsNone(self.workers[1].get_plugin("other").instance)
                self.assertEqual(self.workers[1]._read_reload_state(), state)
                raise ValueError("rollback")
        self.catch_up()
        self.assertIsNotNone(self.workers[1].get_plugin("other").instance)
        self.assertEqual(self.workers[1]._read_reload_state(), state)

    def test_concurrent_publishers_preserve_every_revision(self):
        barrier = threading.Barrier(3)
        failures = []

        def publish(worker, key):
            try:
                barrier.wait(timeout=2)
                for _ in range(5):
                    worker._touch_reload_token(keys=[key])
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=publish, args=(worker, key))
                   for worker, key in zip(self.workers, ("first", "second"))]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=2)
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(set(self.workers[0]._read_reload_state()["plugins"]), {"first", "second"})
        self.catch_up()

    def test_invalid_state_falls_back_to_full_discovery(self):
        with open(self.workers[0]._reload_state_path, "w", encoding="utf-8") as state:
            json.dump({"version": 99}, state)
        with self.assertLogs("apps.plugins.loader", level="WARNING"):
            self.workers[0].discover_plugins(sync_db=False, use_cache=True)
        self.assertIsNot(self.workers[0].get_plugin("exporter"), self.exporter)
        self.assertEqual(self.exporter.instance.losses, 1)
        replacement = self.workers[0].get_plugin("exporter")
        self.workers[0].discover_plugins(sync_db=False, use_cache=True)
        self.assertIs(self.workers[0].get_plugin("exporter"), replacement)

    def test_failed_state_publication_is_not_acknowledged(self):
        state = self.workers[1]._read_reload_state()
        with patch("apps.plugins.loader.os.replace", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(OSError, "Cannot publish plugin revisions"):
                self.workers[1].discover_plugins(sync_db=False, changed_keys=["other"])
        self.assertEqual(self.workers[1]._read_reload_state(), state)
        self.assert_exporter_available()

    def test_stale_service_starter_cannot_start_for_replacement(self):
        starter = self.workers[0]._make_service_starter(self.exporter)
        self.workers[0].discover_plugins(sync_db=False, changed_keys=["exporter"])
        self.workers[0]._leadership_tick()
        with self.assertRaisesRegex(RuntimeError, "without leadership"):
            starter(lambda stop: stop.wait())

    def test_failure_clears_service_reference_and_other_worker_recovers(self):
        worker = self.workers[0]
        worker._service_runner.stop("exporter")
        # Simulate an unexpected failure of the formerly running service.
        worker._service_runner._services["exporter"].state = "failed"
        worker._leadership_tick()
        self.assertIsNone(self.exporter.instance.server)
        self.assertGreater(worker._service_retry_at["exporter"], 0)
        self.workers[1]._leadership_tick()
        instance = self.follower.instance
        self.assertEqual(instance.starts, 1)
        with socket.create_connection(("127.0.0.1", instance.port), timeout=1) as client:
            client.sendall(b"GET /metrics HTTP/1.0\r\n\r\n")
            self.assertIn(b"metric 1", client.recv(4096))

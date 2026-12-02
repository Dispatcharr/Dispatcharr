import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import User
from apps.plugins.api_views import PluginFrontendSourceAPIView


class PluginFrontendSourceTests(SimpleTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = self.directory.name
        self.factory = APIRequestFactory()
        self.manifest = {"manifest_version": 2, "frontend": {
            "entry": "page.jsx", "pages": [{"id": "home", "label": "Home"}],
        }}
        with open(os.path.join(self.path, "page.jsx"), "w", encoding="utf-8") as source:
            source.write("export default function Page() { return <div>Hello</div>; }")

    def fetch(self, *, level=User.UserLevel.ADMIN, acknowledged=True, allowed=True, enabled=True, loaded=True, params=None):
        with open(os.path.join(self.path, "plugin.json"), "w", encoding="utf-8") as file:
            json.dump(self.manifest, file)
        request = self.factory.get("/api/plugins/plugins/test/frontend/", params or {})
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, user_level=level))
        cfg = SimpleNamespace(acknowledged_capabilities=["plugin_frontend"] if acknowledged else []) if enabled else None
        plugin = SimpleNamespace(loaded=loaded, manifest_compatible=True, path=self.path)
        with patch("apps.accounts.permissions.network_access_allowed", return_value=True), \
             patch("apps.plugins.api_views.plugins_allowed", return_value=allowed), \
             patch("apps.plugins.api_views.PluginConfig.objects.filter") as config_filter, \
             patch("apps.plugins.api_views.PluginManager.get") as manager:
            config_filter.return_value.first.return_value = cfg
            manager.return_value.get_plugin.return_value = plugin
            return PluginFrontendSourceAPIView.as_view()(request, key="test")

    def test_admin_can_fetch_acknowledged_frontend_source(self):
        response = self.fetch()
        self.assertEqual(response.status_code, 200)
        self.assertIn("<div>Hello</div>", response.data["source"])
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_legacy_version_cannot_fetch_source(self):
        for version in (0,):
            with self.subTest(version=version):
                self.manifest["manifest_version"] = version
                self.assertEqual(self.fetch().status_code, 404)

    def test_v1_and_v2_can_fetch_source(self):
        for version in (1, 2):
            with self.subTest(version=version):
                self.manifest["manifest_version"] = version
                self.assertEqual(self.fetch().status_code, 200)

    def test_unknown_future_version_cannot_fetch_source(self):
        self.manifest["manifest_version"] = 3
        self.assertEqual(self.fetch().status_code, 404)

    def test_acknowledgement_and_admin_required(self):
        self.assertEqual(self.fetch(acknowledged=False).status_code, 404)
        self.assertEqual(self.fetch(level=User.UserLevel.STANDARD).status_code, 403)

    def test_safe_mode_blocks_previously_loaded_plugin(self):
        self.assertEqual(self.fetch(allowed=False).status_code, 404)

    def test_disabled_or_unloaded_plugin_cannot_serve_source(self):
        self.assertEqual(self.fetch(enabled=False).status_code, 404)
        self.assertEqual(self.fetch(loaded=False).status_code, 404)

    def test_symlink_is_rejected(self):
        os.symlink("page.jsx", os.path.join(self.path, "link.jsx"))
        self.manifest["frontend"]["entry"] = "link.jsx"
        self.assertEqual(self.fetch().status_code, 404)

    def test_oversized_source_is_rejected(self):
        with open(os.path.join(self.path, "page.jsx"), "wb") as source:
            source.write(b"x" * (PluginFrontendSourceAPIView.max_source_bytes + 1))
        self.assertEqual(self.fetch().status_code, 404)

    def test_symlinked_directory_is_rejected(self):
        os.symlink(self.path, os.path.join(self.path, "linked"))
        self.manifest["frontend"]["entry"] = "linked/page.jsx"
        self.assertEqual(self.fetch().status_code, 404)

    def test_relative_modules_are_limited_to_ui_directory(self):
        os.mkdir(os.path.join(self.path, "ui"))
        os.mkdir(os.path.join(self.path, "ui", "components"))
        with open(os.path.join(self.path, "ui", "main.jsx"), "w") as file:
            file.write("export default function App() {}")
        with open(os.path.join(self.path, "ui", "components", "card.jsx"), "w") as file:
            file.write("export const Card = 1")
        self.manifest["frontend"]["entry"] = "ui/main.jsx"
        initial = self.fetch()
        revision = initial.data["revision"]
        self.assertEqual(initial.data["entry"], "main.jsx")
        response = self.fetch(params={"module": "components/card.jsx", "revision": revision})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["source"], "export const Card = 1")
        for module in ("../page.jsx", "/page.jsx", "components/../main.jsx", "components/card.py"):
            with self.subTest(module=module):
                self.assertEqual(self.fetch(params={"module": module, "revision": revision}).status_code, 404)
        self.assertEqual(self.fetch(params={"module": "components/card.jsx"}).status_code, 404)
        self.assertEqual(self.fetch(params={"module": "components/card.jsx", "revision": "stale"}).status_code, 409)
        os.symlink("card.jsx", os.path.join(self.path, "ui", "components", "link.jsx"))
        # Creating an entry in the UI directory does not change the root revision.
        self.assertEqual(self.fetch(params={"module": "components/link.jsx", "revision": revision}).status_code, 404)

    def test_changed_plugin_directory_rejects_stale_module_requests(self):
        revision = self.fetch().data["revision"]
        os.mkdir(os.path.join(self.path, "new-directory"))
        self.assertEqual(self.fetch(params={"module": "page.jsx", "revision": revision}).status_code, 409)

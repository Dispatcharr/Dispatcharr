from unittest import TestCase
from types import SimpleNamespace

from apps.plugins.loader import PluginManager, normalize_frontend, public_frontend_metadata
from apps.plugins.capabilities import compute_effective_capabilities


class FrontendManifestTests(TestCase):
    def test_hidden_action_survives_normalization(self):
        manager = object.__new__(PluginManager)
        actions = manager._normalize_actions([
            {"id": "page_data", "label": "Page data", "hidden": True},
            {"id": "refresh", "label": "Refresh"},
        ])
        self.assertTrue(actions[0]["hidden"])
        self.assertFalse(actions[1]["hidden"])

    def setUp(self):
        self.manifest = {"frontend": {"entry": "ui/dashboard.jsx", "pages": [
            {"id": "overview", "label": "Overview"},
            {"id": "history", "label": "History"},
        ]}}

    def test_only_explicitly_supported_versions_accept_frontend(self):
        for version in (0, 3, 4, 100):
            with self.subTest(version=version):
                self.assertIsNone(normalize_frontend(self.manifest, version))
        for version in (1, 2):
            with self.subTest(version=version):
                self.assertEqual(normalize_frontend(self.manifest, version), self.manifest["frontend"])

    def test_frontend_capability_is_inferred_from_v1(self):
        for version in (0, 1, 2, 3):
            with self.subTest(version=version):
                self.manifest["manifest_version"] = version
                self.assertEqual("plugin_frontend" in compute_effective_capabilities(self.manifest), version in (1, 2))

    def test_invalid_entries_are_rejected(self):
        for entry in ("../file.jsx", "/file.jsx", "ui/../file.jsx", "ui\\file.jsx", "file.js", "./file.jsx"):
            with self.subTest(entry=entry):
                self.manifest["frontend"]["entry"] = entry
                self.assertIsNone(normalize_frontend(self.manifest, 2))

    def test_duplicate_and_invalid_page_ids_are_rejected(self):
        for pages in ([{"id": "a", "label": "A"}, {"id": "a", "label": "B"}],
                      [{"id": "../a", "label": "A"}], [{"id": "a", "label": " "}], []):
            with self.subTest(pages=pages):
                self.manifest["frontend"]["pages"] = pages
                self.assertIsNone(normalize_frontend(self.manifest, 2))

    def test_page_icon_is_preserved_and_validated(self):
        self.manifest["frontend"]["pages"][0]["icon"] = "chart"
        self.assertEqual(normalize_frontend(self.manifest, 2)["pages"][0]["icon"], "chart")
        self.manifest["frontend"]["pages"][0]["icon"] = "../bad"
        self.assertIsNone(normalize_frontend(self.manifest, 2))

    def test_page_category_is_normalized_and_validated(self):
        self.manifest["frontend"]["pages"][0]["category"] = "  Analytics  "
        self.assertEqual(normalize_frontend(self.manifest, 2)["pages"][0]["category"], "Analytics")
        for category in (" ", 5, "x" * 61):
            with self.subTest(category=category):
                self.manifest["frontend"]["pages"][0]["category"] = category
                self.assertIsNone(normalize_frontend(self.manifest, 2))

    def test_public_metadata_requires_acknowledgement_and_safe_mode_clear(self):
        plugin = SimpleNamespace(manifest_schema_version=2, manifest_compatible=True, frontend=self.manifest["frontend"])
        config = SimpleNamespace(enabled=True, acknowledged_capabilities=["plugin_frontend"])
        self.assertEqual(public_frontend_metadata(plugin, config, plugins_enabled=True), {
            "pages": self.manifest["frontend"]["pages"], "contract": 1,
        })
        self.assertIsNone(public_frontend_metadata(plugin, config, plugins_enabled=False))
        config.acknowledged_capabilities = []
        self.assertIsNone(public_frontend_metadata(plugin, config, plugins_enabled=True))
        config.acknowledged_capabilities = ["plugin_frontend"]
        config.enabled = False
        self.assertIsNone(public_frontend_metadata(plugin, config, plugins_enabled=True))
        config.enabled = True
        for version in (0, 3, 4):
            plugin.manifest_schema_version = version
            self.assertIsNone(public_frontend_metadata(plugin, config, plugins_enabled=True))
        for version in (1, 2):
            plugin.manifest_schema_version = version
            self.assertEqual(public_frontend_metadata(plugin, config, plugins_enabled=True)["contract"], 1)

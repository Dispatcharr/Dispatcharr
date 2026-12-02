import io
import json
import tempfile
import zipfile

from django.test import SimpleTestCase

from apps.plugins.api_views import (
    MAX_PLUGIN_MANIFEST_BYTES,
    _effective_capabilities_from_zip,
    _install_plugin_from_zip,
)


class PluginManifestArchiveTests(SimpleTestCase):
    def archive(self, manifest_name, content):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
            zipped.writestr("example/plugin.py", "class Plugin: pass")
            zipped.writestr(manifest_name, content)
        archive.seek(0)
        return archive

    def test_preview_matches_normalized_install_path(self):
        manifest = {"manifest_version": 2, "frontend": {"entry": "page.jsx", "pages": []}}
        archive = self.archive("example/./plugin.json", json.dumps(manifest))
        self.assertIn("plugin_frontend", _effective_capabilities_from_zip(archive))

    def test_preview_matches_last_normalized_duplicate(self):
        archive = self.archive("example/plugin.json", '{"manifest_version": 2}')
        with zipfile.ZipFile(archive, "a") as zipped:
            zipped.writestr("example/./plugin.json", '{"manifest_version": 2, "frontend": {}}')
        archive.seek(0)
        self.assertIn("plugin_frontend", _effective_capabilities_from_zip(archive))

    def test_oversized_manifest_is_rejected_before_install(self):
        archive = self.archive("example/plugin.json", b" " * (MAX_PLUGIN_MANIFEST_BYTES + 1))
        self.assertEqual(_effective_capabilities_from_zip(archive), [])
        with tempfile.TemporaryDirectory() as directory:
            result = _install_plugin_from_zip(archive, directory, file_name="example.zip")
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "Plugin manifest is too large")

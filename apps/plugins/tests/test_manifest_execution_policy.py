from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import os
import tempfile

from apps.plugins.capabilities import manifest_supported
from apps.plugins.loader import PluginManager
from apps.plugins.api_views import PluginEnabledAPIView, PluginRunAPIView
from rest_framework.test import APIRequestFactory, force_authenticate


class ManifestExecutionPolicyTests(TestCase):
    def test_invalid_and_unknown_versions_are_not_legacy(self):
        self.assertTrue(manifest_supported({}, '0.34.1'))
        for version in (None, True, -1, 1.5, float('inf'), 'bad', '9' * 5000, 3, 99):
            with self.subTest(version=version):
                self.assertFalse(manifest_supported({'manifest_version': version}, '0.34.1'))
        self.assertTrue(manifest_supported({'manifest_version': '2'}, '0.34.1'))

    def test_development_build_only_accepts_known_compatible_versions(self):
        self.assertTrue(manifest_supported({'manifest_version': 2}, '0.33.0', is_dev_build=True))
        self.assertFalse(manifest_supported({'manifest_version': 2}, '0.32.0', is_dev_build=True))
        self.assertFalse(manifest_supported({'manifest_version': 3}, '99.0.0', is_dev_build=True))

    def test_incompatible_plugins_are_listed_without_importing_code(self):
        manager = object.__new__(PluginManager)
        manager._resolve_alias_name = Mock(return_value=None)
        manager._normalize_fields = Mock(return_value=[])
        manager._normalize_actions = Mock(return_value=[])
        manager._load_plugin = Mock()
        cfg = SimpleNamespace(enabled=True, ever_enabled=True, version='', description='')
        for manifest, app_version in [({'manifest_version': 3}, '0.34.1'),
                                      ({'manifest_version': 'bad'}, '0.34.1'),
                                      ({'manifest_version': 2}, '0.33.0')]:
            with self.subTest(manifest=manifest, app_version=app_version), \
                 patch('apps.plugins.loader.__version__', app_version), \
                 patch('apps.plugins.loader.__timestamp__', None):
                manager._read_manifest = Mock(return_value=(manifest, True))
                plugin, package, alias = manager._load_and_merge_plugin_entry(
                    'example', 'example', '/example', cfg=cfg, force_reload=False, previous_package=None,
                )
                self.assertFalse(plugin.manifest_compatible)
                self.assertFalse(plugin.loaded)
                self.assertIsNone(package)
                self.assertIsNone(alias)
                manager._load_plugin.assert_not_called()

    def test_low_level_loader_rechecks_manifest_before_import(self):
        manager = object.__new__(PluginManager)
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, 'plugin.json'), 'w') as file:
                json.dump({'manifest_version': 3}, file)
            with open(os.path.join(directory, 'plugin.py'), 'w') as file:
                file.write('raise RuntimeError("plugin code should not execute")')
            with patch('apps.plugins.loader.require_plugins_allowed'), \
                 patch('apps.plugins.loader._use_plugin_sources') as import_sources:
                result = manager._load_plugin(
                    'example', directory, folder_name='example', force_reload=False,
                    previous_package=None, storage_key='example', manifest_schema_version=2,
                )
            self.assertEqual(result, (None, None))
            import_sources.assert_not_called()

    def test_incompatible_plugin_cannot_be_enabled_or_run(self):
        manager = Mock()
        manager.get_plugin.return_value = SimpleNamespace(manifest_compatible=False)
        factory = APIRequestFactory()
        admin = SimpleNamespace(is_authenticated=True, user_level=10)
        with patch('apps.accounts.permissions.network_access_allowed', return_value=True), \
             patch('apps.plugins.api_views.PluginManager.get', return_value=manager), \
             patch('apps.plugins.api_views.PluginConfig.objects.get', return_value=SimpleNamespace(enabled=True)):
            enable = factory.post('/plugins/example/enabled/', {'enabled': True}, format='json')
            force_authenticate(enable, user=admin)
            self.assertEqual(PluginEnabledAPIView.as_view()(enable, key='example').status_code, 400)
            run = factory.post('/plugins/example/run/', {'action': 'execute'}, format='json')
            force_authenticate(run, user=admin)
            self.assertEqual(PluginRunAPIView.as_view()(run, key='example').status_code, 400)

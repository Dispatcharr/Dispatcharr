import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from apps.plugins.loader import LoadedPlugin, PluginManager


class DynamicFieldRefreshTests(TestCase):
    def setUp(self):
        self.manager = object.__new__(PluginManager)
        self.manager._lock = threading.RLock()
        self.instance = SimpleNamespace(get_fields=Mock(return_value=[
            {"id": "layout", "label": "Layout", "type": "select", "options": [
                {"value": "custom:123", "label": "Custom"},
            ]},
        ]))
        self.plugin = LoadedPlugin(key="example", name="Example", instance=self.instance,
                                   loaded=True, path="/example", data_dir="/example-data",
                                   fields=[{"id": "old", "type": "string"}])
        self.manager._registry = {"example": self.plugin}
        self.manager._get_logo_url = Mock(return_value=None)
        self.config = SimpleNamespace(key="example", slug="", enabled=True, ever_enabled=True,
                                      settings={"updated": True}, acknowledged_capabilities=[],
                                      installed_version_is_prerelease=False, source_repo_id=None,
                                      source_repo=None, deprecated=False)

    def list_plugins(self):
        with patch("apps.plugins.models.PluginConfig.objects.select_related") as configs, \
             patch("apps.plugins.models.PluginRepo.objects.filter", return_value=[]), \
             patch("apps.plugins.loader.plugins_allowed", return_value=True):
            configs.return_value.all.return_value = [self.config]
            return self.manager.list_plugins()[0]

    def test_only_opted_in_plugin_refreshes_fields(self):
        self.assertEqual(self.list_plugins()["fields"], self.plugin.fields)
        self.instance.get_fields.assert_not_called()
        self.plugin.dynamic_fields = True
        fields = self.list_plugins()["fields"]
        self.assertEqual(fields[0]["options"][0]["value"], "custom:123")
        self.assertEqual(self.instance.get_fields.call_args.args[0]["settings"], {"updated": True})
        self.assertEqual(self.plugin.fields[0]["id"], "old")

    def test_disabled_plugin_does_not_run_and_failure_uses_cached_fields(self):
        self.plugin.dynamic_fields = True
        self.config.enabled = False
        self.assertEqual(self.list_plugins()["fields"], self.plugin.fields)
        self.instance.get_fields.assert_not_called()
        self.config.enabled = True
        self.instance.get_fields.side_effect = ValueError("bad plugin")
        with self.assertLogs("apps.plugins.loader", level="ERROR"):
            self.assertEqual(self.list_plugins()["fields"], self.plugin.fields)

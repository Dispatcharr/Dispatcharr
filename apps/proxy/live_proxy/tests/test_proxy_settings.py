"""Tests for proxy settings defaults, serializer validation, and migrations."""

from importlib import import_module
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.test import SimpleTestCase, TestCase

from apps.proxy.config import TSConfig
from apps.proxy.live_proxy.config_helper import ConfigHelper
from apps.proxy.live_proxy.input.manager import StreamManager
from core.models import CoreSettings
from core.serializers import CoreSettingsSerializer, ProxySettingsSerializer

MIGRATION_0026 = import_module("core.migrations.0026_add_channel_client_wait_period")


class TSConfigProxySettingsDefaultsTests(SimpleTestCase):
    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_channel_init_grace_period_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_channel_init_grace_period(), 60)

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_channel_client_wait_period_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_channel_client_wait_period(), 5)

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_init_min_buffer_seconds_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_init_min_buffer_seconds(), 2)

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_init_buffer_max_wait_seconds_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_init_buffer_max_wait_seconds(), 3)

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_stream_startup_timeout_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_stream_startup_timeout(), 8)

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_connection_timeout_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_connection_timeout(), 10)

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_validate_redirect_urls_default(self, _mock_settings):
        self.assertTrue(TSConfig.get_validate_redirect_urls())

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_max_retries_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_max_retries(), 3)

    @patch.object(TSConfig, "get_proxy_settings", return_value={})
    def test_stream_retry_timeout_default(self, _mock_settings):
        self.assertEqual(TSConfig.get_stream_retry_timeout(), 3)

    @patch.object(
        TSConfig,
        "get_proxy_settings",
        return_value={
            "channel_init_grace_period": 120,
            "channel_client_wait_period": 15,
            "stream_startup_timeout": 5,
            "connection_timeout": 12,
            "validate_redirect_urls": False,
            "max_retries": 5,
            "stream_retry_timeout": 10,
        },
    )
    def test_settings_override_db_values(self, _mock_settings):
        self.assertEqual(TSConfig.get_channel_init_grace_period(), 120)
        self.assertEqual(TSConfig.get_channel_client_wait_period(), 15)
        self.assertEqual(TSConfig.get_stream_startup_timeout(), 5)
        self.assertEqual(TSConfig.get_connection_timeout(), 12)
        self.assertFalse(TSConfig.get_validate_redirect_urls())
        self.assertEqual(TSConfig.get_max_retries(), 5)
        self.assertEqual(TSConfig.get_stream_retry_timeout(), 10)


class HealthInactivityThresholdTests(SimpleTestCase):
    """A connection with no data yet uses stream_startup_timeout."""

    def _manager(self, awaiting_data):
        sm = StreamManager.__new__(StreamManager)
        sm.connected = True
        sm._connection_awaiting_data = awaiting_data
        return sm

    @patch.object(ConfigHelper, "stream_startup_timeout", return_value=8)
    @patch.object(ConfigHelper, "connection_timeout", return_value=10)
    def test_new_connection_uses_stream_startup_timeout(self, _conn, _startup):
        self.assertEqual(self._manager(True)._health_inactivity_threshold(), 8)

    @patch.object(ConfigHelper, "stream_startup_timeout", return_value=8)
    @patch.object(ConfigHelper, "connection_timeout", return_value=10)
    def test_connection_with_data_uses_connection_timeout(self, _conn, _startup):
        self.assertEqual(self._manager(False)._health_inactivity_threshold(), 10)

    @patch.object(ConfigHelper, "channel_init_grace_period", return_value=60)
    @patch.object(ConfigHelper, "stream_startup_timeout", return_value=8)
    @patch.object(ConfigHelper, "connection_timeout", return_value=10)
    def test_no_other_stream_and_empty_buffer_waits_the_init_grace(self, _conn, _startup, _grace):
        sm = self._manager(True)
        sm._startup_failover_exhausted = True
        sm.buffer = MagicMock(index=0)
        self.assertEqual(sm._health_inactivity_threshold(), 60)

    @patch.object(ConfigHelper, "channel_init_grace_period", return_value=60)
    @patch.object(ConfigHelper, "stream_startup_timeout", return_value=8)
    @patch.object(ConfigHelper, "connection_timeout", return_value=10)
    def test_no_other_stream_but_buffer_has_data_uses_connection_timeout(self, _conn, _startup, _grace):
        sm = self._manager(True)
        sm._startup_failover_exhausted = True
        sm.buffer = MagicMock(index=4)
        self.assertEqual(sm._health_inactivity_threshold(), 10)

    @patch.object(ConfigHelper, "channel_init_grace_period", return_value=60)
    @patch.object(ConfigHelper, "stream_startup_timeout", return_value=8)
    @patch.object(ConfigHelper, "connection_timeout", return_value=10)
    def test_connection_that_sent_data_never_uses_the_init_grace(self, _conn, _startup, _grace):
        sm = self._manager(False)
        sm._startup_failover_exhausted = True
        sm.buffer = MagicMock(index=0)
        self.assertEqual(sm._health_inactivity_threshold(), 10)


class ProxySettingsSerializerTests(SimpleTestCase):
    def _valid_payload(self, **overrides):
        payload = {
            "buffering_timeout": 15,
            "buffering_speed": 1.0,
            "redis_chunk_ttl": 60,
            "channel_shutdown_delay": 0,
            "channel_init_grace_period": 60,
            "channel_client_wait_period": 5,
            "new_client_behind_seconds": 6,
            "init_min_buffer_seconds": 2,
            "init_buffer_max_wait_seconds": 3,
            "stream_startup_timeout": 8,
            "connection_timeout": 10,
            "validate_redirect_urls": True,
            "max_retries": 3,
            "stream_retry_timeout": 3,
        }
        payload.update(overrides)
        return payload

    def test_accepts_new_client_wait_period(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload())
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["channel_client_wait_period"], 5)

    def test_accepts_init_buffer_knobs(self):
        serializer = ProxySettingsSerializer(
            data=self._valid_payload(
                init_min_buffer_seconds=4,
                init_buffer_max_wait_seconds=5,
            )
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["init_min_buffer_seconds"], 4)
        self.assertEqual(serializer.validated_data["init_buffer_max_wait_seconds"], 5)

    def test_init_buffer_knobs_default_when_omitted(self):
        payload = self._valid_payload()
        payload.pop("init_min_buffer_seconds")
        payload.pop("init_buffer_max_wait_seconds")
        serializer = ProxySettingsSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["init_min_buffer_seconds"], 2)
        self.assertEqual(serializer.validated_data["init_buffer_max_wait_seconds"], 3)

    def test_init_min_buffer_rejects_above_120(self):
        serializer = ProxySettingsSerializer(
            data=self._valid_payload(init_min_buffer_seconds=121)
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("init_min_buffer_seconds", serializer.errors)

    def test_init_buffer_max_wait_rejects_above_120(self):
        serializer = ProxySettingsSerializer(
            data=self._valid_payload(init_buffer_max_wait_seconds=121)
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("init_buffer_max_wait_seconds", serializer.errors)

    def test_init_buffer_settings_reject_negative(self):
        for field in ("init_min_buffer_seconds", "init_buffer_max_wait_seconds"):
            with self.subTest(field=field):
                serializer = ProxySettingsSerializer(
                    data=self._valid_payload(**{field: -1})
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn(field, serializer.errors)

    def test_init_buffer_settings_accept_zero_and_max(self):
        for field in ("init_min_buffer_seconds", "init_buffer_max_wait_seconds"):
            for value in (0, 120):
                with self.subTest(field=field, value=value):
                    serializer = ProxySettingsSerializer(
                        data=self._valid_payload(**{field: value})
                    )
                    self.assertTrue(serializer.is_valid(), serializer.errors)
                    self.assertEqual(serializer.validated_data[field], value)

    def test_accepts_validate_redirect_urls_false(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(validate_redirect_urls=False))
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertFalse(serializer.validated_data["validate_redirect_urls"])

    def test_validate_redirect_urls_defaults_true_when_omitted(self):
        payload = self._valid_payload()
        payload.pop("validate_redirect_urls")
        serializer = ProxySettingsSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertTrue(serializer.validated_data["validate_redirect_urls"])

    def test_stream_timeouts_default_when_omitted(self):
        payload = self._valid_payload()
        payload.pop("stream_startup_timeout")
        payload.pop("connection_timeout")
        serializer = ProxySettingsSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["stream_startup_timeout"], 8)
        self.assertEqual(serializer.validated_data["connection_timeout"], 10)

    def test_accepts_max_retries(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(max_retries=5))
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["max_retries"], 5)

    def test_accepts_stream_retry_timeout(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(stream_retry_timeout=30))
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["stream_retry_timeout"], 30)

    def test_max_retries_defaults_to_3_when_omitted(self):
        payload = self._valid_payload()
        payload.pop("max_retries")
        serializer = ProxySettingsSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["max_retries"], 3)

    def test_stream_retry_timeout_defaults_to_3_when_omitted(self):
        payload = self._valid_payload()
        payload.pop("stream_retry_timeout")
        serializer = ProxySettingsSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["stream_retry_timeout"], 3)

    def test_max_retries_rejects_negative(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(max_retries=-1))
        self.assertFalse(serializer.is_valid())
        self.assertIn("max_retries", serializer.errors)

    def test_max_retries_rejects_zero(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(max_retries=0))
        self.assertFalse(serializer.is_valid())
        self.assertIn("max_retries", serializer.errors)

    def test_stream_retry_timeout_rejects_negative(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(stream_retry_timeout=-1))
        self.assertFalse(serializer.is_valid())
        self.assertIn("stream_retry_timeout", serializer.errors)

    def test_max_retries_rejects_above_10(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(max_retries=11))
        self.assertFalse(serializer.is_valid())
        self.assertIn("max_retries", serializer.errors)

    def test_stream_retry_timeout_rejects_above_30(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(stream_retry_timeout=31))
        self.assertFalse(serializer.is_valid())
        self.assertIn("stream_retry_timeout", serializer.errors)

    def test_init_grace_period_allows_up_to_300(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(channel_init_grace_period=300))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_init_grace_period_rejects_above_300(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(channel_init_grace_period=301))
        self.assertFalse(serializer.is_valid())
        self.assertIn("channel_init_grace_period", serializer.errors)

    def test_connection_timeout_rejects_above_120(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(connection_timeout=121))
        self.assertFalse(serializer.is_valid())
        self.assertIn("connection_timeout", serializer.errors)

    def test_connection_timeout_allows_120(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(connection_timeout=120))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_stream_startup_timeout_rejects_zero(self):
        serializer = ProxySettingsSerializer(data=self._valid_payload(stream_startup_timeout=0))
        self.assertFalse(serializer.is_valid())
        self.assertIn("stream_startup_timeout", serializer.errors)


class CoreSettingsProxyDefaultsTests(TestCase):
    def test_get_proxy_settings_defaults_when_missing(self):
        CoreSettings.objects.filter(key="proxy_settings").delete()
        CoreSettings.invalidate_group_cache("proxy_settings")
        defaults = CoreSettings.get_proxy_settings()
        self.assertTrue(defaults["advanced_stream_analysis"])
        self.assertEqual(defaults["channel_init_grace_period"], 60)
        self.assertEqual(defaults["channel_client_wait_period"], 5)
        self.assertEqual(defaults["new_client_behind_seconds"], 6)
        self.assertEqual(defaults["init_min_buffer_seconds"], 2)
        self.assertEqual(defaults["init_buffer_max_wait_seconds"], 3)
        self.assertEqual(defaults["stream_startup_timeout"], 8)
        self.assertEqual(defaults["connection_timeout"], 10)
        self.assertTrue(defaults["validate_redirect_urls"])
        self.assertEqual(defaults["max_retries"], 3)
        self.assertEqual(defaults["stream_retry_timeout"], 3)

    def test_missing_proxy_keys_are_filled_on_read_without_saving(self):
        settings_obj, _ = CoreSettings.objects.update_or_create(
            key="proxy_settings",
            defaults={
                "name": "Proxy Settings",
                "value": {
                    "buffering_timeout": 15,
                    "advanced_stream_analysis": False,
                },
            },
        )
        CoreSettings.invalidate_group_cache("proxy_settings")

        filled = CoreSettings.get_proxy_settings()
        self.assertFalse(filled["advanced_stream_analysis"])
        self.assertEqual(filled["new_client_behind_seconds"], 6)
        self.assertTrue(filled["validate_redirect_urls"])

        settings_obj.refresh_from_db()
        self.assertNotIn("new_client_behind_seconds", settings_obj.value)
        self.assertFalse(settings_obj.value["advanced_stream_analysis"])

        represented = CoreSettingsSerializer(settings_obj).data["value"]
        self.assertFalse(represented["advanced_stream_analysis"])
        self.assertEqual(represented["buffering_speed"], 1.0)
        settings_obj.refresh_from_db()
        self.assertNotIn("buffering_speed", settings_obj.value)

    def test_settings_update_rejects_max_retries_outside_range(self):
        settings_obj, _ = CoreSettings.objects.get_or_create(
            key="proxy_settings",
            defaults={"name": "Proxy Settings", "value": {"buffering_timeout": 15}},
        )
        payload = ProxySettingsSerializerTests()._valid_payload(max_retries=0)
        serializer = CoreSettingsSerializer(
            settings_obj,
            data={"key": "proxy_settings", "name": "Proxy Settings", "value": payload},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("max_retries", serializer.errors["value"])


class Migration0026ProxySettingsTests(TestCase):
    def _run_migration_forward(self):
        MIGRATION_0026.add_channel_client_wait_period(apps, None)

    def _set_proxy_settings(self, value):
        settings_obj, _ = CoreSettings.objects.get_or_create(
            key="proxy_settings",
            defaults={"name": "Proxy Settings", "value": value},
        )
        settings_obj.value = value
        settings_obj.save(update_fields=["value"])
        return settings_obj

    def test_bumps_legacy_init_grace_and_adds_client_wait(self):
        settings_obj = self._set_proxy_settings(
            {
                "buffering_timeout": 15,
                "buffering_speed": 1.0,
                "redis_chunk_ttl": 60,
                "channel_shutdown_delay": 0,
                "channel_init_grace_period": 5,
                "new_client_behind_seconds": 6,
            }
        )

        self._run_migration_forward()
        settings_obj.refresh_from_db()

        self.assertEqual(settings_obj.value["channel_init_grace_period"], 60)
        self.assertEqual(settings_obj.value["channel_client_wait_period"], 5)

    def test_bumps_init_grace_below_new_default(self):
        settings_obj = self._set_proxy_settings(
            {
                "buffering_timeout": 15,
                "buffering_speed": 1.0,
                "redis_chunk_ttl": 60,
                "channel_shutdown_delay": 0,
                "channel_init_grace_period": 45,
                "new_client_behind_seconds": 6,
            }
        )

        self._run_migration_forward()
        settings_obj.refresh_from_db()

        self.assertEqual(settings_obj.value["channel_init_grace_period"], 60)

    def test_preserves_init_grace_at_or_above_new_default(self):
        settings_obj = self._set_proxy_settings(
            {
                "buffering_timeout": 15,
                "buffering_speed": 1.0,
                "redis_chunk_ttl": 60,
                "channel_shutdown_delay": 0,
                "channel_init_grace_period": 90,
                "new_client_behind_seconds": 6,
            }
        )

        self._run_migration_forward()
        settings_obj.refresh_from_db()

        self.assertEqual(settings_obj.value["channel_init_grace_period"], 90)
        self.assertEqual(settings_obj.value["channel_client_wait_period"], 5)

"""The configurable HDHR tuner count reported in discover.json.

The setting is metadata for HDHR clients. ``0`` (Auto) keeps the count
calculated from the M3U profiles and custom streams. Any other value is
reported as stored, clamped to ``HDHR_TUNER_COUNT_MAX``.
"""

from django.core.cache import cache
from django.test import TestCase

from apps.accounts.models import User
from apps.channels.models import ChannelProfile, Stream
from apps.m3u.models import M3UAccount
from apps.m3u.utils import calculate_tuner_count
from core.models import (
    CoreSettings,
    HDHR_TUNER_COUNT_MAX,
    OutputProfile,
    STREAM_SETTINGS_KEY,
)
from core.serializers import CoreSettingsSerializer


def _set_tuner_count(value):
    obj, _ = CoreSettings.objects.get_or_create(
        key=STREAM_SETTINGS_KEY,
        defaults={"name": "Stream Settings", "value": {}},
    )
    current = obj.value if isinstance(obj.value, dict) else {}
    current["hdhr_tuner_count"] = value
    obj.value = current
    obj.save()


class HDHRTunerCountSettingTests(TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_defaults_to_auto_when_unset(self):
        CoreSettings.objects.filter(key=STREAM_SETTINGS_KEY).delete()
        self.assertEqual(CoreSettings.get_hdhr_tuner_count(), 0)

    def test_invalid_or_non_positive_values_mean_auto(self):
        for value in (0, -5, None, "", "abc", [], True, False):
            with self.subTest(value=value):
                _set_tuner_count(value)
                self.assertEqual(CoreSettings.get_hdhr_tuner_count(), 0)

    def test_returns_configured_value(self):
        for value in (20, "20"):
            with self.subTest(value=value):
                _set_tuner_count(value)
                self.assertEqual(CoreSettings.get_hdhr_tuner_count(), 20)

    def test_clamps_values_above_maximum(self):
        _set_tuner_count(HDHR_TUNER_COUNT_MAX + 500)
        self.assertEqual(CoreSettings.get_hdhr_tuner_count(), HDHR_TUNER_COUNT_MAX)

    def test_serializer_clamps_hdhr_tuner_count_on_create_and_update(self):
        CoreSettings.objects.filter(key=STREAM_SETTINGS_KEY).delete()
        created = CoreSettingsSerializer(
            data={
                "key": STREAM_SETTINGS_KEY,
                "name": "Stream Settings",
                "value": {
                    "m3u_hash_key": "url",
                    "hdhr_tuner_count": HDHR_TUNER_COUNT_MAX + 100,
                },
            }
        )
        self.assertTrue(created.is_valid(), created.errors)
        obj = created.save()
        self.assertEqual(obj.value["hdhr_tuner_count"], HDHR_TUNER_COUNT_MAX)

        for raw, expected in ((-5, 0), (True, 0), ("abc", 0), (42, 42)):
            with self.subTest(raw=raw):
                updated = CoreSettingsSerializer(
                    obj,
                    data={"value": {"m3u_hash_key": "url", "hdhr_tuner_count": raw}},
                    partial=True,
                )
                self.assertTrue(updated.is_valid(), updated.errors)
                obj = updated.save()
                self.assertEqual(obj.value["hdhr_tuner_count"], expected)


class HDHRDiscoverTunerCountTests(TestCase):
    def setUp(self):
        cache.clear()
        M3UAccount.objects.create(
            name="Provider", server_url="http://example.com", max_streams=5
        )
        for i in range(30):
            Stream.objects.create(
                name=f"Fallback {i}",
                url=f"http://example.com/slate/{i}",
                is_custom=True,
            )
        ChannelProfile.objects.create(name="kids")
        profile = OutputProfile.objects.create(
            name="Transcode", command="ffmpeg", parameters="-i {streamUrl}"
        )
        self.urls = [
            "/hdhr/discover.json",
            "/hdhr/kids/discover.json",
            f"/hdhr/output_profile/{profile.id}/discover.json",
            f"/hdhr/kids/output_profile/{profile.id}/discover.json",
        ]

    def tearDown(self):
        cache.clear()

    def _tuner_counts(self):
        counts = []
        for url in self.urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            counts.append(response.json()["TunerCount"])
        return counts

    def test_auto_keeps_the_calculated_count(self):
        expected = calculate_tuner_count(minimum=1, unlimited_default=10)
        self.assertGreaterEqual(expected, 35)
        for value in (None, 0):
            with self.subTest(value=value):
                _set_tuner_count(value)
                self.assertEqual(self._tuner_counts(), [expected] * len(self.urls))

    def test_configured_value_is_reported_on_every_route(self):
        # Lower and higher than the calculated count: both are reported as-is.
        for value in (2, 80):
            with self.subTest(value=value):
                _set_tuner_count(value)
                self.assertEqual(self._tuner_counts(), [value] * len(self.urls))

    def test_setting_does_not_change_xtream_codes_max_connections(self):
        User.objects.create_user(
            username="xcuser",
            password="pw",
            custom_properties={"xc_password": "xcpw"},
        )
        expected = calculate_tuner_count(minimum=1, unlimited_default=50)
        _set_tuner_count(2)

        response = self.client.get(
            "/player_api.php", {"username": "xcuser", "password": "xcpw"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user_info"]["max_connections"], str(expected))
        self.assertEqual(self._tuner_counts(), [2] * len(self.urls))

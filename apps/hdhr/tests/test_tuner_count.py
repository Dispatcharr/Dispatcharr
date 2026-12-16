"""The configurable HDHR tuner count reported in discover.json.

The setting is metadata for HDHR clients. ``0`` (Auto) keeps the count
calculated from the M3U profiles and custom streams; any other value is
reported as-is.
"""

from django.core.cache import cache
from django.test import TestCase

from apps.channels.models import ChannelProfile, Stream
from apps.m3u.models import M3UAccount
from apps.m3u.utils import calculate_tuner_count
from core.models import CoreSettings, OutputProfile, STREAM_SETTINGS_KEY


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
        for value in (0, -5, None, "", "abc", []):
            with self.subTest(value=value):
                _set_tuner_count(value)
                self.assertEqual(CoreSettings.get_hdhr_tuner_count(), 0)

    def test_returns_configured_value(self):
        for value in (20, "20"):
            with self.subTest(value=value):
                _set_tuner_count(value)
                self.assertEqual(CoreSettings.get_hdhr_tuner_count(), 20)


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
        for value in (2, 500):
            with self.subTest(value=value):
                _set_tuner_count(value)
                self.assertEqual(self._tuner_counts(), [value] * len(self.urls))

    def test_setting_does_not_change_the_shared_calculation(self):
        before = calculate_tuner_count(minimum=1, unlimited_default=10)
        _set_tuner_count(2)
        self.assertEqual(calculate_tuner_count(minimum=1, unlimited_default=10), before)

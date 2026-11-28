import xml.etree.ElementTree as ET
from datetime import timedelta
from uuid import uuid4

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.channels.models import ChannelGroup
from apps.epg.models import EPGData, EPGSource, ProgramData
from apps.output.tests.test_views import OutputEndpointTestMixin, _response_text


class XmltvNsEpisodeNumTests(OutputEndpointTestMixin, TestCase):
    """xmltv_ns numbers are zero based, so season or episode 0 has no valid value."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        group = ChannelGroup.objects.create(name=f"Specials {uuid4().hex[:8]}")
        self.profile = self._create_isolated_profile("xmltv-ns")
        source = EPGSource.objects.create(name=f"Specials {uuid4().hex[:8]}", source_type="xmltv")
        self.epg = EPGData.objects.create(epg_source=source, tvg_id="specials.tv", name="Specials")
        self._add_channel_to_profile(
            self.profile, group, channel_number=1.0, name="Specials", tvg_id="specials.tv", epg_data=self.epg,
        )

    def _xmltv_ns(self, season, episode):
        start = timezone.now().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        ProgramData.objects.create(
            epg=self.epg,
            start_time=start,
            end_time=start + timedelta(hours=1),
            title="Show",
            tvg_id="specials.tv",
            custom_properties={"season": season, "episode": episode},
        )
        base = reverse("output:epg_endpoint", kwargs={"profile_name": self.profile.name})
        response = self.client.get(f"{base}?tvg_id_source=tvg_id&days=0&prev_days=0")
        root = ET.fromstring(_response_text(response))
        for number in root.find("programme").findall("episode-num"):
            if number.get("system") == "xmltv_ns":
                return number.text
        return None

    def test_regular_episode_is_zero_based(self):
        self.assertEqual(self._xmltv_ns(1, 3), "0.2.")

    def test_season_zero_special_leaves_the_season_blank(self):
        self.assertEqual(self._xmltv_ns(0, 3), ".2.")

    def test_episode_zero_leaves_the_episode_blank(self):
        self.assertEqual(self._xmltv_ns(2, 0), "1..")

    def test_season_and_episode_zero_emit_no_xmltv_ns(self):
        self.assertIsNone(self._xmltv_ns(0, 0))

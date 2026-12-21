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
    """xmltv_ns numbers are zero based, so season or episode 0 is left out and the onscreen number carries it."""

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

    def _episode_numbers(self, season, episode):
        start = timezone.now().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        ProgramData.objects.create(
            epg=self.epg,
            start_time=start,
            end_time=start + timedelta(hours=1),
            title="Show",
            tvg_id="specials.tv",
            custom_properties={
                "season": season,
                "episode": episode,
                "onscreen_episode": f"S{season}E{episode}",
            },
        )
        base = reverse("output:epg_endpoint", kwargs={"profile_name": self.profile.name})
        response = self.client.get(f"{base}?tvg_id_source=tvg_id&days=0&prev_days=0")
        root = ET.fromstring(_response_text(response))
        return {
            number.get("system"): number.text
            for number in root.find("programme").findall("episode-num")
        }

    def test_regular_episode_is_zero_based(self):
        self.assertEqual(self._episode_numbers(1, 3)["xmltv_ns"], "0.2.")

    def test_season_zero_special_has_no_xmltv_ns_but_keeps_onscreen(self):
        numbers = self._episode_numbers(0, 3)
        self.assertNotIn("xmltv_ns", numbers)
        self.assertEqual(numbers["onscreen"], "S0E3")

    def test_episode_zero_has_no_xmltv_ns_but_keeps_onscreen(self):
        numbers = self._episode_numbers(2, 0)
        self.assertNotIn("xmltv_ns", numbers)
        self.assertEqual(numbers["onscreen"], "S2E0")

    def test_season_and_episode_zero_have_no_xmltv_ns(self):
        self.assertNotIn("xmltv_ns", self._episode_numbers(0, 0))

"""Tests for the exact tvg_id EPG lookup."""
from django.test import TestCase

from apps.channels.epg_matching import lookup_epg_by_tvg_id
from apps.epg.models import EPGData, EPGSource


class LookupEpgByTvgIdTests(TestCase):
    def test_prefers_entry_from_highest_priority_source(self):
        low = EPGSource.objects.create(name="Low priority", priority=2)
        high = EPGSource.objects.create(name="High priority", priority=4)
        EPGData.objects.create(tvg_id="shared.id", name="Low", epg_source=low)
        wanted = EPGData.objects.create(tvg_id="shared.id", name="High", epg_source=high)

        row = lookup_epg_by_tvg_id("shared.id")

        self.assertEqual(row["id"], wanted.id)

    def test_equal_priority_keeps_oldest_entry(self):
        first = EPGSource.objects.create(name="First", priority=1)
        second = EPGSource.objects.create(name="Second", priority=1)
        wanted = EPGData.objects.create(tvg_id="shared.id", name="First", epg_source=first)
        EPGData.objects.create(tvg_id="shared.id", name="Second", epg_source=second)

        row = lookup_epg_by_tvg_id("shared.id")

        self.assertEqual(row["id"], wanted.id)

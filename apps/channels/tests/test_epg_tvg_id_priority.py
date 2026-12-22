"""Exact tvg_id assignment should prefer the highest priority enabled EPG source."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.channels.epg_matching import (
    build_epg_matching_catalog,
    lookup_epg_by_tvg_id,
)
from apps.channels.models import (
    Channel,
    ChannelGroup,
    ChannelGroupM3UAccount,
    Stream,
)
from apps.channels.tasks import bulk_create_channels_from_streams
from apps.epg.models import EPGData, EPGSource
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import sync_auto_channels


def _source(name, priority, active=True):
    return EPGSource.objects.create(
        name=name,
        source_type="xmltv",
        priority=priority,
        is_active=active,
    )


def _entry(source, name, tvg_id="105"):
    return EPGData.objects.create(tvg_id=tvg_id, name=name, epg_source=source)


class EpgTvgIdPriorityTests(TestCase):
    def setUp(self):
        # Assigning a guide queues a programme parse. Keep it off the broker.
        dispatch = patch("apps.epg.tasks.parse_programs_for_tvg_id.delay")
        dispatch.start()
        self.addCleanup(dispatch.stop)

        User = get_user_model()
        self.user = User.objects.create_user(username="epg_priority_admin", password="x")
        self.user.user_level = 10
        self.user.save()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.account = M3UAccount.objects.create(
            name="IPTV",
            server_url="http://example.com/test.m3u",
        )
        self.group = ChannelGroup.objects.create(name="卫视")
        self.relation = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account,
            channel_group=self.group,
            enabled=True,
            auto_channel_sync=True,
            auto_sync_channel_start=100,
        )

    def _stream(self, name="新疆卫视", tvg_id="105"):
        return Stream.objects.create(
            name=name,
            url=f"http://example.com/{tvg_id}.ts",
            m3u_account=self.account,
            channel_group=self.group,
            tvg_id=tvg_id,
            last_seen=timezone.now(),
        )

    def _sync(self):
        return sync_auto_channels(
            self.account.id,
            scan_start_time=(timezone.now() - timezone.timedelta(minutes=1)).isoformat(),
        )

    def _synced_channel(self):
        return Channel.objects.get(auto_created=True, auto_created_by=self.account)

    def _from_stream(self, stream):
        response = self.client.post(
            "/api/channels/channels/from-stream/",
            {"stream_id": stream.id},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        return Channel.objects.get(id=response.data["id"])

    def _bulk_create(self, stream):
        result = bulk_create_channels_from_streams.run(
            [stream.id], starting_channel_number=None
        )
        self.assertEqual(result["created_count"], 1)
        return Channel.objects.filter(streams=stream).latest("id")

    def _duplicate_sources(self, low_first=False):
        """Create the reported pair and return the priority 4 entry."""
        rows = [("CHARMINGEPG", 4, "新疆卫视"), ("JUDYEPG", 2, "Now華劇台")]
        if low_first:
            rows.reverse()
        entries = {
            priority: _entry(_source(source, priority), name)
            for source, priority, name in rows
        }
        return entries[4]

    def test_auto_sync_assigns_highest_priority_source_when_it_was_stored_first(self):
        wanted = self._duplicate_sources(low_first=False)
        self._stream()

        self._sync()

        self.assertEqual(self._synced_channel().epg_data_id, wanted.id)

    def test_auto_sync_assigns_highest_priority_source_when_it_was_stored_last(self):
        wanted = self._duplicate_sources(low_first=True)
        self._stream()

        self._sync()

        self.assertEqual(self._synced_channel().epg_data_id, wanted.id)

    def test_auto_sync_replaces_lower_priority_assignment_on_existing_channel(self):
        self._stream()
        self._sync()
        channel = self._synced_channel()

        low_entry = _entry(_source("JUDYEPG", 2), "Now華劇台")
        channel.epg_data = low_entry
        channel.save(update_fields=["epg_data"])
        wanted = _entry(_source("CHARMINGEPG", 4), "新疆卫视")

        self._sync()

        channel.refresh_from_db()
        self.assertEqual(channel.epg_data_id, wanted.id)

    def test_auto_sync_keeps_disabled_source_when_nothing_else_matches(self):
        wanted = _entry(_source("Disabled", 4, active=False), "Disabled entry")
        self._stream()

        self._sync()
        self.assertEqual(self._synced_channel().epg_data_id, wanted.id)

        self._sync()
        self.assertEqual(self._synced_channel().epg_data_id, wanted.id)

    def test_auto_sync_prefers_enabled_source_over_higher_priority_disabled_one(self):
        _entry(_source("Disabled", 9, active=False), "Disabled entry")
        wanted = _entry(_source("Active", 1), "Active entry")
        self._stream()

        self._sync()

        self.assertEqual(self._synced_channel().epg_data_id, wanted.id)

    def test_auto_sync_equal_priority_keeps_oldest_entry(self):
        wanted = _entry(_source("First", 3), "First")
        _entry(_source("Second", 3), "Second")
        self._stream()

        self._sync()

        self.assertEqual(self._synced_channel().epg_data_id, wanted.id)

    def test_auto_sync_prefers_a_sourced_entry_over_one_without_a_source(self):
        EPGData.objects.create(tvg_id="105", name="No source", epg_source=None)
        wanted = _entry(_source("Active", 1), "Active entry")
        self._stream()

        self._sync()

        self.assertEqual(self._synced_channel().epg_data_id, wanted.id)

    def test_auto_sync_keeps_group_pinned_source(self):
        self._duplicate_sources()
        pinned = EPGSource.objects.get(name="JUDYEPG")
        pinned_entry = EPGData.objects.get(epg_source=pinned, tvg_id="105")
        self.relation.custom_properties = {"custom_epg_id": pinned.id}
        self.relation.save(update_fields=["custom_properties"])
        self._stream()

        self._sync()

        self.assertEqual(self._synced_channel().epg_data_id, pinned_entry.id)

    def test_single_channel_lookup_prefers_highest_priority_in_either_order(self):
        for low_first in (False, True):
            with self.subTest(low_first=low_first):
                EPGData.objects.all().delete()
                EPGSource.objects.all().delete()
                wanted = self._duplicate_sources(low_first=low_first)
                self.assertEqual(lookup_epg_by_tvg_id("105")["id"], wanted.id)

    def test_single_channel_lookup_ignores_disabled_source(self):
        _entry(_source("Disabled", 9, active=False), "Disabled")
        self.assertIsNone(lookup_epg_by_tvg_id("105"))

        wanted = _entry(_source("Active", 1), "Active")
        self.assertEqual(lookup_epg_by_tvg_id("105")["id"], wanted.id)

    def test_bulk_catalog_prefers_highest_priority_source(self):
        wanted = self._duplicate_sources(low_first=True)
        _, index = build_epg_matching_catalog()
        self.assertEqual(index["105"]["id"], wanted.id)

    def test_equal_priority_does_not_depend_on_database_row_order(self):
        # EPG refreshes rewrite rows, so an unordered query can return the
        # oldest entry last. Explicit ids reproduce that order here.
        first, second = _source("First", 0), _source("Second", 0)
        EPGData.objects.create(id=900002, tvg_id="105", name="Newer", epg_source=first)
        EPGData.objects.create(id=900001, tvg_id="105", name="Older", epg_source=second)

        _, index = build_epg_matching_catalog()

        self.assertEqual(index["105"]["id"], 900001)
        self.assertEqual(lookup_epg_by_tvg_id("105")["id"], 900001)

    def test_from_stream_assigns_highest_priority_source(self):
        wanted = self._duplicate_sources(low_first=True)
        self.assertEqual(self._from_stream(self._stream()).epg_data_id, wanted.id)

    def test_bulk_create_assigns_highest_priority_source(self):
        wanted = self._duplicate_sources(low_first=True)
        self.assertEqual(self._bulk_create(self._stream()).epg_data_id, wanted.id)

    def test_channel_creation_prefers_enabled_source_over_disabled_one(self):
        _entry(_source("Disabled", 9, active=False), "Disabled entry")
        wanted = _entry(_source("Active", 1), "Active entry")
        stream = self._stream()

        self.assertEqual(self._from_stream(stream).epg_data_id, wanted.id)
        self.assertEqual(self._bulk_create(stream).epg_data_id, wanted.id)

    def test_channel_creation_uses_disabled_source_when_nothing_else_matches(self):
        wanted = _entry(_source("Disabled", 4, active=False), "Disabled entry")
        stream = self._stream()

        self.assertEqual(self._from_stream(stream).epg_data_id, wanted.id)
        self.assertEqual(self._bulk_create(stream).epg_data_id, wanted.id)

    def test_stream_without_tvg_id_is_not_matched(self):
        EPGData.objects.create(
            tvg_id=None, name="No tvg-id", epg_source=_source("Active", 1)
        )
        stream = self._stream(tvg_id=None)

        self.assertIsNone(self._from_stream(stream).epg_data_id)
        self.assertIsNone(self._bulk_create(stream).epg_data_id)

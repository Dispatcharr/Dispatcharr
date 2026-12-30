"""Provider Order must follow the provider's catalog, not stream creation order.

These run the real refresh, thread pool and auto-sync included, so the order
is carried from the parsed catalog to the channel numbers.
"""
import tempfile
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase

from apps.channels.compact_numbering import repack_group
from apps.channels.models import Channel, ChannelGroup, ChannelGroupM3UAccount, Stream
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import _refresh_single_m3u_account_impl


@skipUnless(
    connection.vendor == "postgresql",
    "The refresh thread pool needs a database shared across threads.",
)
class ProviderOrderRefreshTests(TransactionTestCase):
    def setUp(self):
        cache_dir = tempfile.TemporaryDirectory()
        self.addCleanup(cache_dir.cleanup)
        patcher = patch("apps.m3u.tasks.m3u_dir", cache_dir.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _setup(self, account_type=M3UAccount.Types.STADNARD, end=None, **props):
        # Subtests share one test database; start each from a clean provider.
        for model in (Channel, Stream, M3UAccount, ChannelGroup):
            model.objects.all().delete()
        self.account = M3UAccount.objects.create(
            name="Provider",
            server_url="http://example.com",
            username="user",
            password="pass",
            account_type=account_type,
            is_active=True,
        )
        self.group = ChannelGroup.objects.create(name="Sports")
        self.relation = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account,
            channel_group=self.group,
            enabled=True,
            auto_channel_sync=True,
            auto_sync_channel_start=100,
            auto_sync_channel_end=end,
            custom_properties={"xc_id": "1", **props},
        )

    def _refresh(self, names):
        catalog = [
            {
                "name": name,
                "url": f"http://example.com/{name}.ts",
                "attributes": {
                    "group-title": self.group.name,
                    "stream_id": str(ord(name[0])),
                },
            }
            for name in names
        ]
        is_xc = self.account.account_type == M3UAccount.Types.XC
        # A batch size of 2 spreads every catalog over several threads.
        with patch("apps.m3u.tasks.BATCH_SIZE", 2), patch(
            "apps.m3u.tasks.CoreSettings.get_m3u_hash_key", return_value="name"
        ), patch(
            "apps.m3u.tasks.refresh_m3u_groups",
            return_value=([] if is_xc else catalog, {self.group.name: self.group.id}),
        ), patch(
            "apps.m3u.tasks.collect_xc_streams", return_value=catalog
        ), patch("apps.m3u.tasks.log_system_event"), patch(
            "apps.m3u.tasks.cleanup_stale_group_relationships"
        ):
            _refresh_single_m3u_account_impl(self.account.id)

    def _lineup(self):
        return [
            (int(number), name)
            for number, name in Channel.objects.filter(
                auto_created_by=self.account, channel_number__isnull=False
            )
            .order_by("channel_number")
            .values_list("channel_number", "name")
        ]

    def test_one_refresh_applies_moves_additions_and_removals(self):
        for account_type in (M3UAccount.Types.STADNARD, M3UAccount.Types.XC):
            for compact in (False, True):
                with self.subTest(account_type=account_type, compact=compact):
                    self._setup(account_type, compact_numbering=compact)
                    self._refresh("ABCDE")
                    self.assertEqual(self._lineup(), list(enumerate("ABCDE", 100)))
                    uuid = Channel.objects.get(name="A").uuid

                    self._refresh("ENCAB")

                    self.assertEqual(self._lineup(), list(enumerate("ENCAB", 100)))
                    self.assertEqual(Channel.objects.get(name="A").uuid, uuid)

    def test_duplicate_catalog_entry_keeps_its_first_position(self):
        self._setup()
        self._refresh("ABCDA")
        self.assertEqual(self._lineup(), list(enumerate("ABCD", 100)))

    def test_reverse_applies_to_provider_order(self):
        for compact in (False, True):
            with self.subTest(compact=compact):
                self._setup(channel_sort_reverse=True, compact_numbering=compact)
                self._refresh("BCA")
                self.assertEqual(self._lineup(), list(enumerate("ACB", 100)))

    def test_configured_sort_places_new_streams_on_the_same_refresh(self):
        self._setup(channel_sort_order="name")
        self._refresh("CA")
        self._refresh("CBA")
        self.assertEqual(self._lineup(), list(enumerate("ABC", 100)))

    def test_manual_repack_keeps_provider_order(self):
        self._setup(compact_numbering=True)
        self._refresh("ABCD")
        self._refresh("DCBA")
        Channel.objects.filter(name="C").update(hidden_from_output=True)

        repack_group(self.relation)

        self.assertEqual(self._lineup(), list(enumerate("DBA", 100)))

    def test_full_range_keeps_existing_channels(self):
        self._setup(end=102)
        self._refresh("ABC")
        self._refresh("NCBA")
        self.assertEqual(self._lineup(), list(enumerate("CBA", 100)))

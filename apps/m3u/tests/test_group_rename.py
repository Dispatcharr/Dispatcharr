from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.channels.models import (
    Channel,
    ChannelGroup,
    ChannelGroupM3UAccount,
    ChannelOverride,
    Stream,
)
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import (
    XCRenameCheckError,
    cleanup_stale_group_relationships,
    process_groups,
    refresh_m3u_groups,
)


class XCGroupRenameTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name="Provider",
            server_url="http://example.com",
            username="user",
            password="pass",
            account_type="XC",
            stale_stream_days=7,
            custom_properties={"auto_enable_new_groups_live": False},
        )
        self.group = ChannelGroup.objects.create(name="Sports (Old)")
        self.relation = ChannelGroupM3UAccount.objects.create(
            channel_group=self.group,
            m3u_account=self.account,
            custom_properties={"xc_id": "648", "channel_numbering_mode": "fixed"},
            enabled=True,
            auto_channel_sync=True,
            auto_sync_channel_start=100,
        )
        self.add_streams(self.group, [1, 2, 3, 4])

        client_patch = patch("apps.m3u.tasks.XCClient")
        self.client_class = client_patch.start()
        self.addCleanup(client_patch.stop)
        self.xc_client = self.client_class.return_value.__enter__.return_value
        self.provider_offers({"648": [1, 2, 3, 4]})

    def add_streams(self, group, stream_ids, **fields):
        for stream_id in stream_ids:
            Stream.objects.create(
                name=f"Stream {stream_id}",
                url=f"http://example.com/{stream_id}.ts",
                m3u_account=self.account,
                channel_group=group,
                stream_id=stream_id,
                **fields,
            )

    def add_category(self, name, xc_id, stream_ids=(), **fields):
        relation = ChannelGroupM3UAccount.objects.create(
            channel_group=ChannelGroup.objects.create(name=name),
            m3u_account=self.account,
            custom_properties={"xc_id": xc_id},
            **fields,
        )
        self.add_streams(relation.channel_group, stream_ids)
        return relation

    def provider_offers(self, categories):
        self.xc_client.get_all_live_streams.return_value = [
            {"stream_id": stream_id, "category_id": category_id}
            for category_id, stream_ids in categories.items()
            for stream_id in stream_ids
        ]

    def relation_named(self, name, account=None):
        return ChannelGroupM3UAccount.objects.get(
            m3u_account=account or self.account,
            channel_group__name=name,
        )

    def test_renamed_category_keeps_its_relationship_and_settings(self):
        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        relation = self.relation_named("Sports (New)")
        self.assertEqual(relation.id, self.relation.id)
        self.assertTrue(relation.enabled)
        self.assertTrue(relation.auto_channel_sync)
        self.assertEqual(relation.auto_sync_channel_start, 100)
        self.assertEqual(relation.custom_properties["channel_numbering_mode"], "fixed")
        self.assertFalse(relation.is_stale)
        self.assertEqual(
            ChannelGroupM3UAccount.objects.filter(m3u_account=self.account).count(), 1
        )

    def test_renamed_category_survives_stale_cleanup(self):
        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})
        ChannelGroupM3UAccount.objects.filter(id=self.relation.id).update(
            last_seen=timezone.now() - timezone.timedelta(days=8)
        )
        scan = timezone.now()
        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}}, scan)

        cleanup_stale_group_relationships(self.account, scan)

        self.assertTrue(self.relation_named("Sports (New)").enabled)

    def test_group_used_only_by_this_account_is_renamed_with_its_channels(self):
        channel = Channel.objects.create(
            name="Channel",
            channel_number=100,
            channel_group=self.group,
            auto_created=True,
            auto_created_by=self.account,
        )

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.group.refresh_from_db()
        channel.refresh_from_db()
        self.assertEqual(self.group.name, "Sports (New)")
        self.assertEqual(channel.channel_group_id, self.group.id)

    def test_group_with_a_manual_channel_keeps_its_name_and_channel(self):
        channel = Channel.objects.create(
            name="Manual", channel_number=100, channel_group=self.group
        )

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        channel.refresh_from_db()
        self.assertEqual(channel.channel_group.name, "Sports (Old)")
        self.assertEqual(self.relation_named("Sports (New)").id, self.relation.id)

    def test_group_shared_with_another_account_keeps_its_name(self):
        other = M3UAccount.objects.create(
            name="Other", server_url="http://other.example.com", account_type="XC"
        )
        ChannelGroupM3UAccount.objects.create(
            channel_group=self.group,
            m3u_account=other,
            custom_properties={"xc_id": "1"},
        )

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertTrue(self.relation_named("Sports (Old)", other))
        relation = self.relation_named("Sports (New)")
        self.assertEqual(relation.id, self.relation.id)
        self.assertTrue(relation.enabled)

    def test_manual_group_keeps_its_name(self):
        ChannelGroup.objects.mark_custom(self.group)

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertTrue(ChannelGroup.objects.filter(name="Sports (Old)").exists())
        self.assertTrue(self.relation_named("Sports (New)").enabled)

    def test_new_name_already_used_by_another_group_moves_auto_channels(self):
        target = ChannelGroup.objects.create_manual(name="Sports (New)")
        auto_channel = Channel.objects.create(
            name="Auto",
            channel_number=100,
            channel_group=self.group,
            auto_created=True,
            auto_created_by=self.account,
        )
        manual_channel = Channel.objects.create(
            name="Manual", channel_number=101, channel_group=self.group
        )
        stream = Stream.objects.create(
            name="Stream",
            url="http://example.com/1.ts",
            m3u_account=self.account,
            channel_group=self.group,
        )

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        auto_channel.refresh_from_db()
        manual_channel.refresh_from_db()
        stream.refresh_from_db()
        self.assertEqual(self.relation_named("Sports (New)").channel_group_id, target.id)
        self.assertEqual(auto_channel.channel_group_id, target.id)
        self.assertEqual(stream.channel_group_id, target.id)
        self.assertEqual(manual_channel.channel_group_id, self.group.id)

    def test_emptied_group_is_removed_when_moving_to_an_existing_one(self):
        ChannelGroup.objects.create_manual(name="Sports (New)")

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertFalse(ChannelGroup.objects.filter(name="Sports (Old)").exists())

    def test_group_holding_a_custom_stream_survives_the_move(self):
        ChannelGroup.objects.create_manual(name="Sports (New)")
        stream = Stream.objects.create(
            name="Custom",
            url="http://example.com/custom.ts",
            is_custom=True,
            channel_group=self.group,
        )

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        stream.refresh_from_db()
        self.assertEqual(stream.channel_group_id, self.group.id)

    def test_group_targeted_by_a_channel_override_survives_the_move(self):
        ChannelGroup.objects.create_manual(name="Sports (New)")
        other_group = ChannelGroup.objects.create_manual(name="Other")
        channel = Channel.objects.create(
            name="Auto",
            channel_number=100,
            channel_group=other_group,
            auto_created=True,
            auto_created_by=self.account,
        )
        override = ChannelOverride.objects.create(channel=channel, channel_group=self.group)

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        override.refresh_from_db()
        self.assertEqual(override.channel_group_id, self.group.id)

    def test_old_name_still_offered_is_not_a_rename(self):
        process_groups(
            self.account,
            {"Sports (Old)": {"xc_id": "700"}, "Sports (New)": {"xc_id": "648"}},
        )

        old = self.relation_named("Sports (Old)")
        new = self.relation_named("Sports (New)")
        self.assertEqual(old.id, self.relation.id)
        self.assertEqual(old.custom_properties["xc_id"], "700")
        self.assertFalse(new.enabled)

    def test_new_name_with_its_own_relationship_is_left_alone(self):
        existing = self.add_category("Sports (New)", "648", enabled=False)

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertFalse(ChannelGroupM3UAccount.objects.get(id=existing.id).enabled)
        self.assertTrue(self.relation_named("Sports (Old)").enabled)

    def test_integer_category_id_matches_string_id(self):
        process_groups(self.account, {"Sports (New)": {"xc_id": 648}})

        self.assertEqual(self.relation_named("Sports (New)").id, self.relation.id)

    def test_group_without_category_id_is_not_followed(self):
        ChannelGroupM3UAccount.objects.filter(id=self.relation.id).update(custom_properties={})

        process_groups(self.account, {"Sports (New)": {}})

        self.assertTrue(self.relation_named("Sports (Old)").enabled)
        self.assertFalse(self.relation_named("Sports (New)").enabled)

    def test_unchanged_categories_cost_no_extra_query_or_request(self):
        with self.assertNumQueries(3):
            process_groups(self.account, {"Sports (Old)": {"xc_id": "648"}})

        self.client_class.assert_not_called()

    def test_new_category_does_not_contact_the_provider(self):
        process_groups(
            self.account,
            {"Sports (Old)": {"xc_id": "648"}, "Movies": {"xc_id": "700"}},
        )

        self.client_class.assert_not_called()
        self.assertFalse(self.relation_named("Movies").enabled)

    def test_category_keeping_most_of_its_streams_is_a_rename(self):
        self.provider_offers({"648": [2, 3, 4, 50, 51, 52, 53, 54]})

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertEqual(self.relation_named("Sports (New)").id, self.relation.id)

    def test_category_keeping_half_of_its_streams_is_a_new_category(self):
        self.provider_offers({"648": [3, 4]})

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertNotEqual(self.relation_named("Sports (New)").id, self.relation.id)

    def test_reused_id_is_a_new_category_and_leaves_the_old_group(self):
        self.provider_offers({"648": [50, 51], "700": [1, 2, 3, 4]})

        process_groups(self.account, {"Movies": {"xc_id": "648"}})

        old = self.relation_named("Sports (Old)")
        new = self.relation_named("Movies")
        self.assertEqual(old.id, self.relation.id)
        self.assertTrue(old.enabled)
        self.assertEqual(old.custom_properties, {"channel_numbering_mode": "fixed"})
        self.assertFalse(new.enabled)
        self.assertEqual(new.custom_properties, {"xc_id": "648"})

    def test_reused_id_is_checked_only_once(self):
        self.provider_offers({"648": [50, 51]})
        process_groups(self.account, {"Movies": {"xc_id": "648"}})
        self.client_class.assert_called_once()

        process_groups(self.account, {"Movies": {"xc_id": "648"}})

        self.client_class.assert_called_once()

    def test_stale_streams_do_not_count(self):
        self.add_streams(self.group, range(10, 20), is_stale=True)

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertEqual(self.relation_named("Sports (New)").id, self.relation.id)

    def test_disabled_group_without_streams_stays_disabled(self):
        self.account.custom_properties = {"auto_enable_new_groups_live": True}
        disabled = self.add_category("Movies (Old)", "700", enabled=False)

        process_groups(
            self.account,
            {"Sports (Old)": {"xc_id": "648"}, "Movies (New)": {"xc_id": "700"}},
        )

        relation = self.relation_named("Movies (New)")
        self.assertEqual(relation.id, disabled.id)
        self.assertFalse(relation.enabled)
        self.client_class.assert_not_called()

    def test_enabled_group_without_streams_is_not_followed(self):
        empty = self.add_category("Movies (Old)", "700", enabled=True)

        process_groups(
            self.account,
            {"Sports (Old)": {"xc_id": "648"}, "Movies (New)": {"xc_id": "700"}},
        )

        self.assertNotEqual(self.relation_named("Movies (New)").id, empty.id)
        self.assertNotIn("xc_id", self.relation_named("Movies (Old)").custom_properties)
        self.client_class.assert_not_called()

    def test_relationship_with_the_streams_wins_over_others_with_the_same_id(self):
        leftover = self.add_category("Sports (Older)", "648", enabled=True)

        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertEqual(self.relation_named("Sports (New)").id, self.relation.id)
        leftover.refresh_from_db()
        self.assertNotIn("xc_id", leftover.custom_properties)

    def test_many_renames_share_one_request(self):
        numbers = range(700, 705)
        for number in numbers:
            self.add_category(f"Old {number}", str(number), [number], enabled=True)
        self.provider_offers({"648": [1, 2, 3, 4], **{str(n): [n] for n in numbers}})

        process_groups(
            self.account,
            {
                "Sports (New)": {"xc_id": "648"},
                **{f"New {n}": {"xc_id": str(n)} for n in numbers},
            },
        )

        self.client_class.assert_called_once()
        self.xc_client.get_all_live_streams.assert_called_once()
        self.assertEqual(
            ChannelGroupM3UAccount.objects.filter(
                m3u_account=self.account, enabled=True
            ).count(),
            6,
        )

    def test_failed_check_changes_nothing_and_is_retried(self):
        fetch = self.xc_client.get_all_live_streams
        for failure in ([ValueError("down")], [[]]):
            with self.subTest(failure=failure):
                fetch.side_effect = failure

                with self.assertRaises(XCRenameCheckError):
                    process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

                self.assertFalse(
                    ChannelGroup.objects.filter(name="Sports (New)").exists()
                )
                self.assertEqual(
                    self.relation_named("Sports (Old)").custom_properties["xc_id"],
                    "648",
                )

        fetch.side_effect = None
        process_groups(self.account, {"Sports (New)": {"xc_id": "648"}})

        self.assertEqual(self.relation_named("Sports (New)").id, self.relation.id)

    @patch("apps.m3u.tasks.TaskLockRenewer")
    @patch("apps.m3u.tasks.release_task_lock")
    @patch("apps.m3u.tasks.acquire_task_lock", return_value=True)
    @patch("apps.m3u.tasks._release_task_db_connection")
    def test_failed_check_stops_the_refresh_with_an_error(
        self, _release_connection, _acquire, release, renewer
    ):
        self.xc_client.get_live_categories.return_value = [
            {"category_id": "648", "category_name": "Sports (New)"}
        ]
        self.xc_client.get_all_live_streams.side_effect = ValueError(
            "500 for http://example.com/player_api.php?username=user&password=pass"
        )

        error, groups = refresh_m3u_groups(self.account.id, full_refresh=True)

        self.account.refresh_from_db()
        self.assertIsNone(groups)
        self.assertEqual(error, str(XCRenameCheckError()))
        self.assertEqual(self.account.last_message, error)
        self.assertNotIn("password", error)
        self.assertEqual(self.account.status, M3UAccount.Status.ERROR)
        release.assert_called_once_with("refresh_m3u_account_groups", self.account.id)
        renewer.return_value.stop.assert_called_once()

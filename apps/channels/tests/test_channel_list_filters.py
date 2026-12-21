from django.test import TestCase
from django.contrib.auth import get_user_model
from drf_spectacular.drainage import GENERATOR_STATS
from drf_spectacular.generators import SchemaGenerator
from rest_framework import status
from rest_framework.test import APIClient

from apps.channels.models import Channel, ChannelGroup, ChannelOverride

User = get_user_model()

LIST_URL = "/api/channels/channels/"
IDS_URL = "/api/channels/channels/ids/"
BY_UUIDS_URL = "/api/channels/channels/by-uuids/"
NUMBERS_IN_RANGE_URL = "/api/channels/channels/numbers-in-range/"


class ChannelListFilterTests(TestCase):
    """Query params on /api/channels/channels/ must narrow the result set."""

    @classmethod
    def setUpTestData(cls):
        cls.sports = ChannelGroup.objects.create(name="Sports")
        cls.news = ChannelGroup.objects.create(name="News")

        # Auto-created by an M3U sync, in Sports.
        cls.auto_channel = Channel.objects.create(
            channel_number=1.0,
            name="Auto Channel",
            tvg_id="auto",
            channel_group=cls.sports,
            auto_created=True,
        )
        # Created by hand, in News.
        cls.manual_channel = Channel.objects.create(
            channel_number=2.0,
            name="Manual Channel",
            tvg_id="manual",
            channel_group=cls.news,
            auto_created=False,
        )

    def setUp(self):
        self.user = User.objects.create_user(
            username="filteruser", password="testpass123", user_level=10
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _names(self, response):
        # The channel list only paginates when page/page_size is sent.
        return sorted(channel["name"] for channel in response.data)

    # ── auto_created ────────────────────────────────────────

    def test_filter_auto_created_true_excludes_manual_channels(self):
        response = self.client.get(LIST_URL, {"auto_created": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(response), ["Auto Channel"])

    def test_filter_auto_created_false_excludes_auto_created_channels(self):
        response = self.client.get(LIST_URL, {"auto_created": "false"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(response), ["Manual Channel"])

    def test_filter_auto_created_accepts_numeric_and_mixed_case_booleans(self):
        """1/0 and any case of true/false must filter, not be dropped."""
        for value in ("1", "TRUE", "True"):
            with self.subTest(value=value):
                response = self.client.get(LIST_URL, {"auto_created": value})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(self._names(response), ["Auto Channel"])

        for value in ("0", "FALSE", "False"):
            with self.subTest(value=value):
                response = self.client.get(LIST_URL, {"auto_created": value})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(self._names(response), ["Manual Channel"])

    def test_filter_auto_created_unrecognised_value_is_ignored(self):
        """Documents a known limit: only true/false and 1/0 are understood.

        django-filter's BooleanWidget maps anything else to None, which means
        "not filtered". Rejecting unrecognised values with a 400 would be a
        project-wide strictness change for every boolean filter, so it is left
        for a maintainer decision rather than made unilaterally here.
        """
        for value in ("yes", "garbage"):
            with self.subTest(value=value):
                response = self.client.get(LIST_URL, {"auto_created": value})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    self._names(response), ["Auto Channel", "Manual Channel"]
                )

    def test_filter_auto_created_applies_to_the_paginated_response(self):
        response = self.client.get(
            LIST_URL, {"auto_created": "true", "page": "1", "page_size": "10"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(
            [channel["name"] for channel in response.data["results"]],
            ["Auto Channel"],
        )

    def test_filter_auto_created_applies_to_the_ids_action(self):
        """ids/ shares the filterset, so it must narrow the same way."""
        response = self.client.get(IDS_URL, {"auto_created": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), [self.auto_channel.id])

    def test_filter_auto_created_combines_with_another_filter(self):
        matching = self.client.get(
            LIST_URL, {"auto_created": "true", "channel_group": "Sports"}
        )
        self.assertEqual(matching.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(matching), ["Auto Channel"])

        # The two filters AND together, so a mismatched pair matches nothing.
        conflicting = self.client.get(
            LIST_URL, {"auto_created": "true", "channel_group": "News"}
        )
        self.assertEqual(conflicting.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(conflicting), [])

    def test_omitting_auto_created_returns_every_channel(self):
        response = self.client.get(LIST_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(response), ["Auto Channel", "Manual Channel"])

    # ── channel_group / channel_group_id ────────────────────

    def test_filter_channel_group_id_excludes_other_groups(self):
        response = self.client.get(LIST_URL, {"channel_group_id": self.sports.id})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(response), ["Auto Channel"])

    def test_filter_channel_group_id_accepts_comma_separated_ids(self):
        """Same multi-value shape as channel_group names."""
        response = self.client.get(
            LIST_URL,
            {"channel_group_id": f"{self.sports.id},{self.news.id}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self._names(response), ["Auto Channel", "Manual Channel"]
        )

    def test_filter_channel_group_id_rejects_a_non_numeric_value(self):
        response = self.client.get(LIST_URL, {"channel_group_id": "abc"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("channel_group_id", response.data)

    def test_filter_channel_group_id_rejects_a_fractional_id(self):
        """A fraction must not be truncated into another group's channels."""
        response = self.client.get(LIST_URL, {"channel_group_id": f"{self.sports.id}.7"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("channel_group_id", response.data)

    def test_filter_channel_group_id_rejects_a_fractional_id_in_a_list(self):
        response = self.client.get(
            LIST_URL,
            {"channel_group_id": f"{self.sports.id},{self.news.id}.5"},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("channel_group_id", response.data)

    def test_channel_group_matches_group_names_not_ids(self):
        """channel_group takes effective group names; an id is just an unused name."""
        by_name = self.client.get(LIST_URL, {"channel_group": "Sports"})
        self.assertEqual(by_name.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(by_name), ["Auto Channel"])

        by_id = self.client.get(LIST_URL, {"channel_group": str(self.sports.id)})
        self.assertEqual(by_id.status_code, status.HTTP_200_OK)
        self.assertEqual(self._names(by_id), [])

    def test_channel_group_filters_follow_the_override_group(self):
        """An override's group wins for both the name and the id filter."""
        ChannelOverride.objects.create(channel=self.auto_channel, channel_group=self.news)

        # Moved into News by the override...
        by_name = self.client.get(LIST_URL, {"channel_group": "News"})
        self.assertEqual(self._names(by_name), ["Auto Channel", "Manual Channel"])
        by_id = self.client.get(LIST_URL, {"channel_group_id": self.news.id})
        self.assertEqual(self._names(by_id), ["Auto Channel", "Manual Channel"])

        # ...so it no longer matches its own Channel.channel_group.
        by_name = self.client.get(LIST_URL, {"channel_group": "Sports"})
        self.assertEqual(self._names(by_name), [])
        by_id = self.client.get(LIST_URL, {"channel_group_id": self.sports.id})
        self.assertEqual(self._names(by_id), [])

    def test_channel_group_filters_fall_back_when_the_override_is_unset(self):
        """An override row with no group must not mask the channel's own group."""
        override = ChannelOverride.objects.create(channel=self.auto_channel)
        self.assertIsNone(override.channel_group_id)

        by_name = self.client.get(LIST_URL, {"channel_group": "Sports"})
        self.assertEqual(self._names(by_name), ["Auto Channel"])
        by_id = self.client.get(LIST_URL, {"channel_group_id": self.sports.id})
        self.assertEqual(self._names(by_id), ["Auto Channel"])

    # ── schema ──────────────────────────────────────────────

    def test_filters_are_not_advertised_on_actions_that_ignore_them(self):
        """by-uuids/ and numbers-in-range/ build their own querysets.

        Documenting a parameter an endpoint silently drops is the defect this
        change exists to fix, so the filterset must stay off those actions.
        """
        with GENERATOR_STATS.silence():
            schema = SchemaGenerator().get_schema(request=None, public=True)

        def params(path, method):
            return {
                parameter["name"]
                for parameter in schema["paths"][path][method].get("parameters", [])
            }

        list_params = params(LIST_URL, "get")
        self.assertIn("auto_created", list_params)
        self.assertIn("channel_group_id", list_params)

        ignored_filter_params = (
            "auto_created",
            "channel_group_id",
            "channel_group",
            "name",
            "epg",
            "search",
            "ordering",
        )

        # All seven entries the three class-level backends contributed, not
        # just the two this change added. page/page_size stay: they come from
        # the paginator, not a filter backend.
        by_uuids_params = params(BY_UUIDS_URL, "post")
        for name in ignored_filter_params:
            self.assertNotIn(name, by_uuids_params)

        # numbers-in-range keeps its own start/end docs from extend_schema.
        numbers_params = params(NUMBERS_IN_RANGE_URL, "get")
        for name in ignored_filter_params:
            self.assertNotIn(name, numbers_params)
        self.assertIn("start", numbers_params)
        self.assertIn("end", numbers_params)

    def test_by_uuids_returns_every_posted_uuid_regardless_of_filters(self):
        """Pins the runtime contract: a query filter on by-uuids/ does nothing.

        get_by_uuids looks channels up by the posted uuids and never calls
        filter_queryset, so this holds however the action's filter_backends are
        configured. The schema test above is what guards filter_backends=[].
        """
        response = self.client.post(
            f"{BY_UUIDS_URL}?auto_created=true",
            {"uuids": [str(self.auto_channel.uuid), str(self.manual_channel.uuid)]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(channel["name"] for channel in response.data),
            ["Auto Channel", "Manual Channel"],
        )

    def test_numbers_in_range_ignores_list_filters_at_runtime(self):
        """Paired with the schema test: range lookup does not apply ChannelFilter."""
        response = self.client.get(
            NUMBERS_IN_RANGE_URL,
            {
                "start": "1",
                "end": "10",
                "auto_created": "true",
                "channel_group_id": self.sports.id,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = sorted(row["name"] for row in response.data["occupants"])
        self.assertEqual(names, ["Auto Channel", "Manual Channel"])

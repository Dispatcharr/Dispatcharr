"""Shared M3U streams move to an enabled account when their owner is disabled."""

import uuid

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from apps.channels.models import (
    ChannelGroup,
    ChannelGroupM3UAccount,
    Stream,
)
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import process_m3u_batch_direct


class SharedStreamTestMixin:
    def setUp(self):
        suffix = uuid.uuid4().hex[:8]
        self.first = M3UAccount.objects.create(
            name=f"first-{suffix}",
            server_url="http://example.test/first.m3u",
        )
        self.second = M3UAccount.objects.create(
            name=f"second-{suffix}",
            server_url="http://example.test/second.m3u",
        )
        self.group = ChannelGroup.objects.create(name=f"shared-{suffix}")
        for account in (self.first, self.second):
            ChannelGroupM3UAccount.objects.create(
                channel_group=self.group,
                m3u_account=account,
                enabled=True,
            )
        self.url = f"http://example.test/{suffix}.ts"
        self.name = f"Shared {suffix}"
        self.stream = Stream.objects.create(
            name=self.name,
            url=self.url,
            m3u_account=self.first,
            channel_group=self.group,
            stream_hash=Stream.generate_hash_key(self.name, self.url, "", ["url"]),
        )

    def _process(self, account):
        entry = {
            "name": self.name,
            "url": self.url,
            "attributes": {"group-title": self.group.name},
        }
        return process_m3u_batch_direct(
            account.id,
            [entry],
            {self.group.name: self.group.id},
            ["url"],
            compiled_filters=[],
        )

    def _set_active(self, account, is_active):
        account.is_active = is_active
        account.save()

    def _owner_id(self):
        self.stream.refresh_from_db()
        return self.stream.m3u_account_id


class SharedStreamOwnershipTests(SharedStreamTestMixin, TransactionTestCase):
    def _visible_ids(self):
        user = get_user_model().objects.create_user(
            username=f"viewer-{uuid.uuid4().hex[:8]}",
            password="testpass123",
            user_level=10,
        )
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.get("/api/channels/streams/", {"page_size": 10000})
        self.assertEqual(response.status_code, 200)
        data = response.data
        results = data["results"] if "results" in data else data
        return {item["id"] for item in results}

    def test_enabled_owner_keeps_shared_stream(self):
        self._process(self.second)

        self.assertEqual(self._owner_id(), self.first.id)
        self.assertEqual(Stream.objects.filter(url=self.url).count(), 1)

    def test_own_account_refresh_keeps_stream(self):
        self._process(self.first)

        self.assertEqual(self._owner_id(), self.first.id)

    def test_disabled_owner_hides_stream_until_enabled_account_refreshes(self):
        self._set_active(self.first, False)

        self.assertEqual(self._owner_id(), self.first.id)
        self.assertNotIn(self.stream.id, self._visible_ids())

        self._process(self.second)

        self.assertEqual(self._owner_id(), self.second.id)
        self.assertIn(self.stream.id, self._visible_ids())

    def test_reenabling_first_owner_does_not_take_stream_back(self):
        self._set_active(self.first, False)
        self._process(self.second)
        self._set_active(self.first, True)

        self._process(self.first)

        self.assertEqual(self._owner_id(), self.second.id)

"""Unusable M3U Hash Key values must not collapse or delete streams."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from apps.channels.models import ChannelGroup, Stream
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import _refresh_single_m3u_account_impl
from core.models import STREAM_SETTINGS_KEY, CoreSettings
from core.tasks import rehash_streams, release_rehash_locks

User = get_user_model()


def _set_global_hash_key(value):
    CoreSettings._update_group(
        STREAM_SETTINGS_KEY, "Stream Settings", {"m3u_hash_key": value}
    )


def _release_queued_locks(*args, **kwargs):
    """Stand in for the rehash task so queued saves do not leave locks behind."""
    release_rehash_locks(
        kwargs["preacquired_lock_ids"], kwargs["preacquired_lock_token"]
    )


def _make_stream(account, name, group=None):
    url = f"http://example.test/{name}.ts"
    return Stream.objects.create(
        name=name,
        url=url,
        m3u_account=account,
        channel_group=group,
        stream_hash=Stream.generate_hash_key(
            name, url, "", ["url"], m3u_id=account.id
        ),
    )


class GenerateHashKeyGuardTests(TestCase):
    def test_empty_keys_raise_instead_of_hashing_an_empty_object(self):
        with self.assertRaises(ValueError):
            Stream.generate_hash_key("A", "http://a", "a", [], m3u_id=1, group="G")


class UnusableHashKeyRefreshTests(TransactionTestCase):
    def test_refresh_refuses_and_leaves_existing_streams(self):
        _set_global_hash_key("url")
        account = M3UAccount.objects.create(
            name="Unusable Refresh Account",
            server_url="http://example.test/unusable.m3u",
            is_active=True,
        )
        group = ChannelGroup.objects.create(name="Unusable Group")
        stream = _make_stream(account, "keep", group)

        _set_global_hash_key("")
        result = _refresh_single_m3u_account_impl(account.id)
        account.refresh_from_db()
        stream.refresh_from_db()

        self.assertIn("M3U Hash Key is unusable", result)
        self.assertEqual(account.status, M3UAccount.Status.ERROR)
        self.assertFalse(stream.is_stale)


class UnusableHashKeyRehashTests(TestCase):
    def test_rehash_refuses_empty_keys_and_leaves_streams(self):
        account = M3UAccount.objects.create(
            name="Unusable Rehash Account", is_active=True
        )
        for n in range(3):
            _make_stream(account, f"rehash-{n}")

        result = rehash_streams([])

        self.assertIn("Rehash refused", result)
        self.assertEqual(Stream.objects.filter(m3u_account=account).count(), 3)


class GlobalHashKeySerializerTests(TestCase):
    def setUp(self):
        _set_global_hash_key("name,url")
        self.client = APIClient()
        self.client.force_authenticate(
            user=User.objects.create_user(
                username="unusable_hash_admin", password="pw", user_level=10
            )
        )
        self.settings = CoreSettings.objects.get(key=STREAM_SETTINGS_KEY)

    def _patch(self, value):
        with patch(
            "core.api_views.rehash_streams.delay", side_effect=_release_queued_locks
        ) as delay:
            response = self.client.patch(
                f"/api/core/settings/{self.settings.id}/",
                {"value": value},
                format="json",
            )
        self.settings.refresh_from_db()
        return response, delay

    def test_saves_without_a_real_hash_field_are_rejected(self):
        stored = dict(self.settings.value)
        without_key = {k: v for k, v in stored.items() if k != "m3u_hash_key"}
        bad_values = [without_key, "", [], "abc", 5]
        bad_values += [
            dict(stored, m3u_hash_key=bad)
            for bad in (
                "",
                "tvg-id",
                "name,tvgid",
                "name,tvg-id",
                ["url"],
                1,
                {"fields": "name,url"},
            )
        ]
        for value in bad_values:
            with self.subTest(value=value):
                response, delay = self._patch(value)
                self.assertEqual(response.status_code, 400)
                delay.assert_not_called()
                self.assertEqual(self.settings.value, stored)

    def test_save_with_an_unknown_stored_field_is_rejected(self):
        _set_global_hash_key("name,tvg-id")
        self.settings.refresh_from_db()
        stored = dict(self.settings.value)

        response, delay = self._patch(dict(stored, hdhr_tuner_count=4))

        self.assertEqual(response.status_code, 400)
        self.assertIn("tvg-id", str(response.data))
        delay.assert_not_called()
        self.assertEqual(self.settings.value, stored)

    def test_repairing_an_unknown_stored_field_saves_the_remaining_fields(self):
        _set_global_hash_key("name,tvg-id")
        self.settings.refresh_from_db()

        response, delay = self._patch(
            dict(self.settings.value, m3u_hash_key="name")
        )

        self.assertEqual(response.status_code, 200)
        delay.assert_not_called()
        self.assertEqual(self.settings.value["m3u_hash_key"], "name")

    def test_replacing_a_corrupt_stored_value_queues_a_rehash(self):
        _set_global_hash_key(["name", "url"])
        self.settings.refresh_from_db()

        response, delay = self._patch(
            dict(self.settings.value, m3u_hash_key="url")
        )

        self.assertEqual(response.status_code, 200)
        delay.assert_called_once()
        self.assertEqual(delay.call_args.args[0], ["url"])

    def test_rehash_endpoint_refuses_when_stored_key_is_unusable(self):
        _set_global_hash_key("")
        with patch("core.api_views.rehash_streams.delay") as delay:
            response = self.client.post("/api/core/rehash-streams/")
        self.assertEqual(response.status_code, 400)
        delay.assert_not_called()

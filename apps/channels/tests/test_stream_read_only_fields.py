"""Stream identity and ownership fields are set by the server, not API clients."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.channels.models import Stream
from apps.m3u.models import CUSTOM_M3U_ACCOUNT_NAME, M3UAccount


class StreamReadOnlyFieldTests(TestCase):
    def setUp(self):
        self.custom_account, _ = M3UAccount.objects.get_or_create(
            name=CUSTOM_M3U_ACCOUNT_NAME,
            locked=True,
            defaults={"is_active": True, "max_streams": 0},
        )
        self.provider = M3UAccount.objects.create(
            name="Provider", server_url="http://example.com/list.m3u"
        )
        admin = get_user_model().objects.create_user(
            username="stream-admin", password="x", user_level=10
        )
        self.client = APIClient()
        self.client.force_authenticate(admin)
        self.supplied = {
            "m3u_account": self.provider.id,
            "is_custom": False,
            "stream_hash": "client-supplied-hash",
            "stream_id": 42,
            "stream_chno": 7.5,
        }

    def assert_server_owned(self, stream):
        self.assertEqual(stream.m3u_account_id, self.custom_account.id)
        self.assertTrue(stream.is_custom)
        self.assertNotEqual(stream.stream_hash, "client-supplied-hash")
        self.assertIsNone(stream.stream_id)
        self.assertIsNone(stream.stream_chno)

    def test_create_ignores_server_owned_fields(self):
        response = self.client.post(
            "/api/channels/streams/",
            {"name": "Manual", "url": "http://example.com/manual", **self.supplied},
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        stream = Stream.objects.get(id=response.data["id"])
        self.assert_server_owned(stream)
        self.assertTrue(stream.stream_hash)

    def test_update_ignores_server_owned_fields(self):
        stream = Stream.objects.create(name="Manual", url="http://example.com/manual")
        stream.refresh_from_db()
        original_hash = stream.stream_hash

        response = self.client.patch(
            f"/api/channels/streams/{stream.id}/",
            {"name": "Renamed", **self.supplied},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        stream.refresh_from_db()
        self.assertEqual(stream.name, "Renamed")
        self.assertEqual(stream.stream_hash, original_hash)
        self.assert_server_owned(stream)

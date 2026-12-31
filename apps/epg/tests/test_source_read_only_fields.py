"""EPG source timestamps are set by the server, not API clients."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.epg.models import EPGSource


class EPGSourceReadOnlyFieldTests(TestCase):
    def test_update_ignores_client_supplied_timestamps(self):
        admin = get_user_model().objects.create_user(
            username="epg-admin", password="x", user_level=10
        )
        client = APIClient()
        client.force_authenticate(admin)
        source = EPGSource.objects.create(name="Guide", source_type="xmltv")
        created_at = source.created_at

        response = client.patch(
            f"/api/epg/sources/{source.id}/",
            {
                "name": "Renamed Guide",
                "created_at": "2000-01-01T00:00:00Z",
                "updated_at": "2000-01-01T00:00:00Z",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertEqual(source.name, "Renamed Guide")
        self.assertEqual(source.created_at, created_at)
        self.assertIsNone(source.updated_at)

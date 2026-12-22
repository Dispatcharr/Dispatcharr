"""Tests for the recordings list option used by the TV Guide."""

from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.channels.models import Channel, Recording

User = get_user_model()

URL = "/api/channels/recordings/"


@override_settings(ALLOWED_HOSTS=["testserver"])
class RecordingGuideFilterTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self._user(User.UserLevel.ADMIN))
        self.channel = self._channel(user_level=0)

    def _user(self, user_level):
        return User.objects.create_user(
            username=f"guide-filter-{uuid4().hex[:8]}",
            password="pass",
            user_level=user_level,
        )

    def _channel(self, *, user_level):
        return Channel.objects.create(
            name=f"Guide Filter {uuid4().hex[:6]}",
            user_level=user_level,
        )

    def _recording(self, custom_properties, channel=None, starts_in_hours=1):
        start = timezone.now() + timedelta(hours=starts_in_hours)
        return Recording.objects.create(
            channel=channel or self.channel,
            start_time=start,
            end_time=start + timedelta(hours=1),
            custom_properties=custom_properties,
        )

    def _listed_ids(self, query="?for_guide=true"):
        response = self.client.get(f"{URL}{query}")
        self.assertEqual(response.status_code, 200)
        return {row["id"] for row in response.json()}

    def test_returns_only_recordings_that_get_an_indicator(self):
        program = {"id": 1, "title": "Show"}
        shown = {
            self._recording({"program": program}).id,
            self._recording({"program": program, "status": None}).id,
            self._recording({"program": program, "status": "scheduled"}).id,
            self._recording({"program": program, "status": "recording"}).id,
            self._recording({"program": {"id": "dummy-standard-1"}}).id,
            # Recurring and manual recordings have no program id, and mark
            # the programs their time window covers.
            self._recording({"program": {"title": "No id"}, "status": "scheduled"}).id,
            self._recording({"status": "scheduled"}).id,
            self._recording({}).id,
            self._recording(None).id,
        }
        for status in ("stopped", "completed", "interrupted", "failed"):
            self._recording({"program": program, "status": status})
            self._recording({"status": status})
        # Ended without ever reaching a final status.
        self._recording({"program": program}, starts_in_hours=-3)
        self._recording({"status": "scheduled"}, starts_in_hours=-3)

        self.assertEqual(self._listed_ids(), shown)

    def test_list_is_unfiltered_without_the_option(self):
        finished = self._recording({"program": {"id": 1}, "status": "completed"})
        manual = self._recording({})

        self.assertEqual(self._listed_ids(""), {finished.id, manual.id})
        self.assertEqual(
            self._listed_ids("?for_guide=false"), {finished.id, manual.id}
        )

    def test_option_keeps_channel_access_scoping(self):
        visible = self._recording({"program": {"id": 1}})
        self._recording(
            {"program": {"id": 2}},
            channel=self._channel(user_level=User.UserLevel.ADMIN),
        )
        self.client.force_authenticate(user=self._user(User.UserLevel.STANDARD))

        self.assertEqual(self._listed_ids(), {visible.id})

    def test_option_does_not_hide_a_single_recording(self):
        finished = self._recording({"program": {"id": 1}, "status": "completed"})

        response = self.client.get(f"{URL}{finished.id}/?for_guide=true")

        self.assertEqual(response.status_code, 200)

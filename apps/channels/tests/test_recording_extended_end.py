"""Tests for remembering an end time that the user chose to extend."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.channels.models import Channel, Recording

User = get_user_model()


@override_settings(ALLOWED_HOSTS=["testserver"])
class ExtendedEndTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        user = User.objects.create_user(
            username=f"extended-end-{uuid4().hex[:8]}",
            password="pass",
            user_level=User.UserLevel.ADMIN,
        )
        self.client.force_authenticate(user=user)
        self.channel = Channel.objects.create(name=f"Extended End {uuid4().hex[:6]}")
        self.start = timezone.now() + timedelta(hours=2)
        self.end = self.start + timedelta(hours=1)
        self.program = {
            "id": 1,
            "title": "Show",
            "start_time": self.start.isoformat(),
            "end_time": self.end.isoformat(),
        }
        self.recording = Recording.objects.create(
            channel=self.channel,
            start_time=self.start,
            end_time=self.end,
            custom_properties={"status": "scheduled", "program": self.program},
        )

    def _patch(self, data):
        response = self.client.patch(
            f"/api/channels/recordings/{self.recording.id}/", data, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.recording.refresh_from_db()
        return self.recording

    def test_moving_the_end_later_remembers_the_new_end(self):
        later = self.end + timedelta(minutes=20)
        recording = self._patch({"end_time": later.isoformat()})

        self.assertEqual(recording.end_time, later)
        self.assertEqual(
            recording.custom_properties["extended_end_time"], later.isoformat()
        )
        self.assertEqual(recording.custom_properties["program"], self.program)
        self.assertEqual(recording.custom_properties["status"], "scheduled")

    def test_moving_the_end_earlier_does_not_record_an_extension(self):
        recording = self._patch(
            {"end_time": (self.end - timedelta(minutes=10)).isoformat()}
        )

        self.assertNotIn("extended_end_time", recording.custom_properties)

    def test_end_must_be_after_the_start_that_will_be_saved(self):
        from apps.channels.serializers import RecordingSerializer

        fixed = timezone.now()
        serializer = RecordingSerializer(
            data={
                "channel": self.channel.id,
                "start_time": fixed - timedelta(minutes=10),
                "end_time": fixed,
            }
        )
        with patch(
            "apps.channels.serializers.timezone.now", return_value=fixed
        ):
            valid = serializer.is_valid()

        self.assertFalse(valid)
        self.assertIn("End time must be after start time.", str(serializer.errors))

    def _make_running(self):
        started = timezone.now() - timedelta(minutes=20)
        Recording.objects.filter(pk=self.recording.pk).update(
            start_time=started,
            custom_properties={"status": "recording", "program": self.program},
        )
        return started

    def test_edit_while_running_keeps_the_start_time(self):
        started = self._make_running()

        recording = self._patch(
            {
                "start_time": started.isoformat(),
                "end_time": self.end.isoformat(),
            }
        )

        self.assertEqual(recording.start_time, started)

    def test_edit_without_start_while_running_keeps_the_start_time(self):
        started = self._make_running()

        recording = self._patch({"end_time": self.end.isoformat()})

        self.assertEqual(recording.start_time, started)

    def test_new_recording_of_a_program_already_airing_starts_now(self):
        now = timezone.now()
        response = self.client.post(
            "/api/channels/recordings/",
            {
                "channel": self.channel.id,
                "start_time": (now - timedelta(minutes=20)).isoformat(),
                "end_time": (now + timedelta(minutes=40)).isoformat(),
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        created = Recording.objects.get(pk=response.json()["id"])
        self.assertGreaterEqual(created.start_time, now - timedelta(seconds=5))
        self.assertLess(created.start_time, now + timedelta(minutes=1))

    def test_edit_without_an_end_change_does_not_record_an_extension(self):
        recording = self._patch({"end_time": self.end.isoformat()})

        self.assertNotIn("extended_end_time", recording.custom_properties)

    @patch("core.models.CoreSettings.get_dvr_pre_offset_minutes", return_value=0)
    @patch("core.models.CoreSettings.get_dvr_post_offset_minutes", return_value=5)
    def test_padding_added_by_an_update_is_not_an_extension(self, _post, _pre):
        recording = self._patch(
            {
                "start_time": self.start.isoformat(),
                "end_time": self.end.isoformat(),
                "custom_properties": {"status": "scheduled", "program": self.program},
            }
        )

        self.assertGreater(recording.end_time, self.end)
        self.assertNotIn("extended_end_time", recording.custom_properties)

    def test_client_cannot_set_the_extension_record(self):
        response = self.client.post(
            "/api/channels/recordings/",
            {
                "channel": self.channel.id,
                "start_time": self.start.isoformat(),
                "end_time": self.end.isoformat(),
                "custom_properties": {"extended_end_time": self.end.isoformat()},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        created = Recording.objects.get(pk=response.json()["id"])
        self.assertNotIn("extended_end_time", created.custom_properties or {})

        recording = self._patch(
            {
                "custom_properties": {
                    "status": "scheduled",
                    "extended_end_time": (self.end + timedelta(hours=3)).isoformat(),
                }
            }
        )
        self.assertNotIn("extended_end_time", recording.custom_properties)

    def test_edit_keeps_an_existing_extension_record(self):
        later = self.end + timedelta(minutes=20)
        self._patch({"end_time": later.isoformat()})

        recording = self._patch(
            {"custom_properties": {"status": "scheduled", "program": self.program}}
        )

        self.assertEqual(
            recording.custom_properties["extended_end_time"], later.isoformat()
        )

    @patch("core.utils.send_websocket_update")
    def test_extend_endpoint_remembers_the_new_end(self, _ws):
        Recording.objects.filter(pk=self.recording.pk).update(
            start_time=timezone.now() - timedelta(minutes=10),
            custom_properties={
                "status": "recording",
                "program": self.program,
                "file_name": "show.mkv",
            },
        )

        response = self.client.post(
            f"/api/channels/recordings/{self.recording.id}/extend/",
            {"extra_minutes": 30},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.recording.refresh_from_db()
        self.assertEqual(
            self.recording.custom_properties["extended_end_time"],
            self.recording.end_time.isoformat(),
        )
        self.assertEqual(self.recording.custom_properties["status"], "recording")
        self.assertEqual(self.recording.custom_properties["file_name"], "show.mkv")
        self.assertEqual(self.recording.custom_properties["program"], self.program)

"""Recordings that start together must not choose the same output file."""
import threading
import time
from datetime import timedelta
from unittest.mock import patch

from django.db import OperationalError, connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from apps.channels import tasks
from apps.channels.models import Channel, Recording
from apps.channels.tasks import _build_output_paths


@patch("apps.channels.signals.schedule_recording_task", return_value="mock-task-id")
class OutputPathReservationTests(TransactionTestCase):
    def setUp(self):
        self.first_channel = Channel.objects.create(channel_number=81, name="Backup A")
        self.second_channel = Channel.objects.create(channel_number=82, name="Backup B")
        self.start = timezone.now() + timedelta(hours=1)
        self.end = self.start + timedelta(hours=3)
        self.program = {"id": 4242, "title": "Backup Football", "tvg_id": "espn"}

    def _recording(self, channel):
        return Recording.objects.create(
            channel=channel,
            start_time=self.start,
            end_time=self.end,
            custom_properties={"program": dict(self.program), "poster_url": "keep"},
        )

    def _paths(self, recording):
        return _build_output_paths(
            recording.channel,
            recording.custom_properties["program"],
            recording.start_time,
            recording.end_time,
            recording.id,
        )

    def test_chosen_path_is_saved_before_returning(self, _sched):
        recording = self._recording(self.first_channel)
        with patch("apps.channels.tasks.os.makedirs"):
            final_path, hls_dir, filename = self._paths(recording)

        recording.refresh_from_db()
        saved = recording.custom_properties
        self.assertEqual(saved["file_path"], final_path)
        self.assertEqual(saved["file_name"], filename)
        self.assertEqual(saved["_hls_dir"], hls_dir)
        self.assertEqual(saved["poster_url"], "keep")
        self.assertEqual(saved["program"]["title"], "Backup Football")

    def test_second_recording_of_same_program_gets_another_file(self, _sched):
        first = self._recording(self.first_channel)
        second = self._recording(self.second_channel)
        with patch("apps.channels.tasks.os.makedirs"):
            first_path, _, _ = self._paths(first)
            second_path, _, second_name = self._paths(second)

        self.assertNotEqual(first_path, second_path)
        self.assertTrue(second_name.endswith("_2.mkv"), second_name)

    def test_failed_reservation_still_returns_paths(self, _sched):
        recording = self._recording(self.first_channel)
        with patch("apps.channels.tasks.os.makedirs"), patch.object(
            Recording.objects,
            "select_for_update",
            side_effect=OperationalError("database unavailable"),
        ):
            final_path, hls_dir, filename = self._paths(recording)

        self.assertTrue(final_path.endswith(filename))
        self.assertIn(f".dvr_{recording.id}_hls", hls_dir)

    def test_recordings_choosing_at_the_same_time_get_different_files(self, _sched):
        if connection.vendor != "postgresql":
            self.skipTest("Concurrent allocation needs PostgreSQL row locking")
        recordings = [
            self._recording(self.first_channel),
            self._recording(self.second_channel),
        ]
        barrier = threading.Barrier(len(recordings))
        results = {}
        errors = []

        def choose(recording):
            try:
                barrier.wait(timeout=10)
                results[recording.id] = self._paths(recording)[0]
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        choose_paths = tasks._choose_output_paths

        def slow_choose(*args):
            # Hold the choice before it is saved, so that without the lock
            # both threads would reliably take the same name.
            paths = choose_paths(*args)
            time.sleep(0.3)
            return paths

        with patch("apps.channels.tasks.os.makedirs"), patch.object(
            tasks, "_choose_output_paths", slow_choose
        ):
            threads = [
                threading.Thread(target=choose, args=(recording,))
                for recording in recordings
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(len(set(results.values())), 2)
        for recording in recordings:
            recording.refresh_from_db()
            self.assertEqual(
                recording.custom_properties["file_path"], results[recording.id]
            )

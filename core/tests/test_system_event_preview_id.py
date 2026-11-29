from unittest.mock import patch

from django.test import TestCase

from core.models import SystemEvent
from core.utils import log_system_event


@patch("core.utils._dispatch_system_event_integrations")
class LogSystemEventWorkerIdTests(TestCase):
    def test_stream_preview_worker_id_is_skipped_without_an_error(self, mock_dispatch):
        events_before = SystemEvent.objects.count()

        with self.assertNoLogs("core.utils", level="ERROR"):
            log_system_event("channel_start", channel_id="a" * 64 + ".p74", channel_name="Preview")

        self.assertEqual(SystemEvent.objects.count(), events_before)
        mock_dispatch.assert_not_called()

    def test_channel_uuid_is_logged(self, mock_dispatch):
        channel_id = "11111111-2222-3333-4444-555555555555"

        log_system_event("channel_start", channel_id=channel_id, channel_name="CNN")

        event = SystemEvent.objects.get(event_type="channel_start")
        self.assertEqual(str(event.channel_id), channel_id)
        mock_dispatch.assert_called_once()

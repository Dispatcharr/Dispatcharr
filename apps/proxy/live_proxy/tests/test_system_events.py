"""Live-proxy events skip stream preview workers before the channel UUID column."""

from unittest.mock import patch

from django.test import SimpleTestCase

CHANNEL_ID = "11111111-2222-3333-4444-555555555555"
PREVIEW_WORKER_ID = "a" * 64 + ".p74"


@patch("apps.proxy.live_proxy.utils._log_system_event")
class ProxySystemEventTests(SimpleTestCase):
    def test_channel_uuid_is_recorded(self, record):
        from apps.proxy.live_proxy.utils import log_system_event

        log_system_event("channel_start", channel_id=CHANNEL_ID, channel_name="CNN")

        record.assert_called_once_with(
            "channel_start",
            channel_id=CHANNEL_ID,
            channel_name="CNN",
        )

    def test_stream_preview_worker_is_not_recorded(self, record):
        from apps.proxy.live_proxy.utils import log_system_event

        log_system_event(
            "channel_start", channel_id=PREVIEW_WORKER_ID, channel_name="Preview"
        )

        record.assert_not_called()

    def test_event_without_a_channel_is_recorded(self, record):
        from apps.proxy.live_proxy.utils import log_system_event

        log_system_event("login_success", username="admin")

        record.assert_called_once_with(
            "login_success",
            channel_id=None,
            channel_name=None,
            username="admin",
        )

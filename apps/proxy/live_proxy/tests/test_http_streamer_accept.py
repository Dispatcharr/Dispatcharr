"""The raw HTTP streamer asks providers for MPEG-TS, not playlists."""
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.input.http_streamer import HTTPStreamReader
from core.utils import ACCEPT_MPEGTS


class HTTPStreamReaderAcceptTests(SimpleTestCase):
    @patch("apps.proxy.live_proxy.input.http_streamer.requests.Session")
    def test_requests_mpegts_with_configured_user_agent(self, session_cls):
        # A non-200 response ends the read loop right after the request is made.
        session_cls.return_value.get.return_value.status_code = 404
        reader = HTTPStreamReader("http://provider.example/live/1", user_agent="Player/1.0")
        reader.running = True

        reader._read_stream()

        headers = session_cls.return_value.get.call_args.kwargs["headers"]
        self.assertEqual(headers["Accept"], ACCEPT_MPEGTS)
        self.assertEqual(headers["User-Agent"], "Player/1.0")

    @patch("apps.proxy.live_proxy.input.http_streamer.requests.Session")
    def test_sends_accept_without_user_agent(self, session_cls):
        session_cls.return_value.get.return_value.status_code = 404
        reader = HTTPStreamReader("http://provider.example/live/1")
        reader.running = True

        reader._read_stream()

        headers = session_cls.return_value.get.call_args.kwargs["headers"]
        self.assertEqual(headers, {"Accept": ACCEPT_MPEGTS})

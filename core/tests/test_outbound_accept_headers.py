"""Accept headers sent on outbound provider and API requests."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase, TestCase

from core.utils import (
    ACCEPT_HLS,
    ACCEPT_IMAGE,
    ACCEPT_JSON,
    ACCEPT_M3U,
    ACCEPT_MEDIA,
    ACCEPT_MPEGTS,
    ACCEPT_XMLTV,
    ACCEPT_ZIP,
)

ALL_ACCEPT_VALUES = {
    "ACCEPT_JSON": ACCEPT_JSON,
    "ACCEPT_IMAGE": ACCEPT_IMAGE,
    "ACCEPT_MPEGTS": ACCEPT_MPEGTS,
    "ACCEPT_HLS": ACCEPT_HLS,
    "ACCEPT_MEDIA": ACCEPT_MEDIA,
    "ACCEPT_ZIP": ACCEPT_ZIP,
    "ACCEPT_M3U": ACCEPT_M3U,
    "ACCEPT_XMLTV": ACCEPT_XMLTV,
}


def _media_ranges(value):
    """Lowercased media ranges from an Accept value, without q parameters."""
    return [part.split(";")[0].strip().lower() for part in value.split(",")]


class AcceptConstantsTests(SimpleTestCase):
    def test_no_media_type_is_listed_twice(self):
        """Media types are case-insensitive, so a case variant is a duplicate."""
        for name, value in ALL_ACCEPT_VALUES.items():
            with self.subTest(name=name):
                ranges = _media_ranges(value)
                self.assertEqual(len(ranges), len(set(ranges)), value)

    def test_typed_lists_end_with_low_priority_wildcard(self):
        """The wildcard keeps providers with odd labels working without outranking real types."""
        for name, value in ALL_ACCEPT_VALUES.items():
            if name == "ACCEPT_JSON":
                continue
            with self.subTest(name=name):
                self.assertTrue(value.endswith("*/*;q=0.1"), value)

    def test_mpegts_does_not_advertise_playlists(self):
        """The raw HTTP path pipes MPEG-TS only, so it must not ask for a playlist."""
        self.assertNotIn("mpegurl", ACCEPT_MPEGTS.lower())
        self.assertNotIn("m3u", ACCEPT_MPEGTS.lower())

    def test_hls_prefers_playlists(self):
        self.assertTrue(ACCEPT_HLS.startswith("application/vnd.apple.mpegurl"))


class XtreamCodesAcceptTests(SimpleTestCase):
    def test_client_session_requests_json(self):
        from core.xtream_codes import Client

        client = Client("http://provider.example", "user", "pass", user_agent="Player/1.0")

        self.assertEqual(client.session.headers["Accept"], ACCEPT_JSON)
        self.assertEqual(client.session.headers["User-Agent"], "Player/1.0")

    @patch("core.xtream_codes.time.sleep")
    def test_transient_status_retries_are_bounded(self, sleep):
        from core.xtream_codes import Client, _retry_delay

        def response(status, headers=None):
            result = requests.Response()
            result.status_code = status
            result.headers.update(headers or {})
            result._content = b'{"ok": true}'
            result._content_consumed = True
            result.url = "http://provider/player_api.php"
            return result

        client = Client("http://provider", "user", "secret")
        self.addCleanup(client.session.close)
        first = response(404)
        with patch.object(first, "close") as close, patch.object(
            client.session, "get", side_effect=[first, response(200)]
        ), self.assertLogs("core.xtream_codes", level="INFO") as logs:
            self.assertEqual(client._make_request("player_api.php"), {"ok": True})
        close.assert_called_once()
        sleep.assert_called_once_with(1)
        self.assertNotIn("secret", " ".join(logs.output))

        date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=60))
        self.assertEqual(_retry_delay(response(429, {"Retry-After": date}), 0), 5)
        self.assertEqual(_retry_delay(response(429, {"Retry-After": "30"}), 0), 5)
        self.assertEqual(_retry_delay(response(429, {"Retry-After": "invalid"}), 1), 2)
        sleep.reset_mock()
        with patch.object(client.session, "get", side_effect=[response(429, {"Retry-After": "30"}), response(200)]):
            client._make_request("player_api.php")
        sleep.assert_called_once_with(5)
        last = response(404)
        with patch.object(client.session, "get", side_effect=[response(404), response(404), last]) as get:
            with self.assertRaises(requests.HTTPError) as error:
                client._make_request("player_api.php")
        self.assertIs(error.exception.response, last)
        self.assertEqual(get.call_count, 3)
        with patch.object(client.session, "get", return_value=response(403)) as get:
            with self.assertRaises(requests.HTTPError):
                client._make_request("player_api.php")
        get.assert_called_once()


class GithubUpdateCheckAcceptTests(TestCase):
    @patch("version.__timestamp__", None)
    @patch("version.__version__", "1.2.3")
    @patch("requests.get")
    def test_github_media_type_wins_over_default_json_accept(self, mock_get):
        """dispatcharr_http_headers defaults to application/json; GitHub needs its own type."""
        from core.tasks import check_for_version_update

        response = MagicMock(status_code=200)
        response.json.return_value = {"tag_name": "v1.2.3", "html_url": ""}
        mock_get.return_value = response

        check_for_version_update()

        mock_get.assert_called_once()
        headers = mock_get.call_args.kwargs["headers"]
        self.assertEqual(headers["Accept"], "application/vnd.github.v3+json")
        self.assertEqual(headers["User-Agent"], "Dispatcharr/1.2.3")


class PluginRepoFetchAcceptTests(SimpleTestCase):
    def test_manifest_headers_request_json(self):
        from apps.plugins.api_views import _plugin_manifest_headers

        headers = _plugin_manifest_headers()
        self.assertEqual(headers["Accept"], ACCEPT_JSON)
        self.assertTrue(headers["User-Agent"].startswith("Dispatcharr/"))
        self.assertNotIn("Content-Type", headers)

    def test_download_headers_request_zip(self):
        from apps.plugins.api_views import _plugin_download_headers

        headers = _plugin_download_headers()
        self.assertEqual(headers["Accept"], ACCEPT_ZIP)
        self.assertTrue(headers["User-Agent"].startswith("Dispatcharr/"))
        self.assertNotIn("Content-Type", headers)

    @patch("apps.plugins.api_views.get_with_validated_redirects")
    def test_fetch_manifest_passes_json_accept(self, mock_fetch):
        from apps.plugins.api_views import _fetch_manifest

        response = MagicMock()
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        response.raise_for_status.return_value = None
        response.iter_content.return_value = [b'{"plugins": []}']
        mock_fetch.return_value = response

        data, verified = _fetch_manifest("https://example.com/manifest.json")

        self.assertEqual(data, {"manifest": {"plugins": []}})
        self.assertIsNone(verified)
        headers = mock_fetch.call_args.kwargs["headers"]
        self.assertEqual(headers["Accept"], ACCEPT_JSON)
        self.assertTrue(headers["User-Agent"].startswith("Dispatcharr/"))

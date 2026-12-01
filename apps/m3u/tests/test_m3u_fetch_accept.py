"""M3U URL refreshes send Accept for playlist types we can validate."""
import tempfile
from unittest.mock import MagicMock, patch

from django.test import TestCase

from apps.m3u.models import M3UAccount
from apps.m3u.tasks import M3U_FETCH_ACCEPT, fetch_m3u_lines
from core.models import UserAgent


class M3UFetchAcceptHeaderTests(TestCase):
    def setUp(self):
        # m3u_dir is bound at import, so override_settings(MEDIA_ROOT=...) does
        # not redirect the download. Point it at a temp dir.
        self._m3u_cache_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._m3u_cache_dir.cleanup)
        m3u_dir_patcher = patch("apps.m3u.tasks.m3u_dir", self._m3u_cache_dir.name)
        m3u_dir_patcher.start()
        self.addCleanup(m3u_dir_patcher.stop)

        self.ua = UserAgent.objects.create(
            name="M3U Accept UA",
            user_agent="DispatcharrM3UTest/1.0",
        )
        self.account = M3UAccount.objects.create(
            name="Accept Header Account",
            server_url="http://provider.example/playlist.m3u",
            user_agent=self.ua,
        )

    def _mock_ok_response(self, body=b"#EXTM3U\n#EXTINF:-1,Test\nhttp://example.com/1\n"):
        response = MagicMock()
        response.status_code = 200
        response.headers = {"content-type": "audio/x-mpegurl"}
        response.url = self.account.server_url
        response.iter_content = MagicMock(return_value=[body])
        response.raise_for_status = MagicMock()
        response.text = body.decode("utf-8")
        return response

    @patch("apps.m3u.tasks.send_m3u_update")
    @patch("apps.m3u.tasks.requests.get")
    def test_fetch_sends_playlist_accept_header(self, mock_get, _send):
        mock_get.return_value = self._mock_ok_response()

        source, success = fetch_m3u_lines(self.account)

        self.assertTrue(success)
        self.assertTrue(source.startswith(self._m3u_cache_dir.name))
        kwargs = mock_get.call_args.kwargs
        self.assertEqual(kwargs["headers"]["User-Agent"], "DispatcharrM3UTest/1.0")
        self.assertEqual(kwargs["headers"]["Accept"], M3U_FETCH_ACCEPT)
        self.assertIn("application/vnd.apple.mpegurl", M3U_FETCH_ACCEPT)
        self.assertIn("audio/mpegurl", M3U_FETCH_ACCEPT)
        self.assertIn("audio/x-mpegurl", M3U_FETCH_ACCEPT)
        self.assertIn("*/*;q=0.1", M3U_FETCH_ACCEPT)

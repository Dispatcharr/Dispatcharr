"""M3U download validation: no false error warning, no content sample in it."""
import logging
import tempfile
from unittest.mock import MagicMock, patch

from django.test import TestCase

from apps.m3u.models import M3UAccount
from apps.m3u.tasks import fetch_m3u_lines
from core.models import UserAgent
from dispatcharr.log_redaction import redact_text

FAKE_PASSWORD = "fakepass9"
STREAM_URL = f"http://provider.example:8080/fakeuser9/{FAKE_PASSWORD}/123456"
# A valid playlist whose only error words (stream ids 403 and 404) sit past
# the first 200 characters.
PLAYLIST = (
    "#EXTM3U\n"
    '#EXTINF:-1 tvg-id="" group-title="Trending",01 Some Show\n'
    f"{STREAM_URL}\n"
    + "".join(
        f'#EXTINF:-1 tvg-id="" group-title="News",Channel {n}\n'
        f"http://provider.example:8080/fakeuser9/{FAKE_PASSWORD}/{n}\n"
        for n in range(400, 406)
    )
)


class M3UFetchValidationLoggingTests(TestCase):
    def setUp(self):
        # m3u_dir is bound at import, so point it at a temp dir directly.
        self._m3u_cache_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._m3u_cache_dir.cleanup)
        m3u_dir_patcher = patch("apps.m3u.tasks.m3u_dir", self._m3u_cache_dir.name)
        m3u_dir_patcher.start()
        self.addCleanup(m3u_dir_patcher.stop)

        self.account = M3UAccount.objects.create(
            name="Validation Logging Account",
            server_url="http://provider.example/playlist.m3u",
            user_agent=UserAgent.objects.create(
                name="Validation Logging UA", user_agent="DispatcharrM3UTest/1.0"
            ),
        )

    def _fetch(self, body):
        response = MagicMock()
        response.status_code = 200
        response.headers = {"content-type": "audio/x-mpegurl"}
        response.url = self.account.server_url
        response.iter_content = MagicMock(return_value=[body.encode("utf-8")])
        # The error path releases the DB connection, which a TestCase must keep.
        with patch("apps.m3u.tasks.send_m3u_update"), patch(
            "apps.m3u.tasks._release_task_db_connection"
        ), patch(
            "apps.m3u.tasks.requests.get", return_value=response
        ), self.assertLogs("apps.m3u.tasks", level="DEBUG") as logs:
            result = fetch_m3u_lines(self.account)
        return result, logs.records

    def _assert_password_masked(self, records):
        # The log collector masks each output line with redact_text().
        for record in records:
            for line in record.getMessage().splitlines():
                self.assertNotIn(FAKE_PASSWORD, redact_text(line))

    def _assert_no_warning(self, records):
        self.assertEqual(
            [r.getMessage() for r in records if r.levelno >= logging.WARNING], []
        )

    def _assert_rejected(self, body, matched):
        """The download is refused; return what the warning and the error log."""
        (source, success), records = self._fetch(body)

        self.assertFalse(success)
        self.assertIsNone(source)
        self.account.refresh_from_db()
        self.assertEqual(self.account.status, M3UAccount.Status.ERROR)
        messages = [r.getMessage() for r in records]
        warnings = [m for m in messages if "disguised as HTTP 200" in m]
        if matched is None:
            self.assertEqual(warnings, [])
        else:
            self.assertEqual(len(warnings), 1, messages)
            self.assertIn(f"matched {matched!r}", warnings[0])
        errors = [m for m in messages if "Invalid M3U content received" in m]
        self.assertEqual(len(errors), 1, messages)
        for message in warnings + errors:
            self.assertNotIn("last stream was", message)
        return records

    def test_valid_playlist_with_error_word_logs_no_warning(self):
        self.assertNotIn("404", PLAYLIST[:200])
        self.assertIn("404", PLAYLIST)

        (_, success), records = self._fetch(PLAYLIST)

        self.assertTrue(success)
        self._assert_no_warning(records)
        self._assert_password_masked(records)

    def test_crlf_playlist_preview_is_masked(self):
        (_, success), records = self._fetch(PLAYLIST.replace("\n", "\r\n"))

        self.assertTrue(success)
        self._assert_no_warning(records)
        self._assert_password_masked(records)

    def test_html_error_page_is_rejected_without_a_content_sample(self):
        records = self._assert_rejected(
            f"<html><body>\nExpired, last stream was {STREAM_URL}\n</body></html>\n",
            matched="<html",
        )

        self.assertIn("HTML page instead of M3U", self.account.last_message)
        self._assert_password_masked(records)

    def test_text_error_is_rejected_without_a_content_sample(self):
        # The account error message still quotes the response; only the
        # warning and the "Invalid M3U content" error are checked here.
        self._assert_rejected(
            f"Error: expired, last stream was {STREAM_URL}\nTry again later.\n",
            matched="error",
        )

        self.assertIn("error message instead of M3U", self.account.last_message)

    def test_invalid_content_without_error_word_logs_no_warning(self):
        records = self._assert_rejected(
            f"Too many connections, last stream was {STREAM_URL}\nRetry later.\n",
            matched=None,
        )

        self.assertIn("invalid M3U content", self.account.last_message)
        self._assert_password_masked(records)

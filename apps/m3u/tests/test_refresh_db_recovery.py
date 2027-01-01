from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.m3u.tasks import (
    _db_query_with_retry,
    _get_active_m3u_account,
    _release_task_db_connection,
    refresh_single_m3u_account,
    refresh_profiles_then_vod,
    queue_xc_refresh_continuation,
)


class DbQueryWithRetryTests(SimpleTestCase):
    def test_retries_after_index_error_from_poisoned_connection(self):
        fn = MagicMock(side_effect=[IndexError("list index out of range"), "ok"])

        with patch(
            "apps.m3u.tasks._release_task_db_connection"
        ) as mock_release:
            result = _db_query_with_retry(fn, label="test query")

        self.assertEqual(result, "ok")
        self.assertEqual(fn.call_count, 2)
        mock_release.assert_called_once()

    def test_raises_after_exhausting_retries(self):
        fn = MagicMock(side_effect=IndexError("list index out of range"))

        with patch("apps.m3u.tasks._release_task_db_connection"):
            with self.assertRaises(IndexError):
                _db_query_with_retry(fn, label="test query", max_retries=2)

        self.assertEqual(fn.call_count, 2)


class RefreshTaskDbStartupTests(SimpleTestCase):
    @patch("apps.vod.tasks.refresh_vod_content.delay")
    @patch("apps.m3u.tasks.refresh_account_profiles")
    def test_profiles_finish_before_vod_and_vod_survives_failure(self, profiles, vod):
        order = []
        profiles.side_effect = lambda account_id: order.append("profiles")
        vod.side_effect = lambda account_id: order.append("vod")
        refresh_profiles_then_vod(12, True)
        self.assertEqual(order, ["profiles", "vod"])
        profiles.side_effect = RuntimeError("failure")
        with self.assertRaises(RuntimeError):
            refresh_profiles_then_vod(12, True)
        self.assertEqual(vod.call_count, 2)

    @patch("apps.vod.tasks.refresh_vod_content.delay")
    @patch("apps.m3u.tasks.refresh_profiles_then_vod.delay", side_effect=RuntimeError("broker"))
    def test_continuation_enqueue_failure_still_attempts_vod(self, enqueue, vod):
        queue_xc_refresh_continuation(12, True)
        vod.assert_called_once_with(12)

    @patch("apps.m3u.tasks._ensure_m3u_refresh_terminal_status")
    @patch("apps.m3u.tasks._refresh_single_m3u_account_impl")
    @patch("apps.m3u.tasks.release_owned_task_lock")
    @patch("apps.m3u.tasks.acquire_owned_task_lock", return_value="test-token")
    @patch("apps.m3u.tasks.TaskLockRenewer")
    @patch("apps.m3u.tasks._release_task_db_connection")
    def test_refresh_releases_db_connection_before_impl(
        self,
        mock_release,
        _mock_renewer,
        _mock_acquire,
        _mock_release_lock,
        mock_impl,
        _mock_ensure_terminal,
    ):
        call_order = []

        def track_release():
            call_order.append("release")

        mock_release.side_effect = track_release
        mock_impl.side_effect = lambda *_a, **_k: call_order.append("impl") or "done"

        result = refresh_single_m3u_account(140)

        self.assertEqual(result, "done")
        self.assertEqual(call_order[:2], ["release", "impl"])

    @patch("apps.m3u.tasks.M3UAccount")
    def test_get_active_m3u_account_uses_retry_helper(self, mock_model):
        mock_model.objects.get.return_value = MagicMock(is_active=True)

        with patch("apps.m3u.tasks._db_query_with_retry") as mock_retry:
            mock_retry.side_effect = lambda fn, **_: fn()
            account = _get_active_m3u_account(140)

        mock_retry.assert_called_once()
        self.assertTrue(account.is_active)


class RefreshStartEventTests(SimpleTestCase):
    """The UI must learn immediately that a refresh started (not only at the
    first download/parse progress event), otherwise a prior error status stays
    on screen if later events are slow or lost."""

    class _StopRefresh(Exception):
        pass

    @patch("apps.m3u.tasks.send_m3u_update")
    @patch("apps.m3u.tasks._set_m3u_account_status")
    @patch("apps.m3u.tasks._get_active_m3u_account")
    def test_start_event_sent_after_status_set_to_fetching(
        self, mock_get_account, mock_set_status, mock_send
    ):
        from apps.m3u.models import M3UAccount
        from apps.m3u.tasks import _refresh_single_m3u_account_impl

        account = MagicMock(is_active=True, account_type=M3UAccount.Types.STADNARD)
        account.name = "start-event"
        mock_get_account.side_effect = [account, self._StopRefresh()]

        order = []
        mock_set_status.side_effect = lambda *a, **k: order.append("status")
        mock_send.side_effect = lambda *a, **k: order.append("event")

        with self.assertRaises(self._StopRefresh):
            _refresh_single_m3u_account_impl(7)

        self.assertEqual(order, ["status", "event"])
        mock_set_status.assert_called_once()
        self.assertEqual(mock_set_status.call_args.args[1], M3UAccount.Status.FETCHING)
        mock_send.assert_called_once_with(
            7,
            "downloading",
            0,
            status=M3UAccount.Status.FETCHING,
            message="Refresh in progress...",
        )

from unittest.mock import patch

from celery.exceptions import Retry
from django.test import SimpleTestCase

from apps.vod.tasks import _refresh_vod_content


class VODLiveRefreshLockTests(SimpleTestCase):
    @patch("apps.vod.tasks._import_vod_content", return_value="done")
    @patch("apps.vod.tasks.release_owned_task_lock")
    @patch("apps.vod.tasks.TaskLockRenewer")
    @patch("apps.vod.tasks.acquire_owned_task_lock", return_value="owner")
    def test_import_holds_live_account_lock(
        self, acquire_lock, renewer, release_lock, import_vod
    ):
        def run(account_id):
            release_lock.assert_not_called()
            return "done"

        import_vod.side_effect = run
        self.assertEqual(_refresh_vod_content(7), "done")
        acquire_lock.assert_called_once_with("refresh_single_m3u_account", 7)
        renewer.assert_called_once_with(
            "refresh_single_m3u_account", 7, expected_value="owner"
        )
        renewer.return_value.start.assert_called_once_with()
        import_vod.assert_called_once_with(7)
        renewer.return_value.stop.assert_called_once_with()
        release_lock.assert_called_once_with("refresh_single_m3u_account", 7, "owner")

    @patch("apps.vod.tasks._import_vod_content")
    @patch("apps.vod.tasks.acquire_owned_task_lock", return_value=None)
    def test_running_live_import_is_retried(self, acquire_lock, import_vod):
        with self.assertRaises(Retry):
            _refresh_vod_content(7)
        acquire_lock.assert_called_once_with("refresh_single_m3u_account", 7)
        import_vod.assert_not_called()

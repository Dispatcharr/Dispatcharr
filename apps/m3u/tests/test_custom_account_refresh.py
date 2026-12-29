"""The built-in custom account has no source, so refreshes must skip it."""
from unittest.mock import patch

from django.test import TestCase
from django_celery_beat.models import PeriodicTask

from apps.m3u.models import M3UAccount
from apps.m3u.tasks import _refresh_single_m3u_account_impl


@patch("apps.m3u.tasks._release_task_db_connection")
@patch("apps.m3u.tasks.refresh_m3u_groups", return_value=("No source", None))
class CustomAccountRefreshTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.get_custom_account()
        # Keep the refresh from stopping at the hash key check.
        self.account.custom_properties = {"hash_key": "url"}
        self.account.save(update_fields=["custom_properties"])
        self.schedule = PeriodicTask.objects.filter(
            name=f"m3u_account-refresh-{self.account.id}"
        )
        self.assertTrue(self.schedule.exists())

    def test_builtin_account_is_skipped_and_unscheduled(self, refresh_groups, _release):
        _refresh_single_m3u_account_impl(self.account.id)

        self.account.refresh_from_db()
        refresh_groups.assert_not_called()
        self.assertEqual(self.account.status, M3UAccount.Status.IDLE)
        self.assertFalse(self.schedule.exists())

    def test_unlocked_account_named_custom_is_refreshed(self, refresh_groups, _release):
        M3UAccount.objects.filter(id=self.account.id).update(
            locked=False, server_url="http://example.test/list.m3u"
        )

        _refresh_single_m3u_account_impl(self.account.id)

        refresh_groups.assert_called_once()
        self.assertTrue(self.schedule.exists())

"""The built-in custom account has no source, so it is never refreshed."""
from importlib import import_module
from unittest.mock import patch

from django.apps import apps as django_apps
from django.test import TestCase
from django_celery_beat.models import PeriodicTask

from apps.m3u.models import CUSTOM_M3U_ACCOUNT_NAME, M3UAccount
from apps.m3u.tasks import _refresh_single_m3u_account_impl, refresh_m3u_accounts


def schedule_for(account):
    return PeriodicTask.objects.filter(name=f"m3u_account-refresh-{account.id}")


@patch("apps.m3u.tasks._release_task_db_connection")
@patch("apps.m3u.tasks.refresh_m3u_groups", return_value=("No source", None))
class CustomAccountRefreshTests(TestCase):
    def setUp(self):
        # A flush from an earlier --keepdb run removes the seeded row.
        self.account, _ = M3UAccount.objects.get_or_create(
            name=CUSTOM_M3U_ACCOUNT_NAME, defaults={"locked": True}
        )
        # Keep the refresh from stopping at the hash key check.
        self.account.custom_properties = {"hash_key": "url"}
        self.account.save(update_fields=["custom_properties"])

    def test_builtin_account_is_skipped(self, refresh_groups, _release):
        _refresh_single_m3u_account_impl(self.account.id)

        self.account.refresh_from_db()
        refresh_groups.assert_not_called()
        self.assertEqual(self.account.status, M3UAccount.Status.IDLE)

    def test_unlocked_account_named_custom_is_refreshed(self, refresh_groups, _release):
        M3UAccount.objects.filter(id=self.account.id).update(
            locked=False, server_url="http://example.test/list.m3u"
        )

        _refresh_single_m3u_account_impl(self.account.id)

        refresh_groups.assert_called_once()

    def test_refresh_all_does_not_queue_builtin_account(self, _refresh_groups, _release):
        provider = M3UAccount.objects.create(
            name="Provider", server_url="http://example.test/list.m3u"
        )

        with patch("apps.m3u.tasks.refresh_single_m3u_account.delay") as delay:
            refresh_m3u_accounts()

        queued = [call.args[0] for call in delay.call_args_list]
        self.assertIn(provider.id, queued)
        self.assertNotIn(self.account.id, queued)

    def test_migration_unschedules_and_resets_builtin_account(self, _refresh_groups, _release):
        provider = M3UAccount.objects.create(
            name="Provider",
            server_url="http://example.test/list.m3u",
            refresh_interval=24,
        )
        # A full save schedules the account the way 0006 did.
        self.account.refresh_interval = 24
        self.account.save()
        M3UAccount.objects.filter(id__in=[self.account.id, provider.id]).update(
            status=M3UAccount.Status.ERROR, last_message="No M3U source available"
        )
        self.assertTrue(schedule_for(self.account).exists())

        migration = import_module(
            "apps.m3u.migrations.0020_remove_custom_account_refresh_task"
        )
        migration.remove_custom_account_refresh_task(django_apps, None)

        self.account.refresh_from_db()
        self.assertFalse(schedule_for(self.account).exists())
        self.assertIsNone(self.account.refresh_task_id)
        self.assertEqual(self.account.refresh_interval, 0)
        self.assertEqual(self.account.status, M3UAccount.Status.IDLE)
        self.assertIsNone(self.account.last_message)

        provider.refresh_from_db()
        self.assertTrue(schedule_for(provider).exists())
        self.assertEqual(provider.refresh_interval, 24)
        self.assertEqual(provider.status, M3UAccount.Status.ERROR)

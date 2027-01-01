from types import SimpleNamespace
from unittest.mock import patch

from celery.exceptions import Retry

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from django_celery_beat.models import PeriodicTask
from rest_framework import status

from apps.m3u.api_views import RefreshSingleM3UAPIView
from apps.m3u.models import M3UAccount
from apps.m3u.utils import merge_refresh_message, record_refresh_metrics
from apps.m3u.serializers import M3UAccountSerializer
from apps.m3u.tasks import refresh_single_m3u_account, should_refresh_vod_after_live


class SeparateVODScheduleTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name="scheduled-xc",
            account_type=M3UAccount.Types.XC,
            server_url="https://provider.example",
            username="user",
            password="password",
            custom_properties={"enable_vod": True},
        )

    def update_account(self, **values):
        serializer = M3UAccountSerializer(self.account, data=values, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        self.account.refresh_from_db()

    def test_existing_accounts_keep_vod_after_live_by_default(self):
        self.assertTrue(self.account.vod_refresh_after_live)
        self.assertFalse(self.account.vod_refresh_task.enabled)

    def test_separate_vod_cron_does_not_change_live_schedule(self):
        live_task_id = self.account.refresh_task_id
        self.update_account(
            vod_refresh_after_live=False,
            vod_cron_expression="0 2 * * *",
        )

        self.assertEqual(self.account.refresh_task_id, live_task_id)
        self.assertTrue(self.account.vod_refresh_task.enabled)
        self.assertEqual(
            self.account.vod_refresh_task.task, "apps.vod.tasks.refresh_vod_content"
        )
        self.assertEqual(str(self.account.vod_refresh_task.crontab.hour), "2")
        self.assertEqual(
            M3UAccountSerializer(self.account).data["vod_cron_expression"],
            "0 2 * * *",
        )

    def test_separate_interval_can_be_disabled_for_manual_only_vod(self):
        self.update_account(vod_refresh_after_live=False, vod_refresh_interval=24)
        self.assertTrue(self.account.vod_refresh_task.enabled)

        self.update_account(vod_refresh_interval=0)
        self.assertFalse(self.account.vod_refresh_task.enabled)
        self.assertFalse(self.account.vod_refresh_after_live)

    def test_disabling_vod_or_account_disables_vod_schedule(self):
        self.update_account(vod_refresh_after_live=False, vod_refresh_interval=24)
        self.update_account(enable_vod=False)
        self.assertFalse(self.account.vod_refresh_task.enabled)

        self.update_account(enable_vod=True, is_active=False)
        self.assertFalse(self.account.vod_refresh_task.enabled)

    def test_deleting_account_removes_both_periodic_tasks(self):
        account_id = self.account.id
        self.account.delete()
        self.assertFalse(
            PeriodicTask.objects.filter(name=f"m3u_account-refresh-{account_id}").exists()
        )
        self.assertFalse(
            PeriodicTask.objects.filter(name=f"m3u_account-vod-refresh-{account_id}").exists()
        )

    def test_live_and_vod_refresh_summaries_preserve_each_other_and_settings(self):
        completed_at = timezone.now()
        record_refresh_metrics(
            self.account.id, "live",
            {"provider_total": 120, "selected_total": 80},
            61.4, completed_at,
            auto_sync={"status": "ok", "channels_failed": 2},
        )
        record_refresh_metrics(
            self.account.id, "vod",
            {
                "movies": {"provider_total": 30, "selected_total": 20},
                "series": {"provider_total": 10, "selected_total": 9},
            },
            4.2, completed_at,
        )

        self.account.refresh_from_db()
        custom = self.account.custom_properties
        self.assertTrue(custom["enable_vod"])
        self.assertEqual(custom["live_catalog_counts"]["selected_total"], 80)
        self.assertEqual(custom["vod_catalog_counts"]["movies"]["selected_total"], 20)
        self.assertEqual(custom["refresh_timings"]["live_seconds"], 61.4)
        self.assertEqual(custom["refresh_timings"]["vod_seconds"], 4.2)
        self.assertEqual(custom["refresh_timings"]["vod_completed_at"], completed_at.isoformat())
        self.assertEqual(custom["live_auto_sync_result"]["channels_failed"], 2)

    def test_next_successful_live_refresh_clears_previous_auto_sync_error(self):
        completed_at = timezone.now()
        record_refresh_metrics(
            self.account.id, "live", {}, 1, completed_at,
            auto_sync={"status": "error", "error": "Channel update failed"},
        )
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.custom_properties["live_auto_sync_result"]["error"],
            "Channel update failed",
        )

        record_refresh_metrics(
            self.account.id, "live", {}, 2, completed_at,
            auto_sync={"status": "ok", "channels_failed": 0},
        )
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.custom_properties["live_auto_sync_result"],
            {"status": "ok", "channels_failed": 0, "error": ""},
        )


class RefreshMessageTests(SimpleTestCase):
    live = "Live TV refresh completed in 7.3 seconds."
    vod = "VOD refresh completed in 72.0 seconds"

    def test_each_refresh_replaces_only_its_own_line(self):
        both = f"{self.live}\n{self.vod}"
        self.assertEqual(merge_refresh_message(self.live, self.vod), both)
        self.assertEqual(merge_refresh_message(self.vod, self.live), both)
        new_live = "Live TV refresh completed in 5.0 seconds."
        self.assertEqual(merge_refresh_message(both, new_live), f"{new_live}\n{self.vod}")
        failed = "VOD refresh failed: Timeout"
        self.assertEqual(merge_refresh_message(both, failed), f"{self.live}\n{failed}")

    def test_first_and_multiline_messages_stay_on_one_line(self):
        self.assertEqual(merge_refresh_message(None, self.vod), self.vod)
        self.assertEqual(
            merge_refresh_message("", "VOD refresh failed: a\nb"), "VOD refresh failed: a b"
        )


class VODAfterLiveDecisionTests(SimpleTestCase):
    def test_default_uses_account_setting(self):
        self.assertFalse(
            should_refresh_vod_after_live(SimpleNamespace(vod_refresh_after_live=False))
        )

    def test_manual_live_only_override_wins(self):
        self.assertFalse(
            should_refresh_vod_after_live(
                SimpleNamespace(vod_refresh_after_live=True), include_vod=False
            )
        )

    def test_explicit_combined_override_wins(self):
        self.assertTrue(
            should_refresh_vod_after_live(
                SimpleNamespace(vod_refresh_after_live=False), include_vod=True
            )
        )


class SafeModeVODScheduleTests(SimpleTestCase):
    def test_scheduled_vod_refresh_is_an_automatic_refresh(self):
        from dispatcharr.safe_mode_scheduler import SafeModeScheduler

        entries = {
            "live": SimpleNamespace(task="apps.m3u.tasks.refresh_single_m3u_account"),
            "vod": SimpleNamespace(task="apps.vod.tasks.refresh_vod_content"),
            "scan": SimpleNamespace(task="core.tasks.scan_and_process_files"),
        }
        with patch(
            "django_celery_beat.schedulers.DatabaseScheduler.all_as_schedule",
            return_value=entries,
        ):
            scheduler = object.__new__(SafeModeScheduler)
            self.assertEqual(set(scheduler.all_as_schedule()), {"scan"})

    def test_queued_scheduled_vod_refresh_is_skipped_in_safe_mode(self):
        from apps.vod.tasks import refresh_vod_content

        with patch.dict("os.environ", {"DISPATCHARR_SAFE_MODE": "true"}):
            result = refresh_vod_content.apply(
                args=(7,), headers={"periodic_task_name": "m3u_account-vod-refresh-7"}
            ).get()
        self.assertEqual(result, "Scheduled VOD refresh skipped in safe mode.")


class ManualLiveRefreshEndpointTests(SimpleTestCase):
    @patch("apps.m3u.api_views.refresh_single_m3u_account.delay")
    def test_initial_combined_refresh_queues_vod_even_with_separate_schedule(self, delay):
        request = SimpleNamespace(query_params={"include_vod": "true"})
        response = RefreshSingleM3UAPIView().post(request, account_id=7)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        delay.assert_called_once_with(7, include_vod=True)

    @patch("apps.m3u.api_views.refresh_single_m3u_account.delay")
    def test_live_only_request_does_not_queue_vod(self, delay):
        request = SimpleNamespace(query_params={"include_vod": "false"})
        response = RefreshSingleM3UAPIView().post(request, account_id=7)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        delay.assert_called_once_with(7, include_vod=False)

    @patch("apps.m3u.api_views.refresh_single_m3u_account.delay")
    def test_legacy_request_preserves_account_setting(self, delay):
        request = SimpleNamespace(query_params={})
        response = RefreshSingleM3UAPIView().post(request, account_id=7)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        delay.assert_called_once_with(7)

    @patch("apps.m3u.api_views.refresh_single_m3u_account.delay")
    def test_invalid_override_is_rejected(self, delay):
        request = SimpleNamespace(query_params={"include_vod": "not-a-boolean"})
        response = RefreshSingleM3UAPIView().post(request, account_id=7)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        delay.assert_not_called()


class LiveRefreshLockTests(SimpleTestCase):
    @patch("apps.m3u.tasks._refresh_single_m3u_account_impl")
    @patch("apps.m3u.tasks.is_task_lock_held", return_value=True)
    @patch("apps.m3u.tasks.acquire_owned_task_lock", return_value=None)
    def test_live_refresh_waits_for_running_vod_import(self, acquire, held, refresh):
        with self.assertRaises(Retry):
            refresh_single_m3u_account(7)
        acquire.assert_called_once_with("refresh_single_m3u_account", 7)
        held.assert_called_once_with("refresh_vod_content", 7)
        refresh.assert_not_called()

    @patch("apps.m3u.tasks._refresh_single_m3u_account_impl")
    @patch("apps.m3u.tasks.is_task_lock_held", return_value=False)
    @patch("apps.m3u.tasks.acquire_owned_task_lock", return_value=None)
    def test_duplicate_live_refresh_is_still_dropped(self, acquire, held, refresh):
        self.assertIn("already running", refresh_single_m3u_account(7))
        refresh.assert_not_called()

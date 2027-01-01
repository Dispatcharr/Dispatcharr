"""
Regression test for empty VOD category API responses wiping group selections.

When a provider transiently returns no movie/series categories, batch_create_categories
used to treat every existing relation as orphaned and delete them. On the next
successful refresh, groups were recreated disabled when auto_enable_new_groups_vod
is false.
"""
import os
import unittest
import uuid
from unittest.mock import MagicMock, patch

import redis
from django.test import SimpleTestCase, TransactionTestCase

from apps.m3u.models import M3UAccount
from apps.vod.models import M3UVODCategoryRelation, VODCategory
from apps.vod.tasks import refresh_categories, refresh_vod_content
from core.utils import acquire_owned_task_lock, release_owned_task_lock, renew_owned_task_lock

USER_AGENT_PATCH = patch(
    "apps.m3u.models.M3UAccount.get_user_agent_string",
    return_value="Test/1.0",
)


class EmptyVODCategoriesGuardTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        for name, kwargs in (
            ("TaskLockRenewer", {}),
            ("release_owned_task_lock", {}),
            ("acquire_owned_task_lock", {"return_value": "test-token"}),
        ):
            mock = patch(f"apps.vod.tasks.{name}", **kwargs)
            mock.start()
            self.addCleanup(mock.stop)

    def _setup_xc_account_with_movie_category(self):
        account = M3UAccount.objects.create(
            name="Test XC Provider",
            server_url="http://example.com",
            username="user",
            password="pass",
            account_type=M3UAccount.Types.XC,
            is_active=True,
            custom_properties={"enable_vod": True},
        )
        category = VODCategory.objects.create(
            name="NETFLIX MOVIES",
            category_type="movie",
        )
        relation = M3UVODCategoryRelation.objects.create(
            category=category,
            m3u_account=account,
            enabled=True,
        )
        return account, category, relation

    @patch("apps.m3u.tasks.send_m3u_update")
    @patch("apps.vod.tasks.cleanup_orphaned_vod_content")
    @patch("apps.vod.tasks.XtreamCodesClient")
    def test_queued_refresh_rechecks_disabled_vod_without_changing_data(
        self, client, cleanup, notify,
    ):
        account, _category, relation = self._setup_xc_account_with_movie_category()
        M3UAccount.objects.filter(pk=account.pk).update(
            custom_properties={"enable_vod": False}
        )

        result = refresh_vod_content(account.id)

        self.assertEqual(result, "VOD refresh skipped: VOD scanning is disabled")
        client.assert_not_called()
        cleanup.assert_not_called()
        notify.assert_not_called()
        self.assertTrue(
            M3UVODCategoryRelation.objects.filter(pk=relation.pk, enabled=True).exists()
        )
        account.refresh_from_db()
        self.assertEqual(account.custom_properties, {"enable_vod": False})

    def test_empty_movie_categories_with_existing_relations_aborts(self):
        account, _category, _relation = self._setup_xc_account_with_movie_category()
        client = MagicMock()
        client.get_vod_categories.return_value = []

        result = refresh_categories(account.id, client=client)

        self.assertIsNone(result)
        client.get_series_categories.assert_not_called()

    def test_empty_movie_categories_without_existing_relations_allowed(self):
        account = M3UAccount.objects.create(
            name="New XC Provider",
            server_url="http://example.com",
            username="user",
            password="pass",
            account_type=M3UAccount.Types.XC,
            is_active=True,
        )
        client = MagicMock()
        client.get_vod_categories.return_value = []
        client.get_series_categories.return_value = []

        movies, series = refresh_categories(account.id, client=client)

        self.assertEqual(movies, {})
        self.assertEqual(series, {})

    @patch("apps.m3u.tasks.send_m3u_update")
    @patch("apps.vod.tasks.cleanup_orphaned_vod_content")
    @patch("apps.vod.tasks.refresh_series")
    @patch("apps.vod.tasks.refresh_movies")
    @USER_AGENT_PATCH
    def test_refresh_vod_content_aborts_before_cleanup(
        self,
        _mock_user_agent,
        mock_refresh_movies,
        mock_refresh_series,
        mock_cleanup,
        _mock_ws,
    ):
        account, _category, relation = self._setup_xc_account_with_movie_category()
        mock_client = MagicMock()
        mock_client.get_vod_categories.return_value = []

        with patch("apps.vod.tasks.XtreamCodesClient") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value = mock_client
            result = refresh_vod_content(account.id)

        self.assertIn("aborting VOD refresh to preserve existing category selections", result)
        account.refresh_from_db()
        self.assertEqual(account.last_message, result)
        mock_refresh_movies.assert_not_called()
        mock_refresh_series.assert_not_called()
        mock_cleanup.assert_not_called()
        self.assertTrue(
            M3UVODCategoryRelation.objects.filter(pk=relation.pk, enabled=True).exists()
        )


    @patch("apps.m3u.tasks.send_m3u_update")
    @USER_AGENT_PATCH
    def test_failed_refresh_is_stored_next_to_the_live_result(self, _mock_user_agent, _mock_ws):
        account, _category, _relation = self._setup_xc_account_with_movie_category()
        M3UAccount.objects.filter(pk=account.pk).update(last_message="Live TV refresh completed.")

        with patch("apps.vod.tasks.XtreamCodesClient", side_effect=RuntimeError("Timed out")):
            refresh_vod_content(account.id)

        account.refresh_from_db()
        self.assertEqual(
            account.last_message, "Live TV refresh completed.\nVOD refresh failed: Timed out"
        )

    @patch("apps.vod.tasks.batch_create_categories")
    @patch("apps.m3u.tasks.send_m3u_update")
    @patch("apps.vod.tasks.cleanup_orphaned_vod_content", return_value="ok")
    @patch("apps.vod.tasks.refresh_series")
    @patch("apps.vod.tasks.refresh_movies")
    @USER_AGENT_PATCH
    def test_non_empty_categories_proceed_normally(
        self, _mock_user_agent, mock_refresh_movies, mock_refresh_series,
        mock_cleanup, mock_ws, mock_batch_create,
    ):
        account, category, relation = self._setup_xc_account_with_movie_category()
        mock_refresh_movies.return_value = 1
        mock_refresh_series.return_value = 0
        mock_client = MagicMock()
        mock_client.get_vod_categories.return_value = [
            {"category_id": "1", "category_name": "NETFLIX MOVIES"},
        ]
        mock_client.get_series_categories.return_value = []
        mock_batch_create.side_effect = [{category.name: category}, {}]
        M3UAccount.objects.filter(pk=account.pk).update(last_message="Live TV refresh completed.")

        with patch("apps.vod.tasks.XtreamCodesClient") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value = mock_client
            result = refresh_vod_content(account.id)

        self.assertIn("completed", result)
        mock_refresh_movies.assert_called_once()
        mock_refresh_series.assert_called_once()
        mock_cleanup.assert_called_once()
        account.refresh_from_db()
        self.assertEqual(account.custom_properties["vod_catalog_counts"]["movies"]["provider_total"], 1)
        self.assertIn("vod_seconds", account.custom_properties["refresh_timings"])
        self.assertRegex(
            account.last_message,
            r"^Live TV refresh completed\.\nVOD refresh completed in [\d.]+ seconds$",
        )
        self.assertEqual(mock_ws.call_args.kwargs["message"], account.last_message)
        self.assertTrue(
            M3UVODCategoryRelation.objects.filter(pk=relation.pk, enabled=True).exists()
        )


class VODRefreshLockTests(SimpleTestCase):
    @patch("apps.vod.tasks._refresh_vod_content")
    @patch("apps.vod.tasks.TaskLockRenewer")
    @patch("apps.vod.tasks.release_owned_task_lock")
    @patch("apps.vod.tasks.acquire_owned_task_lock", return_value=None)
    def test_duplicate_is_skipped(self, acquire, release, renewer, refresh):
        self.assertIn("already running", refresh_vod_content(1))
        acquire.assert_called_once_with("refresh_vod_content", 1)
        release.assert_not_called()
        renewer.assert_not_called()
        refresh.assert_not_called()

    @patch("apps.vod.tasks._refresh_vod_content", return_value="done")
    @patch("apps.vod.tasks.TaskLockRenewer")
    @patch("apps.vod.tasks.release_owned_task_lock")
    @patch("apps.vod.tasks.acquire_owned_task_lock", return_value="owner")
    def test_lock_covers_full_refresh(self, acquire, release, renewer, refresh):
        def run(account_id):
            release.assert_not_called()
            return "done"

        refresh.side_effect = run
        self.assertEqual(refresh_vod_content(2), "done")
        renewer.assert_called_once_with("refresh_vod_content", 2, expected_value="owner")
        renewer.return_value.start.assert_called_once()
        renewer.return_value.stop.assert_called_once()
        release.assert_called_once_with("refresh_vod_content", 2, "owner")

    @patch("apps.vod.tasks._refresh_vod_content")
    @patch("apps.vod.tasks.TaskLockRenewer")
    @patch("apps.vod.tasks.release_owned_task_lock")
    @patch("apps.vod.tasks.acquire_owned_task_lock", return_value="owner")
    def test_start_failure_releases_lock(self, acquire, release, renewer, refresh):
        renewer.return_value.start.side_effect = RuntimeError("start failed")
        with self.assertRaises(RuntimeError):
            refresh_vod_content(3)
        refresh.assert_not_called()
        renewer.return_value.stop.assert_called_once()
        release.assert_called_once_with("refresh_vod_content", 3, "owner")

    @patch("apps.vod.tasks._refresh_vod_content")
    @patch("apps.vod.tasks.acquire_owned_task_lock", side_effect=RuntimeError("redis unavailable"))
    def test_redis_failure_does_not_refresh(self, acquire, refresh):
        with self.assertRaises(RuntimeError):
            refresh_vod_content(4)
        refresh.assert_not_called()

    @patch("apps.vod.tasks.TaskLockRenewer")
    @patch("apps.vod.tasks._refresh_vod_content")
    def test_duplicate_and_other_account(self, refresh, renewer):
        held = {}

        def acquire(name, account_id):
            if account_id in held:
                return None
            held[account_id] = str(account_id)
            return held[account_id]

        def release(name, account_id, token):
            self.assertEqual(held.pop(account_id), token)

        def run(account_id):
            if account_id == 1:
                self.assertIn("already running", refresh_vod_content(1))
                self.assertEqual(refresh_vod_content(2), "complete")
            return "complete"

        refresh.side_effect = run
        with patch("apps.vod.tasks.acquire_owned_task_lock", side_effect=acquire), \
             patch("apps.vod.tasks.release_owned_task_lock", side_effect=release):
            self.assertEqual(refresh_vod_content(1), "complete")
        self.assertEqual(held, {})
        self.assertEqual(refresh.call_count, 2)


@unittest.skipUnless(os.environ.get("TEST_REDIS_URL"), "TEST_REDIS_URL not configured")
class OwnedTaskLockRedisTests(SimpleTestCase):
    def test_expired_owner_cannot_renew_or_release_successor(self):
        client = redis.Redis.from_url(os.environ["TEST_REDIS_URL"])
        account_id = uuid.uuid4().hex
        key = f"task_lock_test_owned_{account_id}"
        with patch("core.utils.RedisClient.get_client", return_value=client):
            try:
                old = acquire_owned_task_lock("test_owned", account_id)
                self.assertTrue(renew_owned_task_lock("test_owned", account_id, old))
                client.delete(key)
                successor = acquire_owned_task_lock("test_owned", account_id)
                self.assertNotEqual(old, successor)
                self.assertFalse(renew_owned_task_lock("test_owned", account_id, old))
                self.assertFalse(release_owned_task_lock("test_owned", account_id, old))
                self.assertEqual(client.get(key).decode(), successor)
                self.assertTrue(release_owned_task_lock("test_owned", account_id, successor))
            finally:
                client.delete(key)
                client.close()

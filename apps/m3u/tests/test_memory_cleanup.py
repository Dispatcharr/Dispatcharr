"""
Tests for memory cleanup behavior in M3U refresh tasks.

Verifies that database connections are properly closed, task locks are
released on all exit paths, and garbage collection runs where expected.

"""
from unittest.mock import patch, MagicMock

from django.test import SimpleTestCase

from apps.m3u.models import M3UAccount


class ProcessM3UBatchCleanupTests(SimpleTestCase):
    """Verify process_m3u_batch_direct cleans up after processing."""

    @patch("apps.m3u.tasks.Stream")
    @patch("apps.m3u.tasks.M3UAccount")
    def test_connections_closed_after_batch(self, mock_account_cls, mock_stream_cls):
        """Database connections must be closed after batch processing (thread safety)."""
        from apps.m3u.tasks import process_m3u_batch_direct

        mock_account = MagicMock()
        mock_account.filters.order_by.return_value = []
        mock_account_cls.objects.get.return_value = mock_account
        mock_stream_cls.objects.filter.return_value.select_related.return_value.only.return_value = (
            []
        )
        mock_stream_cls.generate_hash_key = MagicMock(return_value="hash123")

        with patch("django.db.connections") as mock_connections, patch(
            "apps.m3u.tasks.transaction"
        ):
            process_m3u_batch_direct(1, [], {}, ["name", "url"], compiled_filters=[])
            mock_connections.close_all.assert_called()

    @patch("apps.m3u.tasks.Stream")
    @patch("apps.m3u.tasks.M3UAccount")
    def test_batch_calls_gc_collect(self, mock_account_cls, mock_stream_cls):
        """gc.collect() must run after each batch so XC refresh threads release promptly."""
        from apps.m3u.tasks import process_m3u_batch_direct

        mock_account = MagicMock()
        mock_account.filters.order_by.return_value = []
        mock_account_cls.objects.get.return_value = mock_account
        mock_stream_cls.objects.filter.return_value.select_related.return_value.only.return_value = (
            []
        )
        mock_stream_cls.generate_hash_key = MagicMock(return_value="hash123")

        with patch("gc.collect") as mock_gc, patch("django.db.connections"), patch(
            "apps.m3u.tasks.transaction"
        ):
            process_m3u_batch_direct(1, [], {}, ["name", "url"], compiled_filters=[])
            mock_gc.assert_called()

    @patch("apps.m3u.tasks.Stream")
    @patch("apps.m3u.tasks.M3UAccount")
    def test_precompiled_empty_filters_skip_db_lookup(
        self, mock_account_cls, mock_stream_cls,
    ):
        """When filters are precompiled as empty, batch workers must not query filters."""
        from apps.m3u.tasks import process_m3u_batch_direct

        mock_account = MagicMock()
        mock_account_cls.objects.get.return_value = mock_account
        mock_stream_cls.objects.filter.return_value.select_related.return_value.only.return_value = (
            []
        )
        mock_stream_cls.generate_hash_key = MagicMock(return_value="hash123")

        with patch("django.db.connections"), patch("apps.m3u.tasks.transaction"):
            process_m3u_batch_direct(1, [], {}, ["name", "url"], compiled_filters=[])

        mock_account.filters.order_by.assert_not_called()


class LockReleaseTests(SimpleTestCase):
    """Verify task lock is released on all exit paths."""

    @patch("apps.m3u.tasks.delete_m3u_refresh_task_by_id", return_value=False)
    @patch("apps.m3u.tasks._ensure_m3u_refresh_terminal_status")
    @patch("apps.m3u.tasks._release_task_db_connection")
    @patch("apps.m3u.tasks._get_active_m3u_account", side_effect=M3UAccount.DoesNotExist)
    @patch("apps.m3u.tasks.TaskLockRenewer")
    @patch("apps.m3u.tasks.release_owned_task_lock")
    @patch("apps.m3u.tasks.acquire_owned_task_lock", return_value="token")
    def test_lock_released_on_account_not_found(
        self, mock_acquire, mock_release, mock_renewer, mock_get,
        mock_db_release, mock_terminal, mock_delete,
    ):
        """The owned lock is released when the account does not exist."""
        from apps.m3u.tasks import refresh_single_m3u_account

        refresh_single_m3u_account(99999)

        mock_get.assert_called_once_with(99999)
        mock_delete.assert_called_once_with(99999)
        mock_renewer.return_value.stop.assert_called_once()
        mock_release.assert_called_once_with("refresh_single_m3u_account", 99999, "token")

    def test_lock_released_on_exception(self):
        """The owned lock is released when refresh raises an exception."""
        from apps.m3u.tasks import refresh_single_m3u_account

        with patch("apps.m3u.tasks.acquire_owned_task_lock", return_value="token"), \
             patch("apps.m3u.tasks.release_owned_task_lock") as mock_release, \
             patch("apps.m3u.tasks.TaskLockRenewer") as mock_renewer, \
             patch("apps.m3u.tasks._release_task_db_connection"), \
             patch("apps.m3u.tasks._ensure_m3u_refresh_terminal_status"), \
             patch("apps.m3u.tasks._set_m3u_account_status") as mock_status, \
             patch("apps.m3u.tasks.M3UAccount.objects.filter"), \
             patch("apps.m3u.tasks._refresh_single_m3u_account_impl", side_effect=RuntimeError("test")) as mock_impl:
            refresh_single_m3u_account(1)

        mock_impl.assert_called_once()
        mock_status.assert_called_once()
        mock_renewer.return_value.stop.assert_called_once()
        mock_release.assert_called_once_with("refresh_single_m3u_account", 1, "token")


class XCCategoryCleanupTests(SimpleTestCase):
    """Regression guard: process_xc_category_direct must continue to clean up."""

    @patch("apps.m3u.tasks.XCClient")
    @patch("apps.m3u.tasks.M3UAccount")
    def test_xc_category_calls_gc_collect(self, mock_account_cls, mock_xc_client):
        """gc.collect() must be called after XC category processing."""
        from apps.m3u.tasks import process_xc_category_direct

        mock_account = MagicMock()
        mock_account_cls.objects.get.return_value = mock_account

        with patch("gc.collect") as mock_gc, patch("django.db.connections"):
            process_xc_category_direct(1, {}, {}, ["name", "url"])
            mock_gc.assert_called()

"""Regression tests for overlapping VOD refreshes of the same account."""
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.vod import tasks
from apps.vod.tasks import refresh_vod_content


class FakeRedis:
    """In-memory stand-in for the Redis calls made by core.utils task locks."""

    def __init__(self):
        self.store = {}

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def get(self, key):
        return self.store.get(key)

    def exists(self, key):
        return int(key in self.store)

    def expire(self, key, ttl):
        return key in self.store

    def delete(self, key):
        return int(self.store.pop(key, None) is not None)


LOCK_KEY_1 = "task_lock_refresh_vod_content_1"


class RefreshVODContentLockTests(SimpleTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        patcher = patch("core.utils.RedisClient.get_client", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("apps.vod.tasks._refresh_vod_content_impl")
    def test_request_during_running_refresh_is_skipped(self, mock_impl):
        nested_results = []
        held_after_skip = []

        def run_refresh(account_id):
            # A second request arrives while the first refresh is running.
            nested_results.append(refresh_vod_content(account_id))
            held_after_skip.append(LOCK_KEY_1 in self.redis.store)
            return "first refresh done"

        mock_impl.side_effect = run_refresh

        result = refresh_vod_content(1)

        self.assertEqual(result, "first refresh done")
        self.assertEqual(mock_impl.call_count, 1)
        self.assertEqual(nested_results, ["VOD refresh already running for account_id=1."])
        # The skipped request must leave the running refresh's lock in place.
        self.assertEqual(held_after_skip, [True])
        self.assertNotIn(LOCK_KEY_1, self.redis.store)

    @patch("apps.vod.tasks._refresh_vod_content_impl")
    def test_lock_is_held_during_refresh_and_released_after(self, mock_impl):
        held = []
        mock_impl.side_effect = lambda account_id: held.append(LOCK_KEY_1 in self.redis.store) or "done"

        self.assertEqual(refresh_vod_content(1), "done")

        self.assertEqual(held, [True])
        self.assertNotIn(LOCK_KEY_1, self.redis.store)

    @patch("apps.vod.tasks._refresh_vod_content_impl", side_effect=RuntimeError("boom"))
    def test_lock_is_released_when_refresh_raises(self, _mock_impl):
        with self.assertRaises(RuntimeError):
            refresh_vod_content(1)

        self.assertNotIn(LOCK_KEY_1, self.redis.store)
        with patch("apps.vod.tasks._refresh_vod_content_impl", return_value="done") as mock_impl:
            self.assertEqual(refresh_vod_content(1), "done")
            mock_impl.assert_called_once_with(1)

    @patch("apps.vod.tasks._refresh_vod_content_impl")
    def test_other_accounts_are_not_blocked(self, mock_impl):
        nested_results = []

        def run_refresh(account_id):
            if account_id == 1:
                nested_results.append(refresh_vod_content(2))
            return f"done {account_id}"

        mock_impl.side_effect = run_refresh

        self.assertEqual(refresh_vod_content(1), "done 1")
        self.assertEqual(nested_results, ["done 2"])

    @patch("apps.vod.tasks._refresh_vod_content_impl", return_value="done")
    def test_lock_renewer_runs_for_the_refresh(self, _mock_impl):
        with patch.object(tasks, "TaskLockRenewer") as mock_renewer_cls:
            refresh_vod_content(1)

        mock_renewer_cls.assert_called_once_with("refresh_vod_content", 1)
        mock_renewer_cls.return_value.start.assert_called_once()
        mock_renewer_cls.return_value.stop.assert_called_once()

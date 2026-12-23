"""
Regression test for an empty VOD content list wiping the catalogue (#968).

Bug: when an XC provider returns a valid but empty list for ``get_vod_streams``
or ``get_series`` (a transient provider failure), no relation of that type gets
its ``last_seen`` stamped during the scan. ``cleanup_orphaned_vod_content`` runs
with ``stale_days=0`` and deletes every relation of that type, then every movie
or series as an orphan. The next good refresh recreates them with new ids.

Fix: when a scan sees zero items of a type the account already has relations
for, cleanup of that type is skipped. The other type, and a type the account
never had, are cleaned up as before.
"""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TransactionTestCase
from django.utils import timezone

from apps.m3u.models import M3UAccount
from apps.vod.models import (
    M3UMovieRelation,
    M3USeriesRelation,
    M3UVODCategoryRelation,
    Movie,
    Series,
    VODCategory,
)
from apps.vod.tasks import cleanup_orphaned_vod_content, refresh_vod_content

USER_AGENT_PATCH = patch(
    "apps.m3u.models.M3UAccount.get_user_agent_string",
    return_value="Test/1.0",
)


class EmptyVODContentCleanupGuardTests(TransactionTestCase):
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

        self.account = M3UAccount.objects.create(
            name="Test XC Provider",
            server_url="http://example.com",
            username="user",
            password="pass",
            account_type=M3UAccount.Types.XC,
            is_active=True,
            custom_properties={"enable_vod": True},
        )
        self.movie_category = VODCategory.objects.create(name="Movies A", category_type="movie")
        self.series_category = VODCategory.objects.create(name="Series A", category_type="series")
        for category in (self.movie_category, self.series_category):
            M3UVODCategoryRelation.objects.create(
                category=category, m3u_account=self.account, enabled=True,
            )

    def _stale_movie(self, name="Movie 1", stream_id="101"):
        movie = Movie.objects.create(name=name)
        relation = M3UMovieRelation.objects.create(
            m3u_account=self.account,
            movie=movie,
            category=self.movie_category,
            stream_id=stream_id,
            last_seen=timezone.now() - timedelta(days=1),
        )
        return movie, relation

    def _stale_series(self, name="Series 1", external_id="201"):
        series = Series.objects.create(name=name)
        relation = M3USeriesRelation.objects.create(
            m3u_account=self.account,
            series=series,
            category=self.series_category,
            external_series_id=external_id,
            last_seen=timezone.now() - timedelta(days=1),
        )
        return series, relation

    def _run_refresh(self, movies, series):
        """Run the real refresh with a mocked XC client returning these lists."""
        client = MagicMock()
        client.get_vod_categories.return_value = [
            {"category_id": "1", "category_name": self.movie_category.name},
        ]
        client.get_series_categories.return_value = [
            {"category_id": "2", "category_name": self.series_category.name},
        ]
        client.get_vod_streams.return_value = movies
        client.get_series.return_value = series
        with patch("apps.vod.tasks.XtreamCodesClient") as client_cls, \
                patch("apps.m3u.tasks.send_m3u_update") as ws, \
                USER_AGENT_PATCH:
            client_cls.return_value.__enter__.return_value = client
            result = refresh_vod_content(self.account.id)
        return result, ws

    # --- cleanup_orphaned_vod_content ---------------------------------------

    def test_cleanup_can_keep_movies_and_still_clean_series(self):
        movie, movie_rel = self._stale_movie()
        series, series_rel = self._stale_series()

        cleanup_orphaned_vod_content(
            account_id=self.account.id,
            scan_start_time=timezone.now(),
            include_movies=False,
        )

        self.assertTrue(M3UMovieRelation.objects.filter(pk=movie_rel.pk).exists())
        self.assertTrue(Movie.objects.filter(pk=movie.pk).exists())
        self.assertFalse(M3USeriesRelation.objects.filter(pk=series_rel.pk).exists())
        self.assertFalse(Series.objects.filter(pk=series.pk).exists())

    def test_cleanup_defaults_unchanged(self):
        movie, movie_rel = self._stale_movie()
        series, series_rel = self._stale_series()

        cleanup_orphaned_vod_content(account_id=self.account.id, scan_start_time=timezone.now())

        self.assertFalse(Movie.objects.filter(pk=movie.pk).exists())
        self.assertFalse(Series.objects.filter(pk=series.pk).exists())

    # --- refresh_vod_content ------------------------------------------------

    def test_empty_movie_list_keeps_existing_movies(self):
        movie, movie_rel = self._stale_movie()
        series, series_rel = self._stale_series()

        # Movies come back empty; series come back without the old series,
        # so the old series is genuinely gone and should still be cleaned up.
        result, ws = self._run_refresh(
            movies=[],
            series=[{"series_id": "202", "name": "Series 2", "category_id": "2"}],
        )

        self.assertIn("completed", result)
        self.assertIn("provider returned no movies", result)
        self.assertTrue(M3UMovieRelation.objects.filter(pk=movie_rel.pk).exists())
        self.assertEqual(Movie.objects.get(pk=movie.pk).id, movie.id)
        self.assertFalse(M3USeriesRelation.objects.filter(pk=series_rel.pk).exists())
        self.assertFalse(Series.objects.filter(pk=series.pk).exists())
        self.assertTrue(
            M3USeriesRelation.objects.filter(
                m3u_account=self.account, external_series_id="202",
            ).exists()
        )
        self.assertIn("cleanup of existing movies was skipped", ws.call_args.kwargs["message"])

    def test_empty_series_list_keeps_existing_series(self):
        movie, movie_rel = self._stale_movie()
        series, series_rel = self._stale_series()

        result, _ws = self._run_refresh(
            movies=[{"stream_id": "102", "name": "Movie 2", "category_id": "1"}],
            series=[],
        )

        self.assertIn("provider returned no series", result)
        self.assertTrue(M3USeriesRelation.objects.filter(pk=series_rel.pk).exists())
        self.assertTrue(Series.objects.filter(pk=series.pk).exists())
        self.assertFalse(Movie.objects.filter(pk=movie.pk).exists())

    def test_both_lists_empty_keeps_everything(self):
        movie, movie_rel = self._stale_movie()
        series, series_rel = self._stale_series()

        result, _ws = self._run_refresh(movies=[], series=[])

        self.assertIn("provider returned no movies and series", result)
        self.assertTrue(Movie.objects.filter(pk=movie.pk).exists())
        self.assertTrue(Series.objects.filter(pk=series.pk).exists())

    def test_non_empty_lists_clean_up_as_before(self):
        movie, movie_rel = self._stale_movie()
        series, series_rel = self._stale_series()

        result, _ws = self._run_refresh(
            movies=[{"stream_id": "102", "name": "Movie 2", "category_id": "1"}],
            series=[{"series_id": "202", "name": "Series 2", "category_id": "2"}],
        )

        self.assertNotIn("skipped", result)
        self.assertFalse(Movie.objects.filter(pk=movie.pk).exists())
        self.assertFalse(Series.objects.filter(pk=series.pk).exists())

    @patch("apps.vod.tasks.cleanup_orphaned_vod_content", return_value="ok")
    def test_empty_lists_for_new_account_run_cleanup(self, mock_cleanup):
        result, _ws = self._run_refresh(movies=[], series=[])

        self.assertNotIn("skipped", result)
        mock_cleanup.assert_called_once()
        self.assertTrue(mock_cleanup.call_args.kwargs["include_movies"])
        self.assertTrue(mock_cleanup.call_args.kwargs["include_series"])

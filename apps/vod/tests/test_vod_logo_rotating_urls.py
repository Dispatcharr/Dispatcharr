"""Provider logo URLs that rotate only their query string must not churn VODLogo rows.

Some providers serve posters as ``channel-logo.php?k=<openssl-salted-blob>``,
where the blob is re-encrypted with a random salt on every API call. Each
refresh used to create a new VODLogo, repoint the movie/series at it and leave
the previous one unused.
"""

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.m3u.models import M3UAccount
from apps.vod.models import M3UVODCategoryRelation, Movie, Series, VODCategory, VODLogo
from apps.vod.tasks import _same_logo_source, process_movie_batch, process_series_batch

ROTATING_A = "https://img.example.com/channel-logo.php?k=U2FsdGVkX18AAAA%3D"
ROTATING_B = "https://img.example.com/channel-logo.php?k=U2FsdGVkX19BBBB%3D"
ROTATING_C = "https://img.example.com/channel-logo.php?k=U2FsdGVkX1%2BCCCC%3D"


class SameLogoSourceTests(SimpleTestCase):
    def test_query_only_change_is_same_source(self):
        self.assertTrue(_same_logo_source(ROTATING_A, ROTATING_B))
        self.assertTrue(_same_logo_source(ROTATING_A, ROTATING_B.replace("https://img.example.com", "HTTPS://IMG.EXAMPLE.COM")))

    def test_different_path_is_different_source(self):
        self.assertFalse(_same_logo_source(
            "https://image.tmdb.org/t/p/w600/aaa.jpg",
            "https://image.tmdb.org/t/p/w600/bbb.jpg",
        ))

    def test_different_host_is_different_source(self):
        self.assertFalse(_same_logo_source(ROTATING_A, ROTATING_B.replace("img.example.com", "cdn.example.com")))

    def test_no_query_on_either_side_is_different_source(self):
        self.assertFalse(_same_logo_source("https://a.example.com/x.jpg", "https://a.example.com/x.jpg#y"))


class RotatingLogoUrlTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name="Rotating XC",
            server_url="http://example.com",
            username="user",
            password="pass",
            account_type=M3UAccount.Types.XC,
            is_active=True,
            custom_properties={"enable_vod": True},
        )
        self.movie_cat = VODCategory.objects.create(name="Movies", category_type="movie")
        self.series_cat = VODCategory.objects.create(name="Shows", category_type="series")
        self.movie_rel = M3UVODCategoryRelation.objects.create(
            category=self.movie_cat, m3u_account=self.account, enabled=True,
        )
        self.series_rel = M3UVODCategoryRelation.objects.create(
            category=self.series_cat, m3u_account=self.account, enabled=True,
        )

    def _movies(self, icon):
        process_movie_batch(
            self.account,
            [{
                "stream_id": 5001,
                "name": "Rotating Film (2026)",
                "category_id": "10",
                "tmdb_id": "990001",
                "container_extension": "mkv",
                "stream_icon": icon,
            }],
            {"10": self.movie_cat, "__uncategorized__": self.movie_cat},
            {self.movie_cat.id: self.movie_rel},
            scan_start_time=timezone.now(),
        )

    def _series(self, cover):
        process_series_batch(
            self.account,
            [{
                "series_id": 6001,
                "name": "Rotating Show (2026)",
                "category_id": "20",
                "tmdb": "990002",
                "cover": cover,
            }],
            {"20": self.series_cat, "__uncategorized__": self.series_cat},
            {self.series_cat.id: self.series_rel},
            scan_start_time=timezone.now(),
        )

    def _unused_count(self):
        return VODLogo.objects.filter(movie__isnull=True, series__isnull=True).count()

    def test_movie_keeps_logo_when_only_query_rotates(self):
        self._movies(ROTATING_A)
        movie = Movie.objects.get(tmdb_id="990001")
        first_logo_id = movie.logo_id
        self.assertIsNotNone(first_logo_id)

        self._movies(ROTATING_B)
        self._movies(ROTATING_C)

        movie.refresh_from_db()
        self.assertEqual(movie.logo_id, first_logo_id)
        self.assertEqual(VODLogo.objects.count(), 1)
        self.assertEqual(self._unused_count(), 0)

    def test_series_keeps_logo_when_only_query_rotates(self):
        self._series(ROTATING_A)
        series = Series.objects.get(tmdb_id="990002")
        first_logo_id = series.logo_id
        self.assertIsNotNone(first_logo_id)

        self._series(ROTATING_B)
        self._series(ROTATING_C)

        series.refresh_from_db()
        self.assertEqual(series.logo_id, first_logo_id)
        self.assertEqual(VODLogo.objects.count(), 1)
        self.assertEqual(self._unused_count(), 0)

    def test_movie_still_switches_to_a_genuinely_new_poster(self):
        self._movies("https://image.tmdb.org/t/p/w600/old.jpg")
        self._movies("https://image.tmdb.org/t/p/w600/new.jpg")
        movie = Movie.objects.get(tmdb_id="990001")
        self.assertEqual(movie.logo.url, "https://image.tmdb.org/t/p/w600/new.jpg")
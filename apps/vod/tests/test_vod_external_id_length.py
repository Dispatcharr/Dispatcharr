"""A provider TMDB or IMDb id the column cannot hold must not abort a VOD batch."""

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.m3u.models import M3UAccount
from apps.vod.models import (
    Episode,
    M3UMovieRelation,
    M3USeriesRelation,
    M3UVODCategoryRelation,
    Movie,
    Series,
    VODCategory,
)
from apps.vod.tasks import (
    batch_process_episodes,
    process_movie_batch,
    process_series_batch,
    refresh_movie_advanced_data,
)
from apps.vod.utils import clean_external_id

THUMBNAIL_URL = 'https://i.ytimg.com/vi/aLlOKy8oSOI/maxresdefault.jpg'


class CleanExternalIdTests(SimpleTestCase):
    def test_keeps_ids_that_fit(self):
        self.assertEqual(clean_external_id(Movie, 'tmdb_id', '12345'), '12345')
        self.assertEqual(clean_external_id(Movie, 'imdb_id', 'tt0133093'), 'tt0133093')
        self.assertEqual(clean_external_id(Movie, 'tmdb_id', 12345), 12345)
        self.assertIsNone(clean_external_id(Movie, 'tmdb_id', None))

    def test_drops_ids_longer_than_the_column(self):
        limit = Movie._meta.get_field('tmdb_id').max_length
        self.assertEqual(clean_external_id(Movie, 'tmdb_id', 'x' * limit), 'x' * limit)
        self.assertIsNone(clean_external_id(Movie, 'tmdb_id', 'x' * (limit + 1)))
        self.assertIsNone(clean_external_id(Movie, 'tmdb_id', THUMBNAIL_URL))
        self.assertIsNone(clean_external_id(Episode, 'imdb_id', THUMBNAIL_URL))


class MovieExternalIdLengthTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name='Bad id movie provider',
            server_url='http://example.com',
            username='user',
            password='pass',
            account_type=M3UAccount.Types.XC,
            is_active=True,
            custom_properties={'enable_vod': True},
        )
        self.category = VODCategory.objects.create(name='Bad Id Movies', category_type='movie')
        self.cat_relation = M3UVODCategoryRelation.objects.create(
            category=self.category, m3u_account=self.account, enabled=True,
        )
        self.categories = {'10': self.category, '__uncategorized__': self.category}
        self.relations = {self.category.id: self.cat_relation}

    def _row(self, stream_id, name, **overrides):
        row = {
            'stream_id': stream_id,
            'name': name,
            'category_id': '10',
            'container_extension': 'mp4',
        }
        row.update(overrides)
        return row

    def _process(self, rows):
        process_movie_batch(
            self.account, rows, self.categories, self.relations,
            scan_start_time=timezone.now(),
        )

    def test_url_in_tmdb_id_does_not_abort_movie_batch(self):
        self._process([
            self._row(5001, 'Thumbnail Id Film', tmdb_id=THUMBNAIL_URL),
            self._row(5002, 'Good Id Film', tmdb_id='95002'),
        ])

        bad = Movie.objects.get(name='Thumbnail Id Film')
        self.assertIsNone(bad.tmdb_id)
        self.assertEqual(Movie.objects.get(name='Good Id Film').tmdb_id, '95002')
        self.assertEqual(
            M3UMovieRelation.objects.filter(m3u_account=self.account).count(), 2,
        )

    def test_bad_tmdb_id_keeps_a_good_imdb_id(self):
        self._process([
            self._row(5003, 'Imdb Fallback Film', tmdb_id=THUMBNAIL_URL, imdb_id='tt15715122'),
        ])
        movie = Movie.objects.get(name='Imdb Fallback Film')
        self.assertIsNone(movie.tmdb_id)
        self.assertEqual(movie.imdb_id, 'tt15715122')

    def test_bad_id_is_not_stored_again_on_the_next_refresh(self):
        row = self._row(5004, 'Repeat Refresh Film', tmdb_id=THUMBNAIL_URL)
        self._process([row])
        self._process([row])
        self.assertEqual(Movie.objects.filter(name='Repeat Refresh Film').count(), 1)


class SeriesExternalIdLengthTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name='Bad id series provider',
            server_url='http://example.com',
            username='user',
            password='pass',
            account_type=M3UAccount.Types.XC,
            is_active=True,
            custom_properties={'enable_vod': True},
        )
        self.category = VODCategory.objects.create(name='Bad Id Series', category_type='series')
        self.cat_relation = M3UVODCategoryRelation.objects.create(
            category=self.category, m3u_account=self.account, enabled=True,
        )
        self.categories = {'20': self.category, '__uncategorized__': self.category}
        self.relations = {self.category.id: self.cat_relation}

    def _row(self, series_id, name, **overrides):
        row = {'series_id': series_id, 'name': name, 'category_id': '20'}
        row.update(overrides)
        return row

    def test_url_in_tmdb_id_does_not_abort_series_batch(self):
        process_series_batch(
            self.account,
            [
                self._row(6001, 'Thumbnail Id Show', tmdb=THUMBNAIL_URL),
                self._row(6002, 'Good Id Show', tmdb='86002'),
            ],
            self.categories,
            self.relations,
            scan_start_time=timezone.now(),
        )

        self.assertIsNone(Series.objects.get(name='Thumbnail Id Show').tmdb_id)
        self.assertEqual(Series.objects.get(name='Good Id Show').tmdb_id, '86002')
        self.assertEqual(
            M3USeriesRelation.objects.filter(m3u_account=self.account).count(), 2,
        )


class EpisodeExternalIdLengthTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name='Bad id episode provider',
            server_url='http://example.com',
            username='user',
            password='pass',
            account_type=M3UAccount.Types.XC,
            is_active=True,
            custom_properties={'enable_vod': True},
        )
        self.series = Series.objects.create(name='Bad Id Episodes Show', year=2000)
        self.series_relation = M3USeriesRelation.objects.create(
            m3u_account=self.account,
            series=self.series,
            external_series_id='8801',
        )

    def test_url_in_episode_tmdb_id_does_not_abort_episode_batch(self):
        def episode(stream_id, number, info):
            return {
                'id': str(stream_id),
                'title': f'Episode {number}',
                'episode_num': number,
                'season': 1,
                'container_extension': 'mp4',
                'info': info,
            }

        processed = batch_process_episodes(
            self.account,
            self.series,
            {'1': [
                episode(701, 1, {'tmdb_id': THUMBNAIL_URL, 'imdb_id': 'tt0000001'}),
                episode(702, 2, {'tmdb_id': '70002'}),
            ]},
            series_relation=self.series_relation,
        )

        self.assertEqual(processed, 2)
        first = Episode.objects.get(series=self.series, episode_number=1)
        self.assertIsNone(first.tmdb_id)
        self.assertEqual(first.imdb_id, 'tt0000001')
        self.assertEqual(Episode.objects.get(series=self.series, episode_number=2).tmdb_id, '70002')


class MovieDetailRefreshExternalIdLengthTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name='Bad id detail provider',
            server_url='http://example.com',
            username='user',
            password='pass',
            account_type=M3UAccount.Types.XC,
            is_active=True,
            custom_properties={'enable_vod': True},
        )
        self.category = VODCategory.objects.create(name='Bad Id Detail Movies', category_type='movie')
        M3UVODCategoryRelation.objects.create(
            category=self.category, m3u_account=self.account, enabled=True,
        )
        self.movie = Movie.objects.create(name='Detail Id Film', year=2024, tmdb_id='900301')
        self.relation = M3UMovieRelation.objects.create(
            m3u_account=self.account,
            movie=self.movie,
            category=self.category,
            stream_id='3001',
            container_extension='mkv',
            custom_properties={
                'basic_data': {'stream_id': 3001, 'name': self.movie.name},
                'detailed_fetched': False,
            },
        )

    @patch('core.xtream_codes.Client')
    def test_url_in_detail_tmdb_id_keeps_the_stored_ids_and_the_rest_of_the_update(self, mock_client_cls):
        mock_client = MagicMock()
        mock_client_cls.return_value.__enter__.return_value = mock_client
        mock_client.get_vod_info.return_value = {
            'info': {
                'plot': 'Provider plot.',
                'tmdb_id': THUMBNAIL_URL,
                'imdb_id': 'tt0000301',
            },
            'movie_data': {'stream_id': 3001, 'name': self.movie.name},
        }

        result = refresh_movie_advanced_data(self.relation.id, force_refresh=True)

        self.assertEqual(result, 'Advanced data refreshed.')
        self.movie.refresh_from_db()
        self.assertEqual(self.movie.tmdb_id, '900301')
        self.assertEqual(self.movie.imdb_id, 'tt0000301')
        self.assertEqual(self.movie.description, 'Provider plot.')

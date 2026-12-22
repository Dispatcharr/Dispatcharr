from xml.etree.ElementTree import fromstring

from django.test import SimpleTestCase

from apps.epg.tasks import extract_custom_properties
from apps.epg.utils import (
    extract_release_year,
    fill_original_air_date_if_missing,
    is_movie_program,
    to_xmltv_date,
)


def _programme(*children_xml):
    children = '\n'.join(children_xml)
    return fromstring(
        f'<programme start="20260728183000 +0000" stop="20260728190000 +0000" '
        f'channel="test.channel">'
        f'<title>Test Show</title>'
        f'{children}'
        f'</programme>'
    )


class ExtractCustomPropertiesEpisodeNumTests(SimpleTestCase):
    def test_bare_episode_num_defaults_to_onscreen(self):
        props = extract_custom_properties(_programme('<episode-num>E119</episode-num>'))
        self.assertEqual(props.get('onscreen_episode'), 'E119')

    def test_empty_system_defaults_to_onscreen(self):
        props = extract_custom_properties(
            _programme('<episode-num system="">E119</episode-num>')
        )
        self.assertEqual(props.get('onscreen_episode'), 'E119')

    def test_explicit_onscreen_preserved(self):
        props = extract_custom_properties(
            _programme('<episode-num system="onscreen">S01E05</episode-num>')
        )
        self.assertEqual(props.get('onscreen_episode'), 'S01E05')
        self.assertEqual(props.get('season'), 1)
        self.assertEqual(props.get('episode'), 5)

    def test_explicit_xmltv_ns_still_parsed(self):
        props = extract_custom_properties(
            _programme('<episode-num system="xmltv_ns">0.118.</episode-num>')
        )
        self.assertNotIn('onscreen_episode', props)
        self.assertEqual(props.get('season'), 1)
        self.assertEqual(props.get('episode'), 119)


class OriginalAirDateIngestTests(SimpleTestCase):
    def test_previously_shown_start_is_preferred(self):
        props = extract_custom_properties(_programme(
            '<date>2020</date>',
            '<episode-num system="original-air-date">2026-06-24 00:00:00</episode-num>',
            '<previously-shown start="20260624000000" />',
        ))
        self.assertEqual(
            props['previously_shown_details']['start'],
            '20260624000000',
        )
        self.assertEqual(props['date'], '2020')

    def test_original_air_date_episode_num_fills_missing_start(self):
        props = extract_custom_properties(_programme(
            '<date>2020</date>',
            '<episode-num system="original-air-date">2026-06-24 00:00:00</episode-num>',
            '<previously-shown />',
        ))
        self.assertTrue(props.get('previously_shown'))
        self.assertEqual(
            props['previously_shown_details']['start'],
            '20260624000000',
        )
        self.assertEqual(props['date'], '2020')

    def test_original_air_date_episode_num_works_without_previously_shown(self):
        props = extract_custom_properties(_programme(
            '<episode-num system="original-air-date">2026-06-24 00:00:00</episode-num>',
        ))
        self.assertNotIn('previously_shown', props)
        self.assertEqual(
            props['previously_shown_details']['start'],
            '20260624000000',
        )

    def test_date_is_not_used_as_original_air_fallback(self):
        props = extract_custom_properties(_programme(
            '<date>20260624</date>',
            '<previously-shown />',
        ))
        self.assertEqual(props['date'], '20260624')
        self.assertNotIn('previously_shown_details', props)

    def test_preserves_channel_when_filling_start_from_episode_num(self):
        props = extract_custom_properties(_programme(
            '<episode-num system="original-air-date">2026-06-24 00:00:00</episode-num>',
            '<previously-shown channel="channel-one.tv" />',
        ))
        self.assertEqual(
            props['previously_shown_details'],
            {
                'channel': 'channel-one.tv',
                'start': '20260624000000',
            },
        )

    def test_feed_supplied_start_is_stored_as_received(self):
        props = extract_custom_properties(_programme(
            '<episode-num system="original-air-date">2026-06-24 00:00:00</episode-num>',
            '<previously-shown start="20260101000000 +0100" />',
        ))
        self.assertEqual(
            props['previously_shown_details']['start'],
            '20260101000000 +0100',
        )

    def test_feed_supplied_date_is_stored_as_received(self):
        props = extract_custom_properties(_programme('<date>20170202</date>'))
        self.assertEqual(props['date'], '20170202')


class ToXmltvDateTests(SimpleTestCase):
    def test_dashed_date_becomes_compact(self):
        self.assertEqual(to_xmltv_date('2025-11-15'), '20251115')

    def test_dashed_datetime_becomes_compact_timestamp(self):
        self.assertEqual(to_xmltv_date('2026-06-24 00:00:00'), '20260624000000')
        self.assertEqual(to_xmltv_date('2026-06-24T20:30:15'), '20260624203015')
        self.assertEqual(to_xmltv_date('2026-06-24 20:30'), '202606242030')

    def test_other_values_are_returned_unchanged(self):
        values = (
            '2024',
            '202511',
            '20251115',
            '20260624000000',
            '20260624000000 +0100',
            '',
            None,
            2024,
            '2025-11-1',
            '2025/11/15',
            '2025-1x-15',
            '2026-06-24 00:00:00 +0100',
            '2026-06-24T00:00:00Z',
            '2026-06-24 00:00:0x',
            '\u0662\u0660\u0662\u0665-\u0661\u0661-\u0661\u0665',
        )
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(to_xmltv_date(value), value)


class FillOriginalAirDateIfMissingTests(SimpleTestCase):
    def test_sets_start_when_absent(self):
        props = {}
        fill_original_air_date_if_missing(props, '2016-12-15')
        self.assertEqual(props['previously_shown_details']['start'], '20161215')

    def test_converts_dashed_datetime_candidate(self):
        props = {}
        fill_original_air_date_if_missing(props, '2026-06-24 00:00:00')
        self.assertEqual(
            props['previously_shown_details']['start'],
            '20260624000000',
        )

    def test_keeps_a_candidate_that_is_already_compact(self):
        props = {}
        fill_original_air_date_if_missing(props, '20161215')
        self.assertEqual(props['previously_shown_details']['start'], '20161215')

    def test_does_not_overwrite_existing_start(self):
        props = {'previously_shown_details': {'start': '2007-07-01'}}
        fill_original_air_date_if_missing(props, '2016-12-15')
        self.assertEqual(props['previously_shown_details']['start'], '2007-07-01')

    def test_ignores_blank_candidate(self):
        props = {}
        fill_original_air_date_if_missing(props, '  ')
        self.assertNotIn('previously_shown_details', props)

    def test_sd_style_mapping_keeps_date_and_sets_start(self):
        """Mirrors Schedules Direct ingest: date stays, canonical start is filled."""
        props = {'previously_shown': True}
        original_air_date = '20161215'
        props['date'] = original_air_date
        fill_original_air_date_if_missing(props, original_air_date)
        self.assertEqual(props['date'], '20161215')
        self.assertEqual(props['previously_shown_details']['start'], '20161215')


class MovieDetectionAndReleaseYearTests(SimpleTestCase):
    def test_is_movie_program_matches_movie_and_film_categories(self):
        self.assertTrue(is_movie_program({'categories': ['Movie', 'Comedy']}))
        self.assertTrue(is_movie_program({'categories': ['Feature Film', 'Film']}))
        self.assertTrue(is_movie_program({'categories': [' movie ']}))
        self.assertTrue(is_movie_program({'categories': ['FILM']}))

    def test_is_movie_program_rejects_non_movies_and_empty_props(self):
        self.assertFalse(is_movie_program({'categories': ['Episode', 'Series']}))
        self.assertFalse(is_movie_program({'categories': ['News']}))
        self.assertFalse(is_movie_program({'categories': ['Sports']}))
        self.assertFalse(is_movie_program({'categories': []}))
        self.assertFalse(is_movie_program({}))
        self.assertFalse(is_movie_program(None))

    def test_extract_release_year_from_supported_date_formats(self):
        self.assertEqual(extract_release_year('2003'), '2003')
        self.assertEqual(extract_release_year('20031107'), '2003')
        self.assertEqual(extract_release_year('1989-12-01'), '1989')
        self.assertEqual(extract_release_year('20060112060000 +0000'), '2006')
        self.assertEqual(extract_release_year(2024), '2024')
        self.assertEqual(extract_release_year('  19541014  '), '1954')

    def test_extract_release_year_rejects_missing_or_non_numeric_values(self):
        for value in (None, '', '   ', '99', 'Spring 1999', 'TBD', '\u0662\u0660\u0662\u0665'):
            with self.subTest(value=value):
                self.assertIsNone(extract_release_year(value))

    def test_xmltv_movie_round_trip(self):
        props = extract_custom_properties(_programme(
            '<date>20031107</date>',
            '<category>Movie</category>',
            '<category>Feature Film</category>',
            '<category>Comedy</category>',
        ))
        self.assertTrue(is_movie_program(props))
        self.assertEqual(extract_release_year(props.get('date')), '2003')

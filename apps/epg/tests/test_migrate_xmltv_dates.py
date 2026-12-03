"""Tests for the one-time ProgramData XMLTV date migration."""

import importlib.util
from datetime import timedelta
from pathlib import Path

from django.apps import apps
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.epg.models import EPGData, EPGSource, ProgramData
from apps.epg.utils import to_xmltv_date


def _load_migration():
    path = (
        Path(__file__).resolve().parents[1]
        / 'migrations'
        / '0029_programdata_xmltv_dates.py'
    )
    spec = importlib.util.spec_from_file_location('epg_mig_0029', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MigrationXmltvDateHelperTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mig = _load_migration()

    def test_dashed_date_and_datetime(self):
        self.assertEqual(self.mig._to_xmltv_date('2025-11-15'), '20251115')
        self.assertEqual(
            self.mig._to_xmltv_date('2026-06-24 00:00:00'),
            '20260624000000',
        )

    def test_matches_runtime_helper(self):
        """The inlined copy must agree with apps.epg.utils.to_xmltv_date."""
        values = (
            '2025-11-15',
            '2026-06-24 00:00:00',
            '2026-06-24T20:30:15',
            '2026-06-24 20:30',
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
                self.assertEqual(self.mig._to_xmltv_date(value), to_xmltv_date(value))

    def test_normalize_updates_date_and_start_only(self):
        props = {
            'date': '2025-11-15',
            'previously_shown_details': {'start': '2025-11-15', 'channel': 'abc'},
            'categories': ['Drama'],
        }
        updated = self.mig._normalize_custom_properties(props)
        self.assertEqual(updated['date'], '20251115')
        self.assertEqual(
            updated['previously_shown_details'],
            {'start': '20251115', 'channel': 'abc'},
        )
        self.assertEqual(updated['categories'], ['Drama'])
        self.assertEqual(props['date'], '2025-11-15')

    def test_normalize_returns_none_when_already_compact(self):
        self.assertIsNone(self.mig._normalize_custom_properties({
            'date': '2024',
            'previously_shown_details': {'start': '20251115'},
        }))
        self.assertIsNone(self.mig._normalize_custom_properties(None))
        self.assertIsNone(
            self.mig._normalize_custom_properties({'categories': ['News']})
        )


class MigrateProgramDataXmltvDatesTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mig = _load_migration()

    def setUp(self):
        self.source = EPGSource.objects.create(
            name='Migration Dates',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        self.epg = EPGData.objects.create(
            tvg_id='mig.station',
            name='Migration Station',
            epg_source=self.source,
        )
        self.now = timezone.now()

    def _prog(self, program_id, **cp):
        return ProgramData.objects.create(
            epg=self.epg,
            start_time=self.now,
            end_time=self.now + timedelta(hours=1),
            title='Show',
            program_id=program_id,
            custom_properties=cp or None,
        )

    def test_converts_dashed_dates_and_is_idempotent(self):
        dashed = self._prog(
            'EP1',
            date='2013-07-04',
            previously_shown_details={'start': '2013-07-04', 'channel': 'x'},
            categories=['Drama'],
        )
        year_only = self._prog('EP2', date='2024')
        compact = self._prog(
            'EP3',
            date='20251115',
            previously_shown_details={'start': '20251115'},
        )
        no_props = ProgramData.objects.create(
            epg=self.epg,
            start_time=self.now,
            end_time=self.now + timedelta(hours=1),
            title='Bare',
            program_id='EP4',
            custom_properties=None,
        )

        self.mig.convert_programdata_dates_to_xmltv_form(apps, None)

        dashed.refresh_from_db()
        year_only.refresh_from_db()
        compact.refresh_from_db()
        no_props.refresh_from_db()

        self.assertEqual(dashed.custom_properties['date'], '20130704')
        self.assertEqual(
            dashed.custom_properties['previously_shown_details'],
            {'start': '20130704', 'channel': 'x'},
        )
        self.assertEqual(dashed.custom_properties['categories'], ['Drama'])
        self.assertEqual(year_only.custom_properties['date'], '2024')
        self.assertEqual(compact.custom_properties['date'], '20251115')
        self.assertEqual(
            compact.custom_properties['previously_shown_details']['start'],
            '20251115',
        )
        self.assertIsNone(no_props.custom_properties)

        self.mig.convert_programdata_dates_to_xmltv_form(apps, None)
        dashed.refresh_from_db()
        self.assertEqual(dashed.custom_properties['date'], '20130704')

"""Tests for consolidated dummy EPG generation."""

from datetime import timezone as dt_timezone
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytz
from django.test import SimpleTestCase, TestCase, Client
from django.urls import reverse
from uuid import uuid4
from django.utils import timezone

from apps.channels.models import ChannelGroup
from apps.epg.models import EPGData, EPGSource
from apps.output.dummy_epg import (
    ceil_to_half_hour,
    generate_custom_dummy_programs,
    generate_dummy_programs,
    generate_standard_dummy_programs,
    programme_overlaps_export_window,
)
from apps.output.tests.test_views import OutputEndpointTestMixin, _response_text


NHL_PROPS = {
    "title_pattern": r"(?<league>.*)\s\d+:\s(?<team1>.*?)(?:\s+vs\s+)(?<team2>.*?)\s*@.*",
    "time_pattern": r"(?<hour>\d{1,2}):(?<minute>\d{2})\s*(?<ampm>AM|PM)",
    "date_pattern": r"@ (?<month>[A-Za-z]+)\s+(?<day>\d{1,2})",
    "timezone": "US/Eastern",
    "program_duration": 180,
}


class DummyEpgHelperTest(SimpleTestCase):
    def test_ceil_to_half_hour_on_boundary(self):
        dt = timezone.now().replace(minute=30, second=0, microsecond=0)
        self.assertEqual(ceil_to_half_hour(dt), dt)

    def test_ceil_to_half_hour_rounds_up(self):
        dt = timezone.now().replace(minute=17, second=42, microsecond=123456)
        aligned = ceil_to_half_hour(dt)
        self.assertEqual(aligned.minute, 30)
        self.assertEqual(aligned.second, 0)
        self.assertGreaterEqual(aligned, dt.replace(microsecond=0))

    def test_programme_overlaps_export_window(self):
        now = timezone.now()
        self.assertTrue(
            programme_overlaps_export_window(
                now, now + timedelta(hours=1), now - timedelta(hours=1), now + timedelta(hours=2)
            )
        )
        self.assertFalse(
            programme_overlaps_export_window(
                now, now + timedelta(hours=1), now + timedelta(hours=2), None
            )
        )


class CustomDummyEpgTest(TestCase):
    def setUp(self):
        self.group = ChannelGroup.objects.create(name="Sports Group")

    def _epg_source(self, **overrides):
        props = {**NHL_PROPS, **overrides.pop("custom_properties", {})}
        return EPGSource.objects.create(
            name=overrides.pop("name", "NHL Dummy"),
            source_type="dummy",
            custom_properties=props,
            **overrides,
        )

    def test_past_event_outside_window_fills_with_ended(self):
        epg_source = self._epg_source()
        now = timezone.now()
        past = now - timedelta(days=30)
        channel_name = (
            f"NHL 01: Washington Capitals vs Philadelphia Flyers @ "
            f"{past.strftime('%B')} {past.day} 07:30 PM ET"
        )
        lookback = now - timedelta(days=7)

        programs = generate_dummy_programs(
            channel_id="nhl01",
            channel_name=channel_name,
            num_days=7,
            epg_source=epg_source,
            export_lookback=lookback,
            export_cutoff=now + timedelta(days=7),
        )

        self.assertGreater(len(programs), 0)
        self.assertTrue(all(p["end_time"] >= lookback for p in programs))
        self.assertTrue(any("Ended" in p["description"] for p in programs))
        for program in programs:
            start = program["start_time"]
            self.assertIn(start.minute, (0, 30))
        self.assertGreaterEqual(programs[0]["start_time"], lookback)

    def test_future_event_fills_grid_window_with_upcoming(self):
        epg_source = self._epg_source(name="NHL Dummy Future")
        now = timezone.now()
        grid_start = now - timedelta(hours=1)
        grid_end = now + timedelta(hours=24)
        future = now + timedelta(days=3)
        channel_name = (
            f"NHL 01: Washington Capitals vs Philadelphia Flyers @ "
            f"{future.strftime('%B')} {future.day} 07:30 PM ET"
        )

        programs = generate_dummy_programs(
            channel_id="nhl01",
            channel_name=channel_name,
            num_days=1,
            epg_source=epg_source,
            export_lookback=grid_start,
            export_cutoff=grid_end,
        )

        self.assertGreater(len(programs), 0)
        self.assertTrue(
            all(
                programme_overlaps_export_window(
                    p["start_time"], p["end_time"], grid_start, grid_end
                )
                for p in programs
            )
        )
        self.assertTrue(any("Upcoming" in p.get("description", "") for p in programs))

    def test_upcoming_starts_from_now_not_event_day_midnight(self):
        epg_source = self._epg_source(name="NHL Dummy Tonight")
        fixed_now = timezone.datetime(2026, 8, 26, 20, 0, 0, tzinfo=dt_timezone.utc)
        event_day = fixed_now + timedelta(days=1)
        channel_name = (
            f"NHL 01: Washington Capitals vs Philadelphia Flyers @ "
            f"{event_day.strftime('%B')} {event_day.day} 07:00 PM ET"
        )
        lookback = fixed_now - timedelta(hours=1)
        cutoff = fixed_now + timedelta(days=3)

        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_dummy_programs(
                channel_id="nhl01",
                channel_name=channel_name,
                num_days=3,
                epg_source=epg_source,
                export_lookback=lookback,
                export_cutoff=cutoff,
            )

        self.assertGreater(len(programs), 0)
        self.assertGreaterEqual(programs[0]["start_time"], fixed_now)
        self.assertTrue(any("Upcoming" in p.get("description", "") for p in programs))

    def test_dated_event_includes_main_program_in_window(self):
        epg_source = self._epg_source()
        fixed_now = timezone.datetime(2026, 8, 27, 15, 0, 0, tzinfo=dt_timezone.utc)
        channel_name = (
            "NHL 01: Washington Capitals vs Philadelphia Flyers @ August 27 07:00 PM ET"
        )

        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_dummy_programs(
                channel_id="nhl01",
                channel_name=channel_name,
                num_days=1,
                epg_source=epg_source,
                export_lookback=fixed_now - timedelta(hours=1),
                export_cutoff=fixed_now + timedelta(hours=12),
            )

        main = [p for p in programs if "Upcoming" not in p["description"] and "Ended" not in p["description"]]
        self.assertEqual(len(main), 1)
        self.assertIn("Capitals", main[0]["title"])

    def test_time_only_recurring_generates_multi_day(self):
        epg_source = self._epg_source(
            name="Daily Show",
            custom_properties={
                **NHL_PROPS,
                "date_pattern": "",
            },
        )
        channel_name = "NHL 01: Washington Capitals vs Philadelphia Flyers @ 07:30 PM ET"
        now = timezone.now().replace(minute=0, second=0, microsecond=0)

        programs = generate_custom_dummy_programs(
            channel_id="nhl01",
            channel_name=channel_name,
            now=now,
            num_days=2,
            custom_properties=epg_source.custom_properties,
            export_lookback=now,
            export_cutoff=now + timedelta(days=2),
        )

        self.assertGreater(len(programs), 0)
        self.assertLessEqual(programs[0]["start_time"], now + timedelta(days=1))

    def test_recurring_past_event_fills_grid_window_with_ended(self):
        """Past day-0 event still yields ended filler within the grid window."""
        epg_source = self._epg_source(
            name="Daily Show Past",
            custom_properties={
                **NHL_PROPS,
                "date_pattern": "",
                "timezone": "UTC",
            },
        )
        # 19:00-22:00 UTC event; request clock is past lookback of event end.
        fixed_now = timezone.datetime(2026, 1, 15, 23, 18, 0, tzinfo=dt_timezone.utc)
        channel_name = "NHL 01: Capitals vs Flyers @ 07:00 PM ET"
        lookback = fixed_now - timedelta(hours=1)
        cutoff = fixed_now + timedelta(hours=24)

        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_custom_dummy_programs(
                channel_id="nhl01",
                channel_name=channel_name,
                now=fixed_now,
                num_days=1,
                custom_properties=epg_source.custom_properties,
                export_lookback=lookback,
                export_cutoff=cutoff,
            )

        self.assertGreater(len(programs), 0)
        self.assertTrue(all(p["end_time"] >= lookback for p in programs))
        self.assertTrue(all(p["start_time"] < cutoff for p in programs))
        self.assertTrue(all("Ended" in (p.get("description") or "") for p in programs))

    def test_time_only_multi_day_keeps_a_single_main_event(self):
        """Default multi-day XMLTV export still has one live block, then ended filler."""
        epg_source = self._epg_source(
            name="Daily Recurring",
            custom_properties={
                **NHL_PROPS,
                "date_pattern": "",
                "timezone": "UTC",
                "title_template": "LIVE | {team1}",
                "upcoming_title_template": "UPCOMING | {team1}",
                "ended_title_template": "ENDED | {team1}",
                "description_template": "Live",
                "upcoming_description_template": "Upcoming",
                "ended_description_template": "Ended",
                "program_duration": 180,
            },
        )
        fixed_now = timezone.datetime(2026, 1, 15, 12, 0, 0, tzinfo=dt_timezone.utc)
        channel_name = "NHL 01: Capitals vs Flyers @ 07:00 PM ET"

        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_custom_dummy_programs(
                channel_id="nhl01",
                channel_name=channel_name,
                now=fixed_now,
                num_days=3,
                custom_properties=epg_source.custom_properties,
                export_lookback=fixed_now,
                export_cutoff=fixed_now + timedelta(days=3),
            )

        live = [p for p in programs if p["title"].startswith("LIVE |")]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["start_time"].day, 15)
        later = [p for p in programs if p["start_time"] >= live[0]["end_time"]]
        self.assertTrue(later)
        self.assertTrue(all(p["title"].startswith("ENDED |") for p in later))

    def test_time_only_keeps_today_event_when_lookback_crosses_midnight(self):
        """Generation starting yesterday must still place today's upcoming kickoff."""
        epg_source = self._epg_source(
            name="Midnight Cross",
            custom_properties={
                **NHL_PROPS,
                "date_pattern": "",
                "timezone": "US/Eastern",
                "upcoming_title_template": "02 UPCOMING | {team1}",
                "title_template": "01 LIVE | {team1}",
                "ended_title_template": "03 ENDED | {team1}",
                "upcoming_description_template": "Upcoming",
                "description_template": "Live",
                "ended_description_template": "Ended",
                "program_duration": 240,
            },
        )
        # 00:30 ET on Sep 20: guide lookback is still Sep 19 ET, kickoff is 1pm ET today.
        fixed_now = timezone.datetime(2026, 9, 20, 4, 30, 0, tzinfo=dt_timezone.utc)
        lookback = fixed_now - timedelta(hours=1, seconds=5)
        cutoff = fixed_now + timedelta(hours=24)
        gen_start = lookback.replace(minute=0, second=0, microsecond=0)
        channel_name = "NHL 01: Browns vs Buccaneers @ 01:00 PM ET"

        eastern = pytz.timezone("US/Eastern")
        self.assertEqual(gen_start.astimezone(eastern).date().isoformat(), "2026-09-19")
        self.assertEqual(fixed_now.astimezone(eastern).date().isoformat(), "2026-09-20")
        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_custom_dummy_programs(
                channel_id="nfl01",
                channel_name=channel_name,
                now=gen_start,
                num_days=3,
                custom_properties=epg_source.custom_properties,
                export_lookback=lookback,
                export_cutoff=cutoff,
            )

        titles = [p["title"] for p in programs]
        self.assertTrue(
            any(t.startswith("02 UPCOMING") for t in titles),
            f"expected upcoming before kickoff, got {titles}",
        )
        self.assertTrue(
            any(t.startswith("01 LIVE") for t in titles),
            f"expected today's live event, got {titles}",
        )
        self.assertFalse(
            all(t.startswith("03 ENDED") for t in titles),
            f"entire window was ended: {titles}",
        )
        live = [p for p in programs if p["title"].startswith("01 LIVE")]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["start_time"].day, 20)
        self.assertEqual(live[0]["start_time"].hour, 17)  # 1pm ET in EDT
        for earlier in programs:
            for later in programs:
                if earlier is later:
                    continue
                self.assertFalse(
                    earlier["start_time"] < later["end_time"]
                    and later["start_time"] < earlier["end_time"]
                )
        upcoming = [p for p in programs if p["title"].startswith("02 UPCOMING")]
        self.assertTrue(upcoming)
        self.assertLessEqual(upcoming[-1]["end_time"], live[0]["start_time"])

    def test_no_time_pattern_fills_day_blocks(self):
        epg_source = self._epg_source(
            name="Static Dummy",
            custom_properties={
                "title_pattern": r"(?<title>.*)",
                "time_pattern": "",
                "date_pattern": "",
                "program_duration": 240,
            },
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        programs = generate_custom_dummy_programs(
            channel_id="static1",
            channel_name="Static Channel Title",
            now=now,
            num_days=1,
            custom_properties=epg_source.custom_properties,
            export_lookback=now,
            export_cutoff=now + timedelta(days=1),
        )
        self.assertGreaterEqual(len(programs), 4)

    def test_fallback_templates_when_pattern_misses(self):
        epg_source = self._epg_source(
            custom_properties={
                **NHL_PROPS,
                "fallback_title_template": "No match for {team1}",
                "fallback_description_template": "Fallback description",
            },
        )
        programs = generate_dummy_programs(
            channel_id="nhl01",
            channel_name="Completely unrelated channel name",
            num_days=1,
            epg_source=epg_source,
        )
        self.assertEqual(len(programs), 6)
        self.assertEqual(programs[0]["title"], "No match for {team1}")

    def test_fallback_templates_respect_export_window(self):
        epg_source = self._epg_source(
            custom_properties={
                **NHL_PROPS,
                "fallback_title_template": "Fallback title",
                "fallback_description_template": "Fallback description",
            },
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        window_start = now + timedelta(hours=2)
        window_end = now + timedelta(hours=10)
        programs = generate_dummy_programs(
            channel_id="nhl01",
            channel_name="Completely unrelated channel name",
            num_days=1,
            epg_source=epg_source,
            export_lookback=window_start,
            export_cutoff=window_end,
        )
        self.assertGreater(len(programs), 0)
        self.assertTrue(
            all(
                programme_overlaps_export_window(
                    p["start_time"], p["end_time"], window_start, window_end
                )
                for p in programs
            )
        )

    def test_max_programs_stops_generation(self):
        epg_source = self._epg_source(name="Limited")
        fixed_now = timezone.datetime(2026, 8, 26, 12, 0, 0, tzinfo=dt_timezone.utc)
        event_day = fixed_now + timedelta(days=10)
        channel_name = (
            f"NHL 01: Capitals vs Flyers @ "
            f"{event_day.strftime('%B')} {event_day.day} 07:00 PM ET"
        )
        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_dummy_programs(
                channel_id="nhl01",
                channel_name=channel_name,
                num_days=7,
                epg_source=epg_source,
                export_lookback=fixed_now,
                export_cutoff=fixed_now + timedelta(days=7),
                max_programs=4,
            )
        self.assertEqual(len(programs), 4)
        self.assertTrue(all("Starting" in p["description"] or "Upcoming" in p["description"] or "Starting" in p["title"] for p in programs))

    def test_standard_dummy_max_programs(self):
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        programs = generate_standard_dummy_programs(
            "ch1",
            "Test Channel",
            now,
            num_days=3,
            program_length_hours=4,
            max_programs=3,
        )
        self.assertEqual(len(programs), 3)

    def test_standard_dummy_respects_export_window(self):
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        window_start = now + timedelta(hours=2)
        window_end = now + timedelta(hours=10)
        programs = generate_standard_dummy_programs(
            "ch1",
            "Test Channel",
            now,
            num_days=1,
            program_length_hours=4,
            export_lookback=window_start,
            export_cutoff=window_end,
        )
        self.assertGreater(len(programs), 0)
        self.assertTrue(
            all(
                programme_overlaps_export_window(
                    p["start_time"], p["end_time"], window_start, window_end
                )
                for p in programs
            )
        )

    def test_dated_event_one_month_out_caps_at_export_cutoff(self):
        """Upcoming filler stops at the export cutoff, not at the far-future event."""
        epg_source = self._epg_source(name="Far Future")
        fixed_now = timezone.datetime(2026, 8, 26, 12, 0, 0, tzinfo=dt_timezone.utc)
        event_day = fixed_now + timedelta(days=30)
        channel_name = (
            f"NHL 01: Washington Capitals vs Philadelphia Flyers @ "
            f"{event_day.strftime('%B')} {event_day.day} 07:00 PM ET"
        )
        export_cutoff = fixed_now + timedelta(days=7)

        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_dummy_programs(
                channel_id="nhl01",
                channel_name=channel_name,
                num_days=7,
                epg_source=epg_source,
                export_lookback=fixed_now,
                export_cutoff=export_cutoff,
            )

        self.assertGreater(len(programs), 0)
        self.assertLess(programs[-1]["end_time"], export_cutoff + timedelta(minutes=1))
        self.assertTrue(all("Upcoming" in p["description"] for p in programs))
        self.assertTrue(
            all(
                programme_overlaps_export_window(
                    p["start_time"], p["end_time"], fixed_now, export_cutoff
                )
                for p in programs
            )
        )

    def test_dated_event_one_month_out_respects_grid_window(self):
        """Grid-style 25h window yields only upcoming filler, not a month of blocks."""
        epg_source = self._epg_source(name="Grid Window")
        fixed_now = timezone.datetime(2026, 8, 26, 12, 0, 0, tzinfo=dt_timezone.utc)
        event_day = fixed_now + timedelta(days=30)
        channel_name = (
            f"NHL 01: Washington Capitals vs Philadelphia Flyers @ "
            f"{event_day.strftime('%B')} {event_day.day} 07:00 PM ET"
        )
        grid_start = fixed_now - timedelta(hours=1)
        grid_end = fixed_now + timedelta(hours=24)

        with patch("apps.output.dummy_epg.django_timezone.now", return_value=fixed_now):
            programs = generate_dummy_programs(
                channel_id="nhl01",
                channel_name=channel_name,
                num_days=1,
                epg_source=epg_source,
                export_lookback=grid_start,
                export_cutoff=grid_end,
            )

        self.assertGreater(len(programs), 0)
        self.assertLess(programs[-1]["end_time"], grid_end + timedelta(minutes=1))
        self.assertTrue(all("Upcoming" in p["description"] for p in programs))


class DummyEpgDateResolutionTest(SimpleTestCase):
    """Dates parsed from channel names are resolved against today in the source zone."""

    PROPS = {
        "title_pattern": r"(?<title>[^@]+)@",
        "time_pattern": r"(?<hour>\d{1,2}):(?<minute>\d{2})\s*(?<ampm>AM|PM)",
        "date_pattern": r"@ (?<month>\w+) (?<day>\d{1,2})",
        "timezone": "US/Eastern",
        "program_duration": 180,
        "description_template": "{date}",
    }

    def _generate(self, name, now, **props):
        with patch("apps.output.dummy_epg.django_timezone.now", return_value=now):
            return generate_dummy_programs(
                channel_id="c1",
                channel_name=name,
                num_days=1,
                epg_source=SimpleNamespace(
                    source_type="dummy", custom_properties={**self.PROPS, **props}
                ),
                export_lookback=now - timedelta(hours=1),
                export_cutoff=now + timedelta(days=4),
                # Bounds the run if a bad duration ever stops advancing again.
                max_programs=500,
            )

    def _event(self, programs):
        """Return the event block itself, not the filler around it."""
        events = [
            p for p in programs
            if not p["description"].startswith(("Upcoming", "Ended"))
        ]
        self.assertEqual(len(events), 1, [p["description"] for p in programs[:3]])
        return events[0]

    @staticmethod
    def _utc(*args):
        return datetime(*args, tzinfo=dt_timezone.utc)

    def test_january_event_is_upcoming_in_late_december(self):
        programs = self._generate("Game @ January 2 7:00 PM", self._utc(2026, 12, 30, 18))

        self.assertEqual(self._event(programs)["start_time"], self._utc(2027, 1, 3, 0))
        self.assertTrue(programs[0]["description"].startswith("Upcoming"))

    def test_december_event_is_ended_in_early_january(self):
        programs = self._generate("Game @ December 30 7:00 PM", self._utc(2027, 1, 1, 17))

        self.assertTrue(
            all(p["description"] == "Ended: 2026-12-30" for p in programs)
        )

    def test_new_years_eve_event_stays_tonight_after_utc_rolls_over(self):
        # 9 PM Eastern on December 31 is already January 1 in UTC.
        programs = self._generate("Game @ December 31 10:00 PM", self._utc(2027, 1, 1, 2))

        self.assertEqual(self._event(programs)["start_time"], self._utc(2027, 1, 1, 3))

    def test_two_digit_year(self):
        programs = self._generate(
            "Game @ 12/31/26 10:00 PM",
            self._utc(2026, 12, 31, 18),
            date_pattern=r"@ (?<month>\d+)/(?<day>\d+)/(?<year>\d+)",
        )

        self.assertEqual(self._event(programs)["start_time"], self._utc(2027, 1, 1, 3))

    def test_leap_day_without_a_year_uses_a_year_that_has_it(self):
        programs = self._generate("Game @ February 29 7:00 PM", self._utc(2027, 12, 28, 12))

        self.assertEqual(programs[0]["description"], "Upcoming: 2028-02-29")

    def test_impossible_date_or_time_does_not_raise(self):
        now = self._utc(2027, 6, 9, 12)
        for name in (
            "Game @ February 30 7:00 PM",
            "Game @ June 31 7:00 PM",
            "Game @ June 10 7:75 PM",
        ):
            with self.subTest(name=name):
                self.assertTrue(self._generate(name, now))

    def test_24_hour_time_with_a_redundant_pm_suffix(self):
        programs = self._generate("Game @ June 10 19:00 PM", self._utc(2027, 6, 9, 12))

        self.assertEqual(self._event(programs)["start_time"], self._utc(2027, 6, 10, 23))

    def test_date_template_without_a_date_matches_the_day_it_airs(self):
        # 9 PM Eastern on June 9, which is June 10 on a UTC server.
        programs = self._generate(
            "Game @ 10:00 PM", self._utc(2027, 6, 10, 1), date_pattern=""
        )

        event = self._event(programs)
        self.assertEqual(event["start_time"], self._utc(2027, 6, 10, 2))
        self.assertEqual(event["description"], "2027-06-09")

    def test_time_text_matches_the_block_across_clock_changes(self):
        for name, now, expected in (
            # Fall back: three real hours end at 2 AM, not 3 AM.
            ("Game @ November 1 12:00 AM", self._utc(2026, 10, 31, 12), "12 AM-2 AM"),
            # Spring forward: three real hours end at 5 AM.
            ("Game @ March 14 1:00 AM", self._utc(2027, 3, 13, 12), "1 AM-5 AM"),
            # 2:30 is skipped, so the block and the text both start at 3:30.
            ("Game @ March 14 2:30 AM", self._utc(2027, 3, 13, 12), "3:30 AM-6:30 AM"),
        ):
            with self.subTest(name=name):
                programs = self._generate(
                    name, now, description_template="{starttime}-{endtime}"
                )
                events = [
                    p for p in programs
                    if not p["description"].startswith(("Upcoming", "Ended"))
                ]
                self.assertEqual([p["description"] for p in events], [expected])

    def test_unusable_duration_falls_back_to_three_hours(self):
        now = self._utc(2027, 6, 9, 12)
        for duration in (0, -30, None, "soon", 10**12):
            with self.subTest(duration=duration):
                programs = self._generate(
                    "Game @ June 10 7:00 PM", now, program_duration=duration
                )
                event = self._event(programs)
                self.assertEqual(
                    event["end_time"] - event["start_time"], timedelta(hours=3)
                )

    def test_channels_without_a_time_have_no_gaps_or_overlaps(self):
        now = self._utc(2027, 6, 9, 10)
        for duration in (150, 420, 1000):
            # A window that starts mid-day covers the clamped first slice too.
            for lookback in (now, now + timedelta(hours=4)):
                with self.subTest(duration=duration, lookback=lookback):
                    programs = generate_custom_dummy_programs(
                        "c1",
                        "Show @",
                        now,
                        3,
                        {**self.PROPS, "program_duration": duration},
                        export_lookback=lookback,
                        clock=now,
                        # Bounds the run if the loop ever stops advancing.
                        max_programs=500,
                    )
                    self.assertEqual(programs[0]["start_time"], lookback)
                    self.assertGreaterEqual(
                        programs[-1]["end_time"], now + timedelta(days=3)
                    )
                    for earlier, later in zip(programs, programs[1:]):
                        self.assertEqual(earlier["end_time"], later["start_time"])

    def test_one_day_window_starting_mid_hour_is_covered_to_the_end(self):
        now = self._utc(2027, 6, 9, 10)
        lookback = now + timedelta(minutes=30)
        cutoff = lookback + timedelta(days=1)

        programs = generate_custom_dummy_programs(
            "c1",
            "Show @",
            now,
            1,
            self.PROPS,
            export_lookback=lookback,
            export_cutoff=cutoff,
            clock=lookback,
        )

        self.assertGreaterEqual(programs[-1]["end_time"], cutoff)


class DummyEpgXmltvIntegrationTest(OutputEndpointTestMixin, TestCase):
    """Custom dummy programmes still appear in XMLTV export (cache bypassed in tests)."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.group = ChannelGroup.objects.create(name=f"Dummy XMLTV {uuid4().hex[:8]}")
        self.profile = self._create_isolated_profile("dummy-xmltv")

    def _add_channel(self, **kwargs):
        return self._add_channel_to_profile(self.profile, self.group, **kwargs)

    def _epg_url(self, query="days=1&prev_days=0"):
        base = reverse("output:epg_endpoint", kwargs={"profile_name": self.profile.name})
        return f"{base}?{query}"

    def test_custom_dummy_emits_programmes_in_xmltv(self):
        epg_source = EPGSource.objects.create(
            name="XMLTV Dummy",
            source_type="dummy",
            custom_properties=NHL_PROPS,
        )
        epg_data = EPGData.objects.get(epg_source=epg_source)
        self._add_channel(
            channel_number=501.0,
            name="NHL 01: Washington Capitals vs Philadelphia Flyers @ August 27 07:00 PM ET",
            epg_data=epg_data,
        )

        response = self.client.get(self._epg_url())
        self.assertEqual(response.status_code, 200)
        content = _response_text(response)
        self.assertIn("<programme ", content)
        self.assertIn("Capitals", content)

    def test_custom_dummy_date_is_written_in_xmltv_form(self):
        epg_source = EPGSource.objects.create(
            name="XMLTV Dummy Date",
            source_type="dummy",
            custom_properties=NHL_PROPS,
        )
        epg_data = EPGData.objects.get(epg_source=epg_source)
        self._add_channel(
            channel_number=502.0,
            name="NHL 01: Washington Capitals vs Philadelphia Flyers @ August 27 07:00 PM ET",
            epg_data=epg_data,
        )

        content = _response_text(self.client.get(self._epg_url()))

        self.assertRegex(content, r"<date>\d{8}</date>")
        self.assertNotRegex(content, r"<date>\d{4}-\d{2}-\d{2}</date>")

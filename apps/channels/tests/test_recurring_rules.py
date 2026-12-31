from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.channels.models import Channel, RecurringRecordingRule, Recording
from apps.channels.tasks import (
    _programme_broadcast_start,
    purge_recurring_rule_impl,
    sync_recurring_rule_impl,
)
from core.models import CoreSettings


class RecurringRecordingRuleTasksTests(TestCase):
    def test_sync_recurring_rule_creates_and_purges_recordings(self):
        # sync_recurring_rule_impl interprets a rule's start_time/end_time as wall-clock
        # time in the system's configured timezone (not necessarily UTC), so build and
        # verify the expected schedule in that same timezone rather than assuming
        # get_current_timezone() is UTC. Deriving the weekday from the same shifted
        # moment used for start_time also avoids flakiness when the offset rolls over a
        # day boundary (e.g. running near midnight).
        tz = ZoneInfo(CoreSettings.get_system_time_zone())
        now_local = timezone.now().astimezone(tz)
        channel = Channel.objects.create(channel_number=1, name='Test Channel')

        future_start = now_local + timedelta(minutes=15)
        future_end = now_local + timedelta(minutes=75)
        start_time = future_start.time().replace(second=0, microsecond=0)
        end_time = future_end.time().replace(second=0, microsecond=0)

        rule = RecurringRecordingRule.objects.create(
            channel=channel,
            days_of_week=[future_start.weekday()],
            start_time=start_time,
            end_time=end_time,
        )

        created = sync_recurring_rule_impl(rule.id, drop_existing=True, horizon_days=1)
        self.assertEqual(created, 1)

        recording = Recording.objects.filter(custom_properties__rule__id=rule.id).first()
        self.assertIsNotNone(recording)
        self.assertEqual(recording.channel, channel)
        self.assertEqual(recording.custom_properties.get('rule', {}).get('id'), rule.id)

        expected_start = timezone.make_aware(
            datetime.combine(recording.start_time.astimezone(tz).date(), start_time),
            tz,
        )
        self.assertLess(abs((recording.start_time - expected_start).total_seconds()), 60)

        removed = purge_recurring_rule_impl(rule.id)
        self.assertEqual(removed, 1)
        self.assertFalse(Recording.objects.filter(custom_properties__rule__id=rule.id).exists())


class ProgrammeBroadcastStartTests(SimpleTestCase):
    def test_programme_start_without_an_offset_is_read_as_utc(self):
        result = _programme_broadcast_start(
            {"start_time": "2027-06-10T20:00:00"}, timezone.now()
        )

        self.assertEqual(result, datetime(2027, 6, 10, 20, tzinfo=dt_timezone.utc))


class RecurringRuleClockChangeTests(TestCase):
    """Rules are wall-clock times, and some nights skip or repeat an hour."""

    def setUp(self):
        self.channel = Channel.objects.create(channel_number=1, name="Clock Change")

    def _record(self, day, start, end):
        """Return the UTC (start, end) recorded for a one-night rule in New York."""
        rule = RecurringRecordingRule.objects.create(
            channel=self.channel,
            days_of_week=[day.weekday()],
            start_time=start,
            end_time=end,
            start_date=day,
            end_date=day,
        )
        now = datetime.combine(day - timedelta(days=1), time(12), tzinfo=dt_timezone.utc)
        with patch("django.utils.timezone.now", return_value=now), patch(
            "apps.channels.tasks.CoreSettings.get_system_time_zone",
            return_value="America/New_York",
        ):
            sync_recurring_rule_impl(rule.id, drop_existing=True)
        recording = Recording.objects.get(custom_properties__rule__id=rule.id)
        return tuple(
            value.astimezone(dt_timezone.utc).strftime("%H:%M")
            for value in (recording.start_time, recording.end_time)
        )

    def test_rule_in_the_skipped_hour_keeps_its_length(self):
        # Clocks jump from 2:00 to 3:00 (07:00 UTC) on March 14, 2027.
        day = date(2027, 3, 14)
        for start, end, expected in (
            (time(2, 0), time(3, 0), ("07:00", "08:00")),
            (time(2, 30), time(3, 0), ("07:30", "08:00")),
            (time(2, 30), time(3, 30), ("07:30", "08:30")),
        ):
            with self.subTest(start=start, end=end):
                self.assertEqual(self._record(day, start, end), expected)

    def test_other_rules_still_end_at_their_clock_time(self):
        for day, start, end, expected in (
            # Spans the skipped hour, so it is one real hour long.
            (date(2027, 3, 14), time(2, 0), time(4, 0), ("07:00", "08:00")),
            # Spans the repeated hour, so both passes are recorded.
            (date(2026, 11, 1), time(1, 0), time(2, 0), ("05:00", "07:00")),
            # Overnight rule on an ordinary night.
            (date(2027, 6, 10), time(23, 0), time(1, 0), ("03:00", "05:00")),
        ):
            with self.subTest(day=day, start=start, end=end):
                self.assertEqual(self._record(day, start, end), expected)

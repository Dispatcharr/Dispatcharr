"""
Tests for the Schedules Direct EPG integration.

Covers:
- EPGSource model: username field presence and help text
- EPGSource serializer: username field included in output
- fetch_schedules_direct: credential validation
- fetch_schedules_direct: SHA1 password hashing and token exchange
- fetch_schedules_direct: graceful error handling on auth failure
- fetch_schedules_direct: schedule MD5 delta, backfill, and cache invalidation
- fetch_schedules_direct: batch request retry/backoff and failure handling
- parse_schedules_direct_time: correct UTC parsing
- fetch_sd_guide_for_epg: per-channel guide fetch on map
- EPG signals: SD sources queue guide fetch when a channel is mapped
"""

import hashlib
import json
import re
import time
import unittest
from datetime import date, datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.channels.models import Channel
from apps.epg.models import EPGSource, EPGData, ProgramData, SDProgramMD5, SDScheduleMD5
from apps.epg.serializers import EPGSourceSerializer
from apps.epg.tasks import (
    _sd_backfill_schedule_dates_without_data,
    _sd_compute_schedule_changes_from_md5,
    _sd_programs_needing_metadata,
)


# ---------------------------------------------------------------------------
# Model tests
# ---------------------------------------------------------------------------

class EPGSourceUsernameFieldTests(TestCase):
    """EPGSource.username must exist, be nullable, and carry help text."""

    def test_username_field_exists(self):
        source = EPGSource.objects.create(
            name='SD Test',
            source_type='schedules_direct',
            username='testuser',
            password='testpass',
        )
        source.refresh_from_db()
        self.assertEqual(source.username, 'testuser')

    def test_username_nullable(self):
        source = EPGSource.objects.create(
            name='SD Nullable',
            source_type='schedules_direct',
        )
        source.refresh_from_db()
        self.assertIsNone(source.username)

    def test_username_help_text(self):
        field = EPGSource._meta.get_field('username')
        self.assertIn('Schedules Direct', field.help_text)


# ---------------------------------------------------------------------------
# Serializer tests
# ---------------------------------------------------------------------------

class EPGSourceSerializerSDTests(TestCase):
    """EPGSourceSerializer must include the username field."""

    def test_username_in_serializer_fields(self):
        source = EPGSource.objects.create(
            name='SD Serializer Test',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )
        request = MagicMock(user=MagicMock(is_authenticated=True, user_level=10))
        data = EPGSourceSerializer(source, context={'request': request}).data
        self.assertIn('username', data)
        self.assertEqual(data['username'], 'sduser')

    def test_password_not_in_serializer_output(self):
        source = EPGSource.objects.create(
            name='SD API Key Test',
            source_type='schedules_direct',
            password='secret',
        )
        data = EPGSourceSerializer(source).data
        self.assertNotIn('password', data)


# ---------------------------------------------------------------------------
# fetch_schedules_direct tests
# ---------------------------------------------------------------------------

class FetchSchedulesDirectCredentialTests(TestCase):
    """fetch_schedules_direct must reject sources missing credentials."""

    def _make_source(self, username=None, password=None):
        return EPGSource.objects.create(
            name='SD Cred Test',
            source_type='schedules_direct',
            username=username,
            password=password,
        )

    def test_missing_username_sets_error_status(self):
        from apps.epg.tasks import fetch_schedules_direct
        source = self._make_source(username=None, password='pass')
        fetch_schedules_direct(source)
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)

    def test_missing_password_sets_error_status(self):
        from apps.epg.tasks import fetch_schedules_direct
        source = self._make_source(username='user', password=None)
        fetch_schedules_direct(source)
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)

    def test_empty_username_sets_error_status(self):
        from apps.epg.tasks import fetch_schedules_direct
        source = self._make_source(username='   ', password='pass')
        fetch_schedules_direct(source)
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)


class FetchSchedulesDirectAuthTests(TestCase):
    """fetch_schedules_direct must SHA1-hash the password before sending."""

    @patch('apps.epg.sd_tasks.requests.post')
    @patch('apps.epg.sd_tasks.requests.get')
    def test_password_sha1_hashed_in_token_request(self, mock_get, mock_post):
        """The token POST body must contain the SHA1 hash of the plaintext password."""
        plaintext = 'mysecretpassword'
        expected_hash = hashlib.sha1(plaintext.encode('utf-8')).hexdigest()

        # Auth succeeds, status check returns empty data, lineups returns empty
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={'code': 0, 'token': 'tok123'}),
        )
        mock_get.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={}),
        )

        from apps.epg.tasks import fetch_schedules_direct
        source = EPGSource.objects.create(
            name='SD Hash Test',
            source_type='schedules_direct',
            username='sduser',
            password=plaintext,
        )

        with patch('apps.epg.sd_tasks.send_epg_update'):
            fetch_schedules_direct(source)

        # Verify the POST was called and the body contained the hash
        self.assertTrue(mock_post.called)
        call_kwargs = mock_post.call_args
        posted_json = call_kwargs[1].get('json') or call_kwargs[0][1]
        self.assertEqual(posted_json.get('password'), expected_hash)
        self.assertEqual(posted_json.get('username'), 'sduser')


class SDLineupChangesRemainingTests(TestCase):
    """Persisting changesRemaining=0 must include a midnight-UTC reset timestamp."""

    def test_save_zero_remaining_sets_reset_at(self):
        from apps.epg.api_views import EPGSourceViewSet
        from apps.epg.sd_utils import sd_next_midnight_utc

        source = EPGSource.objects.create(
            name='SD Changes Remaining',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        view = EPGSourceViewSet()
        view._save_sd_changes_remaining(source, 0)
        source.refresh_from_db()
        self.assertEqual(source.custom_properties.get('sd_changes_remaining'), 0)
        self.assertEqual(
            source.custom_properties.get('sd_changes_reset_at'),
            sd_next_midnight_utc().isoformat(),
        )

    def test_save_positive_remaining_clears_reset_at(self):
        from apps.epg.api_views import EPGSourceViewSet

        source = EPGSource.objects.create(
            name='SD Changes Unlock',
            source_type='schedules_direct',
            username='u',
            password='p',
            custom_properties={
                'sd_changes_remaining': 0,
                'sd_changes_reset_at': '2099-01-01T00:00:00+00:00',
            },
        )
        view = EPGSourceViewSet()
        view._save_sd_changes_remaining(source, 3)
        source.refresh_from_db()
        self.assertEqual(source.custom_properties.get('sd_changes_remaining'), 3)
        self.assertNotIn('sd_changes_reset_at', source.custom_properties or {})

    def test_lockout_uses_shared_save_path(self):
        from apps.epg.api_views import EPGSourceViewSet
        from apps.epg.sd_utils import sd_next_midnight_utc

        source = EPGSource.objects.create(
            name='SD Lockout',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        view = EPGSourceViewSet()
        view._save_sd_lockout(source)
        source.refresh_from_db()
        self.assertEqual(source.custom_properties.get('sd_changes_remaining'), 0)
        self.assertEqual(
            source.custom_properties.get('sd_changes_reset_at'),
            sd_next_midnight_utc().isoformat(),
        )


class SDAuthCredentialLockoutTests(TestCase):
    """4002/4003 lockouts must stop /token until credentials change or 24h."""

    def test_lockout_active_until_password_changes(self):
        from apps.epg.sd_utils import (
            sd_auth_lockout_active,
            sd_save_auth_lockout,
        )

        source = EPGSource.objects.create(
            name='SD Cred Lockout Utils',
            source_type='schedules_direct',
            username='u',
            password='old',
        )
        sd_save_auth_lockout(source, 4003, 'u', 'old')
        active, reason, code = sd_auth_lockout_active(source, 'u', 'old')
        self.assertTrue(active)
        self.assertEqual(code, 4003)
        self.assertIn('invalid username or password', reason.lower())

        active, reason, code = sd_auth_lockout_active(source, 'u', 'new')
        self.assertFalse(active)
        source.refresh_from_db()
        self.assertFalse((source.custom_properties or {}).get('sd_auth_lockout'))

    def test_lockout_clears_when_username_changes(self):
        """4003 is username or password; either field change must allow retry."""
        from apps.epg.sd_utils import (
            sd_auth_lockout_active,
            sd_save_auth_lockout,
        )

        source = EPGSource.objects.create(
            name='SD Cred Lockout Username',
            source_type='schedules_direct',
            username='olduser',
            password='samepass',
        )
        sd_save_auth_lockout(source, 4003, 'olduser', 'samepass')
        self.assertTrue(sd_auth_lockout_active(source, 'olduser', 'samepass')[0])

        active, _, _ = sd_auth_lockout_active(source, 'newuser', 'samepass')
        self.assertFalse(active)
        source.refresh_from_db()
        self.assertFalse((source.custom_properties or {}).get('sd_auth_lockout'))

    def test_lockout_expires_after_24_hours(self):
        """Auto-clear after 24h so a transient SD-side failure can retry."""
        from apps.epg.sd_utils import (
            sd_auth_lockout_active,
            sd_save_auth_lockout,
        )

        source = EPGSource.objects.create(
            name='SD Cred Lockout Expiry',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        frozen_now = timezone.now()
        with patch('apps.epg.sd_utils.timezone.now', return_value=frozen_now):
            sd_save_auth_lockout(source, 4003, 'u', 'p')
            self.assertTrue(sd_auth_lockout_active(source, 'u', 'p')[0])
            source.refresh_from_db()
            self.assertTrue(
                (source.custom_properties or {}).get('sd_auth_lockout_until')
            )

        later = frozen_now + timedelta(hours=24, seconds=1)
        with patch('apps.epg.sd_utils.timezone.now', return_value=later):
            active, _, _ = sd_auth_lockout_active(source, 'u', 'p')
        self.assertFalse(active)
        source.refresh_from_db()
        self.assertFalse((source.custom_properties or {}).get('sd_auth_lockout'))

    def test_account_expired_4001_locks_for_24_hours(self):
        from django.utils.dateparse import parse_datetime

        from apps.epg.sd_utils import (
            SD_AUTH_LOCKOUT_SECONDS,
            sd_auth_lockout_seconds_for_code,
            sd_save_auth_lockout,
        )

        self.assertEqual(sd_auth_lockout_seconds_for_code(4001), SD_AUTH_LOCKOUT_SECONDS)
        self.assertEqual(sd_auth_lockout_seconds_for_code(4004), 15 * 60)
        self.assertEqual(sd_auth_lockout_seconds_for_code(3000), 3600)

        source = EPGSource.objects.create(
            name='SD Expired Lockout',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        frozen_now = timezone.now()
        with patch('apps.epg.sd_utils.timezone.now', return_value=frozen_now):
            sd_save_auth_lockout(source, 4001, 'u', 'p')
        source.refresh_from_db()
        self.assertEqual(source.custom_properties.get('sd_auth_lockout_code'), 4001)
        until = parse_datetime(source.custom_properties['sd_auth_lockout_until'])
        self.assertAlmostEqual(
            (until - frozen_now).total_seconds(),
            24 * 3600,
            delta=2,
        )

    @patch('requests.post')
    def test_sd_authenticate_http_400_with_4003_locks_out(self, mock_post):
        """Lineup/form auth must persist lockout on HTTP 400 + code 4003."""
        import requests
        from apps.epg.api_views import EPGSourceViewSet

        mock_resp = MagicMock(
            status_code=400,
            json=MagicMock(return_value={
                'code': 4003,
                'message': 'Invalid user or password',
            }),
        )
        mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            '400 Client Error', response=mock_resp
        )
        mock_post.return_value = mock_resp

        source = EPGSource.objects.create(
            name='SD Form Auth Fail',
            source_type='schedules_direct',
            username='baduser',
            password='badpass',
        )
        view = EPGSourceViewSet()
        token, error = view._sd_authenticate(source)
        self.assertIsNone(token)
        self.assertEqual(error.status_code, 401)
        self.assertIn('invalid username or password', error.data['error'].lower())
        source.refresh_from_db()
        self.assertTrue((source.custom_properties or {}).get('sd_auth_lockout'))

        # Second call must not hit /token.
        mock_post.reset_mock()
        token, error = view._sd_authenticate(source)
        self.assertIsNone(token)
        mock_post.assert_not_called()


class FetchSchedulesDirectAuthCodeTests(TestCase):
    """Token response codes must map to idle vs error correctly."""

    @patch('apps.epg.sd_tasks.requests.post')
    def test_auth_service_offline_sets_idle_status(self, mock_post):
        """Token code 3000 (SERVICE_OFFLINE) must stop as idle, not a credential error."""
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={
                'code': 3000,
                'message': 'Server offline for maintenance.',
            }),
        )

        from apps.epg.tasks import fetch_schedules_direct
        source = EPGSource.objects.create(
            name='SD Auth Offline',
            source_type='schedules_direct',
            username='user',
            password='pass',
        )

        with patch('apps.epg.sd_tasks.send_epg_update'):
            fetch_schedules_direct(source)

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_IDLE)
        self.assertIn('offline', source.last_message.lower())

    @patch('apps.epg.sd_tasks.requests.post')
    def test_auth_failure_sets_error_status(self, mock_post):
        """A non-zero credential error code must set STATUS_ERROR on the source."""
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={
                'code': 4003,
                'message': 'Invalid username or password.',
            }),
        )

        from apps.epg.tasks import fetch_schedules_direct
        source = EPGSource.objects.create(
            name='SD Auth Fail',
            source_type='schedules_direct',
            username='baduser',
            password='badpass',
        )

        with patch('apps.epg.sd_tasks.send_epg_update'):
            fetch_schedules_direct(source)

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)
        self.assertIn('invalid username or password', source.last_message.lower())
        self.assertTrue((source.custom_properties or {}).get('sd_auth_lockout'))

    @patch('apps.epg.sd_tasks.requests.post')
    def test_auth_4003_http_400_persists_lockout_without_raise(self, mock_post):
        """HTTP 400 + JSON code 4003 must hard-stop before raise_for_status."""
        import requests

        mock_resp = MagicMock(
            status_code=400,
            json=MagicMock(return_value={
                'code': 4003,
                'message': 'Invalid user or password',
            }),
        )
        mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            '400 Client Error', response=mock_resp
        )
        mock_post.return_value = mock_resp

        from apps.epg.tasks import fetch_schedules_direct
        source = EPGSource.objects.create(
            name='SD Auth HTTP 400',
            source_type='schedules_direct',
            username='baduser',
            password='badpass',
        )

        with patch('apps.epg.sd_tasks.send_epg_update'):
            fetch_schedules_direct(source)

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)
        self.assertIn('invalid username or password', source.last_message.lower())
        self.assertTrue((source.custom_properties or {}).get('sd_auth_lockout'))
        mock_resp.raise_for_status.assert_not_called()

    @patch('apps.epg.sd_tasks.requests.post')
    def test_auth_lockout_skips_token_until_credentials_change(self, mock_post):
        """Persisted 4003 lockout must not call /token again until credentials change."""
        from apps.epg.sd_utils import sd_save_auth_lockout
        from apps.epg.tasks import fetch_schedules_direct

        source = EPGSource.objects.create(
            name='SD Auth Lockout',
            source_type='schedules_direct',
            username='baduser',
            password='badpass',
        )
        sd_save_auth_lockout(source, 4003, 'baduser', 'badpass')

        with patch('apps.epg.sd_tasks.send_epg_update'):
            fetch_schedules_direct(source)

        mock_post.assert_not_called()
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)
        self.assertIn('not retrying', source.last_message.lower())

        # Changing credentials clears the fingerprint lockout and allows /token.
        source.password = 'newpass'
        source.save(update_fields=['password'])
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={
                'code': 0,
                'token': 'new-token',
                'tokenExpires': time.time() + 86400,
            }),
            raise_for_status=MagicMock(),
        )
        with patch('apps.epg.sd_tasks.send_epg_update'), \
             patch('apps.epg.sd_tasks.requests.get') as mock_get:
            mock_get.return_value = MagicMock(
                status_code=200,
                json=MagicMock(return_value={
                    'systemStatus': [{'status': 'Offline'}],
                }),
                raise_for_status=MagicMock(),
            )
            fetch_schedules_direct(source)

        mock_post.assert_called_once()
        source.refresh_from_db()
        self.assertFalse((source.custom_properties or {}).get('sd_auth_lockout'))

    @patch('apps.epg.sd_tasks.requests.post')
    def test_auth_too_many_ips_sets_error_status(self, mock_post):
        """Code 4010 must surface a clear multi-IP message and stop."""
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={
                'code': 4010,
                'message': 'Exceeded maximum number of unique IP addresses in 24 hours.',
            }),
        )

        from apps.epg.tasks import fetch_schedules_direct
        source = EPGSource.objects.create(
            name='SD Too Many IPs',
            source_type='schedules_direct',
            username='user',
            password='pass',
        )

        with patch('apps.epg.sd_tasks.send_epg_update'):
            fetch_schedules_direct(source)

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)
        self.assertIn('unique IP', source.last_message)

    @patch('apps.epg.sd_tasks.requests.post')
    def test_network_error_sets_error_status(self, mock_post):
        """A network-level exception must set STATUS_ERROR and not crash."""
        import requests as req_lib
        mock_post.side_effect = req_lib.exceptions.ConnectionError('timeout')

        from apps.epg.tasks import fetch_schedules_direct
        source = EPGSource.objects.create(
            name='SD Network Error',
            source_type='schedules_direct',
            username='user',
            password='pass',
        )

        with patch('apps.epg.sd_tasks.send_epg_update'):
            fetch_schedules_direct(source)  # Must not raise

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)


class FetchSchedulesDirectSystemStatusTests(TestCase):
    """
    SD /status systemStatus must tolerate documented objects and bare strings.

    Observed responses have included an empty string entry. Blank or missing
    status continues the refresh; Offline still stops before lineups.
    """

    def _fetch_with_status(self, payload):
        from apps.epg.sd_tasks import fetch_schedules_direct

        source = EPGSource.objects.create(
            name=f'SD Status {EPGSource.objects.count()}',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )
        auth = MagicMock(ok=True, debug_rejected=False, token='test-token')
        status_response = MagicMock(
            status_code=200, json=MagicMock(return_value=payload),
        )
        lineups_response = MagicMock(
            status_code=200, json=MagicMock(return_value={'lineups': []}),
        )
        with patch('apps.epg.sd_tasks.sd_obtain_token', return_value=auth), \
             patch('apps.epg.sd_tasks.sd_authorized_request') as request, \
             patch('apps.epg.sd_tasks.send_epg_update') as update:
            request.side_effect = [
                (status_response, 'test-token'),
                (lineups_response, 'test-token'),
            ]
            fetch_schedules_direct(source, stations_only=True)

        source.refresh_from_db()
        return source, request, update

    def test_blank_and_online_statuses_continue_to_lineups(self):
        # Includes the observed empty-string shape plus documented objects.
        payloads = [
            {'systemStatus': ['']},
            {'systemStatus': ['Online']},
            {'systemStatus': [{'status': 'Online'}]},
            {'systemStatus': []},
            {},
            {'systemStatus': None},
            {'systemStatus': 'Online'},
            {'systemStatus': [None, {}, 123, '  ']},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                source, request, _ = self._fetch_with_status(payload)
                self.assertEqual(request.call_count, 2)
                self.assertTrue(request.call_args.args[1].endswith('/lineups'))
                self.assertEqual(source.status, EPGSource.STATUS_IDLE)
                self.assertIn('No lineups configured', source.last_message)

    def test_offline_status_stops_before_lineups(self):
        payloads = [
            {'systemStatus': ['Offline']},
            {'systemStatus': [{'status': 'Offline'}]},
            {'systemStatus': [' offline ']},
            {'systemStatus': 'Offline'},
            {'systemStatus': ['', 'Online', {'status': 'Offline'}]},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                source, request, update = self._fetch_with_status(payload)
                request.assert_called_once()
                self.assertTrue(request.call_args.args[1].endswith('/status'))
                self.assertEqual(source.status, EPGSource.STATUS_IDLE)
                self.assertIn('Do not retry for at least 1 hour', source.last_message)
                update.assert_called_with(
                    source.id, 'refresh', 100, status='idle',
                    message=source.last_message,
                )


class FetchSchedulesDirectStationsOnlyTests(TestCase):
    """stations_only fetch must signal channel parsing completion to the frontend."""

    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_stations_only_sends_parsing_channels_complete(
        self, mock_post, mock_get, mock_send_epg_update
    ):
        from apps.epg.tasks import fetch_schedules_direct

        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={'code': 0, 'token': 'tok123'}),
        )

        def get_side_effect(url, **kwargs):
            if url.endswith('/status'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'systemStatus': [{'status': 'Online'}]}),
                )
            if url.endswith('/lineups'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={
                        'lineups': [{'lineupID': 'USA-TEST-X'}],
                    }),
                )
            if '/lineups/USA-TEST-X' in url:
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={
                        'stations': [{
                            'stationID': '10001',
                            'name': 'Test Station',
                            'callsign': 'TEST',
                        }],
                    }),
                )
            raise AssertionError(f'Unexpected GET URL: {url}')

        mock_get.side_effect = get_side_effect

        source = EPGSource.objects.create(
            name='SD Stations Only',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )

        fetch_schedules_direct(source, stations_only=True)

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_SUCCESS)
        self.assertEqual(EPGData.objects.filter(epg_source=source).count(), 1)

        parsing_channel_complete = [
            c
            for c in mock_send_epg_update.call_args_list
            if c[0][1] == 'parsing_channels' and c[0][2] == 100
        ]
        self.assertEqual(len(parsing_channel_complete), 1)
        complete_call = parsing_channel_complete[0]
        self.assertEqual(complete_call[0][0], source.id)
        self.assertEqual(complete_call[1]['status'], 'success')
        self.assertEqual(complete_call[1]['channels_count'], 1)


# ---------------------------------------------------------------------------
# Schedule MD5 delta, backfill, and cache tests
# ---------------------------------------------------------------------------

class SDScheduleMd5DeltaTests(TestCase):
    """Pure-function tests for schedule MD5 comparison."""

    DATE_LIST = ['2026-06-11', '2026-06-12', '2026-06-13']

    def test_detects_changed_md5(self):
        server_md5s = {
            ('10001', '2026-06-11'): {'md5': 'abc', 'last_modified': ''},
            ('10001', '2026-06-12'): {'md5': 'def', 'last_modified': ''},
        }
        cached_md5s = {
            ('10001', '2026-06-11'): 'abc',
            ('10001', '2026-06-12'): 'old',
        }
        changed = _sd_compute_schedule_changes_from_md5(
            server_md5s, cached_md5s, self.DATE_LIST,
        )
        self.assertEqual(changed['10001'], ['2026-06-12'])

    def test_missing_cache_treated_as_changed(self):
        server_md5s = {
            ('10001', '2026-06-11'): {'md5': 'abc', 'last_modified': ''},
        }
        changed = _sd_compute_schedule_changes_from_md5(server_md5s, {}, self.DATE_LIST)
        self.assertEqual(changed['10001'], ['2026-06-11'])

    def test_ignores_dates_outside_fetch_window(self):
        server_md5s = {
            ('10001', '2026-06-01'): {'md5': 'abc', 'last_modified': ''},
        }
        changed = _sd_compute_schedule_changes_from_md5(server_md5s, {}, self.DATE_LIST)
        self.assertEqual(changed, {})


class SDScheduleBackfillTests(TestCase):
    """Backfill must fix stale-cache gaps without re-fetching empty cached days."""

    DATE_LIST = ['2026-06-11', '2026-06-12', '2026-06-13']
    EPG_ID = 42
    EPG_ID_MAP = {'10001': 42}

    def _server_md5s(self):
        return {
            (sid, ds): {'md5': 'hash', 'last_modified': ''}
            for sid in ('10001', '10002')
            for ds in self.DATE_LIST
        }

    def test_backfills_when_no_cache_and_no_program_data(self):
        changed = {}
        count = _sd_backfill_schedule_dates_without_data(
            changed,
            self._server_md5s(),
            self.DATE_LIST,
            ['10001'],
            self.EPG_ID_MAP,
            set(),
            {},
            {'10001'},
        )
        self.assertEqual(count, 3)
        self.assertEqual(len(changed['10001']), 3)

    def test_stale_cache_ignored_when_station_has_zero_program_data(self):
        """Newly mapped channel: stale MD5 cache must not block backfill."""
        changed = {}
        cached_md5s = {
            (sid, ds): 'hash'
            for sid in ('10001',)
            for ds in self.DATE_LIST
        }
        count = _sd_backfill_schedule_dates_without_data(
            changed,
            self._server_md5s(),
            self.DATE_LIST,
            ['10001'],
            self.EPG_ID_MAP,
            set(),
            cached_md5s,
            {'10001'},
        )
        self.assertEqual(count, 3)
        self.assertEqual(len(changed['10001']), 3)

    def test_skips_cached_empty_day_when_station_has_other_program_data(self):
        """Legitimately empty schedule day must not be re-fetched every refresh."""
        changed = {}
        cached_md5s = {('10001', '2026-06-12'): 'hash'}
        dates_with_data = {(self.EPG_ID, date(2026, 6, 11))}
        count = _sd_backfill_schedule_dates_without_data(
            changed,
            self._server_md5s(),
            self.DATE_LIST,
            ['10001'],
            self.EPG_ID_MAP,
            dates_with_data,
            cached_md5s,
            set(),
        )
        self.assertEqual(count, 1)
        self.assertEqual(changed['10001'], ['2026-06-13'])

    def test_does_not_duplicate_dates_already_marked_changed(self):
        changed = {'10001': ['2026-06-11']}
        count = _sd_backfill_schedule_dates_without_data(
            changed,
            self._server_md5s(),
            self.DATE_LIST,
            ['10001'],
            self.EPG_ID_MAP,
            set(),
            {},
            {'10001'},
        )
        self.assertEqual(count, 2)
        self.assertEqual(sorted(changed['10001']), self.DATE_LIST)


class SDGuideHistoryTests(TestCase):
    """SD keeps ended programmes for the guide-history window and prunes the rest."""

    def setUp(self):
        self.source = EPGSource.objects.create(
            name='SD History', source_type='schedules_direct'
        )
        self.now = timezone.now().replace(microsecond=0)
        self.epg = EPGData.objects.create(
            epg_source=self.source, tvg_id='10001', name='10001'
        )

    def _program(self, *, ended_days_ago, title):
        end = self.now - timedelta(days=ended_days_ago)
        return ProgramData.objects.create(
            epg=self.epg,
            tvg_id='10001',
            title=title,
            start_time=end - timedelta(hours=1),
            end_time=end,
        )

    def test_prune_keeps_the_default_one_day_of_history(self):
        from apps.epg.sd_tasks import _sd_prune_ended_programmes

        self._program(ended_days_ago=0.5, title='Recent')
        self._program(ended_days_ago=3, title='Old')

        deleted = _sd_prune_ended_programmes([self.epg.id])

        self.assertEqual(deleted, 1)
        self.assertEqual(
            list(ProgramData.objects.filter(epg=self.epg).values_list('title', flat=True)),
            ['Recent'],
        )

    def test_prune_keeps_catchup_days_of_history(self):
        from apps.epg.sd_tasks import _sd_prune_ended_programmes

        Channel.objects.create(
            channel_number=1, name='SD Catchup', epg_data=self.epg,
            is_catchup=True, catchup_days=5,
        )
        self._program(ended_days_ago=3, title='Within catch-up')
        self._program(ended_days_ago=8, title='Past catch-up')

        _sd_prune_ended_programmes([self.epg.id])

        self.assertEqual(
            list(ProgramData.objects.filter(epg=self.epg).values_list('title', flat=True)),
            ['Within catch-up'],
        )

    def test_station_with_only_old_rows_counts_as_empty(self):
        from apps.epg.sd_tasks import _sd_stations_without_current_data

        self._program(ended_days_ago=1, title='Yesterday')
        window_start = self.now.replace(hour=0, minute=0, second=0)

        empty = _sd_stations_without_current_data(
            [self.epg.id], {'10001'}, window_start
        )

        self.assertEqual(empty, {'10001'})

    def test_station_with_a_current_row_is_not_empty(self):
        from apps.epg.sd_tasks import _sd_stations_without_current_data

        ProgramData.objects.create(
            epg=self.epg,
            tvg_id='10001',
            title='Tonight',
            start_time=self.now,
            end_time=self.now + timedelta(hours=1),
        )
        window_start = self.now.replace(hour=0, minute=0, second=0)

        empty = _sd_stations_without_current_data(
            [self.epg.id], {'10001'}, window_start
        )

        self.assertEqual(empty, set())


class SDProgramMetadataDeltaTests(TestCase):
    def test_fetches_when_md5_changed(self):
        needed = _sd_programs_needing_metadata(
            {'EP0001'},
            {'EP0001': 'new'},
            {'EP0001': 'old'},
            {'EP0001'},
        )
        self.assertEqual(needed, {'EP0001'})

    def test_fetches_when_no_local_program_data(self):
        needed = _sd_programs_needing_metadata(
            {'EP0001', 'EP0002'},
            {'EP0001': 'same', 'EP0002': 'same'},
            {'EP0001': 'same', 'EP0002': 'same'},
            {'EP0001'},
        )
        self.assertEqual(needed, {'EP0002'})

    def test_skips_when_md5_matches_and_program_data_exists(self):
        needed = _sd_programs_needing_metadata(
            {'EP0001'},
            {'EP0001': 'same'},
            {'EP0001': 'same'},
            {'EP0001'},
        )
        self.assertEqual(needed, set())


class SDScheduleDeltaIntegrationTests(TestCase):
    """DB-backed tests for cache pruning and mapped-only MD5 API calls."""

    MAPPED_STATION = '10001'
    UNMAPPED_STATION = '10002'

    def _make_sd_source(self):
        return EPGSource.objects.create(
            name='SD Integration',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )

    def _lineup_get_side_effect(self, url, **kwargs):
        if url.endswith('/status'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'systemStatus': [{'status': 'Online'}]}),
            )
        if url.endswith('/lineups'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'lineups': [{'lineupID': 'USA-TEST-X'}]}),
            )
        if '/lineups/USA-TEST-X' in url:
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={
                    'stations': [
                        {
                            'stationID': self.MAPPED_STATION,
                            'name': 'Mapped Station',
                            'callsign': 'MAP',
                        },
                        {
                            'stationID': self.UNMAPPED_STATION,
                            'name': 'Unmapped Station',
                            'callsign': 'UNM',
                        },
                    ],
                }),
            )
        raise AssertionError(f'Unexpected GET URL: {url}')

    def _build_date_list(self, days=3):
        today = date.today()
        return [(today + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(days)]

    def _seed_full_window_program_data(self, epg, days=3):
        today = date.today()
        for i in range(days):
            day = today + timedelta(days=i)
            start = datetime(day.year, day.month, day.day, 12, 0, tzinfo=dt_timezone.utc)
            ProgramData.objects.create(
                epg=epg,
                start_time=start,
                end_time=start + timedelta(hours=1),
                title='Show',
                tvg_id=epg.tvg_id,
            )

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_md5_api_only_requests_mapped_stations(
        self, mock_post, mock_get, mock_send_epg_update,
    ):
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        self._seed_full_window_program_data(mapped_epg, days=3)

        today = date.today()
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-{ds}',
                last_modified=timezone.now(),
            )
        SDScheduleMD5.objects.create(
            epg_source=source,
            station_id=self.UNMAPPED_STATION,
            date=today,
            md5='unmapped-stale',
            last_modified=timezone.now(),
        )

        mock_get.side_effect = self._lineup_get_side_effect

        md5_response_payload = {
            self.MAPPED_STATION: {
                ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                for ds in date_list
            },
        }

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'code': 0, 'token': 'tok'}),
                )
            if url.endswith('/schedules/md5'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=md5_response_payload),
                )
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        md5_calls = [c for c in mock_post.call_args_list if c[0][0].endswith('/schedules/md5')]
        self.assertEqual(len(md5_calls), 1)
        request_body = md5_calls[0][1]['json']
        station_ids_in_request = {entry['stationID'] for entry in request_body}
        self.assertEqual(station_ids_in_request, {self.MAPPED_STATION})

        self.assertFalse(
            SDScheduleMD5.objects.filter(
                epg_source=source,
                station_id=self.UNMAPPED_STATION,
            ).exists()
        )

        schedule_calls = [c for c in mock_post.call_args_list if c[0][0].endswith('/schedules')]
        self.assertEqual(len(schedule_calls), 0)

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_SUCCESS)

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.output.streaming_chunk_cache.invalidate_epg_chunk_cache')
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_no_schedule_changes_invalidates_xmltv_chunk_cache(
        self, mock_post, mock_get, mock_send_epg_update, mock_invalidate_epg,
    ):
        """SD refresh must drop /output/epg cache even when schedules are unchanged.

        Post-refresh pruning and poster updates can still change ProgramData /
        exported icons; without invalidation clients keep a stale XMLTV file
        for up to the chunk-cache TTL while the in-app guide is already current.
        """
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        self._seed_full_window_program_data(mapped_epg, days=3)

        today = date.today()
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-{ds}',
                last_modified=timezone.now(),
            )

        mock_get.side_effect = self._lineup_get_side_effect
        md5_response_payload = {
            self.MAPPED_STATION: {
                ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                for ds in date_list
            },
        }

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'code': 0, 'token': 'tok'}),
                )
            if url.endswith('/schedules/md5'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=md5_response_payload),
                )
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        mock_invalidate_epg.assert_called()
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_SUCCESS)

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_newly_mapped_station_fetches_despite_stale_cache(
        self, mock_post, mock_get, mock_send_epg_update,
    ):
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        today = date.today()
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-{ds}',
                last_modified=timezone.now(),
            )

        mock_get.side_effect = self._lineup_get_side_effect

        schedule_payload = [{
            'stationID': self.MAPPED_STATION,
            'metadata': {'startDate': date_list[0], 'md5': 'md5-' + date_list[0], 'modified': '2026-06-11T00:00:00Z'},
            'programs': [{
                'programID': 'EP000000000001',
                'airDateTime': f'{date_list[0]}T12:00:00Z',
                'duration': 3600,
                'md5': 'prog-md5-1',
            }],
        }]
        program_payload = [{
            'programID': 'EP000000000001',
            'titles': [{'title120': 'Test Show'}],
        }]

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'code': 0, 'token': 'tok'}),
                )
            if url.endswith('/schedules/md5'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={
                        self.MAPPED_STATION: {
                            ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                            for ds in date_list
                        },
                    }),
                )
            if url.endswith('/schedules'):
                return MagicMock(status_code=200, json=MagicMock(return_value=schedule_payload))
            if url.endswith('/programs'):
                return MagicMock(status_code=200, json=MagicMock(return_value=program_payload))
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        schedule_calls = [c for c in mock_post.call_args_list if c[0][0].endswith('/schedules')]
        self.assertGreaterEqual(len(schedule_calls), 1)
        self.assertEqual(
            ProgramData.objects.filter(epg=mapped_epg).count(),
            1,
        )

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_orphan_program_data_removed_on_post_refresh(
        self, mock_post, mock_get, mock_send_epg_update,
    ):
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        orphan_epg = EPGData.objects.create(
            tvg_id=self.UNMAPPED_STATION,
            name='Orphan',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        self._seed_full_window_program_data(mapped_epg, days=3)

        start = timezone.now()
        ProgramData.objects.create(
            epg=orphan_epg,
            start_time=start,
            end_time=start + timedelta(hours=1),
            title='Orphan Show',
            tvg_id=orphan_epg.tvg_id,
        )

        today = date.today()
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-{ds}',
                last_modified=timezone.now(),
            )

        mock_get.side_effect = self._lineup_get_side_effect

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'code': 0, 'token': 'tok'}),
                )
            if url.endswith('/schedules/md5'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={
                        self.MAPPED_STATION: {
                            ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                            for ds in date_list
                        },
                    }),
                )
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        self.assertFalse(ProgramData.objects.filter(epg=orphan_epg).exists())

    def test_stale_program_md5_fetched_when_no_program_data(self):
        programs_with_data = set()
        needed = _sd_programs_needing_metadata(
            {'EP0001'},
            {'EP0001': 'cached-md5'},
            {'EP0001': 'cached-md5'},
            programs_with_data,
        )
        self.assertEqual(needed, {'EP0001'})

    def test_shared_program_skips_metadata_when_cached(self):
        needed = _sd_programs_needing_metadata(
            {'EP0001'},
            {'EP0001': 'cached-md5'},
            {'EP0001': 'cached-md5'},
            {'EP0001'},
        )
        self.assertEqual(needed, set())

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_cached_program_applies_per_slot_airing_flags(
        self, mock_post, mock_get, mock_send_epg_update,
    ):
        """Cached program metadata must not carry another slot's airing flags."""
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        today = date.today()
        pid = 'EP062700991016'
        prog_md5 = 'prog-md5-stable'

        prior_start = datetime(
            today.year, today.month, today.day, 4, 30, tzinfo=dt_timezone.utc,
        )
        ProgramData.objects.create(
            epg=mapped_epg,
            start_time=prior_start,
            end_time=prior_start + timedelta(hours=3),
            title='College Football: California at SMU',
            description='ACC Network game',
            tvg_id=self.MAPPED_STATION,
            program_id=pid,
            custom_properties={
                'live': True,
                'new': True,
                'categories': ['Sports', 'Football'],
            },
        )
        SDProgramMD5.objects.create(
            epg_source=source,
            program_id=pid,
            md5=prog_md5,
        )
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-old-{ds}' if i == 0 else f'md5-{ds}',
                last_modified=timezone.now(),
            )

        mock_get.side_effect = self._lineup_get_side_effect

        schedule_payload = [{
            'stationID': self.MAPPED_STATION,
            'metadata': {
                'startDate': date_list[0],
                'md5': f'md5-{date_list[0]}',
                'modified': '2026-06-11T00:00:00Z',
            },
            'programs': [
                {
                    'programID': pid,
                    'airDateTime': f'{date_list[0]}T00:00:00Z',
                    'duration': 3600,
                    'md5': prog_md5,
                    'liveTapeDelay': 'Live',
                    'new': True,
                },
                {
                    'programID': pid,
                    'airDateTime': f'{date_list[0]}T04:30:00Z',
                    'duration': 10800,
                    'md5': prog_md5,
                    'repeat': True,
                },
            ],
        }]

        programs_calls = []

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'code': 0, 'token': 'tok'}),
                )
            if url.endswith('/schedules/md5'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={
                        self.MAPPED_STATION: {
                            ds: {
                                'code': 0,
                                'md5': f'md5-{ds}',
                                'lastModified': '2026-06-11T00:00:00Z',
                            }
                            for ds in date_list
                        },
                    }),
                )
            if url.endswith('/schedules'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=schedule_payload),
                )
            if url.endswith('/programs'):
                programs_calls.append(kwargs.get('json'))
                raise AssertionError(
                    'Unchanged program MD5 must not re-fetch /programs'
                )
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        self.assertEqual(programs_calls, [])
        rows = list(
            ProgramData.objects.filter(epg=mapped_epg, program_id=pid)
            .order_by('start_time')
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].title, 'College Football: California at SMU')
        self.assertEqual(rows[1].title, 'College Football: California at SMU')

        live_props = rows[0].custom_properties or {}
        repeat_props = rows[1].custom_properties or {}
        self.assertTrue(live_props.get('live'))
        self.assertTrue(live_props.get('new'))
        self.assertFalse(live_props.get('previously_shown'))
        self.assertEqual(live_props.get('categories'), ['Sports', 'Football'])

        self.assertTrue(repeat_props.get('previously_shown'))
        self.assertFalse(repeat_props.get('live'))
        self.assertFalse(repeat_props.get('new'))
        self.assertEqual(repeat_props.get('categories'), ['Sports', 'Football'])


# ---------------------------------------------------------------------------
# Batch request retry/backoff and failure handling
# ---------------------------------------------------------------------------

class SDBatchFailureHandlingTests(TestCase):
    """
    _sd_req_with_retry must retry transient failures (network errors and SD's
    own embedded JSON error codes on HTTP 200), and a batch that still fails
    after retries must not be mistaken for "nothing changed" or silently
    produce placeholder guide data.
    """

    MAPPED_STATION = '10001'

    def _make_sd_source(self):
        return EPGSource.objects.create(
            name='SD Batch Failure',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )

    def _lineup_get_side_effect(self, url, **kwargs):
        if url.endswith('/status'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'systemStatus': [{'status': 'Online'}]}),
            )
        if url.endswith('/lineups'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'lineups': [{'lineupID': 'USA-TEST-X'}]}),
            )
        if '/lineups/USA-TEST-X' in url:
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={
                    'stations': [{
                        'stationID': self.MAPPED_STATION,
                        'name': 'Mapped Station',
                        'callsign': 'MAP',
                    }],
                }),
            )
        raise AssertionError(f'Unexpected GET URL: {url}')

    def _build_date_list(self, days=3):
        today = date.today()
        return [(today + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(days)]

    def _seed_full_window_program_data(self, epg, days=3):
        today = date.today()
        for i in range(days):
            day = today + timedelta(days=i)
            start = datetime(day.year, day.month, day.day, 12, 0, tzinfo=dt_timezone.utc)
            ProgramData.objects.create(
                epg=epg,
                start_time=start,
                end_time=start + timedelta(hours=1),
                title='Show',
                tvg_id=epg.tvg_id,
            )

    @staticmethod
    def _json_mock(payload, status_code=200):
        """A response mock that both response.json() and sd_parse_response_payload
        (which sniffs Content-Type/body to decide whether to look for an
        embedded SD error code) will recognize as a real JSON body."""
        return MagicMock(
            status_code=status_code,
            json=MagicMock(return_value=payload),
            content=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.time.sleep')
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_md5_fetch_failure_sets_error_instead_of_false_success(
        self, mock_post, mock_get, mock_send_epg_update, mock_sleep,
    ):
        """Every /schedules/md5 attempt failing must not fall through to the
        "no schedule changes detected" success path."""
        import requests as req_lib
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)
        mock_get.side_effect = self._lineup_get_side_effect

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return self._json_mock({'code': 0, 'token': 'tok'})
            if url.endswith('/schedules/md5'):
                raise req_lib.exceptions.ConnectionError('SD unreachable')
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        md5_calls = [c for c in mock_post.call_args_list if c[0][0].endswith('/schedules/md5')]
        self.assertEqual(len(md5_calls), 3)  # retried twice, then gave up

        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)
        self.assertIn('not refreshed this cycle', source.last_message.lower())

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.time.sleep')
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_md5_fetch_retries_and_recovers_from_transient_errors(
        self, mock_post, mock_get, mock_send_epg_update, mock_sleep,
    ):
        """A blip on the first two attempts must not fail the refresh if the
        third attempt succeeds."""
        import requests as req_lib
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        self._seed_full_window_program_data(mapped_epg, days=3)
        today = date.today()
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-{ds}',
                last_modified=timezone.now(),
            )
        mock_get.side_effect = self._lineup_get_side_effect

        md5_attempts = {'count': 0}
        good_payload = {
            self.MAPPED_STATION: {
                ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                for ds in date_list
            },
        }

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return self._json_mock({'code': 0, 'token': 'tok'})
            if url.endswith('/schedules/md5'):
                md5_attempts['count'] += 1
                if md5_attempts['count'] < 3:
                    raise req_lib.exceptions.ConnectionError('transient blip')
                return self._json_mock(good_payload)
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        self.assertEqual(md5_attempts['count'], 3)
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_SUCCESS)

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.time.sleep')
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_md5_embedded_service_offline_code_retries_then_succeeds(
        self, mock_post, mock_get, mock_send_epg_update, mock_sleep,
    ):
        """SD's embedded {"code": 3000} (SERVICE_OFFLINE) on an HTTP 200
        response must be retried like a network error, not treated as data."""
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        self._seed_full_window_program_data(mapped_epg, days=3)
        today = date.today()
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-{ds}',
                last_modified=timezone.now(),
            )
        mock_get.side_effect = self._lineup_get_side_effect

        md5_attempts = {'count': 0}
        good_payload = {
            self.MAPPED_STATION: {
                ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                for ds in date_list
            },
        }

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return self._json_mock({'code': 0, 'token': 'tok'})
            if url.endswith('/schedules/md5'):
                md5_attempts['count'] += 1
                if md5_attempts['count'] < 3:
                    return self._json_mock({
                        'code': 3000,
                        'message': 'Server offline for maintenance.',
                    })
                return self._json_mock(good_payload)
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        self.assertEqual(md5_attempts['count'], 3)
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_SUCCESS)

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.time.sleep')
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_md5_embedded_non_retryable_code_fails_without_extra_attempts(
        self, mock_post, mock_get, mock_send_epg_update, mock_sleep,
    ):
        """A non-soft embedded error code (e.g. 4001 ACCOUNT_EXPIRED) must not
        waste retries, retrying it won't fix an account problem."""
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)
        mock_get.side_effect = self._lineup_get_side_effect

        md5_attempts = {'count': 0}

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return self._json_mock({'code': 0, 'token': 'tok'})
            if url.endswith('/schedules/md5'):
                md5_attempts['count'] += 1
                return self._json_mock({'code': 4001, 'message': 'Account expired.'})
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        self.assertEqual(md5_attempts['count'], 1)
        source.refresh_from_db()
        self.assertEqual(source.status, EPGSource.STATUS_ERROR)

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.time.sleep')
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_program_metadata_failure_skips_row_instead_of_placeholder(
        self, mock_post, mock_get, mock_send_epg_update, mock_sleep,
    ):
        """A /programs batch that fails for a brand-new program (no prior
        ProgramData to fall back on) must not write a "No Title" placeholder."""
        import requests as req_lib
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        mock_get.side_effect = self._lineup_get_side_effect

        schedule_payload = [{
            'stationID': self.MAPPED_STATION,
            'metadata': {
                'startDate': date_list[0],
                'md5': 'md5-' + date_list[0],
                'modified': '2026-06-11T00:00:00Z',
            },
            'programs': [{
                'programID': 'EP000000000099',
                'airDateTime': f'{date_list[0]}T12:00:00Z',
                'duration': 3600,
                'md5': 'prog-md5-99',
            }],
        }]

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return self._json_mock({'code': 0, 'token': 'tok'})
            if url.endswith('/schedules/md5'):
                return self._json_mock({
                    self.MAPPED_STATION: {
                        ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                        for ds in date_list
                    },
                })
            if url.endswith('/schedules'):
                return self._json_mock(schedule_payload)
            if url.endswith('/programs'):
                raise req_lib.exceptions.ConnectionError('SD unreachable')
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, force=True)

        self.assertEqual(ProgramData.objects.filter(epg=mapped_epg).count(), 0)
        self.assertFalse(
            ProgramData.objects.filter(epg=mapped_epg, title='No Title').exists()
        )


# ---------------------------------------------------------------------------
# parse_schedules_direct_time tests
# ---------------------------------------------------------------------------

class ParseSchedulesDirectTimeTests(TestCase):
    """parse_schedules_direct_time must parse SD ISO timestamps to UTC-aware datetimes."""

    def test_parses_valid_timestamp(self):
        from apps.epg.tasks import parse_schedules_direct_time
        result = parse_schedules_direct_time('2026-05-16T20:00:00Z')
        self.assertEqual(result.year, 2026)
        self.assertEqual(result.month, 5)
        self.assertEqual(result.day, 16)
        self.assertEqual(result.hour, 20)
        self.assertIsNotNone(result.tzinfo)

    def test_result_is_utc_aware(self):
        from apps.epg.tasks import parse_schedules_direct_time
        result = parse_schedules_direct_time('2026-01-01T00:00:00Z')
        # Should be timezone-aware
        self.assertIsNotNone(result.tzinfo)

    def test_raises_on_invalid_format(self):
        from apps.epg.tasks import parse_schedules_direct_time
        with self.assertRaises(Exception):
            parse_schedules_direct_time('not-a-timestamp')


# ---------------------------------------------------------------------------
# dispatch_program_refresh_for_epg_ids tests
# ---------------------------------------------------------------------------

class SDDispatchProgramRefreshTests(TestCase):
    """Bulk SD assignment should batch guide fetches above the threshold."""

    STATION = '10001'

    def _make_sd_source(self):
        return EPGSource.objects.create(
            name='SD Dispatch Test',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )

    def _make_xml_source(self):
        return EPGSource.objects.create(
            name='XML Dispatch Test',
            source_type='xmltv',
            url='http://example.com/epg.xml',
        )

    @patch('apps.epg.sd_tasks.fetch_sd_mapped_guide_batch.delay')
    @patch('apps.epg.tasks.parse_programs_for_tvg_id.delay')
    def test_xmltv_still_uses_parse_programs_per_id(
        self, mock_parse_delay, mock_batch_delay,
    ):
        from apps.epg.tasks import dispatch_program_refresh_for_epg_ids

        xml_source = self._make_xml_source()
        epg = EPGData.objects.create(
            tvg_id='xml-1',
            name='XML Channel',
            epg_source=xml_source,
        )

        count = dispatch_program_refresh_for_epg_ids({epg.id})

        self.assertEqual(count, 1)
        mock_parse_delay.assert_called_once_with(epg.id)
        mock_batch_delay.assert_not_called()

    @patch('apps.epg.sd_tasks.fetch_sd_mapped_guide_batch.delay')
    @patch('apps.epg.tasks.parse_programs_for_tvg_id.delay')
    def test_sd_below_threshold_uses_per_epg_tasks(
        self, mock_parse_delay, mock_batch_delay,
    ):
        from apps.epg.tasks import dispatch_program_refresh_for_epg_ids

        source = self._make_sd_source()
        epgs = [
            EPGData.objects.create(
                tvg_id=f'{self.STATION}{i}',
                name=f'Station {i}',
                epg_source=source,
            )
            for i in range(2)
        ]

        count = dispatch_program_refresh_for_epg_ids({e.id for e in epgs})

        self.assertEqual(count, 2)
        self.assertEqual(mock_parse_delay.call_count, 2)
        mock_batch_delay.assert_not_called()

    @patch('apps.epg.sd_tasks.fetch_sd_mapped_guide_batch.delay')
    @patch('apps.epg.tasks.parse_programs_for_tvg_id.delay')
    def test_sd_at_threshold_uses_batched_fetch(
        self, mock_parse_delay, mock_batch_delay,
    ):
        from apps.epg.tasks import dispatch_program_refresh_for_epg_ids

        source = self._make_sd_source()
        epgs = [
            EPGData.objects.create(
                tvg_id=f'{self.STATION}{i}',
                name=f'Station {i}',
                epg_source=source,
            )
            for i in range(3)
        ]

        count = dispatch_program_refresh_for_epg_ids({e.id for e in epgs})

        self.assertEqual(count, 1)
        mock_batch_delay.assert_called_once_with(source.id)
        mock_parse_delay.assert_not_called()

    @patch('apps.epg.sd_tasks.fetch_sd_mapped_guide_batch.delay')
    @patch('apps.epg.tasks.parse_programs_for_tvg_id.delay')
    def test_sd_skips_when_program_data_exists(
        self, mock_parse_delay, mock_batch_delay,
    ):
        from apps.epg.tasks import dispatch_program_refresh_for_epg_ids

        source = self._make_sd_source()
        epg = EPGData.objects.create(
            tvg_id=self.STATION,
            name='Has Data',
            epg_source=source,
        )
        start = timezone.now()
        ProgramData.objects.create(
            epg=epg,
            start_time=start,
            end_time=start + timedelta(hours=1),
            title='Show',
            tvg_id=epg.tvg_id,
        )

        count = dispatch_program_refresh_for_epg_ids({epg.id})

        self.assertEqual(count, 0)
        mock_parse_delay.assert_not_called()
        mock_batch_delay.assert_not_called()


class SDGuideFetchCoordinationTests(TestCase):
    """Batch and single-EPG SD fetches coordinate via locks and deferred retries."""

    STATION = '10001'

    def _make_sd_source(self):
        return EPGSource.objects.create(
            name='SD Coordination',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )

    @patch('apps.epg.sd_tasks.fetch_schedules_direct')
    @patch('apps.epg.sd_tasks.acquire_task_lock', return_value=False)
    @patch('apps.epg.sd_tasks.fetch_sd_mapped_guide_batch.apply_async')
    def test_batch_fetch_defers_when_lock_held(
        self, mock_apply_async, mock_acquire, mock_fetch,
    ):
        from apps.epg.tasks import (
            fetch_sd_mapped_guide_batch,
            SD_MAPPED_GUIDE_BATCH_DEFER_SECONDS,
        )

        source = self._make_sd_source()
        result = fetch_sd_mapped_guide_batch(source.id)

        self.assertEqual(result, 'Deferred - batch already in progress')
        mock_apply_async.assert_called_once_with(
            args=[source.id],
            kwargs={'force': False, '_defer_retry': 1},
            countdown=SD_MAPPED_GUIDE_BATCH_DEFER_SECONDS,
        )
        mock_fetch.assert_not_called()

    @patch('apps.epg.sd_tasks.fetch_schedules_direct')
    @patch('apps.epg.sd_tasks.acquire_task_lock', return_value=False)
    @patch('apps.epg.sd_tasks.fetch_sd_mapped_guide_batch.apply_async')
    def test_batch_fetch_stops_after_max_defer_retries(
        self, mock_apply_async, mock_acquire, mock_fetch,
    ):
        from apps.epg.tasks import fetch_sd_mapped_guide_batch

        source = self._make_sd_source()
        result = fetch_sd_mapped_guide_batch(source.id, _defer_retry=2)

        self.assertEqual(result, 'Task already running')
        mock_apply_async.assert_not_called()
        mock_fetch.assert_not_called()

    @patch('apps.epg.sd_tasks.fetch_schedules_direct')
    @patch('apps.epg.sd_tasks.acquire_task_lock', return_value=True)
    @patch('apps.epg.sd_tasks.release_task_lock')
    @patch('apps.epg.sd_tasks.TaskLockRenewer')
    @patch('apps.epg.sd_tasks.is_task_lock_held', return_value=True)
    @patch('apps.epg.sd_tasks.fetch_sd_guide_for_epg.apply_async')
    def test_single_epg_defers_while_batch_running(
        self, mock_apply_async, mock_batch_held, mock_renewer,
        mock_release, mock_acquire, mock_fetch,
    ):
        from apps.epg.tasks import (
            fetch_sd_guide_for_epg,
            SD_MAPPED_GUIDE_BATCH_DEFER_SECONDS,
        )

        source = self._make_sd_source()
        epg = EPGData.objects.create(
            tvg_id=self.STATION,
            name='Deferred Station',
            epg_source=source,
        )

        result = fetch_sd_guide_for_epg(epg.id)

        self.assertEqual(result, 'Deferred - mapped batch in progress')
        mock_apply_async.assert_called_once_with(
            args=[epg.id],
            kwargs={'force': False, '_defer_retry': 1},
            countdown=SD_MAPPED_GUIDE_BATCH_DEFER_SECONDS,
        )
        mock_fetch.assert_not_called()
        mock_acquire.assert_not_called()

    @patch('apps.epg.sd_tasks.fetch_schedules_direct')
    @patch('apps.epg.sd_tasks.acquire_task_lock', return_value=True)
    @patch('apps.epg.sd_tasks.release_task_lock')
    @patch('apps.epg.sd_tasks.TaskLockRenewer')
    @patch('apps.epg.sd_tasks.is_task_lock_held', return_value=True)
    @patch('apps.epg.sd_tasks.fetch_sd_guide_for_epg.apply_async')
    def test_single_epg_proceeds_after_max_batch_deferrals(
        self, mock_apply_async, mock_batch_held, mock_renewer,
        mock_release, mock_acquire, mock_fetch,
    ):
        from apps.epg.tasks import fetch_sd_guide_for_epg

        source = self._make_sd_source()
        epg = EPGData.objects.create(
            tvg_id=self.STATION,
            name='Fallback Station',
            epg_source=source,
        )

        result = fetch_sd_guide_for_epg(epg.id, _defer_retry=2)

        self.assertEqual(result, 'SD guide fetch complete')
        mock_apply_async.assert_not_called()
        mock_fetch.assert_called_once()
        mock_acquire.assert_called_once_with('parse_epg_programs', epg.id)


# ---------------------------------------------------------------------------
# Signal tests
# ---------------------------------------------------------------------------

class SDSingleEpgFetchTests(TestCase):
    """Per-channel SD guide fetch on map (epg_id_only path)."""

    MAPPED_STATION = '10001'

    def _make_sd_source(self, updated_at=None):
        source = EPGSource.objects.create(
            name='SD Single EPG',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )
        if updated_at is not None:
            EPGSource.objects.filter(id=source.id).update(updated_at=updated_at)
            source.refresh_from_db()
        return source

    def _lineup_get_side_effect(self, url, **kwargs):
        if url.endswith('/status'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'systemStatus': [{'status': 'Online'}]}),
            )
        if url.endswith('/lineups'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'lineups': [{'lineupID': 'USA-TEST-X'}]}),
            )
        raise AssertionError(f'Unexpected GET URL: {url}')

    @patch('apps.epg.sd_tasks.acquire_task_lock', return_value=True)
    @patch('apps.epg.sd_tasks.release_task_lock')
    @patch('apps.epg.sd_tasks.TaskLockRenewer')
    def test_fetch_sd_guide_skips_when_program_data_exists(
        self, mock_renewer, mock_release, mock_acquire,
    ):
        from apps.epg.tasks import fetch_sd_guide_for_epg

        source = self._make_sd_source()
        epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        start = timezone.now()
        ProgramData.objects.create(
            epg=epg,
            start_time=start,
            end_time=start + timedelta(hours=1),
            title='Existing',
            tvg_id=epg.tvg_id,
        )

        with patch('apps.epg.sd_tasks.fetch_schedules_direct') as mock_fetch:
            result = fetch_sd_guide_for_epg(epg.id)

        self.assertEqual(result, 'Guide data already present')
        mock_fetch.assert_not_called()

    @patch('apps.epg.sd_tasks.acquire_task_lock', return_value=True)
    @patch('apps.epg.sd_tasks.release_task_lock')
    @patch('apps.epg.sd_tasks.TaskLockRenewer')
    def test_parse_programs_for_tvg_id_delegates_to_sd_fetch(
        self, mock_renewer, mock_release, mock_acquire,
    ):
        from apps.epg.tasks import parse_programs_for_tvg_id

        source = self._make_sd_source()
        epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )

        with patch('apps.epg.tasks.fetch_sd_guide_for_epg', return_value='SD guide fetch complete') as mock_sd:
            result = parse_programs_for_tvg_id(epg.id)

        mock_sd.assert_called_once_with(epg.id, force=False)
        self.assertEqual(result, 'SD guide fetch complete')

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_single_epg_fetch_skips_lineup_sync_and_updated_at(
        self, mock_post, mock_get, mock_send_epg_update,
    ):
        from apps.epg.tasks import fetch_schedules_direct

        prior_updated = timezone.now() - timedelta(hours=1)
        source = self._make_sd_source(updated_at=prior_updated)
        epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=epg)

        date_list = [
            (date.today() + timedelta(days=i)).strftime('%Y-%m-%d')
            for i in range(3)
        ]
        mock_get.side_effect = self._lineup_get_side_effect

        schedule_payload = [{
            'stationID': self.MAPPED_STATION,
            'metadata': {'startDate': date_list[0], 'md5': 'md5-new', 'modified': '2026-06-11T00:00:00Z'},
            'programs': [{
                'programID': 'EP000000000001',
                'airDateTime': f'{date_list[0]}T12:00:00Z',
                'duration': 3600,
                'md5': 'prog-md5-1',
            }],
        }]
        program_payload = [{
            'programID': 'EP000000000001',
            'titles': [{'title120': 'Test Show'}],
        }]

        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'code': 0, 'token': 'tok'}),
                )
            if url.endswith('/schedules/md5'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={
                        self.MAPPED_STATION: {
                            ds: {'code': 0, 'md5': f'md5-{ds}', 'lastModified': '2026-06-11T00:00:00Z'}
                            for ds in date_list
                        },
                    }),
                )
            if url.endswith('/schedules'):
                return MagicMock(status_code=200, json=MagicMock(return_value=schedule_payload))
            if url.endswith('/programs'):
                return MagicMock(status_code=200, json=MagicMock(return_value=program_payload))
            raise AssertionError(f'Unexpected POST URL: {url}')

        mock_post.side_effect = post_side_effect

        fetch_schedules_direct(source, epg_id_only=epg.id)

        lineup_detail_calls = [
            c for c in mock_get.call_args_list
            if '/lineups/' in c[0][0] and not c[0][0].endswith('/lineups')
        ]
        self.assertEqual(lineup_detail_calls, [])

        source.refresh_from_db()
        self.assertEqual(source.updated_at, prior_updated)
        self.assertEqual(ProgramData.objects.filter(epg=epg).count(), 1)


# ---------------------------------------------------------------------------
# XMLTV date form
# ---------------------------------------------------------------------------

class SDXmltvDateIngestTests(TestCase):
    """Rebuilt Schedules Direct programmes store dates in XMLTV form."""

    MAPPED_STATION = '10001'

    def _make_sd_source(self):
        return EPGSource.objects.create(
            name='SD XMLTV Dates',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )

    def _lineup_get_side_effect(self, url, **kwargs):
        if url.endswith('/status'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'systemStatus': [{'status': 'Online'}]}),
            )
        if url.endswith('/lineups'):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={'lineups': [{'lineupID': 'USA-TEST-X'}]}),
            )
        if '/lineups/USA-TEST-X' in url:
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value={
                    'stations': [
                        {
                            'stationID': self.MAPPED_STATION,
                            'name': 'Mapped Station',
                            'callsign': 'MAP',
                        },
                    ],
                }),
            )
        raise AssertionError(f'Unexpected GET URL: {url}')

    def _build_date_list(self, days=3):
        today = date.today()
        return [(today + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(days)]

    def _post_side_effect(self, date_list, schedule_payload, programs_handler):
        def post_side_effect(url, **kwargs):
            if url.endswith('/token'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={'code': 0, 'token': 'tok'}),
                )
            if url.endswith('/schedules/md5'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value={
                        self.MAPPED_STATION: {
                            ds: {
                                'code': 0,
                                'md5': f'md5-{ds}',
                                'lastModified': '2026-06-11T00:00:00Z',
                            }
                            for ds in date_list
                        },
                    }),
                )
            if url.endswith('/schedules'):
                return MagicMock(
                    status_code=200,
                    json=MagicMock(return_value=schedule_payload),
                )
            if url.endswith('/programs'):
                return programs_handler(kwargs.get('json'))
            raise AssertionError(f'Unexpected POST URL: {url}')

        return post_side_effect

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_fresh_metadata_stores_dates_in_xmltv_form(
        self, mock_post, mock_get, mock_send_epg_update,
    ):
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        today = date.today()
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-{ds}',
                last_modified=timezone.now(),
            )

        mock_get.side_effect = self._lineup_get_side_effect

        schedule_payload = [{
            'stationID': self.MAPPED_STATION,
            'metadata': {
                'startDate': date_list[0],
                'md5': f'md5-{date_list[0]}',
                'modified': '2026-06-11T00:00:00Z',
            },
            'programs': [
                {
                    'programID': 'EP000000000001',
                    'airDateTime': f'{date_list[0]}T12:00:00Z',
                    'duration': 3600,
                    'md5': 'prog-md5-1',
                },
                {
                    'programID': 'MV000000000002',
                    'airDateTime': f'{date_list[0]}T14:00:00Z',
                    'duration': 3600,
                    'md5': 'prog-md5-2',
                },
                {
                    'programID': 'EP000000000003',
                    'airDateTime': f'{date_list[0]}T16:00:00Z',
                    'duration': 3600,
                    'md5': 'prog-md5-3',
                },
                {
                    'programID': 'MV000000000004',
                    'airDateTime': f'{date_list[0]}T18:00:00Z',
                    'duration': 7200,
                    'md5': 'prog-md5-4',
                },
            ],
        }]
        program_payload = [
            {
                'programID': 'EP000000000001',
                'titles': [{'title120': 'Rerun Episode'}],
                'originalAirDate': '2025-11-15',
            },
            {
                'programID': 'MV000000000002',
                'titles': [{'title120': 'Some Movie'}],
                'movie': {'year': 2024},
            },
            {
                'programID': 'EP000000000003',
                'titles': [{'title120': 'No Dates'}],
            },
            {
                'programID': 'MV000000000004',
                'titles': [{'title120': 'Movie With Both Dates'}],
                'originalAirDate': '1997-04-01',
                'movie': {'year': 1995},
            },
        ]

        mock_post.side_effect = self._post_side_effect(
            date_list,
            schedule_payload,
            lambda body: MagicMock(
                status_code=200,
                json=MagicMock(return_value=program_payload),
            ),
        )

        fetch_schedules_direct(source, force=True)

        props = {
            row.program_id: row.custom_properties or {}
            for row in ProgramData.objects.filter(epg=mapped_epg)
        }
        self.assertEqual(set(props), {
            'EP000000000001', 'MV000000000002', 'EP000000000003', 'MV000000000004',
        })

        self.assertEqual(props['EP000000000001']['date'], '20251115')
        self.assertEqual(
            props['EP000000000001']['previously_shown_details'],
            {'start': '20251115'},
        )

        self.assertEqual(props['MV000000000002']['date'], '2024')
        self.assertNotIn('previously_shown_details', props['MV000000000002'])

        self.assertNotIn('date', props['EP000000000003'])
        self.assertNotIn('previously_shown_details', props['EP000000000003'])

        # movie.year takes precedence for date while originalAirDate stays in previously_shown_details
        self.assertEqual(props['MV000000000004']['date'], '1995')
        self.assertEqual(
            props['MV000000000004']['previously_shown_details'],
            {'start': '19970401'},
        )

    @patch('apps.epg.tasks.SD_DAYS_TO_FETCH', 3)
    @patch('apps.epg.sd_tasks.send_epg_update')
    @patch('apps.epg.sd_tasks.requests.get')
    @patch('apps.epg.sd_tasks.requests.post')
    def test_cached_program_preserves_stored_xmltv_dates(
        self, mock_post, mock_get, mock_send_epg_update,
    ):
        """MD5 cache copies stored props; date form comes from ingest or migration."""
        from apps.epg.tasks import fetch_schedules_direct

        source = self._make_sd_source()
        mapped_epg = EPGData.objects.create(
            tvg_id=self.MAPPED_STATION,
            name='Mapped',
            epg_source=source,
        )
        Channel.objects.create(name='Mapped Ch', epg_data=mapped_epg)

        date_list = self._build_date_list(3)
        today = date.today()
        pid = 'EP000000000001'
        prog_md5 = 'prog-md5-stable'

        prior_start = datetime(
            today.year, today.month, today.day, 4, 30, tzinfo=dt_timezone.utc,
        )
        ProgramData.objects.create(
            epg=mapped_epg,
            start_time=prior_start,
            end_time=prior_start + timedelta(hours=1),
            title='Rerun Episode',
            tvg_id=self.MAPPED_STATION,
            program_id=pid,
            custom_properties={
                'date': '20251115',
                'previously_shown_details': {
                    'start': '20251115',
                    'channel': 'abc',
                },
                'categories': ['Drama'],
            },
        )
        SDProgramMD5.objects.create(
            epg_source=source,
            program_id=pid,
            md5=prog_md5,
        )
        for i, ds in enumerate(date_list):
            SDScheduleMD5.objects.create(
                epg_source=source,
                station_id=self.MAPPED_STATION,
                date=today + timedelta(days=i),
                md5=f'md5-old-{ds}' if i == 0 else f'md5-{ds}',
                last_modified=timezone.now(),
            )

        mock_get.side_effect = self._lineup_get_side_effect

        schedule_payload = [{
            'stationID': self.MAPPED_STATION,
            'metadata': {
                'startDate': date_list[0],
                'md5': f'md5-{date_list[0]}',
                'modified': '2026-06-11T00:00:00Z',
            },
            'programs': [
                {
                    'programID': pid,
                    'airDateTime': f'{date_list[0]}T04:30:00Z',
                    'duration': 3600,
                    'md5': prog_md5,
                },
                {
                    'programID': pid,
                    'airDateTime': f'{date_list[0]}T20:00:00Z',
                    'duration': 3600,
                    'md5': prog_md5,
                },
            ],
        }]

        def programs_handler(body):
            raise AssertionError('Unchanged program MD5 must not re-fetch /programs')

        mock_post.side_effect = self._post_side_effect(
            date_list, schedule_payload, programs_handler,
        )

        fetch_schedules_direct(source, force=True)

        rows = list(
            ProgramData.objects.filter(epg=mapped_epg, program_id=pid)
            .order_by('start_time')
        )
        self.assertEqual(len(rows), 2)
        for row in rows:
            props = row.custom_properties or {}
            self.assertEqual(props['date'], '20251115')
            self.assertEqual(
                props['previously_shown_details'],
                {'start': '20251115', 'channel': 'abc'},
            )
            self.assertEqual(props['categories'], ['Drama'])


class SDSourceSignalTests(TestCase):
    """SD EPG sources queue per-EPG guide fetch when a channel is mapped."""

    @patch('apps.channels.signals.parse_programs_for_tvg_id')
    def test_sd_source_queues_guide_fetch_on_channel_create(self, mock_parse):
        from apps.epg.models import EPGData
        from apps.channels.models import Channel

        sd_source = EPGSource.objects.create(
            name='SD Signal Test',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        epg_data = EPGData.objects.create(
            tvg_id='sd-test-station',
            name='SD Test Station',
            epg_source=sd_source,
        )

        Channel.objects.create(
            name='SD Channel',
            epg_data=epg_data,
        )

        mock_parse.delay.assert_called_once_with(epg_data.id)


# ---------------------------------------------------------------------------
# Poster selection tests
# ---------------------------------------------------------------------------

class SDPosterNeedsQueryTests(TestCase):
    """Programs needing artwork must not be dropped by JSON NULL NOT quirks."""

    def setUp(self):
        self.source = EPGSource.objects.create(
            name='SD Poster Needs',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        self.epg = EPGData.objects.create(
            tvg_id='station-needs',
            name='Needs Station',
            epg_source=self.source,
        )
        self.now = timezone.now()

    def _prog(self, program_id, **cp):
        return ProgramData.objects.create(
            epg=self.epg,
            title='Show',
            start_time=self.now,
            end_time=self.now + timedelta(hours=1),
            program_id=program_id,
            custom_properties=cp or {},
        )

    def test_programs_without_sd_icon_are_selected(self):
        from apps.epg.sd_tasks import _sd_program_ids_needing_posters

        self._prog('EP000000010001', date='2020', categories=['Drama'])
        self._prog('EP000000010002', season=1, episode=2)
        needed = _sd_program_ids_needing_posters({self.epg.id}, 'sd_recommended')
        self.assertEqual(needed, {'EP000000010001', 'EP000000010002'})

    def test_sd_icon_missing_for_same_style_is_skipped(self):
        from apps.epg.sd_tasks import _sd_program_ids_needing_posters

        self._prog(
            'EP000000010003',
            sd_icon_missing=True,
            sd_poster_style='sd_recommended',
        )
        self._prog('EP000000010004', categories=['News'])
        needed = _sd_program_ids_needing_posters({self.epg.id}, 'sd_recommended')
        self.assertEqual(needed, {'EP000000010004'})

    def test_sd_icon_missing_retries_after_style_change(self):
        from apps.epg.sd_tasks import _sd_program_ids_needing_posters

        self._prog(
            'EP000000010005',
            sd_icon_missing=True,
            sd_poster_style='portrait_iconic',
        )
        needed = _sd_program_ids_needing_posters({self.epg.id}, 'sd_recommended')
        self.assertEqual(needed, {'EP000000010005'})


class SDPosterSelectionTests(TestCase):
    """_sd_pick_poster_url must honour style preference with sensible fallbacks."""

    def _images(self):
        return [
            {
                'uri': 'assets/iconic_portrait.jpg',
                'width': '960',
                'aspect': '2x3',
                'category': 'Iconic',
            },
            {
                'uri': 'assets/banner_portrait.jpg',
                'width': '360',
                'aspect': '2x3',
                'category': 'Banner-L1',
            },
            {
                'uri': 'assets/iconic_landscape.jpg',
                'width': '1920',
                'aspect': '16x9',
                'category': 'Iconic',
            },
            {
                'uri': 'assets/banner_landscape.jpg',
                'width': '1280',
                'aspect': '16x9',
                'category': 'Banner-L1',
            },
        ]

    def test_portrait_iconic_prefers_iconic_over_banner(self):
        from apps.epg.tasks import _sd_pick_poster_url

        self.assertEqual(
            _sd_pick_poster_url(self._images(), 'portrait_iconic'),
            'assets/iconic_portrait.jpg',
        )

    def test_portrait_banner_prefers_banner(self):
        from apps.epg.tasks import _sd_pick_poster_url

        self.assertEqual(
            _sd_pick_poster_url(self._images(), 'portrait_banner'),
            'assets/banner_portrait.jpg',
        )

    def test_landscape_iconic_prefers_landscape_iconic(self):
        from apps.epg.tasks import _sd_pick_poster_url

        self.assertEqual(
            _sd_pick_poster_url(self._images(), 'landscape_iconic'),
            'assets/iconic_landscape.jpg',
        )

    def test_landscape_falls_back_to_portrait_when_unavailable(self):
        from apps.epg.tasks import _sd_pick_poster_url

        images = [img for img in self._images() if img['aspect'] in ('2x3', '3x4')]
        self.assertEqual(
            _sd_pick_poster_url(images, 'landscape_iconic'),
            'assets/iconic_portrait.jpg',
        )

    def test_unknown_style_defaults_to_sd_recommended(self):
        from apps.epg.tasks import _sd_pick_poster_url

        self.assertEqual(
            _sd_pick_poster_url(self._images(), 'not_a_real_style'),
            'assets/iconic_portrait.jpg',
        )

    def test_prefers_primary_when_category_and_aspect_match(self):
        from apps.epg.tasks import _sd_pick_poster_url

        images = [
            {
                'uri': 'assets/banner_small.jpg',
                'width': '120',
                'aspect': '2x3',
                'category': 'Banner-L1',
            },
            {
                'uri': 'assets/banner_primary.jpg',
                'width': '360',
                'aspect': '2x3',
                'category': 'Banner-L1',
                'primary': 'true',
            },
        ]
        self.assertEqual(
            _sd_pick_poster_url(images, 'portrait_banner'),
            'assets/banner_primary.jpg',
        )

    def test_sd_recommended_uses_primary_poster_category(self):
        from apps.epg.tasks import _sd_pick_poster_url

        images = [
            {
                'uri': 'assets/cast_primary.jpg',
                'width': '500',
                'aspect': '3x4',
                'category': 'Cast in Character',
                'primary': 'true',
            },
            {
                'uri': 'assets/iconic_primary.jpg',
                'width': '300',
                'aspect': '16x9',
                'category': 'Iconic',
                'primary': 'true',
            },
        ]
        self.assertEqual(
            _sd_pick_poster_url(images, 'sd_recommended'),
            'assets/iconic_primary.jpg',
        )

    def test_sd_recommended_falls_back_to_portrait_iconic(self):
        from apps.epg.tasks import _sd_pick_poster_url

        self.assertEqual(
            _sd_pick_poster_url(self._images(), 'sd_recommended'),
            'assets/iconic_portrait.jpg',
        )

    def test_default_style_is_sd_recommended(self):
        from apps.epg.tasks import _sd_pick_poster_url, SD_POSTER_STYLE_DEFAULT

        self.assertEqual(SD_POSTER_STYLE_DEFAULT, 'sd_recommended')
        images = [
            {
                'uri': 'assets/primary.jpg',
                'width': '960',
                'aspect': '16x9',
                'category': 'Iconic',
                'primary': 'true',
            },
        ]
        self.assertEqual(_sd_pick_poster_url(images), 'assets/primary.jpg')

    def test_style_fallback_uses_primary_before_cross_orientation(self):
        from apps.epg.tasks import _sd_pick_poster_url

        images = [
            {
                'uri': 'assets/iconic_portrait.jpg',
                'width': '960',
                'aspect': '2x3',
                'category': 'Iconic',
            },
            {
                'uri': 'assets/landscape_primary.jpg',
                'width': '1920',
                'aspect': '16x9',
                'category': 'Iconic',
                'primary': 'true',
            },
        ]
        # square_iconic has no 1x1 images; should pick SD primary before portrait iconic fallback
        self.assertEqual(
            _sd_pick_poster_url(images, 'square_iconic'),
            'assets/landscape_primary.jpg',
        )


# ---------------------------------------------------------------------------
# SD helpers and poster proxy error handling
# ---------------------------------------------------------------------------

class SDUtilsTests(TestCase):
    """Unit tests for apps.epg.sd_utils helpers."""

    def test_headers_include_routeto_when_extra_debugging_enabled(self):
        from apps.epg.sd_utils import sd_headers_for_source

        source = EPGSource.objects.create(
            name='SD Debug Headers',
            source_type='schedules_direct',
            username='u',
            password='p',
            custom_properties={'sd_extra_debugging': True},
        )
        headers = sd_headers_for_source(source, token='tok', content_type=None)
        self.assertEqual(headers.get('RouteTo'), 'debug')
        self.assertEqual(headers.get('token'), 'tok')
        self.assertNotIn('Content-Type', headers)

    def test_headers_omit_routeto_by_default(self):
        from apps.epg.sd_utils import sd_headers_for_source

        source = EPGSource.objects.create(
            name='SD No Debug',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        headers = sd_headers_for_source(source)
        self.assertNotIn('RouteTo', headers)

    @patch('requests.get')
    def test_authorized_get_omits_content_type(self, mock_get):
        """Bodyless GET/HEAD must not advertise Content-Type: application/json."""
        from apps.epg.sd_utils import sd_authorized_request
        from core.utils import ACCEPT_JSON

        source = EPGSource.objects.create(
            name='SD GET Headers',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        mock_get.return_value = MagicMock(
            status_code=200,
            headers={'Content-Type': 'application/json'},
            content=b'{}',
            json=MagicMock(return_value={}),
        )

        sd_authorized_request(
            'GET',
            'https://json.schedulesdirect.org/20141201/lineups',
            source=source,
            token='tok',
            timeout=15,
        )

        headers = mock_get.call_args.kwargs.get('headers') or mock_get.call_args[1].get('headers')
        self.assertNotIn('Content-Type', headers)
        self.assertEqual(headers.get('Accept'), ACCEPT_JSON)
        self.assertEqual(headers.get('token'), 'tok')

    def _authorized_request_headers(self, method, patch_target, **request_kwargs):
        """Send one SD request through a patched requests function and return its headers."""
        from apps.epg.sd_utils import sd_authorized_request

        source = EPGSource.objects.create(
            name=f'SD {method} Headers',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        with patch(patch_target) as mock_http:
            mock_http.return_value = MagicMock(
                status_code=200,
                headers={'Content-Type': 'application/json'},
                content=b'{}',
                json=MagicMock(return_value={}),
            )
            sd_authorized_request(
                method,
                'https://json.schedulesdirect.org/20141201/lineups',
                source=source,
                token='tok',
                timeout=15,
                **request_kwargs,
            )
        return mock_http.call_args.kwargs['headers']

    def test_authorized_head_omits_content_type(self):
        headers = self._authorized_request_headers('HEAD', 'requests.head')
        self.assertNotIn('Content-Type', headers)

    def test_authorized_mutating_methods_default_to_json_content_type(self):
        """PUT/POST/DELETE keep application/json unless the caller overrides it."""
        for method, target in (
            ('POST', 'requests.post'),
            ('PUT', 'requests.put'),
            ('DELETE', 'requests.delete'),
        ):
            with self.subTest(method=method):
                headers = self._authorized_request_headers(method, target)
                self.assertEqual(headers.get('Content-Type'), 'application/json')

    def test_authorized_explicit_content_type_wins(self):
        """An explicit value overrides the method default, including None."""
        headers = self._authorized_request_headers(
            'GET', 'requests.get', content_type='application/json',
        )
        self.assertEqual(headers.get('Content-Type'), 'application/json')

        headers = self._authorized_request_headers(
            'POST', 'requests.post', content_type=None,
        )
        self.assertNotIn('Content-Type', headers)

    def test_2055_disables_extra_debugging(self):
        from apps.epg.sd_utils import sd_handle_2055

        source = EPGSource.objects.create(
            name='SD 2055',
            source_type='schedules_direct',
            username='u',
            password='p',
            custom_properties={'sd_extra_debugging': True},
        )
        self.assertTrue(sd_handle_2055(source, {
            'response': 'INVALID_PARAMETER:DEBUG',
            'code': 2055,
            'message': 'Unexpected debug connection from client.',
        }))
        source.refresh_from_db()
        self.assertFalse(source.custom_properties.get('sd_extra_debugging'))

    def test_image_limit_lockout_persists_until_midnight_utc(self):
        from apps.epg.sd_utils import (
            sd_image_limit_active,
            sd_next_midnight_utc,
            sd_save_image_limit_lockout,
        )

        source = EPGSource.objects.create(
            name='SD Limit',
            source_type='schedules_direct',
            username='u',
            password='p',
        )
        sd_save_image_limit_lockout(source, 5002)
        source.refresh_from_db()
        active, reason = sd_image_limit_active(source)
        self.assertTrue(active)
        self.assertIn('5002', reason)
        self.assertEqual(
            source.custom_properties.get('sd_image_limit_reset_at'),
            sd_next_midnight_utc().isoformat(),
        )

    def test_token_cache_round_trip(self):
        from apps.epg.sd_utils import (
            sd_clear_cached_token,
            sd_get_cached_token,
            sd_set_cached_token,
        )

        source_id = 4242
        user, password = 'sduser', 'sdpass'
        sd_clear_cached_token(source_id)
        self.assertIsNone(sd_get_cached_token(source_id, user, password))
        self.assertTrue(
            sd_set_cached_token(
                source_id, 'tok-abc', time.time() + 3600,
                username=user, password=password,
            )
        )
        self.assertEqual(sd_get_cached_token(source_id, user, password), 'tok-abc')
        sd_clear_cached_token(source_id)
        self.assertIsNone(sd_get_cached_token(source_id, user, password))

    def test_token_cache_ignores_near_expiry(self):
        from apps.epg.sd_utils import (
            sd_clear_cached_token,
            sd_get_cached_token,
            sd_set_cached_token,
        )

        source_id = 4243
        user, password = 'sduser', 'sdpass'
        sd_clear_cached_token(source_id)
        # Within skew window: set should refuse or get should miss.
        self.assertFalse(
            sd_set_cached_token(
                source_id, 'tok-soon', time.time() + 30,
                username=user, password=password,
            )
        )
        self.assertIsNone(sd_get_cached_token(source_id, user, password))

    def test_token_cache_misses_after_username_change(self):
        """Cached token must not be reused after switching SD accounts."""
        from apps.epg.sd_utils import (
            sd_clear_cached_token,
            sd_get_cached_token,
            sd_set_cached_token,
        )

        source_id = 4244
        sd_clear_cached_token(source_id)
        self.assertTrue(
            sd_set_cached_token(
                source_id, 'tok-account-a', time.time() + 3600,
                username='account-a', password='pass-a',
            )
        )
        self.assertEqual(
            sd_get_cached_token(source_id, 'account-a', 'pass-a'),
            'tok-account-a',
        )
        self.assertIsNone(
            sd_get_cached_token(source_id, 'account-b', 'pass-a')
        )
        # Mismatch clears the stale entry so account B cannot resurrect it.
        self.assertIsNone(
            sd_get_cached_token(source_id, 'account-a', 'pass-a')
        )

    def test_serializer_username_change_clears_token_cache(self):
        """Updating an EPG source username must drop the Redis SD token."""
        from apps.epg.serializers import EPGSourceSerializer
        from apps.epg.sd_utils import (
            sd_clear_cached_token,
            sd_get_cached_token,
            sd_set_cached_token,
        )

        source = EPGSource.objects.create(
            name='SD Token Clear',
            source_type='schedules_direct',
            username='account-a',
            password='pass-a',
        )
        sd_clear_cached_token(source.id)
        self.assertTrue(
            sd_set_cached_token(
                source.id, 'tok-a', time.time() + 3600,
                username='account-a', password='pass-a',
            )
        )
        serializer = EPGSourceSerializer(
            source, data={'username': 'account-b'}, partial=True
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.assertIsNone(
            sd_get_cached_token(source.id, 'account-a', 'pass-a')
        )
        self.assertIsNone(
            sd_get_cached_token(source.id, 'account-b', 'pass-a')
        )

    @patch('apps.epg.sd_utils.requests.post')
    def test_obtain_token_reuses_cached_token(self, mock_post):
        """Second obtain must not POST /token while Redis still has a valid token."""
        from apps.epg.sd_utils import sd_clear_cached_token, sd_obtain_token

        source = EPGSource.objects.create(
            name='SD Token Reuse',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )
        sd_clear_cached_token(source.id)
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={
                'code': 0,
                'token': 'tok-live',
                'tokenExpires': time.time() + 3600,
            }),
            raise_for_status=MagicMock(),
            headers={},
            content=b'{}',
        )
        first = sd_obtain_token(source)
        self.assertTrue(first.ok)
        self.assertEqual(first.token, 'tok-live')
        mock_post.assert_called_once()
        mock_post.reset_mock()

        second = sd_obtain_token(source)
        self.assertTrue(second.ok)
        self.assertEqual(second.token, 'tok-live')
        mock_post.assert_not_called()

    @patch('apps.epg.sd_utils.requests.get')
    @patch('apps.epg.sd_utils.requests.post')
    def test_authorized_request_retries_once_on_403(self, mock_post, mock_get):
        """SD TOKEN_EXPIRED is HTTP 403; clear cache and retry once with a fresh token."""
        from apps.epg.sd_utils import (
            sd_authorized_request,
            sd_clear_cached_token,
            sd_get_cached_token,
            sd_set_cached_token,
        )

        source = EPGSource.objects.create(
            name='SD Token Retry',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )
        sd_clear_cached_token(source.id)
        sd_set_cached_token(
            source.id, 'stale-tok', time.time() + 3600,
            username='sduser', password='sdpass',
        )

        expired = MagicMock(
            status_code=403,
            headers={'Content-Type': 'application/json'},
            content=b'{"code":4006,"response":"TOKEN_EXPIRED"}',
        )
        expired.json = MagicMock(return_value={
            'code': 4006,
            'response': 'TOKEN_EXPIRED',
            'message': 'Token has expired. Request new token.',
        })
        ok = MagicMock(
            status_code=200,
            headers={'Content-Type': 'application/json'},
            content=b'{"lineups":[]}',
        )
        ok.json = MagicMock(return_value={'lineups': []})
        mock_get.side_effect = [expired, ok]
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={
                'code': 0,
                'token': 'fresh-tok',
                'tokenExpires': time.time() + 3600,
            }),
            raise_for_status=MagicMock(),
            headers={},
            content=b'{}',
        )

        resp, token = sd_authorized_request(
            'GET',
            'https://json.schedulesdirect.org/20141201/lineups',
            source=source,
            token='stale-tok',
            timeout=15,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(token, 'fresh-tok')
        self.assertEqual(mock_get.call_count, 2)
        mock_post.assert_called_once()
        self.assertEqual(
            sd_get_cached_token(source.id, 'sduser', 'sdpass'),
            'fresh-tok',
        )
        retry_headers = mock_get.call_args_list[1].kwargs.get('headers')
        if retry_headers is None:
            retry_headers = mock_get.call_args_list[1][1].get('headers')
        self.assertEqual(retry_headers.get('token'), 'fresh-tok')


class SDPosterProxyErrorHandlingTests(TestCase):
    """Poster proxy must honor SD image error codes so accounts are not blocked."""

    def setUp(self):
        from apps.epg.api_views import ProgramViewSet
        from apps.epg.sd_utils import sd_clear_cached_token
        from rest_framework.test import APIClient

        ProgramViewSet._sd_poster_error_cache.clear()
        self.client = APIClient()
        self.source = EPGSource.objects.create(
            name='SD Poster Source',
            source_type='schedules_direct',
            username='sduser',
            password='sdpass',
        )
        sd_clear_cached_token(self.source.id)
        self.epg = EPGData.objects.create(
            tvg_id='station1',
            name='Station 1',
            epg_source=self.source,
        )
        self.program = ProgramData.objects.create(
            epg=self.epg,
            title='Show',
            start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1),
            program_id='EP123456789012',
            custom_properties={
                'sd_icon': 'https://json.schedulesdirect.org/20141201/image/assets/test.jpg',
            },
        )
        self.url = f'/api/epg/programs/{self.program.id}/poster/'

    def tearDown(self):
        from apps.epg.api_views import ProgramViewSet
        from apps.epg.sd_utils import sd_clear_cached_token

        ProgramViewSet._sd_poster_error_cache.clear()
        sd_clear_cached_token(self.source.id)

    def _auth_ok(self):
        return MagicMock(
            status_code=200,
            json=MagicMock(return_value={
                'code': 0,
                'token': 'poster-tok',
                'tokenExpires': time.time() + 86400,
            }),
        )

    def _json_response(self, status_code, payload, content_type='application/json'):
        import json as json_mod
        body = json_mod.dumps(payload).encode('utf-8')
        resp = MagicMock()
        resp.status_code = status_code
        resp.headers = {'Content-Type': content_type}
        resp.content = body
        resp.json = MagicMock(return_value=payload)
        return resp

    @patch('requests.get')
    @patch('requests.post')
    def test_http_200_json_5002_locks_until_midnight_and_blocks_retry(
        self, mock_post, mock_get
    ):
        mock_post.return_value = self._auth_ok()
        mock_get.return_value = self._json_response(200, {
            'response': 'MAX_IMAGE_DOWNLOADS',
            'code': 5002,
            'message': 'Maximum image downloads reached.',
        })

        first = self.client.get(self.url)
        self.assertEqual(first.status_code, 429)

        self.source.refresh_from_db()
        self.assertTrue(self.source.custom_properties.get('sd_image_limit_hit'))

        mock_get.reset_mock()
        second = self.client.get(self.url)
        self.assertEqual(second.status_code, 503)
        mock_get.assert_not_called()

    @patch('requests.get')
    @patch('requests.post')
    def test_http_200_json_5003_locks_out(self, mock_post, mock_get):
        mock_post.return_value = self._auth_ok()
        mock_get.return_value = self._json_response(200, {
            'response': 'MAX_IMAGE_DOWNLOADS_TRIAL',
            'code': 5003,
            'message': 'Maximum image downloads for trial user reached.',
        })

        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 429)
        self.source.refresh_from_db()
        self.assertTrue(self.source.custom_properties.get('sd_image_limit_hit'))
        self.assertIn('5003', self.source.custom_properties.get('sd_image_limit_reason', ''))

    @patch('requests.get')
    @patch('requests.post')
    def test_http_404_json_5000_clears_sd_icon(self, mock_post, mock_get):
        mock_post.return_value = self._auth_ok()
        mock_get.return_value = self._json_response(404, {
            'response': 'IMAGE_NOT_FOUND',
            'code': 5000,
            'message': 'Could not find requested image.',
        })

        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

        self.program.refresh_from_db()
        cp = self.program.custom_properties or {}
        self.assertNotIn('sd_icon', cp)
        self.assertTrue(cp.get('sd_icon_missing'))

        mock_get.reset_mock()
        again = self.client.get(self.url)
        self.assertEqual(again.status_code, 404)
        mock_get.assert_not_called()

    @patch('requests.get')
    @patch('requests.post')
    def test_bare_http_404_does_not_clear_sd_icon(self, mock_post, mock_get):
        """Transient CDN/S3 404 without SD code 5000 must not blacklist the URI."""
        mock_post.return_value = self._auth_ok()
        bare_404 = MagicMock()
        bare_404.status_code = 404
        bare_404.headers = {'Content-Type': 'text/plain'}
        bare_404.content = b'Not Found'
        bare_404.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = bare_404

        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

        self.program.refresh_from_db()
        cp = self.program.custom_properties or {}
        self.assertIn('sd_icon', cp)
        self.assertFalse(cp.get('sd_icon_missing'))

    @patch('requests.get')
    @patch('requests.post')
    def test_2055_disables_extra_debugging_on_auth(self, mock_post, mock_get):
        """2055 on /token must clear the toggle and retry auth without RouteTo."""
        self.source.custom_properties = {'sd_extra_debugging': True}
        self.source.save(update_fields=['custom_properties'])

        rejected = self._json_response(400, {
            'response': 'INVALID_PARAMETER:DEBUG',
            'code': 2055,
            'message': 'Unexpected debug connection from client.',
        })
        mock_post.side_effect = [rejected, self._auth_ok()]
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = img

        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.source.refresh_from_db()
        self.assertFalse(self.source.custom_properties.get('sd_extra_debugging'))
        self.assertEqual(mock_post.call_count, 2)
        first_headers = (
            mock_post.call_args_list[0].kwargs.get('headers')
            or mock_post.call_args_list[0][1].get('headers')
        )
        second_headers = (
            mock_post.call_args_list[1].kwargs.get('headers')
            or mock_post.call_args_list[1][1].get('headers')
        )
        self.assertEqual(first_headers.get('RouteTo'), 'debug')
        self.assertNotIn('RouteTo', second_headers)
        mock_get.assert_called_once()

    @patch('apps.epg.sd_utils.requests.get')
    @patch('apps.epg.sd_utils.requests.post')
    def test_2055_on_authorized_request_with_cached_token(
        self, mock_post, mock_get
    ):
        """Cached tokens skip /token; 2055 on later calls must still clear debug."""
        from apps.epg.sd_utils import (
            sd_authorized_request,
            sd_clear_cached_token,
            sd_set_cached_token,
        )

        self.source.custom_properties = {'sd_extra_debugging': True}
        self.source.save(update_fields=['custom_properties'])
        sd_clear_cached_token(self.source.id)
        sd_set_cached_token(
            self.source.id, 'cached-tok', time.time() + 3600,
            username='sduser', password='sdpass',
        )

        rejected = MagicMock(
            status_code=400,
            headers={'Content-Type': 'application/json'},
            content=(
                b'{"response":"INVALID_PARAMETER:DEBUG","code":2055,'
                b'"message":"Unexpected debug connection from client."}'
            ),
        )
        rejected.json = MagicMock(return_value={
            'response': 'INVALID_PARAMETER:DEBUG',
            'code': 2055,
            'message': 'Unexpected debug connection from client.',
        })
        ok = MagicMock(
            status_code=200,
            headers={'Content-Type': 'application/json'},
            content=b'{"lineups":[]}',
        )
        ok.json = MagicMock(return_value={'lineups': []})
        mock_get.side_effect = [rejected, ok]

        resp, token = sd_authorized_request(
            'GET',
            'https://json.schedulesdirect.org/20141201/lineups',
            source=self.source,
            token='cached-tok',
            timeout=15,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(token, 'cached-tok')
        self.source.refresh_from_db()
        self.assertFalse(self.source.custom_properties.get('sd_extra_debugging'))
        mock_post.assert_not_called()
        self.assertEqual(mock_get.call_count, 2)
        first_headers = (
            mock_get.call_args_list[0].kwargs.get('headers')
            or mock_get.call_args_list[0][1].get('headers')
        )
        second_headers = (
            mock_get.call_args_list[1].kwargs.get('headers')
            or mock_get.call_args_list[1][1].get('headers')
        )
        self.assertEqual(first_headers.get('RouteTo'), 'debug')
        self.assertNotIn('RouteTo', second_headers)

    @patch('requests.get')
    @patch('requests.post')
    def test_successful_image_pass_through(self, mock_post, mock_get):
        from core.utils import ACCEPT_IMAGE

        mock_post.return_value = self._auth_ok()
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = img

        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'image/jpeg')
        self.assertEqual(resp.content, b'\xff\xd8\xffjpeg-bytes')
        self.assertEqual(resp['Cache-Control'], 'public, max-age=86400')

        # Outbound SD image fetch: image Accept, Dispatcharr UA, no Content-Type.
        outbound = (
            mock_get.call_args.kwargs.get('headers')
            or mock_get.call_args[1].get('headers')
        )
        self.assertEqual(outbound.get('Accept'), ACCEPT_IMAGE)
        self.assertTrue(outbound.get('User-Agent', '').startswith('Dispatcharr/'))
        self.assertNotIn('Content-Type', outbound)
        self.assertEqual(outbound.get('token'), 'poster-tok')

    @patch('requests.get')
    @patch('requests.post')
    def test_matching_v_serves_image(self, mock_post, mock_get):
        from apps.epg.utils import sd_poster_cache_bust

        mock_post.return_value = self._auth_ok()
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = img

        v = sd_poster_cache_bust(self.program.custom_properties['sd_icon'])
        resp = self.client.get(self.url, {'v': v})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'\xff\xd8\xffjpeg-bytes')
        mock_get.assert_called_once()

    @patch('requests.get')
    @patch('requests.post')
    def test_mismatched_v_redirects_and_does_not_fetch(self, mock_post, mock_get):
        from apps.epg.utils import sd_poster_proxy_path

        resp = self.client.get(self.url, {'v': 'not-the-artwork'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Cache-Control'], 'no-store')
        self.assertEqual(
            resp['Location'],
            sd_poster_proxy_path(
                self.program.id, self.program.custom_properties['sd_icon']
            ),
        )
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    @patch('requests.get')
    @patch('requests.post')
    def test_stale_v_redirects_to_current_artwork(self, mock_post, mock_get):
        """A stale v redirects to the current URL instead of fetching under it."""
        from apps.epg.utils import sd_poster_cache_bust, sd_poster_proxy_path

        old_v = sd_poster_cache_bust(self.program.custom_properties['sd_icon'])
        new_icon = (
            'https://json.schedulesdirect.org/20141201/image/assets/other.jpg'
        )
        self.program.custom_properties = {'sd_icon': new_icon}
        self.program.save(update_fields=['custom_properties'])

        resp = self.client.get(self.url, {'v': old_v})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp['Location'], sd_poster_proxy_path(self.program.id, new_icon)
        )
        mock_get.assert_not_called()
        mock_post.assert_not_called()

        mock_post.return_value = self._auth_ok()
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = img
        followed = self.client.get(self.url, {'v': old_v}, follow=True)
        self.assertEqual(followed.status_code, 200)
        self.assertEqual(followed.content, b'\xff\xd8\xffjpeg-bytes')
        mock_get.assert_called_once()

    @patch('requests.get')
    @patch('requests.post')
    def test_poster_serves_image_for_image_accept_header(self, mock_post, mock_get):
        """Native image loaders send Accept: image/*; that must not 406."""
        mock_post.return_value = self._auth_ok()
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = img

        resp = self.client.get(self.url, HTTP_ACCEPT='image/*')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'image/jpeg')
        self.assertEqual(resp.content, b'\xff\xd8\xffjpeg-bytes')

    @patch('requests.get')
    @patch('requests.post')
    def test_poster_accepts_slash_less_url(self, mock_post, mock_get):
        """Clients that strip trailing slashes still get the image, not a redirect."""
        mock_post.return_value = self._auth_ok()
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = img

        resp = self.client.get(self.url.rstrip('/'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'image/jpeg')
        self.assertEqual(resp.content, b'\xff\xd8\xffjpeg-bytes')
        self.assertFalse(resp.has_header('Location'))

    @patch('requests.get')
    @patch('requests.post')
    def test_second_poster_request_reuses_cached_token(self, mock_post, mock_get):
        mock_post.return_value = self._auth_ok()
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.return_value = img

        self.assertEqual(self.client.get(self.url).status_code, 200)
        mock_post.reset_mock()
        self.assertEqual(self.client.get(self.url).status_code, 200)
        mock_post.assert_not_called()
        self.assertEqual(mock_get.call_count, 2)

    @patch('requests.get')
    @patch('requests.post')
    def test_poster_401_clears_token_and_retries_once(self, mock_post, mock_get):
        """Invalid image token must be dropped and the image fetch retried once."""
        from apps.epg.sd_utils import sd_get_cached_token, sd_set_cached_token

        sd_set_cached_token(
            self.source.id, 'stale-poster', time.time() + 3600,
            username='sduser', password='sdpass',
        )
        unauthorized = MagicMock(status_code=401, headers={}, content=b'')
        unauthorized.json = MagicMock(side_effect=ValueError('not json'))
        img = MagicMock()
        img.status_code = 200
        img.headers = {'Content-Type': 'image/jpeg'}
        img.content = b'\xff\xd8\xffjpeg-bytes'
        img.json = MagicMock(side_effect=ValueError('not json'))
        mock_get.side_effect = [unauthorized, img]
        mock_post.return_value = self._auth_ok()

        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'\xff\xd8\xffjpeg-bytes')
        self.assertEqual(mock_get.call_count, 2)
        mock_post.assert_called_once()
        self.assertEqual(
            sd_get_cached_token(self.source.id, 'sduser', 'sdpass'),
            'poster-tok',
        )
        from apps.epg.api_views import ProgramViewSet
        self.assertNotIn(self.source.id, ProgramViewSet._sd_poster_error_cache)


_NGINX_CONF = Path(__file__).resolve().parents[3] / 'docker' / 'nginx.conf'


@unittest.skipUnless(_NGINX_CONF.exists(), 'docker/nginx.conf not present')
class SDPosterNginxKeyContractTests(SimpleTestCase):
    """
    nginx shares a poster cache key only for the exact query Django emits.
    Other shapes (duplicate ``v``, ``V``) are parsed differently by nginx and
    Django, so sharing a key for them would bypass the view's ``v`` check.
    """

    def _shared_key_regex(self):
        match = re.search(
            r'map \$args \$sd_poster_cache_key \{\s*"~(?P<rx>[^"]+)"',
            _NGINX_CONF.read_text(),
        )
        self.assertIsNotNone(match, 'sd_poster_cache_key map not found')
        # nginx (PCRE) writes named groups as (?<name>...); Python needs (?P<name>...).
        return re.compile(match.group('rx').replace('(?<', '(?P<'))

    def test_emitted_query_shares_key_by_hash(self):
        from apps.epg.utils import sd_poster_cache_bust, sd_poster_proxy_path

        rx = self._shared_key_regex()
        for uri in (
            'https://json.schedulesdirect.org/20141201/image/assets/a.jpg',
            'https://json.schedulesdirect.org/20141201/image/assets/b.jpg',
        ):
            query = sd_poster_proxy_path(5, uri).split('?', 1)[1]
            match = rx.fullmatch(query)
            self.assertIsNotNone(match, query)
            self.assertEqual(match.group(1), sd_poster_cache_bust(uri))

    def test_other_query_shapes_do_not_share_a_key(self):
        rx = self._shared_key_regex()
        h = 'a' * 12
        for query in (
            '',
            'v=',
            f'v={h}&v={"b" * 12}',
            f'V={h}',
            f'v={h}&x=1',
            f'x=1&v={h}',
            f'v={h}&',
            f'v={h.upper()}',
            f'v={"a" * 11}',
            f'v={"a" * 13}',
            f'v=%61{"a" * 11}',
        ):
            self.assertIsNone(rx.fullmatch(query), query)

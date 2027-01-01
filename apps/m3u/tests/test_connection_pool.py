"""Tests for shared ServerGroup connection pools (#1137)."""

from django.test import TestCase
from unittest.mock import patch

from redis.exceptions import WatchError

from apps.m3u.redis_keys import M3URedisKeys
from apps.m3u import connection_pool
from apps.m3u.connection_pool import (
    RELEASE_MAX_ATTEMPTS,
    extract_short_form_xc_credentials,
    extract_typed_xc_credentials,
    get_credential_connection_count,
    get_enforced_server_group_for_profile,
    get_profile_connection_count,
    get_profile_credential_fingerprint,
    group_has_capacity_for_profile,
    pool_has_capacity_for_profile,
    profile_available_for_channel_switch,
    profile_has_capacity_for_selection,
    recorded_credential_key,
    release_profile_slot,
    reserve_profile_slot,
)
from apps.m3u.models import M3UAccount, M3UAccountProfile, ServerGroup


class FakeRedis:
    """Minimal in-memory Redis stand-in for counter tests."""

    def __init__(self):
        self._data = {}
        self._hashes = {}

    def get(self, key):
        val = self._data.get(key)
        if val is None:
            return None
        if isinstance(val, str):
            return val.encode()
        return str(val).encode()

    def set(self, key, value, ex=None, xx=False):
        if xx and key not in self._data:
            return
        try:
            self._data[key] = int(value)
        except (ValueError, TypeError):
            self._data[key] = value

    def getdel(self, key):
        value = self.get(key)
        self._data.pop(key, None)
        return value

    def incr(self, key):
        self._data[key] = self._data.get(key, 0) + 1
        return self._data[key]

    def decr(self, key):
        self._data[key] = self._data.get(key, 0) - 1
        return self._data[key]

    def delete(self, key):
        self._data.pop(key, None)
        self._hashes.pop(key, None)

    def exists(self, key):
        return key in self._data or key in self._hashes

    def hget(self, key, field):
        return self._hashes.get(key, {}).get(field)

    def hset(self, key, mapping=None, **kwargs):
        bucket = self._hashes.setdefault(key, {})
        if mapping:
            bucket.update(mapping)
        bucket.update(kwargs)

    def hdel(self, key, *fields):
        bucket = self._hashes.get(key)
        if not bucket:
            return 0
        removed = 0
        for field in fields:
            if field in bucket:
                del bucket[field]
                removed += 1
        return removed

    def pipeline(self):
        return FakeRedisPipeline(self)


class FakeRedisPipeline:
    def __init__(self, redis):
        self.redis = redis
        self._ops = []
        self._watched = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._ops = []
        self._watched = {}

    def watch(self, *keys):
        for key in keys:
            self._watched[key] = self.redis.get(key)

    def get(self, key):
        return self.redis.get(key)

    def multi(self):
        pass

    def delete(self, key):
        self._ops.append(("delete", key))
        return self

    def decr(self, key):
        self._ops.append(("decr", key))
        return self

    def incr(self, key):
        self._ops.append(("incr", key))
        return self

    def set(self, key, value):
        self._ops.append(("set", key, value))
        return self

    def execute(self):
        if any(self.redis.get(key) != value for key, value in self._watched.items()):
            raise WatchError()
        for op in self._ops:
            if op[0] == "decr":
                self.redis.decr(op[1])
            elif op[0] == "incr":
                self.redis.incr(op[1])
            elif op[0] == "set":
                self.redis.set(op[1], op[2])
            elif op[0] == "delete":
                self.redis.delete(op[1])
        self._ops = []


class ExtractCredentialsTests(TestCase):
    def test_extract_typed_xc_credentials(self):
        url = "http://example.com/live/alice/secret123/99999.ts"
        user, password = extract_typed_xc_credentials(url)
        self.assertEqual(user, "alice")
        self.assertEqual(password, "secret123")

    def test_extract_short_form_xc_credentials(self):
        """Short-form stream URLs embed creds as /user/pass/streamId."""
        cases = [
            "https://provider.example/alice/secret123/99999",
            "https://provider.example/alice/secret123/99999.ts",
            "http://host:8080/alice/secret123/42.m3u8",
            "https://provider.example/alice/secret123/99999?token=abc",
            # M3U providers may use non-numeric ids and uncommon extensions.
            "https://provider.example/alice/secret123/channel-abc",
            "https://provider.example/alice/secret123/espn1",
            "https://provider.example/alice/secret123/99999.flv",
        ]
        for url in cases:
            with self.subTest(url=url):
                user, password = extract_short_form_xc_credentials(url)
                self.assertEqual(user, "alice")
                self.assertEqual(password, "secret123")

    def test_extract_short_form_rejects_ambiguous_paths(self):
        """Reject non-short-form paths and XC/panel roots used as the first segment."""
        rejected = [
            "https://cdn.example.com/a/b/c/12345.ts",
            "https://provider.example/live/alice/99999",
            "https://provider.example/movie/alice/99999.mkv",
            # Empty path segments (trailing slash or "//") are not collapsed.
            "https://provider.example/alice/secret123/99999/",
            "https://provider.example/alice/secret123/99999.ts/",
            "https://provider.example/alice/secret123/",
            "https://provider.example//alice/secret123/99999",
            "https://provider.example/alice//secret123/99999",
            "",
            None,
        ]
        for url in rejected:
            with self.subTest(url=url):
                user, password = extract_short_form_xc_credentials(url)
                self.assertEqual((user, password), (None, None))


class ShortFormServerGroupPoolTests(TestCase):
    """
    STD M3U accounts whose provider uses short-form Xtream URLs
    (/user/pass/id, no /live/ segment) must still participate in ServerGroup
    credential pooling when a stream limit is set.
    """

    def setUp(self):
        from apps.channels.models import Stream

        self.Stream = Stream
        self.redis = FakeRedis()
        self.group = ServerGroup.objects.create(name="short-form-pool")

    def _std_account_with_short_form_stream(
        self, name, url, *, max_streams=2, username="", password=""
    ):
        account = M3UAccount.objects.create(
            name=name,
            account_type="STD",
            username=username,
            password=password,
            server_group=self.group,
            max_streams=5,
        )
        profile = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        profile.max_streams = max_streams
        profile.save()
        self.Stream.objects.create(
            name=f"{name}-stream",
            url=url,
            m3u_account=account,
        )
        return account, profile

    def test_std_short_form_url_with_limit_reserves_in_server_group(self):
        """
        Reproduction for the short-form ServerGroup regression: an STD account
        with no account-level username/password, short-form stream URLs, a
        ServerGroup assignment, and max_streams > 0 must be able to reserve.
        """
        _account, profile = self._std_account_with_short_form_stream(
            "Short Form STD",
            "https://provider.example/alice/secret123/99999",
            max_streams=2,
        )

        fingerprint = get_profile_credential_fingerprint(profile)
        self.assertIsNotNone(fingerprint)
        self.assertTrue(group_has_capacity_for_profile(profile, self.redis))

        reserved, count, reason = reserve_profile_slot(profile, self.redis)
        self.assertTrue(reserved, f"expected reserve to succeed, got reason={reason}")
        self.assertIsNone(reason)
        self.assertEqual(count, 1)
        self.assertEqual(get_credential_connection_count(profile, self.redis), 1)

        # Limit is 2, so a second stream on the same login still fits.
        reserved_again, count_again, reason_again = reserve_profile_slot(
            profile, self.redis
        )
        self.assertTrue(reserved_again)
        self.assertIsNone(reason_again)
        self.assertEqual(count_again, 2)
        self.assertEqual(get_credential_connection_count(profile, self.redis), 2)

        self.assertTrue(release_profile_slot(profile.id, self.redis))
        self.assertEqual(get_credential_connection_count(profile, self.redis), 1)
        self.assertEqual(get_profile_connection_count(profile, self.redis), 1)

    def test_std_short_form_accounts_share_credential_pool(self):
        """Two STD accounts with the same short-form login share one group limit."""
        _a1, profile1 = self._std_account_with_short_form_stream(
            "STD A",
            "https://provider.example/alice/secret123/111",
            max_streams=1,
        )
        _a2, profile2 = self._std_account_with_short_form_stream(
            "STD B",
            "https://provider.example/alice/secret123/222.ts",
            max_streams=1,
        )

        self.assertEqual(
            get_profile_credential_fingerprint(profile1),
            get_profile_credential_fingerprint(profile2),
        )

        self.assertTrue(reserve_profile_slot(profile1, self.redis)[0])
        reserved2, _, reason2 = reserve_profile_slot(profile2, self.redis)
        self.assertFalse(reserved2)
        self.assertEqual(reason2, "credential_full")
        self.assertFalse(group_has_capacity_for_profile(profile2, self.redis))

    def test_different_short_form_logins_do_not_share_a_pool(self):
        """Same group, different /user/pass/id logins, keep independent limits."""
        _a1, profile1 = self._std_account_with_short_form_stream(
            "STD Alice",
            "https://provider.example/alice/secret123/111",
            max_streams=1,
        )
        _a2, profile2 = self._std_account_with_short_form_stream(
            "STD Bob",
            "https://provider.example/bob/otherpass/111",
            max_streams=1,
        )

        self.assertNotEqual(
            get_profile_credential_fingerprint(profile1),
            get_profile_credential_fingerprint(profile2),
        )
        self.assertTrue(reserve_profile_slot(profile1, self.redis)[0])
        reserved2, _, reason2 = reserve_profile_slot(profile2, self.redis)
        self.assertTrue(reserved2)
        self.assertIsNone(reason2)

    def test_account_credentials_preferred_over_short_form_url(self):
        """
        Explicit STD username/password beat a short-form URL that carries a
        different login. An XC account with the same stored login must share
        that pool, which is what keeps XC+STD ServerGroup pairing intact.
        """
        from apps.m3u.connection_pool import compute_credential_fingerprint

        _account, profile = self._std_account_with_short_form_stream(
            "STD With Stored Login",
            "https://provider.example/urluser/urlpass/99999",
            max_streams=1,
            username="realuser",
            password="realpass",
        )
        xc = M3UAccount.objects.create(
            name="Matching XC",
            account_type="XC",
            username="realuser",
            password="realpass",
            server_url="http://xc.example.com",
            server_group=self.group,
            max_streams=5,
        )
        xc_profile = M3UAccountProfile.objects.get(m3u_account=xc, is_default=True)
        xc_profile.max_streams = 1
        xc_profile.save()

        fingerprint = get_profile_credential_fingerprint(profile)
        self.assertEqual(fingerprint, compute_credential_fingerprint("realuser", "realpass"))
        self.assertNotEqual(
            fingerprint, compute_credential_fingerprint("urluser", "urlpass")
        )
        self.assertEqual(fingerprint, get_profile_credential_fingerprint(xc_profile))

        self.assertTrue(reserve_profile_slot(profile, self.redis)[0])
        reserved_xc, _, reason = reserve_profile_slot(xc_profile, self.redis)
        self.assertFalse(reserved_xc)
        self.assertEqual(reason, "credential_full")

    def test_profile_rewrite_is_fingerprinted_and_failed_rewrite_fails_closed(self):
        """
        STD playback uses the rewritten stream URL, so the pool fingerprint
        follows that rewrite. A pattern that does not match must not fall
        back to the raw URL.
        """
        from apps.m3u.connection_pool import compute_credential_fingerprint

        _account, profile = self._std_account_with_short_form_stream(
            "Rewritten STD",
            "https://provider.example/alice/secret123/99999",
            max_streams=1,
        )
        profile.search_pattern = "alice/secret123"
        profile.replace_pattern = "bob/otherpass"
        profile.save()

        self.assertEqual(
            get_profile_credential_fingerprint(profile),
            compute_credential_fingerprint("bob", "otherpass"),
        )
        self.assertTrue(reserve_profile_slot(profile, self.redis)[0])

        profile.search_pattern = "no/match/here"
        profile.replace_pattern = "bob/otherpass"
        profile.save()
        self.assertIsNone(get_profile_credential_fingerprint(profile))
        reserved, _, reason = reserve_profile_slot(profile, FakeRedis())
        self.assertFalse(reserved)
        self.assertEqual(reason, "credential_full")


class ManualServerGroupTests(TestCase):
    def test_group_enforced_when_account_assigned(self):
        group = ServerGroup.objects.create(name="provider-a")
        account = M3UAccount.objects.create(
            name="Account A",
            account_type="XC",
            username="user",
            password="pass",
            server_group=group,
        )
        profile = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)

        self.assertEqual(get_enforced_server_group_for_profile(profile), group)

    def test_accounts_in_same_group_share_credential_counter(self):
        group = ServerGroup.objects.create(name="shared")
        account1 = M3UAccount.objects.create(
            name="XC Account",
            account_type="XC",
            username="user",
            password="pass",
            server_url="http://xc.example.com",
            server_group=group,
            max_streams=5,
        )
        account2 = M3UAccount.objects.create(
            name="M3U Account",
            account_type="STD",
            username="user",
            password="pass",
            server_group=group,
            max_streams=5,
        )
        profile1 = M3UAccountProfile.objects.get(m3u_account=account1, is_default=True)
        profile2 = M3UAccountProfile.objects.get(m3u_account=account2, is_default=True)
        profile1.max_streams = 1
        profile1.save()
        profile2.max_streams = 1
        profile2.save()

        redis = FakeRedis()
        reserved1, _, _ = reserve_profile_slot(profile1, redis)
        self.assertTrue(reserved1)

        reserved2, _, _ = reserve_profile_slot(profile2, redis)
        self.assertFalse(reserved2)
        self.assertFalse(group_has_capacity_for_profile(profile2, redis))

    def test_profile_rotation_when_default_profile_full(self):
        account = M3UAccount.objects.create(
            name="Multi-profile",
            account_type="XC",
            max_streams=1,
        )
        default = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        default.max_streams = 1
        default.save()

        alt = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt_profile",
            is_default=False,
            is_active=True,
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )

        redis = FakeRedis()
        reserved, _, _ = reserve_profile_slot(default, redis)
        self.assertTrue(reserved)
        self.assertFalse(profile_has_capacity_for_selection(default, redis))
        self.assertTrue(profile_has_capacity_for_selection(alt, redis))


class PoolEnforcementTests(TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.group = ServerGroup.objects.create(name="test-pool")
        self.account = M3UAccount.objects.create(
            name="Test Account",
            account_type="XC",
            username="user",
            password="pass",
            server_url="http://xc.example.com",
            server_group=self.group,
            max_streams=5,
        )
        self.profile = M3UAccountProfile.objects.get(
            m3u_account=self.account, is_default=True
        )
        self.profile.max_streams = 1
        self.profile.save()

    def test_group_has_capacity_reads_credential_counter_directly(self):
        cred_key = M3URedisKeys.server_group_connections(
            self.group.id,
            get_profile_credential_fingerprint(self.profile),
        )
        self.redis.set(cred_key, 1)

        self.assertFalse(group_has_capacity_for_profile(self.profile, self.redis))

        self.redis.set(cred_key, 0)
        self.assertTrue(group_has_capacity_for_profile(self.profile, self.redis))

    def test_reserve_and_release_both_counters(self):
        reserved, count, _ = reserve_profile_slot(self.profile, self.redis)
        self.assertTrue(reserved)
        self.assertEqual(count, 1)

        cred_key = M3URedisKeys.server_group_connections(
            self.group.id,
            get_profile_credential_fingerprint(self.profile),
        )
        profile_key = M3URedisKeys.profile_connections(self.profile.id)
        self.assertEqual(self.redis._data[cred_key], 1)
        self.assertEqual(self.redis._data[profile_key], 1)

        release_profile_slot(self.profile.id, self.redis)
        self.assertEqual(self.redis._data[cred_key], 0)
        self.assertEqual(self.redis._data[profile_key], 0)

    def test_releasing_concurrent_streams_returns_both_counters_to_zero(self):
        self.profile.max_streams = 4
        cred_key = M3URedisKeys.server_group_connections(
            self.group.id, get_profile_credential_fingerprint(self.profile)
        )
        profile_key = M3URedisKeys.profile_connections(self.profile.id)
        release_key = M3URedisKeys.profile_shared_login(self.profile.id)

        for _ in range(3):
            for count in range(1, 5):
                self.assertEqual(
                    reserve_profile_slot(self.profile, self.redis),
                    (True, count, None),
                )
            self.assertFalse(reserve_profile_slot(self.profile, self.redis)[0])

            for remaining in range(3, -1, -1):
                release_profile_slot(self.profile.id, self.redis)
                self.assertEqual(int(self.redis.get(profile_key)), remaining)
                self.assertEqual(int(self.redis.get(cred_key)), remaining)
                self.assertEqual(self.redis.get(release_key) is not None, remaining > 0)

            release_profile_slot(self.profile.id, self.redis)
            self.assertEqual(int(self.redis.get(profile_key)), 0)
            self.assertEqual(int(self.redis.get(cred_key)), 0)
            self.assertTrue(pool_has_capacity_for_profile(self.profile, self.redis))

    def test_release_retries_when_another_stream_stops_before_commit(self):
        self.profile.max_streams = 4
        for _ in range(2):
            self.assertTrue(reserve_profile_slot(self.profile, self.redis)[0])
        original_pipeline = self.redis.pipeline
        interrupted = False

        def pipeline_with_teardown():
            pipe = original_pipeline()
            original_execute = pipe.execute

            def execute():
                nonlocal interrupted
                if not interrupted:
                    interrupted = True
                    release_profile_slot(self.profile.id, self.redis)
                return original_execute()

            pipe.execute = execute
            return pipe

        with patch.object(self.redis, "pipeline", side_effect=pipeline_with_teardown):
            release_profile_slot(self.profile.id, self.redis)

        self.assertEqual(get_profile_connection_count(self.profile, self.redis), 0)
        self.assertEqual(get_credential_connection_count(self.profile, self.redis), 0)
        self.assertIsNone(self.redis.get(M3URedisKeys.profile_shared_login(self.profile.id)))

    def test_release_keeps_marker_when_another_stream_starts_before_commit(self):
        self.profile.max_streams = 4
        self.assertTrue(reserve_profile_slot(self.profile, self.redis)[0])
        original_pipeline = self.redis.pipeline
        interrupted = False

        def pipeline_with_reservation():
            pipe = original_pipeline()
            original_execute = pipe.execute

            def execute():
                nonlocal interrupted
                if not interrupted:
                    interrupted = True
                    self.assertTrue(reserve_profile_slot(self.profile, self.redis)[0])
                return original_execute()

            pipe.execute = execute
            return pipe

        with patch.object(self.redis, "pipeline", side_effect=pipeline_with_reservation):
            release_profile_slot(self.profile.id, self.redis)

        self.assertEqual(get_profile_connection_count(self.profile, self.redis), 1)
        self.assertEqual(get_credential_connection_count(self.profile, self.redis), 1)
        self.assertIsNotNone(self.redis.get(M3URedisKeys.profile_shared_login(self.profile.id)))
        release_profile_slot(self.profile.id, self.redis)
        self.assertEqual(get_credential_connection_count(self.profile, self.redis), 0)

    def test_release_gives_up_after_repeated_watch_conflicts(self):
        self.assertTrue(reserve_profile_slot(self.profile, self.redis)[0])

        with patch.object(
            FakeRedisPipeline, "execute", side_effect=WatchError
        ) as execute, self.assertLogs("apps.m3u.connection_pool", level="WARNING"):
            release_profile_slot(self.profile.id, self.redis)

        self.assertEqual(execute.call_count, RELEASE_MAX_ATTEMPTS)
        self.assertEqual(get_profile_connection_count(self.profile, self.redis), 1)
        self.assertEqual(get_credential_connection_count(self.profile, self.redis), 1)

    def test_same_credential_capped_at_profile_max(self):
        """Shared credential counter is capped by each profile's max_streams."""
        account2 = M3UAccount.objects.create(
            name="Second Account",
            account_type="XC",
            username="user",
            password="pass",
            server_url="http://xc.example.com",
            server_group=self.group,
            max_streams=5,
        )
        profile2 = M3UAccountProfile.objects.get(m3u_account=account2, is_default=True)
        profile2.max_streams = 1
        profile2.save()

        self.assertTrue(reserve_profile_slot(self.profile, self.redis)[0])
        self.assertFalse(reserve_profile_slot(profile2, self.redis)[0])

        fp = get_profile_credential_fingerprint(self.profile)
        cred_key = M3URedisKeys.server_group_connections(self.group.id, fp)
        self.assertEqual(self.redis._data[cred_key], 1)

    def test_different_logins_both_stream_in_same_group(self):
        """Different provider logins keep separate credential counters in one group."""
        account = M3UAccount.objects.create(
            name="Grouped multi-login",
            account_type="XC",
            username="login_a",
            password="pass_a",
            server_group=self.group,
            max_streams=5,
        )
        default = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        default.max_streams = 1
        default.save()

        alt = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt_login",
            is_default=False,
            is_active=True,
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )

        fp_a = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        fp_b = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

        with patch(
            "apps.m3u.connection_pool.get_profile_credential_fingerprint",
            side_effect=lambda profile: fp_a if profile.id == default.id else fp_b,
        ):
            self.assertTrue(reserve_profile_slot(default, self.redis)[0])
            self.assertTrue(reserve_profile_slot(alt, self.redis)[0])

            key_a = M3URedisKeys.server_group_connections(self.group.id, fp_a)
            key_b = M3URedisKeys.server_group_connections(self.group.id, fp_b)
            self.assertEqual(self.redis._data[key_a], 1)
            self.assertEqual(self.redis._data[key_b], 1)

    def test_xc_credential_transform_failure_denies_group_reservation(self):
        """
        A grouped XC profile whose search/replace pattern doesn't match must be
        denied a shared-pool slot, not silently treated as unlimited/unpooled.
        """
        broken = M3UAccountProfile.objects.create(
            m3u_account=self.account,
            name="broken-pattern",
            max_streams=1,
            is_active=True,
            search_pattern="no/match/here",
            replace_pattern="user1/user1pass",
        )

        self.assertIsNone(get_profile_credential_fingerprint(broken))
        self.assertFalse(group_has_capacity_for_profile(broken, self.redis))

        reserved, _, failure_reason = reserve_profile_slot(broken, self.redis)
        self.assertFalse(reserved)
        self.assertEqual(failure_reason, "credential_full")
        self.assertEqual(
            self.redis._data.get(M3URedisKeys.profile_connections(broken.id), 0), 0
        )

    def test_no_fingerprint_fails_closed_on_credential_counter(self):
        """
        A profile in an enforced ServerGroup whose login can't be fingerprinted
        must not bypass the shared-credential capacity check: the profile slot
        reservation is rolled back and the reservation is denied.
        """
        account = M3UAccount.objects.create(
            name="No creds",
            account_type="STD",
            server_group=self.group,
            max_streams=5,
        )
        profile = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        profile.max_streams = 1
        profile.save()

        with patch(
            "apps.m3u.connection_pool.get_profile_credential_fingerprint",
            return_value=None,
        ):
            reserved, _, failure_reason = reserve_profile_slot(profile, self.redis)
            self.assertFalse(reserved)
            self.assertEqual(failure_reason, "credential_full")
            self.assertEqual(get_credential_connection_count(profile, self.redis), 0)
            # Profile-level counter must be rolled back too, not left incremented.
            self.assertEqual(
                self.redis._data.get(M3URedisKeys.profile_connections(profile.id), 0), 0
            )

    def test_release_when_profile_row_deleted(self):
        profile_id = self.profile.id
        fp = get_profile_credential_fingerprint(self.profile)
        cred_key = M3URedisKeys.server_group_connections(self.group.id, fp)

        reserved, _, failure_reason = reserve_profile_slot(
            self.profile, self.redis
        )
        self.assertTrue(reserved)
        self.assertIsNone(failure_reason)
        self.profile.delete()

        release_profile_slot(profile_id, self.redis)

        self.assertEqual(self.redis._data[M3URedisKeys.profile_connections(profile_id)], 0)
        self.assertEqual(self.redis._data[cred_key], 0)
        self.assertNotIn(M3URedisKeys.profile_shared_login(profile_id), self.redis._data)

    def test_release_uses_stored_credential_key_without_db_lookup(self):
        profile_id = self.profile.id
        cred_key = M3URedisKeys.server_group_connections(
            self.group.id,
            get_profile_credential_fingerprint(self.profile),
        )

        self.assertTrue(reserve_profile_slot(self.profile, self.redis)[0])

        with patch("apps.m3u.models.M3UAccountProfile.objects.get") as mock_get:
            release_profile_slot(profile_id, self.redis)
            mock_get.assert_not_called()

        self.assertEqual(self.redis._data[M3URedisKeys.profile_connections(profile_id)], 0)
        self.assertEqual(self.redis._data[cred_key], 0)

    def test_reserve_returns_failure_reason_without_extra_checks(self):
        account2 = M3UAccount.objects.create(
            name="Reason Account",
            account_type="XC",
            username="user",
            password="pass",
            server_url="http://xc.example.com",
            server_group=self.group,
            max_streams=5,
        )
        profile2 = M3UAccountProfile.objects.get(m3u_account=account2, is_default=True)
        profile2.max_streams = 1
        profile2.save()

        self.assertTrue(reserve_profile_slot(self.profile, self.redis)[0])
        reserved, _count, reason = reserve_profile_slot(profile2, self.redis)
        self.assertFalse(reserved)
        self.assertEqual(reason, "credential_full")


class StaleAssignmentTests(TestCase):
    def test_stale_assignment_releases_counters(self):
        from apps.channels.models import Channel, Stream

        redis = FakeRedis()
        group = ServerGroup.objects.create(name="stale-group")
        account = M3UAccount.objects.create(
            name="Stale Account",
            account_type="XC",
            username="user",
            password="pass",
            server_url="http://xc.example.com",
            server_group=group,
            max_streams=5,
        )
        profile = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        profile.max_streams = 1
        profile.save()

        stream = Stream.objects.create(name="Stale Stream", m3u_account=account)
        channel = Channel.objects.create(channel_number=502, name="Stale Channel")
        channel.streams.add(stream)

        reserve_profile_slot(profile, redis)
        redis.set(M3URedisKeys.channel_stream(channel.id), stream.id)
        redis.set(M3URedisKeys.channel_profile(channel.id), profile.id)

        profile_key = M3URedisKeys.profile_connections(profile.id)
        cred_key = M3URedisKeys.server_group_connections(
            group.id, get_profile_credential_fingerprint(profile)
        )
        self.assertEqual(redis._data[profile_key], 1)
        self.assertEqual(redis._data[cred_key], 1)

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            channel._release_stale_stream_assignment(redis, stream.id)

        self.assertNotIn(M3URedisKeys.channel_stream(channel.id), redis._data)
        self.assertNotIn(M3URedisKeys.channel_profile(channel.id), redis._data)
        self.assertEqual(redis._data[profile_key], 0)
        self.assertEqual(redis._data[cred_key], 0)


class SharedStreamAssignmentTests(TestCase):
    """Two channels on one stream are each counted on their own M3U profile."""

    def setUp(self):
        from apps.channels.models import Channel, Stream

        self.redis = FakeRedis()
        self.enterContext(patch("core.utils.RedisClient.get_client", return_value=self.redis))
        self.enterContext(patch.object(Channel, "_pick_channel_to_preempt", return_value=None))
        self.account = M3UAccount.objects.create(
            name="Shared Stream Account",
            server_url="http://example.com/list.m3u",
            max_streams=1,
        )
        self.first_profile = M3UAccountProfile.objects.get(
            m3u_account=self.account, is_default=True
        )
        self.second_profile = self._profile("second login")
        stream = Stream.objects.create(
            name="Shared", url="http://example.com/1.ts", m3u_account=self.account
        )
        self.first, self.second = (
            Channel.objects.create(channel_number=number, name=f"Shared {number}")
            for number in (601, 602)
        )
        self.first.streams.add(stream)
        self.second.streams.add(stream)

    def _profile(self, name):
        return M3UAccountProfile.objects.create(
            m3u_account=self.account,
            name=name,
            max_streams=1,
            search_pattern="^(.*)$",
            replace_pattern="$1",
        )

    def _counts(self, *profiles):
        return [
            int(self.redis.get(M3URedisKeys.profile_connections(profile.id)) or 0)
            for profile in profiles
        ]

    def test_each_channel_reuses_and_releases_its_own_profile(self):
        self.assertEqual(self.first.get_stream()[1], self.first_profile.id)
        self.assertEqual(self.second.get_stream()[1], self.second_profile.id)
        self.assertEqual(self.first.get_stream()[1], self.first_profile.id)

        self.assertTrue(self.first.release_stream())
        self.assertEqual(self._counts(self.first_profile, self.second_profile), [0, 1])
        self.assertTrue(self.second.release_stream())
        self.assertEqual(self._counts(self.first_profile, self.second_profile), [0, 0])

    def test_switching_one_channel_leaves_the_other_counted(self):
        self.first.get_stream()
        self.second.get_stream()
        spare = self._profile("spare login")

        self.assertTrue(self.first.update_stream_profile(spare.id))

        self.assertEqual(
            self._counts(self.first_profile, self.second_profile, spare), [0, 1, 1]
        )


class UpdateStreamProfileTests(TestCase):
    def test_switch_updates_profile_counters_when_group_assigned(self):
        from apps.channels.models import Channel, Stream

        redis = FakeRedis()
        group = ServerGroup.objects.create(name="switch-group")
        account = M3UAccount.objects.create(
            name="Switch Account",
            account_type="XC",
            username="user",
            password="pass",
            server_url="http://xc.example.com",
            server_group=group,
            max_streams=5,
        )
        profile_a = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        profile_a.max_streams = 1
        profile_a.save()
        profile_b = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt",
            is_default=False,
            is_active=True,
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )

        stream = Stream.objects.create(name="Test Stream", m3u_account=account)
        channel = Channel.objects.create(channel_number=501, name="Switch Channel")
        channel.streams.add(stream)

        reserve_profile_slot(profile_a, redis)
        redis.set(M3URedisKeys.channel_stream(channel.id), stream.id)
        redis.set(M3URedisKeys.channel_profile(channel.id), profile_a.id)

        cred_key = M3URedisKeys.server_group_connections(
            group.id, get_profile_credential_fingerprint(profile_a)
        )
        cred_before = redis._data[cred_key]

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            self.assertTrue(channel.update_stream_profile(profile_b.id))

        self.assertEqual(int(redis.get(M3URedisKeys.channel_profile(channel.id))), profile_b.id)
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_a.id)], 0)
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_b.id)], 1)
        self.assertEqual(redis._data[cred_key], cred_before)

    def test_switch_moves_credential_counter_when_login_changes(self):
        from apps.channels.models import Channel, Stream

        redis = FakeRedis()
        group = ServerGroup.objects.create(name="cred-switch-group")
        account = M3UAccount.objects.create(
            name="Cred Switch Account",
            account_type="XC",
            username="login_a",
            password="pass_a",
            server_url="http://xc.example.com",
            server_group=group,
            max_streams=5,
        )
        profile_a = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        profile_a.max_streams = 2
        profile_a.save()
        profile_b = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt_login",
            is_default=False,
            is_active=True,
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )

        fp_a = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        fp_b = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        key_a = M3URedisKeys.server_group_connections(group.id, fp_a)
        key_b = M3URedisKeys.server_group_connections(group.id, fp_b)

        stream = Stream.objects.create(name="Cred Switch Stream", m3u_account=account)
        channel = Channel.objects.create(channel_number=503, name="Cred Switch Channel")
        channel.streams.add(stream)

        with patch(
            "apps.m3u.connection_pool.get_profile_credential_fingerprint",
            side_effect=lambda profile: fp_a if profile.id == profile_a.id else fp_b,
        ):
            reserve_profile_slot(profile_a, redis)
            reserve_profile_slot(profile_a, redis)
            redis.set(M3URedisKeys.channel_stream(channel.id), stream.id)
            redis.set(M3URedisKeys.channel_profile(channel.id), profile_a.id)
            self.assertEqual(redis._data[key_a], 2)
            self.assertNotIn(key_b, redis._data)

            with patch("core.utils.RedisClient.get_client", return_value=redis):
                self.assertTrue(channel.update_stream_profile(profile_b.id))

            self.assertEqual(redis._data[key_a], 1)
            self.assertEqual(redis._data[key_b], 1)

            release_profile_slot(profile_a.id, redis)
            self.assertEqual(redis._data[key_a], 0)
            release_profile_slot(profile_b.id, redis)
            self.assertEqual(redis._data[key_b], 0)

    def _shared_login_switch_fixture(self, *, channel_number, max_a, max_b):
        """Two profiles on one XC login (same fingerprint) with a stream on profile A."""
        from apps.channels.models import Channel, Stream

        redis = FakeRedis()
        group = ServerGroup.objects.create(name=f"shared-login-{channel_number}")
        account = M3UAccount.objects.create(
            name=f"Shared Login Account {channel_number}",
            account_type="XC",
            username="user",
            password="pass",
            server_url="http://xc.example.com",
            server_group=group,
            max_streams=5,
        )
        profile_a = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        profile_a.max_streams = max_a
        profile_a.save()
        profile_b = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt",
            is_default=False,
            is_active=True,
            max_streams=max_b,
            search_pattern="",
            replace_pattern="",
        )
        stream = Stream.objects.create(name="Shared Login Stream", m3u_account=account)
        channel = Channel.objects.create(
            channel_number=channel_number, name="Shared Login Channel"
        )
        channel.streams.add(stream)
        cred_key = M3URedisKeys.server_group_connections(
            group.id, get_profile_credential_fingerprint(profile_a)
        )
        return redis, channel, stream, profile_a, profile_b, cred_key

    def _start_stream_on(self, redis, channel, stream, profile):
        redis.set(M3URedisKeys.channel_stream(channel.id), stream.id)
        redis.set(M3URedisKeys.channel_profile(channel.id), profile.id)

    def test_switch_between_profiles_sharing_a_login_hands_release_to_new_profile(self):
        redis, channel, stream, profile_a, profile_b, cred_key = (
            self._shared_login_switch_fixture(channel_number=504, max_a=2, max_b=2)
        )
        reserve_profile_slot(profile_a, redis)
        reserve_profile_slot(profile_a, redis)
        self._start_stream_on(redis, channel, stream, profile_a)

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            self.assertTrue(channel.update_stream_profile(profile_b.id))

        self.assertEqual(redis._data[cred_key], 2)
        self.assertEqual(
            redis.get(M3URedisKeys.profile_shared_login(profile_b.id)), cred_key.encode()
        )

        release_profile_slot(profile_b.id, redis)
        self.assertEqual(redis._data[cred_key], 1)
        release_profile_slot(profile_a.id, redis)
        self.assertEqual(redis._data[cred_key], 0)
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_a.id)], 0)
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_b.id)], 0)

    def test_switch_to_unlimited_profile_with_same_login_frees_credential_slot(self):
        redis, channel, stream, profile_a, profile_b, cred_key = (
            self._shared_login_switch_fixture(channel_number=505, max_a=1, max_b=0)
        )
        reserve_profile_slot(profile_a, redis)
        self._start_stream_on(redis, channel, stream, profile_a)
        self.assertEqual(redis._data[cred_key], 1)

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            self.assertTrue(channel.update_stream_profile(profile_b.id))

        self.assertEqual(redis._data[cred_key], 0)
        self.assertNotIn(M3URedisKeys.profile_shared_login(profile_a.id), redis._data)

        release_profile_slot(profile_b.id, redis)
        self.assertEqual(redis._data[cred_key], 0)

    def test_switch_from_unlimited_profile_with_same_login_reserves_credential_slot(self):
        redis, channel, stream, profile_a, profile_b, cred_key = (
            self._shared_login_switch_fixture(channel_number=506, max_a=0, max_b=1)
        )
        reserve_profile_slot(profile_a, redis)
        self._start_stream_on(redis, channel, stream, profile_a)
        self.assertEqual(redis._data.get(cred_key, 0), 0)

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            self.assertTrue(channel.update_stream_profile(profile_b.id))

        self.assertEqual(redis._data[cred_key], 1)
        release_profile_slot(profile_b.id, redis)
        self.assertEqual(redis._data[cred_key], 0)

    def test_switch_from_unlimited_profile_rejected_when_login_pool_full(self):
        redis, channel, stream, profile_a, profile_b, cred_key = (
            self._shared_login_switch_fixture(channel_number=507, max_a=0, max_b=1)
        )
        reserve_profile_slot(profile_a, redis)
        self._start_stream_on(redis, channel, stream, profile_a)
        redis.set(cred_key, 1)

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            self.assertFalse(channel.update_stream_profile(profile_b.id))

        self.assertEqual(redis._data[cred_key], 1)
        self.assertEqual(int(redis.get(M3URedisKeys.channel_profile(channel.id))), profile_a.id)
        self.assertNotIn(M3URedisKeys.profile_shared_login(profile_b.id), redis._data)

    def test_switch_rejected_when_destination_profile_full(self):
        from apps.channels.models import Channel, Stream

        redis = FakeRedis()
        account = M3UAccount.objects.create(
            name="Ungrouped Switch Account",
            server_url="http://example.com/list.m3u",
            max_streams=1,
        )
        profile_a = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        profile_b = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt",
            is_active=True,
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )
        stream = Stream.objects.create(name="Full Stream", m3u_account=account)
        channel = Channel.objects.create(channel_number=508, name="Full Channel")
        channel.streams.add(stream)
        reserve_profile_slot(profile_a, redis)
        reserve_profile_slot(profile_b, redis)
        self._start_stream_on(redis, channel, stream, profile_a)

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            self.assertFalse(channel.update_stream_profile(profile_b.id))

        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_a.id)], 1)
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_b.id)], 1)
        self.assertEqual(int(redis.get(M3URedisKeys.channel_profile(channel.id))), profile_a.id)

    def test_teardown_right_after_the_swap_frees_the_login_slot(self):
        redis, channel, stream, profile_a, profile_b, cred_key = (
            self._shared_login_switch_fixture(channel_number=511, max_a=1, max_b=1)
        )
        reserve_profile_slot(profile_a, redis)
        self._start_stream_on(redis, channel, stream, profile_a)
        swap = connection_pool._replace_assignment

        def swap_then_release(*args, **kwargs):
            swapped = swap(*args, **kwargs)
            channel.release_stream()
            return swapped

        with patch("core.utils.RedisClient.get_client", return_value=redis), patch.object(
            connection_pool, "_replace_assignment", side_effect=swap_then_release
        ):
            self.assertTrue(channel.update_stream_profile(profile_b.id))

        self.assertEqual(redis._data[cred_key], 0)
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_a.id)], 0)
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_b.id)], 0)

    def test_own_login_slot_does_not_free_a_full_destination_profile(self):
        redis, _, _, profile_a, profile_b, _ = self._shared_login_switch_fixture(
            channel_number=510, max_a=1, max_b=1
        )
        reserve_profile_slot(profile_a, redis)

        held = {
            "current_profile_id": profile_a.id,
            "held_key": recorded_credential_key(profile_a.id, redis),
        }

        self.assertTrue(profile_available_for_channel_switch(profile_b, redis, **held))
        redis.set(M3URedisKeys.profile_connections(profile_b.id), 1)
        self.assertFalse(profile_available_for_channel_switch(profile_b, redis, **held))

    def test_switch_rolls_back_when_stream_released_during_reservation(self):
        redis, channel, stream, profile_a, profile_b, cred_key = (
            self._shared_login_switch_fixture(channel_number=509, max_a=0, max_b=1)
        )
        reserve_profile_slot(profile_a, redis)
        self._start_stream_on(redis, channel, stream, profile_a)
        incr = redis.incr

        def release_then_incr(key):
            redis.delete(M3URedisKeys.channel_profile(channel.id))
            return incr(key)

        with patch("core.utils.RedisClient.get_client", return_value=redis), patch.object(
            redis, "incr", side_effect=release_then_incr
        ):
            self.assertFalse(channel.update_stream_profile(profile_b.id))

        self.assertIsNone(redis.get(M3URedisKeys.channel_profile(channel.id)))
        self.assertEqual(redis._data[M3URedisKeys.profile_connections(profile_b.id)], 0)
        self.assertEqual(redis._data[cred_key], 0)


class VodProfileSelectionTests(TestCase):
    def test_get_m3u_profile_skips_default_when_profile_full(self):
        from apps.proxy.vod_proxy.views import _get_m3u_profile

        account = M3UAccount.objects.create(
            name="VOD multi-profile",
            account_type="XC",
            username="xc_user_a",
            password="xc_pass_a",
            server_url="http://xc.example.com",
            max_streams=1,
        )
        default = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        default.max_streams = 1
        default.save()

        alt = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt_profile",
            is_default=False,
            is_active=True,
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )

        redis = FakeRedis()
        self.assertTrue(reserve_profile_slot(default, redis)[0])

        with patch("core.utils.RedisClient.get_client", return_value=redis):
            result = _get_m3u_profile(account, None, None)

        self.assertIsNotNone(result)
        selected, _connections = result
        self.assertEqual(selected.id, alt.id)

    def test_get_m3u_profile_skips_default_when_credential_pool_full(self):
        from apps.proxy.vod_proxy.views import _get_m3u_profile

        group = ServerGroup.objects.create(name="vod-cred-pool")
        account = M3UAccount.objects.create(
            name="VOD pooled",
            account_type="XC",
            username="shared_user",
            password="shared_pass",
            server_url="http://xc.example.com",
            server_group=group,
            max_streams=5,
        )
        default = M3UAccountProfile.objects.get(m3u_account=account, is_default=True)
        default.max_streams = 1
        default.save()

        alt = M3UAccountProfile.objects.create(
            m3u_account=account,
            name="alt_login",
            is_default=False,
            is_active=True,
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )

        other_account = M3UAccount.objects.create(
            name="Other pooled account",
            account_type="XC",
            username="shared_user",
            password="shared_pass",
            server_url="http://xc.example.com",
            server_group=group,
            max_streams=5,
        )
        other_profile = M3UAccountProfile.objects.get(
            m3u_account=other_account, is_default=True
        )
        other_profile.max_streams = 1
        other_profile.save()

        fp_shared = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
        fp_alt = "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"

        redis = FakeRedis()
        with patch(
            "apps.m3u.connection_pool.get_profile_credential_fingerprint",
            side_effect=lambda profile: (
                fp_shared
                if profile.id in (default.id, other_profile.id)
                else fp_alt
            ),
        ):
            self.assertTrue(reserve_profile_slot(other_profile, redis)[0])

            with patch("core.utils.RedisClient.get_client", return_value=redis):
                result = _get_m3u_profile(account, None, None)

        self.assertIsNotNone(result)
        selected, _connections = result
        self.assertEqual(selected.id, alt.id)

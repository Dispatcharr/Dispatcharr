"""Tests for catch-up playback session API and Redis helpers."""

import time
import uuid
from unittest.mock import MagicMock, patch

from django.http import HttpResponse
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.channels.models import Channel, ChannelStream, Stream
from apps.m3u.models import M3UAccount
from apps.timeshift import sessions, views
from apps.timeshift.redis_keys import TimeshiftRedisKeys
from apps.timeshift.tests.test_views import _proxy_url
from rest_framework.test import APIRequestFactory, force_authenticate


class FakeRedisSessionStore:
    """Minimal Redis stand-in for session module tests."""

    def __init__(self):
        self.store = {}
        self.ttl = {}

    def hset(self, key, mapping=None, **kwargs):
        if mapping is None:
            mapping = kwargs
        else:
            mapping = {**mapping, **kwargs}
        bucket = self.store.setdefault(key, {})
        bucket.update({k: str(v) for k, v in mapping.items()})

    def hgetall(self, key):
        return dict(self.store.get(key, {}))

    def expire(self, key, seconds):
        self.ttl[key] = seconds

    def exists(self, key):
        return key in self.store and bool(self.store[key])

    def delete(self, key):
        self.store.pop(key, None)
        self.ttl.pop(key, None)
        return 1


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "catchup-session-tests",
        }
    },
    REST_FRAMEWORK={
        "DEFAULT_AUTHENTICATION_CLASSES": [
            "rest_framework_simplejwt.authentication.JWTAuthentication",
            "apps.accounts.authentication.ApiKeyAuthentication",
        ],
        "DEFAULT_PERMISSION_CLASSES": [
            "apps.accounts.permissions.IsAdmin",
        ],
    },
)
class CatchupSessionApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(
            username="catchup-session-user",
            user_level=User.UserLevel.STANDARD,
        )
        cls.other = User.objects.create(
            username="catchup-session-other",
            user_level=User.UserLevel.STANDARD,
        )
        cls.account = M3UAccount.objects.create(
            name="catchup-session-acct",
            server_url="http://example.test",
            account_type="XC",
            is_active=True,
        )
        cls.channel = Channel.objects.create(
            name="Catchup Session Channel",
            is_catchup=True,
            catchup_days=7,
        )
        cls.stream = Stream.objects.create(
            name="catchup-session-stream",
            url="http://example.test/live",
            m3u_account=cls.account,
            is_catchup=True,
            catchup_days=7,
            custom_properties={"stream_id": "111"},
        )
        ChannelStream.objects.create(
            channel=cls.channel, stream=cls.stream, order=0,
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.redis = FakeRedisSessionStore()

    def _create_url(self):
        return "/api/catchup/sessions/"

    @patch.object(sessions.RedisClient, "get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_post_creates_session_without_start_in_playback_url(self, _net, redis_mock):
        redis_mock.return_value = self.redis
        response = self.client.post(
            self._create_url(),
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertGreater(len(data["session_id"]), 8)
        self.assertIn(f"session_id={data['session_id']}", data["playback_url"])
        self.assertNotIn("start=", data["playback_url"])
        self.assertEqual(data["channel_uuid"], str(self.channel.uuid))
        self.assertEqual(data["start"], "2026-06-08T17:00:00Z")
        self.assertGreater(data["expires_at"], int(time.time()))
        self.assertIsNone(data["duration"])

    @patch.object(sessions.RedisClient, "get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_post_accepts_duration(self, _net, redis_mock):
        redis_mock.return_value = self.redis
        response = self.client.post(
            self._create_url(),
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
                "duration": 30,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["duration"], 30)

    @patch.object(sessions.RedisClient, "get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_post_rejects_out_of_range_duration(self, _net, redis_mock):
        redis_mock.return_value = self.redis
        response = self.client.post(
            self._create_url(),
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
                "duration": 0,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    @patch.object(sessions.RedisClient, "get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_post_rejects_non_catchup_channel(self, _net, redis_mock):
        redis_mock.return_value = self.redis
        plain = Channel.objects.create(name="no-catchup")
        response = self.client.post(
            self._create_url(),
            {"channel_uuid": str(plain.uuid), "start": "2026-06-08T17:00:00Z"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    @patch("apps.timeshift.api_views.is_catchup_enabled", return_value=False)
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_post_rejects_when_catchup_disabled(self, _net, _enabled):
        response = self.client.post(
            self._create_url(),
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Catch-up is disabled")

    @patch.object(sessions.RedisClient, "get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_delete_revokes_own_session(self, _net, redis_mock):
        redis_mock.return_value = self.redis
        created = self.client.post(
            self._create_url(),
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
            },
            format="json",
        )
        session_id = created.json()["session_id"]
        deleted = self.client.delete(f"/api/catchup/sessions/{session_id}/")
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(sessions.get_catchup_session(session_id))

    @patch.object(sessions.RedisClient, "get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_delete_rejects_other_users_session(self, _net, redis_mock):
        redis_mock.return_value = self.redis
        created = self.client.post(
            self._create_url(),
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
            },
            format="json",
        )
        session_id = created.json()["session_id"]
        self.client.force_authenticate(user=self.other)
        deleted = self.client.delete(f"/api/catchup/sessions/{session_id}/")
        self.assertEqual(deleted.status_code, 404)


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "catchup-session-position-tests",
        }
    },
    REST_FRAMEWORK={
        "DEFAULT_AUTHENTICATION_CLASSES": [
            "rest_framework_simplejwt.authentication.JWTAuthentication",
            "apps.accounts.authentication.ApiKeyAuthentication",
        ],
        "DEFAULT_PERMISSION_CLASSES": [
            "apps.accounts.permissions.IsAdmin",
        ],
    },
)
class CatchupSessionPositionApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(
            username="catchup-position-user",
            user_level=User.UserLevel.STANDARD,
        )
        cls.account = M3UAccount.objects.create(
            name="catchup-position-acct",
            server_url="http://example.test",
            account_type="XC",
            is_active=True,
        )
        cls.channel = Channel.objects.create(
            name="Catchup Position Channel",
            is_catchup=True,
            catchup_days=7,
        )
        cls.stream = Stream.objects.create(
            name="catchup-position-stream",
            url="http://example.test/live",
            m3u_account=cls.account,
            is_catchup=True,
            catchup_days=7,
            custom_properties={"stream_id": "111"},
        )
        ChannelStream.objects.create(
            channel=cls.channel, stream=cls.stream, order=0,
        )

    def setUp(self):
        from apps.timeshift.tests.test_views import _FakeRedis

        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.redis = _FakeRedis()

    def _seed_active_playback(self, session_id):
        stats_channel_id = f"{self.channel.id}_{session_id}"
        self.redis.hset(
            TimeshiftRedisKeys.channel_metadata(stats_channel_id),
            mapping={"state": "active"},
        )
        self.redis.sadd(TimeshiftRedisKeys.clients(stats_channel_id), session_id)
        self.redis.hset(
            TimeshiftRedisKeys.client_metadata(stats_channel_id, session_id),
            mapping={
                "user_id": str(self.user.id),
                "username": self.user.username,
                "programme_start": "2026-06-08T17:00:00Z",
                "position_anchor_at": "1000.0",
            },
        )
        return stats_channel_id

    @patch("apps.timeshift.api_views._trigger_timeshift_stats_update")
    @patch("apps.timeshift.api_views.RedisClient.get_client")
    @patch("apps.timeshift.stats.RedisClient.get_client")
    @patch("apps.timeshift.sessions.RedisClient.get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_position_updates_active_session(
        self, _net, sessions_redis, stats_redis, api_redis, trigger_mock,
    ):
        sessions_redis.return_value = self.redis
        stats_redis.return_value = self.redis
        api_redis.return_value = self.redis
        created = self.client.post(
            "/api/catchup/sessions/",
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
            },
            format="json",
        )
        session_id = created.json()["session_id"]
        stats_channel_id = self._seed_active_playback(session_id)

        response = self.client.post(
            f"/api/catchup/sessions/{session_id}/position/",
            {"position_secs": 842, "paused": True},
            format="json",
        )
        self.assertEqual(response.status_code, 204)
        client_key = TimeshiftRedisKeys.client_metadata(stats_channel_id, session_id)
        data = self.redis.hgetall(client_key)
        self.assertEqual(data["playback_base_secs"], "842.0")
        self.assertEqual(data["paused"], "1")
        trigger_mock.assert_called_once()

    @patch("apps.timeshift.api_views.RedisClient.get_client")
    @patch("apps.timeshift.stats.RedisClient.get_client")
    @patch("apps.timeshift.sessions.RedisClient.get_client")
    @patch("apps.timeshift.api_views.network_access_allowed", return_value=True)
    def test_position_without_playback_returns_404(
        self, _net, sessions_redis, stats_redis, api_redis,
    ):
        sessions_redis.return_value = self.redis
        stats_redis.return_value = self.redis
        api_redis.return_value = self.redis
        created = self.client.post(
            "/api/catchup/sessions/",
            {
                "channel_uuid": str(self.channel.uuid),
                "start": "2026-06-08T17:00:00Z",
            },
            format="json",
        )
        session_id = created.json()["session_id"]
        response = self.client.post(
            f"/api/catchup/sessions/{session_id}/position/",
            {"position_secs": 10},
            format="json",
        )
        self.assertEqual(response.status_code, 404)


class CatchupSessionResolveTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(
            username="catchup-resolve-user",
            user_level=User.UserLevel.STANDARD,
        )
        cls.channel = Channel.objects.create(
            name="resolve-channel",
            is_catchup=True,
        )

    def setUp(self):
        self.redis = FakeRedisSessionStore()

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_prefers_pool_user_id(self, redis_mock):
        redis_mock.return_value = self.redis
        session_id = sessions.mint_catchup_session_id()
        self.redis.hset(
            TimeshiftRedisKeys.api_session(session_id),
            mapping={
                "user_id": "999",
                "channel_uuid": str(self.channel.uuid),
                "channel_id": str(self.channel.id),
                "start": "2026-06-08T17:00:00Z",
                "created_at": "1",
            },
        )
        self.redis.hset(
            TimeshiftRedisKeys.pool(session_id),
            mapping={"user_id": str(self.user.id)},
        )
        resolved = sessions.resolve_catchup_playback(session_id, self.channel.uuid)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved[0].id, self.user.id)
        self.assertEqual(resolved[1], "2026-06-08T17:00:00Z")
        self.assertEqual(resolved[3].id, self.channel.id)
        self.assertEqual(
            self.redis.ttl[TimeshiftRedisKeys.api_session(session_id)],
            sessions.SESSION_IDLE_TTL_SECONDS,
        )

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_rejects_wrong_channel(self, redis_mock):
        redis_mock.return_value = self.redis
        session_id = sessions.mint_catchup_session_id()
        self.redis.hset(
            TimeshiftRedisKeys.api_session(session_id),
            mapping={
                "user_id": str(self.user.id),
                "channel_uuid": str(self.channel.uuid),
                "channel_id": str(self.channel.id),
                "start": "2026-06-08T17:00:00Z",
                "created_at": "1",
            },
        )
        other_uuid = uuid.uuid4()
        self.assertIsNone(
            sessions.resolve_catchup_playback(session_id, other_uuid),
        )

    @patch.object(sessions.RedisClient, "get_client")
    def test_create_and_resolve_round_trips_duration(self, redis_mock):
        redis_mock.return_value = self.redis
        payload = sessions.create_catchup_session(
            user=self.user, channel=self.channel, start="2026-06-08T17:00:00Z",
            duration=30,
        )
        self.assertEqual(payload["duration"], 30)
        resolved = sessions.resolve_catchup_playback(
            payload["session_id"], self.channel.uuid,
        )
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved[2], "30")
        self.assertEqual(resolved[3].id, self.channel.id)

    @patch.object(sessions.RedisClient, "get_client")
    def test_create_without_duration_resolves_none(self, redis_mock):
        redis_mock.return_value = self.redis
        payload = sessions.create_catchup_session(
            user=self.user, channel=self.channel, start="2026-06-08T17:00:00Z",
        )
        self.assertIsNone(payload["duration"])
        resolved = sessions.resolve_catchup_playback(
            payload["session_id"], self.channel.uuid,
        )
        self.assertIsNone(resolved[2])

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_loads_current_user_and_channel(self, redis_mock):
        # Visibility is not re-checked, but the User row is: stream limits and
        # is_active must not be frozen at mint time. Two queries: user, channel.
        redis_mock.return_value = self.redis
        self.user.stream_limit = 2
        self.user.save(update_fields=["stream_limit"])
        payload = sessions.create_catchup_session(
            user=self.user, channel=self.channel, start="2026-06-08T17:00:00Z",
        )
        self.user.stream_limit = 4
        self.user.save(update_fields=["stream_limit"])
        with self.assertNumQueries(2):
            resolved = sessions.resolve_catchup_playback(
                payload["session_id"], self.channel.uuid,
            )
        self.assertEqual(resolved[0].id, self.user.id)
        self.assertEqual(resolved[0].stream_limit, 4)
        self.assertEqual(resolved[3].id, self.channel.id)

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_does_not_recheck_visibility_for_the_session_owner(self, redis_mock):
        # Access is decided when the session is minted. A permission change
        # applies to the user's next session, not to one already playing.
        redis_mock.return_value = self.redis
        payload = sessions.create_catchup_session(
            user=self.user, channel=self.channel, start="2026-06-08T17:00:00Z",
        )
        Channel.objects.filter(pk=self.channel.pk).update(
            user_level=User.UserLevel.ADMIN
        )
        resolved = sessions.resolve_catchup_playback(
            payload["session_id"], self.channel.uuid,
        )
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved[3].id, self.channel.id)

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_rechecks_access_when_pool_names_another_user(self, redis_mock):
        # The mint-time authorization covers only the user who minted the
        # session. A live pool entry naming someone else must pass visibility.
        redis_mock.return_value = self.redis
        restricted = User.objects.create(
            username="catchup-pool-restricted", user_level=User.UserLevel.STANDARD,
        )
        admin_only = Channel.objects.create(
            name="resolve-admin-only",
            is_catchup=True,
            user_level=User.UserLevel.ADMIN,
        )
        session_id = sessions.mint_catchup_session_id()
        self.redis.hset(
            TimeshiftRedisKeys.api_session(session_id),
            mapping={
                "user_id": str(self.user.id),
                "channel_uuid": str(admin_only.uuid),
                "channel_id": str(admin_only.id),
                "start": "2026-06-08T17:00:00Z",
                "created_at": "1",
            },
        )
        self.redis.hset(
            TimeshiftRedisKeys.pool(session_id),
            mapping={"user_id": str(restricted.id)},
        )
        self.assertIsNone(
            sessions.resolve_catchup_playback(session_id, admin_only.uuid)
        )

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_rejects_malformed_record_without_touching_the_database(
        self, redis_mock,
    ):
        redis_mock.return_value = self.redis
        session_id = sessions.mint_catchup_session_id()
        self.redis.hset(
            TimeshiftRedisKeys.api_session(session_id),
            mapping={
                "user_id": str(self.user.id),
                "channel_uuid": str(self.channel.uuid),
                "channel_id": "not-a-number",
                "start": "2026-06-08T17:00:00Z",
                "created_at": "1",
            },
        )
        with self.assertNumQueries(0):
            self.assertIsNone(
                sessions.resolve_catchup_playback(session_id, self.channel.uuid)
            )

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_rejects_inactive_user(self, redis_mock):
        redis_mock.return_value = self.redis
        payload = sessions.create_catchup_session(
            user=self.user, channel=self.channel, start="2026-06-08T17:00:00Z",
        )
        session_key = TimeshiftRedisKeys.api_session(payload["session_id"])
        self.assertEqual(
            self.redis.ttl[session_key], sessions.HANDSHAKE_TTL_SECONDS,
        )
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertIsNone(
            sessions.resolve_catchup_playback(
                payload["session_id"], self.channel.uuid,
            )
        )
        # Failed authz must not refresh the idle window (probing would
        # otherwise keep a deactivated user's session alive).
        self.assertEqual(
            self.redis.ttl[session_key], sessions.HANDSHAKE_TTL_SECONDS,
        )

    @patch.object(sessions.RedisClient, "get_client")
    def test_resolve_does_not_touch_when_pool_user_fails_access(
        self, redis_mock,
    ):
        redis_mock.return_value = self.redis
        restricted = User.objects.create(
            username="catchup-pool-no-touch",
            user_level=User.UserLevel.STANDARD,
        )
        admin_only = Channel.objects.create(
            name="resolve-admin-only-no-touch",
            is_catchup=True,
            user_level=User.UserLevel.ADMIN,
        )
        session_id = sessions.mint_catchup_session_id()
        session_key = TimeshiftRedisKeys.api_session(session_id)
        self.redis.hset(
            session_key,
            mapping={
                "user_id": str(self.user.id),
                "channel_uuid": str(admin_only.uuid),
                "channel_id": str(admin_only.id),
                "start": "2026-06-08T17:00:00Z",
                "created_at": "1",
            },
        )
        self.redis.expire(session_key, sessions.HANDSHAKE_TTL_SECONDS)
        self.redis.hset(
            TimeshiftRedisKeys.pool(session_id),
            mapping={"user_id": str(restricted.id)},
        )
        self.assertIsNone(
            sessions.resolve_catchup_playback(session_id, admin_only.uuid)
        )
        self.assertEqual(
            self.redis.ttl[session_key], sessions.HANDSHAKE_TTL_SECONDS,
        )


class CatchupProxySessionAuthTests(TestCase):
    """Playback via API session without JWT."""

    def setUp(self):
        self.factory = APIRequestFactory()
        self.channel_uuid = uuid.uuid4()

    @patch("dispatcharr.utils.CoreSettings.get_network_access_settings", return_value={})
    @patch.object(views, "_serve_catchup", return_value=HttpResponse("ok"))
    @patch.object(views, "get_channel_for_user")
    @patch.object(views, "resolve_catchup_playback")
    def test_playback_enforces_user_network(self, resolve, channel_lookup, serve, _settings):
        user = MagicMock(id=42, is_authenticated=True)
        user.custom_properties = {"allowed_networks": {"STREAMS": "10.99.99.0/24"}}
        channel_lookup.return_value = MagicMock(id=8)
        resolve.return_value = (user, "2026-06-08T17:00:00Z", None, channel_lookup.return_value)
        for session in (False, True):
            for ip, expected in (("127.0.0.1", 403), ("10.99.99.1", 200)):
                query = "session_id=test" if session else "start=2026-06-08T17:00:00Z"
                request = self.factory.get(f"/proxy/catchup/{self.channel_uuid}?{query}", REMOTE_ADDR=ip)
                if not session:
                    force_authenticate(request, user=user)
                with self.subTest(session=session, ip=ip):
                    self.assertEqual(views.catchup_proxy(request, self.channel_uuid).status_code, expected)
        self.assertEqual(serve.call_count, 2)

    @patch.object(views, "resolve_catchup_playback")
    @patch.object(views, "network_access_allowed", return_value=True)
    @patch.object(views, "_serve_catchup", return_value=HttpResponse("ok"))
    @patch.object(views, "get_channel_for_user")
    def test_session_auth_without_jwt(
        self, channel_lookup, serve, _net, resolve_mock,
    ):
        user = MagicMock(id=42, is_authenticated=False)
        channel = MagicMock(id=8, uuid=self.channel_uuid)
        resolve_mock.return_value = (user, "2026-06-08T17:00:00Z", None, channel)
        request = self.factory.get(
            f"/proxy/catchup/{self.channel_uuid}?session_id=test",
        )
        response = views.catchup_proxy(request, self.channel_uuid)
        self.assertEqual(response.status_code, 200)
        serve.assert_called_once()
        channel_lookup.assert_not_called()
        _args, kwargs = serve.call_args
        self.assertEqual(_args[2], channel)
        self.assertEqual(_args[3], "2026-06-08T17:00:00Z")

    @patch.object(views, "resolve_catchup_playback", return_value=None)
    @patch.object(views, "network_access_allowed", return_value=True)
    def test_expired_session_without_jwt_returns_401(self, _net, _resolve):
        request = self.factory.get(
            f"/proxy/catchup/{self.channel_uuid}?session_id=gone",
        )
        response = views.catchup_proxy(request, self.channel_uuid)
        self.assertEqual(response.status_code, 401)

    @patch.object(views, "resolve_catchup_playback")
    @patch.object(views, "network_access_allowed", return_value=True)
    def test_mismatched_jwt_and_session_returns_403(self, _net, resolve_mock):
        resolve_mock.return_value = (
            MagicMock(id=1),
            "2026-06-08T17:00:00Z",
            None,
            MagicMock(id=8),
        )
        request = self.factory.get(
            f"/proxy/catchup/{self.channel_uuid}?session_id=test",
        )
        other = MagicMock(id=2, is_authenticated=True)
        force_authenticate(request, user=other)
        response = views.catchup_proxy(request, self.channel_uuid)
        self.assertEqual(response.status_code, 403)

    @patch.object(views, "network_access_allowed", return_value=True)
    @patch.object(views, "_serve_catchup", return_value=HttpResponse("ok"))
    @patch.object(views, "get_channel_for_user")
    def test_legacy_jwt_start_still_works(self, channel_lookup, serve, _net):
        user = MagicMock(id=1, is_authenticated=True)
        channel_lookup.return_value = MagicMock(
            id=8, uuid=self.channel_uuid,
        )
        request = self.factory.get(
            f"/proxy/catchup/{self.channel_uuid}?start=2026-06-08T17:00:00Z",
        )
        force_authenticate(request, user=user)
        response = views.catchup_proxy(request, self.channel_uuid)
        self.assertEqual(response.status_code, 200)
        serve.assert_called_once()

    def test_xc_path_unchanged(self):
        request = self.factory.get(_proxy_url())
        with patch.object(views, "authorize_xc_client", return_value=(MagicMock(id=1), None)), \
             patch.object(views, "get_channel_for_user") as channel_lookup, \
             patch.object(views, "_serve_catchup", return_value=HttpResponse("ok")) as serve:
            channel_lookup.return_value = MagicMock(id=8)
            response = views.timeshift_proxy(
                request, "u", "p", "40", "2026-06-08:17-00", "8.ts",
            )
        self.assertEqual(response.status_code, 200)
        serve.assert_called_once()

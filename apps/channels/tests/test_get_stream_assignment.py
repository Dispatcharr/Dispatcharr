"""Tests for Channel.get_stream() assignment reuse and stale cleanup."""

from unittest.mock import patch

from django.test import TestCase

from apps.m3u.redis_keys import M3URedisKeys
from apps.channels.models import Channel, ChannelStream, Stream
from apps.m3u.models import M3UAccount, M3UAccountProfile
from apps.proxy.live_proxy.constants import ChannelMetadataField, ChannelState
from apps.proxy.live_proxy.redis_keys import RedisKeys


class FakeAssignmentRedis:
    """In-memory Redis for channel stream assignment tests."""

    def __init__(self):
        self._strings = {}
        self._hashes = {}

    def _decode(self, value):
        if isinstance(value, bytes):
            return value.decode()
        return value

    def get(self, key):
        value = self._strings.get(key)
        if value is None:
            return None
        if isinstance(value, int):
            return str(value).encode()
        return str(value).encode()

    def set(self, key, value):
        self._strings[key] = value

    def delete(self, key):
        existed = key in self._strings or key in self._hashes
        self._strings.pop(key, None)
        self._hashes.pop(key, None)
        return 1 if existed else 0

    def getdel(self, key):
        value = self.get(key)
        self._strings.pop(key, None)
        return value

    def exists(self, key):
        return key in self._strings or key in self._hashes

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
        deleted = 0
        for field in fields:
            if field in bucket:
                del bucket[field]
                deleted += 1
        return deleted

    def incr(self, key):
        current = int(self._decode(self.get(key)) or 0)
        current += 1
        self._strings[key] = current
        return current

    def decr(self, key):
        current = int(self._decode(self.get(key)) or 0)
        current -= 1
        self._strings[key] = current
        return current


class ChannelGetStreamAssignmentTests(TestCase):
    def setUp(self):
        self.redis = FakeAssignmentRedis()
        self.account = M3UAccount.objects.create(
            name="assignment-test",
            account_type="XC",
            username="user",
            password="pass",
            max_streams=5,
        )
        self.profile = M3UAccountProfile.objects.get(
            m3u_account=self.account, is_default=True
        )
        self.profile.max_streams = 2
        self.profile.save()

        self.stream = Stream.objects.create(
            name="Test Stream",
            url="http://example.com/live/user/pass/1.ts",
            m3u_account=self.account,
        )
        self.channel = Channel.objects.create(channel_number=501, name="Assignment Ch")
        ChannelStream.objects.create(channel=self.channel, stream=self.stream, order=0)

        self.metadata_key = RedisKeys.channel_metadata(str(self.channel.uuid))

    def _seed_assignment(self):
        self.redis.set(M3URedisKeys.channel_stream(self.channel.id), self.stream.id)
        self.redis.set(M3URedisKeys.channel_profile(self.channel.id), self.profile.id)

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.channels.models.reserve_profile_slot")
    def test_reuses_assignment_when_proxy_active(
        self, mock_reserve, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self._seed_assignment()
        self.redis.hset(
            self.metadata_key,
            {ChannelMetadataField.STATE: ChannelState.ACTIVE},
        )

        stream_id, profile_id, error, slot_reserved = self.channel.get_stream()

        self.assertEqual(stream_id, self.stream.id)
        self.assertEqual(profile_id, self.profile.id)
        self.assertIsNone(error)
        self.assertFalse(slot_reserved)
        mock_reserve.assert_not_called()

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.channels.models.reserve_profile_slot")
    def test_reuses_assignment_during_init_before_metadata(
        self, mock_reserve, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self._seed_assignment()

        stream_id, profile_id, error, slot_reserved = self.channel.get_stream()

        self.assertEqual(stream_id, self.stream.id)
        self.assertEqual(profile_id, self.profile.id)
        self.assertIsNone(error)
        self.assertFalse(slot_reserved)
        mock_reserve.assert_not_called()

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    @patch("apps.channels.models.reserve_profile_slot")
    def test_releases_stale_assignment_when_proxy_stopped(
        self, mock_reserve, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        mock_reserve.return_value = (True, 1, None)
        self._seed_assignment()
        self.redis.hset(
            self.metadata_key,
            {ChannelMetadataField.STATE: ChannelState.STOPPED},
        )

        stream_id, profile_id, error, slot_reserved = self.channel.get_stream()

        mock_release.assert_called_once_with(self.profile.id, self.redis)
        mock_reserve.assert_called_once()
        self.assertEqual(stream_id, self.stream.id)
        self.assertEqual(profile_id, self.profile.id)
        self.assertTrue(slot_reserved)

    @patch("apps.channels.models.RedisClient.get_client")
    def test_stream_assignment_is_reusable_during_init_pending(self, mock_get_client):
        mock_get_client.return_value = self.redis
        self._seed_assignment()

        self.assertTrue(
            self.channel._stream_assignment_is_reusable(self.redis)
        )

    @patch("apps.channels.models.RedisClient.get_client")
    def test_stream_assignment_not_reusable_when_stopped(self, mock_get_client):
        mock_get_client.return_value = self.redis
        self._seed_assignment()
        self.redis.hset(
            self.metadata_key,
            {ChannelMetadataField.STATE: ChannelState.STOPPED},
        )

        self.assertFalse(
            self.channel._stream_assignment_is_reusable(self.redis)
        )


class StreamScopedPreviewAssignmentTests(TestCase):
    """Stream.get_stream(preferred_profile_id) keeps one slot per M3U profile."""

    def setUp(self):
        self.redis = FakeAssignmentRedis()
        self.account = M3UAccount.objects.create(
            name="scoped-preview-test",
            account_type="XC",
            username="user",
            password="pass",
            max_streams=5,
        )
        self.profile = M3UAccountProfile.objects.get(
            m3u_account=self.account, is_default=True
        )
        self.stream = Stream.objects.create(
            name="Scoped Stream",
            url="http://example.com/live/user/pass/2.ts",
            m3u_account=self.account,
            stream_hash="scopedhash",
        )
        self.scoped_key = M3URedisKeys.pinned_preview_profile(self.stream.id, self.profile.id)
        self.metadata_key = RedisKeys.channel_metadata(
            f"scopedhash.p{self.profile.id}"
        )

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.channels.models.reserve_profile_slot", return_value=(True, 1, None))
    def test_reserves_scoped_slot_without_unscoped_keys(
        self, mock_reserve, mock_get_client
    ):
        mock_get_client.return_value = self.redis

        result = self.stream.get_stream(preferred_profile_id=self.profile.id)

        self.assertEqual(result, (self.stream.id, self.profile.id, None, True))
        mock_reserve.assert_called_once()
        self.assertTrue(self.redis.exists(self.scoped_key))
        self.assertFalse(self.redis.exists(M3URedisKeys.channel_profile(self.stream.id)))
        self.assertFalse(self.redis.exists(M3URedisKeys.channel_stream(self.stream.id)))

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.channels.models.reserve_profile_slot")
    def test_reuses_slot_while_preview_worker_active(
        self, mock_reserve, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.scoped_key, self.profile.id)
        self.redis.hset(
            self.metadata_key, {ChannelMetadataField.STATE: ChannelState.ACTIVE}
        )

        result = self.stream.get_stream(preferred_profile_id=self.profile.id)

        self.assertEqual(result, (self.stream.id, self.profile.id, None, False))
        mock_reserve.assert_not_called()

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    @patch("apps.channels.models.reserve_profile_slot", return_value=(True, 1, None))
    def test_stale_slot_is_released_and_reserved_again(
        self, mock_reserve, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.scoped_key, self.profile.id)
        self.redis.hset(
            self.metadata_key,
            {
                ChannelMetadataField.STATE: ChannelState.STOPPED,
                ChannelMetadataField.STREAM_ID: self.stream.id,
                ChannelMetadataField.M3U_PROFILE: self.profile.id,
            },
        )

        result = self.stream.get_stream(preferred_profile_id=self.profile.id)

        mock_release.assert_called_once_with(self.profile.id, self.redis)
        mock_reserve.assert_called_once()
        self.assertEqual(result, (self.stream.id, self.profile.id, None, True))
        self.assertEqual(
            self.redis.hget(self.metadata_key, ChannelMetadataField.STATE),
            ChannelState.STOPPED,
        )
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.M3U_PROFILE)
        )
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.STREAM_ID)
        )

    @patch("apps.channels.models.RedisClient.get_client")
    def test_unknown_profile_is_rejected(self, mock_get_client):
        mock_get_client.return_value = self.redis

        stream_id, profile_id, error, slot_reserved = self.stream.get_stream(
            preferred_profile_id=self.profile.id + 9999
        )

        self.assertIsNone(stream_id)
        self.assertIsNone(profile_id)
        self.assertIsNotNone(error)
        self.assertFalse(slot_reserved)

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    def test_release_scoped_slot_leaves_unscoped_assignment(
        self, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.scoped_key, self.profile.id)
        self.redis.set(M3URedisKeys.channel_profile(99), self.profile.id)

        released = self.stream.release_stream(m3u_profile_id=self.profile.id)

        self.assertTrue(released)
        mock_release.assert_called_once_with(self.profile.id, self.redis)
        self.assertFalse(self.redis.exists(self.scoped_key))
        self.assertTrue(self.redis.exists(M3URedisKeys.channel_profile(99)))

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    def test_release_without_scoped_key_is_noop(self, mock_release, mock_get_client):
        mock_get_client.return_value = self.redis

        self.assertFalse(self.stream.release_stream(m3u_profile_id=self.profile.id))
        mock_release.assert_not_called()

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    def test_scoped_release_clears_metadata_to_prevent_double_decr(
        self, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.scoped_key, self.profile.id)
        self.redis.hset(
            self.metadata_key,
            {
                ChannelMetadataField.STREAM_ID: self.stream.id,
                ChannelMetadataField.M3U_PROFILE: self.profile.id,
            },
        )

        self.assertTrue(self.stream.release_stream(m3u_profile_id=self.profile.id))
        mock_release.assert_called_once_with(self.profile.id, self.redis)
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.M3U_PROFILE)
        )
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.STREAM_ID)
        )


class StreamDefaultPreviewAssignmentTests(TestCase):
    """Default stream_hash previews use :preview keys, not channel assignments."""

    def setUp(self):
        self.redis = FakeAssignmentRedis()
        self.account = M3UAccount.objects.create(
            name="default-preview-test",
            account_type="XC",
            username="user",
            password="pass",
            max_streams=5,
        )
        self.profile = M3UAccountProfile.objects.get(
            m3u_account=self.account, is_default=True
        )
        self.stream = Stream.objects.create(
            name="Default Preview Stream",
            url="http://example.com/live/user/pass/3.ts",
            m3u_account=self.account,
            stream_hash="defaulthash",
        )
        self.preview_key = M3URedisKeys.preview_profile(self.stream.id)
        self.channel_key = M3URedisKeys.channel_profile(99)
        self.metadata_key = RedisKeys.channel_metadata(self.stream.stream_hash)

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.channels.models.reserve_profile_slot", return_value=(True, 1, None))
    def test_reserves_preview_key_without_channel_keys(
        self, mock_reserve, mock_get_client
    ):
        mock_get_client.return_value = self.redis

        result = self.stream.get_stream()

        self.assertEqual(result, (self.stream.id, self.profile.id, None, True))
        mock_reserve.assert_called_once()
        self.assertTrue(self.redis.exists(self.preview_key))
        self.assertFalse(self.redis.exists(self.channel_key))
        self.assertFalse(self.redis.exists(M3URedisKeys.channel_stream(self.stream.id)))

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.channels.models.reserve_profile_slot", return_value=(True, 2, None))
    def test_does_not_adopt_live_channel_assignment(
        self, mock_reserve, mock_get_client
    ):
        """Previewing a stream a channel started on must take its own slot."""
        mock_get_client.return_value = self.redis
        self.redis.set(self.channel_key, self.profile.id)
        self.redis.set(M3URedisKeys.channel_stream(99), self.stream.id)

        result = self.stream.get_stream()

        self.assertEqual(result, (self.stream.id, self.profile.id, None, True))
        mock_reserve.assert_called_once()
        self.assertEqual(int(self.redis.get(self.preview_key)), self.profile.id)
        self.assertEqual(int(self.redis.get(self.channel_key)), self.profile.id)
        self.assertEqual(int(self.redis.get(M3URedisKeys.channel_stream(99))), self.stream.id)

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    def test_release_leaves_channel_assignment_intact(
        self, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.preview_key, self.profile.id)
        self.redis.set(self.channel_key, self.profile.id)
        self.redis.hset(
            self.metadata_key,
            {
                ChannelMetadataField.STREAM_ID: self.stream.id,
                ChannelMetadataField.M3U_PROFILE: self.profile.id,
            },
        )

        self.assertTrue(self.stream.release_stream())

        mock_release.assert_called_once_with(self.profile.id, self.redis)
        self.assertFalse(self.redis.exists(self.preview_key))
        self.assertTrue(self.redis.exists(self.channel_key))
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.M3U_PROFILE)
        )
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.STREAM_ID)
        )

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    def test_release_without_preview_key_does_not_touch_channel_key(
        self, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.channel_key, self.profile.id)

        self.assertFalse(self.stream.release_stream())

        mock_release.assert_not_called()
        self.assertTrue(self.redis.exists(self.channel_key))

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.channels.models.reserve_profile_slot")
    def test_reuses_preview_slot_while_worker_active(
        self, mock_reserve, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.preview_key, self.profile.id)
        self.redis.hset(
            self.metadata_key, {ChannelMetadataField.STATE: ChannelState.ACTIVE}
        )

        result = self.stream.get_stream()

        self.assertEqual(result, (self.stream.id, self.profile.id, None, False))
        mock_reserve.assert_not_called()

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    @patch("apps.channels.models.reserve_profile_slot", return_value=(True, 1, None))
    def test_stale_preview_slot_is_released_and_reserved_again(
        self, mock_reserve, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.preview_key, self.profile.id)
        self.redis.hset(
            self.metadata_key,
            {
                ChannelMetadataField.STATE: ChannelState.STOPPED,
                ChannelMetadataField.STREAM_ID: self.stream.id,
                ChannelMetadataField.M3U_PROFILE: self.profile.id,
            },
        )

        result = self.stream.get_stream()

        mock_release.assert_called_once_with(self.profile.id, self.redis)
        mock_reserve.assert_called_once()
        self.assertEqual(result, (self.stream.id, self.profile.id, None, True))
        self.assertEqual(
            self.redis.hget(self.metadata_key, ChannelMetadataField.STATE),
            ChannelState.STOPPED,
        )
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.M3U_PROFILE)
        )
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.STREAM_ID)
        )

    @patch("apps.channels.models.RedisClient.get_client")
    @patch("apps.proxy.live_proxy.slot_release.release_profile_slot")
    @patch("apps.channels.models.reserve_profile_slot", return_value=(False, 1, "full"))
    def test_stale_release_clears_metadata_when_rereserve_fails(
        self, mock_reserve, mock_release, mock_get_client
    ):
        mock_get_client.return_value = self.redis
        self.redis.set(self.preview_key, self.profile.id)
        self.redis.set(self.channel_key, self.profile.id)
        self.redis.hset(
            self.metadata_key,
            {
                ChannelMetadataField.STATE: ChannelState.STOPPED,
                ChannelMetadataField.STREAM_ID: self.stream.id,
                ChannelMetadataField.M3U_PROFILE: self.profile.id,
            },
        )

        stream_id, profile_id, error, slot_reserved = self.stream.get_stream()

        self.assertIsNone(stream_id)
        self.assertIsNone(profile_id)
        self.assertFalse(slot_reserved)
        self.assertIsNotNone(error)
        mock_release.assert_called_once_with(self.profile.id, self.redis)
        mock_reserve.assert_called_once()
        self.assertFalse(self.redis.exists(self.preview_key))
        self.assertTrue(self.redis.exists(self.channel_key))
        self.assertIsNone(
            self.redis.hget(self.metadata_key, ChannelMetadataField.M3U_PROFILE)
        )
        self.assertEqual(
            self.redis.hget(self.metadata_key, ChannelMetadataField.STATE),
            ChannelState.STOPPED,
        )

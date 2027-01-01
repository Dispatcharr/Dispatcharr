"""Connect profile_used must report the channel Stream Profile, not an M3U profile id."""

from unittest.mock import patch

from django.test import TestCase

from apps.m3u.redis_keys import M3URedisKeys
from apps.channels.models import Channel, ChannelStream, Stream
from apps.m3u.models import M3UAccount, M3UAccountProfile
from apps.proxy.live_proxy.constants import ChannelMetadataField
from apps.proxy.live_proxy.redis_keys import RedisKeys
from core.models import STREAM_SETTINGS_KEY, CoreSettings, StreamProfile
from core.utils import dispatch_event_system


class FakeConnectRedis:
    """In-memory Redis for Connect payload enrichment."""

    def __init__(self):
        self._strings = {}
        self._hashes = {}

    def get(self, key):
        value = self._strings.get(key)
        if value is None:
            return None
        return str(value)

    def set(self, key, value):
        self._strings[key] = value

    def delete(self, key):
        self._strings.pop(key, None)
        self._hashes.pop(key, None)

    def hget(self, key, field):
        return self._hashes.get(key, {}).get(field)

    def hset(self, key, mapping=None, **kwargs):
        bucket = self._hashes.setdefault(key, {})
        if mapping:
            bucket.update(mapping)
        bucket.update(kwargs)


class DispatchEventProfileUsedTests(TestCase):
    def setUp(self):
        self.live_profile = StreamProfile.objects.create(
            name="Live Transcode",
            command="ffmpeg",
            parameters="-i {streamUrl} -c copy -f mpegts pipe:1",
        )
        self.decoy_profile = StreamProfile.objects.create(
            name="Decoy Profile",
            command="ffmpeg",
            parameters="-i {streamUrl} -c copy -f mpegts pipe:1",
        )
        self.default_profile = StreamProfile.objects.create(
            name="Default Proxy",
            command="",
            parameters="",
        )
        CoreSettings._update_group(
            STREAM_SETTINGS_KEY,
            "Stream Settings",
            {"default_stream_profile": self.default_profile.id},
        )

        self.account = M3UAccount.objects.create(
            name="profile-used-provider",
            account_type="XC",
            username="user",
            password="pass",
            max_streams=2,
        )
        self.m3u_profile = M3UAccountProfile.objects.get(
            m3u_account=self.account, is_default=True
        )
        self.stream = Stream.objects.create(
            name="News Feed",
            url="http://example.com/live/news.ts",
            m3u_account=self.account,
        )
        self.channel = Channel.objects.create(
            channel_number=1767,
            name="News",
            stream_profile=self.live_profile,
        )
        ChannelStream.objects.create(
            channel=self.channel, stream=self.stream, order=0
        )
        self.redis = FakeConnectRedis()
        self.metadata_key = RedisKeys.channel_metadata(str(self.channel.uuid))
        CoreSettings.invalidate_group_cache(STREAM_SETTINGS_KEY)

    def _dispatch(self, event_type="channel_start", **details):
        captured = {}

        def fake_trigger(event, payload):
            captured["event"] = event
            captured["payload"] = dict(payload)

        with patch(
            "core.utils.RedisClient.get_client", return_value=self.redis
        ), patch("apps.connect.utils.trigger_event", side_effect=fake_trigger):
            dispatch_event_system(
                event_type,
                channel_id=str(self.channel.uuid),
                channel_name=self.channel.name,
                **details,
            )
        return captured["payload"]

    def test_channel_start_uses_channel_stream_profile_when_m3u_id_collides(self):
        """M3U assignment ids must not be looked up as Stream Profile ids."""
        self.redis.set(M3URedisKeys.channel_stream(self.channel.id), self.stream.id)
        # Seed the assignment key with a Stream Profile id that is not the
        # profile playback selected. The old lookup would report this decoy.
        self.redis.set(M3URedisKeys.channel_profile(self.channel.id), self.decoy_profile.id)

        payload = self._dispatch(stream_id=self.stream.id)

        self.assertEqual(payload["profile_used"], "Live Transcode")
        self.assertEqual(payload["provider_name"], "profile-used-provider")

    def test_live_metadata_profile_wins_over_channel_row(self):
        self.channel.stream_profile = self.default_profile
        self.channel.save(update_fields=["stream_profile"])
        self.redis.hset(
            self.metadata_key,
            mapping={ChannelMetadataField.STREAM_PROFILE: str(self.live_profile.id)},
        )

        payload = self._dispatch(stream_id=self.stream.id)

        self.assertEqual(payload["profile_used"], "Live Transcode")

    def test_default_stream_profile_is_used_when_channel_has_none(self):
        self.channel.stream_profile = None
        self.channel.save(update_fields=["stream_profile"])
        self.redis.set(M3URedisKeys.channel_profile(self.channel.id), self.m3u_profile.id)

        payload = self._dispatch(stream_id=self.stream.id)

        self.assertEqual(payload["profile_used"], "Default Proxy")

    def test_channel_stop_still_reports_profile_after_assignment_keys_are_cleared(self):
        payload = self._dispatch("channel_stop")

        self.assertEqual(payload["profile_used"], "Live Transcode")
        self.assertNotIn("stream_id", payload)

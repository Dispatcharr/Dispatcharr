from django.test import SimpleTestCase

from apps.m3u.redis_keys import M3URedisKeys


class M3URedisKeyLayoutTests(SimpleTestCase):
    def test_every_connection_key_sits_under_the_m3u_parent(self):
        """Plugins and operators read these names, so a change must be deliberate."""
        self.assertEqual(M3URedisKeys.channel_stream(1), "m3u:channel:1:stream")
        self.assertEqual(M3URedisKeys.channel_profile(1), "m3u:channel:1:profile")
        self.assertEqual(M3URedisKeys.preview_profile(2), "m3u:preview:2:profile")
        self.assertEqual(
            M3URedisKeys.pinned_preview_profile(2, 3), "m3u:preview:2:pinned:3"
        )
        self.assertEqual(
            M3URedisKeys.profile_connections(3), "m3u:profile:3:connections"
        )
        self.assertEqual(
            M3URedisKeys.profile_shared_login(3), "m3u:profile:3:shared_login"
        )
        self.assertEqual(
            M3URedisKeys.server_group_connections(4, "a" * 64),
            "m3u:server_group:4:connections:" + "a" * 16,
        )

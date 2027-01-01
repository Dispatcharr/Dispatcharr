"""
Redis keys for M3U provider connection accounting.

Live channels, stream previews, and VOD draw on the same provider connections,
so their keys share the ``m3u:`` parent::

    m3u:channel:{channel_id}:stream
    m3u:channel:{channel_id}:profile
    m3u:preview:{stream_id}:profile
    m3u:preview:{stream_id}:pinned:{profile_id}
    m3u:profile:{profile_id}:connections
    m3u:profile:{profile_id}:shared_login
    m3u:server_group:{group_id}:connections:{fingerprint}

Every id is a database id. A channel's id is not its channel number.
"""


class M3URedisKeys:
    @staticmethod
    def channel_stream(channel_id) -> str:
        """Id of the stream a running channel is assigned to."""
        return f"m3u:channel:{channel_id}:stream"

    @staticmethod
    def channel_profile(channel_id) -> str:
        """Id of the M3U profile a channel's connection is counted on.

        Held per channel, because channels sharing a stream can be counted on
        different profiles.
        """
        return f"m3u:channel:{channel_id}:profile"

    @staticmethod
    def preview_profile(stream_id) -> str:
        """Id of the M3U profile a stream preview's connection is counted on.

        Separate from the channel keys, so stopping a preview never frees a
        channel's connection.
        """
        return f"m3u:preview:{stream_id}:profile"

    @staticmethod
    def pinned_preview_profile(stream_id, profile_id) -> str:
        """Same, for a preview limited to one M3U profile."""
        return f"m3u:preview:{stream_id}:pinned:{profile_id}"

    @staticmethod
    def profile_connections(profile_id) -> str:
        """Number of connections in use on an M3U profile."""
        return f"m3u:profile:{profile_id}:connections"

    @staticmethod
    def profile_shared_login(profile_id) -> str:
        """Key of the shared login counter this profile's connections also use.

        Lets a release find that counter after the profile row is gone.
        """
        return f"m3u:profile:{profile_id}:shared_login"

    @staticmethod
    def server_group_connections(group_id, fingerprint: str) -> str:
        """Number of connections on one provider login within a Server Group."""
        return f"m3u:server_group:{group_id}:connections:{fingerprint[:16]}"

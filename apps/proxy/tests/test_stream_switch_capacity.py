"""Which connection slot a stream switch takes, and what happens without one.

For the races, the second request runs after the first has picked its profile
but before it commits, which is the window where both used to be granted the
last connection.
"""

import json
import threading
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.m3u.redis_keys import M3URedisKeys
from apps.accounts.models import User
from apps.channels.models import Channel, Stream
from apps.m3u.connection_pool import (
    get_profile_credential_fingerprint,
    reserve_profile_slot,
)
from apps.m3u.models import M3UAccount, M3UAccountProfile, ServerGroup
from apps.m3u.tests.test_connection_pool import FakeRedis
from apps.proxy.live_proxy.constants import (
    ChannelMetadataField,
    EventType,
    SwitchOutcome,
)
from apps.proxy.live_proxy.input.manager import StreamManager
from apps.proxy.live_proxy.redis_keys import RedisKeys
from apps.proxy.live_proxy.server import ProxyServer
from apps.proxy.live_proxy.services.channel_service import ChannelService
from apps.proxy.live_proxy.tests.test_buffering_state_recovery import (
    _DictRedis,
    _make_stream_manager,
)
from apps.proxy.live_proxy.tests.test_event_stream_attribution import (
    _make_switchable_manager,
)
from apps.proxy.live_proxy.url_utils import (
    NO_CAPACITY_ERROR,
    SWITCH_IN_PROGRESS_ERROR,
    get_alternate_streams,
)
from core.models import StreamProfile


class ProxyRedis(FakeRedis):
    """Counter fake that also serves the proxy's decoded reads and metadata."""

    def get(self, key):
        value = self._data.get(key)
        return None if value is None else str(value)

    def setex(self, key, ttl, value):
        self.set(key, value)

    def type(self, key):
        return "hash" if key in self._hashes else "none"

    def hset(self, key, field=None, value=None, mapping=None):
        bucket = self._hashes.setdefault(key, {})
        if field is not None:
            bucket[field] = str(value)
        bucket.update({name: str(item) for name, item in (mapping or {}).items()})


class ConcurrentSwitchCapacityTests(TestCase):
    def setUp(self):
        self.redis = ProxyRedis()
        self.redis.scan_iter = MagicMock(return_value=[])
        self.proxy = MagicMock()
        self.proxy.redis_client = self.redis
        self.proxy.worker_id = "owner"
        self.proxy.am_i_owner.return_value = True
        self.proxy.check_if_channel_exists.return_value = True
        self.proxy.stream_managers = {}
        self.proxy.stream_buffers = {}

        admin = User.objects.create_user(
            username="switch-admin", password="x", user_level=User.UserLevel.ADMIN
        )
        self.client = APIClient()
        self.client.force_authenticate(admin)

        self.enterContext(patch.object(ProxyServer, "get_instance", return_value=self.proxy))
        self.enterContext(patch("core.utils.RedisClient.get_client", return_value=self.redis))
        self.enterContext(patch("django.db.connection"))
        for module in ("views", "url_utils", "services.channel_service"):
            self.enterContext(patch(f"apps.proxy.live_proxy.{module}.close_old_connections"))
        self.enterContext(patch("apps.proxy.live_proxy.input.manager.log_system_event"))
        self.enterContext(patch.object(StreamManager, "_clear_connection_failure_history"))
        self.close_connection = self.enterContext(
            patch.object(StreamManager, "_close_socket", autospec=True)
        )

        self.primary = self._account("primary", max_streams=2)
        # Set on each channel so no test depends on the cached default setting.
        self.stream_profile = StreamProfile.objects.create(name="switch-test")

    def _account(self, name, *, max_streams, login=None, group=None):
        account = M3UAccount.objects.create(
            name=name,
            server_url=f"http://{name}.example/list.m3u",
            username=login or "",
            password=login or "",
            server_group=group,
            max_streams=max_streams,
        )
        return M3UAccountProfile.objects.get(m3u_account=account, is_default=True)

    def _running_channel(self, number, backup, *, current=None):
        """A channel playing its primary stream, with one backup stream.

        current is the profile it is counted on, the primary one by default.
        """
        current = current or self.primary
        channel = Channel.objects.create(
            channel_number=number,
            name=f"Channel {number}",
            stream_profile=self.stream_profile,
        )
        primary, fallback = (
            Stream.objects.create(
                name=f"{profile.m3u_account.name}-{number}-{order}",
                url=f"http://{profile.m3u_account.name}.example/{number}-{order}.ts",
                m3u_account=profile.m3u_account,
            )
            for order, profile in enumerate((current, backup))
        )
        for order, stream in enumerate((primary, fallback)):
            channel.streams.add(stream, through_defaults={"order": order})

        reserve_profile_slot(current, self.redis)
        self.redis.set(M3URedisKeys.channel_stream(channel.id), primary.id)
        self.redis.set(M3URedisKeys.channel_profile(channel.id), current.id)
        self.redis.hset(
            RedisKeys.channel_metadata(str(channel.uuid)),
            mapping={
                ChannelMetadataField.STREAM_ID: primary.id,
                ChannelMetadataField.M3U_PROFILE: current.id,
                ChannelMetadataField.URL: primary.url,
            },
        )
        manager = _make_switchable_manager(
            current_stream_id=primary.id, url=primary.url, redis_client=self.redis
        )
        manager.channel_id = str(channel.uuid)
        self.proxy.stream_managers[str(channel.uuid)] = manager
        return channel, primary, fallback, manager

    def _add_stream(self, channel, profile, order):
        stream = Stream.objects.create(
            name=f"{profile.m3u_account.name}-{channel.channel_number}-{order}",
            url=f"http://{profile.m3u_account.name}.example/extra-{order}.ts",
            m3u_account=profile.m3u_account,
        )
        channel.streams.add(stream, through_defaults={"order": order})
        return stream

    def _race(self, first_request, second_request):
        """Run second_request between first_request's check and its commit."""
        commit = ChannelService.change_stream_url
        second = []

        def interleave(*args, **kwargs):
            if not second:
                second.append(None)
                second[0] = second_request()
            return commit(*args, **kwargs)

        with patch.object(ChannelService, "change_stream_url", side_effect=interleave):
            first = first_request()
        return first, second[0]

    def _count(self, key):
        return int(self.redis.get(key) or 0)

    def _assert_still_on_primary(self, channel, primary, manager):
        self.assertEqual(manager.url, primary.url)
        self.assertEqual(manager.current_stream_id, primary.id)
        self.assertEqual(self._count(M3URedisKeys.channel_profile(channel.id)), self.primary.id)
        metadata_key = RedisKeys.channel_metadata(str(channel.uuid))
        self.assertEqual(
            self.redis.hget(metadata_key, ChannelMetadataField.URL), primary.url
        )
        self.assertEqual(
            self.redis.hget(metadata_key, ChannelMetadataField.STREAM_ID), str(primary.id)
        )

    def test_switch_records_the_stream_now_playing(self):
        backup = self._account("backup", max_streams=1)
        for number, destination in ((916, backup), (917, self.primary)):
            with self.subTest(moves_profile=destination != self.primary):
                channel, _, fallback, _ = self._running_channel(number, destination)

                response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self._count(M3URedisKeys.channel_stream(channel.id)), fallback.id
                )

    def test_recording_the_stream_does_not_undo_a_release(self):
        channel, _, fallback, _ = self._running_channel(918, self.primary)
        self.redis.delete(M3URedisKeys.channel_stream(channel.id))

        self.assertTrue(
            channel.update_stream_profile(self.primary.id, stream_id=fallback.id)
        )

        self.assertFalse(self.redis.exists(M3URedisKeys.channel_stream(channel.id)))

    def test_unlimited_profile_is_not_counted_when_switched_to(self):
        unlimited = self._account("unlimited", max_streams=0)
        channel, _, fallback, manager = self._running_channel(919, unlimited)

        response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(manager.url, fallback.url)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(unlimited.id)), 0)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 0)

    def test_stop_during_a_switch_frees_the_slot_it_moved_to(self):
        backup = self._account("backup", max_streams=1)
        channel, _, fallback, manager = self._running_channel(920, backup)

        def stop_while_closing(_manager):
            _manager.stopping = True

        self.close_connection.side_effect = stop_while_closing
        outcome = ChannelService.apply_manual_switch(
            manager, manager.channel_id, fallback.url,
            stream_id=fallback.id, m3u_profile_id=backup.id, channel=channel,
        )
        channel.release_stream()

        self.assertEqual(outcome, SwitchOutcome.FAILED)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(backup.id)), 0)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 0)

    def test_switch_to_the_same_url_moves_the_slot_without_reconnecting(self):
        backup = self._account("backup", max_streams=1)
        channel, primary, fallback, manager = self._running_channel(921, backup)
        Stream.objects.filter(pk=fallback.pk).update(url=primary.url)

        response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(backup.id)), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 0)
        self.assertEqual(self._count(M3URedisKeys.channel_profile(channel.id)), backup.id)
        self.assertEqual(self._count(M3URedisKeys.channel_stream(channel.id)), fallback.id)
        self.assertEqual(manager.current_stream_id, fallback.id)
        self.close_connection.assert_not_called()

    def test_switch_to_the_same_url_is_refused_when_the_profile_is_full(self):
        backup = self._account("backup", max_streams=1)
        channel, primary, fallback, manager = self._running_channel(922, backup)
        reserve_profile_slot(backup, self.redis)

        outcome = ChannelService.apply_manual_switch(
            manager, manager.channel_id, primary.url,
            stream_id=fallback.id, m3u_profile_id=backup.id, channel=channel,
        )

        self.assertEqual(outcome, SwitchOutcome.REFUSED)
        self._assert_still_on_primary(channel, primary, manager)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 1)

    def test_next_stream_loads_the_channel_once(self):
        backup = self._account("backup", max_streams=1)
        channel, _, fallback, manager = self._running_channel(914, backup)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(manager.url, fallback.url)
        channel_lookups = [
            query for query in queries.captured_queries
            if '"dispatcharr_channels_channel"."uuid" = ' in query["sql"]
        ]
        self.assertEqual(len(channel_lookups), 1)

    def test_profile_change_on_the_same_stream_moves_the_slot(self):
        backup = self._account("backup", max_streams=1)
        _, primary, _, manager = self._running_channel(905, backup)
        other = M3UAccountProfile.objects.create(
            m3u_account=self.primary.m3u_account,
            name="other login",
            max_streams=1,
            search_pattern="",
            replace_pattern="",
        )

        self.assertTrue(
            manager.update_url("http://other.example/1.ts", primary.id, other.id)
        )

        self.assertEqual(self._count(M3URedisKeys.profile_connections(other.id)), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 0)

    def test_switch_stays_on_the_current_profile_when_the_default_is_free(self):
        extra = M3UAccountProfile.objects.create(
            m3u_account=self.primary.m3u_account,
            name="extra login",
            max_streams=1,
            search_pattern="^(.*)$",
            replace_pattern="$1",
        )
        channel, playing, fallback, manager = self._running_channel(
            906, self.primary, current=extra
        )

        alternates = get_alternate_streams(str(channel.uuid), playing.id)
        response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")

        self.assertEqual([entry["profile_id"] for entry in alternates], [extra.id])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(manager.url, fallback.url)
        # This worker holds the channel, so the switch never scans the keyspace.
        self.redis.scan_iter.assert_not_called()
        self.assertEqual(self._count(M3URedisKeys.profile_connections(extra.id)), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 0)

    def test_extra_connection_gets_no_credit_for_the_channel_slot(self):
        extra = M3UAccountProfile.objects.create(
            m3u_account=self.primary.m3u_account,
            name="worker login",
            max_streams=1,
            search_pattern="^(.*)$",
            replace_pattern="$1",
        )
        channel, playing, _, _ = self._running_channel(
            910, self.primary, current=extra
        )

        alternates = get_alternate_streams(
            str(channel.uuid), playing.id, owns_channel_slot=False
        )

        self.assertEqual([entry["profile_id"] for entry in alternates], [self.primary.id])

    def test_alternates_check_each_account_once(self):
        backup = self._account("backup", max_streams=1)
        channel, playing, _, _ = self._running_channel(911, backup)
        for order in range(2, 5):
            self._add_stream(channel, backup, order)
        reads = []
        original_get = self.redis.get
        self.redis.get = lambda key: reads.append(key) or original_get(key)

        alternates = get_alternate_streams(str(channel.uuid), playing.id)

        self.assertEqual(len(alternates), 4)
        self.assertEqual(reads.count(M3URedisKeys.profile_connections(backup.id)), 1)

    def test_second_manual_switch_is_denied_while_one_is_running(self):
        backup = self._account("backup", max_streams=1)
        channel, primary, _, manager = self._running_channel(915, backup)
        held = threading.Event()
        release = threading.Event()

        def hold_switch():
            manager._switch_lock.acquire()
            held.set()
            release.wait()
            manager._switch_lock.release()

        holder = threading.Thread(target=hold_switch)
        holder.start()
        self.assertTrue(held.wait(timeout=2))
        try:
            response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")
        finally:
            release.set()
            holder.join(timeout=2)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], SWITCH_IN_PROGRESS_ERROR)
        self._assert_still_on_primary(channel, primary, manager)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(backup.id)), 0)

    def test_overlapping_switches_on_one_channel_both_apply(self):
        b = self._account("b", max_streams=1)
        c = self._account("c", max_streams=1)
        channel, _, stream_b, manager = self._running_channel(912, b)
        stream_c = self._add_stream(channel, c, 2)

        def change(stream):
            return self.client.post(
                f"/proxy/ts/change_stream/{channel.uuid}",
                {"stream_id": stream.id},
                format="json",
            )

        # The second switch commits between the first one's selection and its commit.
        first, second = self._race(lambda: change(stream_b), lambda: change(stream_c))

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(manager.url, stream_b.url)
        counts = [self._count(M3URedisKeys.profile_connections(p.id)) for p in (self.primary, b, c)]
        self.assertEqual(counts, [0, 1, 0])

    def test_failover_continues_after_an_attempt_fails_with_the_slot_moved(self):
        b = self._account("b", max_streams=1)
        c = self._account("c", max_streams=1)
        channel, _, _, manager = self._running_channel(913, b)
        stream_c = self._add_stream(channel, c, 2)
        self.close_connection.side_effect = [OSError("close failed"), None]

        self.assertTrue(manager._try_next_stream())

        self.assertEqual(manager.url, stream_c.url)
        counts = [self._count(M3URedisKeys.profile_connections(p.id)) for p in (self.primary, b, c)]
        self.assertEqual(counts, [0, 0, 1])

    def test_failover_tries_no_other_stream_once_the_channel_stops(self):
        b = self._account("b", max_streams=1)
        c = self._account("c", max_streams=1)
        channel, primary, _, manager = self._running_channel(920, b)
        self._add_stream(channel, c, 2)

        def stop_while_closing(_manager):
            manager.stopping = True

        self.close_connection.side_effect = stop_while_closing

        self.assertFalse(manager._try_next_stream())

        self.assertEqual(self.close_connection.call_count, 1)
        self.assertEqual(manager.url, primary.url)

    def test_stop_during_a_failover_switch_writes_nothing_more(self):
        backup = self._account("backup", max_streams=1)
        channel, primary, _, manager = self._running_channel(921, backup)

        def stop_during_flush():
            manager.stopping = True

        manager.buffer.mark_discontinuity.side_effect = stop_during_flush

        with patch("apps.proxy.live_proxy.input.manager.log_system_event") as log:
            self.assertFalse(manager._try_next_stream())

        log.assert_not_called()
        metadata_key = RedisKeys.channel_metadata(str(channel.uuid))
        self.assertEqual(
            self.redis.hget(metadata_key, ChannelMetadataField.URL), primary.url
        )

    def test_stop_while_manual_switch_metadata_is_prepared_writes_none(self):
        backup = self._account("backup", max_streams=1)
        channel, primary, fallback, manager = self._running_channel(922, backup)
        read_type = self.redis.type

        def stop_then_read(key):
            manager.stopping = True
            return read_type(key)

        with patch.object(self.redis, "type", side_effect=stop_then_read):
            outcome = ChannelService.apply_manual_switch(
                manager, str(channel.uuid), fallback.url, stream_id=fallback.id,
                m3u_profile_id=backup.id, channel=channel,
            )

        self.assertEqual(outcome, SwitchOutcome.FAILED)
        metadata_key = RedisKeys.channel_metadata(str(channel.uuid))
        self.assertEqual(
            self.redis.hget(metadata_key, ChannelMetadataField.URL), primary.url
        )

    def test_channel_can_move_between_accounts_sharing_its_own_login(self):
        group = ServerGroup.objects.create(name="own-login")
        one = self._account("one", max_streams=1, login="same", group=group)
        two = self._account("two", max_streams=1, login="same", group=group)
        channel, playing, fallback, manager = self._running_channel(907, two, current=one)

        alternates = get_alternate_streams(str(channel.uuid), playing.id)
        response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")

        self.assertEqual([entry["stream_id"] for entry in alternates], [fallback.id])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(manager.url, fallback.url)
        login_key = M3URedisKeys.server_group_connections(
            group.id, get_profile_credential_fingerprint(one)
        )
        self.assertEqual(self._count(login_key), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(one.id)), 0)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(two.id)), 1)

    def test_login_held_by_another_channel_is_still_full(self):
        group = ServerGroup.objects.create(name="other-login")
        one = self._account("one", max_streams=1, login="same", group=group)
        two = self._account("two", max_streams=1, login="same", group=group)
        self._running_channel(908, self.primary, current=one)
        channel, playing, _, manager = self._running_channel(909, two)

        alternates = get_alternate_streams(str(channel.uuid), playing.id)
        response = self.client.post(f"/proxy/ts/next_stream/{channel.uuid}")

        self.assertEqual(alternates, [])
        self.assertEqual(response.status_code, 404)
        self.assertEqual(manager.url, playing.url)

    def test_next_stream_race_grants_the_last_slot_once(self):
        backup = self._account("backup", max_streams=1)
        channel_a, primary_a, _, manager_a = self._running_channel(901, backup)
        channel_b, _, fallback_b, manager_b = self._running_channel(902, backup)

        refused, granted = self._race(
            lambda: self.client.post(f"/proxy/ts/next_stream/{channel_a.uuid}"),
            lambda: self.client.post(f"/proxy/ts/next_stream/{channel_b.uuid}"),
        )

        self.assertEqual(granted.status_code, 200)
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(refused.json()["error"], NO_CAPACITY_ERROR)
        self.assertEqual(manager_b.url, fallback_b.url)
        self._assert_still_on_primary(channel_a, primary_a, manager_a)
        self.close_connection.assert_called_once_with(manager_b)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(backup.id)), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 1)

    def test_change_stream_race_respects_a_shared_login_limit(self):
        group = ServerGroup.objects.create(name="shared-login")
        backup_a = self._account("backup-a", max_streams=1, login="same", group=group)
        backup_b = self._account("backup-b", max_streams=1, login="same", group=group)
        channel_a, primary_a, fallback_a, manager_a = self._running_channel(903, backup_a)
        channel_b, _, fallback_b, manager_b = self._running_channel(904, backup_b)

        def change(channel, stream):
            return self.client.post(
                f"/proxy/ts/change_stream/{channel.uuid}",
                {"stream_id": stream.id},
                format="json",
            )

        refused, granted = self._race(
            lambda: change(channel_a, fallback_a),
            lambda: change(channel_b, fallback_b),
        )

        self.assertEqual(granted.status_code, 200)
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(refused.json()["error"], NO_CAPACITY_ERROR)
        self.assertEqual(manager_b.url, fallback_b.url)
        self._assert_still_on_primary(channel_a, primary_a, manager_a)
        self.close_connection.assert_called_once_with(manager_b)
        login_key = M3URedisKeys.server_group_connections(
            group.id, get_profile_credential_fingerprint(backup_a)
        )
        self.assertEqual(self._count(login_key), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(backup_a.id)), 0)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(backup_b.id)), 1)
        self.assertEqual(self._count(M3URedisKeys.profile_connections(self.primary.id)), 1)


class SwitchSerializationTests(SimpleTestCase):
    """Two switches on one channel must not interleave."""

    def setUp(self):
        self.enterContext(patch("django.db.connection"))
        self.enterContext(patch("apps.proxy.live_proxy.input.manager.log_system_event"))
        self.enterContext(patch.object(StreamManager, "_clear_connection_failure_history"))

    def test_metadata_is_written_before_another_switch_can_start(self):
        manager = _make_switchable_manager(current_stream_id=100)
        claimed_during_write = []

        def try_claim():
            with manager.claim_switch() as claimed:
                claimed_during_write.append(claimed)

        def write_metadata(*args, **kwargs):
            other = threading.Thread(target=try_claim)
            other.start()
            other.join(timeout=2)

        with patch.object(
            ChannelService, "_update_channel_metadata", side_effect=write_metadata
        ), patch.object(StreamManager, "_close_socket", autospec=True):
            outcome = ChannelService.apply_manual_switch(
                manager, manager.channel_id, "http://next"
            )

        self.assertEqual(
            (outcome, claimed_during_write), (SwitchOutcome.SWITCHED, [False])
        )

    def test_switch_overtaken_by_a_stop_goes_no_further(self):
        manager = _make_switchable_manager(current_stream_id=100)

        def stop_while_closing(_manager):
            manager.stopping = True

        with patch.object(
            ChannelService, "_update_channel_metadata"
        ) as write_metadata, patch.object(
            StreamManager, "_close_socket", autospec=True, side_effect=stop_while_closing
        ), patch("apps.proxy.live_proxy.input.manager.log_system_event") as log:
            outcome = ChannelService.apply_manual_switch(
                manager, manager.channel_id, "http://next"
            )

        self.assertEqual(outcome, SwitchOutcome.FAILED)
        self.assertEqual(manager.url, "http://current")
        manager.buffer.mark_discontinuity.assert_not_called()
        log.assert_not_called()
        write_metadata.assert_not_called()

    def test_slot_lost_to_a_stop_is_not_reported_as_no_capacity(self):
        manager = _make_switchable_manager(current_stream_id=100)
        channel = MagicMock()

        def stop_then_refuse(*args, **kwargs):
            manager.stopping = True
            return False

        channel.update_stream_profile.side_effect = stop_then_refuse

        outcome = ChannelService.apply_manual_switch(
            manager, manager.channel_id, "http://next",
            stream_id=200, m3u_profile_id=7, channel=channel,
        )

        self.assertEqual(outcome, SwitchOutcome.FAILED)

    def test_failover_does_nothing_on_a_stopping_channel(self):
        manager = _make_switchable_manager(current_stream_id=100)
        manager.stopping = True

        with patch(
            "apps.proxy.live_proxy.input.manager.Channel.objects"
        ), patch(
            "apps.proxy.live_proxy.input.manager.get_alternate_streams", return_value=[]
        ) as alternates:
            self.assertFalse(manager._try_next_stream())

        alternates.assert_not_called()

    def test_superseded_buffering_failover_leaves_the_new_stream_alone(self):
        """Both buffering paths, when a manual switch gets there first."""
        paths = {
            "inline": lambda m: m._update_buffering_state(True, speed=0.5),
            "spawned": lambda m: m._buffering_timeout_failover(10.0, 100, {}),
        }
        for name, fail_over in paths.items():
            with self.subTest(path=name):
                manager = _make_stream_manager(_DictRedis())
                manager.current_stream_id = 100

                @contextmanager
                def manual_switch_finishes_first():
                    manager.url = "http://manual"
                    # The new stream has since started buffering on its own.
                    manager.buffering_start_time = 50.0
                    yield

                manager._switch_lock = manual_switch_finishes_first()

                with patch(
                    "apps.proxy.live_proxy.input.manager.log_system_event"
                ) as log:
                    fail_over(manager)

                log.assert_not_called()
                self.assertEqual(
                    (manager.buffering, manager.buffering_start_time), (True, 50.0)
                )

    def test_owner_refuses_a_second_switch_event_while_the_first_runs(self):
        """Requests from other workers reach the owner as events on one listener."""
        redis = ProxyRedis()
        redis.publish = MagicMock()
        manager = _make_switchable_manager(current_stream_id=100, redis_client=redis)
        server = ProxyServer.__new__(ProxyServer)
        server.redis_client = redis
        server.stream_managers = {manager.channel_id: manager}
        server.am_i_owner = lambda channel_id: True

        first_is_closing = threading.Event()
        finish_first = threading.Event()
        stop_listening = threading.Event()

        def close(_manager):
            first_is_closing.set()
            finish_first.wait(timeout=5)

        def event(switch_id):
            return {
                "type": "pmessage",
                "data": json.dumps({
                    "event": EventType.STREAM_SWITCH,
                    "channel_id": manager.channel_id,
                    "url": f"http://{switch_id}",
                    "switch_id": switch_id,
                }),
            }

        def listen():
            yield event("first")
            first_is_closing.wait(timeout=5)
            yield event("second")
            stop_listening.wait(timeout=10)
            raise SystemExit

        pubsub_client = MagicMock()
        pubsub_client.pubsub.return_value.listen.side_effect = listen

        def spawn(function, *args):
            threading.Thread(target=function, args=args, daemon=True).start()

        def status(switch_id):
            return redis.get(RedisKeys.switch_status(manager.channel_id, switch_id))

        def wait_for_status(switch_id):
            deadline = time.monotonic() + 2
            while status(switch_id) in (None, "switching") and time.monotonic() < deadline:
                time.sleep(0.01)
            return status(switch_id)

        with patch("apps.proxy.live_proxy.server.gevent.spawn", side_effect=spawn), \
             patch(
                 "apps.proxy.live_proxy.server.RedisClient.get_pubsub_client",
                 return_value=pubsub_client,
             ), \
             patch.object(ProxyServer, "get_instance", return_value=server), \
             patch.object(StreamManager, "_close_socket", autospec=True, side_effect=close):
            try:
                server._start_event_listener()
                second_status = wait_for_status("second")
                finish_first.set()
                first_status = wait_for_status("first")
            finally:
                finish_first.set()
                stop_listening.set()

        self.assertEqual((first_status, second_status), ("switched", "busy"))
        self.assertEqual(manager.url, "http://first")

    def test_failover_waits_for_a_manual_switch_to_finish(self):
        manager = _make_switchable_manager(current_stream_id=100)
        manager._switch_lock.acquire()
        finished = []

        def fail_over():
            finished.append(manager._try_next_stream())

        waiter = threading.Thread(target=fail_over)
        waiter.start()
        waiter.join(timeout=0.2)
        still_waiting = waiter.is_alive()
        manager.url = "http://manual"
        manager._switch_lock.release()
        waiter.join(timeout=5)
        if waiter.is_alive():
            self.fail("failover did not finish after the manual switch released the channel")

        self.assertTrue(still_waiting)
        self.assertEqual(finished, [True])
        self.assertEqual(manager.url, "http://manual")

    def test_failover_stands_down_if_the_url_changed_while_it_waited(self):
        manager = _make_switchable_manager(current_stream_id=100)

        @contextmanager
        def another_switch_finishes_first():
            manager.url = "http://manual"
            yield

        manager._switch_lock = another_switch_finishes_first()

        with patch(
            "apps.proxy.live_proxy.input.manager.get_alternate_streams"
        ) as alternates:
            self.assertTrue(manager._try_next_stream())

        alternates.assert_not_called()
        self.assertEqual(manager.url, "http://manual")

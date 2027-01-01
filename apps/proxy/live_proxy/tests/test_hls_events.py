"""client_connect / client_disconnect events for HLS clients, on real Redis."""

import unittest
import uuid
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.client_manager import ClientManager
from apps.proxy.live_proxy.output.hls import events
from apps.proxy.live_proxy.redis_keys import RedisKeys
from apps.proxy.live_proxy.server import ProxyServer
from apps.proxy.live_proxy.tests.test_hls_cold_start_lua import _connect


@unittest.skipIf(_connect() is None, "Redis is not reachable")
@patch.object(events, "resolve_channel_display_name", side_effect=lambda c, n, r: n)
@patch.object(events, "log_system_event")
class HlsClientEventTests(SimpleTestCase):
    def setUp(self):
        self.redis = _connect()
        self.channel_id = f"chan-{uuid.uuid4().hex[:8]}"
        self.client_key = RedisKeys.client_metadata(self.channel_id, "c1")
        self.set_key = RedisKeys.clients(self.channel_id)
        self.addCleanup(self.redis.delete, self.client_key, self.set_key)

    def _connect_viewer(self, registered=True):
        if registered:
            self.redis.hset(self.client_key, "output_format", "hls")
            self.redis.sadd(self.set_key, "c1")
        user = MagicMock()
        user.username = "viewer"
        events.log_hls_connect(
            self.redis, self.channel_id, "c1", "News", "10.0.0.5", "TiviMate/5", user
        )

    def _events(self, log):
        return [call.args[0] for call in log.call_args_list]

    def test_connect_then_disconnect_once(self, log, _name):
        self._connect_viewer()
        events.log_hls_disconnect(self.redis, self.channel_id, "c1")
        events.log_hls_disconnect(self.redis, self.channel_id, "c1")

        self.assertEqual(self._events(log), ["client_connect", "client_disconnect"])
        gone = log.call_args_list[1].kwargs
        self.assertEqual(gone["username"], "viewer")
        self.assertEqual(gone["client_ip"], "10.0.0.5")
        self.assertEqual(gone["channel_name"], "News")
        self.assertGreaterEqual(gone["duration"], 0)

    def test_removed_client_is_not_recreated(self, log, _name):
        self._connect_viewer(registered=False)

        self.assertFalse(self.redis.exists(self.client_key))
        log.assert_not_called()

    def test_remove_client_logs_the_disconnect(self, log, _name):
        self._connect_viewer()
        proxy_server = MagicMock()
        proxy_server.redis_client = self.redis
        with patch.object(ClientManager, "_start_heartbeat_thread"), \
                patch.object(ClientManager, "_trigger_stats_update"):
            manager = ClientManager(
                channel_id=self.channel_id, redis_client=self.redis, worker_id="w1"
            )
            manager.proxy_server = proxy_server
            manager.remove_client("c1")

        self.assertEqual(self._events(log), ["client_connect", "client_disconnect"])

    def test_force_clear_logs_the_disconnect(self, log, _name):
        self._connect_viewer()
        server = MagicMock()
        server.redis_client = self.redis

        ProxyServer._force_clear_channel_clients(server, self.channel_id)

        self.assertEqual(self._events(log), ["client_connect", "client_disconnect"])

    def test_channel_teardown_logs_the_disconnect(self, log, _name):
        self._connect_viewer()
        server = MagicMock()
        server.redis_client = self.redis

        with patch("apps.proxy.live_proxy.server.close_old_connections"):
            ProxyServer._clean_redis_keys(server, self.channel_id)

        self.assertEqual(self._events(log), ["client_connect", "client_disconnect"])

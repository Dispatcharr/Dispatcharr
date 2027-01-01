"""Test XC startup failover with local HTTP origins and an isolated Redis."""

import shutil
import subprocess
import tempfile
import threading
import time
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import skipUnless
from unittest.mock import call, patch
from uuid import uuid4

import redis
import requests
from django.test import SimpleTestCase, TransactionTestCase
from urllib3.exceptions import ProtocolError

from apps.accounts.models import User
from apps.m3u.models import M3UAccount
from apps.proxy.vod_proxy import multi_worker_connection_manager as manager
from apps.proxy.vod_proxy import views
from apps.vod.models import (
    Episode,
    M3UEpisodeRelation,
    M3UMovieRelation,
    M3USeriesRelation,
    Movie,
    Series,
)
from core.utils import RedisClient

DATA = bytes(range(256)) * 128


class StartupErrorTests(SimpleTestCase):
    def test_only_header_timeout_and_peer_disconnect_are_retryable(self):
        reset = ProtocolError("aborted", RemoteDisconnected())
        for error in (
            requests.ReadTimeout(),
            requests.ConnectionError(reset),
            requests.ConnectionError(ConnectionResetError()),
        ):
            self.assertTrue(manager._retryable_open_error(error))
        for error in (
            requests.ConnectTimeout(),
            requests.Timeout(),
            requests.HTTPError(),
            requests.exceptions.ProxyError(reset),
            requests.exceptions.SSLError(reset),
            requests.ConnectionError("RemoteDisconnected"),
            requests.ConnectionError(OSError()),
        ):
            self.assertFalse(manager._retryable_open_error(error))


class Origin(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        byte_range = self.headers.get("Range")
        self.server.calls.append(byte_range)
        self.server.last_headers = self.headers
        mode = self.server.mode
        if mode == "silent":
            self.server.release.wait(3)
            return
        if mode == "drop":
            return
        if isinstance(mode, int):
            self.send_error(mode)
            return
        start = int(byte_range[6:].split("-")[0]) if byte_range else 0
        self.send_response(206 if byte_range else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(DATA) - start))
        if byte_range:
            self.send_header(
                "Content-Range", f"bytes {start}-{len(DATA) - 1}/{len(DATA)}"
            )
        self.end_headers()
        if mode == "truncate":
            self.server.mode = "ok"
            self.wfile.write(DATA[:8192])
        else:
            self.wfile.write(DATA[start:])


@skipUnless(shutil.which("redis-server"), "requires redis-server")
class StartupFailoverTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Profile counters use database IDs. Never touch a developer's Redis.
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        sock = f"{tmp.name}/redis.sock"
        server = subprocess.Popen(
            [
                "redis-server",
                "--port",
                "0",
                "--unixsocket",
                sock,
                "--save",
                "",
                "--dir",
                tmp.name,
            ],
            stdout=subprocess.DEVNULL,
        )
        cls.addClassCleanup(server.wait, timeout=5)
        cls.addClassCleanup(server.terminate)
        cls.db = redis.Redis(unix_socket_path=sock, decode_responses=True)
        cls.addClassCleanup(cls.db.close)
        for _ in range(100):
            try:
                cls.db.ping()
                break
            except redis.ConnectionError:
                time.sleep(0.02)
        else:
            raise RuntimeError("Test Redis did not start")

    def setUp(self):
        self.enterContext(
            patch.object(RedisClient, "get_client", return_value=self.db)
        )
        self.manager = manager.MultiWorkerVODConnectionManager()
        self.enterContext(
            patch.object(
                manager.MultiWorkerVODConnectionManager,
                "_instance",
                self.manager,
            )
        )
        # Run delayed cleanup explicitly before the test Redis shuts down.
        self.threads = self.enterContext(patch.object(manager, "threading"))
        self.release = self.enterContext(
            patch.object(
                self.manager,
                "_decrement_profile_connections",
                wraps=self.manager._decrement_profile_connections,
            )
        )
        User.objects.create_user(
            username="viewer",
            user_level=0,
            custom_properties={"xc_password": "local"},
        )
        self.movie = Movie.objects.create(name="Movie")
        series = Series.objects.create(name="Series")
        self.episode = Episode.objects.create(
            name="Pilot", series=series, season_number=1, episode_number=1
        )
        self.profiles = []
        self.primary = self.origin("drop", 2)
        self.alternate = self.origin("ok", 1)
        self.session_id = f"vod_{int(time.time() * 1000)}_{uuid4().hex[:8]}"
        self.key = f"vod_persistent_connection:{self.session_id}"
        self.path = (
            f"/movie/viewer/local/{self.movie.pk}.mp4"
            f"?session_id={self.session_id}"
        )
        self.addCleanup(self.db.delete, self.key)

    def origin(self, mode, priority):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        server.mode, server.calls, server.release = mode, [], threading.Event()
        threading.Thread(
            target=server.serve_forever, args=(0.02,), daemon=True
        ).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)
        account = M3UAccount.objects.create(
            name=f"origin-{priority}",
            server_url=f"http://127.0.0.1:{server.server_port}",
            account_type="XC",
            username="test",
            password="test",
            priority=priority,
            is_active=True,
            max_streams=1,
        )
        profile = account.profiles.get(is_default=True)
        profile.max_streams = 1
        profile.save()
        self.profiles.append(profile)
        M3UMovieRelation.objects.create(
            m3u_account=account,
            movie=self.movie,
            stream_id=str(priority),
            container_extension="mp4",
        )
        parent = M3USeriesRelation.objects.create(
            m3u_account=account,
            series=self.episode.series,
            external_series_id=str(priority),
        )
        M3UEpisodeRelation.objects.create(
            m3u_account=account,
            episode=self.episode,
            series_relation=parent,
            stream_id=str(priority),
            container_extension="mp4",
        )
        return server

    def counters(self):
        return [
            int(self.db.get(f"profile_connections:{p.id}") or 0)
            for p in self.profiles
        ]

    def get(self, query="", **headers):
        return self.client.get(
            self.path + query, HTTP_USER_AGENT="LocalPlayer", **headers
        )

    def test_movie_disconnect_and_seek_stay_on_alternate(self):
        response = self.get(
            HTTP_RANGE="bytes=0-", HTTP_REFERER="https://player.invalid/"
        )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(
            response["Content-Range"], f"bytes 0-{len(DATA) - 1}/{len(DATA)}"
        )
        self.assertEqual(self.counters(), [0, 1])
        self.assertNotIn("Referer", self.alternate.last_headers)
        self.assertEqual(b"".join(response.streaming_content), DATA)
        response.close()
        self.assertEqual(
            self.release.call_args_list, [call(p.id) for p in self.profiles]
        )
        self.assertEqual(self.counters(), [0, 0])

        response = self.get(HTTP_RANGE="bytes=4096-")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b"".join(response.streaming_content), DATA[4096:])
        response.close()
        self.assertEqual(self.primary.calls, ["bytes=0-"])
        self.assertEqual(
            self.alternate.calls, ["bytes=0-", f"bytes=4096-{len(DATA) - 1}"]
        )
        self.assertEqual(self.counters(), [0, 0])

    @patch.object(manager, "HEADER_TIMEOUT", 0.15)
    def test_episode_header_timeout(self):
        self.primary.mode = "silent"
        self.path = (
            f"/series/viewer/local/{self.episode.pk}.mp4"
            f"?session_id={self.session_id}"
        )
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), DATA)
        response.close()
        self.assertEqual(self.primary.calls, [None])
        self.assertEqual(self.alternate.calls, [None])
        self.assertEqual(self.counters(), [0, 0])

    @patch.object(manager, "STARTUP_BUDGET", 0.6)
    @patch.object(manager, "HEADER_TIMEOUT", 0.4)
    def test_two_silent_providers_share_deadline(self):
        self.primary.mode = self.alternate.mode = "silent"
        deadlines = []
        original = manager.RedisBackedVODConnection.get_stream

        def record_deadline(connection, *args, **kwargs):
            deadlines.append(kwargs["deadline"])
            return original(connection, *args, **kwargs)

        with patch.object(
            manager.RedisBackedVODConnection, "get_stream", record_deadline
        ):
            started = time.monotonic()
            response = self.get()
            elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(deadlines), 2)
        self.assertEqual(deadlines[0], deadlines[1])
        self.assertLess(elapsed, 1.5)
        self.assertEqual(self.primary.calls, [None])
        self.assertEqual(self.alternate.calls, [None])
        self.assertEqual(
            self.release.call_args_list, [call(p.id) for p in self.profiles]
        )
        self.assertEqual(self.counters(), [0, 0])

    def test_no_second_attempt_after_deadline(self):
        with patch.object(manager, "STARTUP_BUDGET", 0.15):
            self.primary.mode = "silent"
            self.assertEqual(self.get().status_code, 500)
        self.assertEqual(self.primary.calls, [None])
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 0])

    def test_sibling_join_during_selection_prevents_switch(self):
        original = views._select_vod_stream
        sibling = manager.RedisBackedVODConnection(self.session_id, self.db)

        def select(*args, **kwargs):
            if "exclude_account_id" in kwargs:
                self.assertEqual(sibling.increment_active_streams(), 2)
            return original(*args, **kwargs)

        with patch.object(views, "_select_vod_stream", side_effect=select):
            self.assertEqual(self.get().status_code, 500)
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [1, 0])
        self.assertEqual(self.db.hget(self.key, "active_streams"), "1")
        self.manager._rollback_setup_reservations(
            sibling,
            profile_id=self.profiles[0].id,
            profile_reserved=False,
            active_reserved=True,
            client_id=self.session_id,
            cleanup_session=False,
        )
        self.assertEqual(self.counters(), [0, 0])

    def test_alternate_at_capacity(self):
        key = f"profile_connections:{self.profiles[1].id}"
        self.db.set(key, 1)
        self.addCleanup(self.db.delete, key)
        self.assertEqual(self.get().status_code, 500)
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 1])

    def test_replaced_session_survives_rollback_and_delayed_cleanup(self):
        original = views._select_vod_stream

        def select(*args, **kwargs):
            if "exclude_account_id" in kwargs:
                self.db.hset(self.key, "created_at", "1.0")
            return original(*args, **kwargs)

        with patch.object(views, "_select_vod_stream", side_effect=select):
            self.assertEqual(self.get().status_code, 500)
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 0])
        self.assertEqual(self.db.hget(self.key, "active_streams"), "1")
        self.db.hset(self.key, "active_streams", "0")
        with patch.object(manager, "SESSION_SETTLE_SECONDS", 0):
            self.threads.Thread.call_args.kwargs["target"]()
        self.assertTrue(self.db.exists(self.key))

    @patch.object(views, "is_vod_movies_enabled", return_value=False)
    def test_denied_playback_never_opens_either_provider(self, _allowed):
        self.assertEqual(self.get().status_code, 403)
        self.assertEqual(self.primary.calls, [])
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 0])

    def test_reservation_race_does_not_open_alternate(self):
        reserve = self.manager._check_and_reserve_profile_slot
        with patch.object(
            self.manager,
            "_check_and_reserve_profile_slot",
            side_effect=lambda p: p.id == self.profiles[0].id and reserve(p),
        ):
            self.assertEqual(self.get().status_code, 500)
        self.assertEqual(self.primary.calls, [None])
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 0])

    def test_pins_seeks_and_conditional_requests(self):
        for query, headers in (
            (f"&profile_id={self.profiles[0].pk}", {}),
            (f"&m3u_account_id={self.profiles[0].m3u_account_id}", {}),
            ("&stream_id=2", {}),
            ("&offset=1", {}),
            ("", {"HTTP_RANGE": "bytes=42-"}),
            ("", {"HTTP_RANGE": "bytes=0-100"}),
            ("", {"HTTP_IF_RANGE": "etag"}),
        ):
            with self.subTest(query=query, headers=headers):
                self.db.delete(self.key)
                self.assertEqual(self.get(query, **headers).status_code, 500)
                self.assertEqual(self.alternate.calls, [])
                self.assertEqual(self.counters(), [0, 0])

    def test_http_errors_do_not_switch(self):
        for status in (403, 416, 500):
            with self.subTest(status=status):
                self.db.delete(self.key)
                self.primary.mode = status
                self.assertEqual(self.get().status_code, 500)
                self.assertEqual(self.alternate.calls, [])
                self.assertEqual(self.counters(), [0, 0])

    def test_truncated_body_reopens_same_provider(self):
        self.primary.mode = "truncate"
        response = self.get()
        self.assertEqual(b"".join(response.streaming_content), DATA)
        response.close()
        self.assertEqual(
            self.primary.calls, [None, f"bytes=8192-{len(DATA) - 1}"]
        )
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 0])

    def test_success_and_resume_stay_on_the_first_provider(self):
        self.primary.mode = "ok"
        with patch.object(
            views, "_select_vod_stream", wraps=views._select_vod_stream
        ) as select:
            response = self.get()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(select.call_count, 1)
            response.close()

        self.primary.mode = "drop"
        self.assertEqual(self.get().status_code, 500)
        self.assertEqual(self.primary.calls, [None, None])
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 0])

    def test_no_alternate(self):
        M3UMovieRelation.objects.filter(
            movie=self.movie, stream_id="1"
        ).delete()
        self.assertEqual(self.get().status_code, 500)
        self.assertEqual(self.primary.calls, [None])
        self.assertEqual(self.alternate.calls, [])
        self.assertEqual(self.counters(), [0, 0])

    def test_both_disconnect_no_third_attempt_or_stale_cleanup(self):
        third = self.origin("ok", 0)
        self.alternate.mode = "drop"
        self.assertEqual(self.get().status_code, 500)
        self.assertEqual(
            [self.primary.calls, self.alternate.calls, third.calls],
            [[None], [None], []],
        )
        self.assertEqual(self.counters(), [0, 0, 0])
        self.threads.Thread.assert_called_once()
        with patch.object(manager, "SESSION_SETTLE_SECONDS", 0):
            self.threads.Thread.call_args.kwargs["target"]()
        self.assertFalse(self.db.exists(self.key))
        self.assertEqual(
            self.release.call_args_list,
            [call(p.id) for p in self.profiles[:2]],
        )

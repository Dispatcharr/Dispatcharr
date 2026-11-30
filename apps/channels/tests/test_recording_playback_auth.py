"""Tests for DVR recording playback authentication (file/hls endpoints)."""
import shutil
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.channels.api_views import RECORDINGS_STORAGE_ROOT, _recording_auth_query_suffix
from apps.channels.models import Channel, Recording


def _make_admin():
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user, _ = User.objects.get_or_create(
        username="recording_playback_admin",
        defaults={"user_level": User.UserLevel.ADMIN},
    )
    user.user_level = User.UserLevel.ADMIN
    user.set_password("pass")
    user.save()
    return user


@override_settings(ALLOWED_HOSTS=["testserver"])
@patch("apps.channels.api_views.network_access_allowed", return_value=True)
class RecordingPlaybackAuthTests(TestCase):
    def setUp(self):
        self.channel = Channel.objects.create(channel_number=42, name="Playback Auth Channel")
        self.user = _make_admin()
        self.client = APIClient()
        recordings_root = Path(RECORDINGS_STORAGE_ROOT)
        recordings_root.mkdir(parents=True, exist_ok=True)
        self.tmp_path = recordings_root / f"_playback_auth_{uuid.uuid4().hex}.mkv"
        self.tmp_path.write_bytes(b"\x00" * 1024)
        self.hls_dir = recordings_root / f"_playback_auth_hls_{uuid.uuid4().hex}"
        self.hls_dir.mkdir(parents=True, exist_ok=True)
        (self.hls_dir / "index.m3u8").write_text(
            "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:4.0,\nseg_00001.ts\n",
            encoding="utf-8",
        )
        (self.hls_dir / "seg_00001.ts").write_bytes(b"\x00" * 188)
        now = timezone.now()
        self.recording = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "completed",
                "file_path": str(self.tmp_path),
                "file_name": "test.mkv",
            },
        )

    def tearDown(self):
        if self.tmp_path.exists():
            self.tmp_path.unlink()
        if self.hls_dir.is_dir():
            shutil.rmtree(self.hls_dir, ignore_errors=True)

    @staticmethod
    def _jwt_for(user):
        return str(RefreshToken.for_user(user).access_token)

    def test_file_requires_authentication(self, _mock_network):
        response = self.client.get(
            f"/api/channels/recordings/{self.recording.id}/file/"
        )
        self.assertEqual(response.status_code, 403)

    def test_file_accepts_jwt_query_param(self, _mock_network):
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{self.recording.id}/file/",
            {"token": token},
        )
        self.assertEqual(response.status_code, 200)

    def test_file_redirect_to_hls_preserves_token(self, _mock_network):
        pending = self.hls_dir / "pending.mkv"
        now = timezone.now()
        in_progress = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "recording",
                "_hls_dir": str(self.hls_dir),
                "file_path": str(pending),
            },
        )
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{in_progress.id}/file/",
            {"token": token},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("token=", response["Location"])
        self.assertIn("/hls/index.m3u8", response["Location"])

    def test_file_redirect_uses_forwarded_host_from_trusted_proxy(self, _mock_network):
        pending = self.hls_dir / "pending.mkv"
        now = timezone.now()
        in_progress = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "recording",
                "_hls_dir": str(self.hls_dir),
                "file_path": str(pending),
            },
        )
        token = self._jwt_for(self.user)
        # APIClient peers as 127.0.0.1, which is trusted by default.
        response = self.client.get(
            f"/api/channels/recordings/{in_progress.id}/file/",
            {"token": token},
            HTTP_X_FORWARDED_HOST="tv.example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response["Location"].startswith(
                "https://tv.example.com/api/channels/recordings/"
            ),
            response["Location"],
        )

    def test_hls_playlist_rewrites_segments_with_token_when_present(self, _mock_network):
        now = timezone.now()
        hls_rec = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "recording",
                "_hls_dir": str(self.hls_dir),
            },
        )
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{hls_rec.id}/hls/index.m3u8",
            {"token": token},
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertIn("token=", body)
        self.assertIn("seg_00001.ts", body)
        self.assertIn("#EXT-X-PLAYLIST-TYPE:EVENT", body)
        self.assertEqual(response["Cache-Control"], "no-cache")

    def test_hls_playlist_omits_token_when_not_in_request(self, _mock_network):
        now = timezone.now()
        hls_rec = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "recording",
                "_hls_dir": str(self.hls_dir),
            },
        )
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{hls_rec.id}/hls/index.m3u8",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertIn("seg_00001.ts", body)
        self.assertNotIn("token=", body)

    def test_hls_segment_accepts_jwt_query_param(self, _mock_network):
        now = timezone.now()
        hls_rec = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "recording",
                "_hls_dir": str(self.hls_dir),
            },
        )
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{hls_rec.id}/hls/seg_00001.ts",
            {"token": token},
        )
        self.assertEqual(response.status_code, 200)

    def test_hls_redirect_to_file_preserves_token(self, _mock_network):
        now = timezone.now()
        hls_rec = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "completed",
                "file_path": str(self.tmp_path),
                "file_name": "test.mkv",
            },
        )
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{hls_rec.id}/hls/index.m3u8",
            {"token": token},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("token=", response["Location"])
        self.assertIn("/file/", response["Location"])

    def test_file_rejects_path_outside_recordings_root(self, _mock_network):
        now = timezone.now()
        outside = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "completed",
                "file_path": "/etc/passwd",
                "file_name": "passwd",
            },
        )
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{outside.id}/file/",
            {"token": token},
        )
        self.assertEqual(response.status_code, 404)

    def test_file_rejects_traversal_path(self, _mock_network):
        now = timezone.now()
        traversal = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "completed",
                "file_path": "/data/../etc/passwd",
                "file_name": "passwd",
            },
        )
        token = self._jwt_for(self.user)
        response = self.client.get(
            f"/api/channels/recordings/{traversal.id}/file/",
            {"token": token},
        )
        self.assertEqual(response.status_code, 404)


@override_settings(ALLOWED_HOSTS=["testserver"])
class RecordingPlaybackNetworkTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="network_restricted_viewer",
            user_level=user_model.UserLevel.STANDARD,
            custom_properties={"allowed_networks": {"STREAMS": "10.99.99.0/24"}},
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        # Production recordings live under /data; use a temporary file for this
        # network check without changing the storage path validation tests.
        resolver = patch("apps.channels.api_views._resolve_recording_storage_path", side_effect=lambda path: path)
        resolver.start()
        self.addCleanup(resolver.stop)
        path = Path(self.storage.name)
        file_path = path / "recording.mkv"
        file_path.write_bytes(b"recording")
        (path / "index.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
        channel = Channel.objects.create(channel_number=43, name="Network restricted channel")
        now = timezone.now() - timedelta(hours=2)
        self.recording = Recording.objects.create(
            channel=channel,
            start_time=now,
            end_time=now + timedelta(hours=1),
            custom_properties={"status": "completed", "file_path": str(file_path), "_hls_dir": str(path)},
        )

    @patch("dispatcharr.utils.CoreSettings.get_network_access_settings", return_value={})
    def test_file_and_hls_enforce_user_stream_networks(self, _mock_settings):
        paths = (
            f"/api/channels/recordings/{self.recording.id}/file/",
            f"/api/channels/recordings/{self.recording.id}/hls/index.m3u8",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 403)

        self.user.custom_properties["allowed_networks"]["STREAMS"] = "127.0.0.0/8"
        self.user.save(update_fields=["custom_properties"])
        responses = []
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                responses.append(response)
                self.assertEqual(response.status_code, 200)
                if path.endswith("/file/"):
                    self.assertEqual(b"".join(response.streaming_content), b"recording")
                else:
                    self.assertIn(b"#EXTM3U", response.content)
        for response in responses:
            response.close()


class RecordingAuthQuerySuffixTests(TestCase):
    def test_empty_when_no_token(self):
        request = SimpleNamespace(GET={})
        self.assertEqual(_recording_auth_query_suffix(request), "")

    def test_includes_token_when_present(self):
        request = SimpleNamespace(GET={"token": "abc123"})
        self.assertEqual(_recording_auth_query_suffix(request), "?token=abc123")

"""A proxied VOD refusal says when connection limits are its only cause.

The proxy answers 503 "No available stream" whenever no provider can serve a
title. If every provider that carries it is at a connection limit, and nothing
else is wrong with any of them, the response also carries the RFC 9209 field
``Proxy-Status: media-gateway; error=connection_limit_reached``, so a player
can tell "try again shortly" from a failure that retrying will not fix.
"""

from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.http import HttpResponse
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from apps.accounts.models import User
from apps.m3u.connection_pool import (
    get_profile_credential_fingerprint,
    profile_connections_key,
    server_group_connections_key,
)
from apps.m3u.models import M3UAccount, M3UAccountProfile, ServerGroup
from apps.proxy.vod_proxy.views import head_vod, stream_vod
from apps.vod.models import M3UMovieRelation, Movie

VIEWS = "apps.proxy.vod_proxy.views"
SESSION = "vod_1793756721076_5915"
LIMIT_REACHED = "media-gateway; error=connection_limit_reached"
PASSWORD = "synthetic-pass"
# A transform whose pattern never matches, so the profile has no usable login.
BROKEN_TRANSFORM = {"search_pattern": "^doesntmatch$", "replace_pattern": "bad"}


class RecordingRedis:
    """In-memory Redis stand-in that records counter reads and every write."""

    def __init__(self):
        self.data = {}
        self.failing = set()
        self.counter_reads = []
        self.writes = []

    def get(self, key):
        if key.startswith(("profile_connections:", "server_group_connections:")):
            self.counter_reads.append(key)
        if key in self.failing:
            raise ConnectionError("synthetic Redis failure")
        return self.data.get(key)

    def exists(self, key):
        return int(key in self.data)

    def hgetall(self, key):
        return {}

    def set(self, key, value, **kwargs):
        self.writes.append(key)
        self.data[key] = value
        return True


class ConnectionLimitProxyStatusTests(TestCase):
    def setUp(self):
        self.redis = RecordingRedis()
        self.patch("core.utils.RedisClient.get_client", return_value=self.redis)
        # Stands in for the stream itself: selection is what is under test.
        self.manager = self.patch(
            f"{VIEWS}.MultiWorkerVODConnectionManager.get_instance"
        ).return_value
        self.manager.stream_content_with_session.return_value = HttpResponse(
            b"movie bytes", status=206
        )
        self.provider_get = self.patch(f"{VIEWS}.requests.get")
        self.provider_get.return_value = MagicMock(
            status_code=206,
            headers={
                "Content-Range": "bytes 0-1/4096",
                "Content-Type": "video/x-matroska",
            },
        )
        self.redirect_mode = self.patch(
            "core.models.CoreSettings.is_default_stream_profile_redirect",
            return_value=False,
        )
        self.patch(f"{VIEWS}.network_access_allowed", return_value=True)
        self.patch(f"{VIEWS}.close_old_connections")
        self.patch(f"{VIEWS}._find_resumable_vod_session", return_value=None)

    def patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    # -- synthetic data ----------------------------------------------------

    def provider(self, *, priority=0, group=None, full=False):
        """The default profile, good for one connection, of a new XC provider."""
        name = f"provider-{uuid4().hex[:8]}"
        account = M3UAccount.objects.create(
            name=name,
            account_type=M3UAccount.Types.XC,
            server_url="http://provider.invalid",
            username=f"{name}-login",
            password=PASSWORD,
            priority=priority,
            server_group=group,
        )
        profile = account.profiles.get(is_default=True)
        self.change(profile, max_streams=1)
        if full:
            self.occupy(profile)
        return profile

    def extra_profile(self, profile, **fields):
        """Another one-connection profile on the same provider, in use."""
        fields = {"search_pattern": "^(.*)$", "replace_pattern": "$1", **fields}
        extra = M3UAccountProfile.objects.create(
            m3u_account=profile.m3u_account,
            name=f"alt-{uuid4().hex[:6]}",
            max_streams=1,
            **fields,
        )
        self.occupy(extra)
        return extra

    def group(self):
        return ServerGroup.objects.create(name=f"pool-{uuid4().hex[:6]}")

    def title(self, *profiles):
        """A movie carried by each of these profiles' providers."""
        movie = Movie.objects.create(name=f"Synthetic Title {uuid4().hex[:8]}")
        for index, profile in enumerate(profiles):
            M3UMovieRelation.objects.create(
                m3u_account=profile.m3u_account,
                movie=movie,
                stream_id=str(9000 + index),
                container_extension="mkv",
            )
        return movie

    def change(self, record, **fields):
        type(record).objects.filter(pk=record.pk).update(**fields)

    def occupy(self, profile):
        """Mark the profile's only connection as in use."""
        self.redis.data[profile_connections_key(profile.id)] = "1"

    def shared_login_key(self, profile):
        return server_group_connections_key(
            profile.m3u_account.server_group_id,
            get_profile_credential_fingerprint(profile),
        )

    # -- requests ----------------------------------------------------------

    def get(self, movie, *, range_header=None, session_id=SESSION, user=None):
        extra = {"HTTP_RANGE": range_header} if range_header else {}
        request = APIRequestFactory().get(f"/proxy/vod/movie/{movie.uuid}", **extra)
        return stream_vod(request, "movie", str(movie.uuid), session_id, user=user)

    def head(self, movie, *, session_id=SESSION):
        request = APIRequestFactory().head(f"/proxy/vod/movie/{movie.uuid}")
        return head_vod(request, "movie", str(movie.uuid), session_id)

    def assert_refused(self, movie, *, limit):
        """Every way the proxy serves a title refuses it, with or without the field."""
        signal, exposed = (LIMIT_REACHED, "Proxy-Status") if limit else (None, None)
        for method, response in (
            ("GET", self.get(movie)),
            ("ranged GET", self.get(movie, range_header="bytes=1024-2047")),
            ("HEAD", self.head(movie)),
        ):
            with self.subTest(method=method):
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.content, b"No available stream")
                self.assertEqual(response.get("Proxy-Status"), signal)
                # A browser player on another origin may read that field only.
                self.assertEqual(response.get("Access-Control-Expose-Headers"), exposed)

    # -- connection limits are the only cause ------------------------------

    def test_limit_is_reported_when_nothing_else_is_wrong(self):
        def only_provider():
            return [self.provider(full=True)]

        def every_provider():
            return [self.provider(full=True, priority=10), self.provider(full=True)]

        def every_profile_of_a_provider():
            profile = self.provider(full=True)
            self.extra_profile(profile)
            return [profile]

        def server_group_member_at_its_own_limit():
            return [self.provider(full=True, group=self.group())]

        def login_shared_through_a_server_group():
            profile = self.provider(group=self.group())
            # Another account in the group is streaming on the same login.
            self.redis.data[self.shared_login_key(profile)] = "1"
            return [profile]

        for providers in (
            only_provider,
            every_provider,
            every_profile_of_a_provider,
            server_group_member_at_its_own_limit,
            login_shared_through_a_server_group,
        ):
            with self.subTest(providers.__name__):
                self.assert_refused(self.title(*providers()), limit=True)

    def test_free_alternative_plays(self):
        free = self.provider(priority=5)
        movie = self.title(self.provider(full=True, priority=10), free)

        response = self.get(movie, range_header="bytes=1024-2047")

        self.assertEqual(response.status_code, 206)
        self.assertNotIn("Proxy-Status", response)
        served = self.manager.stream_content_with_session.call_args.kwargs
        self.assertEqual(served["m3u_profile"].id, free.id)
        self.assertEqual(served["range_header"], "bytes=1024-2047")

        head_response = self.head(movie)
        self.assertEqual(head_response.status_code, 200)
        self.assertEqual(head_response["Content-Length"], "4096")
        self.assertNotIn("Proxy-Status", head_response)

    def test_retry_plays_once_the_connection_is_released(self):
        profile = self.provider(full=True)
        movie = self.title(profile)
        self.assert_refused(movie, limit=True)

        del self.redis.data[profile_connections_key(profile.id)]
        response = self.get(movie)

        self.assertEqual(response.status_code, 206)
        self.assertNotIn("Proxy-Status", response)

    # -- anything else in the way: no field --------------------------------

    def other_failures(self):
        """Ways a provider is unusable for a reason a free connection would not fix."""

        def no_active_profile(profile):
            self.change(profile, is_active=False)

        def no_login(profile):
            self.change(profile.m3u_account, password="")

        def broken_transform(profile):
            self.change(profile, **BROKEN_TRANSFORM)

        def pooled_login_unknown(profile):
            self.change(profile.m3u_account, server_group=self.group())
            self.change(profile, **BROKEN_TRANSFORM)

        def one_profile_full_one_broken(profile):
            self.occupy(profile)
            self.extra_profile(profile, **BROKEN_TRANSFORM)

        def port_that_is_not_a_number(profile):
            # Starts with http:// but could never be requested.
            address = "http://127.0.0.1:bad/live/u/p/1234.ts"
            self.change(profile, search_pattern="^.*$", replace_pattern=address)

        def no_host(profile):
            address = "http:///sub/live/u/p/1234.ts"
            self.change(profile, search_pattern="^.*$", replace_pattern=address)

        def counter_lookup_fails(profile):
            self.redis.failing.add(profile_connections_key(profile.id))

        def counter_is_not_a_number(profile):
            self.redis.data[profile_connections_key(profile.id)] = "unknown"

        # Each failure, and whether the provider is at its limit as well.
        return (
            (no_active_profile, False),
            (no_login, False),
            (no_login, True),
            (broken_transform, False),
            (broken_transform, True),
            (pooled_login_unknown, False),
            (pooled_login_unknown, True),
            (one_profile_full_one_broken, False),
            (port_that_is_not_a_number, True),
            (no_host, True),
            (counter_lookup_fails, False),
            (counter_is_not_a_number, False),
        )

    def test_any_other_failure_keeps_the_field_off(self):
        for failure, at_limit in self.other_failures():
            # Alone, then beside a provider at its limit tried first or last.
            for beside in (None, 10, 1):
                with self.subTest(failure.__name__, at_limit=at_limit, beside=beside):
                    providers = [self.provider(priority=5)]
                    failure(providers[0])
                    if at_limit:
                        self.occupy(providers[0])
                    if beside:
                        providers.append(self.provider(full=True, priority=beside))

                    self.assert_refused(self.title(*providers), limit=False)

    def test_title_no_provider_carries(self):
        self.assert_refused(self.title(), limit=False)

    def test_redirect_mode_refusal(self):
        movie = self.title(self.provider(full=True, group=self.group()))
        self.redirect_mode.return_value = True

        with patch(
            "apps.m3u.connection_pool.get_profile_credential_fingerprint"
        ) as fingerprint, patch(f"{VIEWS}._build_vod_stream_url") as build_url:
            responses = self.get(movie, session_id=None), self.head(movie, session_id=None)

        for response in responses:
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.content, b"No available stream")
            self.assertNotIn("Proxy-Status", response)
        # Redirect mode does no more work for a refusal than it did before.
        fingerprint.assert_not_called()
        build_url.assert_not_called()

    def test_limits_enforced_elsewhere_answer_429_without_the_field(self):
        viewer = User.objects.create_user(username="synthetic-viewer", password="unused")
        with patch(f"{VIEWS}.check_user_stream_limits", return_value=False):
            over_viewer_limit = self.get(
                self.title(self.provider(full=True)), user=viewer
            )

        # The slot went to someone else between selection and reservation.
        self.manager.stream_content_with_session.return_value = HttpResponse(
            "Connection limit exceeded for profile", status=429
        )
        lost_the_slot = self.get(self.title(self.provider()))

        for response in (over_viewer_limit, lost_the_slot):
            self.assertEqual(response.status_code, 429)
            self.assertNotIn("Proxy-Status", response)

    def test_provider_answering_503(self):
        movie = self.title(self.provider())
        self.manager.stream_content_with_session.return_value = HttpResponse(
            "Service Unavailable", status=503
        )
        self.provider_get.return_value = MagicMock(status_code=503, headers={})

        for response in (self.get(movie), self.head(movie)):
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("Proxy-Status", response)

    # -- the field costs nothing -------------------------------------------

    def test_refusal_reads_what_it_read_before_and_takes_nothing(self):
        plain = self.provider(full=True, priority=10)
        pooled = self.provider(priority=5, group=self.group())
        shared_key = self.shared_login_key(pooled)
        self.redis.data[shared_key] = "1"
        movie = self.title(plain, pooled)
        plain_key = profile_connections_key(plain.id)
        pooled_key = profile_connections_key(pooled.id)

        for request in (self.get, self.head):
            self.assertEqual(request(movie).get("Proxy-Status"), LIMIT_REACHED)
            # Once for the log line and once for the decision, as before, and
            # the shared login only where the profile itself is free.
            self.assertEqual(
                self.redis.counter_reads,
                [plain_key, plain_key, pooled_key, pooled_key, shared_key],
            )
            self.redis.counter_reads.clear()

        self.assertEqual(self.redis.writes, [])
        self.manager.stream_content_with_session.assert_not_called()
        self.provider_get.assert_not_called()

    def test_refusal_does_not_log_a_provider_login(self):
        profile = self.provider(full=True)
        account = profile.m3u_account
        movie = self.title(profile)
        # A second login on the same provider, reached through a transform.
        self.extra_profile(
            profile,
            search_pattern=f"{account.username}/{PASSWORD}",
            replace_pattern="second-login/second-synthetic-pass",
        )

        # The "apps" logger does not propagate to the root logger.
        with self.assertLogs("apps", level="DEBUG") as logs:
            self.assert_refused(movie, limit=True)
            # The same check when the transform no longer applies.
            self.change(account, username="renamed-login")
            self.assert_refused(movie, limit=False)

        logged = "\n".join(logs.output)
        self.assertIn("Transformed complete URL for profile", logged)
        self.assertIn("search_pattern did not match", logged)
        for secret in (
            PASSWORD,
            account.username,
            "second-synthetic-pass",
            "provider.invalid",
        ):
            self.assertNotIn(secret, logged)

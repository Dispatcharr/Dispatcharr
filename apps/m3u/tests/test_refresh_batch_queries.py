"""Refreshing unchanged streams must not cost extra queries for each stream."""

from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext

from apps.channels.models import ChannelGroup, Stream
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import process_m3u_batch_direct


class UnchangedStreamRefreshQueryTests(TransactionTestCase):
    # process_m3u_batch_direct closes all connections on entry, which a
    # TestCase transaction cannot survive.

    def _refresh_unchanged_query_count(self, stream_count):
        account = M3UAccount.objects.create(
            name=f"queries-{stream_count}",
            server_url="http://example.test/queries.m3u",
        )
        group = ChannelGroup.objects.create(name=f"queries-{stream_count}")
        batch = [
            {
                "name": f"Stream {index}",
                "url": f"http://example.test/{stream_count}/{index}.ts",
                "attributes": {"group-title": group.name},
            }
            for index in range(stream_count)
        ]

        def refresh():
            return process_m3u_batch_direct(
                account.id, batch, {group.name: group.id}, ["url"],
                compiled_filters=[],
            )

        refresh()
        self.assertEqual(Stream.objects.filter(m3u_account=account).count(), stream_count)
        with CaptureQueriesContext(connection) as queries:
            result = refresh()
        self.assertIn(f"{stream_count} unchanged", result)
        return len(queries.captured_queries)

    def test_query_count_does_not_grow_with_stream_count(self):
        self.assertEqual(
            self._refresh_unchanged_query_count(1),
            self._refresh_unchanged_query_count(20),
        )

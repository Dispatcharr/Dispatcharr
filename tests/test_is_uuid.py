import uuid

from django.test import SimpleTestCase

from core.utils import is_uuid


class IsUuidTests(SimpleTestCase):
    def test_accepts_uuid_values(self):
        value = uuid.uuid4()

        self.assertTrue(is_uuid(value))
        self.assertTrue(is_uuid(str(value)))
        self.assertTrue(is_uuid(value.hex))

    def test_rejects_stream_preview_worker_ids(self):
        stream_hash = "a" * 64

        self.assertFalse(is_uuid(stream_hash))
        self.assertFalse(is_uuid(f"{stream_hash}.p74"))

    def test_rejects_values_that_are_not_uuids(self):
        for value in (None, "", "channel-uuid", 42):
            with self.subTest(value=value):
                self.assertFalse(is_uuid(value))

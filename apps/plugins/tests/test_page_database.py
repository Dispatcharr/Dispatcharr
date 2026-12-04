from unittest import TestCase
from unittest.mock import Mock, patch

from apps.plugins.database import protect_page_transactions


class FakeConnection:
    def __init__(self, atomic=False, alias='default'):
        self.in_atomic_block = atomic
        self.alias = alias
        self.closed = 0

    def close(self):
        self.closed += 1


class PageTransactionProtectionTests(TestCase):
    def test_close_is_deferred_until_transaction_finishes(self):
        db = FakeConnection(atomic=True)
        with patch('apps.plugins.database.connections.all', return_value=[db]):
            with protect_page_transactions():
                db.close()
                db.close()
                self.assertEqual(db.closed, 0)
                db.in_atomic_block = False
            self.assertEqual(db.closed, 1)
            self.assertNotIn('close', db.__dict__)
            db.close()
            self.assertEqual(db.closed, 2)

    def test_close_outside_transaction_is_not_delayed(self):
        db = FakeConnection()
        with patch('apps.plugins.database.connections.all', return_value=[db]):
            with protect_page_transactions():
                db.close()
                self.assertEqual(db.closed, 1)
        self.assertEqual(db.closed, 1)

    def test_cleanup_on_handler_error(self):
        db = FakeConnection(atomic=True)
        with patch('apps.plugins.database.connections.all', return_value=[db]):
            with self.assertRaisesRegex(RuntimeError, 'failed'):
                with protect_page_transactions():
                    db.close()
                    db.in_atomic_block = False
                    raise RuntimeError('failed')
        self.assertEqual(db.closed, 1)
        self.assertNotIn('close', db.__dict__)

    def test_cleanup_does_not_close_an_outer_transaction(self):
        db = FakeConnection(atomic=True, alias='other')
        with patch('apps.plugins.database.connections.all', return_value=[db]), \
             patch('apps.plugins.database.transaction.on_commit') as on_commit:
            with protect_page_transactions():
                db.close()
            self.assertEqual(db.closed, 0)
            on_commit.assert_called_once()
            callback = on_commit.call_args.args[0]
            self.assertEqual(on_commit.call_args.kwargs, {'using': 'other'})
            callback()
            self.assertEqual(db.closed, 1)

    def test_existing_override_is_restored(self):
        db = FakeConnection()
        override = Mock()
        db.close = override
        with patch('apps.plugins.database.connections.all', return_value=[db]):
            with protect_page_transactions():
                db.close()
        self.assertIs(db.close, override)
        override.assert_called_once()

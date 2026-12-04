from unittest.mock import patch

from django.db import connection, transaction
from django.test import TransactionTestCase

from apps.plugins.database import protect_page_transactions
from apps.proxy.config import BaseConfig


class PageDatabaseIntegrationTests(TransactionTestCase):
    def test_proxy_settings_cache_miss_does_not_close_page_transaction(self):
        with patch.object(BaseConfig, '_proxy_settings_cache', None), \
             patch('core.models.CoreSettings.get_proxy_settings', return_value={}):
            with protect_page_transactions():
                with transaction.atomic():
                    BaseConfig.get_proxy_settings()
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT 1')
                        self.assertEqual(cursor.fetchone(), (1,))

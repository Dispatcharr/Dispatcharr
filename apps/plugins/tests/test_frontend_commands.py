import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import User
from apps.plugins.api_views import PluginFrontendCommandAPIView
from apps.plugins.loader import PluginManager


class FrontendCommandAPITests(SimpleTestCase):
    def request_command(self, data, *, level=User.UserLevel.ADMIN, acknowledged=True, allowed=True, worker_error=None):
        request = APIRequestFactory().post('/frontend/command/', data, format='json')
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, user_level=level))
        cfg = SimpleNamespace(acknowledged_capabilities=['plugin_frontend'] if acknowledged else [])
        plugin = SimpleNamespace(loaded=True, manifest_compatible=True, frontend={'pages': []})
        with patch('apps.accounts.permissions.network_access_allowed', return_value=True), \
             patch('apps.plugins.api_views.plugins_allowed', return_value=allowed), \
             patch('apps.plugins.api_views.PluginConfig.objects.filter') as config, \
             patch('apps.plugins.api_views.PluginManager.get') as manager, \
             patch('apps.plugins.tasks.run_plugin_ui_request_task.apply_async') as dispatch:
            config.return_value.first.return_value = cfg
            manager.return_value.get_plugin.return_value = plugin
            dispatch.return_value.get.return_value = {'value': 2}
            dispatch.return_value.get.side_effect = worker_error
            response = PluginFrontendCommandAPIView.as_view()(request, key='example')
            return response, dispatch

    def test_admin_command_is_dispatched_to_plugins_worker(self):
        response, dispatch = self.request_command({'command': 'styles.list', 'params': {'x': 1}})
        self.assertEqual(response.data, {'success': True, 'result': {'value': 2}})
        dispatch.assert_called_once_with(args=['example', 'styles.list', {'x': 1}], queue='plugins')

    def test_permission_and_capability_gates(self):
        for kwargs in ({'level': User.UserLevel.STANDARD}, {'acknowledged': False}, {'allowed': False}):
            with self.subTest(kwargs=kwargs):
                response, dispatch = self.request_command({'command': 'status'}, **kwargs)
                self.assertIn(response.status_code, (403, 404))
                dispatch.assert_not_called()

    def test_invalid_requests_are_rejected(self):
        for data in ({'command': ''}, {'command': 'x' * 129}, {'command': 'x', 'params': []}):
            with self.subTest(data=json.dumps(data)[:100]):
                response, dispatch = self.request_command(data)
                self.assertEqual(response.status_code, 400)
                dispatch.assert_not_called()

    def test_request_size_limit(self):
        with patch.object(PluginFrontendCommandAPIView, 'max_request_bytes', 1024):
            response, dispatch = self.request_command({'command': 'x', 'params': {'value': 'x' * 1024}})
        self.assertEqual(response.status_code, 400)
        dispatch.assert_not_called()

    def test_accepts_request_larger_than_old_limit(self):
        response, dispatch = self.request_command({'command': 'upload.metadata', 'params': {'value': 'x' * (3 * 1024 * 1024)}})
        self.assertEqual(response.status_code, 200)
        dispatch.assert_called_once()

    def test_validation_errors_from_plugin_are_returned_to_page(self):
        response, _ = self.request_command({'command': 'backup.restore'}, worker_error=ValueError('Invalid backup'))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['error'], 'Invalid backup')


class FrontendCommandWorkerTests(TestCase):
    def test_page_handler_runs_with_transaction_protection(self):
        manager = object.__new__(PluginManager)
        manager.plugins_dir = '/unused'
        manager.discover_plugins = Mock()
        manager._configs_available = True
        manager._plugin_revision_current = Mock(return_value=True)
        manager._build_context = Mock(return_value={})
        guard = MagicMock()
        handler = Mock(return_value={'ok': True})
        plugin = SimpleNamespace(loaded=True, instance=SimpleNamespace(handle_ui_request=handler),
                                 manifest_compatible=True, manifest_schema_version=2,
                                 frontend={'pages': [{'id': 'home'}]}, capabilities=[])
        manager.get_plugin = Mock(return_value=plugin)
        cfg = SimpleNamespace(enabled=True, acknowledged_capabilities=['plugin_frontend'])
        with patch('apps.plugins.loader._plugin_reload_lock'), \
             patch('apps.plugins.loader.require_plugins_allowed'), \
             patch('apps.plugins.loader.PluginConfig.objects.get', return_value=cfg), \
             patch('apps.plugins.loader.close_old_connections'), \
             patch('apps.plugins.loader.protect_page_transactions', return_value=guard):
            self.assertEqual(manager.run_ui_request('example', 'test', {}), {'ok': True})
            guard.__enter__.assert_called_once()
            guard.__exit__.assert_called_once()

    def test_worker_rechecks_permissions_and_uses_plugin_handler(self):
        manager = object.__new__(PluginManager)
        manager.plugins_dir = '/unused'
        manager.discover_plugins = Mock()
        manager._configs_available = True
        manager._plugin_revision_current = Mock(return_value=True)
        manager._build_context = Mock(return_value={'context': True})
        handler = Mock(return_value={'answer': 42})
        plugin = SimpleNamespace(loaded=True, instance=SimpleNamespace(handle_ui_request=handler),
                                 manifest_compatible=True, manifest_schema_version=2,
                                 frontend={'pages': [{'id': 'home'}]}, capabilities=[])
        manager.get_plugin = Mock(return_value=plugin)
        cfg = SimpleNamespace(enabled=True, acknowledged_capabilities=['plugin_frontend'])
        with patch('apps.plugins.loader._plugin_reload_lock'), \
             patch('apps.plugins.loader.require_plugins_allowed'), \
             patch('apps.plugins.loader.PluginConfig.objects.get', return_value=cfg), \
             patch('apps.plugins.loader.close_old_connections'):
            self.assertEqual(manager.run_ui_request('example', 'answer', {}), {'answer': 42})
            handler.assert_called_once_with('answer', {}, {'context': True})
            cfg.acknowledged_capabilities = []
            with self.assertRaises(PermissionError):
                manager.run_ui_request('example', 'answer', {})

    def test_worker_accepts_large_json_response_without_task_events(self):
        from apps.plugins.tasks import run_plugin_ui_request_task
        payload = {'data': 'x' * (3 * 1024 * 1024)}
        with patch('apps.plugins.loader.PluginManager.get') as get_manager:
            get_manager.return_value.run_ui_request.return_value = payload
            self.assertEqual(run_plugin_ui_request_task.run('example', 'data', {}), payload)
            get_manager.return_value.reload_plugin.assert_not_called()

    def test_page_command_discovers_outside_lock_and_rechecks_revision(self):
        manager = object.__new__(PluginManager)
        manager.plugins_dir = '/unused'
        manager._configs_available = True
        held = []
        def discover(**kwargs):
            self.assertFalse(held, 'discovery must not run under the shared reload lock')
        manager.discover_plugins = Mock(side_effect=discover)
        manager._plugin_revision_current = Mock(side_effect=[False, True])
        manager._build_context = Mock(return_value={})
        handler = Mock(return_value={'ok': True})
        manager.get_plugin = Mock(return_value=SimpleNamespace(
            loaded=True, instance=SimpleNamespace(handle_ui_request=handler), manifest_compatible=True,
            manifest_schema_version=2, frontend={'pages': [{'id': 'home'}]}, capabilities=[]))
        cfg = SimpleNamespace(enabled=True, acknowledged_capabilities=['plugin_frontend'])
        @contextmanager
        def lock(*args, **kwargs):
            self.assertTrue(kwargs['shared'])
            held.append(True)
            try:
                yield
            finally:
                held.pop()
        with patch('apps.plugins.loader._plugin_reload_lock', lock), \
             patch('apps.plugins.loader.require_plugins_allowed'), \
             patch('apps.plugins.loader.PluginConfig.objects.get', return_value=cfg), \
             patch('apps.plugins.loader.close_old_connections'):
            self.assertEqual(manager.run_ui_request('example', 'test', {}), {'ok': True})
        self.assertEqual(manager.discover_plugins.call_count, 2)
        handler.assert_called_once()

    def test_page_command_fails_closed_when_configs_are_unavailable(self):
        manager = object.__new__(PluginManager)
        manager.plugins_dir = '/unused'
        manager._configs_available = False
        manager.discover_plugins = Mock()
        with patch('apps.plugins.loader.require_plugins_allowed'), \
             patch('apps.plugins.loader.close_old_connections'):
            with self.assertRaisesRegex(RuntimeError, 'configuration is unavailable'):
                manager.run_ui_request('example', 'test', {})

    def test_page_command_rechecks_safe_mode_after_acquiring_lock(self):
        manager = object.__new__(PluginManager)
        manager.plugins_dir = '/unused'
        manager._configs_available = True
        manager.discover_plugins = Mock()
        manager._plugin_revision_current = Mock(return_value=True)
        manager.get_plugin = Mock()
        with patch('apps.plugins.loader._plugin_reload_lock'), \
             patch('apps.plugins.loader.require_plugins_allowed', side_effect=[None, PermissionError('safe mode')]), \
             patch('apps.plugins.loader.close_old_connections'):
            with self.assertRaises(PermissionError):
                manager.run_ui_request('example', 'test', {})
        manager.get_plugin.assert_not_called()

    def test_handler_can_dispatch_declared_action_via_context(self):
        manager = object.__new__(PluginManager)
        manager.plugins_dir = '/unused'
        manager.discover_plugins = Mock()
        manager._configs_available = True
        manager._plugin_revision_current = Mock(return_value=True)
        dispatch = Mock(return_value='task-123')
        manager._build_context = Mock(return_value={'dispatch_task': dispatch})
        plugin = SimpleNamespace(
            loaded=True, manifest_compatible=True, manifest_schema_version=2,
            frontend={'pages': [{'id': 'home'}]}, capabilities=['background_tasks'],
            instance=SimpleNamespace(handle_ui_request=lambda command, params, context: {
                'task_id': context['dispatch_task']('sync', params),
            }),
        )
        manager.get_plugin = Mock(return_value=plugin)
        cfg = SimpleNamespace(enabled=True, acknowledged_capabilities=['plugin_frontend'])
        with patch('apps.plugins.loader._plugin_reload_lock'), \
             patch('apps.plugins.loader.require_plugins_allowed'), \
             patch('apps.plugins.loader.PluginConfig.objects.get', return_value=cfg), \
             patch('apps.plugins.loader.close_old_connections'):
            self.assertEqual(manager.run_ui_request('example', 'start', {'scope': 'all'}), {'task_id': 'task-123'})
        dispatch.assert_called_once_with('sync', {'scope': 'all'})

from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import User
from apps.plugins.api_views import PluginFrontendImageAPIView
from apps.plugins.frontend_images import MAX_IMAGE_BYTES, load_image
from core.http_security import validate_outbound_http_url


def remote(body, status=200, headers=None):
    response = Mock(status_code=status, headers=headers or {})
    response.iter_content.return_value = [body]
    return response


class FrontendImageTests(SimpleTestCase):
    @patch('core.http_security.socket.getaddrinfo')
    def test_public_policy_rejects_shared_address_space(self, lookup):
        lookup.return_value = [(2, 1, 6, '', ('100.64.0.1', 0))]
        with self.assertRaises(ValueError):
            validate_outbound_http_url('http://example.com', require_global=True)

    @patch('apps.plugins.frontend_images.get_ssrf_safe')
    def test_raster_is_bounded_and_fetch_uses_public_addresses(self, fetch):
        fetch.return_value = remote(b'\x89PNG\r\n\x1a\nimage')
        self.assertTrue(load_image({'type': 'url', 'url': 'https://example.com/image'}).startswith('data:image/png;base64,'))
        self.assertFalse(fetch.call_args.kwargs['allow_private'])
        self.assertFalse(fetch.call_args.kwargs['allow_loopback'])
        self.assertTrue(fetch.call_args.kwargs['require_global'])
        fetch.return_value = remote(b'\x89PNG\r\n\x1a\n' + b'x' * MAX_IMAGE_BYTES)
        with self.assertRaises(ValueError):
            load_image({'type': 'url', 'url': 'https://example.com/image'})
        fetch.return_value.close.assert_called_once()

    @patch('apps.plugins.frontend_images.get_ssrf_safe')
    def test_svg_html_and_credentials_are_rejected(self, fetch):
        for body in (b'<svg onload="alert(1)"></svg>', b'<html><script>alert(1)</script></html>'):
            fetch.return_value = remote(body)
            with self.assertRaises(ValueError):
                load_image({'type': 'url', 'url': 'https://example.com/image'})
        fetch.reset_mock()
        with self.assertRaises(ValueError):
            load_image({'type': 'url', 'url': 'https://user:pass@example.com/image'})
        fetch.assert_not_called()

    @patch('apps.plugins.frontend_images.get_ssrf_safe')
    def test_redirects_recheck_credentials_and_address_policy(self, fetch):
        first = remote(b'', 302, {'Location': 'http://user:pass@127.0.0.1/'})
        fetch.return_value = first
        with self.assertRaises(ValueError):
            load_image({'type': 'url', 'url': 'https://example.com/image'})
        first.close.assert_called_once()
        fetch.assert_called_once()
        fetch.reset_mock()
        fetch.side_effect = [remote(b'', 302, {'Location': 'http://127.0.0.1/'}), ValueError('blocked')]
        with self.assertRaises(ValueError):
            load_image({'type': 'url', 'url': 'https://example.com/image'})
        self.assertFalse(fetch.call_args.kwargs['allow_private'])

    def test_managed_logo_reads_only_the_configured_logo(self):
        response = Mock(status_code=200, streaming=False, content=b'\xff\xd8\xffimage')
        with patch('apps.channels.models.Logo.objects.filter') as logos, \
             patch('apps.plugins.frontend_images.serve_local_or_remote_image', return_value=response) as serve:
            logos.return_value.first.return_value = SimpleNamespace(url='/data/logos/example.jpg')
            self.assertTrue(load_image({'type': 'logo', 'id': 17}).startswith('data:image/jpeg;base64,'))
            serve.assert_called_once_with('/data/logos/example.jpg', log_label='plugin page image')
            response.close.assert_called_once()
            with self.assertRaises(ValueError):
                load_image({'type': 'logo', 'id': 17, 'url': '/data/secrets'})

    def test_image_endpoint_checks_admin_and_plugin_capability(self):
        for level, acknowledged, expected in ((User.UserLevel.STANDARD, True, 403), (User.UserLevel.ADMIN, False, 404)):
            request = APIRequestFactory().post('/image/', {'type': 'url', 'url': 'https://example.com'}, format='json')
            force_authenticate(request, user=SimpleNamespace(is_authenticated=True, user_level=level))
            with patch('apps.accounts.permissions.network_access_allowed', return_value=True), \
                 patch('apps.plugins.api_views.plugins_allowed', return_value=True), \
                 patch('apps.plugins.api_views.PluginConfig.objects.filter') as config, \
                 patch('apps.plugins.frontend_images.load_image') as loader:
                config.return_value.first.return_value = SimpleNamespace(acknowledged_capabilities=['plugin_frontend'] if acknowledged else [])
                response = PluginFrontendImageAPIView.as_view()(request, key='example')
                self.assertEqual(response.status_code, expected)
                loader.assert_not_called()

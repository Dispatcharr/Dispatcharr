import os
import unittest
from unittest.mock import MagicMock, patch

import requests


def _mock_response(status_code, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload or {}
    return resp


class TestIpGeoFallback(unittest.TestCase):
    def _load_helper(self):
        from core.api_views import _lookup_ip_geo

        return _lookup_ip_geo

    def test_ipapi_primary_succeeds(self):
        _lookup_ip_geo = self._load_helper()
        with patch("core.api_views.requests.get") as mock_get:
            mock_get.return_value = _mock_response(
                200,
                {"country_code": "US", "country_name": "United States", "city": "Mountain View"},
            )
            cc, cn, city = _lookup_ip_geo("8.8.8.8", {})
            self.assertEqual((cc, cn, city), ("US", "United States", "Mountain View"))
            self.assertEqual(mock_get.call_count, 1)

    def test_falls_back_to_ip2location_keyless(self):
        _lookup_ip_geo = self._load_helper()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("IP2LOCATION_API_KEY", None)
            with patch("core.api_views.requests.get") as mock_get:
                mock_get.side_effect = [
                    _mock_response(429),
                    requests.RequestException("timeout"),
                    _mock_response(
                        200,
                        {
                            "ip": "8.8.8.8",
                            "country_code": "US",
                            "country_name": "United States of America",
                            "city_name": "Mountain View",
                        },
                    ),
                ]
                cc, cn, city = _lookup_ip_geo("8.8.8.8", {"User-Agent": "Dispatcharr"})
                self.assertEqual((cc, cn, city), ("US", "United States of America", "Mountain View"))
                self.assertEqual(mock_get.call_count, 3)
                _, kwargs = mock_get.call_args
                self.assertEqual(kwargs["params"], {"ip": "8.8.8.8"})

    def test_falls_back_to_ip2location_with_optional_api_key(self):
        _lookup_ip_geo = self._load_helper()
        with patch.dict(os.environ, {"IP2LOCATION_API_KEY": "test-key-123"}, clear=False):
            with patch("core.api_views.requests.get") as mock_get:
                mock_get.side_effect = [
                    _mock_response(429),
                    _mock_response(503),
                    _mock_response(
                        200,
                        {
                            "ip": "8.8.8.8",
                            "country_code": "US",
                            "country_name": "United States of America",
                            "city_name": "Mountain View",
                        },
                    ),
                ]
                cc, cn, city = _lookup_ip_geo("8.8.8.8", {})
                self.assertEqual((cc, cn, city), ("US", "United States of America", "Mountain View"))
                _, kwargs = mock_get.call_args
                self.assertEqual(kwargs["params"], {"ip": "8.8.8.8", "key": "test-key-123"})

    def test_all_providers_fail_returns_none_tuple(self):
        _lookup_ip_geo = self._load_helper()
        with patch("core.api_views.requests.get") as mock_get:
            mock_get.side_effect = [
                _mock_response(429),
                _mock_response(500),
                requests.RequestException("network error"),
            ]
            self.assertEqual(_lookup_ip_geo("8.8.8.8", {}), (None, None, None))


if __name__ == "__main__":
    unittest.main()

"""Offline regression tests for bottle plugins, /v1 non-dict JSON, and captcha adapters."""

import asyncio
import json
import logging
import unittest
from unittest import mock

from bottle import Bottle
from webtest import TestApp

import flaresolverr
from bottle_plugins import logger_plugin as logger_mod
from bottle_plugins import prometheus_plugin as prom_mod
from captcha_solvers.capsolver import CapSolverAdapter
from captcha_solvers.twocaptcha import TwoCaptchaAdapter


class PrometheusPluginEdgeTests(unittest.TestCase):
    def _run_with_response(self, payload, req_json=None):
        app = Bottle()
        app.install(prom_mod.prometheus_plugin)

        @app.post('/v1')
        def _v1():
            return payload

        req_counter = mock.MagicMock()
        req_duration = mock.MagicMock()
        with mock.patch.object(prom_mod, 'PROMETHEUS_ENABLED', True), \
                mock.patch.object(prom_mod, 'REQUEST_COUNTER', req_counter), \
                mock.patch.object(prom_mod, 'REQUEST_DURATION', req_duration):
            client = TestApp(app)
            if req_json is None:
                client.post('/v1', '')
            else:
                client.post_json('/v1', req_json)
        return req_counter, req_duration

    def test_none_request_json_and_none_message_do_not_crash(self):
        payload = {
            'status': 'error',
            'message': None,
            'startTimestamp': 1000,
            'endTimestamp': 2000,
            'solution': None,
        }
        req_counter, req_duration = self._run_with_response(payload, req_json=None)
        req_duration.labels.assert_called_once_with(domain='unknown')
        req_counter.labels.assert_called_once_with(domain='unknown', result='unknown')

    def test_missing_hostname_falls_back_to_unknown(self):
        payload = {
            'status': 'ok',
            'message': 'Challenge solved!',
            'startTimestamp': 1000,
            'endTimestamp': 2500,
            'solution': {'url': 'not-a-url'},
        }
        req_counter, req_duration = self._run_with_response(payload, req_json={'url': 'not-a-url'})
        req_duration.labels.assert_called_once_with(domain='unknown')
        req_counter.labels.assert_called_once_with(domain='unknown', result='solved')


class LoggerPluginHealthPathTests(unittest.TestCase):
    def setUp(self):
        self.app = Bottle()
        self.app.install(logger_mod.logger_plugin)

        @self.app.route('/health')
        def _health():
            return {'status': 'ok'}

        @self.app.route('/')
        def _index():
            return {'status': 'ok'}

        self.client = TestApp(self.app)

    def test_exact_health_path_is_not_logged(self):
        with mock.patch.object(logging, 'info') as mock_info:
            self.client.get('/health')
            mock_info.assert_not_called()

    def test_query_ending_with_health_is_still_logged(self):
        with mock.patch.object(logging, 'info') as mock_info:
            self.client.get('/?next=/health')
            mock_info.assert_called_once()


class ControllerNonDictJsonTests(unittest.TestCase):
    def test_json_array_body_returns_error_instead_of_typeerror(self):
        app = Bottle()
        app.post('/v1')(flaresolverr.controller_v1)
        client = TestApp(app)
        res = client.post(
            '/v1',
            params=json.dumps([1, 2, 3]),
            content_type='application/json',
            expect_errors=True,
        )
        self.assertEqual(res.status_int, 500)
        self.assertEqual(res.json.get('status'), 'error')
        self.assertIn('cmd', res.json.get('message', ''))


class CaptchaSolverSafetyTests(unittest.TestCase):
    def _assert_timeout_and_redaction(self, adapter_cls, secret):
        adapter = adapter_cls()
        adapter.api_key = secret
        captured = {}

        class _BoomSession:
            def __init__(self, timeout=None):
                captured['timeout'] = timeout

            async def __aenter__(self):
                raise RuntimeError(f'request failed: https://api.example/x?key={secret}')

            async def __aexit__(self, *args):
                return False

        with mock.patch('aiohttp.ClientSession', _BoomSession), \
                mock.patch.object(logging, 'error') as mock_error:
            result = asyncio.run(adapter.solve_turnstile('sitekey', 'https://example.com'))

        self.assertIsNone(result)
        self.assertIsNotNone(captured['timeout'])
        self.assertEqual(captured['timeout'].total, 30)
        mock_error.assert_called_once()
        logged = ' '.join(str(a) for a in mock_error.call_args.args)
        self.assertNotIn(secret, logged)

    def test_capsolver_timeout_and_redacts_exception(self):
        self._assert_timeout_and_redaction(CapSolverAdapter, 'CAP_SECRET_12345')

    def test_twocaptcha_timeout_and_redacts_exception(self):
        self._assert_timeout_and_redaction(TwoCaptchaAdapter, 'TWO_SECRET_67890')


if __name__ == '__main__':
    unittest.main()

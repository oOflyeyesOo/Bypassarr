import logging
import unittest
from unittest import mock

from bottle import Bottle
from webtest import TestApp

from bottle_plugins import prometheus_plugin as prom_mod


class PrometheusPluginSafetyTests(unittest.TestCase):
    def _make_app(self, payload):
        app = Bottle()
        app.install(prom_mod.prometheus_plugin)

        @app.get('/v1')
        def _v1():
            return payload

        return TestApp(app)

    def test_non_dict_responses_are_ignored_without_crash(self):
        for payload in (None, [], True, False, 123, 'oops', 1.5):
            with self.subTest(payload=payload):
                req_counter = mock.MagicMock()
                req_duration = mock.MagicMock()
                with mock.patch.object(prom_mod, 'PROMETHEUS_ENABLED', True), \
                        mock.patch.object(prom_mod, 'REQUEST_COUNTER', req_counter), \
                        mock.patch.object(prom_mod, 'REQUEST_DURATION', req_duration):
                    client = self._make_app(payload)
                    # Non-dict JSON-able responses: webtest/bottle may serialize; but plugin sees actual_response.
                    # Use a direct wrapper call to be explicit.
                    wrapped = prom_mod.prometheus_plugin(lambda: payload)
                    result = wrapped()
                self.assertEqual(result, payload)
                req_counter.labels.assert_not_called()
                req_duration.labels.assert_not_called()

    def test_metric_export_errors_are_redacted(self):
        secret = 'SECRET_TOKEN_123'
        broken = {'startTimestamp': 1, 'endTimestamp': 2, 'message': 'Error: boom', 'solution': {'url': f'https://e.com/?token={secret}'}}

        def boom(*args, **kwargs):
            raise RuntimeError(f'failed https://u:p@e.com/?token={secret} clientKey={secret}')

        with mock.patch.object(prom_mod, 'PROMETHEUS_ENABLED', True), \
                mock.patch.object(prom_mod, 'REQUEST_DURATION') as req_duration:
            req_duration.labels.side_effect = boom
            wrapped = prom_mod.prometheus_plugin(lambda: broken)
            with self.assertLogs(level='WARNING') as cm:
                result = wrapped()

        self.assertEqual(result, broken)
        joined = '\n'.join(cm.output)
        self.assertIn('Error exporting metrics:', joined)
        self.assertNotIn(secret, joined)

    def test_preserialized_json_exports_metrics_from_environ(self):
        app = Bottle()
        app.install(prom_mod.prometheus_plugin)

        @app.post('/v1')
        def _v1():
            from bottle import request, response
            request.environ['bypassarr.metrics_response'] = {
                'startTimestamp': 1000,
                'endTimestamp': 1500,
                'message': 'Challenge solved!',
                'solution': {'url': 'https://example.com/page'},
            }
            response.content_type = 'application/json'
            return '{"status":"ok"}'

        req_counter = mock.MagicMock()
        req_duration = mock.MagicMock()
        with mock.patch.object(prom_mod, 'PROMETHEUS_ENABLED', True), \
                mock.patch.object(prom_mod, 'REQUEST_COUNTER', req_counter), \
                mock.patch.object(prom_mod, 'REQUEST_DURATION', req_duration):
            resp = TestApp(app).post('/v1')

        self.assertEqual(resp.json, {'status': 'ok'})
        req_duration.labels.assert_called_once_with(domain='example.com')
        req_duration.labels.return_value.observe.assert_called_once_with(0.5)
        req_counter.labels.assert_called_once_with(domain='example.com', result='solved')
        req_counter.labels.return_value.inc.assert_called_once()


if __name__ == '__main__':
    unittest.main()

"""Regression tests: no credential may ever reach a log line.

Covers the /v1 controller request dump, the response dump, the error path,
the /stats failure entries and the bottle access log - and asserts at the
same time that the caller-visible payload is unchanged (FlareSolverr /
Prowlarr contract).

Offline: no browser is launched, no network call is made.
"""

import io
import logging
import os
import unittest
from unittest import mock

import flaresolverr
import flaresolverr_service
from bottle_plugins.error_plugin import error_plugin
from bottle_plugins.logger_plugin import logger_plugin
from dtos import V1RequestBase, V1ResponseBase
from webtest import TestApp

URL_SECRET = 'SECRET_URL_TOKEN'
POST_SECRET = 'SECRET_POST_USER'
POST_SECRET2 = 'SECRET_POST_PASS'
COOKIE_SECRET = 'SECRET_COOKIE'
PROXY_SECRET = 'SECRET_PROXY_PASS'
PROXY_USER_SECRET = 'SECRET_PROXY_USER'
HEADER_SECRET = 'SECRET_HEADER'
ERR_SECRET = 'SECRET_ERROR_TOKEN'

SECRETS = [
    URL_SECRET, POST_SECRET, POST_SECRET2, COOKIE_SECRET,
    PROXY_SECRET, PROXY_USER_SECRET, HEADER_SECRET, ERR_SECRET,
]

SENSITIVE_REQUEST = {
    'cmd': 'sessions.list',
    'url': ('https://user:%s@example.com/path?api_key=%s&next=%%2Fhome'
            % (PROXY_SECRET, URL_SECRET)),
    'postData': 'user=%s&pass=%s' % (POST_SECRET, POST_SECRET2),
    'cookies': [{'name': 'sid', 'value': COOKIE_SECRET, 'domain': 'example.com'}],
    'proxy': {'url': 'http://proxy.local:8080',
              'username': PROXY_USER_SECRET,
              'password': PROXY_SECRET},
    'headers': [{'name': 'Authorization', 'value': 'Bearer ' + HEADER_SECRET}],
    'maxTimeout': 60000,
}


def _joined(cm):
    return '\n'.join(cm.output)


class _Collect(logging.Handler):
    def __init__(self, sink):
        super().__init__(level=logging.DEBUG)
        self.sink = sink

    def emit(self, record):
        self.sink.append(record.getMessage())


_PLUGINS_INSTALLED = False


def _prod_app():
    """The real bottle app, with the plugins production installs in __main__."""
    global _PLUGINS_INSTALLED
    if not _PLUGINS_INSTALLED:
        flaresolverr.app.install(logger_plugin)
        flaresolverr.app.install(error_plugin)
        _PLUGINS_INSTALLED = True
    return TestApp(flaresolverr.app)


def _no_env_proxy():
    return (mock.patch.object(flaresolverr, 'env_proxy_url', None),
            mock.patch.object(flaresolverr, 'env_proxy_username', None),
            mock.patch.object(flaresolverr, 'env_proxy_password', None))


class ControllerLogTest(unittest.TestCase):
    def test_invalid_inputs_rejected_before_dispatch_without_logging_values(self):
        for field, value in (
            ('session', True), ('session', 1), ('cookies', [{'value': ERR_SECRET}]),
            ('cookies', [{'name': 'sid', 'value': [ERR_SECRET]}]),
            ('maxTimeout', ERR_SECRET), ('maxTimeout', True), ('maxTimeout', 10**30),
            ('waitInSeconds', float('inf')), ('session_ttl_minutes', -1),
        ):
            req = V1RequestBase({'cmd': 'request.get', field: value,
                                 'headers': [{'Authorization': ERR_SECRET}],
                                 'unknown': ERR_SECRET})
            with self.subTest(field=field), self.assertLogs(level='DEBUG') as logs, \
                    mock.patch.object(flaresolverr_service, '_cmd_request_get') as dispatch:
                dispatch.side_effect = AssertionError('unexpected dispatch')
                result = flaresolverr_service.controller_v1_endpoint(req)
                dispatch.assert_not_called()
                self.assertTrue(result.__error_500__)
                self.assertIn(field, result.message)
                self.assertNotIn(ERR_SECRET, result.message + _joined(logs))

    def test_normal_logging_skips_response_serialization(self):
        req = V1RequestBase({'cmd': 'sessions.list', 'maxTimeout': '1000'})
        with self.assertLogs(level='INFO'), mock.patch.object(
                flaresolverr_service.log_redact, 'sanitize_response') as sanitize:
            result = flaresolverr_service.controller_v1_endpoint(req)
        self.assertEqual(result.status, 'ok')
        self.assertEqual(req.maxTimeout, 1000)
        sanitize.assert_not_called()

    def test_incoming_request_log_is_scrubbed(self):
        req = V1RequestBase(dict(SENSITIVE_REQUEST))
        with self.assertLogs(level='DEBUG') as cm:
            res = flaresolverr_service.controller_v1_endpoint(req)
        text = _joined(cm)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        # ...but the line is still useful: keys, hosts and form names remain
        self.assertIn('Incoming request', text)
        self.assertIn('api_key=***', text)
        self.assertIn('pass=***', text)
        self.assertEqual(res.status, 'ok')

    def test_response_log_scrubbed_but_payload_untouched(self):
        solution = {
            'url': 'https://example.com/?token=' + URL_SECRET,
            'status': 200,
            'cookies': [{'name': 'cf_clearance', 'value': COOKIE_SECRET,
                         'domain': '.example.com'}],
            'response': '<html>' + COOKIE_SECRET + '</html>',
            'screenshot': 'SHOT_' + COOKIE_SECRET,
            'turnstile_token': 'TOK_' + URL_SECRET,
            'userAgent': 'UA/1.0',
        }
        from dtos import V1ResponseBase
        crafted = V1ResponseBase({'status': 'ok', 'message': 'Challenge solved!'})
        crafted.solution = solution

        with mock.patch.object(flaresolverr_service, '_controller_v1_handler',
                               return_value=crafted):
            with self.assertLogs(level='DEBUG') as cm:
                out = flaresolverr_service.controller_v1_endpoint(
                    V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/'}))

        text = _joined(cm)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertIn('[redacted', text)

        # FlareSolverr contract: the caller still gets the real payload.
        self.assertEqual(out.solution['cookies'][0]['value'], COOKIE_SECRET)
        self.assertEqual(out.solution['response'], '<html>' + COOKIE_SECRET + '</html>')
        self.assertEqual(out.solution['turnstile_token'], 'TOK_' + URL_SECRET)
        self.assertEqual(out.solution['screenshot'], 'SHOT_' + COOKIE_SECRET)

    def test_error_path_keeps_contract_but_scrubs_log(self):
        boom = Exception('boom at https://example.com/x?token=' + ERR_SECRET)
        with mock.patch.object(flaresolverr_service, '_controller_v1_handler',
                               side_effect=boom):
            with self.assertLogs(level='DEBUG') as cm:
                out = flaresolverr_service.controller_v1_endpoint(
                    V1RequestBase({'cmd': 'request.get'}))

        text = _joined(cm)
        self.assertNotIn(ERR_SECRET, text)
        self.assertIn('token=***', text)
        self.assertTrue(out.__error_500__)
        # The caller gets the same error shape, but secrets are redacted.
        self.assertEqual(out.message, 'Error: boom at https://example.com/x?token=***')
        self.assertNotIn(ERR_SECRET, out.message)

    def test_stats_failure_entries_are_scrubbed(self):
        before = len(flaresolverr_service._metrics['recent_failures'])
        res = V1ResponseBase({
            'status': 'error',
            'message': 'Error: timeout for https://example.com/' + ERR_SECRET,
        })
        flaresolverr_service.record_outcome(
            res, 'https://example.com/' + ERR_SECRET + '?token=' + ERR_SECRET)
        entries = flaresolverr_service._metrics['recent_failures']
        self.assertEqual(len(entries), before + 1)
        self.assertNotIn(ERR_SECRET, entries[0]['url'])
        self.assertNotIn(ERR_SECRET, entries[0]['message'])
        self.assertEqual(entries[0]['url'], 'https://example.com:443')
        self.assertEqual(entries[0]['reason'], 'timeout')


class AccessLogTest(unittest.TestCase):
    def _app(self):
        from bottle import Bottle
        app = Bottle()
        app.install(logger_plugin)

        @app.get('/probe')
        def probe():
            return {'ok': True}

        @app.get('/health')
        def health():
            return {'status': 'ok'}

        return TestApp(app)

    def test_query_string_values_are_redacted(self):
        app = self._app()
        with self.assertLogs(level='INFO') as cm:
            resp = app.get('/probe?api_key=' + URL_SECRET + '&page=2')
        self.assertEqual(resp.status_int, 200)
        text = _joined(cm)
        self.assertNotIn(URL_SECRET, text)
        self.assertIn('api_key=***', text)
        self.assertIn('/probe', text)

    def test_health_requests_are_not_logged(self):
        app = self._app()
        records = []
        handler = _Collect(records)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            self.assertEqual(app.get('/health').status_int, 200)
        finally:
            root.removeHandler(handler)
        self.assertFalse([r for r in records if '/health' in r])


class FullRouteTest(unittest.TestCase):
    """The real POST /v1 route with the production plugins installed."""

    def test_v1_route_scrubs_logs_and_answers(self):
        app = _prod_app()
        ctx = _no_env_proxy()
        with ctx[0], ctx[1], ctx[2]:
            with self.assertLogs(level='DEBUG') as cm:
                resp = app.post_json('/v1', SENSITIVE_REQUEST)
        self.assertEqual(resp.status_int, 200)
        body = resp.json
        self.assertEqual(body['status'], 'ok')
        self.assertEqual(body['version'], flaresolverr_service.utils.get_flaresolverr_version())

        text = _joined(cm)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertIn('Incoming request', text)
        self.assertIn('POST /v1', text)   # access log line from logger_plugin


class SourceGuardTest(unittest.TestCase):
    """Fail if a raw secret-logging call is reintroduced."""

    SRC = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       os.pardir, 'src'))

    def read(self, name):
        with io.open(os.path.join(self.SRC, name), encoding='utf-8') as f:
            return f.read()

    def test_flaresolverr_service_has_no_raw_dump(self):
        src = self.read('flaresolverr_service.py')
        for forbidden in (
            'body: {utils.object_to_dict(req)}',
            'f"Turnstile token: {token_value}"',
            'f"Navigating to... {req.url}"',
            "f'Navigating to... {req.url}",
        ):
            self.assertNotIn(forbidden, src, forbidden)
        for required in ('log_redact.sanitize_request',
                         'log_redact.sanitize_response',
                         'log_redact.redact_text'):
            self.assertIn(required, src, required)

    def test_utils_proxy_log_is_redacted(self):
        src = self.read('utils.py')
        self.assertNotIn('logging.debug("Using proxy: %s", proxy_url)', src)
        self.assertIn('log_redact.redact_proxy_url', src)

    def test_access_log_is_redacted(self):
        src = self.read(os.path.join('bottle_plugins', 'logger_plugin.py'))
        self.assertNotIn('request.url,', src)
        self.assertIn('log_redact.redact_url(request.url)', src)

    def test_error_log_is_redacted(self):
        src = self.read(os.path.join('bottle_plugins', 'error_plugin.py'))
        self.assertNotIn('logging.error(str(e))', src)
        self.assertIn('log_redact.redact_text', src)


if __name__ == '__main__':
    unittest.main()

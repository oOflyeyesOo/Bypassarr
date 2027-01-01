"""Offline tests for Camoufox performance, caching, pooling, and ops features."""

import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from webtest import TestApp

import engine
import flaresolverr
import flaresolverr_service as svc
import warm_browser
from bottle_plugins.error_plugin import error_plugin
from bottle_plugins.logger_plugin import logger_plugin
from dtos import (STATUS_OK, ChallengeResolutionResultT, ChallengeResolutionT,
                  V1RequestBase, V1ResponseBase)

_PLUGINS_INSTALLED = False


def _app():
    global _PLUGINS_INSTALLED
    if not _PLUGINS_INSTALLED:
        flaresolverr.app.install(logger_plugin)
        flaresolverr.app.install(error_plugin)
        _PLUGINS_INSTALLED = True
    return TestApp(flaresolverr.app)


class EngineContextCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_removes_context_and_clears_listeners(self):
        browser = engine.EngineBrowser()
        ctx = types.SimpleNamespace(close=mock.AsyncMock())
        page = types.SimpleNamespace(close=mock.AsyncMock(), context=ctx)
        browser.contexts.append(ctx)
        tab = engine.EngineTab(browser, page)
        tab._listeners.append(('evt', object(), 'ev', object()))
        tab._routes[1] = object()
        tab._request_guard = object()

        await tab.close()

        page.close.assert_awaited_once()
        ctx.close.assert_awaited_once()
        self.assertNotIn(ctx, browser.contexts)
        self.assertEqual(tab._listeners, [])
        self.assertEqual(tab._routes, {})
        self.assertIsNone(tab._request_guard)

    async def test_create_context_forwards_optional_proxy(self):
        browser = engine.EngineBrowser(context_options={'viewport': {'width': 800, 'height': 600}})
        ctx = types.SimpleNamespace(new_page=mock.AsyncMock(return_value=types.SimpleNamespace(context=None)))
        browser._browser = types.SimpleNamespace(new_context=mock.AsyncMock(return_value=ctx))

        proxy = {'server': 'http://proxy.example:8080'}
        await browser.create_context(proxy=proxy)

        browser._browser.new_context.assert_awaited_once_with(
            viewport={'width': 800, 'height': 600},
            proxy=proxy,
        )


class WarmPoolPerfAndSizingTests(unittest.IsolatedAsyncioTestCase):
    async def test_visibility_state_not_evaluated_when_not_debug(self):
        standby = warm_browser.Standby()
        browser = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock())
        tab = types.SimpleNamespace(
            evaluate=mock.AsyncMock(return_value=1),
            send=mock.AsyncMock(),
            close=mock.AsyncMock(),
        )
        standby.browser = browser
        standby.ready = (browser, tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()

        with mock.patch.object(warm_browser.lifecycle, 'mark'), \
                mock.patch.object(logging.getLogger(), 'isEnabledFor', return_value=False):
            await standby.take()

        tab.evaluate.assert_awaited_once_with('1')

    def test_pool_size_parsing_and_clamping(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WARM_POOL_SIZE', None)
            self.assertEqual(warm_browser._pool_size(), 1)
        with mock.patch.dict(os.environ, {'WARM_POOL_SIZE': '3'}):
            self.assertEqual(warm_browser._pool_size(), 3)
        with mock.patch.dict(os.environ, {'WARM_POOL_SIZE': '99'}):
            self.assertEqual(warm_browser._pool_size(), 8)
        with mock.patch.dict(os.environ, {'WARM_POOL_SIZE': '0'}):
            self.assertEqual(warm_browser._pool_size(), 1)
        with mock.patch.dict(os.environ, {'WARM_POOL_SIZE': 'nope'}):
            self.assertEqual(warm_browser._pool_size(), 1)

    async def test_standby_pool_hands_out_distinct_ready_slots_and_releases(self):
        pool = warm_browser.StandbyPool(2)
        browsers = []
        tabs = []
        for slot in pool.slots:
            b = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock())
            t = types.SimpleNamespace(
                evaluate=mock.AsyncMock(return_value=1),
                send=mock.AsyncMock(),
                close=mock.AsyncMock(),
            )
            b.create_context.return_value = t
            slot.browser = b
            slot.ready = (b, t)
            slot.refill = asyncio.Event()
            slot.ready_event = asyncio.Event()
            slot.worker = object()
            browsers.append(b)
            tabs.append(t)

        with mock.patch.object(warm_browser.lifecycle, 'mark'):
            self.assertEqual(pool.status(), {
                'enabled': True, 'size': 2, 'ready': 2, 'busy': 0, 'launching': 0
            })
            b1, t1 = await pool.take()
            b2, t2 = await pool.take()
            self.assertIsNot(b1, b2)
            self.assertEqual(pool.status()['busy'], 2)
            self.assertTrue(await pool.release(b2, t2))
            self.assertFalse(await pool.release(object(), t1))


class CurlCffiKeepAliveTests(unittest.TestCase):
    def test_session_reused_and_cookies_cleared_before_and_after(self):
        events = []

        class _FakeCookies:
            def clear(self):
                events.append('clear')

        class _FakeResp:
            status_code = 200
            text = '<html>ok</html>'
            headers = {'server': 'nginx'}
            url = 'https://example.com/'

        class _FakeSession:
            def __init__(self):
                events.append('init')
                self.cookies = _FakeCookies()

            def get(self, url, **kwargs):
                events.append(('get', url, kwargs['impersonate']))
                return _FakeResp()

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}):
            svc._probe_fetch_curl_cffi('https://example.com/', {}, 2)
            svc._probe_fetch_curl_cffi('https://example.org/', {}, 2)

        self.assertEqual(events, [
            'init',
            'clear',
            ('get', 'https://example.com/', 'firefox'),
            'clear',
            'clear',
            ('get', 'https://example.org/', 'firefox'),
            'clear',
        ])


class ResponseCacheAndSingleflightTests(unittest.TestCase):
    def setUp(self):
        svc._response_cache.clear()
        svc._response_cache_total_bytes = 0
        svc._metrics['response_cache_hits'] = 0
        svc._metrics['response_cache_misses'] = 0

    def _ok_html(self, url='https://example.com/', body='<html>hello</html>', ua='Firefox/135.0'):
        sol = ChallengeResolutionResultT({})
        sol.url = url
        sol.status = 200
        sol.headers = ['content-type: text/html; charset=utf-8']
        sol.response = body
        sol.cookies = []
        sol.userAgent = ua
        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = 'Challenge not detected! (no browser needed)'
        res.solution = sol
        return res

    def test_caches_and_serves_deep_copy_then_invalidates(self):
        req = V1RequestBase({'url': 'https://example.com/'})
        res = self._ok_html()
        with mock.patch.object(svc, '_response_cache_ua', return_value='Firefox/135.0'):
            svc._cache_response(req, res)
            hit = svc._lookup_cached_response(req, count_metrics=True)
            self.assertIsNotNone(hit)
            self.assertEqual(hit.message, 'Challenge not detected! (cached response)')
            hit.solution.cookies.append({'name': 'mutated', 'value': '1'})
            hit2 = svc._lookup_cached_response(req, count_metrics=True)
            self.assertEqual(hit2.solution.cookies, [])
            svc._pop_cached_response(req)
            self.assertIsNone(svc._lookup_cached_response(req, count_metrics=True))

    def test_skips_identity_non_html_and_challenge(self):
        with mock.patch.object(svc, '_response_cache_ua', return_value='Firefox/135.0'):
            svc._cache_response(V1RequestBase({'url': 'https://example.com/', 'session': 's1'}), self._ok_html())
            svc._cache_response(V1RequestBase({'url': 'https://example.com/'}),
                                self._ok_html(body='<title>Just a moment...</title>'))
            non_html = self._ok_html(body='{"ok": true}')
            non_html.solution.headers = ['content-type: application/json']
            svc._cache_response(V1RequestBase({'url': 'https://example.com/'}), non_html)
        self.assertEqual(len(svc._response_cache), 0)

    def test_skips_set_cookie_cache_control_and_vary(self):
        with mock.patch.object(svc, '_response_cache_ua', return_value='Firefox/135.0'):
            for hdr in (
                'set-cookie: sid=abc; HttpOnly',
                'cache-control: private, max-age=60',
                'cache-control: no-store',
                'vary: Cookie',
            ):
                res = self._ok_html()
                res.solution.headers = ['content-type: text/html', hdr]
                svc._cache_response(V1RequestBase({'url': 'https://example.com/'}), res)
        self.assertEqual(len(svc._response_cache), 0)

    def test_singleflight_coalesces_concurrent_probes(self):
        req_a = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/page'})
        req_b = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/page'})
        started = threading.Event()
        calls = []

        def slow_probe(req):
            calls.append(req.url)
            started.set()
            time.sleep(0.05)
            return self._ok_html(url=req.url)

        results = []
        with mock.patch.object(svc, 'HTTP_PROBE_FIRST', True), \
                mock.patch.object(svc, '_validate_request_url'), \
                mock.patch.object(svc, '_response_cache_ua', return_value='Firefox/135.0'), \
                mock.patch.object(svc, '_probe_without_browser', side_effect=slow_probe):
            t1 = threading.Thread(target=lambda: results.append(svc._cmd_request_get(req_a)))
            t2 = threading.Thread(target=lambda: results.append(svc._cmd_request_get(req_b)))
            t1.start()
            started.wait(timeout=1)
            t2.start()
            t1.join(timeout=2)
            t2.join(timeout=2)

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.status == STATUS_OK for r in results))


class DiskCookieCacheTests(unittest.TestCase):
    def setUp(self):
        svc.cookie_cache.clear()

    def tearDown(self):
        svc.cookie_cache.clear()

    def test_persists_and_reloads_unexpired_entries_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'cookie_cache.json')
            with mock.patch.dict(os.environ, {'COOKIE_CACHE_FILE': path}):
                svc._cache_cookies(
                    'https://example.com/path',
                    [{'name': 'cf_clearance', 'value': 'abc', 'domain': 'example.com', 'path': '/'}],
                    'Firefox/135.0',
                )
                self.assertTrue(os.path.isfile(path))
                # Inject an expired entry directly on disk
                with open(path, encoding='utf-8') as fh:
                    raw = json.load(fh)
                raw['https://expired.example:443'] = {
                    'cookies': [{'name': 'cf_clearance', 'value': 'old', 'domain': 'expired.example', 'path': '/'}],
                    'user_agent': 'Firefox/135.0',
                    'host': 'expired.example',
                    'expires_at': time.time() - 10,
                }
                with open(path, 'w', encoding='utf-8') as fh:
                    json.dump(raw, fh)

                svc.cookie_cache.clear()
                loaded = svc._load_cookie_cache()
                self.assertEqual(loaded, 1)
                self.assertIn('https://example.com:443', svc.cookie_cache)
                self.assertNotIn('https://expired.example:443', svc.cookie_cache)


class ReadyAndApiTokenTests(unittest.TestCase):
    def test_ready_endpoint_ok_and_saturated_503(self):
        app = _app()
        with mock.patch.object(svc, 'MAX_CONCURRENT_SOLVES', 2), \
                mock.patch.dict(svc._metrics, {'active_solves': 0}):
            res = app.get('/ready')
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json['ready'])
            self.assertIn('warm_pool', res.json)
        with mock.patch.object(svc, 'MAX_CONCURRENT_SOLVES', 1), \
                mock.patch.dict(svc._metrics, {'active_solves': 1}):
            res = app.get('/ready', status=503)
            self.assertFalse(res.json['ready'])

    def test_api_token_opt_in_protects_v1_and_stats_not_health(self):
        app = _app()
        with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': 'secret-123'}):
            self.assertEqual(app.get('/health').status_code, 200)
            self.assertEqual(app.get('/stats?format=json', status=401).status_code, 401)
            self.assertEqual(
                app.post_json('/v1', {'cmd': 'sessions.list'}, status=401).status_code,
                401,
            )
            self.assertEqual(
                app.get('/stats?format=json', headers={'Authorization': 'Bearer bad', 'X-API-Key': 'secret-123'}, status=401).status_code,
                401,
            )
            self.assertEqual(
                app.get('/stats?format=json', headers={'Authorization': 'Bearer secret-123'}).status_code,
                200,
            )
            self.assertEqual(
                app.post_json('/v1', {'cmd': 'sessions.list'}, headers={'X-API-Key': 'secret-123'}).status_code,
                200,
            )
        with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': '   '}):
            self.assertEqual(app.get('/stats?format=json', status=401).status_code, 401)


class SecurityAndBugRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_blocks_ipv6_transition_addresses(self):
        import ipaddress
        for addr in (
            '64:ff9b::169.254.169.254',
            '64:ff9b::127.0.0.1',
            '::ffff:0:127.0.0.1',
            '::127.0.0.1',
            '2001:0000:4136:e378:8000:63bf:3fff:fdd2',
        ):
            self.assertTrue(svc._is_blocked_ip_address(ipaddress.ip_address(addr)), addr)

    def test_ready_fails_when_event_loop_stopped(self):
        dead_loop = types.SimpleNamespace(is_running=lambda: False)
        with mock.patch.object(svc.utils, '_loop', dead_loop):
            status = svc.get_readiness()
        self.assertFalse(status['ready'])

    def test_cookie_cache_loader_rejects_non_finite_and_bool_ttl(self):
        svc.cookie_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'cookie_cache.json')
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(
                    '{"https://nan.example:443": {"cookies": [{"name": "cf_clearance", "value": "x", "domain": "nan.example", "path": "/"}], "expires_at": NaN},'
                    ' "https://bool.example:443": {"cookies": [{"name": "cf_clearance", "value": "x", "domain": "bool.example", "path": "/"}], "expires_at": true}}'
                )
            with mock.patch.dict(os.environ, {'COOKIE_CACHE_FILE': path}):
                self.assertEqual(svc._load_cookie_cache(), 0)
        self.assertEqual(svc.cookie_cache, {})

    async def test_set_cookies_omits_path_when_url_set(self):
        added = []
        ctx = types.SimpleNamespace(add_cookies=mock.AsyncMock(side_effect=lambda c: added.extend(c)))
        page = types.SimpleNamespace(context=ctx)
        tab = engine.EngineTab(engine.EngineBrowser(), page)
        await tab._set_cookies([
            types.SimpleNamespace(name='a', value='1', url='https://example.com/', path='/', domain=None),
            types.SimpleNamespace(name='b', value='2', url=None, path='/sub', domain='example.com'),
        ])
        self.assertNotIn('path', added[0])
        self.assertEqual(added[0]['url'], 'https://example.com/')
        self.assertEqual(added[1]['domain'], 'example.com')
        self.assertEqual(added[1]['path'], '/sub')

    def test_prometheus_plugin_skips_json_string_responses(self):
        from bottle_plugins import prometheus_plugin as pp
        wrapped = pp.prometheus_plugin(lambda: '{"ready": true}')
        with mock.patch.object(pp, 'PROMETHEUS_ENABLED', True):
            self.assertEqual(wrapped(), '{"ready": true}')

    def test_normalize_locale_ignores_posix_c_utf8(self):
        import utils
        self.assertIsNone(utils._normalize_locale('C.UTF-8'))
        self.assertIsNone(utils._normalize_locale('C'))
        self.assertIsNone(utils._normalize_locale('POSIX'))
        self.assertIsNone(utils._normalize_locale(''))
        self.assertIsNone(utils._normalize_locale(None))
        self.assertEqual(utils._normalize_locale('en_US.UTF-8'), 'en-US')
        self.assertEqual(utils._normalize_locale('de_DE@euro'), 'de-DE')

    async def test_same_document_fragment_navigation_returns_no_loader(self):
        from cdp_shim import page as cdp_page
        p = types.SimpleNamespace(
            url='http://127.0.0.1:9999/after-error',
            goto=mock.AsyncMock(),
        )
        tab = engine.EngineTab(engine.EngineBrowser(), p)
        _, loader, err = await tab.send(cdp_page.navigate('http://127.0.0.1:9999/after-error#section'))
        self.assertIsNone(loader)
        self.assertIsNone(err)
        _, loader2, _ = await tab.send(cdp_page.navigate('http://127.0.0.1:9999/other#section'))
        self.assertEqual(loader2, 'loader')


class SpeedAndPoolingUpgradeTests(unittest.IsolatedAsyncioTestCase):
    def test_try_validate_cached_url_fast_paths(self):
        with mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            self.assertIs(svc._try_validate_cached_url('http://127.0.0.1/'), False)
            self.assertIs(svc._try_validate_cached_url('http://93.184.216.34/'), True)
            self.assertIs(svc._try_validate_cached_url('file:///etc/passwd'), False)
            with svc._DNS_CACHE_LOCK:
                svc._DNS_CACHE.pop('uncached-fast-test.example', None)
                svc._DNS_CACHE['cached-ok.example'] = (time.monotonic() + 30, True)
                svc._DNS_CACHE['cached-bad.example'] = (time.monotonic() + 30, False)
            try:
                self.assertIsNone(svc._try_validate_cached_url('https://uncached-fast-test.example/'))
                self.assertIs(svc._try_validate_cached_url('https://cached-ok.example/'), True)
                self.assertIs(svc._try_validate_cached_url('https://cached-bad.example/'), False)
            finally:
                with svc._DNS_CACHE_LOCK:
                    svc._DNS_CACHE.pop('cached-ok.example', None)
                    svc._DNS_CACHE.pop('cached-bad.example', None)

    def test_curl_cffi_probe_enforces_body_size_cap(self):
        closed = []

        class _BigResp:
            status_code = 200
            headers = {'content-type': 'text/html'}
            url = 'https://example.com/'
            encoding = 'utf-8'

            def iter_content(self, chunk_size=65536):
                yield b'a' * 1024

            def close(self):
                closed.append(True)

        class _FakeSession:
            def __init__(self, trust_env=False):
                self.cookies = types.SimpleNamespace(clear=lambda: None)

            def get(self, url, **kwargs):
                return _BigResp()

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.object(svc, 'MAX_RESPONSE_CACHE_BODY_BYTES', 128), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}):
            with self.assertRaisesRegex(Exception, 'size cap'):
                svc._probe_fetch_curl_cffi('https://example.com/', {}, 2)
        self.assertTrue(closed)

    async def test_standby_seed_avoids_second_browser_launch(self):
        standby = warm_browser.Standby()
        browser = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock())
        tab = types.SimpleNamespace(
            evaluate=mock.AsyncMock(return_value=1),
            send=mock.AsyncMock(),
            close=mock.AsyncMock(),
        )
        standby.seed(browser, tab)
        with mock.patch.object(warm_browser.utils, 'get_browser', mock.AsyncMock()) as launch:
            await standby.start()
            self.assertIsNotNone(standby.ready_event)
            self.assertTrue(standby.ready_event.is_set())
            got_b, got_t = await standby.take()
            await standby.stop()
        launch.assert_not_awaited()
        self.assertIs(got_b, browser)
        self.assertIs(got_t, tab)

    def test_warm_pool_supports_global_proxy_and_keyed_custom_proxy(self):
        proxy = {'url': 'http://proxy.example:8080'}
        other = {'url': 'http://other.example:8080'}
        fake_tab = types.SimpleNamespace(
            evaluate=mock.AsyncMock(return_value=1),
            send=mock.AsyncMock(),
            close=mock.AsyncMock())
        fake_browser = types.SimpleNamespace(
            stopped=False,
            close=mock.AsyncMock(),
            create_context=mock.AsyncMock(return_value=fake_tab))

        async def exercise():
            with mock.patch.object(warm_browser, '_pool', None), \
                    mock.patch.object(warm_browser, '_global_proxy', proxy), \
                    mock.patch.object(warm_browser._standby, 'worker', object()), \
                    mock.patch.object(warm_browser._standby, 'take', mock.Mock(return_value='POOL')) as take, \
                    mock.patch.object(warm_browser.utils, 'get_browser',
                                      mock.AsyncMock(return_value=(fake_browser, fake_tab))) as direct:
                try:
                    self.assertEqual(warm_browser.acquire(proxy), 'POOL')
                    browser, tab = await warm_browser.acquire(other)
                    self.assertIs(browser, fake_browser)
                    self.assertIs(tab, fake_tab)
                    direct.assert_awaited_once_with(other)
                    self.assertTrue(await warm_browser.release(browser, tab))
                    for _ in range(10):
                        await asyncio.sleep(0)
                finally:
                    await warm_browser._stop_proxy_standbys()
                take.assert_called_once()

        asyncio.run(exercise())

    async def test_evil_logic_single_eval_fast_path_skips_get_content(self):
        snap = json.dumps({
            'title': 'Clean Page',
            'denied': False,
            'chalSel': None,
            'url': 'https://example.com/ok',
            'ua': 'Firefox/159.0',
            'html': '<!DOCTYPE html><html><body>ok</body></html>',
        })
        tab = types.SimpleNamespace(
            _document_status=200,
            evaluate=mock.AsyncMock(return_value=snap),
            get_content=mock.AsyncMock(side_effect=AssertionError('get_content should be skipped')),
            get_cookies=mock.AsyncMock(return_value=[]),
            query_selector=mock.AsyncMock(side_effect=AssertionError('query_selector should be skipped')),
        )
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/ok', 'maxTimeout': 10000})
        with mock.patch.object(svc, '_guard_browser_requests', mock.AsyncMock()), \
                mock.patch.object(svc, '_navigate', mock.AsyncMock()), \
                mock.patch.object(svc.lifecycle, 'mark'):
            out = await svc._evil_logic_async(req, types.SimpleNamespace(), tab, 'GET')
        self.assertEqual(out.message, 'Challenge not detected!')
        self.assertEqual(out.result.response, '<!DOCTYPE html><html><body>ok</body></html>')
        self.assertEqual(out.result.userAgent, 'Firefox/159.0')
        tab.evaluate.assert_awaited_once()

    def test_stats_html_includes_warm_pool_row(self):
        app = _app()
        res = app.get('/stats')
        self.assertEqual(res.status_code, 200)
        self.assertIn('Warm pool', res.text)

    async def test_standby_take_checks_health_before_starting_prepare(self):
        order = []
        standby = warm_browser.Standby()
        browser = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock())

        async def eval_fn(expr):
            order.append('eval')
            return 1

        tab = types.SimpleNamespace(
            evaluate=eval_fn,
            send=mock.AsyncMock(),
            close=mock.AsyncMock(),
        )
        standby.browser = browser
        standby.ready = (browser, tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()

        def start_prep(_b):
            order.append('prepare')

        with mock.patch.object(standby, '_start_prepare', side_effect=start_prep), \
                mock.patch.object(warm_browser.lifecycle, 'mark'):
            await standby.take()

        self.assertEqual(order, ['eval', 'prepare'])

    async def test_standby_finish_release_awaits_in_flight_prepare(self):
        standby = warm_browser.Standby()
        browser = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock())
        old_tab = types.SimpleNamespace(close=mock.AsyncMock())
        prep_tab = types.SimpleNamespace(close=mock.AsyncMock())
        standby.browser = browser
        standby.worker = object()
        standby.busy = True
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()

        async def slow_prepare():
            await asyncio.sleep(0.02)
            standby.prepared = prep_tab

        standby._prepare_task = asyncio.create_task(slow_prepare())
        with mock.patch.object(warm_browser, '_close_tab_bg'):
            await standby._finish_release(browser, old_tab, poisoned=False)

        browser.create_context.assert_not_awaited()
        self.assertEqual(standby.ready, (browser, prep_tab))
        self.assertFalse(standby.busy)

    def test_captcha_adapters_honor_custom_api_url(self):
        from captcha_solvers.twocaptcha import TwoCaptchaAdapter
        from captcha_solvers.capsolver import CapSolverAdapter
        with mock.patch.dict(os.environ, {'CAPTCHA_API_URL': 'http://127.0.0.1:9000/'}):
            self.assertEqual(TwoCaptchaAdapter().base_url, 'http://127.0.0.1:9000')
            self.assertEqual(CapSolverAdapter().base_url, 'http://127.0.0.1:9000')
        with mock.patch.dict(os.environ, {'CAPTCHA_API_URL': 'ftp://bad.example'}):
            self.assertEqual(TwoCaptchaAdapter().base_url, 'https://2captcha.com')
            self.assertEqual(CapSolverAdapter().base_url, 'https://api.capsolver.com')

    def test_session_is_alive_fast_path_for_recent_playwright_page(self):
        import sessions
        from datetime import datetime
        browser = types.SimpleNamespace(stopped=False)
        page = types.SimpleNamespace(is_closed=lambda: False)
        tab = types.SimpleNamespace(_page=page, evaluate=mock.AsyncMock(side_effect=AssertionError('should skip eval')))
        s = sessions.Session('s1', browser, tab, datetime.now(), last_used_at=time.monotonic())
        self.assertTrue(sessions.SessionsStorage._is_alive(s))
        page_closed = types.SimpleNamespace(is_closed=lambda: True)
        tab_closed = types.SimpleNamespace(_page=page_closed, evaluate=mock.AsyncMock())
        s_closed = sessions.Session('s2', browser, tab_closed, datetime.now(), last_used_at=time.monotonic())
        self.assertFalse(sessions.SessionsStorage._is_alive(s_closed))

    async def test_standby_prepare_waits_for_release_or_delay(self):
        standby = warm_browser.Standby()
        prep_tab = types.SimpleNamespace(close=mock.AsyncMock())
        browser = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock(return_value=prep_tab))
        old_tab = types.SimpleNamespace(evaluate=mock.AsyncMock(return_value=1), send=mock.AsyncMock(), close=mock.AsyncMock())
        standby.browser = browser
        standby.ready = (browser, old_tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        with mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 5.0), \
                mock.patch.object(warm_browser, '_close_tab_bg'), \
                mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            await asyncio.sleep(0.02)
            browser.create_context.assert_not_awaited()
            await standby._finish_release(b, t, poisoned=False)
            self.assertEqual(standby.ready, (browser, prep_tab))
            browser.create_context.assert_awaited_once()

    async def test_standby_pool_take_wakes_on_first_ready_slot(self):
        pool = warm_browser.StandbyPool(2)
        b0 = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock())
        b1 = types.SimpleNamespace(stopped=False, create_context=mock.AsyncMock())
        t1 = types.SimpleNamespace(evaluate=mock.AsyncMock(return_value=1), send=mock.AsyncMock(), close=mock.AsyncMock())
        for slot in pool.slots:
            slot.busy = True
            slot.ready = None
            slot.worker = object()
            slot.ready_event = asyncio.Event()
        pool.slots[0].browser = b0
        pool.slots[1].browser = b1

        async def free_slot_1():
            await asyncio.sleep(0.02)
            pool.slots[1].busy = False
            pool.slots[1].ready = (b1, t1)
            pool.slots[1].ready_event.set()

        releaser = asyncio.create_task(free_slot_1())
        with mock.patch.object(warm_browser.lifecycle, 'mark'):
            got_b, got_t = await pool.take()
        await releaser
        self.assertIs(got_b, b1)
        self.assertIs(got_t, t1)

    def test_skip_host_gpu_probe_env_override(self):
        import utils
        with mock.patch.dict(os.environ, {'CAMOUCAT_GPU_PROBE': 'true'}):
            self.assertFalse(utils._skip_host_gpu_probe_allowed())
        with mock.patch.object(utils.sys, 'platform', 'win32'):
            self.assertFalse(utils._skip_host_gpu_probe_allowed())

    def test_log_redact_ipv6_json_and_string_headers(self):
        import log_redact
        self.assertEqual(
            log_redact.redact_url('http://user:pass@[::1]:8080/path?token=secret#frag'),
            'http://***@[::1]:8080/path?token=***',
        )
        redacted_hdrs = log_redact.redact_headers([
            'set-cookie: sid=secret123; HttpOnly',
            'authorization: Bearer topsecret',
            'content-type: text/html',
        ])
        self.assertEqual(redacted_hdrs, [
            'set-cookie: ***',
            'authorization: ***',
            'content-type: text/html',
        ])
        text = log_redact.redact_text('{"clientKey": "abc123", "token": "xyz789"}')
        self.assertNotIn('abc123', text)
        self.assertNotIn('xyz789', text)

    def test_prometheus_plugin_classifies_cache_and_no_browser_results(self):
        from bottle_plugins import prometheus_plugin as pp
        from unittest.mock import patch
        for msg, expected in (
            ('Challenge not detected! (cached response)', 'cache_hit'),
            ('Challenge not detected! (no browser needed)', 'no_browser'),
        ):
            payload = {
                'status': 'ok',
                'message': msg,
                'startTimestamp': 1000,
                'endTimestamp': 1050,
                'solution': {'url': 'https://example.com/'},
            }
            with patch.object(pp, 'PROMETHEUS_ENABLED', True), \
                    patch.object(pp, 'REQUEST_COUNTER') as counter, \
                    patch.object(pp, 'REQUEST_DURATION'):
                pp.prometheus_plugin(lambda p=payload: p)()
            counter.labels.assert_called_once_with(domain='example.com', result=expected)

    async def test_turnstile_cache_skipped_for_non_anonymous_requests(self):
        tab = types.SimpleNamespace(
            evaluate=mock.AsyncMock(return_value='sitekey-123'),
        )
        solver = types.SimpleNamespace(solve_turnstile=mock.AsyncMock(return_value='fresh-tok'))
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/', 'proxy': {'url': 'http://p:8080'}})
        with mock.patch.object(svc, '_get_captcha_solver', return_value=solver), \
                mock.patch.object(svc, '_turnstile_cache_get', return_value='cached-tok') as tget, \
                mock.patch.object(svc, '_turnstile_cache_put') as tput, \
                mock.patch.object(svc, '_submit_turnstile_owner_form_async', mock.AsyncMock(return_value='proceeded')):
            tok = await svc._resolve_turnstile_captcha_async(req, types.SimpleNamespace(), tab)
        self.assertEqual(tok, 'fresh-tok')
        tget.assert_not_called()
        tput.assert_not_called()

    async def test_set_cookies_preserves_explicit_domain_and_path(self):
        added = []
        ctx = types.SimpleNamespace(add_cookies=mock.AsyncMock(side_effect=lambda c: added.extend(c)))
        tab = engine.EngineTab(engine.EngineBrowser(), types.SimpleNamespace(context=ctx))
        await tab._set_cookies([
            types.SimpleNamespace(name='sub', value='v', url='https://app.example.com/', domain='.example.com', path='/api'),
        ])
        self.assertEqual(added, [{'name': 'sub', 'value': 'v', 'domain': '.example.com', 'path': '/api'}])

    async def test_engine_browser_start_closes_on_create_context_failure(self):
        browser = engine.EngineBrowser()
        fake_b = types.SimpleNamespace(close=mock.AsyncMock())
        fake_cm = types.SimpleNamespace(
            __aenter__=mock.AsyncMock(return_value=fake_b),
            __aexit__=mock.AsyncMock(),
        )
        with mock.patch.object(engine, 'AsyncCamoucat', return_value=fake_cm), \
                mock.patch.object(browser, 'create_context', mock.AsyncMock(side_effect=RuntimeError('boom'))):
            with self.assertRaisesRegex(RuntimeError, 'boom'):
                await browser.start()
        fake_b.close.assert_awaited_once()
        fake_cm.__aexit__.assert_awaited_once()

    def test_v1_request_ignores_dunder_keys(self):
        req = V1RequestBase({'cmd': 'sessions.list', '__error_500__': True})
        self.assertEqual(req.cmd, 'sessions.list')
        self.assertNotIn('__error_500__', req.__dict__)

    def test_log_redact_prefixed_keys_and_multi_cookie_header(self):
        import log_redact
        s = log_redact.redact_text('proxy_password=p1 access_token=t2 Cookie: a=1; sessionid=SECRET')
        for secret in ('p1', 't2', 'SECRET'):
            self.assertNotIn(secret, s)

    def test_cookies_for_host_respects_host_only_domain(self):
        cookies = [
            {'name': 'cf_clearance', 'value': 'hostonly', 'domain': 'example.com', 'path': '/'},
            {'name': 'cf_clearance', 'value': 'wildcard', 'domain': '.example.com', 'path': '/'},
        ]
        sub = svc._cookies_for_host(cookies, 'app.example.com')
        self.assertEqual([c['value'] for c in sub], ['wildcard'])

    async def test_install_route_failure_allows_retry(self):
        p = types.SimpleNamespace(route=mock.AsyncMock(side_effect=[RuntimeError('fail'), None]))
        tab = engine.EngineTab(engine.EngineBrowser(), p)
        with self.assertRaisesRegex(RuntimeError, 'fail'):
            await tab._install_route()
        self.assertFalse(tab._route_installed)
        await tab._install_route()
        self.assertTrue(tab._route_installed)

    def test_pinned_fingerprint_is_cached_in_memory(self):
        import utils
        with tempfile.TemporaryDirectory() as tmp:
            fp_path = os.path.join(tmp, 'fp.json')
            with open(fp_path, 'w', encoding='utf-8') as fh:
                json.dump({'ua': 'Test'}, fh)
            with mock.patch.dict(os.environ, {'FINGERPRINT_FILE': fp_path}), \
                    mock.patch.object(utils, '_PINNED_FP_CACHE', {}):
                first = utils._pinned_fingerprint()
                os.unlink(fp_path)
                second = utils._pinned_fingerprint()
                self.assertEqual(first, second)

    def test_probe_replays_cached_clearance_and_evicts_on_challenge(self):
        svc.cookie_cache.clear()
        svc._cache_cookies(
            'https://example.com/',
            [{'name': 'cf_clearance', 'value': 'tok123', 'domain': 'example.com', 'path': '/'}],
            'Firefox/159.0',
        )
        seen_headers = []

        class _FakeResp:
            def __init__(self, status, text):
                self.status_code = status
                self.text = text
                self.headers = {'content-type': 'text/html'}
                self.url = 'https://example.com/'

        responses = [
            _FakeResp(200, '<html>cleared</html>'),
            _FakeResp(403, '<title>Just a moment...</title>'),
        ]

        class _FakeSession:
            def __init__(self, trust_env=False):
                self.cookies = types.SimpleNamespace(clear=lambda: None)

            def get(self, url, **kwargs):
                seen_headers.append(dict(kwargs.get('headers') or {}))
                return responses.pop(0)

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/', 'maxTimeout': 5000})
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='Firefox/159.0'), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}):
            ok = svc._probe_without_browser(req)
            self.assertIsNotNone(ok)
            self.assertEqual(ok.message, 'Challenge not detected! (cached clearance probe)')
            self.assertEqual(seen_headers[0]['Cookie'], 'cf_clearance=tok123')
            fail = svc._probe_without_browser(req)
            self.assertIsNone(fail)
            self.assertFalse(svc._has_cached_cookies('https://example.com/'))

    def test_probe_strips_cookie_header_on_cross_origin_redirect(self):
        seen = []

        class _FakeResp:
            def __init__(self, status, headers, url):
                self.status_code = status
                self.headers = headers
                self.url = url
                self.text = '<html>ok</html>'

        class _FakeSession:
            def __init__(self, trust_env=False):
                self.cookies = types.SimpleNamespace(clear=lambda: None)

            def get(self, url, **kwargs):
                seen.append((url, dict(kwargs.get('headers') or {})))
                if len(seen) == 1:
                    return _FakeResp(302, {'Location': 'https://other.example/dest'}, url)
                return _FakeResp(200, {'content-type': 'text/html'}, url)

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.object(svc, '_validate_request_url'), \
                mock.patch.object(svc, '_resolve_probe_pin', return_value=None), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}):
            svc._probe_fetch_curl_cffi('https://example.com/start', {'Cookie': 'cf_clearance=secret'}, 2)
        self.assertIn('Cookie', seen[0][1])
        self.assertNotIn('Cookie', seen[1][1])


if __name__ == '__main__':
    unittest.main()

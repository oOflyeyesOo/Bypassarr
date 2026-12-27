import asyncio
import os
import unittest
from unittest import mock

from captcha_solvers.twocaptcha import TwoCaptchaAdapter


class CaptchaApiUrlTests(unittest.TestCase):
    def test_default_base_url(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CAPTCHA_API_URL', None)
            adapter = TwoCaptchaAdapter()
        self.assertEqual(adapter.base_url, 'https://2captcha.com')

    def test_custom_base_url_used_for_submit_and_poll(self):
        calls = []

        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            async def json(self):
                return self._payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def __init__(self, timeout=None):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def post(self, url, params=None):
                calls.append(('POST', url, params))
                return FakeResponse({'status': 1, 'request': 'CAP123'})

            def get(self, url, params=None):
                calls.append(('GET', url, params))
                return FakeResponse({'status': 1, 'request': 'TOKEN_ABC'})

        with mock.patch.dict(os.environ, {'CAPTCHA_API_URL': 'https://solver.example/api/', 'CAPTCHA_API_KEY': 'k'}, clear=False):
            adapter = TwoCaptchaAdapter()
            with mock.patch('aiohttp.ClientSession', FakeSession):
                token = asyncio.run(adapter.solve_turnstile('sitekey', 'https://example.com'))

        self.assertEqual(adapter.base_url, 'https://solver.example/api')
        self.assertEqual(token, 'TOKEN_ABC')
        self.assertEqual(calls[0][0], 'POST')
        self.assertEqual(calls[0][1], 'https://solver.example/api/in.php')
        self.assertEqual(calls[1][0], 'GET')
        self.assertEqual(calls[1][1], 'https://solver.example/api/res.php')

    def test_blank_base_url_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {'CAPTCHA_API_URL': '   '}, clear=False):
            adapter = TwoCaptchaAdapter()
        self.assertEqual(adapter.base_url, 'https://2captcha.com')

    def test_error_responses_are_redacted(self):
        from captcha_solvers.capsolver import CapSolverAdapter

        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            async def json(self):
                return self._payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def __init__(self, payload):
                self._payload = payload

            def __call__(self, timeout=None):
                return self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def post(self, url, **kwargs):
                return FakeResponse(self._payload)

        with mock.patch.dict(os.environ, {'CAPTCHA_API_KEY': 'secret123'}, clear=False):
            two = TwoCaptchaAdapter()
            with mock.patch('aiohttp.ClientSession', FakeSession({'status': 0, 'request': 'bad api_key=secret123'})), \
                    self.assertLogs(level='ERROR') as cm:
                self.assertIsNone(asyncio.run(two.solve_turnstile('sk', 'https://example.com')))
            self.assertNotIn('secret123', '\n'.join(cm.output))

            cap = CapSolverAdapter()
            with mock.patch('aiohttp.ClientSession', FakeSession({'errorId': 1, 'errorDescription': 'invalid clientKey=secret123'})), \
                    self.assertLogs(level='ERROR') as cm2:
                self.assertIsNone(asyncio.run(cap.solve_turnstile('sk', 'https://example.com')))
            self.assertNotIn('secret123', '\n'.join(cm2.output))


if __name__ == '__main__':
    unittest.main()

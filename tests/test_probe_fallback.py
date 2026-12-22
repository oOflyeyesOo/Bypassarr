"""Item 3b: debug log when curl_cffi is unavailable, then fall back to urllib."""

import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase


class ProbeFallbackTest(unittest.TestCase):
    def test_curl_cffi_import_failure_logs_debug_and_uses_urllib(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/'})
        fake = (200, '<html>ok</html>', {'content-type': 'text/html'}, 'https://example.com/', [])
        with mock.patch.object(svc.utils, 'get_user_agent', return_value='UA/1.0'):
            with mock.patch.dict('sys.modules', {'curl_cffi': None}):
                with mock.patch.object(svc, '_probe_fetch_urllib', return_value=fake) as urllib_mock:
                    with mock.patch.object(svc, '_probe_fetch_curl_cffi') as curl_mock:
                        with self.assertLogs('root', level='DEBUG') as logs:
                            res = svc._probe_without_browser(req)
        urllib_mock.assert_called_once()
        curl_mock.assert_not_called()
        self.assertIsNotNone(res)
        self.assertTrue(
            any('curl_cffi not available' in m and 'no url' not in m.lower()
                for m in logs.output),
            logs.output,
        )


if __name__ == '__main__':
    unittest.main()

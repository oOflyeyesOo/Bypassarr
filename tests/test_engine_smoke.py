import os
import unittest

from webtest import TestApp

import flaresolverr
from dtos import STATUS_OK

BROWSER_TESTS = os.environ.get('RUN_BROWSER_TESTS') == '1'


@unittest.skipUnless(BROWSER_TESTS, 'set RUN_BROWSER_TESTS=1 to run browser smoke tests')
class EngineSmokeTests(unittest.TestCase):
    def test_v1_get_public_page(self):
        app = TestApp(flaresolverr.app)
        res = app.post_json('/v1', {'cmd': 'request.get', 'url': 'https://example.com/'})
        self.assertEqual(res.status_code, 200)
        body = res.json
        self.assertEqual(body['status'], STATUS_OK)
        self.assertIn('Example Domain', body['solution']['response'])
        self.assertGreater(len(body['solution']['userAgent']), 0)

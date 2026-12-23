import unittest

import flaresolverr_service as service
import utils


class ProxyCredentialTests(unittest.TestCase):
    def test_incomplete_credentials_rejected(self):
        for fields in ({'username': 'u'}, {'password': 'p'},
                       {'username': ['x'], 'password': 'p'}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, 'invalid_proxy'):
                service._validate_proxy(dict(url='https://example.com:3128', **fields))


class PlaywrightProxyMappingTests(unittest.TestCase):
    def test_credentials_map_to_playwright_dict(self):
        proxy = {'url': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'}
        self.assertEqual(utils._playwright_proxy(proxy), {
            'server': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'})

    def test_no_credentials_omits_username_and_password(self):
        self.assertEqual(utils._playwright_proxy({'url': 'socks5://proxy.example.com:1080'}),
                         {'server': 'socks5://proxy.example.com:1080'})

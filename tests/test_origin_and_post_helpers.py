import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase


class OriginOfTests(unittest.TestCase):
    def test_scheme_and_path_stripped_to_origin(self):
        self.assertEqual(svc._origin_of('https://example.com/some/path?q=1#frag'), 'https://example.com')

    def test_default_ports_preserved_as_given(self):
        # _origin_of returns scheme://netloc as parsed (no default-port normalization).
        self.assertEqual(svc._origin_of('https://example.com:443/path'), 'https://example.com:443')
        self.assertEqual(svc._origin_of('http://example.com:80/path'), 'http://example.com:80')

    def test_explicit_non_default_port_preserved(self):
        self.assertEqual(svc._origin_of('http://example.com:8080/a'), 'http://example.com:8080')

    def test_scheme_is_preserved(self):
        self.assertEqual(svc._origin_of('ftp://files.example.com/x'), 'ftp://files.example.com')

    def test_empty_or_missing_url(self):
        self.assertEqual(svc._origin_of(''), '')
        self.assertEqual(svc._origin_of(None), '')

    def test_no_scheme_returns_input(self):
        self.assertEqual(svc._origin_of('not-a-url'), 'not-a-url')


class PostHelpersTests(unittest.TestCase):
    def test_build_post_form_html_escapes_action_url(self):
        req = V1RequestBase({
            'url': 'https://example.com/login?a=1&b=2" onmouseover="x',
            'postData': 'user=bob',
        })
        html = svc._build_post_form_html(req)
        self.assertIn('action="https://example.com/login?a=1&amp;b=2&quot; onmouseover=&quot;x"', html)
        self.assertNotIn('onmouseover="x"', html)

    def test_build_post_form_html_round_trips_special_chars(self):
        # Values are percent-encoded in postData; helper unquotes then HTML/URL escapes.
        req = V1RequestBase({
            'url': 'https://example.com/submit?next=/a#b',
            'postData': 'name=Bob+Smith&note=a%26b%3Dc%22d&empty=&submit=ignored',
        })
        html = svc._build_post_form_html(req)
        # submit field is skipped
        self.assertNotIn('name="submit"', html)
        # name/value are escaped for attribute context
        self.assertIn('name="name"', html)
        # unquote() leaves '+' as '+', then quote() percent-encodes it.
        self.assertIn('value="Bob%2BSmith"', html)
        self.assertIn('name="note"', html)
        # Current behavior: unquote -> manual " replacement -> quote() -> escape().
        # The manual &quot; is then percent-encoded by quote(), yielding %26quot%3B.
        self.assertIn('value="a%26b%3Dc%26quot%3Bd"', html)
        self.assertIn('name="empty"', html)
        self.assertIn('value=""', html)

    def test_post_data_url_round_trip(self):
        req = V1RequestBase({
            'url': 'https://example.com/submit?next=/a#b',
            'postData': 'token=abc%23100%25&x=1',
        })
        data_url = svc._post_data_url(req)
        self.assertTrue(data_url.startswith('data:text/html;charset=utf-8,'))

        from urllib.parse import unquote
        decoded_html = unquote(data_url[len('data:text/html;charset=utf-8,'):])
        # Round trip: decoded HTML should contain the escaped action and encoded field value.
        self.assertIn('action="https://example.com/submit?next=/a#b"', decoded_html)
        self.assertIn('name="token"', decoded_html)
        self.assertIn('value="abc%23100%25"', decoded_html)
        self.assertIn("document.getElementById('hackForm').submit();", decoded_html)

    def test_post_data_url_encodes_raw_hash_and_percent(self):
        req = V1RequestBase({
            'url': 'https://example.com/path#frag',
            'postData': 'q=100%25',
        })
        data_url = svc._post_data_url(req)
        payload = data_url[len('data:text/html;charset=utf-8,'):]
        # No raw fragment delimiter or raw percent-decoding hazard in the data URL payload.
        self.assertNotIn('#', payload)
        from urllib.parse import quote
        html = svc._build_post_form_html(req)
        self.assertEqual(data_url, 'data:text/html;charset=utf-8,' + quote(html, safe=''))


if __name__ == '__main__':
    unittest.main()

import unittest
from unittest import mock

import log_redact as lr


class RedactJsonTest(unittest.TestCase):
    def test_redacts_common_secret_keys_preserving_shape(self):
        text = '{"token":"abc","api_key":"k","password":"p","authorization":"Bearer x","secret":"s","clientKey":"ck"}'
        out = lr.redact_json(text)
        self.assertNotIn('"abc"', out)
        self.assertNotIn('"k"', out)
        self.assertNotIn('"p"', out)
        self.assertNotIn('Bearer x', out)
        self.assertNotIn('"s"', out)
        self.assertNotIn('"ck"', out)
        self.assertIn('"token":"***"', out)
        self.assertIn('"api_key":"***"', out)
        self.assertIn('"password":"***"', out)
        self.assertIn('"authorization":"***"', out)
        self.assertIn('"secret":"***"', out)
        self.assertIn('"clientKey":"***"', out)

    def test_handles_spaces_escaped_quotes_and_case(self):
        text = '{ "Access_Token" : "abc\\"def" , "CLIENT_SECRET": "x", "refresh_token":"r" }'
        out = lr.redact_json(text)
        self.assertNotIn('abc', out)
        self.assertNotIn('def', out)
        self.assertNotIn('"x"', out)
        self.assertNotIn('"r"', out)
        self.assertIn('"Access_Token" : "***"', out)
        self.assertIn('"CLIENT_SECRET": "***"', out)
        self.assertIn('"refresh_token":"***"', out)

    def test_redacts_cookie_and_set_cookie_keys(self):
        text = 'prefix {"cookie":"sid=secret","set-cookie":"a=b; Path=/"} suffix'
        out = lr.redact_json(text)
        self.assertNotIn('sid=secret', out)
        self.assertNotIn('a=b; Path=/', out)
        self.assertIn('"cookie":"***"', out)
        self.assertIn('"set-cookie":"***"', out)
        self.assertTrue(out.startswith('prefix '))
        self.assertTrue(out.endswith(' suffix'))

    def test_substring_key_matches(self):
        text = '{"myClientKey":"v1","x_apiKey":"v2"}'
        out = lr.redact_json(text)
        self.assertNotIn('v1', out)
        self.assertNotIn('v2', out)

    def test_non_string_passthrough(self):
        self.assertIsNone(lr.redact_json(None))
        self.assertEqual(lr.redact_json(''), '')


class RedactTextExtraTest(unittest.TestCase):
    def test_clientkey_redacted_in_non_json_text(self):
        cases = [
            'clientKey=abc123',
            'clientKey: abc123',
            'clientKey="abc123"',
            'client_key=abc123',
        ]
        for text in cases:
            out = lr.redact_text(text)
            self.assertNotIn('abc123', out, text)

    def test_cookie_and_set_cookie_header_lines_redacted(self):
        text = "Cookie: sid=SECRET; other=x\nSet-Cookie: sid=SECRET; Path=/; HttpOnly\nX-Ok: 1"
        out = lr.redact_text(text)
        self.assertNotIn('SECRET', out)
        self.assertIn('X-Ok: 1', out)
        self.assertRegex(out, r'(?im)^Cookie:\s+\*{3}')
        self.assertRegex(out, r'(?im)^Set-Cookie:\s+\*{3}')


class RedactUrlIpv6Test(unittest.TestCase):
    def test_ipv6_brackets_preserved_with_query_and_port(self):
        out = lr.redact_url('http://[2001:db8::1]:8080/path?token=SECRET#frag')
        self.assertEqual(out, 'http://[2001:db8::1]:8080/path?token=***')
        self.assertNotIn('SECRET', out)

    def test_ipv6_brackets_preserved_with_credentials(self):
        out = lr.redact_url('http://user:pass@[::1]:8080/x?token=SECRET#frag')
        self.assertEqual(out, 'http://***@[::1]:8080/x?token=***')
        self.assertNotIn('user', out)
        self.assertNotIn('pass', out)
        self.assertNotIn('SECRET', out)

    def test_ipv6_without_port_or_credentials(self):
        out = lr.redact_url('https://[2001:db8::2]/ok?api_key=SECRET')
        self.assertEqual(out, 'https://[2001:db8::2]/ok?api_key=***')

    def test_ipv6_with_credentials_no_port(self):
        out = lr.redact_url('http://u:p@[2001:db8::3]/p')
        self.assertEqual(out, 'http://***@[2001:db8::3]/p')


if __name__ == '__main__':
    unittest.main()

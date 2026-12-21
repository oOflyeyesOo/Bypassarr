"""Unit tests for src/log_redact.py - the log redaction helpers.

Pure and offline: no browser, no network, no state.
"""

import unittest

import log_redact as lr


class SessionRedactionTest(unittest.TestCase):
    def test_session_id_hidden_in_both_log_directions(self):
        data = {'session': 'private-id', 'session_ttl_minutes': 3}
        for sanitize in (lr.sanitize_request, lr.sanitize_response):
            self.assertEqual(sanitize(data), {'session': '***', 'session_ttl_minutes': 3})
            self.assertEqual(data['session'], 'private-id')


class RedactUrlTest(unittest.TestCase):
    def test_query_values_masked_names_kept(self):
        self.assertEqual(
            lr.redact_url('https://example.com/search?q=SECRET&page=2'),
            'https://example.com/search?q=***&page=***',
        )

    def test_userinfo_masked(self):
        self.assertEqual(
            lr.redact_url('http://user:SECRET@proxy.local:8080/path'),
            'http://***@proxy.local:8080/path',
        )

    def test_fragment_dropped(self):
        self.assertEqual(
            lr.redact_url('https://example.com/a#SECRET'), 'https://example.com/a')

    def test_path_and_host_kept(self):
        self.assertEqual(
            lr.redact_url('https://example.com/login'), 'https://example.com/login')

    def test_bare_token_segment_masked(self):
        out = lr.redact_url('https://example.com/verify?SECRET_TOKEN')
        self.assertNotIn('SECRET_TOKEN', out)

    def test_relative_url(self):
        self.assertEqual(lr.redact_url('/a?k=v'), '/a?k=***')

    def test_non_string_passthrough(self):
        self.assertIsNone(lr.redact_url(None))
        self.assertEqual(lr.redact_url(''), '')

    def test_invalid_port_does_not_raise(self):
        out = lr.redact_url('http://example.com:notaport/x?k=SECRET')
        self.assertNotIn('SECRET', out)
        self.assertIn('example.com', out)


class RedactPostDataTest(unittest.TestCase):
    def test_form_values_masked(self):
        self.assertEqual(
            lr.redact_post_data('user=bob&pass=SECRET'), 'user=***&pass=***')

    def test_leading_question_mark(self):
        self.assertEqual(lr.redact_post_data('?user=bob'), 'user=***')

    def test_json_body_fully_masked(self):
        out = lr.redact_post_data('{"password":"SECRET"}')
        self.assertEqual(out, lr.REDACTED)
        self.assertNotIn('SECRET', out)

    def test_opaque_base64_fully_masked(self):
        self.assertNotIn('SECRET', lr.redact_post_data('U0VDUkVUX1ZBTFVF'))
        # trailing padding: the segment itself is the secret
        self.assertEqual(lr.redact_post_data('U0VDUkV0='), lr.REDACTED)

    def test_none_and_empty(self):
        self.assertIsNone(lr.redact_post_data(None))
        self.assertEqual(lr.redact_post_data(''), '')


class RedactCookiesTest(unittest.TestCase):
    def test_values_masked_structure_kept(self):
        out = lr.redact_cookies([
            {'name': 'sid', 'value': 'SECRET', 'domain': '.example.com', 'path': '/'}
        ])
        self.assertEqual(out[0]['name'], 'sid')
        self.assertEqual(out[0]['domain'], '.example.com')
        self.assertEqual(out[0]['value'], lr.REDACTED)

    def test_plain_cookie_string_masked(self):
        self.assertEqual(lr.redact_cookies('sid=SECRET'), lr.REDACTED)

    def test_original_not_mutated(self):
        original = [{'name': 'sid', 'value': 'SECRET'}]
        lr.redact_cookies(original)
        self.assertEqual(original[0]['value'], 'SECRET')


class RedactProxyTest(unittest.TestCase):
    def test_proxy_dict(self):
        out = lr.redact_proxy({
            'url': 'http://user:SECRET@p.local:8080',
            'username': 'alice',
            'password': 'SECRET2',
        })
        blob = str(out)
        self.assertNotIn('SECRET', blob)
        self.assertEqual(out['username'], lr.REDACTED)
        self.assertEqual(out['password'], lr.REDACTED)
        self.assertEqual(out['url'], 'http://***@p.local:8080')

    def test_proxy_string(self):
        self.assertEqual(
            lr.redact_proxy_url('socks5://u:SECRET@p.local:1080'),
            'socks5://***@p.local:1080',
        )

    def test_none_passthrough(self):
        self.assertIsNone(lr.redact_proxy(None))


class RedactHeadersTest(unittest.TestCase):
    def test_authorization_masked_others_kept(self):
        out = lr.redact_headers([
            {'name': 'Authorization', 'value': 'Bearer SECRET'},
            {'name': 'Accept', 'value': '*/*'},
        ])
        self.assertEqual(out[0]['value'], lr.REDACTED)
        self.assertEqual(out[1]['value'], '*/*')

    def test_dict_form(self):
        out = lr.redact_headers({'X-Api-Key': 'SECRET', 'Accept': 'text/html'})
        self.assertEqual(out['X-Api-Key'], lr.REDACTED)
        self.assertEqual(out['Accept'], 'text/html')


class SanitizeRequestTest(unittest.TestCase):
    def make_request(self):
        return {
            'cmd': 'request.post',
            'url': 'https://user:SECRET@example.com/login?token=SECRET',
            'postData': 'user=bob&pass=SECRET',
            'cookies': [{'name': 'sid', 'value': 'SECRET', 'domain': 'example.com'}],
            'proxy': {'url': 'http://p.local:8080', 'password': 'SECRET'},
            'headers': [{'name': 'Cookie', 'value': 'sid=SECRET'}],
            'maxTimeout': 60000,
        }

    def test_all_secrets_removed_structure_kept(self):
        req = self.make_request()
        out = lr.sanitize_request(req)
        blob = str(out)
        self.assertNotIn('SECRET', blob)
        # still diagnosable
        self.assertEqual(out['cmd'], 'request.post')
        self.assertEqual(out['maxTimeout'], 60000)
        self.assertIn('token=***', out['url'])
        self.assertIn('pass=***', out['postData'])
        self.assertEqual(out['cookies'][0]['name'], 'sid')
        self.assertEqual(out['proxy']['url'], 'http://p.local:8080')

    def test_original_dict_untouched(self):
        req = self.make_request()
        lr.sanitize_request(req)
        self.assertIn('SECRET', req['url'])
        self.assertIn('SECRET', req['postData'])

    def test_scalar_secret_keys_swept(self):
        out = lr.sanitize_request({'cmd': 'x', 'api_key': 'SECRET', 'csrfToken': 'SECRET'})
        self.assertEqual(out['api_key'], lr.REDACTED)
        self.assertEqual(out['csrfToken'], lr.REDACTED)
        self.assertEqual(out['cmd'], 'x')

    def test_lists_are_not_flattened(self):
        out = lr.sanitize_request({'sessions': ['abc'], 'cookies': []})
        self.assertEqual(out['sessions'], ['abc'])
        self.assertEqual(out['cookies'], [])


class SanitizeResponseTest(unittest.TestCase):
    def make_response(self):
        return {
            'status': 'ok',
            'message': 'Challenge solved! for https://example.com/?token=SECRET',
            'solution': {
                'url': 'https://example.com/?token=SECRET',
                'status': 200,
                'cookies': [{'name': 'cf_clearance', 'value': 'SECRET',
                             'domain': '.example.com'}],
                'response': '<html>SECRET_PAGE</html>',
                'screenshot': 'SECRET_SHOT',
                'turnstile_token': 'SECRET_TOKEN',
                'userAgent': 'UA/1.0',
            },
        }

    def test_secrets_removed(self):
        out = lr.sanitize_response(self.make_response())
        blob = str(out)
        self.assertNotIn('SECRET', blob)
        sol = out['solution']
        self.assertEqual(sol['cookies'][0]['value'], lr.REDACTED)
        self.assertEqual(sol['cookies'][0]['name'], 'cf_clearance')
        self.assertEqual(sol['response'], '[redacted 24 chars]')
        self.assertEqual(sol['screenshot'], '[redacted 11 chars]')
        self.assertEqual(sol['turnstile_token'], lr.REDACTED)
        self.assertEqual(sol['userAgent'], 'UA/1.0')
        self.assertIn('token=***', out['message'])

    def test_original_dict_untouched(self):
        resp = self.make_response()
        lr.sanitize_response(resp)
        self.assertEqual(resp['solution']['cookies'][0]['value'], 'SECRET')
        self.assertEqual(resp['solution']['response'], '<html>SECRET_PAGE</html>')

    def test_plain_error_response(self):
        out = lr.sanitize_response(
            {'status': 'error', 'message': 'Error: boom https://e.com/?k=SECRET'})
        self.assertNotIn('SECRET', out['message'])
        self.assertEqual(out['status'], 'error')


class RedactTextTest(unittest.TestCase):
    def test_url_in_text(self):
        out = lr.redact_text('failed for https://example.com/a?token=SECRET')
        self.assertNotIn('SECRET', out)
        self.assertIn('https://example.com/a?token=***', out)

    def test_bearer_header_in_text(self):
        out = lr.redact_text('header Authorization: Bearer SECRET here')
        self.assertNotIn('SECRET', out)

    def test_plain_text_unchanged(self):
        self.assertEqual(lr.redact_text('Challenge solved!'), 'Challenge solved!')

    def test_none_and_empty(self):
        self.assertIsNone(lr.redact_text(None))
        self.assertEqual(lr.redact_text(''), '')


if __name__ == '__main__':
    unittest.main()

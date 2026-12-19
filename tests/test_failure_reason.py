import unittest

import flaresolverr_service as svc


class ExtractFailureReasonTests(unittest.TestCase):
    def test_explicit_tag_wins_over_keywords(self):
        self.assertEqual(
            svc._extract_failure_reason('Error: [captcha_required] timeout after 60s'),
            'captcha_required')

    def test_known_tag_extracted(self):
        self.assertEqual(svc._extract_failure_reason('boom [ddos_guard] now'), 'ddos_guard')

    def test_unknown_tag_falls_back_to_keyword(self):
        self.assertEqual(
            svc._extract_failure_reason('something [not_a_real_tag] timed out'),
            'timeout')

    def test_case_variants_for_keyword_fallback(self):
        self.assertEqual(svc._extract_failure_reason('Request TIMED OUT'), 'timeout')
        self.assertEqual(svc._extract_failure_reason('Timeout after 60s'), 'timeout')
        self.assertEqual(svc._extract_failure_reason('IP BANNED by provider'), 'ip_banned')
        self.assertEqual(svc._extract_failure_reason('Access blocked'), 'ip_banned')

    def test_timed_out_keyword_fallback(self):
        self.assertEqual(svc._extract_failure_reason('The request timed out.'), 'timeout')
        self.assertEqual(svc._extract_failure_reason('Operation TIMED OUT waiting'), 'timeout')

    def test_unclassified_message(self):
        self.assertEqual(svc._extract_failure_reason('something weird happened'), 'error')
        self.assertEqual(svc._extract_failure_reason(''), 'error')
        self.assertEqual(svc._extract_failure_reason(None), 'error')


if __name__ == '__main__':
    unittest.main()

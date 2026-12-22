"""The solve loop must treat a detached CDP target as a navigation, not a failure."""
import sys
import unittest

sys.path.insert(0, 'src')

import flaresolverr_service as svc


class TargetDetachedErrorTest(unittest.TestCase):
    def test_recognizes_detach_message(self):
        self.assertTrue(svc._is_target_detached_error(
            Exception('Inspected target navigated or closed [code: -32000]')))
        self.assertTrue(svc._is_target_detached_error(
            Exception('inspected target NAVIGATED OR CLOSED')))

    def test_other_errors_are_not_detach(self):
        for message in ('Timeout 30000ms exceeded', 'net::ERR_NAME_NOT_RESOLVED',
                        'Execution context was destroyed', ''):
            self.assertFalse(svc._is_target_detached_error(Exception(message)), message)


if __name__ == '__main__':
    unittest.main()

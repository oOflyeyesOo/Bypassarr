import logging
import os
import unittest
from unittest import mock

import metrics


class PrometheusHostTest(unittest.TestCase):
    def test_default_host_is_loopback(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(metrics, 'start_http_server') as start:
                with mock.patch('time.sleep', side_effect=RuntimeError('stop')):
                    with self.assertRaises(RuntimeError):
                        metrics.serve(9999)
        start.assert_called_once_with(port=9999, addr='127.0.0.1')

    def test_start_metrics_http_server_uses_env_host_and_logs_url(self):
        with mock.patch.dict(os.environ, {'PROMETHEUS_HOST': '0.0.0.0'}, clear=True):
            with mock.patch.object(metrics, 'start_http_server') as start:
                with mock.patch('threading.Thread') as thread:
                    thread.return_value = mock.Mock()
                    with self.assertLogs(level='INFO') as cm:
                        metrics.start_metrics_http_server(8192)
        thread.assert_called_once()
        _, kwargs = thread.call_args
        self.assertEqual(kwargs['target'], metrics.serve)
        self.assertEqual(kwargs['kwargs'], {'port': 8192, 'host': '0.0.0.0'})
        self.assertTrue(any('http://0.0.0.0:8192/metrics' in m for m in cm.output))

    def test_empty_or_invalid_host_falls_back(self):
        for bad in ['', '   ', 'bad host', 'has/slash']:
            with self.subTest(bad=bad):
                with mock.patch.dict(os.environ, {'PROMETHEUS_HOST': bad}, clear=True):
                    with mock.patch.object(metrics, 'start_http_server'):
                        with mock.patch('threading.Thread') as thread:
                            thread.return_value = mock.Mock()
                            metrics.start_metrics_http_server(8192)
                _, kwargs = thread.call_args
                self.assertEqual(kwargs['kwargs']['host'], '127.0.0.1')

    def test_explicit_host_passed_to_start_http_server(self):
        with mock.patch.object(metrics, 'start_http_server') as start:
            with mock.patch('time.sleep', side_effect=RuntimeError('stop')):
                with self.assertRaises(RuntimeError):
                    metrics.serve(7777, host='127.0.0.2')
        start.assert_called_once_with(port=7777, addr='127.0.0.2')


if __name__ == '__main__':
    unittest.main()

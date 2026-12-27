import unittest
import flaresolverr_service as svc


class ServiceBacklogSsrfiTest(unittest.TestCase):
    def test_ipv6_transition_ranges_blocked(self):
        blocked = [
            '::ffff:127.0.0.1',      # ipv4-mapped loopback
            '::127.0.0.1',           # ipv4-compatible
            '64:ff9b::127.0.0.1',    # NAT64
            '64:ff9b:1::10.0.0.1',   # NAT64 local
            '2001::1',               # Teredo prefix
            '2002:7f00:1::1',        # 6to4 loopback
        ]
        for host in blocked:
            with self.subTest(host=host):
                self.assertTrue(svc._is_blocked_ip_address(__import__('ipaddress').ip_address(host)), host)

    def test_public_ipv6_not_blocked_by_transition_rule(self):
        ip = __import__('ipaddress').ip_address('2606:4700:4700::1111')
        self.assertFalse(svc._is_blocked_ip_address(ip))

    def test_dns_cache_host_known_safe_rejects_blocked_ip(self):
        import ipaddress
        from unittest import mock

        with mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            svc._dns_cache_put('blocked.test', (ipaddress.ip_address('127.0.0.1'),), None)
            svc._dns_cache_put('public.test', (ipaddress.ip_address('93.184.216.34'),), None)
            try:
                self.assertFalse(svc._dns_cache_host_known_safe('https://blocked.test/'))
                self.assertTrue(svc._dns_cache_host_known_safe('https://public.test/'))
            finally:
                with svc._dns_cache_lock:
                    svc._dns_cache.pop('blocked.test', None)
                    svc._dns_cache.pop('public.test', None)


if __name__ == '__main__':
    unittest.main()

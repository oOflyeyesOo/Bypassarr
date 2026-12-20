"""Regression tests: diagnostic logs must not leak sensitive values."""
import ast
import unittest
from pathlib import Path
from unittest import mock

import flaresolverr_service
import log_redact
from dtos import V1RequestBase


def _logging_calls(src):
    tree = ast.parse(src)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            v = node.func.value
            if isinstance(v, ast.Name) and v.id == 'logging' and node.func.attr in {'debug', 'info', 'warning', 'error'}:
                out.append(node)
    return out


def _names_in(node):
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            yield n.id
        elif isinstance(n, ast.Attribute):
            # catch attr roots if any
            pass


def _has_str_e(node):
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'str':
            if n.args and isinstance(n.args[0], ast.Name) and n.args[0].id == 'e':
                return True
    return False


class SafeDiagnosticsSourceTest(unittest.TestCase):
    def test_logging_args_do_not_leak_sensitive_names_or_exception_text(self):
        src = Path(flaresolverr_service.__file__).read_text(encoding='utf-8')
        forbidden = {'sitekey', 'page_title', 'session_id'}
        for call in _logging_calls(src):
            for arg in list(call.args) + [kw.value for kw in call.keywords]:
                names = set(_names_in(arg))
                leaked = names & forbidden
                self.assertFalse(leaked, (leaked, call.lineno))
                self.assertFalse(_has_str_e(arg), ('str(e) in logging arg', call.lineno))
        self.assertIn("if utils.get_config_log_html():", src)

    def test_sessions_list_ids_not_logged_but_preserved_in_response(self):
        secret_id = 'sess_SECRET_123'
        with mock.patch.object(flaresolverr_service.SESSIONS_STORAGE, 'session_ids', return_value=[secret_id]):
            with self.assertLogs(level='DEBUG') as cm:
                res = flaresolverr_service.controller_v1_endpoint(V1RequestBase({'cmd': 'sessions.list'}))
        self.assertEqual(res.sessions, [secret_id])
        self.assertNotIn(secret_id, '\n'.join(cm.output))

    def test_sanitize_response_masks_sessions_and_headers_without_mutation(self):
        original = {
            'status': 'ok', 'message': '', 'sessions': ['sess_SECRET_123'],
            'solution': {'url': 'https://example.com/?token=SECRET',
                         'headers': {'Authorization': 'Bearer SECRET', 'X-Ok': '1'},
                         'cookies': [{'name': 'cf_clearance', 'value': 'SECRET_COOKIE'}]},
        }
        sanitized = log_redact.sanitize_response(original)
        self.assertNotIn('sess_SECRET_123', str(sanitized.get('sessions')))
        self.assertEqual(sanitized['solution']['headers']['Authorization'], '***')
        self.assertEqual(sanitized['solution']['headers']['X-Ok'], '1')
        self.assertEqual(original['sessions'], ['sess_SECRET_123'])
        self.assertEqual(original['solution']['headers']['Authorization'], 'Bearer SECRET')


if __name__ == '__main__':
    unittest.main()

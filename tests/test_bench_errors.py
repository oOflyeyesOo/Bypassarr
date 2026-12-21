"""Verify the live benchmark's failure labels using an offline solver stub."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
import unittest


@unittest.skipUnless(shutil.which('pwsh'), 'PowerShell 7 required')
class BenchmarkErrorTest(unittest.TestCase):
    def test_http_500_exposes_only_known_tags(self):
        class FailedSolver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                tag = 'js_timeout' if request['url'].endswith('cloudflare-challenge') else 'SECRET'
                self.send_response(500)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(dict(status='error', message=f'[{tag}] SECRET')).encode())

        script = Path(__file__).resolve().parents[1] / 'bench' / 'bench.ps1'
        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(('127.0.0.1', 0), FailedSolver) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            output = Path(tmp) / 'verdicts.jsonl'
            try:
                result = subprocess.run([
                    'pwsh', '-NoProfile', '-File', str(script), '-Challenges',
                    '-Url', f'http://127.0.0.1:{server.server_port}/v1', '-JsonPath', str(output)
                ], capture_output=True, text=True, timeout=30)
            finally:
                server.shutdown()
            self.assertEqual(result.returncode, 1)
            records = output.read_text(encoding='utf-8')
            self.assertNotIn('SECRET', result.stdout + result.stderr + records)
            first, second = map(json.loads, records.splitlines())
            self.assertEqual(first['result'], 'TIMEOUT')
            self.assertEqual(first['reason'], 'HTTP 500 from solver (js_timeout)')
            self.assertEqual(second['result'], 'API_ERROR')
            self.assertEqual(second['reason'], 'HTTP 500 from solver')

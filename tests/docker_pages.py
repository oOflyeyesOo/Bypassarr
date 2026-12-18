"""Run inside the healthy Compose container. No external network required."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.request import Request, urlopen


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "cf_clearance=local-test; Path=/")
        self.send_header("Set-Cookie", "session=local-test; Path=/")
        self.end_headers()
        self.wfile.write(f"<html><body>marker:{self.path}</body></html>".encode())


with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        for path in ("/first", "/second"):
            payload = {
                "cmd": "request.get",
                "url": f"http://127.0.0.1:{server.server_port}{path}",
                "maxTimeout": 30000,
            }
            request = Request("http://127.0.0.1:8191/v1", json.dumps(payload).encode(),
                              {"Content-Type": "application/json"})
            with urlopen(request, timeout=40) as response:
                result = json.load(response)
            solution = result.get("solution") or {}
            if (result.get("status") != "ok" or solution.get("status") != 200
                    or f"marker:{path}" not in (solution.get("response") or "")):
                raise RuntimeError(f"Missing or incorrect page for {path}")
            print(f"Verified {path}")
    finally:
        server.shutdown()

"""Time full HTML on loopback in a disposable solver's network namespace."""
import argparse
import json
import socket
import statistics
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


class Page(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "cf_clearance=local-test; Path=/")
        self.send_header("Set-Cookie", "session=local-test; Path=/")
        self.end_headers()
        self.wfile.write(f"<html><body>marker:{self.path}</body></html>".encode())


def api(**payload):
    request = Request("http://127.0.0.1:8191/v1", json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
    with urlopen(request, timeout=40) as response:
        return json.load(response)


def measure(server, session):
    samples = []
    for i in range(11):
        path = f"/page-{i}-end"
        url = f"http://127.0.0.1:{server.server_port}{path}"
        start = time.perf_counter()
        try:
            result = api(cmd="request.get", url=url, maxTimeout=30000, **session)
            elapsed = round((time.perf_counter() - start) * 1000)
            solution = result.get("solution") or {}
            if result.get("status") != "ok" or solution.get("status") != 200:
                print(i, "bad status")
            elif f"marker:{path}" not in (solution.get("response") or ""):
                print(i, "wrong or missing page")
            else:
                if i:
                    samples.append(elapsed)
                else:
                    print("first (ms)", elapsed)
                continue
        except HTTPError as exc:
            print(i, "HTTP", exc.code)
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            print(i, type(exc).__name__)
        return 1
    print("repeat (ms)", samples, "median", statistics.median(samples))
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", action="store_true", help="Reuse one named browser")
    args = parser.parse_args()
    for _ in range(120):
        try:
            with socket.create_connection(("127.0.0.1", 8191), timeout=1):
                break
        except OSError:
            time.sleep(0.25)
    else:
        raise SystemExit("Solver not ready")
    session = {"session": uuid4().hex} if args.session else {}
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            return measure(server, session)
        finally:
            server.shutdown()
            if session:
                api(cmd="sessions.destroy", **session)


if __name__ == "__main__":
    raise SystemExit(main())

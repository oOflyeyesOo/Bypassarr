"""Run inside a throwaway solver or in a client sharing its isolated network."""
import argparse
import concurrent.futures
import json
import math
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen


class Page(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<html><body>fixture:{self.path}!</body></html>".encode())


def call(cmd, **kwargs):
    body = json.dumps(dict(cmd=cmd, maxTimeout=20000, **kwargs)).encode()
    req = Request("http://127.0.0.1:8191/v1", body, {"Content-Type": "application/json"})
    with urlopen(req, timeout=25) as resp:
        result = json.load(resp)
    if result.get("status") != "ok":
        raise RuntimeError("API error")
    return result


def memory(name="current"):
    if args.client:
        return None
    path = Path("/sys/fs/cgroup/memory." + name)
    return round(int(path.read_text()) / 1048576) if path.exists() else None


def measure(servers, count, workers, sessions):
    def get(i):
        index = i % workers
        path = f"/{time.monotonic_ns()}-{i}"
        url = f"http://127.0.0.1:{servers[index].server_port}{path}"
        fields = {"session": sessions[index]} if sessions else {}
        start = time.monotonic()
        try:
            page = call("request.get", url=url, **fields)["solution"]
            if page.get("status") == 200 and f"fixture:{path}!" in (page.get("response") or ""):
                return (time.monotonic() - start) * 1000
        except Exception as exc:
            print(type(exc).__name__, file=sys.stderr)
        return None

    start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        samples = sorted(x for x in pool.map(get, range(count)) if x is not None)
    elapsed = time.monotonic() - start
    print(json.dumps(dict(session=bool(sessions), workers=workers, count=count,
                          ok=len(samples), seconds=round(elapsed, 2),
                          fastest_ms=round(samples[0]) if samples else None,
                          p50=round(statistics.median(samples)) if samples else None,
                          p95=round(samples[math.ceil(.95 * len(samples)) - 1]) if samples else None,
                          current_mib=memory(), peak_mib=memory("peak"))), flush=True)
    if len(samples) != count and not args.client:
        raise RuntimeError("Incomplete or incorrect responses")
    return len(samples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("rounds", type=int, nargs="?", default=1)
    parser.add_argument("--client", action="store_true", help="External client without solver memory access")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("rounds must be positive")
    for attempt in range(60):
        try:
            print("version", call("sessions.list").get("version"), flush=True)
            break
        except Exception:
            # Some compatible services implement requests without session APIs.
            try:
                with urlopen("http://127.0.0.1:8191/", timeout=2) as resp:
                    print("HTTP ready", resp.status, flush=True)
                break
            except OSError:
                pass
            if attempt == 59:
                raise
            time.sleep(1)
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), Page) for _ in range(4)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    ids = []
    try:
        warm = measure(servers, 1, 1, [])
        fresh = measure(servers, 10, 1, [])
        for _ in servers:
            session = call("sessions.create").get("session")
            if not session or session in ids:
                raise RuntimeError("Missing or duplicate session ID")
            ids.append(session)
        reused = measure(servers, 10, 1, ids)
        start = time.monotonic()
        passed = sum(measure(servers, 40, 4, ids) for _ in range(args.rounds))
        duration = time.monotonic() - start
        print("concurrent", passed, "of", args.rounds * 40, "verified,",
              round(passed / duration, 2), "verified requests/s", flush=True)
        if warm + fresh + reused + passed != 21 + args.rounds * 40:
            raise SystemExit("Incomplete or incorrect responses")
    finally:
        cleanup_failed = False
        for session in ids:
            try:
                call("sessions.destroy", session=session)
            except Exception as exc:
                print("session cleanup failed", type(exc).__name__, file=sys.stderr)
                cleanup_failed = True
        for server in servers:
            server.shutdown()
            server.server_close()
        print("after_cleanup_mib", memory(), flush=True)
    if cleanup_failed:
        raise SystemExit("Session cleanup failed")

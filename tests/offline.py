"""Offline end-to-end checks. Run in the test sidecar, never on a public URL."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

API = "http://127.0.0.1:8191"
ORIGIN = "http://127.0.0.1:9021"
DENIED = "http://127.0.0.1:9022"
blocked_hits = []
holding = threading.Event()
release = threading.Event()
expired = threading.Event()


class Page(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            self.serve_page()
        except (BrokenPipeError, ConnectionResetError):
            pass  # Chrome can close the tab before a favicon finishes.

    def serve_page(self):
        if self.server.server_port == 9022:
            blocked_hits.append(self.path)
        if self.path == "/hold":
            holding.set()
            release.wait(5)
        if self.path == "/expired":
            expired.set()
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if self.path == "/stall":
            time.sleep(2)
            return
        if self.path in ("/redirect", "/outside"):
            self.send_response(302)
            self.send_header("Location", "/page" if self.path == "/redirect" else DENIED + "/outside-target")
            self.end_headers()
            return
        self.send_response(404 if self.path == "/missing" else 200)
        self.send_header("Content-Type", "text/javascript" if self.path == "/asset.js" else "text/html; charset=utf-8")
        self.end_headers()
        if self.path == "/frame":
            self.wfile.write(b'<main></main><script>requestAnimationFrame(()=>document.querySelector("main").textContent="painted")</script>')
            return
        if self.path == "/asset.js":
            self.wfile.write(b'document.querySelector("main").textContent="asset-loaded";')
            return
        if self.path == "/asset":
            self.wfile.write(b'<main></main><script src="/asset.js"></script><img src="http://127.0.0.1:9022/blocked">')
            return
        if self.path == "/large":
            self.wfile.write(b"x" * 20000)
            return
        if self.path == "/later":
            self.wfile.write(b'<script>setTimeout(()=>location.replace("/page"),100)</script>')
            return
        self.wfile.write(b"""<main></main><script>
        document.querySelector("main").textContent = (document.cookie || "empty") + "|" +
            (localStorage.getItem("test") || "empty");
        document.cookie = "used=yes"; localStorage.setItem("test","used");
        </script>""")


def api(path, data=None, expected=200):
    raw = json.dumps(data).encode() if data else None
    request = Request(API + path, raw, {"Content-Type": "application/json"})
    try:
        response = urlopen(request, timeout=15)
    except HTTPError as e:
        response = e
    with response:
        body = json.load(response)
        assert response.status == expected, (response.status, body.get("message"))
        return body


def render(path, expected=200, **opts):
    body = api("/v1", {"cmd": "request.get", "url": ORIGIN + path, **opts}, expected)
    if expected != 200:
        assert body["status"] == "error" and "solution" not in body
        return
    assert body["status"] == "ok"
    return body["solution"]


def run():
    for _ in range(30):
        try:
            if api("/health")["status"] == "ok":
                break
        except OSError:
            time.sleep(0.25)
    root = api("/")
    assert root["engine"] == "chrome-cdp-rust" and "Chrome/" in root["userAgent"]
    assert api("/v1", {"cmd": "sessions.list"})["sessions"] == []
    print("Chrome and API ready", flush=True)
    for path in ("/page", "/redirect", "/page"):
        doc = render(path)
        assert doc["status"] == 200 and doc["url"] == ORIGIN + "/page"
        assert "<main>empty|empty</main>" in doc["response"]
    assert "<main>painted</main>" in render("/frame", waitInSeconds=1)["response"]
    assert render("/missing")["status"] == 404
    assert render("/later", waitInSeconds=1)["url"] == ORIGIN + "/page"
    assert "<main>asset-loaded</main>" in render("/asset")["response"]
    print("Verified scripts, redirects, 404 status, isolated cookies and local storage", flush=True)
    api("/v1", {"cmd": "request.get", "url": DENIED + "/forbidden"}, 400)
    render("/page", 400, session="unsupported")
    render("/outside", 502)
    assert not blocked_hits, blocked_hits
    render("/large", 502)
    assert api("/health")["status"] == "ok"
    render("/stall", 504, maxTimeout=300)
    assert api("/health")["status"] == "ok"
    assert "<main>empty|empty</main>" in render("/page")["response"]
    assert api("/health")["status"] == "ok"
    print("Verified rejected origins, oversized body, timeout and recovery", flush=True)
    with ThreadPoolExecutor(max_workers=4) as workers:
        first = workers.submit(render, "/hold")
        try:
            assert holding.wait(6), "held request did not reach fixture"
            render("/expired", 504, maxTimeout=120)
            assert api("/health")["status"] == "ok"
        finally:
            release.set()
        assert first.result()["url"] == ORIGIN + "/hold"
        paths = [f"/parallel/{i}" for i in range(8)]
        for path, doc in zip(paths, workers.map(render, paths)):
            assert doc["url"] == ORIGIN + path
            assert "<main>empty|empty</main>" in doc["response"]
    assert not expired.is_set(), "expired request reached the network"
    assert not blocked_hits, blocked_hits
    print("Verified queued cancellation and isolation across concurrent callers", flush=True)


with ThreadingHTTPServer(("127.0.0.1", 9021), Page) as a, ThreadingHTTPServer(("127.0.0.1", 9022), Page) as b:
    for fixture in (a, b):
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
    run()

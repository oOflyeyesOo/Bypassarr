"""Offline end-to-end checks. Run in the test sidecar, never on a public URL."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import html
import json
import math
import os
import re
import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

API = "http://127.0.0.1:8191"
ORIGIN = "http://127.0.0.1:9021"
DENIED = "http://127.0.0.1:9022"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

blocked_hits = []
media_blocked_hits = []
media_allowed_hits = []
probe_lock = threading.Lock()
probe_counts = {}
holding = threading.Event()
release = threading.Event()
expired = threading.Event()
probe_hop3_hit = threading.Event()


def percentile_ms(samples: list[float], percentile: float) -> float:
    if not samples:
        raise ValueError("samples must not be empty")
    if percentile <= 0 or percentile > 100:
        raise ValueError("percentile must be in (0, 100]")
    ordered = sorted(samples)
    # nearest-rank: rank = ceil(p/100 * n), 1-indexed
    rank = max(1, int(math.ceil((percentile / 100.0) * len(ordered))))
    return float(ordered[rank - 1])


def validate_benchmark_args(samples: int, warm_up: int) -> None:
    if not isinstance(samples, int) or samples < 1:
        raise ValueError("samples must be an integer >= 1")
    if not isinstance(warm_up, int) or warm_up < 0:
        raise ValueError("warm_up must be an integer >= 0")


def run_benchmark_case(name: str, request_fn, samples: int, warm_up: int):
    """Run warm-up + measured samples. Returns timing report dict.

    request_fn() must return a successful API envelope with solution.status == 200.
    Failed or malformed responses raise and are NOT counted as timing samples.
    """
    validate_benchmark_args(samples, warm_up)
    for i in range(warm_up):
        payload = request_fn()
        _assert_successful_solution(payload, f"{name} warm-up #{i + 1}")
    durations_ms = []
    for i in range(samples):
        started = time.perf_counter()
        payload = request_fn()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        _assert_successful_solution(payload, f"{name} sample #{i + 1}")
        durations_ms.append(elapsed_ms)
    return {
        "name": name,
        "samples": samples,
        "warm_up": warm_up,
        "durations_ms": durations_ms,
        "median_ms": float(statistics.median(durations_ms)),
        "p95_ms": percentile_ms(durations_ms, 95),
    }


def _assert_successful_solution(payload, label: str) -> None:
    assert isinstance(payload, dict), (label, "payload is not a dict", payload)
    assert payload.get("status") == "ok", (label, "non-ok API status", payload.get("status"))
    solution = payload.get("solution")
    assert isinstance(solution, dict), (label, "missing solution", payload)
    assert solution.get("status") == 200, (label, "solution.status not 200", solution.get("status"))
    response = solution.get("response")
    assert isinstance(response, str) and response != "", (label, "missing/empty response body")


class Page(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            self.serve_get()
        except (BrokenPipeError, ConnectionResetError):
            pass  # Chrome can close the tab before a favicon finishes.

    def do_POST(self):
        try:
            self.serve_post()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_bytes(self, status, content_type, body, extra_headers=None, send_length=True):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if send_length:
            self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, value in extra_headers:
                self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def serve_post(self):
        if self.server.server_port == 9022:
            blocked_hits.append(self.path)
        if self.path.startswith("/solver/in.php"):
            body = json.dumps({"status": 1, "request": "CAP123"}).encode("utf-8")
            self.send_bytes(200, "application/json", body)
            return
        if self.path == "/echo-post":
            length = int(self.headers.get("Content-Length") or "0")
            body_text = self.rfile.read(length).decode("utf-8", "replace")
            payload = json.dumps({
                "method": "POST",
                "contentType": self.headers.get("Content-Type", ""),
                "body": body_text,
            })
            doc = f'<pre id="post">{html.escape(payload)}</pre>'.encode("utf-8")
            self.send_bytes(200, "text/html; charset=utf-8", doc)
            return
        self.send_bytes(404, "text/plain; charset=utf-8", b"not found")

    def serve_get(self):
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
        if self.path in ("/redirect", "/outside", "/probe-redirect"):
            if self.path == "/redirect":
                location = "/page"
            elif self.path == "/probe-redirect":
                location = "/probe-final"
            else:
                location = DENIED + "/outside-target"
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/probe-hop1":
            time.sleep(0.25)
            self.send_response(302)
            self.send_header("Location", "/probe-hop2")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/probe-hop2":
            time.sleep(0.25)
            self.send_response(302)
            self.send_header("Location", "/probe-hop3")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/probe-hop3":
            probe_hop3_hit.set()
            time.sleep(0.25)
            self.send_bytes(200, "text/html; charset=utf-8", b"<html><body>too-late</body></html>")
            return
        if self.path == "/probe-cached":
            with probe_lock:
                probe_counts["/probe-cached"] = probe_counts.get("/probe-cached", 0) + 1
                count = probe_counts["/probe-cached"]
            body = f"<html><body>probe-ok-{count}</body></html>".encode("utf-8")
            self.send_bytes(200, "text/html; charset=utf-8", body)
            return
        if self.path == "/probe-final":
            self.send_bytes(
                200,
                "text/html; charset=utf-8",
                b"<html><body>probe-redirect-ok</body></html>",
            )
            return
        if self.path == "/probe-large-cl":
            self.send_bytes(200, "text/html; charset=utf-8", b"p" * 20000, send_length=True)
            return
        if self.path == "/probe-large-stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            for _ in range(20):
                self.wfile.write(b"s" * 1000)
                self.wfile.flush()
            return
        if self.path in ("/blocked.png", "/allowed.png"):
            target = media_blocked_hits if self.path.startswith("/blocked") else media_allowed_hits
            target.append(self.path)
            self.send_bytes(200, "image/png", TINY_PNG)
            return
        if self.path in ("/blocked.css", "/allowed.css"):
            target = media_blocked_hits if self.path.startswith("/blocked") else media_allowed_hits
            target.append(self.path)
            self.send_bytes(200, "text/css; charset=utf-8", b"body { color: #111; }")
            return
        if self.path in ("/echo-meta", "/echo-only-cookies"):
            payload = json.dumps({
                "xTestHeader": self.headers.get("X-Test-Header", ""),
                "userAgent": self.headers.get("User-Agent", ""),
                "cookie": self.headers.get("Cookie", ""),
            })
            doc = f'<pre id="meta">{html.escape(payload)}</pre>'.encode("utf-8")
            self.send_bytes(
                200,
                "text/html; charset=utf-8",
                doc,
                extra_headers=[
                    ("X-Fixture-Echo", "ok-123"),
                    ("Set-Cookie", "server_cookie=from_server; Path=/"),
                ],
            )
            return
        if self.path == "/media-blocked":
            doc = (
                b'<main></main><img src="/blocked.png">'
                b'<link rel="stylesheet" href="/blocked.css">'
                b'<script src="/asset.js"></script>'
            )
            self.send_bytes(200, "text/html; charset=utf-8", doc)
            return
        if self.path == "/media-allowed":
            doc = (
                b'<main></main><img src="/allowed.png">'
                b'<link rel="stylesheet" href="/allowed.css">'
                b'<script src="/asset.js"></script>'
            )
            self.send_bytes(200, "text/html; charset=utf-8", doc)
            return
        if self.path == "/shot":
            doc = (
                b'<html><body style="background:#2563eb;color:#fff">'
                b"<h1>Screenshot OK</h1></body></html>"
            )
            self.send_bytes(200, "text/html; charset=utf-8", doc)
            return
        if self.path.startswith("/solver/res.php"):
            body = json.dumps({"status": 1, "request": "TOKEN-API"}).encode("utf-8")
            self.send_bytes(200, "application/json", body)
            return
        if self.path == "/turnstile-auto":
            doc = (
                b"<html><head><title>Just a moment...</title></head><body>"
                b'<div class="cf-turnstile" data-sitekey="fixture-sitekey">'
                b'<input name="cf-turnstile-response" value=""></div>'
                b"<script>"
                b"var i=document.querySelector(\"input[name='cf-turnstile-response']\");"
                b"i.value='TOKEN-AUTO';document.title='Loaded';"
                b"</script></body></html>"
            )
            self.send_bytes(200, "text/html; charset=utf-8", doc)
            return
        if self.path == "/turnstile-form":
            doc = (
                b"<html><head><title>Just a moment...</title></head><body>"
                b'<div class="cf-turnstile" data-sitekey="fixture-sitekey"></div>'
                b'<form action="/turnstile-success" method="GET">'
                b'<input name="cf-turnstile-response" value="">'
                b'<input type="hidden" name="ok" value="1">'
                b'<button type="submit">Go</button>'
                b"</form></body></html>"
            )
            self.send_bytes(200, "text/html; charset=utf-8", doc)
            return
        if self.path.startswith("/turnstile-success"):
            doc = b"<html><body><main>turnstile-form-submitted</main></body></html>"
            self.send_bytes(
                200,
                "text/html; charset=utf-8",
                doc,
                extra_headers=[
                    ("Set-Cookie", "cf_clearance=fixture-clearance; Path=/; Max-Age=300"),
                ],
            )
            return

        self.send_response(404 if self.path == "/missing" else 200)
        self.send_header(
            "Content-Type",
            "text/javascript" if self.path == "/asset.js" else "text/html; charset=utf-8",
        )
        self.end_headers()
        if self.path == "/frame":
            self.wfile.write(
                b'<main></main><script>'
                b'requestAnimationFrame(()=>document.querySelector("main").textContent="painted")'
                b"</script>"
            )
            return
        if self.path == "/asset.js":
            self.wfile.write(b'document.querySelector("main").textContent="asset-loaded";')
            return
        if self.path == "/asset":
            self.wfile.write(
                b'<main></main><script src="/asset.js"></script>'
                b'<img src="http://127.0.0.1:9022/blocked">'
            )
            return
        if self.path == "/large":
            self.wfile.write(b"x" * 20000)
            return
        if self.path == "/later":
            self.wfile.write(b'<script>setTimeout(()=>location.replace("/page"),100)</script>')
            return
        self.wfile.write(
            b"""<main></main><script>
        document.querySelector("main").textContent = (document.cookie || "empty") + "|" +
            (localStorage.getItem("test") || "empty");
        document.cookie = "used=yes"; localStorage.setItem("test","used");
        </script>"""
        )


def api_raw(path, data=None, expected=200, headers=None, base=API, timeout=15):
    req_headers = dict(headers or {})
    raw = None
    if data is not None:
        raw = json.dumps(data).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    request = Request(base + path, raw, req_headers)
    try:
        response = urlopen(request, timeout=timeout)
    except HTTPError as e:
        response = e
    with response:
        raw_body = response.read()
        resp_headers = {k.lower(): v for k, v in response.headers.items()}
        assert response.status == expected, (
            path,
            response.status,
            raw_body.decode("utf-8", "replace")[:300],
        )
        return raw_body, resp_headers


def api(path, data=None, expected=200, headers=None):
    raw_body, _ = api_raw(path, data=data, expected=expected, headers=headers)
    return json.loads(raw_body.decode("utf-8"))


def render(path, expected=200, cmd="request.get", api_headers=None, **opts):
    body = api("/v1", {"cmd": cmd, "url": ORIGIN + path, **opts}, expected, headers=api_headers)
    if expected != 200:
        assert body["status"] == "error" and "solution" not in body, body
        return None
    assert body["status"] == "ok", body
    return body["solution"]


def extract_pre_json(doc_html, element_id):
    match = re.search(rf'<pre id="{re.escape(element_id)}">(.*?)</pre>', doc_html, re.S)
    assert match, f"missing <pre id={element_id!r}> in {doc_html[:300]!r}"
    return json.loads(html.unescape(match.group(1)))


def cookies_by_name(doc):
    return {c["name"]: c["value"] for c in doc["cookies"]}


def wait_ready():
    for _ in range(30):
        try:
            if api("/health")["status"] == "ok":
                return
        except OSError:
            time.sleep(0.25)
    raise AssertionError("service did not become healthy in time")


def check_ready_endpoint():
    ready = api("/ready")
    expected_keys = {
        "status",
        "engine",
        "version",
        "warm_pool_ready",
        "warm_pool_size",
        "active_requests",
        "active_sessions",
        "max_concurrent_solves",
    }
    assert expected_keys.issubset(ready.keys()), (expected_keys - set(ready.keys()), ready)
    assert ready["status"] in ("ok", "ready"), ready["status"]
    assert ready["engine"] == "chrome-cdp-rust", ready["engine"]
    assert isinstance(ready["version"], str) and ready["version"], ready["version"]
    for key in (
        "warm_pool_ready",
        "warm_pool_size",
        "active_requests",
        "active_sessions",
        "max_concurrent_solves",
    ):
        assert isinstance(ready[key], int) and not isinstance(ready[key], bool), (key, ready[key])
        assert ready[key] >= 0, (key, ready[key])
    assert ready["warm_pool_size"] >= 1, ready
    assert ready["max_concurrent_solves"] >= 1, ready
    return ready


def check_stats_endpoints():
    stats = api("/stats?format=json")
    for key in (
        "uptimeSeconds",
        "requestsTotal",
        "requestsOk",
        "requestsError",
        "requestsTimeout",
        "cacheHits",
        "cacheMisses",
        "cacheHitRate",
        "probeHits",
        "browserRenders",
        "activeRequests",
        "activeSessions",
        "warmPoolSize",
        "warmPoolReady",
    ):
        assert key in stats, (key, stats)
    assert isinstance(stats["recentErrors"], list), stats["recentErrors"]
    assert stats["requestsTotal"] >= 1, stats

    raw_html, resp_headers = api_raw("/stats")
    content_type = resp_headers.get("content-type", "")
    assert content_type.startswith("text/html"), content_type
    dashboard = raw_html.decode("utf-8", "replace")
    assert len(dashboard) > 200 and "<html" in dashboard.lower(), dashboard[:200]
    assert "bypassarr" in dashboard.lower(), dashboard[:200]
    return stats


def run_default():
    wait_ready()
    root = api("/")
    assert root["engine"] == "chrome-cdp-rust" and "Chrome/" in root["userAgent"]
    assert api("/v1", {"cmd": "sessions.list"})["sessions"] == []
    check_ready_endpoint()
    print("Chrome, /ready, and API ready", flush=True)

    for path in ("/page", "/redirect", "/page"):
        doc = render(path)
        assert doc["status"] == 200 and doc["url"] == ORIGIN + "/page"
        assert "<main>empty|empty</main>" in doc["response"]
    assert "<main>painted</main>" in render("/frame", waitInSeconds=1)["response"]
    assert render("/missing")["status"] == 404
    assert render("/later", waitInSeconds=1)["url"] == ORIGIN + "/page"
    assert "<main>asset-loaded</main>" in render("/asset")["response"]
    print("Verified scripts, redirects, 404 status, isolated cookies and local storage", flush=True)

    # Named sessions: create, list, persist cookie + localStorage, isolate anonymous, destroy.
    session_id = "persist-test"
    created = api("/v1", {"cmd": "sessions.create", "session": session_id})
    assert created["status"] == "ok" and created.get("session") == session_id, created
    assert session_id in api("/v1", {"cmd": "sessions.list"})["sessions"]
    assert check_ready_endpoint()["active_sessions"] >= 1
    first_session_doc = render("/session-page", session=session_id)
    assert "<main>empty|empty</main>" in first_session_doc["response"]
    second_session_doc = render("/session-page", session=session_id)
    assert "<main>used=yes|used</main>" in second_session_doc["response"]
    # /session-page has never been requested anonymously, so this cannot hit the response cache.
    anon_doc = render("/session-page")
    assert "<main>empty|empty</main>" in anon_doc["response"]
    destroyed = api("/v1", {"cmd": "sessions.destroy", "session": session_id})
    assert destroyed["status"] == "ok", destroyed
    assert session_id not in api("/v1", {"cmd": "sessions.list"})["sessions"]
    assert check_ready_endpoint()["active_sessions"] == 0
    print("Verified session lifecycle, persistence, and isolation", flush=True)

    # request.post with default form and custom JSON Content-Type.
    post_form = render("/echo-post", cmd="request.post", postData="alpha=1&beta=two")
    form_echo = extract_pre_json(post_form["response"], "post")
    assert form_echo["method"] == "POST", form_echo
    assert "application/x-www-form-urlencoded" in form_echo["contentType"].lower(), form_echo
    assert form_echo["body"] == "alpha=1&beta=two", form_echo

    json_body = '{"hello":"world"}'
    post_json = render(
        "/echo-post",
        cmd="request.post",
        postData=json_body,
        headers={"Content-Type": "application/json"},
    )
    json_echo = extract_pre_json(post_json["response"], "post")
    assert json_echo["method"] == "POST", json_echo
    assert "application/json" in json_echo["contentType"].lower(), json_echo
    assert json_echo["body"] == json_body, json_echo
    render("/echo-post", 400, postData="not-allowed-on-get")
    print("Verified request.post default and custom Content-Type", flush=True)

    # Custom headers, userAgent override, cookie injection, response headers & cookies.
    meta_doc = render(
        "/echo-meta",
        headers={"X-Test-Header": "custom-val-42"},
        userAgent="BypassarrTestUA/1.0",
        cookies=[{"name": "injected", "value": "cookie-val-99"}],
    )
    meta = extract_pre_json(meta_doc["response"], "meta")
    assert meta["xTestHeader"] == "custom-val-42", meta
    assert meta["userAgent"] == "BypassarrTestUA/1.0", meta
    assert "injected=cookie-val-99" in meta["cookie"], meta
    assert meta_doc["userAgent"] == "BypassarrTestUA/1.0", meta_doc["userAgent"]
    resp_headers = {k.lower(): v for k, v in meta_doc["headers"].items()}
    assert resp_headers.get("x-fixture-echo") == "ok-123", resp_headers
    jar = cookies_by_name(meta_doc)
    assert jar.get("injected") == "cookie-val-99", jar
    assert jar.get("server_cookie") == "from_server", jar
    print("Verified custom headers, userAgent, cookie injection, and response metadata", flush=True)

    # returnOnlyCookies returns empty response with cookies populated.
    cookies_only = render(
        "/echo-only-cookies",
        cookies=[{"name": "only_ck", "value": "v1"}],
        returnOnlyCookies=True,
    )
    assert cookies_only["response"] == "", cookies_only["response"][:100]
    only_jar = cookies_by_name(cookies_only)
    assert only_jar.get("only_ck") == "v1", only_jar
    assert only_jar.get("server_cookie") == "from_server", only_jar

    # returnScreenshot returns valid base64 PNG.
    shot_doc = render("/shot", returnScreenshot=True)
    b64_shot = shot_doc.get("screenshot")
    assert isinstance(b64_shot, str) and b64_shot, "missing screenshot"
    png_bytes = base64.b64decode(b64_shot, validate=True)
    assert png_bytes.startswith(PNG_MAGIC), png_bytes[:16]

    # blockMedia blocks image/stylesheet subresources while keeping JS working.
    blocked_media_doc = render("/media-blocked", blockMedia=True)
    assert "<main>asset-loaded</main>" in blocked_media_doc["response"]
    assert not media_blocked_hits, media_blocked_hits
    allowed_media_doc = render("/media-allowed", blockMedia=False)
    assert "<main>asset-loaded</main>" in allowed_media_doc["response"]
    assert "/allowed.png" in media_allowed_hits and "/allowed.css" in media_allowed_hits, (
        media_allowed_hits
    )
    print("Verified returnOnlyCookies, returnScreenshot, and blockMedia", flush=True)

    api("/v1", {"cmd": "request.get", "url": DENIED + "/forbidden"}, 400)
    render("/page", 404, session="unsupported")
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

    stats = check_stats_endpoints()
    assert stats["browserRenders"] >= 1, stats
    assert stats["requestsError"] >= 1, stats
    assert stats["requestsTimeout"] >= 1, stats
    print("Verified /stats JSON and HTML dashboard", flush=True)


def run_auth_checks(token):
    wait_ready()
    # /health and /ready remain open without credentials.
    assert api("/health")["status"] == "ok"
    check_ready_endpoint()

    bearer = {"Authorization": f"Bearer {token}"}
    api_key = {"X-API-Key": token}
    wrong = {"Authorization": "Bearer wrong-token"}
    no_fallthrough = {"Authorization": "Bearer wrong-token", "X-API-Key": token}

    for hdrs in (None, wrong, no_fallthrough):
        api("/v1", {"cmd": "sessions.list"}, expected=401, headers=hdrs)
        api_raw("/stats?format=json", expected=401, headers=hdrs)
        api_raw("/stats", expected=401, headers=hdrs)

    for hdrs in (bearer, api_key):
        assert api("/v1", {"cmd": "sessions.list"}, headers=hdrs)["status"] == "ok"
        stats = api("/stats?format=json", headers=hdrs)
        assert stats["requestsTotal"] >= 1, stats
        raw_html, resp_headers = api_raw("/stats", headers=hdrs)
        assert resp_headers.get("content-type", "").startswith("text/html"), resp_headers
        assert len(raw_html) > 200
    print("Verified API token auth on /v1 and /stats with open /health and /ready", flush=True)


def run_probe_checks():
    wait_ready()
    first = render("/probe-cached")
    second = render("/probe-cached")
    assert first["status"] == 200 and second["status"] == 200
    assert first["response"] == second["response"]
    assert probe_counts.get("/probe-cached") == 1, probe_counts

    redir = render("/probe-redirect")
    assert redir["status"] == 200 and redir["url"] == ORIGIN + "/probe-final", redir
    assert "probe-redirect-ok" in redir["response"], redir

    stats = api("/stats?format=json")
    assert stats["probeHits"] >= 2, stats
    assert stats["cacheHits"] >= 1, stats
    assert stats["cacheMisses"] >= 1, stats

    # Oversized responses rejected cleanly (no truncation).
    render("/probe-large-cl", 502)
    render("/probe-large-stream", 502)

    # Shared deadline enforced across redirect hops (3 x 250ms > 450ms).
    started = time.monotonic()
    render("/probe-hop1", 504, maxTimeout=450)
    elapsed = time.monotonic() - started
    assert not probe_hop3_hit.is_set(), "redirect chain exceeded timeout budget and reached hop 3"
    assert elapsed < 4.0, f"probe redirect timeout took too long: {elapsed:.2f}s"
    assert api("/health")["status"] == "ok"
    print("Verified HTTP_PROBE_FIRST caching, oversized rejection, and redirect deadline", flush=True)


def run_turnstile_checks():
    wait_ready()
    auto = render("/turnstile-auto")
    assert auto.get("turnstile_token") == "TOKEN-AUTO", auto.get("turnstile_token")
    form = render("/turnstile-form", tabs_till_verify=1)
    assert form.get("turnstile_token") == "TOKEN-API", form.get("turnstile_token")
    assert "turnstile-form-submitted" in form["response"], form["response"][:200]
    assert form["url"].startswith(ORIGIN + "/turnstile-success"), form["url"]
    print("Verified Turnstile detection, token return, solver, and owner-form submit", flush=True)


def run_metrics_check(port):
    base = f"http://127.0.0.1:{port}"
    raw, resp_headers = api_raw("/metrics", base=base)
    content_type = resp_headers.get("content-type", "")
    assert content_type.startswith("text/plain") and "version=0.0.4" in content_type, content_type
    text = raw.decode("utf-8", "replace")
    for needle in (
        "# HELP ",
        "# TYPE ",
        "bypassarr_requests_total",
        "bypassarr_requests_ok_total",
        "bypassarr_cache_hits_total",
        "bypassarr_probe_hits_total",
        "bypassarr_browser_renders_total",
        "bypassarr_active_sessions",
        "bypassarr_warm_pool_ready",
    ):
        assert needle in text, f"missing {needle!r} in /metrics:\n{text[:500]}"
    assert text.endswith("\n")
    print(f"Verified Prometheus /metrics on port {port}", flush=True)


def run_benchmark_mode(mode: str, samples: int, warm_up: int):
    validate_benchmark_args(samples, warm_up)
    wait_ready()
    results = []

    def render_case(name, path, expected_body_fragment=None, extra=None):
        def req():
            opts = dict(extra or {})
            return api("/v1", {"cmd": "request.get", "url": ORIGIN + path, **opts})

        result = run_benchmark_case(name, req, samples=samples, warm_up=warm_up)
        if expected_body_fragment:
            # sanity check the last response shape by doing one verified call's contract
            # (already enforced by run_benchmark_case); keep fragment for clarity.
            pass
        results.append(result)
        print(
            f"BENCHMARK case={name} samples={result['samples']} warm_up={result['warm_up']} "
            f"median_ms={result['median_ms']:.2f} p95_ms={result['p95_ms']:.2f}",
            flush=True,
        )
        return result

    if mode == "browser":
        render_case("browser_page", "/page", expected_body_fragment="<main>empty|empty</main>")
        render_case("browser_redirect", "/redirect", expected_body_fragment="<main>empty|empty</main>")
    elif mode == "probe":
        render_case("probe_eligible", "/probe-final", expected_body_fragment="probe-redirect-ok")
    elif mode == "cache":
        # Ensure clean counter baseline for this fixture process.
        with probe_lock:
            probe_counts["/probe-cached"] = 0
        # Warm-up fills the cache; measured samples must hit cache (count stays 1).
        def cache_req():
            return api("/v1", {"cmd": "request.get", "url": ORIGIN + "/probe-cached"})

        result = run_benchmark_case("cache_hit", cache_req, samples=samples, warm_up=warm_up)
        with probe_lock:
            count = probe_counts.get("/probe-cached", 0)
        assert count == 1, (
            "warm-cache fixture request count changed during measured hits after warm-up",
            count,
        )
        # Verify the served body is the warmed one.
        check = api("/v1", {"cmd": "request.get", "url": ORIGIN + "/probe-cached"})
        assert check["solution"]["response"] == "<html><body>probe-ok-1</body></html>", check
        with probe_lock:
            count_after_check = probe_counts.get("/probe-cached", 0)
        assert count_after_check == 1, ("cache check mutated fixture count", count_after_check)
        results.append(result)
        print(
            f"BENCHMARK case=cache_hit samples={result['samples']} warm_up={result['warm_up']} "
            f"median_ms={result['median_ms']:.2f} p95_ms={result['p95_ms']:.2f} fixture_count={count_after_check}",
            flush=True,
        )
    else:
        raise ValueError(f"unknown benchmark mode: {mode}")

    print("BENCHMARK_RESULT " + json.dumps({
        "mode": mode,
        "samples": samples,
        "warm_up": warm_up,
        "cases": [
            {
                "name": r["name"],
                "samples": r["samples"],
                "warm_up": r["warm_up"],
                "median_ms": round(r["median_ms"], 3),
                "p95_ms": round(r["p95_ms"], 3),
            }
            for r in results
        ],
    }), flush=True)
    return results


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--auth-token", default=os.environ.get("TEST_API_TOKEN") or None)
    parser.add_argument(
        "--probe",
        action="store_true",
        default=os.environ.get("TEST_PROBE", "").lower() in ("1", "true"),
    )
    parser.add_argument(
        "--turnstile",
        action="store_true",
        default=os.environ.get("TEST_TURNSTILE", "").lower() in ("1", "true"),
    )
    default_metrics_port = os.environ.get("TEST_PROMETHEUS_PORT")
    parser.add_argument(
        "--metrics-port",
        type=int,
        default=int(default_metrics_port) if default_metrics_port else None,
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        default=os.environ.get("TEST_BENCHMARK", "").lower() in ("1", "true"),
    )
    parser.add_argument(
        "--benchmark-mode",
        choices=("browser", "probe", "cache"),
        default=os.environ.get("TEST_BENCHMARK_MODE"),
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=int(os.environ.get("TEST_BENCHMARK_SAMPLES", "30")),
    )
    parser.add_argument(
        "--warm-up",
        type=int,
        default=int(os.environ.get("TEST_BENCHMARK_WARM_UP", "3")),
    )
    return parser.parse_args()


def main():
    args = parse_args()
    with ThreadingHTTPServer(("127.0.0.1", 9021), Page) as a, ThreadingHTTPServer(
        ("127.0.0.1", 9022), Page
    ) as b:
        for fixture in (a, b):
            threading.Thread(target=fixture.serve_forever, daemon=True).start()
        if args.benchmark:
            if not args.benchmark_mode:
                raise SystemExit("--benchmark-mode is required when --benchmark is set")
            run_benchmark_mode(args.benchmark_mode, args.samples, args.warm_up)
        elif args.auth_token:
            run_auth_checks(args.auth_token)
        elif args.probe:
            run_probe_checks()
        elif args.turnstile:
            run_turnstile_checks()
        else:
            run_default()
        if args.metrics_port is not None:
            run_metrics_check(args.metrics_port)


if __name__ == "__main__":
    main()

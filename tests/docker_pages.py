"""Run inside the healthy Compose container. No external network required."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qsl
from urllib.request import Request, urlopen

FORM = "q=anime+list&tag=a%26b%3D%22&tag=%E7%8C%AB&empty=&submit=yes&x%2By=%2520"


class Fixture(BaseHTTPRequestHandler):
    submissions = []

    def do_POST(self):
        self.submissions.append(self.headers.get("Cookie", ""))
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if parse_qsl(body, keep_blank_values=True) != parse_qsl(FORM, keep_blank_values=True):
            self.send_error(400, "Form fields changed")
            return
        self.do_GET()

    def do_GET(self):
        if self.path == "/missing":
            self.send_error(404, "Fixture not found")
            return
        if self.path == "/reuse" and "session=local-test" not in self.headers.get("Cookie", ""):
            self.send_error(400, "Session cookie missing")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "cf_clearance=local-test; Path=/")
        self.send_header("Set-Cookie", "session=local-test; Path=/")
        self.end_headers()
        self.wfile.write(f"<html><body>marker:{self.path}</body></html>".encode())


def api(cmd, **fields):
    payload = dict(cmd=cmd, maxTimeout=30000, **fields)
    request = Request("http://127.0.0.1:8191/v1", json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
    with urlopen(request, timeout=40) as response:
        result = json.load(response)
    if result.get("status") != "ok":
        raise RuntimeError(f"{cmd} failed")
    return result


def check_page(base, path, **fields):
    cmd = "request.post" if "postData" in fields else "request.get"
    solution = api(cmd, url=base + path, **fields).get("solution") or {}
    if solution.get("status") != 200 or f"marker:{path}" not in (solution.get("response") or ""):
        raise RuntimeError(f"Missing or incorrect page for {path}")
    print(f"Verified {path}")


with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        for path in ("/first", "/second"):
            check_page(base, path)
        # Prowlarr consumes both the cookie list and the matching user agent.
        reply = api("request.get", url=base + "/cookies", returnOnlyCookies=True)["solution"]
        if not reply.get("userAgent") or not any(
                c["name"] == "cf_clearance" and c["value"] == "local-test"
                for c in reply["cookies"]):
            raise RuntimeError("Incomplete cookie-only response")
        session = api("sessions.create")["session"]
        try:
            if session not in api("sessions.list")["sessions"]:
                raise RuntimeError("New session missing")
            check_page(base, "/set", session=session)
            check_page(base, "/reuse", session=session)
            missing = api("request.get", url=base + "/missing", session=session)["solution"]
            if missing["status"] != 404 or "Fixture not found" not in missing["response"]:
                raise RuntimeError("Lost upstream HTTP status")
            check_page(base, "/after-error", session=session)
            fragment = api("request.get", url=base + "/after-error#section", session=session)["solution"]
            if fragment["status"] != 200 or not fragment["url"].endswith("#section"):
                raise RuntimeError("Same-document navigation lost HTTP status")
        finally:
            api("sessions.destroy", session=session)
        if session in api("sessions.list")["sessions"]:
            raise RuntimeError("Destroyed session still listed")
        check_page(base, "/form", postData=FORM)
        check_page(base, "/cookie-form", postData=FORM, cookies=[{"name": "test", "value": "first"}])
        if Fixture.submissions != ["", "test=first"]:
            raise RuntimeError("POST replayed or missing first-request cookie")
    finally:
        server.shutdown()

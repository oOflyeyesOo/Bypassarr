"""Run against disposable Prowlarr and Bypassarr sharing loopback. Registration uses the live Servarr ping."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def api(endpoint, body=None):
    request = Request("http://127.0.0.1:9696/api/v1/" + endpoint,
                      None if body is None else json.dumps(body).encode(),
                      {"X-Api-Key": os.environ["TEST_KEY"], "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=50) as response:
            return json.loads(response.read() or b'{}')
    except HTTPError as error:
        print(endpoint, "HTTP", error.code)
        raise


class Indexer(BaseHTTPRequestHandler):
    server_version = "cloudflare"
    sys_version = ""
    steps = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith('/favicon'):
            self.send_error(404)
            return
        if "t=caps" in self.path or "fixture=accepted" in self.headers.get("Cookie", ""):
            self.steps.append("caps" if "t=caps" in self.path else "retry")
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            if "t=caps" in self.path:
                body = '<caps><server title="Fixture"/><limits max="100" default="50"/><searching><search available="yes" supportedParams="q"/></searching><categories><category id="5000" name="TV"/></categories></caps>'
            else:
                body = """<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">
                  <channel><title>Fixture</title><newznab:response offset="0" total="1"/>
                    <item><title>Fixture.S01E01.1080p</title>
                      <guid isPermaLink="true">http://127.0.0.1/details/1</guid>
                      <link>http://127.0.0.1/download/1.nzb</link>
                      <pubDate>Sun, 20 Dec 2026 12:00:00 GMT</pubDate>
                      <category>TV</category>
                      <enclosure url="http://127.0.0.1/download/1.nzb" length="104857600" type="application/x-nzb"/>
                      <newznab:attr name="category" value="5000"/>
                      <newznab:attr name="size" value="104857600"/>
                    </item></channel></rss>"""
        # Prowlarr reuses the browser user agent on subsequent searches.
        elif self.headers.get('Sec-Fetch-Mode') == 'navigate':
            self.steps.append("browser")
            self.send_response(200)
            self.send_header("Set-Cookie", "fixture=accepted; Path=/")
            self.send_header("Content-Type", "text/html")
            body = '<html><body>Fixture accepted</body></html>'
        else:
            self.steps.append("initial")
            self.send_response(403)
            self.send_header("cf-mitigated", "challenge")
            self.send_header("cf-ray", "fixture")
            self.send_header("Content-Type", "text/html")
            body = '<html><title>Just a moment...</title><body>Checking your browser /cdn-cgi/challenge-platform/</body></html>'
        self.end_headers()
        self.wfile.write(body.encode())


for attempt in range(40):
    try:
        print("Prowlarr", api("system/status")["version"])
        break
    except OSError:
        if attempt == 39:
            raise
        sleep(1)
if api("indexerproxy") or api("indexer"):
    raise RuntimeError("Expected an empty test instance")
tags = [api("tag", dict(label="fixture"))["id"]]
api("indexerproxy", dict(name="FlareSolverr Local", implementation="FlareSolverr",
    configContract="FlareSolverrSettings", enable=True, tags=tags,
    fields=[dict(name="host", value="http://127.0.0.1:8191"), dict(name="requestTimeout", value=60)]))

with ThreadingHTTPServer(("127.0.0.1", 0), Indexer) as fixture:
    Thread(target=fixture.serve_forever, daemon=True).start()
    try:
        indexer = next(s for s in api("indexer/schema") if s["implementation"] == "Newznab")
        indexer.update(name="Local Fixture", enable=True, tags=tags, appProfileId=1)
        for field in indexer["fields"]:
            if field["name"] == "baseUrl":
                field["value"] = f"http://127.0.0.1:{fixture.server_port}"
            if field["name"] == "apiKey":
                field["value"] = "a" * 32
        saved = api("indexer", indexer)
        assert [s for s in Indexer.steps if s != "caps"][:3] == ["initial", "browser", "retry"]
        results = api(f"search?query=Fixture&type=search&indexerIds={saved['id']}")
        assert any(row["title"] == "Fixture.S01E01.1080p" for row in results), "Missing fixture in search"
        print("Verified indexer registration, browser cookie retry and search results")
    finally:
        print("Fixture requests", Indexer.steps)
        fixture.shutdown()

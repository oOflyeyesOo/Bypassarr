"""Offline contract test: Prowlarr FlareSolverr proxy shape (FlareSolverr.cs).

Prowlarr POSTs /v1 with JSON and accepts only HTTP 200 or 500. For a
request.post it sends urlencoded postData plus a headers object
(ContentType/ContentLength) and requires a non-empty solution.cookies list.
"""

import socket
import unittest
from unittest import mock

import flaresolverr
import flaresolverr_service as svc
from bottle_plugins.error_plugin import error_plugin
from bottle_plugins.logger_plugin import logger_plugin
from dtos import ChallengeResolutionT
from webtest import TestApp

URL = "https://example.com/login"
POST_DATA = "username=foo&password=bar&remember=1"
COOKIES = [
    {"name": "cf_clearance", "value": "tok123", "domain": ".example.com", "path": "/"},
    {"name": "__cf_bm", "value": "bm456", "domain": ".example.com", "path": "/"},
]
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0 Safari/537.36"

_PLUGINS_INSTALLED = False


def _app():
    """Real Bottle app with the production plugins (installed once)."""
    global _PLUGINS_INSTALLED
    if not _PLUGINS_INSTALLED:
        flaresolverr.app.install(logger_plugin)
        flaresolverr.app.install(error_plugin)
        _PLUGINS_INSTALLED = True
    return TestApp(flaresolverr.app)


def _solved(url=URL):
    """Mocked browser/challenge resolution result (no Chrome launched)."""
    return ChallengeResolutionT({
        "status": "ok",
        "message": "Challenge solved!",
        "result": {
            "url": url,
            "status": 200,
            "cookies": list(COOKIES),
            "userAgent": USER_AGENT,
            "headers": {},
            "response": "<html>ok</html>",
        },
    })


class ProwlarrContractTest(unittest.TestCase):
    def setUp(self):
        # Offline: URL validation resolves DNS; pin to a public IP.
        self._dns = mock.patch(
            "socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        )
        self._dns.start()

    def tearDown(self):
        self._dns.stop()

    def test_prowlarr_request_post_contract(self):
        # Prowlarr FlareSolverr.cs sends urlencoded postData + a headers object
        # (ContentType/ContentLength) and expects HTTP 200 with solution.cookies.
        payload = {
            "cmd": "request.post",
            "url": URL,
            "postData": POST_DATA,
            "headers": {
                "ContentType": "application/x-www-form-urlencoded",
                "ContentLength": str(len(POST_DATA)),
            },
            "maxTimeout": 60000,
        }
        with mock.patch.object(svc, "_resolve_challenge", return_value=_solved()) as solve:
            resp = _app().post_json("/v1", payload)

        # Prowlarr only accepts HTTP 200 or 500.
        self.assertEqual(resp.status_int, 200)
        body = resp.json
        self.assertEqual(body["status"], "ok")
        self.assertIn("solution", body)
        self.assertIsInstance(body["solution"]["cookies"], list)
        self.assertTrue(body["solution"]["cookies"], "Prowlarr requires a non-empty solution.cookies list")
        self.assertEqual(body["solution"]["userAgent"], USER_AGENT)

        # The request reached the browser/challenge resolver as a POST with the
        # Prowlarr-shaped fields intact (no Chrome was launched; resolver mocked).
        solve.assert_called_once()
        req_arg, method = solve.call_args.args
        self.assertEqual(method, "POST")
        self.assertEqual(req_arg.cmd, "request.post")
        self.assertEqual(req_arg.url, URL)
        self.assertEqual(req_arg.postData, POST_DATA)
        # Budget is recomputed from the monotonic deadline before the resolver runs.
        self.assertIsInstance(req_arg.maxTimeout, int)
        self.assertGreater(req_arg.maxTimeout, 0)
        self.assertLessEqual(req_arg.maxTimeout, 60000)
        self.assertEqual(
            req_arg.headers,
            {"ContentType": "application/x-www-form-urlencoded",
             "ContentLength": str(len(POST_DATA))},
        )

    def test_malformed_cmd_returns_documented_error_shape(self):
        payload = {"cmd": "request.not_a_real_command", "url": URL}
        with mock.patch.object(svc, "_resolve_challenge") as solve:
            resp = _app().post_json("/v1", payload, expect_errors=True)

        # Prowlarr only accepts 200 or 500; errors use the FlareSolverr error shape.
        self.assertEqual(resp.status_int, 500)
        body = resp.json
        self.assertEqual(body["status"], "error")
        self.assertIsInstance(body.get("message"), str)
        self.assertTrue(body["message"])
        self.assertIn("version", body)
        self.assertTrue(body["version"])
        solve.assert_not_called()


if __name__ == "__main__":
    unittest.main()

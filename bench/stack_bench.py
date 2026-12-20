#!/usr/bin/env python3
"""stack_bench.py - compare raw HTTP client stacks on the fixed demo pages.

Same methodology as bench/bench.ps1 (challenge mode): one GET per fixed public
educational demo, no warmup, no retries, and a result is only PASS when the
page's own positive marker is present and no challenge interstitial indicator
is. Stacks that are not installed are skipped, so the script runs with any
subset available.

This bench answers a different question than bench.ps1: it measures the
client/engine layer itself (TLS fingerprint, HTTP2, JS execution), not a
FlareSolverr-compatible server. It is for judging what Bypassarr could adopt.

Every fetcher returns (http_status, html). http_status is the status the stack
actually observed, or None when that stack does not expose one (a browser tab
that only hands back rendered HTML, the lightpanda CLI, an old scrapling
Response). Nothing is filled in on the stack's behalf: an unknown status is
classified from the page markers alone, never assumed to be 200.

Usage:
    python bench/stack_bench.py                # all installed stacks
    python bench/stack_bench.py curl_cffi      # only the named stacks
    python bench/stack_bench.py --json out.jsonl

Output is sanitized: only fixed reason labels and exception *types* are
printed; raw exception text, page titles or solver messages are never echoed.
"""

import argparse
import json
import re
import sys
import time
import urllib.request

# Keep in sync with $script:Demos in bench/bench.ps1.
DEMOS = [
    {"name": "cloudflare-challenge", "url": "https://www.scrapingcourse.com/cloudflare-challenge"},
    {"name": "cf-antibot", "url": "https://www.scrapingcourse.com/login/cf-antibot"},
]

# Keep in sync with $script:BlockPatterns in bench/bench.ps1.
BLOCK_PATTERNS = [
    ("Just a moment... interstitial", re.compile(r"(?is)<title[^>]*>\s*Just a moment")),
    ("Attention Required block page", re.compile(r"(?is)<title[^>]*>\s*Attention Required")),
    ("Checking your browser interstitial", re.compile(r"(?is)<title[^>]*>\s*Checking your browser")),
    ("cf-browser-verification", re.compile(r"(?i)cf-browser-verification")),
    ("Cloudflare challenge runtime", re.compile(r"(?i)window\._cf_chl_opt")),
    ("challenge stage container", re.compile(r"""(?i)id=["']challenge-(running|stage)["']""")),
    ("Verify you are human prompt", re.compile(r"(?i)Verify you are human")),
    ("Enable JavaScript and cookies to continue", re.compile(r"(?i)Enable JavaScript and cookies to continue")),
]

TIMEOUT_S = 60
HEADED = False

# Status of the page's *current* document, from the Navigation Timing API.
# Browser stacks can outlive the response they navigated to (a challenge
# document that JavaScript replaces with the real page), so the goto()
# response is only a fallback. The expression yields 0 when the engine does
# not report it, which valid_status() turns into None.
DOCUMENT_STATUS_JS = (
    "(() => { const n = performance.getEntriesByType('navigation')[0];"
    " return (n && n.responseStatus) ? n.responseStatus : 0; })()"
)


def valid_status(value):
    """Return value when it is a plausible HTTP status, otherwise None."""
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return value
    return None


def positive_marker(demo_name, html):
    if demo_name == "cloudflare-challenge":
        return re.search(r"(?i)You bypassed the Cloudflare challenge", html) is not None
    if demo_name == "cf-antibot":
        return (
            re.search(r"""(?is)<input[^>]+type=["']password["']""", html) is not None
            and re.search(r"""(?is)<input[^>]+name=["']email["']""", html) is not None
            and re.search(r"(?i)<form", html) is not None
        )
    return False


def block_marker(html):
    for label, pattern in BLOCK_PATTERNS:
        if pattern.search(html):
            return label
    return ""


# --- stacks -----------------------------------------------------------------
# Each fetcher returns (http_status, html). Imported lazily so a missing
# package only skips its own stack (the ImportError is reported as SKIPPED,
# not as a runtime failure).

def _attribute_status(obj, *names):
    """First real status exposed as an attribute of obj, else None."""
    for name in names:
        status = valid_status(getattr(obj, name, None))
        if status is not None:
            return status
    return None


def _document_status(page, fallback=None):
    try:
        return valid_status(page.evaluate(DOCUMENT_STATUS_JS)) or fallback
    except Exception:  # engine cannot report it: keep the caller's fallback
        return fallback


async def _async_document_status(page, fallback=None):
    try:
        value = await page.evaluate(DOCUMENT_STATUS_JS, return_by_value=True)
    except Exception:  # engine cannot report it: keep the caller's fallback
        return fallback
    return valid_status(value) or fallback


def fetch_urllib(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:  # keep the status + body for classification
        return exc.code, exc.read().decode("utf-8", "replace")


def fetch_curl_cffi(url):
    from curl_cffi import requests as creq
    r = creq.get(url, impersonate="chrome", timeout=TIMEOUT_S)
    return _attribute_status(r, "status_code"), r.text


def fetch_primp(url):
    import primp
    client = primp.Client(impersonate="chrome")
    r = client.get(url, timeout=TIMEOUT_S)
    return _attribute_status(r, "status_code"), r.text


def fetch_tls_client(url):
    from tls_client import Session
    s = Session(client_identifier="chrome_120")
    r = s.get(url, timeout_seconds=TIMEOUT_S)
    return _attribute_status(r, "status_code"), r.text


def fetch_nodriver(url):
    import asyncio
    import nodriver

    async def go():
        browser = await nodriver.start(headless=not HEADED)
        try:
            page = await browser.get(url)
            deadline = time.monotonic() + TIMEOUT_S
            html = await page.get_content()
            while block_marker(html) and time.monotonic() < deadline:
                await asyncio.sleep(1)
                html = await page.get_content()
            return await _async_document_status(page), html
        finally:
            browser.stop()

    try:
        return asyncio.run(asyncio.wait_for(go(), timeout=TIMEOUT_S + 15))
    except asyncio.TimeoutError:
        raise TimeoutError


def fetch_zendriver(url):
    import asyncio
    import zendriver

    async def go():
        browser = await zendriver.start(headless=not HEADED)
        try:
            page = await browser.get(url)
            # Like a real solver, give the challenge time to run: keep polling
            # while an interstitial indicator is present, up to TIMEOUT_S.
            deadline = time.monotonic() + TIMEOUT_S
            html = await page.get_content()
            while block_marker(html) and time.monotonic() < deadline:
                await asyncio.sleep(1)
                html = await page.get_content()
            return await _async_document_status(page), html
        finally:
            await browser.stop()

    try:
        return asyncio.run(asyncio.wait_for(go(), timeout=TIMEOUT_S + 15))
    except asyncio.TimeoutError:
        raise TimeoutError


def fetch_lightpanda(url):
    import subprocess
    proc = subprocess.run(
        ["docker", "run", "--rm", "lightpanda/browser:nightly",
         "/bin/lightpanda", "fetch", "--dump", "html", url],
        capture_output=True, text=True, timeout=TIMEOUT_S,
    )
    # Only stdout is the page; stderr carries the engine's own log lines.
    # The CLI exits non-zero on a bot challenge (or nav failure) but still
    # dumps the served HTML, so keep the HTML and let the shared marker
    # checks decide between BLOCKED and INCONCLUSIVE. The exit code is not an
    # HTTP status and the CLI does not report one, so the status stays unknown.
    return None, proc.stdout


def fetch_patchright(url):
    from patchright.sync_api import sync_playwright
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=not HEADED)
        except Exception:
            browser = p.chromium.launch(headless=not HEADED)
        try:
            page = browser.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_S * 1000)
            deadline = time.monotonic() + TIMEOUT_S
            html = page.content()
            while block_marker(html) and time.monotonic() < deadline:
                time.sleep(1)
                html = page.content()
            return _document_status(page, _attribute_status(response, "status")), html
        finally:
            browser.close()


def fetch_camoufox(url):
    from camoufox.sync_api import Camoufox
    headless_mode = ("virtual" if sys.platform.startswith("linux") else False) if HEADED else True
    with Camoufox(headless=headless_mode, humanize=True) as browser:
        page = browser.new_page()
        response = page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_S * 1000)
        deadline = time.monotonic() + TIMEOUT_S
        html = page.content()
        while block_marker(html) and time.monotonic() < deadline:
            time.sleep(1)
            html = page.content()
        return _document_status(page, _attribute_status(response, "status")), html


def fetch_scrapling(url):
    from scrapling.fetchers import StealthyFetcher
    # solve_cloudflare is the fetcher's own CF path, the equivalent of the
    # wait-for-interstitial loop used for the other browser stacks. Newer
    # Responses carry a status; when the installed version exposes none the
    # status stays unknown and the markers decide the result.
    page = StealthyFetcher.fetch(url, headless=not HEADED, solve_cloudflare=True,
                                timeout=TIMEOUT_S * 1000)
    return _attribute_status(page, "status", "status_code"), page.html_content


def fetch_cloudscraper(url):
    import cloudscraper
    s = cloudscraper.create_scraper()
    r = s.get(url, timeout=TIMEOUT_S)
    return _attribute_status(r, "status_code"), r.text


def fetch_webkit(url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.webkit.launch(headless=not HEADED)
        try:
            page = browser.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_S * 1000)
            deadline = time.monotonic() + TIMEOUT_S
            html = page.content()
            while block_marker(html) and time.monotonic() < deadline:
                time.sleep(1)
                html = page.content()
            return _document_status(page, _attribute_status(response, "status")), html
        finally:
            browser.close()


STACKS = {
    "urllib (plain)": fetch_urllib,
    "curl_cffi": fetch_curl_cffi,
    "primp": fetch_primp,
    "tls-client": fetch_tls_client,
    "cloudscraper": fetch_cloudscraper,
    "nodriver": fetch_nodriver,
    "zendriver": fetch_zendriver,
    "lightpanda (docker)": fetch_lightpanda,
    "patchright": fetch_patchright,
    "camoufox": fetch_camoufox,
    "scrapling (stealth)": fetch_scrapling,
    "webkit (playwright)": fetch_webkit,
}


def classify(demo, status, html):
    """Classify one fetch.

    Same order as Get-ChallengeOutcome in bench/bench.ps1: conflicting markers
    first, then the block marker, then an out-of-range status, then the
    positive marker. status is the HTTP status the fetcher actually saw, or
    None when the stack does not expose one; an unknown status is never
    treated as 200, it only disables the status check so the markers decide.
    """
    block = block_marker(html)
    positive = positive_marker(demo["name"], html)
    if block and positive:
        return "INCONCLUSIVE", f"conflicting: expected marker present with block indicator ({block})"
    if block:
        return "BLOCKED", f"challenge page: {block}"
    if status is not None and (status < 200 or status >= 300):
        return "INCONCLUSIVE", f"page HTTP {status} without a recognised challenge marker"
    if positive:
        return "PASS", "expected content present"
    if status is None:
        return "INCONCLUSIVE", "expected marker not found (HTTP status unknown)"
    return "INCONCLUSIVE", "expected marker not found"


def _append_record(json_path, record):
    if not json_path:
        return
    with open(json_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def run_stack(name, fetcher, demos, json_path, run_idx=1):
    """Run one stack over the demos.

    Raises ImportError when the stack's optional package is missing, so the
    caller can report it as skipped rather than as a runtime failure.
    """
    rows = []
    for demo in demos:
        t0 = time.perf_counter()
        result, detail, status = "ERROR", "", None
        try:
            status, html = fetcher(demo["url"])
            result, detail = classify(demo, status, html)
        except ImportError:
            raise  # optional dependency: reported as SKIPPED by main()
        except TimeoutError:
            result, detail = "TIMEOUT", f"timeout after {TIMEOUT_S}s"
        except Exception as exc:  # sanitized: exception type only
            kind = type(exc).__name__
            if "Timeout" in kind:
                result, detail = "TIMEOUT", f"timeout after {TIMEOUT_S}s"
            else:
                result, detail = "ERROR", f"exception {kind}"
        ms = round((time.perf_counter() - t0) * 1000)
        rows.append({"stack": name, "demo": demo["name"], "run": run_idx,
                     "result": result, "ms": ms, "httpStatus": status,
                     "detail": detail})
        print(f"| {name} | {demo['name']} | run {run_idx} | {result} | {ms} ms | {detail} |")
        _append_record(json_path, rows[-1])
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stacks", nargs="*", help="subset of stack names to run")
    ap.add_argument("--json", dest="json_path", default="", help="append JSONL results")
    ap.add_argument("--only-demo", default="", help="run one demo by name")
    ap.add_argument("--repeat", type=int, default=1, help="run each stack/demo N times")
    ap.add_argument("--headed", action="store_true", help="launch browser stacks headed (virtual display on Linux)")
    args = ap.parse_args()
    global HEADED
    HEADED = bool(args.headed)

    demos = [d for d in DEMOS if not args.only_demo or d["name"] == args.only_demo]
    if not demos:
        print(f"unknown demo '{args.only_demo}'", file=sys.stderr)
        return 2

    wanted = args.stacks or list(STACKS)
    unknown = [s for s in wanted if s not in STACKS]
    if unknown:
        print(f"unknown stack(s): {', '.join(unknown)}. Known: {', '.join(STACKS)}", file=sys.stderr)
        return 2

    print("| Stack | Demo | Run | Result | Time | Detail |")
    print("| --- | --- | --- | --- | --- | --- |")
    ran = skipped = 0
    for name in wanted:
        try:
            for run_idx in range(1, args.repeat + 1):
                run_stack(name, STACKS[name], demos, args.json_path, run_idx)
            ran += 1
        except ImportError:
            # Missing optional package, not a failure of the stack.
            print(f"| {name} | - | - | SKIPPED | - | optional dependency not installed |")
            _append_record(args.json_path, {
                "stack": name, "demo": None, "run": 0, "result": "SKIPPED",
                "ms": 0, "httpStatus": None,
                "detail": "optional dependency not installed",
            })
            skipped += 1
    print()
    print(f"{ran} stack(s) ran, {skipped} skipped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

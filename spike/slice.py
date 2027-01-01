"""Spike: one slice, two port styles, same local page.

Slice: launch -> tab -> request guard -> navigate -> wait page ready ->
evaluate title -> query selector -> cookie jar -> screenshot -> close.

Shim style runs the real Bypassarr helpers (_guard_browser_requests,
_navigate, _wait_page_ready, _has_cf_clearance) unchanged over engine_shim.
Native style does the same steps with plain Playwright calls.

Run from the worktree root:
    C:\\Users\\oofly\\Bypassarr\\.venv\\Scripts\\python.exe spike\\slice.py
"""
from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import socketserver
import sys
import threading
import time
from pathlib import Path

SPIKE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SPIKE_DIR.parent / 'src'))

os.environ.setdefault('ALLOW_PRIVATE_URLS', 'true')
os.environ.setdefault('LOG_LEVEL', 'warning')

from camoucat.async_api import AsyncCamoucat  # noqa: E402
from nodriver.cdp import page as cdp_page  # noqa: E402

import flaresolverr_service as svc  # noqa: E402
from engine_shim import EngineBrowser  # noqa: E402


def serve(directory: Path):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    httpd = socketserver.ThreadingTCPServer(('127.0.0.1', 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f'http://127.0.0.1:{httpd.server_address[1]}/fixture.html'


async def run_shim(url):
    steps = {}
    browser = EngineBrowser(headless=True)
    started = time.perf_counter()
    await browser.start()
    steps['launch'] = time.perf_counter() - started
    tab = browser.main_tab

    started = time.perf_counter()
    await svc._guard_browser_requests(tab)
    steps['guard'] = time.perf_counter() - started

    started = time.perf_counter()
    await svc._navigate(tab, url)
    steps['navigate'] = time.perf_counter() - started

    started = time.perf_counter()
    await svc._wait_page_ready(tab, deadline=time.monotonic() + 2)
    steps['wait_ready'] = time.perf_counter() - started

    started = time.perf_counter()
    title = await tab.evaluate('document.title')
    steps['evaluate_title'] = time.perf_counter() - started

    started = time.perf_counter()
    heading = await tab.query_selector('h1')
    steps['query_selector'] = time.perf_counter() - started

    started = time.perf_counter()
    clearance = await svc._has_cf_clearance(browser, url)
    steps['cookie_jar'] = time.perf_counter() - started

    started = time.perf_counter()
    shot = await tab.send(cdp_page.capture_screenshot())
    steps['screenshot'] = time.perf_counter() - started

    started = time.perf_counter()
    await browser.close()
    steps['close'] = time.perf_counter() - started
    return {'steps': steps, 'title': title, 'heading_found': bool(heading),
            'cf_clearance': clearance, 'screenshot_b64_len': len(shot)}


async def run_native(url):
    steps = {}
    started = time.perf_counter()
    launch = AsyncCamoucat(headless=True)
    browser = await launch.__aenter__()
    page = await browser.new_page()
    steps['launch'] = time.perf_counter() - started

    started = time.perf_counter()
    response = await page.goto(url, wait_until='domcontentloaded')
    steps['navigate'] = time.perf_counter() - started

    started = time.perf_counter()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        state = await page.evaluate('document.readyState')
        if state == 'complete':
            break
        await asyncio.sleep(0.1)
    steps['wait_ready'] = time.perf_counter() - started

    started = time.perf_counter()
    title = await page.title()
    steps['evaluate_title'] = time.perf_counter() - started

    started = time.perf_counter()
    heading = await page.locator('h1').count()
    steps['query_selector'] = time.perf_counter() - started

    started = time.perf_counter()
    cookies = await page.context.cookies()
    clearance = any(c.get('name') == 'cf_clearance' and c.get('value') for c in cookies)
    steps['cookie_jar'] = time.perf_counter() - started

    started = time.perf_counter()
    shot = await page.screenshot()
    steps['screenshot'] = time.perf_counter() - started

    started = time.perf_counter()
    await browser.close()
    await launch.__aexit__(None, None, None)
    steps['close'] = time.perf_counter() - started
    return {'steps': steps, 'title': title, 'heading_found': bool(heading),
            'cf_clearance': clearance, 'screenshot_b64_len': len(shot),
            'status': response.status if response else None}


def shim_loc():
    lines = (SPIKE_DIR / 'engine_shim.py').read_text(encoding='utf-8').splitlines()
    return sum(1 for line in lines if line.strip() and not line.strip().startswith('#'))


def main():
    httpd, url = serve(SPIKE_DIR)
    try:
        if os.environ.get('SLICE_PUBLIC'):
            url = 'https://example.com/'
            svc.ALLOW_PRIVATE_URLS = False
        shim = asyncio.run(run_shim(url))
        native = asyncio.run(run_native(url))
    finally:
        httpd.shutdown()

    steps = list(shim['steps'])
    print(f'\nslice: {url}\n')
    print(f'{"step":<16}{"shim ms":>10}{"native ms":>12}')
    for step in steps:
        print(f'{step:<16}{shim["steps"][step] * 1000:>10.1f}'
              f'{native["steps"].get(step, 0) * 1000:>12.1f}')
    print(f'\nshim adapter LOC: {shim_loc()}')
    for label, result in (('shim', shim), ('native', native)):
        print(f'{label:<7} title={result["title"]!r} h1={result["heading_found"]} '
              f'cf_clearance={result["cf_clearance"]} '
              f'screenshot={result["screenshot_b64_len"]}B')
    (SPIKE_DIR / 'slice-results.json').write_text(
        json.dumps({'shim': shim, 'native': native, 'shim_loc': shim_loc()}, indent=2),
        encoding='utf-8')


if __name__ == '__main__':
    main()

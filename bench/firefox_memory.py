"""Run inside the offline shared Firefox image. Never mix this probe with timing runs."""
import asyncio
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Thread

import utils


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(b'<script>document.title="ready"</script>')


def parent_anon():
    for path in Path('/proc').glob('[0-9]*/status'):
        try:
            status = path.read_text()
        except OSError:
            continue
        if status.splitlines()[0].split()[-1] == 'camoucat-bin':
            return round(int(re.search(r'RssAnon:\s+(\d+)', status)[1]) / 1024, 1)
    raise RuntimeError('Firefox parent missing')


async def measure(owner, count):
    # Use a new report page each time so its old report DOM is not retained.
    tab = await owner.create_context()
    try:
        page = tab._page
        await page.goto('about:memory')
        await asyncio.sleep(1)
        before = parent_anon()
        await page.get_by_role('button', name='Minimize memory usage', exact=True).dispatch_event(
            'click', timeout=15000)
        await asyncio.sleep(3)
        after = parent_anon()
        await page.locator('#measureButton').dispatch_event('click', timeout=15000)
        await page.get_by_text('Explicit Allocations', exact=True).first.wait_for(timeout=15000)
        report = (await page.locator('body').inner_text()).split('Explicit Allocations', 1)[1]
        # Keep aggregate sizes only. Firefox labels this report in MB.
        totals = {}
        for line in report.split('Other Measurements', 1)[0].splitlines():
            match = re.search(r'([\d.]+) MB .*? (explicit|gfx|js-non-window|window-objects|'
                              r'heap-unclassified|storage|startup-cache|script-preloader|swgl)$', line)
            if match:
                totals.setdefault(match[2], float(match[1]))
        if 'explicit' not in totals:
            raise RuntimeError('Unexpected memory report format')
        print(json.dumps(dict(pages=count, before_mib=before, after_mib=after,
                              firefox_mb=totals)), flush=True)
    finally:
        await tab.close()


async def run(url):
    async with AsyncExitStack() as stack:
        owners, tabs = [], []
        for _ in range(2):
            owner, tab = await utils.get_browser(shared_driver=True)
            stack.push_async_callback(owner.close)
            owners.append(owner)
            tabs.append(tab)
        assert owners[0]._browser is owners[1]._browser
        for i in range(2000):
            slot = (i // 10) % 2
            fresh = await owners[slot].create_context()
            await tabs[slot].close()
            tabs[slot] = fresh
            await fresh._page.goto(url)
            assert await fresh._page.title() == 'ready'
            if i + 1 in (20, 500, 1000, 1500, 2000):
                await measure(owners[0], i + 1)


if __name__ == '__main__':
    with ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            asyncio.run(run(f'http://127.0.0.1:{server.server_port}/'))
        finally:
            server.shutdown()

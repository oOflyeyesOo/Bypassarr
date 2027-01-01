"""Run inside a disposable Firefox container with --network none."""
import asyncio
import json
import os

import utils


async def verify():
    browser, old = await utils.get_browser(shared_driver=True)
    try:
        async def serve(reader, writer):
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')
            await writer.drain()
            writer.close()

        async with await asyncio.start_server(serve, '127.0.0.1', 0) as server:
            url = 'http://127.0.0.1:%d/' % server.sockets[0].getsockname()[1]
            await old._page.goto(url)
            await old.evaluate("""(async () => {
                document.cookie='a=old';
                window.name='old';
                localStorage.a=sessionStorage.a='old';
                await caches.open('old');
                await new Promise((ok, fail) => {
                    const db = indexedDB.open('old');
                    db.onerror = fail;
                    db.onsuccess = () => { db.result.close(); ok(); };
                });
            })()""")
            async with old._page.expect_popup() as popup:
                await old.evaluate("window.open('/popup'); true")
            child = await popup.value
            await old._page.bring_to_front()
            fresh = await browser.create_context()
            assert fresh.context is not old.context
            assert fresh._page is not old._page
            assert await fresh._page.opener() is None
            await fresh._page.goto(url)
            assert await fresh.evaluate("""(async () => [
                document.cookie, window.name, localStorage.length, sessionStorage.length,
                (await caches.keys()).length, (await indexedDB.databases()).length, window.opener === null
            ])()""") == ['', '', 0, 0, 0, 0, True]
            assert await old.evaluate("""(async () => [
                document.cookie, window.name, localStorage.a, sessionStorage.a,
                await caches.keys(), (await indexedDB.databases()).map(db => db.name)
            ])()""") == ['a=old', 'old', 'old', 'old', ['old'], ['old']]
            # Both tabs can report visibility in headless Firefox. Ask
            # the browser itself for the number of native windows.
            await child.close()
            await old._page.goto('about:support')
            field = old._page.locator('#multiprocess-box-process-count[data-l10n-args]')
            windows = json.loads(await field.get_attribute('data-l10n-args', timeout=5000))['totalWindows']
            await old._page.goto(url)
            async with old._page.expect_popup() as popup:
                await old.evaluate("window.open('/second'); true")
            child = await popup.value
            await old.close()
            assert child.is_closed()
            assert await fresh.evaluate('6 * 7') == 42
            assert len(browser.contexts) == 1
            print('Verified distinct contexts, storage isolation, popup cleanup and surviving fresh tab')
            assert windows == (1 if os.getenv('EXPECT_REUSE') == '1' else 2), windows
            print('Native window count:', windows)
            # Closing the last tab must leave the next lease able to open a window.
            await fresh.close()
            reopened = await browser.create_context()
            await reopened._page.goto(url)
            assert await reopened.evaluate("document.cookie") == ''
            assert len(browser.contexts) == 1
            print('Verified recovery after closing the last tab')
    finally:
        await browser.close()


asyncio.run(asyncio.wait_for(verify(), 75))

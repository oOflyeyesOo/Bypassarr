"""Exercise real Chromium contexts in a disposable offline container."""
import asyncio
from pathlib import Path

from nodriver.cdp import target

import warm_browser


async def contexts(browser):
    ids, _ = await browser.send(target.get_browser_contexts())
    return set(ids)


async def verify():
    slot = warm_browser.Standby()
    await slot.start()
    try:
        while slot.ready is None:
            await asyncio.sleep(0.05)
        browser, first = slot.ready
        profile = Path(browser.config.user_data_dir)
        assert await contexts(browser) == {first._standby_context}
        seen = set()
        for _ in range(20):
            current, tab = await slot.take()
            assert current is browser, 'Cold fallback invalidated the test'
            ctx = tab._standby_context
            assert ctx not in seen
            seen.add(ctx)
            # A second open page must disappear along with the leased tab.
            await browser.send(target.create_target('about:blank', browser_context_id=ctx,
                                                    background=True))
            assert await slot.release(current, tab)
            await slot.ready_event.wait()
            assert slot.ready and slot.ready[0] is browser
            assert await contexts(browser) == {slot.ready[1]._standby_context}
            assert slot.ready[1]._standby_context not in seen
            assert tab.socket is None, 'Disposed tab retained its CDP socket'
            assert tab._listener_task is None, 'Disposed tab retained its listener'
        print('Verified 20 distinct contexts with extra tabs, exactly one standby after each release')
    finally:
        await slot.stop()
    assert browser.stopped and not profile.exists()
    print('Verified Chrome exit and profile removal')


asyncio.run(asyncio.wait_for(verify(), timeout=90))

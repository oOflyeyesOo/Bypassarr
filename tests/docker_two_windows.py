"""Run inside the opt-in image, with networking disabled."""
import asyncio
import json
from contextlib import AsyncExitStack

import utils
from rotation_driver import rotation_driver


async def windows(tab):
    await tab._page.goto('about:support')
    field = tab._page.locator('#multiprocess-box-process-count[data-l10n-args]')
    return json.loads(await field.get_attribute('data-l10n-args', timeout=5000))['totalWindows']


async def verify():
    async with AsyncExitStack() as stack:
        async def acquire():
            owner, tab = await utils.get_browser(shared_driver=True)
            stack.push_async_callback(owner.close)
            return owner, tab

        a, first = await acquire()
        b, second = await acquire()
        assert a._browser is b._browser and a._shared_slot != b._shared_slot
        assert await windows(first) == 2
        assert await second.evaluate('window.opener === null')
        origin = 'https://example.invalid/'
        for tab, name in ((first, 'a'), (second, 'b')):
            await tab.context.add_cookies([dict(url=origin, name='slot', value=name)])
        for tab, name in ((first, 'a'), (second, 'b')):
            assert [c['value'] for c in await tab.context.cookies()] == [name]
        new_a, new_b = await asyncio.gather(a.create_context(), b.create_context())
        assert len({t.context for t in (first, second, new_a, new_b)}) == 4
        assert await windows(new_a) == 2
        for tab in (new_a, new_b):
            assert await tab.context.cookies() == []
            assert await tab._page.opener() is None
        await asyncio.gather(first.close(), second.close())
        assert len(a._browser.contexts) == 2
        assert await windows(new_b) == 2
        print('Verified one Firefox, two windows, four separate contexts and no cookie transfer')
        # Slot 1 changes hosts at open 100. Keep the old tab alive until
        # the replacement has proven it belongs to a distinct window.
        assert b._shared_slot == 1
        await new_a.context.add_cookies([dict(url=origin, name='slot', value='sibling')])
        for opened in range(3, 101):
            if opened == 100:
                await new_b.context.add_cookies([dict(url=origin, name='slot', value='old')])
            fresh_b = await b.create_context()
            if opened == 100:
                assert await windows(new_a) == 3
                assert await fresh_b.context.cookies() == []
                assert await fresh_b._page.opener() is None
            await new_b.close()
            new_b = fresh_b
        assert await windows(new_a) == 2
        assert [c['value'] for c in await new_a.context.cookies()] == ['sibling']
        assert len(b._browser.contexts) == 2
        print('Verified native window turnover with a live sibling and fresh storage')
        await a.close()
        assert new_a._page.is_closed()
        assert await new_b.evaluate('6 * 7') == 42
        assert len(b._browser.contexts) == 1
        c, third = await acquire()
        assert c._browser is b._browser
        assert await windows(third) == 2
        print('Verified independent slot release and replacement')
        await c._browser.close()
        assert b.stopped and c.stopped
        replacement, fresh = await acquire()
        assert replacement._browser is not c._browser
        await asyncio.gather(c.close(), b.close())
        assert await fresh.evaluate('6 * 7') == 42
        print('Verified stale leases do not close the replacement Firefox')
    assert rotation_driver.driver is None and rotation_driver.process is None
    print('Verified last close stops the browser and driver')


asyncio.run(asyncio.wait_for(verify(), 240))

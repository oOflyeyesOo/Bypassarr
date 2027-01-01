"""Pipe into python in a disposable Camoufox container with networking off."""
import asyncio
import os

import utils
from rotation_driver import rotation_driver


async def verify():
    first, _ = await utils.get_browser(shared_driver=True)
    try:
        second, tab = await utils.get_browser(shared_driver=True)
        try:
            pid = first._process_pid
            assert pid and second._process_pid == pid
            assert first._browser is not second._browser
            assert rotation_driver.users == 2
            await first.close()
            assert rotation_driver.users == 1
            assert not second.stopped
            assert await tab.evaluate('6 * 7') == 42
            print('Verified separate browsers with one driver and independent shutdown')
        finally:
            await second.close()
        assert rotation_driver.driver is None and not rotation_driver.users
        if os.path.isdir('/proc'):
            for _ in range(50):
                if not os.path.exists(f'/proc/{pid}'):
                    break
                await asyncio.sleep(0.1)
            assert not os.path.exists(f'/proc/{pid}')
        print('Verified last close stops the shared driver')
    finally:
        await first.close()


asyncio.run(asyncio.wait_for(verify(), timeout=75))

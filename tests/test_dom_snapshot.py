import json
import unittest
from unittest.mock import AsyncMock

import flaresolverr_service as service


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_nulls_are_completed_reads(self):
        tab = AsyncMock()
        result = dict(title='Plain page', deniedSel=None, challengeSel=None)
        tab.evaluate.return_value = json.dumps(result)
        self.assertEqual(await service._page_snapshot_async(tab), result)
        tab.evaluate.assert_awaited_once()
        tab.query_selector.assert_not_awaited()

    async def test_partial_snapshot_still_checks_the_document(self):
        tab = AsyncMock()
        tab.evaluate.return_value = {'title': 'Plain page'}
        tab.query_selector.return_value = None
        result = await service._page_snapshot_async(tab)
        self.assertIsNone(result['deniedSel'])
        self.assertEqual(tab.query_selector.await_count,
                         len(service.ACCESS_DENIED_SELECTORS) + len(service.CHALLENGE_SELECTORS))

    async def test_partial_snapshot_preserves_denial(self):
        tab = AsyncMock()
        denied = service.ACCESS_DENIED_SELECTORS[0]
        tab.evaluate.return_value = {'title': 'Restricted', 'deniedSel': denied}
        result = await service._page_snapshot_async(tab)
        self.assertEqual(result['deniedSel'], denied)
        tab.query_selector.assert_not_awaited()

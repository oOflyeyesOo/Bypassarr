import asyncio
import unittest
from unittest import mock

import utils
from dtos import V1RequestBase, V1ResponseBase, ChallengeResolutionT


class ObjectToDictTests(unittest.TestCase):
    def test_converts_nested_objects_lists_and_primitives(self):
        res = V1ResponseBase({'status': 'ok', 'message': 'hi'})
        res.solution = ChallengeResolutionT({
            'url': 'https://example.com',
            'status': 200,
            'cookies': [{'name': 'a', 'value': 'b'}],
            'headers': {'x': 'y'},
        })
        d = utils.object_to_dict(res)
        self.assertIsInstance(d, dict)
        self.assertEqual(d['status'], 'ok')
        self.assertEqual(d['solution']['url'], 'https://example.com')
        self.assertEqual(d['solution']['cookies'][0]['name'], 'a')
        self.assertNotIn('__error_500__', d)

    def test_strips_hidden_fields_recursively(self):
        obj = V1ResponseBase({'status': 'ok'})
        d = utils.object_to_dict(obj)
        self.assertNotIn('__error_500__', d)

    def test_handles_tuples_sets_and_dicts(self):
        class C:
            def __init__(self):
                self.a = (1, 2)
                self.b = {3}
                self.c = {'k': [4, {'n': 5}]}
        d = utils.object_to_dict(C())
        self.assertEqual(d['a'], [1, 2])
        self.assertEqual(sorted(d['b']), [3])
        self.assertEqual(d['c']['k'][1]['n'], 5)


class RunAsyncFastPathTests(unittest.TestCase):
    def test_run_async_returns_result(self):
        async def coro():
            return 42
        self.assertEqual(utils.run_async(coro()), 42)

    def test_ensure_event_loop_fast_path_skips_lock_when_loop_exists(self):
        # Simulate an already-initialized loop: lock should not be acquired.
        fake_loop = object()
        lock = mock.MagicMock()
        lock.__enter__ = mock.Mock(side_effect=AssertionError('lock should not be acquired'))
        lock.__exit__ = mock.Mock(return_value=False)
        with mock.patch.object(utils, '_loop', fake_loop):
            with mock.patch.object(utils, '_loop_start_lock', lock):
                utils._ensure_event_loop()  # should return before lock
        lock.__enter__.assert_not_called()

    def test_run_async_passes_timeout(self):
        async def slow():
            await asyncio.sleep(10)
        with self.assertRaises(Exception):
            utils.run_async(slow(), timeout=0.01)


class DtoBlockMediaAliasTests(unittest.TestCase):
    def test_block_media_populates_disable_media(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'blockMedia': True})
        self.assertTrue(req.disableMedia)
        self.assertTrue(req.blockMedia)

    def test_disable_media_populates_block_media(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'disableMedia': True})
        self.assertTrue(req.disableMedia)
        self.assertTrue(req.blockMedia)

    def test_disable_media_false_preserved(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'disableMedia': False})
        self.assertFalse(req.disableMedia)
        self.assertFalse(req.blockMedia)

    def test_block_media_false_preserved(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'blockMedia': False})
        self.assertFalse(req.disableMedia)
        self.assertFalse(req.blockMedia)


if __name__ == '__main__':
    unittest.main()

import unittest

from dtos import V1RequestBase


class V1RequestBaseTests(unittest.TestCase):
    def test_block_media_alias_sets_disable_media(self):
        req = V1RequestBase({'cmd': 'request.get', 'blockMedia': True})
        self.assertTrue(req.disableMedia)

    def test_explicit_disable_media_wins_over_alias(self):
        req = V1RequestBase({'disableMedia': False, 'blockMedia': True})
        self.assertFalse(req.disableMedia)

    def test_no_media_flags_leaves_disable_media_unset(self):
        req = V1RequestBase({'cmd': 'request.get'})
        self.assertIsNone(req.disableMedia)


if __name__ == '__main__':
    unittest.main()

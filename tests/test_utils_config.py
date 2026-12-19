import os
import unittest
from unittest import mock

import utils


class UtilsConfigTests(unittest.TestCase):
    def test_get_config_log_html_default_false(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(utils.get_config_log_html())

    def test_get_config_log_html_env_overrides(self):
        with mock.patch.dict(os.environ, {'LOG_HTML': 'true'}, clear=True):
            self.assertTrue(utils.get_config_log_html())
        with mock.patch.dict(os.environ, {'LOG_HTML': 'TRUE'}, clear=True):
            self.assertTrue(utils.get_config_log_html())
        with mock.patch.dict(os.environ, {'LOG_HTML': 'false'}, clear=True):
            self.assertFalse(utils.get_config_log_html())
        with mock.patch.dict(os.environ, {'LOG_HTML': '1'}, clear=True):
            self.assertFalse(utils.get_config_log_html())

    def test_get_config_headless_default_true(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(utils.get_config_headless())

    def test_get_config_headless_env_overrides(self):
        with mock.patch.dict(os.environ, {'HEADLESS': 'false'}, clear=True):
            self.assertFalse(utils.get_config_headless())
        with mock.patch.dict(os.environ, {'HEADLESS': 'FALSE'}, clear=True):
            self.assertFalse(utils.get_config_headless())
        with mock.patch.dict(os.environ, {'HEADLESS': 'true'}, clear=True):
            self.assertTrue(utils.get_config_headless())
        with mock.patch.dict(os.environ, {'HEADLESS': '0'}, clear=True):
            self.assertFalse(utils.get_config_headless())

    def test_get_config_disable_media_default_false(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(utils.get_config_disable_media())

    def test_get_config_disable_media_env_overrides(self):
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'true'}, clear=True):
            self.assertTrue(utils.get_config_disable_media())
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'True'}, clear=True):
            self.assertTrue(utils.get_config_disable_media())
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'false'}, clear=True):
            self.assertFalse(utils.get_config_disable_media())
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'yes'}, clear=True):
            self.assertFalse(utils.get_config_disable_media())


if __name__ == '__main__':
    unittest.main()

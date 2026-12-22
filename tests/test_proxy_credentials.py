import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import flaresolverr_service as service
import utils


class ProxyCredentialTests(unittest.TestCase):
    def test_incomplete_credentials_rejected(self):
        for fields in ({'username': 'u'}, {'password': 'p'},
                       {'username': ['x'], 'password': 'p'}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, 'invalid_proxy'):
                service._validate_proxy(dict(url='https://example.com:3128', **fields))

    def test_failed_extension_write_cleans_directory(self):
        with mock.patch('builtins.open', side_effect=OSError), \
                mock.patch.object(utils.tempfile, 'mkdtemp', return_value='fake-dir'), \
                mock.patch.object(utils.shutil, 'rmtree') as remove:
            with self.assertRaises(OSError):
                utils.create_proxy_extension(dict(url='http://example.com:3128',
                                                  username='test', password='test'))
            remove.assert_called_once_with('fake-dir', ignore_errors=True)

    @unittest.skipUnless(shutil.which('node'), 'Node required for the extension callback test')
    def test_only_matching_proxy_can_receive_credentials(self):
        credentials = dict(username='user"\\', password='p\n"\\word')
        path = Path(utils.create_proxy_extension(dict(url='http://example.com:3128', **credentials)))
        self.addCleanup(shutil.rmtree, path)
        manifest = json.loads((path / 'manifest.json').read_text())
        self.assertIn('webRequestAuthProvider', manifest['permissions'])
        script = """
        let listener;
        const chrome = {proxy:{settings:{set(){}}}, webRequest:{onAuthRequired:{
            addListener(fn, filter, flags) {
                if (!flags.includes('asyncBlocking')) throw Error('incorrect callback mode');
                listener = fn;
            }
        }}};
        """ + (path / 'background.js').read_text() + """
        for (const [isProxy, host, port] of [[false,'example.com',3128],
                [true,'other.example',3128], [true,'example.com',80], [true,'example.com',3128]]) {
            listener({isProxy, challenger:{host,port}}, result => console.log(JSON.stringify(result)));
        }
        """
        out = subprocess.run(['node', '-'], input=script, text=True, capture_output=True,
                             check=True, timeout=10)
        self.assertEqual([json.loads(line) for line in out.stdout.splitlines()],
                         [{}, {}, {}, {'authCredentials': credentials}])

#!/usr/bin/env python3
"""Exercise root window pins and IPSW cache repair with local inputs."""
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from unixnu import ipsw, userdata
from unixnu.util import Error


def digest(data):
    return hashlib.sha256(data).hexdigest()


class RootInputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.os = b'O' * 4096
        self.system = b'S' * 4096
        archive = zipfile.ZipFile(io.BytesIO(), 'w')
        self.addCleanup(archive.close)
        archive.writestr('os.dmg', self.os)
        archive.writestr('system.dmg', self.system)
        members = {'OS': 'os.dmg', 'Cryptex1,SystemOS': 'system.dmg'}
        self.source = ipsw.Ipsw.__new__(ipsw.Ipsw)
        self.source.identity = {'Manifest': {key: {'Info': {'Path': path}} for key, path in members.items()}}
        self.source.zip = archive
        self.source.cache = self.work / 'cache'
        self.source.config = {'sha256': {'os.dmg': digest(self.os), 'system.dmg': digest(self.system)}}
        self.source.remote = False
        self.root = {'os_image_sha256': digest(self.os), 'systemos_image_sha256': digest(self.system)}
        self.ctx = SimpleNamespace(work=self.work, args=SimpleNamespace(object=[]), board={
            'root': self.root, 'userdata': {'first_lba': 0, 'last_lba': 4095,
                'windows': [{'name': 'OS', 'component': 'OS'}, {'name': 'SystemOS', 'component': 'Cryptex1,SystemOS'}]}})

    def build(self):
        with patch.object(userdata, 'Ipsw', return_value=self.source), patch.object(userdata.platform, 'system', return_value='Linux'):
            return userdata.build(self.ctx)

    def test_pinned_windows_preserve_previous_build_on_mismatch(self):
        image = self.build()
        report = image.with_suffix('.json')
        before = image.read_bytes(), report.read_bytes()
        with image.open('rb') as handle:
            for window, expected in zip(json.loads(report.read_text())['windows'], (self.os, self.system)):
                handle.seek(window['offset'])
                self.assertEqual(handle.read(window['size']), expected)
        for key in self.root:
            with self.subTest(key=key), patch.dict(self.root, {key: digest(b'wrong volume')}):
                with self.assertRaisesRegex(Error, 'raw image SHA-256'):
                    self.build()
                self.assertEqual((image.read_bytes(), report.read_bytes()), before)
        # Older profiles only have volume UUIDs. Keep their existing layout.
        self.root.clear()
        self.assertEqual(self.build().read_bytes(), before[0])

    def test_pinned_member_repairs_same_size_corruption_and_missing_receipt(self):
        image = self.source.extract('OS')
        receipt = image.with_suffix('.dmg.json')
        image.write_bytes(self.system)
        self.assertEqual(self.source.extract('OS').read_bytes(), self.os)
        with patch.object(self.source.zip, 'open', side_effect=AssertionError('verified file was re-extracted')):
            receipt.unlink()
            self.source.extract('OS')
            receipt.write_bytes(b'{')
            self.source.extract('OS')
        self.assertEqual(json.loads(receipt.read_text())['sha256'], digest(self.os))
        with patch.dict(self.source.config['sha256'], {'os.dmg': digest(b'wrong pin')}):
            with self.assertRaisesRegex(Error, 'pinned sha256'):
                self.source.extract('OS')
        self.assertEqual(image.read_bytes(), self.os)

    def test_concurrent_builds_publish_matching_image_and_report(self):
        self.build()
        contexts = []
        for index in range(2):
            obj = self.work / f'object{index}'
            obj.write_bytes(bytes([index + 1]) * 4096)
            contexts.append(SimpleNamespace(work=self.work, board=self.ctx.board,
                                            args=SimpleNamespace(object=[f'policy={obj}'])))
        with patch.object(userdata, 'Ipsw', return_value=self.source), patch.object(userdata.platform, 'system', return_value='Linux'), \
                ThreadPoolExecutor(2) as workers:
            list(workers.map(userdata.build, contexts))
        _, image, report = userdata.paths(self.ctx)
        contents = image.read_bytes()
        result = json.loads(report.read_text())
        self.assertEqual(digest(contents), result['image_sha256'])
        entry, = result['objects']
        self.assertEqual(digest(contents[entry['offset']:entry['offset'] + entry['size']]), entry['sha256'])

    def test_decrypted_cache_rechecks_actual_bytes(self):
        encrypted = self.work / 'system.dmg.aea'
        encrypted.write_bytes(b'archive')
        encrypted.with_suffix('.aea.json').write_text(json.dumps({'sha256': digest(b'archive'), 'member': encrypted.name}))

        def decode(command, **kwargs):
            output = Path(command[command.index('--output') + 1]) / 'system.dmg'
            output.write_bytes(self.system)
            return subprocess.CompletedProcess(command, 0)

        with patch.object(ipsw.platform, 'system', return_value='Linux'), patch.object(ipsw, 'tool', return_value='ipsw'), \
                patch.object(ipsw.subprocess, 'run', side_effect=decode) as decoder:
            out = ipsw.decrypt_aea(encrypted)
            self.assertEqual(ipsw.decrypt_aea(encrypted), out)
            decoder.assert_called_once()
            out.write_bytes(self.os)
            self.assertEqual(ipsw.decrypt_aea(encrypted).read_bytes(), self.system)
            self.assertEqual(decoder.call_count, 2)


if __name__ == '__main__':
    unittest.main()

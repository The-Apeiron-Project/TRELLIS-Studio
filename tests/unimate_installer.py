"""Focused local qualification of the optional UniMate installer."""

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))
sys.path.insert(0, str(ROOT))

from install_unimate import ensure_source, install, provision_file
from unimate_runtime import MODEL_FILES, UPSTREAM


def descriptor(path):
    return {'filename': path.name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'bytes': path.stat().st_size}


class Installer(unittest.TestCase):
    def test_model_pins_match_runtime(self):
        manifest = json.loads((ROOT / 'installer/unimate-manifest.json').read_text())
        expected = {'models/unimate/' + entry['path']: (entry['bytes'], entry['sha256']) for entry in manifest['models']}
        self.assertEqual(expected, MODEL_FILES)
        self.assertEqual(manifest['source_revision'], UPSTREAM)
        self.assertEqual(manifest['license'], 'CC BY-NC 4.0')
        deps = json.loads((ROOT / 'installer/requirements-unimate.lock.json').read_text())
        self.assertTrue(all(entry['url'].startswith('https://files.pythonhosted.org/') for entry in deps['wheels']))
        self.assertEqual(len({entry['name'] for entry in deps['wheels']}), len(deps['wheels']))

    def test_offline_reuses_only_verified_bytes(self):
        with TemporaryDirectory() as temporary:
            target = Path(temporary) / 'missing.json'
            payload = b'{"fixture": true}'
            entry = {'filename': target.name, 'bytes': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}
            with self.assertRaisesRegex(RuntimeError, 'Offline setup'):
                provision_file(entry, target, offline=True)
            staged = target.parent / (entry['sha256'] + '-' + target.name)
            staged.write_bytes(payload)
            self.assertTrue(provision_file(entry, target, offline=True))
            self.assertFalse(provision_file(entry, target, offline=True))
            self.assertFalse(staged.exists())
            target.write_bytes(b'private changes')
            with self.assertRaisesRegex(RuntimeError, 'preserved'):
                provision_file(entry, target, offline=True)
            self.assertEqual(target.read_bytes(), b'private changes')

    def test_missing_archive_member_is_repaired_preserving_neighbors(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / 'cache'
            cache.mkdir()
            archive = cache / 'sample.zip'
            with ZipFile(archive, 'w') as stream:
                stream.writestr('source/file.txt', 'fixture')
                stream.writestr('source/neighbor.txt', 'stable')
            payload = archive.read_bytes()
            entry = {**descriptor(archive), 'name': 'Sampler', 'revision': 'fixture',
                     'kind': 'zip', 'strip_root': True}
            self.assertTrue(ensure_source(root, cache, entry, offline=True))
            missing = root / 'Sampler/file.txt'
            missing.unlink()
            archive.write_bytes(payload)
            self.assertTrue(ensure_source(root, cache, entry, offline=True))
            self.assertEqual(missing.read_text(), 'fixture')
            self.assertEqual((root / 'Sampler/neighbor.txt').read_text(), 'stable')

    def test_consent_precedes_mutations(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'app.py').touch()
            with self.assertRaisesRegex(ValueError, 'accept-model-licenses'):
                install(root, 'Ubuntu-22.04', False)
            self.assertEqual({file.name for file in root.iterdir()}, {'app.py'})


if __name__ == '__main__':
    unittest.main()

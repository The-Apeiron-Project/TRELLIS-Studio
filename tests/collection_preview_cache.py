"""Keep both Collection images available while an existing thumbnail is upgraded."""
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collection_preview import MODES, missing_previews, preview_archive, preview_image, preview_record, revision_for, save_preview


def webp(color):
    encoded = BytesIO()
    Image.new('RGB', (2, 2), color).save(encoded, 'WEBP', lossless=True)
    return encoded.getvalue()


class CollectionPreviewMigration(unittest.TestCase):
    def test_current_glb_keeps_its_textured_and_clay_pair_through_upgrade(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            folder = root / 'outputs' / ('a' * 32)
            cache = root / 'cache'
            folder.mkdir(parents=True)
            model = folder / 'model.glb'
            model.write_bytes(b'mesh')
            (folder / 'status.json').write_text('{"state":"done"}')
            v1 = revision_for(folder)
            old = [webp('red'), webp('gray')]
            self.assertTrue(save_preview(cache, folder, v1, preview_archive(old)))

            (folder / 'input.png').write_bytes(b'reference')
            v2 = revision_for(folder)
            self.assertNotEqual(v1, v2)
            workspaces = [('owner', folder.parent, root / 'trash', cache)]
            self.assertEqual([item[3] for item in missing_previews(workspaces, {})], [v2])
            new = [webp('green'), webp('white')]
            archive = preview_archive(new, front_yaw=90)
            with patch.object(Path, 'replace', side_effect=OSError('Publication interrupted')):
                with self.assertRaises(OSError):
                    save_preview(cache, folder, v2, archive)
            before = preview_record(cache, folder)
            for mode, original in zip(MODES, old):
                self.assertIn(f'/{v1}/', before[mode + '_url'])
                self.assertEqual(preview_image(cache, folder, v1, mode), original)
                self.assertIsNone(preview_image(cache, folder, v2, mode))

            self.assertTrue(save_preview(cache, folder, v2, archive))
            after = preview_record(cache, folder)
            self.assertEqual(after['front_yaw'], 90)
            for mode, original, updated in zip(MODES, old, new):
                self.assertIn(f'/{v2}/', after[mode + '_url'])
                self.assertEqual(preview_image(cache, folder, v2, mode), updated)
                self.assertEqual(preview_image(cache, folder, v1, mode), original)
            self.assertEqual(list(missing_previews(workspaces, {})), [])

            model.write_bytes(b'a different mesh')
            self.assertIsNone(preview_record(cache, folder))
            for mode in MODES:
                self.assertIsNone(preview_image(cache, folder, v1, mode))
                self.assertIsNone(preview_image(cache, folder, v2, mode))


if __name__ == '__main__':
    unittest.main()

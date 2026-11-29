"""Verify shared Creature preset catalogue metadata against the shipped GLBs."""
from pathlib import Path
import sys
import unittest

import numpy as np
from fastapi import FastAPI, HTTPException, Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from creature_preset_catalogue import install
from glb_data import accessor, read


class CreaturePresetCatalogue(unittest.TestCase):
    def test_assets_cover_the_catalogue_and_serve_both_api_versions(self):
        expected = {
            'quadruped_walk': ('quadruped', 'Quadruped walk', 4., '_rootJoint'),
            'quadruped_trot': ('quadruped', 'Quadruped trot', 4., '_rootJoint'),
            'quadruped_alert': ('quadruped', 'Quadruped alert', 4., '_rootJoint'),
            'quadruped_walk_stop': ('quadruped', 'Quadruped walk and stop', 5., '_rootJoint'),
            'bird_flight': ('bird', 'Bird flight', 3., 'bone_0'),
            'bird_glide': ('bird', 'Bird glide', 4., 'bone_0'),
            'bird_flap_glide': ('bird', 'Bird flap and glide', 5., 'bone_0'),
            'dragon_flap_glide': ('dragon', 'Dragon flap and glide', 5., 'Pelvis'),
            'centaur_walk': ('centaur', 'Centaur walk', 4., 'Pelvis'),
            'swim': ('jellyfish', 'Creature swim', 4., 'Bell'),
            'jellyfish_pulse': ('jellyfish', 'Jellyfish slow pulse', 6., 'Bell'),
            'jellyfish_turn': ('jellyfish', 'Jellyfish turning swim', 5., 'Bell'),
            'serpentine': ('serpentine', 'Creature serpentine wave', 4., 'Serpent head'),
            'serpent_straight': ('serpentine', 'Serpent straight crawl', 4., 'Serpent head'),
            'serpent_slither': ('serpentine', 'Serpent S-slither', 4., 'Serpent head'),
            'fish_swim': ('fish', 'Fish swim', 4., 'Fish body'),
            'hexapod_walk': ('hexapod', 'Hexapod tripod walk', 4., 'Thorax'),
        }
        app = FastAPI()
        install(app, ROOT)
        endpoints = {route.path: route.endpoint for route in app.routes}
        for base in ('/api/creature-presets', '/api/v1/creature-presets'):
            request = Request({'type': 'http', 'path': base, 'headers': [], 'server': ('localhost', 80)})
            cards = endpoints[base](request)['presets']
            self.assertEqual(len(cards), len(expected))
            self.assertEqual(set(card['id'] for card in cards), expected.keys())
            assets = {}
            preview_endpoint = endpoints[f'{base}/previews/{{filename}}']
            for card in cards:
                family, name, seconds, root = expected[card['id']]
                with self.subTest(route=base, preset=card['id']):
                    self.assertEqual((card['family'], card['clip_name'], card['duration_s'], card['preview_root']),
                                     (family, name, seconds, root))
                    self.assertEqual(card['loop'], card['id'] not in {'quadruped_walk_stop', 'bird_flap_glide', 'dragon_flap_glide', 'jellyfish_turn'})
                    self.assertTrue(card['description'].strip())
                    self.assertTrue(card['preview_url'].startswith(f'{base}/previews/{family}.glb?v='))
                    if family not in assets:
                        path = ROOT / 'animations' / 'creature-previews' / f'{family}.glb'
                        asset = preview_endpoint(path.name)
                        self.assertEqual(asset.media_type, 'model/gltf-binary')
                        self.assertEqual(asset.path, path)
                        self.assertLess(path.stat().st_size, 1024**2)
                        assets[family] = read(path)
                    data, binary = assets[family]
                    [clip] = [clip for clip in data['animations'] if clip['name'] == name]
                    for sampler in clip['samplers']:
                        times = accessor(data, binary, sampler['input']).ravel()
                        self.assertAlmostEqual(float(times[0]), 0.)
                        self.assertAlmostEqual(float(times[-1]), seconds)
                        self.assertTrue(np.all(np.diff(times) > 0))
            with self.assertRaises(HTTPException) as error:
                preview_endpoint('unknown.glb')
            self.assertEqual(error.exception.status_code, 404)



if __name__ == '__main__':
    unittest.main()

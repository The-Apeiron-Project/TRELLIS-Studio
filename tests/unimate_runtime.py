"""CPU checks for native UniMate contract and exact glTF conversion."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import hashlib
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from unimate_rig import creature_plan, encode, facing_from_pair, rest_rig, validate_conditioning_names
from unimate_runtime import checked_manifest, installation_root, verify_models


class NativeUniMate(unittest.TestCase):
    def test_shared_installation_verifies_the_configured_weights(self):
        with TemporaryDirectory() as folder:
            checkout = Path(folder) / 'worktree'
            home = Path(folder) / 'installed'
            home.mkdir()
            data = b'pinned component'
            (home / 'weights').write_bytes(data)
            files = {'weights': (len(data), hashlib.sha256(data).hexdigest())}
            with patch.dict(os.environ, TRELLIS_UNIMATE_HOME=''):
                self.assertEqual(installation_root(checkout), checkout)
            with patch.dict(os.environ, TRELLIS_UNIMATE_HOME='relative'):
                with self.assertRaisesRegex(ValueError, 'absolute'):
                    installation_root(checkout)
            with patch.dict(os.environ, TRELLIS_UNIMATE_HOME=str(home)), patch('unimate_runtime.MODEL_FILES', files):
                self.assertEqual(installation_root(checkout), home)
                verify_models(checkout)
                (home / 'weights').write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'pinned'):
                    verify_models(checkout)

    def sample(self):
        parents = [-1, 0, 0, 0, 3]
        offsets = np.array([[0., .5, 0.], [-.25, -.5, 0.], [.25, -.5, 0.], [0., .3, 0.], [0., .2, .1]])
        names = ['hip', 'left_support', 'right_support', 'spine', 'head']
        nodes = [{'translation': offset.tolist(), 'name': name} for name, offset in zip(names, offsets)]
        for child, parent in enumerate(parents[1:], 1):
            nodes[parent].setdefault('children', []).append(child)
        nodes.append({'mesh': 0, 'skin': 0})
        document = {'nodes': nodes, 'skins': [{'joints': list(range(len(names)))}], 'meshes': [{}]}
        motion = np.zeros((60, len(names), 12))
        motion[:, :, 3:9] = np.array([1, 0, 0, 0, 1, 0])
        motion[:, 0, 1] = offsets[0, 1]
        motion[:, 0, 11] = .02
        return document, motion, {'parents': parents, 'tpos_offsets': offsets, 'joint_names': names}

    def test_preserves_complete_motion_basis(self):
        document, motion, condition = self.sample()
        rotations, root, translation, report = encode(document, motion, condition)
        self.assertEqual(root, 0)
        self.assertEqual(len(rotations), len(document['skins'][0]['joints']))
        np.testing.assert_allclose(rotations[0][-1], [0, 0, 0, 1], atol=1e-6)
        np.testing.assert_allclose(translation[-1], [0, .5, 1.18], atol=1e-6)
        self.assertLess(report['pose_error_m'], 1e-6)

    def test_rejects_wrong_joints_or_parentage(self):
        document, motion, condition = self.sample()
        with self.assertRaisesRegex(ValueError, '60 finite poses'):
            encode(document, motion[:-1], condition)
        with self.assertRaisesRegex(ValueError, 'parent chains differ'):
            encode(document, motion, {**condition, 'parents': [-1, 0, 0, 0, 2]})
        document['nodes'][2]['name'] = document['nodes'][1]['name']
        with self.assertRaisesRegex(ValueError, 'distinct joint names'):
            rest_rig(document)

    def test_paired_direction_and_no_degenerate_facing(self):
        heads = {0: np.array([-.5, 0., 0.]), 1: np.array([.5, 0., 0.]), 2: np.array([-.5, 1., 0.])}
        np.testing.assert_array_equal(facing_from_pair(heads, 0, 1), [0, 0, 1])
        np.testing.assert_array_equal(facing_from_pair(heads, 0, 2), [0, 0, 0])

    def test_dragon_conditioning_keeps_wings_separate_from_four_legs(self):
        legs = {'hind_right': [1, 2], 'hind_left': [3, 4], 'front_right': [5, 6], 'front_left': [7, 8]}
        wings = {'right': [9, 10], 'left': [11, 12]}
        points = {0: [0, 1, 0], 13: [0, .8, -.5], 14: [0, .8, -1.5], 15: [-2, 1.5, -.5]}
        parents = {0: None, 13: 0, 14: 13, 15: 9}
        for role, (start, end) in {**legs, **wings}.items():
            x = -1 if 'right' in role else 1
            z = -0.5 if 'hind' in role else 0.5
            points[start] = [x, 1, z]
            points[end] = [x * 2, 2 if role in wings else 0, z]
            parents[start], parents[end] = 0, start
        names = {i: f'joint_{i}' for i in points}
        report = dict(family='dragon', status='detected', forward=[0, 0, 1], legs=legs, wings=wings, tail=[13, 14])
        with patch('unimate_rig.detect_creature_glb', return_value=report):
            family, right, left, forward, labels = creature_plan(
                {}, names, parents, {i: np.array(v) for i, v in points.items()}, 0, None)
        self.assertEqual(family, 'dragon')
        self.assertIn((right, left), [(1, 3), (5, 7)])
        np.testing.assert_array_equal(forward, [0, 0, 1])
        self.assertEqual([labels[names[i]] for i in [1, 3, 5, 7, 9, 12, 13, 14, 15]],
                         ['Right Thigh', 'Left Thigh', 'Right Upper Arm', 'Left Upper Arm',
                          'Right Wing', 'Left Wing End', 'Tail', 'Tail End', 'Right Wing End'])

    def test_centaur_conditioning_distinguishes_hooves_from_hands(self):
        legs = {'front_left': [1, 2], 'front_right': [3, 4], 'hind_left': [5, 6], 'hind_right': [7, 8]}
        arms = {'left': [13, 14, 15, 16, 17], 'right': [20, 21, 22]}
        torso = [0, 9, 10, 11]
        head = 12
        parents = {0: None, 18: 16, 19: 18, 23: 12, 24: 0, 25: 24}
        for chain in [*legs.values(), torso[1:] + [head], *arms.values()]:
            parents[chain[0]] = 10 if chain in arms.values() else 0
            parents.update({b: a for a, b in zip(chain, chain[1:])})
        names = {i: f'joint_{i}' for i in parents}
        points = {i: np.zeros(3) for i in parents}
        for role, (origin, tip) in legs.items():
            side = 1 if role.endswith('left') else -1
            end = 1 if role.startswith('front') else -1
            points[origin] = np.array([side, 1, end])
            points[tip] = np.array([side, 0, end])
        report = dict(family='centaur', status='detected', forward=[0, 0, 1], legs=legs, arms=arms,
                      torso=torso, head=head, tail=[24, 25])
        with patch('unimate_rig.detect_creature_glb', return_value=report):
            family, _, _, _, labels = creature_plan({}, names, parents, points, 0, None)
        self.assertEqual(family, 'centaur')
        self.assertEqual([labels[names[i]] for i in [0, 2, 4, 6, 8, 10, 11, 12, 16, 17, 18, 19, 22, 23, 25]],
                         ['Hips', 'Left Front Hoof', 'Right Front Hoof', 'Left Rear Hoof', 'Right Rear Hoof',
                          'Chest', 'Neck', 'Head', 'Left Hand', 'Left Finger End', 'Left Finger',
                          'Left Finger End', 'Right Hand', 'Head End', 'Tail End'])

    def test_only_verified_root_prefix_may_be_omitted(self):
        document, motion, condition = self.sample()
        original_position = [0., .2, 0.]
        document['nodes'].append({'name': 'controller', 'translation': original_position, 'children': [0]})
        document['skins'][0]['joints'].append(6)
        rotations, root, translation, report = encode(document, motion, condition, ['controller'])
        self.assertEqual(root, 6)
        self.assertEqual(len(rotations), 5)
        self.assertEqual(report['joints'], 6)
        np.testing.assert_allclose(translation[0], original_position, atol=1e-6)
        np.testing.assert_allclose(translation[-1], [0., .2, 1.18], atol=1e-6)
        with self.assertRaisesRegex(ValueError, 'original rig'):
            validate_conditioning_names(['controller', 'hip', 'head'], ['controller', 'head'], ['controller'])

    def test_exact_prompt_and_fixed_sampling(self):
        request = {'prompt': 'marche puis s’arrête', 'seed': 42, 'clip_name': 'UniMate · Test', 'frames': 60}
        self.assertEqual(checked_manifest(request), ('marche puis s’arrête', 42, 'UniMate · Test'))
        self.assertEqual(checked_manifest({**request, 'prompt': 'A' * 1000})[0], 'A' * 1000)
        with self.assertRaisesRegex(ValueError, '60 poses'):
            checked_manifest({**request, 'frames': 90})
        with self.assertRaisesRegex(ValueError, 'seed'):
            checked_manifest({**request, 'seed': True})


if __name__ == '__main__':
    unittest.main()

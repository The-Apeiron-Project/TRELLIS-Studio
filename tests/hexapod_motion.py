"""Check the emitted tripod gait against the six skinned foot surfaces."""
from pathlib import Path
import sys
import unittest

import numpy as np
from scipy.spatial.transform import Rotation, Slerp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from creature_motion_edit import Rig, _continuous
from generated_motion import append_access
from glb_data import accessor, read
from hexapod_motion import hexapod_plan, solve_hexapod


DEMO = ROOT / 'animations/creature-previews'


def body_variant(stretch, yaw, unnamed, claws=0):
    data, original = read(DEMO/'hexapod.glb')
    binary = bytearray(original)
    for primitive in data['meshes'][0]['primitives']:
        attrs = primitive['attributes']
        points = accessor(data, binary, attrs['POSITION']) * stretch
        attrs['POSITION'] = append_access(data, binary, points, 'VEC3')
    skin = data['skins'][0]
    bind = accessor(data, binary, skin['inverseBindMatrices']).copy()
    bind[:, 12:15] *= stretch
    matrices = list(bind)
    for slot, j in enumerate(list(skin['joints'])):
        node = data['nodes'][j]
        node['translation'] = (np.asarray(node['translation']) * stretch).tolist()
        if node['name'].endswith('tarsus'):
            for k in range(claws):
                offset = np.array([0.012*(1-2*k), -.006, .018]) * stretch
                index = len(data['nodes'])
                data['nodes'].append(dict(name=f'End_{index}', translation=offset.tolist()))
                skin['joints'].append(index)
                node.setdefault('children', []).append(index)
                inverse = bind[slot].copy()
                inverse[12:15] -= offset
                matrices.append(inverse)
        if unnamed:
            node['name'] = f'Joint_{j:02}'
    skin['inverseBindMatrices'] = append_access(data, binary, matrices, 'MAT4')
    wrapper = data['nodes'][data['scenes'][0]['nodes'][0]]
    wrapper['rotation'] = Rotation.from_euler('y', yaw, degrees=True).as_quat().tolist()
    wrapper['translation'] = [2.1, .4, -1.1]
    return Rig(data, binary), data, binary


def feet_at_keys_and_subframes(rig, plan, time, rotations, root_track):
    sample = np.linspace(0, time[-1], (len(time) - 1)*3 + 1)
    world = {}
    for j in rig.order:
        local = np.broadcast_to(rig.local[j], (len(sample), 4, 4)).copy()
        if j in rotations:
            q = Slerp(time, Rotation.from_quat(rotations[j]))(sample).as_matrix()
            local[:, :3, :3] = q * np.linalg.norm(rig.local[j][:3, :3], axis=0)
        if j == rig.root:
            local[:, :3, 3] = np.column_stack([np.interp(sample, time, x) for x in root_track.T])
        parent = rig.parents.get(j)
        world[j] = world[parent] @ local if parent is not None else local
    ibm = plan.inverse_bind
    palette = np.stack([world[j] for j in rig.joints], axis=1) @ ibm
    soles = {leg.role: np.einsum('tkpij,kj,kp->tki', palette[:, leg.sample_indices, :3],
                                 leg.sample_points, leg.sample_weights) for leg in plan.legs}
    return sample, soles


class HexapodMotion(unittest.TestCase):
    def test_skin_contacts_on_different_body_proportions_and_headings(self):
        for stretch, yaw, unnamed, claws in (([1, 1, 1], -42, False, 0),
                                             ([.80, 1.18, 1.26], 72, True, 1),
                                             ([1.20, .88, .92], -115, True, 2)):
            with self.subTest(stretch=stretch):
                rig, data, binary = body_variant(stretch, yaw, unnamed, claws)
                plan = hexapod_plan(rig, data, binary)
                np.testing.assert_allclose(plan.forward, Rotation.from_euler('y', yaw, degrees=True).apply([0, 0, 1]),
                                           atol=1e-6)
                time = np.linspace(0., 4., 121)
                rotations, translations, scales, info = solve_hexapod(rig, plan, time, dict(cycles=2, amplitude=1.),
                                                                       _continuous)
                self.assertFalse(scales)
                self.assertGreater(info['travel_m'], .45)
                sample, feet = feet_at_keys_and_subframes(rig, plan, time, rotations, translations[rig.root])
                ground = plan.ground
                self.assertEqual(len(feet), 6)
                contact_counts = np.zeros(len(sample), dtype=int)
                for role, points in feet.items():
                    y = points[:, :, 1].min(axis=1)
                    self.assertGreaterEqual(y.min(), ground - .00035)
                    self.assertGreater(y.max() - ground, .04)
                    contact_counts += np.abs(y - ground) < .001
                    offset = 0 if role in ('front_left', 'middle_right', 'hind_left') else .5
                    cycle = (sample*.5 + offset) % 1.
                    for begin in np.flatnonzero(np.r_[True, np.diff(cycle) < 0]):
                        mask = (sample >= sample[begin]) & (sample < sample[begin]+2) & (cycle <= .59)
                        # A phase offset can start the first contact near its end.
                        mask &= np.floor(sample*.5+offset) == np.floor(sample[begin]*.5+offset)
                        if mask.any():
                            self.assertLess(np.abs(y[mask]-ground).max(), .00035)
                            drift = points[mask] - points[mask][0]
                            self.assertLess(np.linalg.norm(drift[:, :, [0, 2]], axis=2).max(), .0005)
                    np.testing.assert_allclose(points[-1]-points[0],
                                               np.broadcast_to(info['travel_m']*plan.forward, points[0].shape),
                                               atol=3e-6)
                self.assertEqual(contact_counts.min(), 3)
                self.assertEqual(contact_counts.max(), 6)

    def test_six_feet_and_independent_head_evidence_are_required(self):
        for family in ('bird', 'quadruped', 'jellyfish', 'serpentine'):
            data, binary = read(DEMO/(family+'.glb'))
            with self.assertRaises(ValueError):
                hexapod_plan(Rig(data, binary), data, binary)
        rig, data, binary = body_variant([1., 1., 1.], 25, False)
        # Drooping antennae must never compensate for missing legs.
        for j in rig.joints:
            if rig.names[j].startswith('L Middle'):
                data['nodes'][j]['name'] = 'Wing '+str(j)
        with self.assertRaisesRegex(ValueError, 'exactly six'):
            hexapod_plan(Rig(data, binary), data, binary)
        rig, data, binary = body_variant([1., 1., 1.], 25, True)
        for j in rig.joints:
            if rig.parent[j] is not None and rig.parent[rig.parent[j]] == 2:
                data['nodes'][j]['translation'][2] = -.36
        with self.assertRaisesRegex(ValueError, 'forward feelers'):
            hexapod_plan(Rig(data, binary), data, binary)


if __name__ == '__main__':
    unittest.main()

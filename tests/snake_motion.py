"""Verify forward travel, skin contacts and orientation on head- and tail-rooted snakes."""
from pathlib import Path
import sys
import unittest

import numpy as np
from scipy.spatial.transform import Rotation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from creature_motion_edit import Rig, _continuous
from generated_motion import append_access
from glb_data import accessor, read
from snake_motion import snake_plan, solve_snake


def tail_rooted_body(*, tapered=True):
    # A second morphology with a raised head and a long fine tail. Neither end
    # is named, and the 8 joints run from tail to head inside a rotated model.
    knots = np.array([0., .09, .27, .46, .59, .71, .87, 1.])
    centres = np.column_stack((.05*np.sin(knots*np.pi), .10+.03*knots**4, knots))
    nodes = []
    for i, p in enumerate(centres):
        node = {'name': f'Joint {i}', 'translation': (p-centres[i-1] if i else p).tolist()}
        if i+1 < len(knots):
            node['children'] = [i+1]
        nodes.append(node)
    mesh_index = len(nodes)
    nodes.append(dict(name='Body', mesh=0, skin=0))
    wrapper = len(nodes)
    nodes.append(dict(name='Asset', children=[0, mesh_index], scale=[1.7]*3,
                      rotation=Rotation.from_euler('y', -56, degrees=True).as_quat().tolist(),
                      translation=[.3, .4, -.7]))
    data = dict(asset={'version': '2.0'}, nodes=nodes, scene=0, scenes=[{'nodes': [wrapper]}],
                buffers=[{'byteLength': 0}], bufferViews=[], accessors=[])
    raw = bytearray()
    positions, indices, weights = [], [], []
    for u in np.linspace(0, 1, 85):
        segment = min(len(knots)-2, max(0, np.searchsorted(knots, u)-1))
        blend = (u-knots[segment]) / (knots[segment+1]-knots[segment])
        centre = (1-blend)*centres[segment] + blend*centres[segment+1]
        radius = (.012 + .067*u - .022*u**5) if tapered else .05
        for angle in np.linspace(0, 2*np.pi, 18, endpoint=False):
            positions.append(centre + radius * np.array([np.cos(angle), .75*np.sin(angle), 0.]))
            indices.append([segment, segment+1, 0, 0])
            weights.append([1-blend, blend, 0, 0])
    attrs = dict(POSITION=append_access(data, raw, positions, 'VEC3'),
                 WEIGHTS_0=append_access(data, raw, weights, 'VEC4'))
    raw_indices = np.asarray(indices, dtype='<u2').tobytes()
    view = len(data['bufferViews'])
    data['bufferViews'].append(dict(buffer=0, byteOffset=len(raw), byteLength=len(raw_indices)))
    raw.extend(raw_indices)
    attrs['JOINTS_0'] = len(data['accessors'])
    data['accessors'].append(dict(bufferView=view, componentType=5123, count=len(indices), type='VEC4'))
    inverse = np.tile(np.eye(4), (len(knots), 1, 1))
    inverse[:, :3, 3] = -centres
    bind = append_access(data, raw, inverse.transpose(0, 2, 1).reshape(-1, 16), 'MAT4')
    data['skins'] = [dict(joints=list(range(len(knots))), inverseBindMatrices=bind)]
    data['meshes'] = [dict(primitives=[dict(attributes=attrs, mode=0)])]
    return data, raw


def measure(data, binary, motion, duration=4., amplitude=1., cycles=2):
    rig = Rig(data, binary)
    plan = snake_plan(rig, data, binary)
    times = np.linspace(0, duration, round(duration*30)+1)
    options = dict(motion=motion, amplitude=amplitude, cycles=cycles)
    rotations, translations, scales, meta = solve_snake(rig, plan, times, options, _continuous)
    assert not scales
    primitive_rows = []
    for mesh in data['meshes']:
        for primitive in mesh['primitives']:
            attrs = primitive['attributes']
            pos = accessor(data, binary, attrs['POSITION'])
            primitive_rows.append((np.column_stack((pos, np.ones(len(pos)))),
                                   accessor(data, binary, attrs['JOINTS_0']),
                                   accessor(data, binary, attrs['WEIGHTS_0'])))
    positions, joints, weights = (np.concatenate(items) for items in zip(*primitive_rows))
    inverse = accessor(data, binary, data['skins'][0]['inverseBindMatrices']).reshape(-1, 4, 4).transpose(0, 2, 1)
    def skin(matrices):
        palette = np.stack([matrices[j] for j in rig.joints]) @ inverse
        return np.einsum('nkij,nj,nk->ni', palette[joints, :3], positions, weights)
    rest_y = skin(rig.world)[:, 1]
    heads, height_error, first, last = [], 0., None, None
    for frame in range(len(times)):
        world = {}
        for j in rig.order:
            loc = rig.local[j].copy()
            if j in rotations:
                loc[:3, :3] = Rotation.from_quat(rotations[j][frame]).as_matrix() * np.linalg.norm(loc[:3, :3], axis=0)
            if j in translations:
                loc[:3, 3] = translations[j][frame]
            parent = rig.parents.get(j)
            world[j] = world[parent] @ loc if parent is not None else loc
        deformed = skin(world)
        height_error = max(height_error, float(np.abs(deformed[:, 1] - rest_y).max()))
        if frame == 0:
            first = deformed
        last = deformed
        heads.append([world[j][:3, 3] for j in plan.chain])
    heads = np.array(heads)
    body_length = np.ptp(plan.station)
    net = last - first
    np.testing.assert_allclose(net, np.broadcast_to(meta['travel_m']*plan.forward, net.shape), atol=2e-6)
    assert height_error < 2e-6 and meta['travel_m'] > .005 * body_length
    velocity = np.diff(heads, axis=0) @ plan.forward / np.diff(times)[:, None]
    lengths = np.linalg.norm(np.diff(heads, axis=1), axis=-1)
    original = np.linalg.norm(np.diff([rig.heads[i] for i in plan.chain], axis=0), axis=-1)
    strain = (lengths / original) - 1.
    side = np.cross([0., 1., 0.], plan.forward)
    lateral = np.ptp(heads @ side, axis=0)
    assert velocity.min() > -2e-5
    if motion == 'serpent_straight':
        # The two samples straddling the support-phase boundaries may still move.
        minimum_hold = .25 - 2*cycles/(len(times)-1)
        assert np.all((np.abs(velocity) < .0001).mean(axis=0) >= minimum_hold - 1e-6) and lateral.max() < 1e-5
        assert strain.min() >= -.14 and strain.max() <= .14
    else:
        assert np.abs(strain).max() < 2e-6 and lateral.min() > .01 * body_length
    return dict(meta, max_height_change_m=height_error, min_speed_mps=float(velocity.min()),
                min_hold_fraction=float((np.abs(velocity)<.0001).mean(axis=0).min()),
                max_lateral_excursion_m=float(lateral.max()), min_axial_strain=float(strain.min()),
                max_axial_strain=float(strain.max()), vertices=len(positions), joints=len(plan.chain))


class SnakeMotionTests(unittest.TestCase):
    def test_bundled_and_generic_reversed_morphologies(self):
        for model in (read(ROOT/'animations/creature-previews/serpentine.glb'), tail_rooted_body()):
            for motion in ('serpent_straight', 'serpent_slither'):
                with self.subTest(motion=motion):
                    stats = measure(*model, motion)
                    self.assertEqual(stats['head_node'], 0 if stats['joints']==13 else 7)

    def test_ambiguous_facing_and_branched_body(self):
        document, binary = tail_rooted_body(tapered=False)
        with self.assertRaisesRegex(ValueError, 'head and tail'):
            snake_plan(Rig(document, binary), document, binary)
        document, binary = tail_rooted_body()
        document['nodes'][5]['children'] = [6, 7]
        del document['nodes'][6]['children']
        with self.assertRaisesRegex(ValueError, 'unbranched'):
            snake_plan(Rig(document, binary), document, binary)


if __name__ == '__main__':
    unittest.main()

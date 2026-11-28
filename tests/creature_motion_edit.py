"""CPU tests for procedural clips on unchanged existing skins and source assets."""
import base64
import copy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np
from scipy.spatial.transform import Rotation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from creature_motion_edit import (creature_motion_capabilities, validate_creature_motion_recipe,
                                  write_creature_clip)
from generated_motion import append_access, append_clip, gltf_rig, write_glb
from glb_data import accessor, read


def reject(callback):
    try:
        callback()
    except ValueError:
        return
    raise AssertionError('Unsupported creature motion was accepted')


def skeleton(kind):
    rows = [('root', None, [0, 1, 0])]
    if kind == 'quadruped_walk':
        rows.extend([('neck', 'root', [0, 1.14, .78]), ('head', 'neck', [0, 1.32, 1.02]),
                     ('tail', 'root', [0, 1.04, -.99])])
        for side, x in [('left', .4), ('right', -.4)]:
            for position, z in [('front', .70), ('hind', -.70)]:
                label = f'{position}_{side}'
                rows.extend([(label+'_hip', 'root', [x, .9, z]),
                             (label+'_knee', label+'_hip', [x, .48, z-.05]),
                             (label+'_paw', label+'_knee', [x, .10, z+.03])])
    elif kind == 'quadruped':
        for side in (-1, 1):
            for end in (-1, 1):
                name = f'leg_{side}_{end}'
                rows.extend([(name, 'root', [side*.4, .9, end*.7]),
                             (name+'_knee', name, [side*.4, .45, end*.7])])
    elif kind == 'winged':
        for side in (-1, 1):
            name = f'wing_{side}'
            rows.extend([(name, 'root', [side*.2, 1.1, 0]),
                         (name+'_outer', name, [side*.7, 1.1, .1])])
    elif kind == 'bird_flight':
        rows.extend([('neck', 'root', [0, 1.13, .24]), ('head', 'neck', [0, 1.37, .46]),
                     ('beak', 'head', [0, 1.30, .67]), ('tail', 'root', [0, .91, -.59])])
        for side in (-1, 1):
            wing, leg = f'wing_{side}', f'leg_{side}'
            rows.extend([(wing, 'root', [side*.23, 1.03, .03]),
                         (wing+'_bend', wing, [side*.69, 1.11, .02]),
                         (wing+'_tip', wing+'_bend', [side*1.15, 1.08, -.09]),
                         (leg, 'root', [side*.13, .56, -.01]),
                         (leg+'_ankle', leg, [side*.16, .36, .08])])
    elif kind == 'swim':
        rows.extend([('top', 'root', [0, 1.3, 0]), ('crown', 'top', [0, 1.6, 0])])
        for side in (-1, 1):
            name = f'lower_{side}'
            rows.extend([(name, 'root', [side*.05, .8, 0]),
                         (name+'_end', name, [side*.1, .4, .05])])
        rows.extend([('rim_a', 'root', [.25, .97, 0]), ('rim_b', 'root', [-.25, .97, 0]),
                     ('rim_c', 'root', [0, .97, .25])])
    else:
        rows = [('root', None, [0, .2, 0])]
        for index in range(6):
            rows.append((f'body_{index}', f'body_{index-1}' if index else 'root', [0, .2, (index+1)*.3]))
    return rows


def fixture(path, kind, *, rotated=False, scale=1., low_tail=False):
    rows = skeleton(kind)
    ids = {row[0]: index for index, row in enumerate(rows)}
    nodes = []
    for name, parent, head in rows:
        position = np.asarray(head) - np.asarray(rows[ids[parent]][2]) if parent else np.asarray(head)
        nodes.append(dict(name=name, translation=position.tolist()))
        if parent:
            nodes[ids[parent]].setdefault('children', []).append(ids[name])
    mesh_index = len(nodes)
    nodes.append(dict(name='surface', mesh=0, skin=0))
    wrapper = len(nodes)
    nodes.append(dict(name='asset transform', children=[0, mesh_index], scale=[scale]*3,
                      rotation=Rotation.from_euler('y', 37, degrees=True).as_quat().tolist() if rotated else [0, 0, 0, 1]))
    data = dict(asset={'version': '2.0'}, nodes=nodes, scene=0, scenes=[{'nodes': [wrapper]}],
                buffers=[{'byteLength': 0}], bufferViews=[], accessors=[])
    binary = bytearray()
    positions, joints = [], []
    for index, (name, _, head) in enumerate(rows):
        corners = ([0, -.10, 0], [.02, -.10, 0], [0, -.10, .026]) if name.endswith('_paw') else (
            [0, 0, 0], [.02, 0, 0], [0, .02, 0])
        if name == 'tail' and low_tail:
            head = [head[0], 0, head[2]]
        positions.extend((np.asarray(head) + corner).tolist() for corner in corners)
        joints.extend([[index, 0, 0, 0]]*3)
    attrs = {'POSITION': append_access(data, binary, positions, 'VEC3'),
             'NORMAL': append_access(data, binary, [[0, 0, 1]]*len(positions), 'VEC3'),
             'TEXCOORD_0': append_access(data, binary, [[0, 0], [1, 0], [0, 1]]*len(rows), 'VEC2'),
             'WEIGHTS_0': append_access(data, binary, [[1, 0, 0, 0]]*len(positions), 'VEC4')}
    assigned = np.asarray(joints, dtype='<u2')
    start, view = len(binary), len(data['bufferViews'])
    binary.extend(assigned.tobytes())
    data['bufferViews'].append(dict(buffer=0, byteOffset=start, byteLength=assigned.nbytes))
    attrs['JOINTS_0'] = len(data['accessors'])
    data['accessors'].append(dict(bufferView=view, componentType=5123, count=len(assigned), type='VEC4'))
    inverse = np.tile(np.eye(4), (len(rows), 1, 1))
    inverse[:, :3, 3] = -np.array([row[2] for row in rows])
    bind = append_access(data, binary, inverse.transpose(0, 2, 1).reshape(len(rows), 16), 'MAT4')
    data['skins'] = [dict(joints=list(range(len(rows))), inverseBindMatrices=bind)]
    data['meshes'] = [dict(primitives=[dict(attributes=attrs, material=0)])]
    # A valid opaque asset payload must remain untouched, including image bytes.
    png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX2kAAAAASUVORK5CYII=')
    view, start = len(data['bufferViews']), len(binary)
    binary.extend(png)
    data['bufferViews'].append(dict(buffer=0, byteOffset=start, byteLength=len(png)))
    data['images'] = [dict(bufferView=view, mimeType='image/png')]
    data['textures'] = [dict(source=0)]
    data['materials'] = [dict(name='Original PBR', pbrMetallicRoughness=dict(baseColorTexture={'index': 0}))]
    append_clip(data, binary, 'Original imported clip', [0, 1], {0: [[0, 0, 0, 1], [0, 0, 0, 1]]},
                [rows[0][2], rows[0][2]], 0, {'original': True})
    write_glb(path, data, binary)


def inspect_clip(source, target, expected, duration=4):
    before, old = read(source)
    data, binary = read(target)
    assert data['animations'][:-1] == before['animations']
    assert binary.startswith(old)
    for key in ('nodes', 'meshes', 'skins', 'materials', 'textures', 'images', 'scenes', 'scene'):
        assert data.get(key) == before.get(key), key
    clip = data['animations'][-1]
    assert clip['extras']['trellis_creature_motion']['effective_motion'] == expected
    moving = 0
    for channel in clip['channels']:
        sampler = clip['samplers'][channel['sampler']]
        times = accessor(data, binary, sampler['input']).ravel()
        values = accessor(data, binary, sampler['output'])
        assert np.all(np.diff(times) > 0) and times[0] == 0 and times[-1] == duration
        assert np.isfinite(values).all()
        if expected not in ('quadruped_walk', 'quadruped_trot') or channel['target']['path'] != 'translation':
            assert np.array_equal(values[0], values[-1])
        if channel['target']['path'] == 'rotation':
            assert np.allclose(np.linalg.norm(values, axis=1), 1, atol=1e-6)
            assert np.all(np.sum(values[1:]*values[:-1], axis=1) >= 0)
            moving += int(np.max(np.abs(values-values[:1])) > .001)
    assert moving > 0


def check_bell_pose(path):
    data, binary = read(path)
    clip = data['animations'][-1]
    attributes = data['meshes'][0]['primitives'][0]['attributes']
    points = accessor(data, binary, attributes['POSITION'])
    joints = accessor(data, binary, attributes['JOINTS_0'])[:, 0]
    _, _, rest, _, _ = gltf_rig(data)

    def pose(frame):
        animated = copy.deepcopy(data)
        for channel in clip['channels']:
            sampler = clip['samplers'][channel['sampler']]
            target = channel['target']
            animated['nodes'][target['node']][target['path']] = (
                accessor(data, binary, sampler['output'])[frame].tolist())
        _, _, posed, _, _ = gltf_rig(animated)
        # Remove rigid swimming drift but retain deformation from skinning.
        hub = posed[0]
        rotation = hub[:3, :3]/np.linalg.norm(hub[:3, :3], axis=0)
        vertices = np.empty_like(points)
        for joint in np.unique(joints):
            transform = posed[joint] @ np.linalg.inv(rest[joint])
            selected = joints == joint
            moved = points[selected] @ transform[:3, :3].T + transform[:3, 3]
            vertices[selected] = (moved - hub[:3, 3]) @ rotation
        return vertices

    opened, closed = pose(0), pose(16)
    bell_lip = joints == 0
    lower = joints == 4
    crown = joints == 2
    width = np.ptp(opened[bell_lip, 0])
    assert np.ptp(closed[bell_lip, 0]) < .8*width
    assert np.max(closed[crown, 1]) > np.max(opened[crown, 1]) + .02
    assert np.isclose(np.linalg.norm(closed[lower][1] - closed[lower][0]),
                      np.linalg.norm(opened[lower][1] - opened[lower][0]), atol=1e-6)
    assert np.allclose(opened, pose(60), atol=1e-6)


def check_planted_locomotion(path, report):
    data, binary = read(path)
    clip = data['animations'][-1]
    parents, _, rest, _, _ = gltf_rig(data)
    skin = data['skins'][0]
    inv = accessor(data, binary, skin['inverseBindMatrices']).reshape(-1, 4, 4).transpose(0, 2, 1)
    points = accessor(data, binary, data['meshes'][0]['primitives'][0]['attributes']['POSITION'])
    report_paws = report['contact_report']['paws']
    tracks = {(channel['target']['node'], channel['target']['path']):
              accessor(data, binary, clip['samplers'][channel['sampler']]['output'])
              for channel in clip['channels']}

    def pose(frame):
        animated = copy.deepcopy(data)
        for (node, attr), values in tracks.items():
            animated['nodes'][node][attr] = values[frame].tolist()
        return gltf_rig(animated)[2]

    first, end = [pose(frame) for frame in (0, 120)]
    root_motion = end[0][:3, 3] - first[0][:3, 3]
    np.testing.assert_allclose(root_motion, np.asarray(report['forward']) * report['travel_m'], atol=1e-6)

    def sole(joint_id, matrices):
        vertex = np.column_stack((points[joint_id * 3:joint_id * 3 + 3], np.ones(3)))
        return (vertex @ (matrices[joint_id] @ inv[joint_id]).T)[:, :3]

    gait = report['contact_report']
    if report['effective_motion'] == 'quadruped_trot':
        diagonals = [['front_left', 'hind_right'], ['front_right', 'hind_left']]
        assert gait['diagonal_pairs'] == diagonals and gait['active_feet_min'] == 0
        assert 0 < gait['suspension_samples'] <= gait['planned_suspension_samples']
        checks = zip(diagonals, ((3, 9), (18, 24)))
        airborne_pose = pose(14)
        for joints in report_paws.values():
            lifted = sole(joints['paw'], airborne_pose)[:, 1] - gait['ground_y_m']
            assert lifted.min() >= gait['suspension_clearance_m']
    else:
        # Hind-left is grounded over both samples of the four-beat walk.
        checks = [(['hind_left'], (0, 24))]
    for roles, (start, finish) in checks:
        start_pose, held = pose(start), pose(finish)
        for role in roles:
            joints = report_paws[role]
            pawn = sole(joints['paw'], start_pose)
            np.testing.assert_allclose(pawn, sole(joints['paw'], held), atol=1e-5)
            np.testing.assert_allclose(pawn[:, 1], gait['ground_y_m'], atol=1e-6)
            for child in (joints['hinge'], joints['paw']):
                up = parents[child]
                length = np.linalg.norm(rest[child][:3, 3] - rest[up][:3, 3])
                for matrices in (start_pose, held, end):
                    np.testing.assert_allclose(np.linalg.norm(matrices[child][:3, 3] - matrices[up][:3, 3]), length, atol=1e-6)


def main():
    for bad in ({'motion': []}, {'motion': 'none'}, {'amplitude': False}, {'amplitude': float('nan')},
                {'cycles': 2.0}, {'duration_s': 1}, {'travel_m': .1}, {'phase_lag': .2},
                {'name': 'TS_idle_2s'}, {'unknown': True}, {'name': '\n'}, {'amplitude': 10**400}):
        reject(lambda: validate_creature_motion_recipe(bad))
    with TemporaryDirectory(prefix='trellis-creature-tracks-') as temporary:
        root = Path(temporary)
        for motion, kind in [('test', 'serpentine'), ('quadruped', 'quadruped'), ('quadruped_walk', 'quadruped_walk'),
                             ('serpentine', 'serpentine'), ('winged', 'winged'),
                             ('bird_flight', 'bird_flight'), ('swim', 'swim')]:
            source, target = root/f'{motion}.glb', root/f'{motion}-animated.glb'
            fixture(source, kind)
            original = source.read_bytes()
            caps = creature_motion_capabilities(source)
            assert next(item for item in caps['motions'] if item['id'] == motion)['available'], caps
            recipe = dict(motion=motion, name='A named loop')
            if motion == 'swim':
                recipe['travel_m'] = .1
            report = write_creature_clip(source, target, recipe)
            assert report['effective_motion'] == motion and report['preservation']['asset_descriptors_identical']
            assert source.read_bytes() == original
            inspect_clip(source, target, motion, duration=report['duration_s'])
            if motion == 'swim':
                check_bell_pose(target)
            elif motion == 'quadruped_walk':
                assert caps['creature_family']['family'] == 'quadruped'
                assert report['root_motion'] == 'forward' and report['contact_report']['active_feet_min'] >= 2
                assert report['contact_report']['mesh_vertices_checked'] == 3 * len(skeleton(kind))
                assert report['contact_report']['max_mesh_penetration_m'] < 1e-4
                check_planted_locomotion(target, report)
                trot_defaults = next(item for item in caps['motions'] if item['id'] == 'quadruped_trot')
                assert trot_defaults['available'] and trot_defaults['defaults']['cycles'] == 4
                trotting = root / 'walk-plus-trot.glb'
                trot = write_creature_clip(target, trotting, {'motion': 'quadruped_trot'})
                assert trot['recipe']['cycles'] == 4 and trot['gait'] == 'trot'
                assert trot['travel_m'] > 2. * report['travel_m']
                inspect_clip(target, trotting, 'quadruped_trot')
                check_planted_locomotion(trotting, trot)
                slow = write_creature_clip(target, root / 'slow-trot.glb',
                    {'motion': 'quadruped_trot', 'duration_s': 12., 'cycles': 1, 'amplitude': .1})
                assert slow['contact_report']['active_feet_min'] == 2
                assert slow['contact_report']['suspension_samples'] == 0
            elif motion == 'quadruped':
                assert not next(item for item in caps['motions'] if item['id'] == 'quadruped_walk')['available']
            elif motion == 'bird_flight':
                assert caps['creature_family']['family'] == 'bird'
                assert report['duration_s'] == 3 and report['frames'] == 91 and report['cycles'] == 4
                assert report['flight'] == 'flapping' and report['animated_bones'] >= 7
                data, binary = read(target)
                clip = data['animations'][-1]
                channel, = (item for item in clip['channels'] if item['target']['path'] == 'translation')
                root_values = accessor(data, binary, clip['samplers'][channel['sampler']]['output'])
                assert np.array_equal(root_values[:, (0, 2)], np.zeros((91, 2)))
                assert np.ptp(root_values[:, 1]) > .05
            reject(lambda: write_creature_clip(target, root/f'{motion}-duplicate.glb', recipe))
            reject(lambda: write_creature_clip(source, source, recipe))
            named = root/f'{motion}-auto.glb'
            write_creature_clip(target, named, {'motion': motion})
            again = root/f'{motion}-auto2.glb'
            write_creature_clip(named, again, {'motion': motion})
            assert len({clip['name'] for clip in read(again)[0]['animations']}) == 4
        # Axis/rest conversion and metres of travel must respect the whole asset frame.
        source, output = root/'rotated-scaled.glb', root/'rotated-scaled-swim.glb'
        fixture(source, 'swim', rotated=True, scale=2)
        write_creature_clip(source, output, dict(motion='swim', travel_m=.12))
        inspect_clip(source, output, 'swim')
        source2, output2 = root/'rotated-scaled-walk.glb', root/'rotated-scaled-walk-edited.glb'
        fixture(source2, 'quadruped_walk', rotated=True, scale=2)
        report = write_creature_clip(source2, output2, {'motion': 'quadruped_walk'})
        inspect_clip(source2, output2, 'quadruped_walk')
        check_planted_locomotion(output2, report)
        low_tail = root / 'low-tail.glb'
        fixture(low_tail, 'quadruped_walk', low_tail=True)
        caps = creature_motion_capabilities(low_tail)
        assert caps['creature_family']['family'] == 'quadruped'
        assert not next(item for item in caps['motions'] if item['id'] == 'quadruped_walk')['available']
        reject(lambda: write_creature_clip(low_tail, root/'penetrating.glb', {'motion': 'quadruped_walk'}))
        data, binary = read(source)
        data['nodes'][-1]['scale'] = [1, 2, 1]
        write_glb(root/'nonuniform.glb', data, binary)
        assert not creature_motion_capabilities(root/'nonuniform.glb')['available']
        reject(lambda: write_creature_clip(root/'nonuniform.glb', root/'invalid.glb', {'motion': 'swim'}))
        reject(lambda: write_creature_clip(root/'serpentine.glb', root/'wrong-topology.glb', {'motion': 'swim'}))
    print('PASS: eight procedural motions, exact preservation, walk and trot sole contacts, diagonal support, '
          'suspension, root motion, no leg stretching, bird flight, bell contraction, looping poses and topology guards.')


if __name__ == '__main__':
    main()

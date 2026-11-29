"""CPU tests for procedural clips on unchanged existing skins and source assets."""
import base64
import copy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np
from scipy.spatial.transform import Rotation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from creature_motion_edit import (ONE_SHOT_MOTIONS, _glide_wing_spread, creature_motion_capabilities,
                                  preview_creature_clip, validate_creature_motion_recipe, write_creature_clip)
from creature_rig import CREATURE_MOTIONS, GLB_CREATURE_MOTIONS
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
    elif kind == 'perched_bird':
        rows = [('pelvis', None, [0., .44, 0.]), ('chest', 'pelvis', [0., .77, .15]),
                ('neck', 'chest', [0., .84, .17]), ('head', 'neck', [0., .97, .24]),
                ('beak', 'head', [0., .92, .33])]
        for sign in (-1, 1):
            for parent, key, points in (
                ('chest', 'wing', [(.08,.76,.15), (.20,.78,.10), (.32,.85,.09), (.48,.68,.04), (.51,.32,.01)]),
                ('pelvis', 'leg', [(.11,.43,.01), (.13,.25,-.06), (.14,.08,-.03), (.14,.04,.04), (.14,.04,.13)])):
                for i, (x, y, z) in enumerate(points):
                    name = f'{key}_{sign}_{i}'
                    rows.append((name, parent, [sign*x, y, z]))
                    parent = name
    elif kind == 'bird_flight':
        rows.extend([('neck', 'root', [0, 1.13, .24]), ('head', 'neck', [0, 1.37, .46]),
                     ('beak', 'head', [0, 1.30, .67]), ('tail', 'root', [0, .91, -.59])])
        for side in (-1, 1):
            wing, leg = f'wing_{side}', f'leg_{side}'
            rows.extend([(wing, 'root', [side*.23, 1.03, .03]),
                         (wing+'_bend', wing, [side*.69, 1.11, .02]),
                         (wing+'_tip', wing+'_bend', [side*1.15, 1.08, -.09]),
                         (leg, 'root', [side*.13, .60, -.01]),
                         (leg+'_calf', leg, [side*.15, .49, -.05]),
                         (leg+'_ankle', leg+'_calf', [side*.16, .39, 0]),
                         (leg+'_toe', leg+'_ankle', [side*.16, .33, .09])])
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
        path = channel['target']['path']
        moving_root = expected in ('quadruped_walk', 'quadruped_trot', 'bird_glide') and path == 'translation'
        if expected not in ONE_SHOT_MOTIONS and not moving_root:
            assert np.array_equal(values[0], values[-1])
        if path == 'rotation':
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


def clip_tracks(path):
    data, binary = read(path)
    clip = data['animations'][-1]
    times = accessor(data, binary, clip['samplers'][0]['input']).ravel()
    tracks = {(channel['target']['node'], channel['target']['path']):
              accessor(data, binary, clip['samplers'][channel['sampler']]['output'])
              for channel in clip['channels']}
    return data, times, tracks


def check_alert_and_stop(root, source, caps):
    alert_file, stop_file = root/'quadruped-alert.glb', root/'quadruped-stop.glb'
    alert = write_creature_clip(source, alert_file, {'motion': 'quadruped_alert'})
    inspect_clip(source, alert_file, 'quadruped_alert')
    assert alert['animated_bones'] > 13 and alert['alert_joint'] == 'neck'
    assert alert['contact_report']['active_feet_min'] == 4 and alert['travel_m'] == 0
    assert caps['quadruped_alert']['fixed_cycles'] and caps['quadruped_alert']['loop']
    assert caps['quadruped_alert']['defaults']['cycles'] == 1 and caps['quadruped_alert']['preview_available']
    recipe = {'motion': 'quadruped_walk_stop', 'name': 'Walk to a standstill'}
    preview = preview_creature_clip(alert_file, validate_creature_motion_recipe(recipe), '1'*64)
    stop = write_creature_clip(alert_file, stop_file, recipe)
    inspect_clip(alert_file, stop_file, 'quadruped_walk_stop', duration=5)
    assert stop['travel_m'] > .5 and not stop['loop'] and not caps['quadruped_walk_stop']['loop']
    contact = stop['contact_report']
    assert contact['hold_feet'] == 4 and contact['hold_duration_s'] >= .8
    assert contact['hold_root_drift_m'] < 1e-6 and contact['hold_paw_drift_m'] < 1e-6
    assert contact['max_mesh_penetration_m'] < .0005
    data, times, tracks = clip_tracks(stop_file)
    assert preview['name'] == data['animations'][-1]['name'] == stop['clip'] == recipe['name']
    assert preview['loop'] is False
    np.testing.assert_array_equal(times, np.asarray(preview['times'], dtype='<f4'))
    assert set(tracks) == {(item['node'], item['path']) for item in preview['tracks']}
    for item in preview['tracks']:
        np.testing.assert_array_equal(tracks[(item['node'], item['path'])].ravel(), item['values'])
    settled = times >= contact['hold_start_s']
    assert all(np.array_equal(values[settled], np.repeat(values[-1:], settled.sum(), axis=0))
               for values in tracks.values())
    assert not np.allclose(tracks[(0, 'translation')][0], tracks[(0, 'translation')][-1])
    assert any(not np.array_equal(values[0], values[-1]) for (_, path), values in tracks.items() if path == 'rotation')
    live_speed = np.linalg.norm(np.diff(tracks[(0, 'translation')], axis=0), axis=1) / np.diff(times)
    assert np.mean(live_speed[:15]) > np.mean(live_speed[np.flatnonzero(settled)[0]-12:np.flatnonzero(settled)[0]]) > 0.


def check_glides(root, source, caps):
    for motion, count, duration in [('bird_glide', 0, 4), ('bird_flap_glide', 3, 5)]:
        assert caps[motion]['available'] and caps[motion]['fixed_cycles'] and caps[motion]['preview_available']
        output = root/(motion + '.glb')
        report = write_creature_clip(source, output, {'motion': motion})
        inspect_clip(source, output, motion, duration=duration)
        assert report['flap_count'] == count and report['loop'] == (count == 0)
        assert report['glide_duration_s'] >= 1.5 and report['descent_m'] > 0 and report['travel_m'] > 0
        data, times, tracks = clip_tracks(output)
        root_track = tracks[(0, 'translation')]
        linear = gltf_rig(data)[2][data['scenes'][0]['nodes'][0]][:3, :3]
        world = root_track @ linear.T
        forward = np.asarray(report['forward'])
        assert np.all(np.diff(world @ forward) > 0)
        glide = times >= report['glide_start_s']
        assert np.all(np.diff(world[glide, 1]) < 0)
        np.testing.assert_allclose(world[glide][0, 1] - world[-1, 1], report['descent_m'], atol=1e-6)
        for chain in report['wing_chains'].values():
            values = tracks[(chain[0], 'rotation')]
            bend = (Rotation.from_quat(values[:1]).inv() * Rotation.from_quat(values)).magnitude()
            flapping = bend > .2
            assert np.count_nonzero(~flapping[:-1] & flapping[1:]) == count
            assert np.max(bend[glide]) < np.deg2rad(3.)
        check_glide_legs(data, tracks, forward, report['tucked_leg_chains'], glide)


def check_glide_legs(data, tracks, forward, leg_chains, glide):
    assert set(leg_chains) == {'left', 'right'}
    _, _, rest, _, _ = gltf_rig(data)
    posed = copy.deepcopy(data)
    for (node, attr), values in tracks.items():
        posed['nodes'][node][attr] = values[-1].tolist()
    _, _, world, _, _ = gltf_rig(posed)
    for chain in leg_chains.values():
        before = np.stack([rest[joint][:3, 3] for joint in chain])
        after = np.stack([world[joint][:3, 3] for joint in chain])
        old_segments, new_segments = np.diff(before, axis=0), np.diff(after, axis=0)
        original_length = np.linalg.norm(old_segments, axis=1)
        np.testing.assert_allclose(np.linalg.norm(new_segments, axis=1), original_length, atol=1e-6)
        span = float(original_length.sum())
        folded, original = after[-1]-after[0], before[-1]-before[0]
        assert folded @ forward < -.60 * span and folded[1] < -.05 * span
        assert -folded[1] < -.62 * original[1] and new_segments[-1] @ forward < 0.
        for joint in chain[:-1]:
            values = tracks[(joint, 'rotation')][glide]
            np.testing.assert_array_equal(values, np.broadcast_to(values[0], values.shape))


def check_unweighted_glide_leg(root, source):
    data, payload = read(source)
    right = {i for i, node in enumerate(data['nodes']) if node.get('name', '').startswith('leg_1')}
    index = data['meshes'][0]['primitives'][0]['attributes']['JOINTS_0']
    entry = data['accessors'][index]
    view = data['bufferViews'][entry['bufferView']]
    ids = accessor(data, payload, index).copy()
    ids[np.isin(ids, list(right))] = 0
    binary = bytearray(payload)
    start = view['byteOffset']
    binary[start:start+view['byteLength']] = ids.astype('<u2').tobytes()
    modified, output = root/'bird-unweighted-leg.glb', root/'bird-unweighted-leg-gliding.glb'
    write_glb(modified, data, binary)
    report = write_creature_clip(modified, output, {'motion': 'bird_glide'})
    assert report['tucked_legs'] == 0 and not report['tucked_leg_chains']
    _, _, tracks = clip_tracks(output)
    assert not any(data['nodes'][index]['name'].startswith('leg_') for index, _ in tracks)


def check_hanging_wing_spread():
    up = np.array([0., 1., 0.])
    forward = np.array([.8, 0., .6])
    side = np.cross(up, forward)
    chain = list(range(5))
    # Two mirrored chains with drooping primaries and a little rearward sweep.
    for sign in (-1, 1):
        lateral = sign * side
        segments = (np.array([.15, .14, .05, .02])[:, None] * lateral
                    + np.array([.03, .06, -.18, -.24])[:, None] * up - .04 * forward)
        heads = np.vstack([np.zeros(3), np.cumsum(segments, axis=0)])
        offsets = _glide_wing_spread(SimpleNamespace(heads=heads), chain, lateral)
        angles = np.cumsum([offsets[j] for j in chain[:-1]]) * sign
        deployed = Rotation.from_rotvec(angles[:, None] * forward).apply(segments)
        assert (deployed @ lateral).sum() > 1.7 * (segments @ lateral).sum()
        assert np.all(np.abs(np.arctan2(deployed @ up, deployed @ lateral)) < np.deg2rad(9))
        np.testing.assert_allclose(deployed @ forward, segments @ forward, atol=1e-9)
        open_heads = np.vstack([np.zeros(3), np.cumsum(deployed, axis=0)])
        assert not _glide_wing_spread(SimpleNamespace(heads=open_heads), chain, lateral)


def check_perched_glide(root):
    src, out = root/'perched.glb', root/'perched-flight.glb'
    fixture(src, 'perched_bird', rotated=True, scale=.37)
    report = write_creature_clip(src, out, {'motion': 'bird_flap_glide'})
    data, _, tracks = clip_tracks(out)
    _, _, rest, _, _ = gltf_rig(data)
    posed = copy.deepcopy(data)
    for (node, attr), values in tracks.items():
        posed['nodes'][node][attr] = values[-1].tolist()
    _, _, world, _, _ = gltf_rig(posed)
    forward = np.array(report['forward'])
    names = {n['name']: i for i, n in enumerate(data['nodes'])}
    def vector(matrices, start, end):
        return matrices[names[end]][:3, 3] - matrices[names[start]][:3, 3]
    trunk = vector(world, 'pelvis', 'chest')
    assert 8 < np.rad2deg(np.arctan2(trunk[1], trunk @ forward)) < 22.
    np.testing.assert_allclose(vector(world, 'head', 'beak'), vector(rest, 'head', 'beak'), atol=1e-6)
    assert len(report['tucked_leg_chains']) == 2
    for leg in report['tucked_leg_chains'].values():
        knee = world[leg[1]][:3, 3] - world[leg[0]][:3, 3]
        shank = world[leg[2]][:3, 3] - world[leg[1]][:3, 3]
        toe = world[leg[-1]][:3, 3] - world[leg[-2]][:3, 3]
        assert abs(np.dot(knee, shank)) < .65 * np.linalg.norm(knee) * np.linalg.norm(shank)
        assert toe @ forward < -.8 * np.linalg.norm(toe)
    for chain in report['wing_chains'].values():
        ends = world[chain[-1]][:3, 3] - world[chain[0]][:3, 3]
        arc = sum(np.linalg.norm(rest[v][:3, 3]-rest[u][:3, 3]) for u, v in zip(chain, chain[1:]))
        assert abs(ends @ np.cross([0.,1.,0.], forward)) > .8 * arc
    loop = root/'perched-flapping.glb'
    loop_report = write_creature_clip(src, loop, {'motion': 'bird_flight'})
    inspect_clip(src, loop, 'bird_flight', duration=3)
    _, _, loop_tracks = clip_tracks(loop)
    assert loop_report['loop'] and loop_report['cycles'] == 4 and loop_report['tucked_legs'] == 2
    np.testing.assert_allclose(loop_tracks[(names['pelvis'], 'rotation')][0],
                               tracks[(names['pelvis'], 'rotation')][0], atol=1e-6)
    for chain in report['wing_chains'].values():
        shoulder = Rotation.from_quat(loop_tracks[(chain[0], 'rotation')])
        midstroke = (shoulder[0].inv() * shoulder).magnitude() > .2
        assert np.count_nonzero(~midstroke[:-1] & midstroke[1:]) == 4


def check_dragon_flight(root):
    src = ROOT/'animations/creature-previews/dragon.glb'
    target = root/'dragon-flight.glb'
    options = validate_creature_motion_recipe({'motion': 'dragon_flap_glide'})
    caps = creature_motion_capabilities(src)
    assert caps['creature_family']['family'] == 'dragon'
    assert next(m for m in caps['motions'] if m['id'] == options['motion'])['preview_available']
    assert not next(m for m in caps['motions'] if m['id'] == 'bird_flap_glide')['available']
    report = write_creature_clip(src, target, options)
    assert report['tucked_legs'] == 4 and report['flap_count'] == 3 and report['glide_duration_s'] > 2.
    preview = preview_creature_clip(src, options, 'test')
    assert not preview['loop'] and preview['duration_s'] == 5.
    _, _, tracks = clip_tracks(target)
    for track in preview['tracks']:
        values = tracks[track['node'], track['path']]
        np.testing.assert_array_equal(values.ravel(), track['values'])
    for chain in report['wing_chains'].values():
        shoulder = Rotation.from_quat(tracks[chain[0], 'rotation'])
        down = (shoulder[0].inv() * shoulder).magnitude() > .22
        assert np.count_nonzero(~down[:-1] & down[1:]) == 3
        assert not np.any(down[-60:])


def check_centaur_walk(root):
    source = ROOT/'animations/creature-previews/centaur.glb'
    target = root/'centaur-walk.glb'
    options = validate_creature_motion_recipe({'motion': 'centaur_walk'})
    capabilities = creature_motion_capabilities(source)
    anatomy = capabilities['creature_family']
    available = {item['id'] for item in capabilities['motions'] if item['available']}
    assert anatomy['family'] == 'centaur' and 'centaur_walk' in available and 'quadruped_walk' not in available
    report = write_creature_clip(source, target, options)
    assert report['preservation']['asset_descriptors_identical'] and report['loop'] and report['travel_m'] > .4
    contacts = report['contact_report']
    assert contacts['active_feet_min'] >= 2 and len(contacts['paws']) == 4
    assert max(paw['max_patch_slip_m'] for paw in contacts['paws'].values()) < .002
    assert min(paw['min_mid_swing_clearance_m'] for paw in contacts['paws'].values()) > .04
    assert contacts['footfall_order'] == ['hind_left', 'front_left', 'hind_right', 'front_right']
    preview = preview_creature_clip(source, options, 'test')
    _, _, tracks = clip_tracks(target)
    for track in preview['tracks']:
        np.testing.assert_array_equal(tracks[track['node'], track['path']].ravel(), track['values'])
    for arm in anatomy['arms'].values():
        rotations = Rotation.from_quat(tracks[arm[0], 'rotation'])
        assert np.max((rotations[0].inv() * rotations).magnitude()) > .3
    assert any((joint, 'rotation') in tracks for joint in anatomy['torso'])

    # Vary the hoof/parent weight across one sole as a skin-weighting model can do.
    # Checking the centre alone would miss the twisting of this hoof during stance.
    data, binary = read(source)
    attrs = data['meshes'][0]['primitives'][0]['attributes']
    binary = bytearray(binary)
    joints = accessor(data, binary, attrs['JOINTS_0']).copy()
    weights = accessor(data, binary, attrs['WEIGHTS_0']).copy()
    parent, hoof = anatomy['legs']['hind_left'][-2:]
    palette = data['skins'][0]['joints']
    selected = np.flatnonzero((joints[:, 0] == palette.index(hoof)) & (weights[:, 0] == 1))
    assert len(selected) > 20
    parent_weights = np.linspace(0, .24, len(selected))
    joints[selected, 1] = palette.index(parent)
    weights[selected, 1] = parent_weights
    weights[selected, 0] = 1. - parent_weights
    for key, values in [('JOINTS_0', joints), ('WEIGHTS_0', weights)]:
        item = data['accessors'][attrs[key]]
        view = data['bufferViews'][item['bufferView']]
        offset = view.get('byteOffset', 0) + item.get('byteOffset', 0)
        binary[offset:offset + values.nbytes] = values.tobytes()
    blended = root/'centaur-blended.glb'
    write_glb(blended, data, binary)
    report = write_creature_clip(blended, root/'blended-walk.glb', options)
    hind = report['contact_report']['paws']['hind_left']
    assert hind['contact_pivot'] == parent and hind['paw'] == hoof and hind['max_patch_slip_m'] < .001


def main():
    check_hanging_wing_spread()
    for bad in ({'motion': []}, {'motion': 'none'}, {'amplitude': False}, {'amplitude': float('nan')},
                {'cycles': 2.0}, {'duration_s': 1}, {'travel_m': .1}, {'phase_lag': .2},
                {'name': 'TS_idle_2s'}, {'unknown': True}, {'name': '\n'}, {'amplitude': 10**400},
                {'motion': 'bird_flap_glide', 'cycles': 2}, {'motion': 'bird_flap_glide', 'duration_s': 3.9},
                {'motion': 'quadruped_walk_stop', 'cycles': 4, 'duration_s': 5},
                {'motion': 'bird_glide', 'cycles': 3}):
        reject(lambda: validate_creature_motion_recipe(bad))
    new_motions = {'bird_glide', 'bird_flap_glide', 'quadruped_alert', 'quadruped_walk_stop'}
    assert new_motions <= set(GLB_CREATURE_MOTIONS) and not new_motions & set(CREATURE_MOTIONS)
    with TemporaryDirectory(prefix='trellis-creature-tracks-') as temporary:
        root = Path(temporary)
        check_perched_glide(root)
        check_dragon_flight(root)
        check_centaur_walk(root)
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
                check_alert_and_stop(root, source, {item['id']: item for item in caps['motions']})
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
                check_glides(root, source, {item['id']: item for item in caps['motions']})
                check_unweighted_glide_leg(root, source)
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
    print('PASS: procedural motions, preservation, planted paws and hooves, suspension, a stable stop, three flaps and glide, '
          'bell contraction, looping poses and topology guards.')


if __name__ == '__main__':
    main()

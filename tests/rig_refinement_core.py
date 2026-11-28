"""CPU coverage for position-only humanoid rig revisions and their saved clips."""
import base64
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np
from scipy.spatial.transform import Rotation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from generated_motion import SOMA_TO_SEMANTIC, append_access, gltf_rig, write_glb
from glb_data import accessor, posed_bounds, read
from rig_refinement import inspect_rig, validate_refinement_against, write_refined_rig


def fixture_target(path, *, scale=1.2, advanced=True, animated=True):
    positions = {
        'Hips': (None, (0, 1, 0)), 'Spine1': ('Hips', (0, .08, 0)),
        'Spine2': ('Spine1', (0, .10, 0)), 'Chest': ('Spine2', (0, .10, 0)),
        'Neck2': ('Chest', (0, .26, 0)), 'Head': ('Neck2', (0, .06, 0)),
    }
    for side, sign in [('Left', 1), ('Right', -1)]:
        positions.update({side + part: (parent, point) for part, parent, point in (
            ('Shoulder', 'Chest', (sign * .08, .15, 0)),
            ('Arm', side + 'Shoulder', (sign * .14, 0, 0)),
            ('ForeArm', side + 'Arm', (sign * .30, 0, 0)),
            ('Hand', side + 'ForeArm', (sign * .28, 0, 0)),
            ('Leg', 'Hips', (sign * .10, -.10, 0)),
            ('Shin', side + 'Leg', (0, -.45, 0)),
            ('Foot', side + 'Shin', (0, -.40, 0)),
            ('ToeBase', side + 'Foot', (0, -.05, .15)),
        )})
        if advanced:
            positions[side + 'ForeArm_StudioTwist'] = (side + 'ForeArm', (sign * .14, 0, 0))
    nodes = [{'name': name, 'translation': list(point)} for name, (_, point) in positions.items()]
    ids = {node['name']: index for index, node in enumerate(nodes)}
    for name, (parent, _) in positions.items():
        if parent is not None:
            nodes[ids[parent]].setdefault('children', []).append(ids[name])
    mesh_node = len(nodes)
    nodes.extend([{'name': 'Mesh', 'mesh': 0, 'skin': 0},
                  {'name': 'Placed model', 'translation': [.2, .15, .1], 'scale': [scale] * 3,
                   'rotation': Rotation.from_euler('y', 12, degrees=True).as_quat().tolist(),
                   'children': [ids['Hips'], mesh_node]}])
    data = {'asset': {'version': '2.0'}, 'scene': 0, 'scenes': [{'nodes': [len(nodes) - 1]}],
            'nodes': nodes, 'buffers': [{'byteLength': 0}], 'bufferViews': [], 'accessors': []}
    binary = bytearray()
    attributes = {
        'POSITION': append_access(data, binary, [[-.8, 0, 0], [.8, 0, 0], [0, 1.8, .1]], 'VEC3'),
        'NORMAL': append_access(data, binary, [[0, 0, 1]] * 3, 'VEC3'),
        'TEXCOORD_0': append_access(data, binary, [[0, 0], [1, 0], [.5, 1]], 'VEC2'),
        'WEIGHTS_0': append_access(data, binary, [[1, 0, 0, 0]] * 3, 'VEC4'),
    }
    joint_data = np.zeros((3, 4), dtype='<u2')
    joint_data[:, 0] = [ids['Hips'], ids['LeftForeArm'], ids['LeftHand']]
    attributes['JOINTS_0'] = len(data['accessors'])
    data['accessors'].append({'bufferView': len(data['bufferViews']), 'componentType': 5123, 'count': 3, 'type': 'VEC4'})
    data['bufferViews'].append({'buffer': 0, 'byteOffset': len(binary), 'byteLength': joint_data.nbytes})
    binary.extend(joint_data.tobytes())
    data['meshes'] = [{'primitives': [{'attributes': attributes, 'material': 0}]}]
    pixel = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jQoUAAAAASUVORK5CYII=')
    data['images'] = [{'bufferView': len(data['bufferViews']), 'mimeType': 'image/png'}]
    data['bufferViews'].append({'buffer': 0, 'byteOffset': len(binary), 'byteLength': len(pixel)})
    binary.extend(pixel)
    data['textures'] = [{'source': 0}]
    data['materials'] = [{'pbrMetallicRoughness': {'baseColorTexture': {'index': 0}, 'metallicFactor': 0}}]
    _, _, world, _, _ = gltf_rig(data)
    joints = list(ids.values())
    bind = np.stack([np.linalg.solve(world[joint], world[mesh_node]) for joint in joints])
    inverse = append_access(data, binary, bind.transpose(0, 2, 1).reshape(-1, 16), 'MAT4')
    data['skins'] = [{'joints': joints, 'inverseBindMatrices': inverse}]
    mapping = {semantic: name for name, semantic in SOMA_TO_SEMANTIC.items()}
    if advanced:
        mapping.update({side + '_forearm_twist': side.title() + 'ForeArm_StudioTwist' for side in ('left', 'right')})
    if animated:
        times = append_access(data, binary, [0, 1], 'SCALAR')
        shared = append_access(data, binary, [[.30, 0, 0], [.31, 0, .03]], 'VEC3')
        cubic = append_access(data, binary, [[0, .1, 0], [.28, 0, 0], [0, -.1, 0],
                                             [.02, .02, 0], [.28, 0, .05], [0, .06, 0]], 'VEC3')
        rotations = append_access(data, binary, Rotation.from_euler('x', [[0], [45]], degrees=True).as_quat(), 'VEC4')
        data['animations'] = [{'name': 'Existing motion', 'extras': {'preserve': True},
                               'samplers': [{'input': times, 'output': shared, 'interpolation': 'STEP'},
                                            {'input': times, 'output': cubic, 'interpolation': 'CUBICSPLINE'},
                                            {'input': times, 'output': rotations, 'interpolation': 'LINEAR'}],
                               'channels': [{'sampler': sampler, 'target': {'node': ids[name], 'path': channel}}
                                            for sampler, name, channel in ((0, 'LeftForeArm', 'translation'),
                                                                           (0, 'RightForeArm', 'translation'),
                                                                           (1, 'LeftHand', 'translation'),
                                                                           (2, 'LeftForeArm', 'rotation'))]}]
    write_glb(path, data, binary)
    return mapping, ids


def reject(callback, message):
    try:
        callback()
    except ValueError as error:
        assert message.lower() in str(error).lower(), str(error)
    else:
        raise AssertionError('Expected validation error: ' + message)


def channel_state(data, binary, channel):
    clip = data['animations'][0]
    sampler = clip['samplers'][clip['channels'][channel]['sampler']]
    return sampler, accessor(data, binary, sampler['output'])


def main():
    with TemporaryDirectory(prefix='trellis-rig-refinement-test-') as folder:
        root = Path(folder)
        source, destination = root / 'original.glb', root / 'refined.glb'
        mapping, ids = fixture_target(source)
        preview = inspect_rig(source, mapping)
        elbow = next(joint for joint in preview['joints'] if joint['semantic'] == 'left_elbow')
        wrist = next(joint for joint in preview['joints'] if joint['semantic'] == 'left_wrist')
        helper = next(joint for joint in preview['joints'] if joint['semantic'] == 'left_forearm_twist')
        assert not helper['editable'] and elbow['parent_id'] == str(ids['LeftArm'])
        assert preview['derived_joints'][0] == {'id': helper['id'], 'anchors': [elbow['id'], wrist['id']], 'factor': .5}
        displacement = np.array([.008, .013, .02])
        position = (np.asarray(elbow['position']) + displacement).tolist()
        request = {'revision': preview['revision'], 'joints': [{'id': elbow['id'], 'position': position}]}
        assert validate_refinement_against(source, request, mapping) == request
        report = write_refined_rig(source, destination, request, mapping)
        assert inspect_rig(source, mapping)['revision'] == preview['revision']
        assert inspect_rig(destination, mapping)['revision'] != preview['revision']
        assert report['clips_preserved'] == report['compensated_joints'] == report['derived_joints_moved'] == 1
        assert report['translations_rebased'] == 2 and report['max_rest_palette_error'] < 1e-6

        before, old_binary = read(source)
        after, new_binary = read(destination)
        assert new_binary[:len(old_binary)] == old_binary
        for key in ('meshes', 'images', 'textures', 'materials', 'scenes'):
            assert before[key] == after[key]
        assert before['accessors'] == after['accessors'][:len(before['accessors'])]
        assert before['bufferViews'] == after['bufferViews'][:len(before['bufferViews'])]
        parents, old_local, old_world, _, _ = gltf_rig(before)
        new_parents, new_local, new_world, _, _ = gltf_rig(after)
        assert parents == new_parents
        for index in old_world:
            np.testing.assert_allclose(old_world[index][:3, :3], new_world[index][:3, :3], rtol=0, atol=1e-9)
            delta = displacement if index == int(elbow['id']) else displacement * .5 if index == int(helper['id']) else 0
            np.testing.assert_allclose(new_world[index][:3, 3] - old_world[index][:3, 3],
                                       np.broadcast_to(delta, (3,)), rtol=0, atol=1e-9)
        np.testing.assert_allclose(posed_bounds(before, old_binary), posed_bounds(after, new_binary), rtol=0, atol=1e-6)
        assert before['animations'][0]['extras'] == after['animations'][0]['extras']
        for index, node in [(0, 'LeftForeArm'), (1, None), (2, 'LeftHand'), (3, None)]:
            old_sampler, old_keys = channel_state(before, old_binary, index)
            new_sampler, new_keys = channel_state(after, new_binary, index)
            assert old_sampler['input'] == new_sampler['input'] and old_sampler['interpolation'] == new_sampler['interpolation']
            if node is None:
                assert new_sampler == old_sampler and np.array_equal(new_keys, old_keys)
                continue
            local_change = new_local[ids[node]][:3, 3] - old_local[ids[node]][:3, 3]
            if index == 2:
                np.testing.assert_array_equal(old_keys[[0, 2, 3, 5]], new_keys[[0, 2, 3, 5]])
                old_keys, new_keys = old_keys[[1, 4]], new_keys[[1, 4]]
            np.testing.assert_allclose(new_keys - old_keys, np.broadcast_to(local_change, old_keys.shape), rtol=0, atol=1e-7)

        reject(lambda: write_refined_rig(source, destination, request, mapping), 'new GLB')
        reject(lambda: validate_refinement_against(source, {**request, 'revision': 'f' * 64}, mapping), 'source rig changed')
        reject(lambda: validate_refinement_against(source, {**request, 'joints': [request['joints'][0]] * 2}, mapping), 'distinct joint')
        reject(lambda: validate_refinement_against(source, {**request, 'joints': [{'id': '4095', 'position': position}]}, mapping), 'does not belong')
        reject(lambda: validate_refinement_against(source, {**request, 'joints': [{'id': helper['id'], 'position': position}]}, mapping), 'unsupported')
        reject(lambda: validate_refinement_against(source, {**request, 'joints': [{'id': elbow['id'], 'position': [0, 0, 0]}]}, mapping), 'adjustment limit')
        reject(lambda: validate_refinement_against(source, {**request, 'joints': [{'id': elbow['id'], 'position': elbow['position']}]}, mapping), 'move at least one')

        invalid = root / 'invalid.glb'
        before['extensionsUsed'] = ['KHR_animation_pointer']
        write_glb(invalid, before, old_binary)
        reject(lambda: inspect_rig(invalid, mapping), 'Extension-driven animation')
    print('PASS: humanoid bind palette, derived twist, untouched world points, exact geometry, shared translation sampler, cubic tangents and rejection guards')


if __name__ == '__main__':
    main()

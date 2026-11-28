"""Check compact saved motions on humanoid, bird, and quadruped rest rigs."""

import copy
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generated_bound_preview import MAX_PREVIEW_BYTES, append_accessor
from generated_creature_motion import (_rig, append_creature_preview, finish_bound_source,
                                       import_creature_preview, validate_creature_target)
from generated_motion import append_access, append_clip, gltf_rig, write_glb
from glb_data import accessor, read
from studio_workspace import read as read_json, write

QA = ROOT/'tests'
TIMES = np.arange(60, dtype=np.float32)/30


def plain_mesh(document, vertex, face, joint):
    document.update(asset={'version': '2.0'}, meshes=[{'primitives': []}], scene=0,
                    accessors=[], bufferViews=[], buffers=[{'byteLength': 0}], materials=[{}])
    mesh_node = len(document['nodes'])
    document['nodes'].append({'name': 'Weighted surface', 'mesh': 0, 'skin': 0})
    document['scenes'][0]['nodes'].append(mesh_node)
    payload = bytearray()
    attributes = {
        'POSITION': append_access(document, payload, vertex, 'VEC3'),
        'JOINTS_0': append_accessor(document, payload, joint, 'VEC4', 5121),
        'WEIGHTS_0': append_access(document, payload, [[1, 0, 0, 0]] * len(vertex), 'VEC4'),
    }
    indices = append_accessor(document, payload, face.ravel(), 'SCALAR', 5123)
    document['meshes'][0]['primitives'].append(dict(attributes=attributes, indices=indices, material=0))
    _, _, world, _, _ = gltf_rig(document)
    bind = np.stack([np.linalg.inv(world[node]).T.ravel() for node in document['skins'][0]['joints']])
    document['skins'][0]['inverseBindMatrices'] = append_access(document, payload, bind, 'MAT4')
    return payload


def avian(path):
    module = runpy.run_path(str(QA/'creature_rig_detection.py'))
    bones, _, _ = module['bird']()
    data = module['as_document'](bones, rotate_deg=38, scale=1.2, translate=[.12, .1, -.1])
    _, _, world, _, _ = gltf_rig(data)
    positions, ids, faces = [], [], []
    for index, joint in enumerate(data['skins'][0]['joints']):
        start = len(positions)
        point = world[joint][:3, 3]
        positions.extend([point, point + [.01, .02, 0.], point + [.02, 0., .02]])
        ids.extend([[index, 0, 0, 0]] * 3)
        faces.append([start, start + 1, start + 2])
    buffer = plain_mesh(data, positions, np.array(faces), ids)
    write_glb(path, data, buffer)


def add_sample(path, label='Authored UniMate'):
    data, binary = read(path)
    signature, joints, root, _ = _rig(data)
    rotation = np.tile([0., 0., 0., 1.], (len(TIMES), 1))
    delta = np.linspace(0, .15, len(TIMES))
    rotation[:, 0], rotation[:, 3] = np.sin(delta), np.cos(delta)
    translation = np.tile(np.asarray(data['nodes'][root].get('translation', [0, 0, 0]), dtype=float),
                          (len(TIMES), 1))
    translation[:, 2] += np.linspace(0, .23, len(TIMES))
    if not data.get('animations'):
        data.setdefault('animations', [])
        payload = bytearray(binary)
        append_clip(data, payload, 'Prior embedded', TIMES, {root: rotation}, translation, root, {})
    else:
        payload = bytearray(binary)
    append_clip(data, payload, label, TIMES, {root: rotation, list(joints)[-1]: rotation}, translation, root, {})
    write_glb(path, data, payload)
    return signature


def library(root, family, signature, identifier):
    folder = root/(str(identifier) * 32)
    folder.mkdir()
    write(folder/'manifest.json', dict(name='A motion', prompt='Walk slowly.', seed=42,
          id=folder.name, created=4, family=family, rig_signature=signature, duration=2., frames=60,
          clip_name='Saved motion'))
    write(folder/'status.json', dict(state='running'))
    return folder


def reject(callback, reason):
    try:
        callback()
    except ValueError as error:
        assert reason in str(error), error
    else:
        raise AssertionError(f'Expected a rejected source: {reason}')


def family_checks(root):
    humanoid = root/'human.glb'
    runpy.run_path(str(QA/'rig_refinement_core.py'))['fixture_target'](humanoid)
    bird = root/'bird.glb'
    avian(bird)
    quad = root/'quad.glb'
    runpy.run_path(str(QA/'creature_motion_edit.py'))['fixture'](quad, 'quadruped_walk')
    for identifier, (family, source) in enumerate((('humanoid', humanoid), ('bird', bird), ('quadruped', quad)), 1):
        signature = add_sample(source)
        original_bytes = source.read_bytes()
        data, payload = read(source)
        folder = library(root, family, signature, identifier)
        reject(lambda: finish_bound_source(folder, source, {'engine': 'unimate'}), 'exactly one matching')
        assert not (folder/'preview.glb').exists() and read_json(folder/'status.json')['state'] == 'running'
        item = finish_bound_source(folder, source, {'engine': 'unimate', 'private_path': 'must be omitted'},
                                   authored_clip_name='Authored UniMate')
        manifest = read_json(folder/'manifest.json')
        validate_creature_target(data, manifest)
        assert item['state'] == 'done' and item['family'] == family and item['frames'] == 60
        assert manifest['rig_signature'] == signature and manifest['duration'] == 2
        assert manifest['playback_duration_s'] == float(TIMES[-1])
        assert set(manifest['files']) == {'preview.glb'} and set(manifest['provenance']) == {'engine'}
        preview, buffer = read(folder/'preview.glb')
        assert len(preview['animations']) == 1 and preview['animations'][0]['name'] == 'Saved motion'
        assert not {'images', 'textures', 'samplers'} & preview.keys()
        assert (folder/'preview.glb').stat().st_size < MAX_PREVIEW_BYTES
        assert _rig(preview)[0] == signature
        assert np.array_equal(accessor(data, payload, data['skins'][0]['inverseBindMatrices']),
                              accessor(preview, buffer, preview['skins'][0]['inverseBindMatrices']))
        after = copy.deepcopy(data)
        after['nodes'][data['skins'][0]['joints'][-1]]['translation'][0] += .07
        reject(lambda: validate_creature_target(after, manifest), 'same rest skeleton')
        dest = root/f'{family}-applied.glb'
        report = append_creature_preview(source, dest, library=folder, manifest=manifest, in_place=True)
        applied, result = read(dest)
        assert applied['animations'][:-1] == data['animations'] and result.startswith(payload)
        assert report['family'] == family and report['preservation']['original_binary_prefix_identical']
        assert source.read_bytes() == original_bytes
        if family == 'bird':
            legacy = import_creature_preview(root/'legacy', folder/'preview.glb', name='Legacy bird',
                                             prompt='A bird flies.', seed=7, source_model_id='f' * 32, provenance={})
            assert legacy['family'] == 'bird'
            old = read_json(root/'legacy'/legacy['id']/'manifest.json')
            validate_creature_target(data, old)
            assert old['rig_signature'] == signature


def size_checks(root):
    side = 134
    grid = np.indices((side, side), dtype=np.float32)
    positions = np.column_stack((grid[0].ravel() / side, np.zeros(side * side), grid[1].ravel() / side))
    row, col = np.indices((side-1, side-1))
    v = (row * side + col).ravel()
    faces = np.vstack((np.column_stack((v, v+1, v+side)), np.column_stack((v+1, v+side+1, v+side))))
    joints = np.zeros((len(positions), 4), dtype=np.uint8)
    joints[:, 0] = positions[:, 0] > .5
    data = {'nodes': [{'name': 'Pelvis', 'children': [1]}, {'name': 'Helper', 'translation': [.1, .15, 0.]}],
            'scenes': [{'nodes': [0]}], 'skins': [{'joints': [0, 1]}]}
    payload = plain_mesh(data, positions, faces, joints)
    data['images'] = [{'uri': 'data:image/png;base64,' + 'A' * 2_000_000}]
    data['textures'] = [{'source': 0}]
    source = root/'large.glb'
    write_glb(source, data, payload)
    signature = add_sample(source)
    folder = library(root, 'creature', signature, 4)
    finish_bound_source(folder, source, {}, authored_clip_name='Authored UniMate')
    receipt = read_json(folder/'manifest.json')
    preview, binary = read(folder/'preview.glb')
    assert len(faces) == receipt['preview_geometry']['source_triangles']
    assert receipt['preview_geometry']['preview_triangles'] < len(faces) * .6
    assert (folder/'preview.glb').stat().st_size < source.stat().st_size / 3
    attrs = preview['meshes'][0]['primitives'][0]['attributes']
    source_vertices = {tuple(point): int(ids[0]) for point, ids in zip(positions.astype(np.float32), joints)}
    for point, joint in zip(accessor(preview, binary, attrs['POSITION']), accessor(preview, binary, attrs['JOINTS_0'])):
        assert source_vertices[tuple(point)] == joint[0]
    cancelled = library(root, 'creature', signature, 5)
    write(cancelled/'status.json', dict(state='cancelled'))
    reject(lambda: finish_bound_source(cancelled, source, {}, authored_clip_name='Authored UniMate'), 'no longer')
    assert not (cancelled/'preview.glb').exists()


if __name__ == '__main__':
    with TemporaryDirectory(prefix='trellis-bound-motion-qa-') as folder:
        root = Path(folder)
        family_checks(root)
        size_checks(root)
    print('PASS: rig-bound humanoid, bird and quadruped, legacy card, full compatibility, exact samples, '
          'skin preservation, compact preview and cancellation.')

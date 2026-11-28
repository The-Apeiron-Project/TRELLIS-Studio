"""Build compact neutral geometry for a saved animation tied to one rest rig."""

import copy
import math

import numpy as np
from scipy.spatial import cKDTree

from glb_data import accessor


TRIANGLE_BUDGET = 16000
MAX_PREVIEW_BYTES = 8 * 1024**2
MAX_VERTICES = 3_000_000
MAX_TRIANGLES = 6_000_000
MAX_PRIMITIVES = 128


def append_accessor(document, binary, values, shape, component, *, bounds=False, target=None):
    dtype = {5121: 'u1', 5123: '<u2', 5125: '<u4', 5126: '<f4'}[component]
    values = np.ascontiguousarray(values, dtype=dtype)
    binary.extend(b'\0' * (-len(binary) % 4))
    view = dict(buffer=0, byteOffset=len(binary), byteLength=values.nbytes)
    if target:
        view['target'] = target
    binary.extend(values.tobytes())
    entry = dict(bufferView=len(document['bufferViews']), type=shape, componentType=component, count=len(values))
    if bounds:
        entry.update(min=values.min(axis=0).reshape(-1).tolist(), max=values.max(axis=0).reshape(-1).tolist())
    document['bufferViews'].append(view)
    document['accessors'].append(entry)
    return len(document['accessors']) - 1


def read_accessor(document, binary, index, shape, components, maximum):
    entries, views = document['accessors'], document['bufferViews']
    if type(index) is not int or not 0 <= index < len(entries):
        raise ValueError('The preview references an invalid accessor.')
    entry = entries[index]
    component, count, view_index = entry['componentType'], entry['count'], entry.get('bufferView')
    if (entry['type'] != shape or component not in components or type(count) is not int or not 1 <= count <= maximum
            or type(view_index) is not int or not 0 <= view_index < len(views) or 'sparse' in entry):
        raise ValueError('The preview cannot read unsupported or oversized mesh data.')
    view = views[view_index]
    size = {'SCALAR': 1, 'VEC3': 3, 'VEC4': 4, 'MAT4': 16}[shape] * {5121: 1, 5123: 2, 5125: 4, 5126: 4}[component]
    start, length = view.get('byteOffset', 0), view['byteLength']
    offset, stride = entry.get('byteOffset', 0), view.get('byteStride', size)
    if (view.get('buffer') != 0 or view.get('extensions')
            or any(type(value) is not int for value in (start, length, offset, stride))
            or start < 0 or length < size or offset < 0 or stride < size
            or start + length > len(binary) or offset + stride * (count - 1) + size > length):
        raise ValueError('The preview has a compressed or invalid accessor range.')
    result = accessor(document, binary, index)
    if not np.isfinite(result).all():
        raise ValueError('The preview mesh has non-finite attributes.')
    return result


def _read_surface(document, binary, primitive, joint_count, skinned):
    attrs = primitive['attributes']
    positions = read_accessor(document, binary, attrs['POSITION'], 'VEC3', (5126,), MAX_VERTICES)
    if np.max(abs(positions)) > 10000:
        raise ValueError('The preview contains unsupported mesh coordinates.')
    if 'indices' in primitive:
        packed = read_accessor(document, binary, primitive['indices'], 'SCALAR', (5121, 5123, 5125), MAX_TRIANGLES * 3)
    else:
        packed = np.arange(len(positions), dtype=np.uint32)
    if packed.dtype.kind not in 'ui' or packed.size % 3 or np.max(packed) >= len(positions):
        raise ValueError('The preview mesh has invalid triangle indices.')
    faces = packed.astype(np.int32).reshape(-1, 3)
    skin = {}
    groups = sorted(key[7:] for key in attrs if key.startswith('JOINTS_'))
    if (skinned and not groups or len(groups) > 4 or groups != [str(i) for i in range(len(groups))]
            or (set(key[8:] for key in attrs if key.startswith('WEIGHTS_')) != set(groups))):
        raise ValueError('The preview has incomplete or unsupported skin weights.')
    for group in groups:
        joints = read_accessor(document, binary, attrs['JOINTS_' + group], 'VEC4', (5121, 5123), MAX_VERTICES)
        weights = read_accessor(document, binary, attrs['WEIGHTS_' + group], 'VEC4', (5121, 5123, 5126), MAX_VERTICES)
        if len(joints) != len(positions) or len(weights) != len(positions) or np.max(joints) >= joint_count or np.min(weights) < 0:
            raise ValueError('The preview has invalid joint indices or weights.')
        if joints.dtype.kind not in 'ui' or (weights.dtype.kind != 'f' and np.max(weights) > 1):
            raise ValueError('The preview needs integer joint indices and normalized weights.')
        skin['JOINTS_' + group], skin['WEIGHTS_' + group] = joints, weights.astype(np.float32)
    if skin:
        total = sum(weights.sum(axis=1) for key, weights in skin.items() if key.startswith('WEIGHTS_'))
        if not np.allclose(total, 1, atol=.005, rtol=0):
            raise ValueError('The preview has unnormalized skin weights.')
    return positions, faces, skin


def _cluster(positions, faces, skin, budget):
    """Collapse a grid to existing vertices. The dominant influence prevents cross-limb welding."""
    origin = positions.min(axis=0)
    extent = float(np.ptp(positions, axis=0).max())
    if extent <= 1e-8:
        raise ValueError('The preview surface has no spatial extent.')
    dominant = np.zeros(len(positions), dtype=np.int32)
    strength = np.zeros(len(positions), dtype=np.float32)
    rows = np.arange(len(positions))
    for key, joints in skin.items():
        if key.startswith('JOINTS_'):
            weights = skin['WEIGHTS_' + key[7:]]
            choice = weights.argmax(axis=1)
            priority = weights[rows, choice]
            better = priority > strength
            dominant[better] = joints[rows[better], choice[better]]
            strength[better] = priority[better]

    base_cell = extent / max(24., math.sqrt(budget))
    previous = None
    for factor in (.50, .75, 1., 1.4, 1.95, 2.7, 3.7, 5.3, 8., 12., 18., 28.):
        xyz = np.floor((positions - origin) / (base_cell * factor) + .30).astype(np.int64)
        key = xyz[:, 0] + (xyz[:, 1] << 12) + (xyz[:, 2] << 24) + (dominant.astype(np.int64) << 36)
        _, keep, remap = np.unique(key, return_index=True, return_inverse=True)
        mapped = remap[faces]
        unique = (mapped[:, 0] != mapped[:, 1]) & (mapped[:, 1] != mapped[:, 2]) & (mapped[:, 0] != mapped[:, 2])
        mapped = mapped[unique]
        if not len(mapped):
            break
        _, distinct_faces = np.unique(np.sort(mapped, axis=1), axis=0, return_index=True)
        mapped = mapped[np.sort(distinct_faces)]
        previous = keep, mapped
        if len(mapped) <= budget:
            return previous
    if previous and len(previous[1]) <= 2 * budget:
        return previous
    raise ValueError('The preview could not simplify this surface within its triangle budget.')


def _simplify(positions, faces, skin, budget):
    if len(faces) <= budget:
        return np.arange(len(positions)), faces
    # A bounded quadric pass is useful on smooth models. The portable fallback also preserves original weights.
    if len(faces) <= min(240000, budget * 9):
        try:
            import pymeshlab
        except (ImportError, OSError):
            return _cluster(positions, faces, skin, budget)
        try:
            mesh = pymeshlab.MeshSet()
            mesh.add_mesh(pymeshlab.Mesh(vertex_matrix=positions.astype(float), face_matrix=faces))
            mesh.meshing_decimation_quadric_edge_collapse(
                targetfacenum=budget, optimalplacement=False, preserveboundary=True, preservenormal=True,
                preservetopology=True, autoclean=True)
            simplified = mesh.current_mesh()
            new_faces = simplified.face_matrix()
            vertices = simplified.vertex_matrix()
            if len(vertices) and 0 < len(new_faces) <= budget:
                distances, keep = cKDTree(positions).query(vertices)
                if float(distances.max()) <= 1e-7:
                    return keep, new_faces
        except (pymeshlab.PyMeshLabException, OSError, RuntimeError, ValueError):
            pass
    return _cluster(positions, faces, skin, budget)


def _normals(vertices, faces):
    points = vertices[faces]
    cross = np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0])
    result = np.zeros_like(vertices)
    for axis in range(3):
        np.add.at(result, faces[:, axis], cross)
    length = np.linalg.norm(result, axis=1, keepdims=True)
    result /= np.maximum(length, 1e-8)
    result[length[:, 0] <= 1e-8] = [0., 1., 0.]
    return result


def build_geometry(document, binary):
    if len(document.get('buffers', [])) != 1 or document['buffers'][0].get('uri'):
        raise ValueError('Use one embedded GLB buffer for a saved rig preview.')
    meshes = document['meshes']
    nodes = document['nodes']
    skin = document['skins'][0]
    mesh_ids = {node['mesh'] for node in nodes if 'mesh' in node}
    if (not mesh_ids or any(type(index) is not int or not 0 <= index < len(meshes) for index in mesh_ids)
            or any(any(node.get('weights', meshes[node['mesh']].get('weights', []))) for node in nodes if 'mesh' in node)):
        raise ValueError('The preview requires mesh nodes at their default neutral shape.')
    skinned_meshes = {node['mesh'] for node in nodes if node.get('skin') == 0 and 'mesh' in node}
    if not skinned_meshes:
        raise ValueError('The preview requires visible geometry attached to its skin.')
    inputs = []
    for index in sorted(mesh_ids):
        for primitive in meshes[index]['primitives']:
            if primitive.get('mode', 4) != 4 or primitive.get('extensions'):
                raise ValueError('Use an uncompressed triangle mesh for the saved preview.')
            count = (document['accessors'][primitive['indices']]['count'] if 'indices' in primitive else
                     document['accessors'][primitive['attributes']['POSITION']]['count'])
            inputs.append((index, primitive, count // 3))
    total = sum(count for _, _, count in inputs)
    if not 0 < len(inputs) <= MAX_PRIMITIVES or not 0 < total <= MAX_TRIANGLES:
        raise ValueError('The preview mesh exceeds its supported primitive or triangle count.')

    mapping = {index: offset for offset, index in enumerate(sorted(mesh_ids))}
    preview_nodes = [{key: copy.deepcopy(value) for key, value in node.items()
                      if key in ('name', 'children', 'matrix', 'translation', 'rotation', 'scale', 'mesh', 'skin')}
                     for node in nodes]
    for node in preview_nodes:
        if 'mesh' in node:
            node['mesh'] = mapping[node['mesh']]
    preview = dict(asset={'version': '2.0', 'generator': 'TRELLIS Studio'},
                   scene=document.get('scene', 0),
                   scenes=[{key: copy.deepcopy(scene[key]) for key in ('name', 'nodes') if key in scene}
                           for scene in document['scenes']],
                   nodes=preview_nodes, buffers=[{'byteLength': 0}], accessors=[], bufferViews=[],
                   materials=[{'name': 'Neutral clay', 'doubleSided': True,
                               'pbrMetallicRoughness': {'baseColorFactor': [.48, .51, .55, 1.],
                                                       'roughnessFactor': .78, 'metallicFactor': 0}}],
                   meshes=[{'primitives': []} for _ in mapping],
                   skins=[{key: copy.deepcopy(skin[key]) for key in ('name', 'joints', 'skeleton') if key in skin}])
    payload = bytearray()
    if 'inverseBindMatrices' in skin:
        values = read_accessor(document, binary, skin['inverseBindMatrices'], 'MAT4', (5126,), 512)
        if len(values) != len(skin['joints']):
            raise ValueError('The preview needs one inverse-bind matrix per joint.')
        preview['skins'][0]['inverseBindMatrices'] = append_accessor(preview, payload, values, 'MAT4', 5126)
    triangles = 0
    for index, primitive, count in inputs:
        positions, faces, weights = _read_surface(document, binary, primitive, len(skin['joints']), index in skinned_meshes)
        budget = min(count, max(16, math.ceil(count * TRIANGLE_BUDGET / total)))
        keep, faces = _simplify(positions, faces, weights, budget)
        used, faces = np.unique(faces, return_inverse=True)
        used = keep[used]
        vertices, faces = positions[used], faces.reshape(-1, 3)
        triangles += len(faces)
        attrs = {'POSITION': append_accessor(preview, payload, vertices, 'VEC3', 5126, bounds=True, target=34962),
                 'NORMAL': append_accessor(preview, payload, _normals(vertices, faces), 'VEC3', 5126, target=34962)}
        for key, array in weights.items():
            component = (5121 if len(skin['joints']) <= 256 else 5123) if key.startswith('JOINTS_') else 5126
            attrs[key] = append_accessor(preview, payload, array[used], 'VEC4', component, target=34962)
        indices = append_accessor(preview, payload, faces.ravel(), 'SCALAR', 5123 if len(used) <= 65535 else 5125,
                                  target=34963)
        preview['meshes'][mapping[index]]['primitives'].append(dict(attributes=attrs, indices=indices, material=0))
    if triangles > TRIANGLE_BUDGET * 2:
        raise ValueError('The neutral animation preview exceeded its geometry budget.')
    return preview, payload, dict(source_triangles=total, preview_triangles=triangles)

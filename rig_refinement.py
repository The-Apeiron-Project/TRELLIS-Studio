"""Move joint centres on a linked humanoid GLB while preserving its bind surface."""
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import math
import mmap
from pathlib import Path
import struct
from tempfile import TemporaryDirectory

import numpy as np

from generated_motion import SOMA_TO_SEMANTIC, advanced_twist_nodes, append_access, gltf_rig
from glb_data import accessor, posed_bounds
from humanoid_mapping import infer_positions
from studio_import import validate_glb


MAX_EDITS = 128
EPSILON_M = 1e-7
SEMANTIC_LABELS = {'arm': 'shoulder', 'forearm': 'elbow', 'hand': 'wrist',
                   'leg': 'hip', 'shin': 'knee', 'foot': 'ankle'}
JSON_CHUNK = 0x4e4f534a
BIN_CHUNK = 0x004e4942


def validate_rig_refinement(value):
    if not isinstance(value, dict) or set(value) != {'revision', 'joints'}:
        raise ValueError('Provide the current rig revision and joint positions.')
    revision, joints = value['revision'], value['joints']
    if (not isinstance(revision, str) or len(revision) != 64
            or any(char not in '0123456789abcdef' for char in revision)):
        raise ValueError('The rig revision is invalid. Reopen the joint editor.')
    if not isinstance(joints, list) or not 1 <= len(joints) <= MAX_EDITS:
        raise ValueError(f'Provide between 1 and {MAX_EDITS} joint positions.')
    cleaned = []
    seen = set()
    for joint in joints:
        if not isinstance(joint, dict) or set(joint) != {'id', 'position'}:
            raise ValueError('Each edited joint needs an ID and position.')
        name, position = joint['id'], joint['position']
        if (not isinstance(name, str) or not 1 <= len(name) <= 4 or not name.isascii()
                or not name.isdecimal() or str(int(name)) != name or name in seen):
            raise ValueError('Use distinct joint IDs from the current rig.')
        if (not isinstance(position, list) or len(position) != 3
                or any(type(axis) not in (int, float) or not -10000 <= axis <= 10000
                       for axis in position)):
            raise ValueError('Joint positions need three finite model-space coordinates in metres.')
        seen.add(name)
        cleaned.append({'id': name, 'position': [float(axis) for axis in position]})
    return {'revision': revision, 'joints': cleaned}


@contextmanager
def _open_glb(path):
    # Read the descriptor, BIN view and revision from the same file handle.
    # Another animation operation may replace the pathname while we inspect it.
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
        if len(mapped) < 20:
            raise ValueError('Incomplete rig GLB.')
        magic, version, total, json_length, json_kind = struct.unpack_from('<4sIIII', mapped)
        if (magic != b'glTF' or version != 2 or total != len(mapped) or json_kind != JSON_CHUNK
                or json_length % 4 or not 0 < json_length <= 32 * 1024 * 1024):
            raise ValueError('Invalid GLB 2.0 description.')
        bin_header = 20 + json_length
        if bin_header + 8 > len(mapped):
            raise ValueError('The rig GLB has no embedded binary chunk.')
        try:
            data = json.loads(mapped[20:bin_header])
        except (ValueError, UnicodeError) as error:
            raise ValueError('Unreadable rig GLB description.') from error
        if not isinstance(data, dict) or not data.get('meshes'):
            raise ValueError('The rig GLB contains no mesh.')
        buffers, images = data.get('buffers', []), data.get('images', [])
        if (not isinstance(buffers, list) or len(buffers) != 1 or not isinstance(buffers[0], dict)
                or buffers[0].get('uri')):
            raise ValueError('Use a GLB with one embedded buffer to edit the rig.')
        if (not isinstance(images, list) or any(not isinstance(image, dict) or not isinstance(image.get('uri', ''), str)
                                                for image in images)
                or any(image.get('uri') and not image['uri'].startswith('data:') for image in images)):
            raise ValueError('Use a GLB with embedded textures to edit the rig.')
        bin_length, kind = struct.unpack_from('<II', mapped, bin_header)
        bin_start = bin_header + 8
        declared = buffers[0].get('byteLength')
        if (kind != BIN_CHUNK or not bin_length or bin_start + bin_length != len(mapped)
                or bin_length % 4 or type(declared) is not int or not 0 <= bin_length - declared <= 3):
            raise ValueError('The rig GLB has an unsupported binary layout.')
        with memoryview(mapped)[bin_start:] as binary:
            yield data, binary, hashlib.sha256(mapped).hexdigest()


def _float_accessor(data, binary, index, kind):
    accessors, views = data.get('accessors', []), data.get('bufferViews', [])
    if type(index) is not int or not 0 <= index < len(accessors):
        raise ValueError('The rig references an invalid accessor.')
    entry = accessors[index]
    view_index = entry.get('bufferView')
    if (entry.get('type') != kind or entry.get('componentType') != 5126 or entry.get('normalized')
            or 'sparse' in entry or type(view_index) is not int or not 0 <= view_index < len(views)):
        raise ValueError(f'The rig requires standard, uncompressed float {kind} data.')
    view = views[view_index]
    item_size = {'MAT4': 64, 'VEC3': 12, 'SCALAR': 4}[kind]
    count, start, size = entry.get('count'), view.get('byteOffset', 0), view.get('byteLength')
    offset, stride = entry.get('byteOffset', 0), view.get('byteStride', item_size)
    if (view.get('buffer') != 0 or 'EXT_meshopt_compression' in view.get('extensions', {})
            or any(type(value) is not int for value in (count, start, size, offset, stride))
            or count < 1 or start < 0 or size < 1 or offset < 0 or stride < item_size
            or start % 4 or offset % 4 or stride % 4
            or start + size > data['buffers'][0]['byteLength']
            or offset + (count - 1) * stride + item_size > size):
        raise ValueError('The rig contains an invalid or compressed accessor range.')
    values = accessor(data, binary, index)
    if not np.isfinite(values).all():
        raise ValueError('The rig contains non-finite bind or animation data.')
    return values


def _semantic(role):
    side, sep, suffix = role.partition('_')
    return side + sep + SEMANTIC_LABELS.get(suffix, suffix)


class _Rig:
    def __init__(self, data, binary, saved_mapping):
        skins = data.get('skins', [])
        if len(skins) != 1:
            raise ValueError('Rig refinement requires one humanoid skin.')
        self.nodes = data.get('nodes', [])
        self.joints = skins[0].get('joints', [])
        if (not isinstance(self.joints, list) or not 22 <= len(self.joints) <= 256
                or any(type(index) is not int or not 0 <= index < len(self.nodes) for index in self.joints)
                or len(set(self.joints)) != len(self.joints)):
            raise ValueError('The humanoid skin must have 22–256 distinct joint nodes.')
        if not any(node.get('skin') == 0 and 'mesh' in node for node in self.nodes):
            raise ValueError('The selected skin is not associated with a mesh.')
        if ('KHR_animation_pointer' in data.get('extensionsUsed', [])
                or any('VRMC_node_constraint' in node.get('extensions', {}) for node in self.nodes)):
            raise ValueError('Extension-driven animation or node constraints cannot be refined.')
        if {'EXT_meshopt_compression', 'KHR_draco_mesh_compression'} & set(data.get('extensionsRequired', [])):
            raise ValueError('Export the rig with an uncompressed mesh before editing.')
        self.parents, self.local, self.world, _, _ = gltf_rig(data)
        joint_set = set(self.joints)
        names = [self.nodes[index].get('name') for index in self.joints]
        if (any(not isinstance(name, str) or not name for name in names)
                or len(set(names)) != len(self.joints)):
            raise ValueError('The humanoid joints must have unique names.')
        self.ids = dict(zip(names, self.joints))
        self.children = {joint: [node for node in self.nodes[joint].get('children', []) if node in joint_set]
                         for joint in self.joints}
        roots = [index for index in self.joints if self.parents.get(index) not in joint_set]
        if len(roots) != 1:
            raise ValueError('Rig refinement requires one connected joint tree.')
        for joint in self.joints:
            node = self.nodes[joint]
            quaternion = np.asarray(node.get('rotation', [0, 0, 0, 1]), dtype=float)
            if (set(node) & {'mesh', 'skin', 'camera'} or abs(np.linalg.norm(quaternion) - 1.) > 1e-4
                    or np.max(abs(self.world[joint][:3, 3])) > 10000):
                raise ValueError('Apply unsupported joint transforms and detach linked mesh objects before editing.')
        self.inverse_bind = _float_accessor(data, binary, skins[0].get('inverseBindMatrices'), 'MAT4')
        if len(self.inverse_bind) != len(self.joints):
            raise ValueError('The skin does not have an inverse bind matrix for every joint.')
        self.inverse_bind = self.inverse_bind.astype(float).reshape(-1, 4, 4).transpose(0, 2, 1)
        condition = np.linalg.cond(self.inverse_bind[:, :3, :3])
        if (not np.allclose(self.inverse_bind[:, 3], [0, 0, 0, 1], rtol=0, atol=1e-6)
                or not np.isfinite(condition).all() or np.max(condition) > 1e4):
            raise ValueError('The rig contains unsupported inverse bind matrices.')

        self.low, self.high = posed_bounds(data, binary)
        self.mapping = self.humanoid_mapping(self.world, saved_mapping)
        self.helpers = advanced_twist_nodes(data, self.mapping, saved_mapping, self.parents, self.world)
        self.roles = {joint: _semantic(SOMA_TO_SEMANTIC[source]) for source, joint in self.mapping.items()}
        self.roles.update({helper: side + '_forearm_twist' for side, (helper, _, _) in self.helpers.items()})
        known_roles = set(self.roles.values())
        for role, name in (saved_mapping or {}).items():
            if isinstance(role, str) and isinstance(name, str) and name in self.ids:
                label = _semantic(role)
                if label not in known_roles:
                    self.roles.setdefault(self.ids[name], label)
                    known_roles.add(label)
        self.height = float(np.ptp([self.world[joint][1, 3] for joint in self.joints]))
        self.limits, self.translatable = {}, set()
        for joint in self.joints:
            neighbors = self.children[joint].copy()
            if self.parents.get(joint) in joint_set:
                neighbors.append(self.parents[joint])
            distances = [np.linalg.norm(self.world[neighbor][:3, 3] - self.world[joint][:3, 3])
                         for neighbor in neighbors]
            positive = [distance for distance in distances if distance > EPSILON_M]
            self.limits[joint] = 0.
            if ('matrix' not in self.nodes[joint]
                    and len(self.children[joint]) == len(self.nodes[joint].get('children', []))
                    and all('matrix' not in self.nodes[child] for child in self.children[joint])):
                self.translatable.add(joint)
                if positive:
                    self.limits[joint] = float(min(.08 * self.height, max(.012 * self.height, .45 * min(positive))))
        for helper, elbow, wrist in self.helpers.values():
            self.limits[helper] = 0.
            if helper not in self.translatable:
                self.limits[elbow] = self.limits[wrist] = 0.

    def humanoid_mapping(self, world, saved_mapping):
        points = {name: world[joint][:3, 3] for name, joint in self.ids.items()}
        names = {joint: name for name, joint in self.ids.items()}
        named_parents = {name: names.get(self.parents.get(joint)) for name, joint in self.ids.items()}
        mapped = infer_positions(points, named_parents, self.low, self.high)
        required = set(SOMA_TO_SEMANTIC.values())
        if not required <= mapped.keys():
            raise ValueError('The joint positions must follow a recognizable upright humanoid rig in A-pose or T-pose.')
        height = self.high[1] - self.low[1]
        if any(points[mapped[side + '_toe']][2] - points[mapped[side + '_foot']][2] < height * .005
               for side in ('left', 'right')):
            raise ValueError('The rig must face forward in its rest pose.')
        if saved_mapping and (not isinstance(saved_mapping, dict)
                              or any(saved_mapping[role] != mapped[role] for role in required & saved_mapping.keys())):
            raise ValueError('The saved humanoid mapping does not match the joint positions.')
        return {source: self.ids[mapped[role]] for source, role in SOMA_TO_SEMANTIC.items()}

    def report(self, data, revision):
        joints = []
        for joint in self.joints:
            parent = self.parents.get(joint)
            limit = self.limits[joint]
            joints.append(dict(id=str(joint), name=self.nodes[joint]['name'],
                               position=self.world[joint][:3, 3].tolist(),
                               parent_id=str(parent) if parent in self.limits else None,
                               semantic=self.roles.get(joint), editable=limit > 0, max_offset_m=limit))
        return dict(available=True, revision=revision, joints=joints,
                    preview={role: str(joint) for joint, role in self.roles.items()},
                    derived_joints=[dict(id=str(helper), anchors=[str(elbow), str(wrist)], factor=.5)
                                    for helper, elbow, wrist in self.helpers.values()],
                    clip_count=len(data.get('animations', [])),
                    coordinate_system='glTF', units='metres', up='Y')

    def offsets(self, edits):
        world_offsets = {}
        for change in edits:
            joint = int(change['id'])
            if joint not in self.limits:
                raise ValueError('The edited joint does not belong to this rig.')
            displacement = np.asarray(change['position']) - self.world[joint][:3, 3]
            distance = np.linalg.norm(displacement)
            if distance <= EPSILON_M:
                continue
            if not self.limits[joint]:
                raise ValueError(f'Joint {self.nodes[joint]["name"]} has an unsupported branch or transform.')
            if distance > self.limits[joint] + EPSILON_M:
                raise ValueError(f'Joint {self.nodes[joint]["name"]} exceeds its {self.limits[joint]:.3f} m adjustment limit.')
            world_offsets[joint] = displacement
        if not world_offsets:
            raise ValueError('Move at least one joint before creating a rig copy.')

        moved = len(world_offsets)
        local_offsets = {}
        zero = np.zeros(3)
        for helper, elbow, wrist in self.helpers.values():
            if elbow in world_offsets or wrist in world_offsets:
                centre = (self.world[elbow][:3, 3] + world_offsets.get(elbow, zero)
                          + self.world[wrist][:3, 3] + world_offsets.get(wrist, zero)) * .5
                world_offsets[helper] = centre - self.world[helper][:3, 3]
        for joint in self.joints:
            parent = self.parents.get(joint)
            offset = world_offsets.get(joint, zero) - world_offsets.get(parent, zero)
            if np.linalg.norm(offset) <= EPSILON_M:
                continue
            if parent in self.limits:
                segment = self.world[joint][:3, 3] - self.world[parent][:3, 3]
                original = np.linalg.norm(segment)
                if original > EPSILON_M and np.linalg.norm(segment + offset) < original * .2:
                    raise ValueError(f'The edit would collapse the joint segment at {self.nodes[joint]["name"]}.')
            local_offsets[joint] = np.linalg.solve(self.world[parent][:3, :3], offset) if parent is not None else offset
        return world_offsets, local_offsets, moved


def inspect_rig(source, target_mapping=None):
    """Inspect supported GLB joint heads in model-space metres, including a file revision."""
    with _open_glb(Path(source)) as (data, binary, revision):
        try:
            return _Rig(data, binary, target_mapping).report(data, revision)
        except (KeyError, IndexError, TypeError, OverflowError, np.linalg.LinAlgError) as error:
            raise ValueError('The GLB contains invalid humanoid rig data.') from error


def _append(data, extra, original_length, values, kind):
    index = append_access(data, extra, values, kind)
    data['bufferViews'][-1]['byteOffset'] += original_length
    return index


def _rebase_translations(data, binary, extra, offsets):
    rebased = 0
    for clip in data.get('animations', []):
        channels, samplers = clip['channels'], clip['samplers']
        references = Counter(channel['sampler'] for channel in channels)
        sources = samplers.copy()
        affected = set()
        for channel in channels:
            target = channel['target']
            if 'KHR_animation_pointer' in target.get('extensions', {}):
                raise ValueError('Extension-driven animation cannot be refined.')
            node = target.get('node')
            if target.get('path') != 'translation' or node not in offsets:
                continue
            if node in affected:
                raise ValueError('A clip contains duplicate translations for an edited joint.')
            affected.add(node)
            index = channel['sampler']
            if type(index) is not int or not 0 <= index < len(sources):
                raise ValueError('An edited clip references an invalid sampler.')
            source = sources[index]
            if source.get('extensions') or channel.get('extensions') or target.get('extensions'):
                raise ValueError('An edited joint uses an unsupported animation extension.')
            mode = source.get('interpolation', 'LINEAR')
            if mode not in ('LINEAR', 'STEP', 'CUBICSPLINE'):
                raise ValueError('An edited joint uses an unsupported interpolation mode.')
            keys = _float_accessor(data, binary, source['output'], 'VEC3')
            times = _float_accessor(data, binary, source['input'], 'SCALAR')
            if len(keys) != len(times) * (3 if mode == 'CUBICSPLINE' else 1):
                raise ValueError('An edited clip has mismatched keyframe counts.')
            if np.any(np.diff(times[:, 0]) <= 0):
                raise ValueError('An edited clip has invalid keyframe timing.')
            rows = slice(1, None, 3) if mode == 'CUBICSPLINE' else slice(None)
            keys[rows] = keys[rows].astype(float) + offsets[node]
            if not np.isfinite(keys).all():
                raise ValueError('An edited translation would exceed the GLB numeric range.')
            output = _append(data, extra, len(binary), keys, 'VEC3')
            replacement = {**source, 'output': output}
            references[index] -= 1
            if references[index] == 0:
                samplers[index] = replacement
            else:
                channel['sampler'] = len(samplers)
                samplers.append(replacement)
            rebased += 1
    return rebased


def _verify_world(data, rig, offsets, target_mapping):
    _, _, world, _, _ = gltf_rig(data)
    for index, previous in rig.world.items():
        wanted = previous.copy()
        if index in offsets:
            wanted[:3, 3] += offsets[index]
        if not np.allclose(world[index], wanted, rtol=0, atol=4 * EPSILON_M):
            raise ValueError('The edit moved an untouched joint or changed an axis.')
    if rig.humanoid_mapping(world, target_mapping) != rig.mapping:
        raise ValueError('The edit changes how the humanoid joints are recognized. Use a smaller adjustment.')
    advanced_twist_nodes(data, rig.mapping, target_mapping, rig.parents, world)
    return world


def _rebind(data, rig, binary, extra, offsets, world):
    old_joint_matrices = np.stack([rig.world[joint] for joint in rig.joints])
    new_joint_matrices = np.stack([world[joint] for joint in rig.joints])
    old_palette = old_joint_matrices @ rig.inverse_bind
    new_bind = rig.inverse_bind.copy()
    for index, joint in enumerate(rig.joints):
        if joint in offsets:
            new_bind[index] = np.linalg.solve(new_joint_matrices[index], old_palette[index])
    stored = new_bind.astype('<f4')
    error = float(np.max(abs(new_joint_matrices @ stored - old_palette)))
    if not math.isfinite(error) or error > max(2e-6, rig.height * 2e-6):
        raise ValueError('The inverse-bind precision would change the rest surface.')
    data['skins'][0]['inverseBindMatrices'] = _append(
        data, extra, len(binary), stored.transpose(0, 2, 1).reshape(len(stored), 16), 'MAT4')
    return error


def _write_glb(destination, data, binary, extra):
    length = len(binary) + len(extra)
    padding = b'\0' * (-length % 4)
    data['buffers'][0]['byteLength'] = length
    descriptor = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    descriptor += b' ' * (-len(descriptor) % 4)
    header = struct.pack('<4sIIII', b'glTF', 2, 28 + len(descriptor) + length + len(padding),
                         len(descriptor), JSON_CHUNK)
    with TemporaryDirectory(prefix='.rig-refinement-', dir=destination.parent) as folder:
        staged = Path(folder) / 'model.glb'
        with staged.open('wb') as stream:
            stream.write(header)
            stream.write(descriptor)
            stream.write(struct.pack('<II', length + len(padding), BIN_CHUNK))
            stream.write(binary)
            stream.write(extra)
            stream.write(padding)
        validate_glb(staged)
        staged.rename(destination)


def _prepare_edit(data, binary, revision, options, target_mapping):
    if revision != options['revision']:
        raise ValueError('The source rig changed. Reopen the joint editor.')
    rig = _Rig(data, binary, target_mapping)
    world_offsets, local_offsets, user_changes = rig.offsets(options['joints'])
    for joint, offset in local_offsets.items():
        data['nodes'][joint]['translation'] = (rig.local[joint][:3, 3] + offset).tolist()
    world = _verify_world(data, rig, world_offsets, target_mapping)
    return rig, world_offsets, local_offsets, user_changes, world


def validate_refinement_against(source, recipe, target_mapping=None):
    """Check the request and edited skeleton before scheduling worker publication."""
    options = validate_rig_refinement(recipe)
    with _open_glb(Path(source)) as (data, binary, revision):
        try:
            _prepare_edit(data, binary, revision, options, target_mapping)
        except (KeyError, IndexError, TypeError, OverflowError, np.linalg.LinAlgError) as error:
            raise ValueError('The GLB contains invalid humanoid rig data.') from error
    return options


def write_refined_rig(source, destination, recipe, target_mapping=None):
    """Stage a position-only revision; relative translation tracks use the new rest pose."""
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve() or destination.exists():
        raise ValueError('Write the refined rig to a new GLB file.')
    options = validate_rig_refinement(recipe)
    with _open_glb(source) as (data, binary, revision):
        try:
            rig, world_offsets, local_offsets, user_changes, world = _prepare_edit(
                data, binary, revision, options, target_mapping)
            extra = bytearray()
            bind_error = _rebind(data, rig, binary, extra, world_offsets, world)
            tracks = _rebase_translations(data, binary, extra, local_offsets)
        except (KeyError, IndexError, TypeError, OverflowError, np.linalg.LinAlgError) as error:
            raise ValueError('The GLB contains invalid humanoid rig or animation data.') from error
        _write_glb(destination, data, binary, extra)
        return dict(version=1, source_revision=revision, joints_moved=user_changes,
                    derived_joints_moved=len(world_offsets) - user_changes,
                    compensated_joints=len(local_offsets.keys() - world_offsets.keys()),
                    translations_rebased=tracks, clips_preserved=len(data.get('animations', [])),
                    max_rest_palette_error=bind_error, original_binary_prefix_preserved=True,
                    joints=options['joints'])

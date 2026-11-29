"""Save and apply a generated preview clip on rigs with the same rest skeleton."""

import copy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import uuid

import numpy as np

from api_contract import GeneratedAnimationCreate
from creature_rig_detection import detect_creature_glb
from generated_animations import MAX_ENTRIES, PROVENANCE_FIELDS, clip_name, digest, list_records, record
from generated_bound_preview import MAX_PREVIEW_BYTES, build_geometry, read_accessor
from generated_motion import _write_atomic, append_clip, gltf_rig, resolve_target_mapping, verify_preservation, write_glb
from glb_data import read as read_glb
from studio_workspace import ID, read, write


BOUND_FAMILIES = frozenset({'humanoid', 'bird', 'quadruped', 'dragon', 'centaur', 'creature', 'serpentine', 'winged',
                            'aquatic', 'mechanical', 'object'})
MAX_SOURCE_BYTES = 512 * 1024**2


def _rig(document):
    skins = document.get('skins', [])
    joints = skins[0]['joints'] if len(skins) == 1 else []
    nodes = document['nodes']
    if (not isinstance(joints, list) or not 2 <= len(joints) <= 512
            or any(type(index) is not int or not 0 <= index < len(nodes) for index in joints)
            or len(set(joints)) != len(joints)):
        raise ValueError('Use a single connected skeleton with valid joint indices.')
    parents, local, world, _, _ = gltf_rig(document)
    names = {index: nodes[index].get('name') for index in joints}
    if any(not isinstance(name, str) or not name for name in names.values()) or len(set(names.values())) != len(names):
        raise ValueError('The rig needs distinct joint names.')
    descriptors = {}
    roots = []
    for index, name in names.items():
        parent = parents.get(index)
        while parent is not None and parent not in names:
            parent = parents.get(parent)
        if parent is None:
            roots.append(index)
        # Matrices capture the local animation basis and the bind placement.
        transforms = np.round(np.r_[local[index].ravel(), world[index].ravel()], 6)
        transforms[transforms == 0] = 0
        descriptors[name] = [names.get(parent), transforms.tolist()]
    if len(roots) != 1:
        raise ValueError('The rig must have one root.')
    encoded = json.dumps(descriptors, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    root = roots[0]
    parent_matrix = world.get(parents.get(root), np.eye(4))
    return hashlib.sha256(encoded).hexdigest(), names, root, parent_matrix[:3, :3]


def validate_creature_target(document, manifest):
    signature, _, _, _ = _rig(document)
    if signature != manifest.get('rig_signature'):
        raise ValueError('This motion requires the same rest skeleton as its saved preview.')


def _tracks(document, payload, clip, names, root):
    if 'matrix' in document['nodes'][root]:
        raise ValueError('The creature root must use TRS transforms.')
    times = translations = None
    rotations = {}
    for channel in clip['channels']:
        index, path = (channel['target'][key] for key in ('node', 'path'))
        if index not in names or 'matrix' in document['nodes'][index]:
            raise ValueError('Generated tracks must animate joints with TRS transforms.')
        sampler_index = channel['sampler']
        if type(sampler_index) is not int or not 0 <= sampler_index < len(clip['samplers']):
            raise ValueError('The bound clip references an invalid sampler.')
        sampler = clip['samplers'][sampler_index]
        if sampler.get('interpolation', 'LINEAR') != 'LINEAR':
            raise ValueError('The creature clip must use sampled linear tracks.')
        keys = read_accessor(document, payload, sampler['input'], 'SCALAR', (5126,), 361).ravel()
        if (len(keys) < 2 or keys[0] != 0
                or np.max(np.abs(keys - np.arange(len(keys))/30)) > 1e-5):
            raise ValueError('The creature clip must be sampled at 30 fps.')
        if times is not None and not np.array_equal(keys, times):
            raise ValueError('The creature animation channels must share a timeline.')
        times = keys
        if path == 'rotation' and index not in rotations:
            values = read_accessor(document, payload, sampler['output'], 'VEC4', (5126,), 361)
            if len(values) != len(keys) or np.max(abs(np.linalg.norm(values, axis=1) - 1)) > 1e-3:
                raise ValueError('The creature clip has invalid joint rotations.')
            rotations[index] = values
        elif path == 'translation' and index == root and translations is None:
            values = read_accessor(document, payload, sampler['output'], 'VEC3', (5126,), 361)
            if len(values) != len(keys) or np.max(abs(values)) > 100:
                raise ValueError('The creature clip root is out of range.')
            translations = values
        else:
            raise ValueError('Use only unique joint rotations and a single root translation track.')
    if not rotations or times is None:
        raise ValueError('The creature preview must contain an animated skeleton.')
    if translations is None:
        translations = np.tile(document['nodes'][root].get('translation', [0, 0, 0]), (len(times), 1))
    return times, rotations, translations


def _bound_family(document, payload, family):
    if not isinstance(family, str) or family not in BOUND_FAMILIES:
        raise ValueError('The generated motion uses an unsupported rig family.')
    if family == 'humanoid':
        resolve_target_mapping(document, payload)
    if family in ('bird', 'quadruped', 'dragon', 'centaur'):
        detected = detect_creature_glb(document)
        if detected['family'] != family or detected['status'] != 'detected':
            raise ValueError('The generated asset does not match the selected rig family.')
    return family


def finish_bound_source(folder, source, provenance, *, authored_clip_name=None):
    """Complete an admitted rig-bound generation with one compact, validated GLB preview."""
    folder, source = Path(folder), Path(source)
    manifest = read(folder/'manifest.json')
    state = read(folder/'status.json', {}).get('state')
    if state not in ('queued', 'running'):
        raise ValueError('This animation is no longer being generated.')
    if source.is_symlink() or not 0 < source.stat().st_size <= MAX_SOURCE_BYTES:
        raise ValueError('The generated source GLB exceeds its size limit.')
    label = manifest.get('clip_name')
    if not isinstance(label, str) or not label.strip() or len(label) > 120:
        raise ValueError('The pending animation has no valid clip name.')
    name = authored_clip_name if authored_clip_name is not None else label
    document, binary = read_glb(source)
    matches = [clip for clip in document.get('animations', []) if clip.get('name') == name]
    if len(matches) != 1:
        raise ValueError('The generated GLB must contain exactly one matching animation.')
    family = _bound_family(document, binary, manifest.get('family', 'creature'))
    signature, names, root, _ = _rig(document)
    expected = manifest.get('rig_signature')
    if expected is not None and expected != signature:
        raise ValueError('The generated GLB changed the source rest skeleton.')
    times, rotations, translations = _tracks(document, binary, matches[0], names, root)
    if 'frames' in manifest and manifest['frames'] != len(times):
        raise ValueError('The generated motion does not match the requested frame count.')
    preview, payload, summary = build_geometry(document, binary)
    metadata = {key: value for key, value in provenance.items() if key in PROVENANCE_FIELDS}
    append_clip(preview, payload, label, times, rotations, translations, root,
                {'trellis_generated': {'family': family, 'animation_id': manifest['id'],
                                       'engine': metadata.get('engine')}})

    with TemporaryDirectory(prefix='.bound-motion-', dir=folder) as temporary:
        path = Path(temporary)/'preview.glb'
        write_glb(path, preview, payload)
        if path.stat().st_size > MAX_PREVIEW_BYTES:
            raise ValueError('The animation preview exceeds its download budget.')
        verified, body = read_glb(path)
        saved_signature, saved_names, saved_root, _ = _rig(verified)
        if saved_signature != signature or len(verified.get('animations', [])) != 1:
            raise ValueError('The saved preview changed its rest skeleton or animation set.')
        saved_times, saved_rotations, saved_translations = _tracks(
            verified, body, verified['animations'][0], saved_names, saved_root)
        if (not np.array_equal(times, saved_times) or not np.array_equal(translations, saved_translations)
                or rotations.keys() != saved_rotations.keys()
                or not all(np.array_equal(rotations[index], saved_rotations[index]) for index in rotations)):
            raise ValueError('The saved preview changed the generated animation samples.')
        if read(folder/'status.json', {}).get('state') not in ('queued', 'running'):
            raise ValueError('This animation is no longer being generated.')
        manifest.update(family=family, rig_signature=signature, preview_root=names[root], fps=30,
                        frames=len(times), playback_duration_s=float(times[-1]), provenance=metadata,
                        preview_geometry=summary, files={'preview.glb': {
                            'sha256': digest(path), 'bytes': path.stat().st_size}})
        path.replace(folder/'preview.glb')
        write(folder/'manifest.json', manifest)
        write(folder/'status.json', dict(state='done', stage='Animation saved to My animations', progress=100))
    return record(folder)


def import_creature_preview(library_root, preview, *, name, prompt, seed, source_model_id, provenance):
    """Trusted local import of a verified, animated bird preview into one workspace."""
    if not ID.fullmatch(source_model_id):
        raise ValueError('Choose the model used for creature generation.')
    values = GeneratedAnimationCreate(name=name, prompt=prompt, seed=seed).model_dump(exclude={'duration'})
    preview = Path(preview)
    if preview.is_symlink() or preview.stat().st_size > 16 * 1024**2:
        raise ValueError('The creature preview exceeds its size limit.')
    document, payload = read_glb(preview)
    detection = detect_creature_glb(document)
    if detection['family'] != 'bird' or detection['status'] != 'detected':
        raise ValueError('The preview must contain a recognized bird rig.')
    if len(document.get('animations', [])) != 1:
        raise ValueError('The creature preview must contain exactly one clip.')
    signature, names, root_bone, _ = _rig(document)
    clip = document['animations'][0]
    times, _, _ = _tracks(document, payload, clip, names, root_bone)
    root = Path(library_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if len(list_records(root)) >= MAX_ENTRIES:
        raise ValueError('The personal animation library has reached its limit.')
    identifier = uuid.uuid4().hex
    label = clip_name(identifier, values['name'])
    clip['name'] = label
    with TemporaryDirectory(prefix='.creature-motion-', dir=root) as temporary:
        stage = Path(temporary)
        write_glb(stage/'preview.glb', document, payload)
        manifest = dict(
            values, id=identifier, family='bird', rig_signature=signature, source_model_id=source_model_id,
            created=time.time(), fps=30, frames=len(times), duration=round(float(times[-1]), 3),
            clip_name=label, preview_root=names[root_bone],
            provenance={key: value for key, value in provenance.items() if key in PROVENANCE_FIELDS},
            files={'preview.glb': {'sha256': digest(stage/'preview.glb'), 'bytes': (stage/'preview.glb').stat().st_size}},
        )
        write(stage/'manifest.json', manifest)
        write(stage/'status.json', dict(state='done', stage='Animation saved to My animations', progress=100))
        stage.rename(root/identifier)
    return record(root/identifier)


def append_creature_preview(source, destination, *, library, manifest, in_place):
    source, destination, library = Path(source), Path(destination), Path(library)
    if destination.resolve() == source.resolve() or destination.exists():
        raise ValueError('Apply the saved motion to a new staged GLB.')
    path = library/'preview.glb'
    if path.is_symlink() or digest(path) != manifest['files']['preview.glb']['sha256']:
        raise ValueError('The saved creature motion preview has changed.')
    preview, payload = read_glb(path)
    signature, names, root, _ = _rig(preview)
    if signature != manifest['rig_signature']:
        raise ValueError('The saved creature motion rig has changed.')
    clip, = preview['animations']
    if clip.get('name') != manifest['clip_name']:
        raise ValueError('The saved motion clip name has changed.')
    times, rotations, translations = _tracks(preview, payload, clip, names, root)
    before, original = read_glb(source)
    target_signature, target_names, target_root, root_axes = _rig(before)
    if target_signature != signature:
        raise ValueError('This motion requires the same rest skeleton as its saved preview.')
    target_joints = {name: index for index, name in target_names.items()}
    mapped_rotations = {target_joints[names[index]]: values for index, values in rotations.items()}
    if any('matrix' in before['nodes'][index] for index in {*mapped_rotations, target_root}):
        raise ValueError('Animated joints on the target must use TRS transforms.')
    if in_place:
        travel = (translations - translations[0]) @ root_axes.T
        travel[:, 1] = 0
        translations = translations - np.linalg.solve(root_axes, travel.T).T
    updated, binary = copy.deepcopy(before), bytearray(original)
    family = manifest.get('family', 'bird')
    append_clip(updated, binary, manifest['clip_name'], times, mapped_rotations, translations, target_root,
                {'trellis_generated': {'family': family, 'animation_id': manifest['id'],
                                      'engine': manifest['provenance'].get('engine'), 'in_place': in_place}})
    _write_atomic(destination, updated, binary)
    applied, written = read_glb(destination)
    return dict(clip=manifest['clip_name'], family=family, animated_bones=len(mapped_rotations),
                duration_s=float(times[-1]), preservation=verify_preservation(before, original, applied, written))

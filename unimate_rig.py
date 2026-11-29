"""Select a rest skeleton and map native UniMate motion back to glTF."""

from collections import defaultdict

import numpy as np
from scipy.spatial.transform import Rotation

from creature_rig_detection import detect_creature_glb
from generated_motion import gltf_rig
from glb_data import accessor


MIN_JOINTS, MAX_JOINTS = 5, 71
NATIVE_CREATURE_FAMILIES = frozenset({'bird', 'quadruped', 'dragon', 'centaur'})
HUMAN = dict(root='Hips', spine='Spine', spine_1='Spine', spine_2='Spine', neck='Neck', head='Head')
LIMBS = dict(leg='Thigh', shin='Shin', foot='Foot', toe='Toe', clavicle='Shoulder',
             arm='Upper Arm', forearm='Forearm', hand='Hand', forearm_twist='Forearm Twist')
HUMAN.update({f'{side}_{part}': f'{side.title()} {label}' for side in ('left', 'right') for part, label in LIMBS.items()})


def rest_rig(document):
    skins, nodes = document.get('skins', []), document.get('nodes', [])
    joints = skins[0].get('joints', []) if len(skins) == 1 else []
    if not MIN_JOINTS <= len(joints) <= MAX_JOINTS:
        raise ValueError('UniMate requires one skin with 5 to 71 joints.')
    if len(joints) != len(set(joints)) or any(type(i) is not int or not 0 <= i < len(nodes) for i in joints):
        raise ValueError('The skin contains invalid joint references.')
    names = {i: nodes[i].get('name') for i in joints}
    if any(not isinstance(name, str) or not name or len(name.encode('utf-8')) > 63 for name in names.values()):
        raise ValueError('UniMate requires Blender-compatible joint names up to 63 UTF-8 bytes.')
    if len(set(names.values())) != len(joints) or any('matrix' in nodes[i] for i in joints):
        raise ValueError('UniMate requires distinct joint names and TRS transforms.')
    if not any(node.get('skin') == 0 and 'mesh' in node for node in nodes):
        raise ValueError('The rig needs a skinned mesh.')
    parents, _, world, _, _ = gltf_rig(document)
    hierarchy = {}
    for i in joints:
        parent = parents.get(i)
        while parent is not None and parent not in names:
            parent = parents.get(parent)
        hierarchy[i] = parent
    roots = [i for i in joints if hierarchy[i] is None]
    if len(roots) != 1:
        raise ValueError('UniMate requires one connected joint tree.')
    return names, hierarchy, world, roots[0]


def horizontal(vector):
    vector = np.asarray(vector, dtype=float).copy()
    vector[1] = 0.
    length = float(np.linalg.norm(vector))
    return vector / length if length > 1e-8 else np.zeros(3)


def facing_from_pair(heads, right, left):
    return horizontal(np.cross(heads[left] - heads[right], [0., 1., 0.]))


def humanoid_plan(mapping, names, hierarchy, heads):
    required = set(HUMAN) - {'left_forearm_twist', 'right_forearm_twist'}
    if not isinstance(mapping, dict) or not required <= mapping.keys():
        raise ValueError('A current humanoid rig mapping is required.')
    index = {name: i for i, name in names.items()}
    if (any(not isinstance(mapping[key], str) or mapping[key] not in index for key in required)
            or len({mapping[key] for key in required}) != len(required)):
        raise ValueError('The saved humanoid mapping does not match the skin.')
    joints = {role: index[mapping[role]] for role in required}
    root, head = joints['root'], joints['head']
    height = float(heads[head][1] - min(point[1] for point in heads.values()))
    right, left = joints['right_leg'], joints['left_leg']
    forward = facing_from_pair(heads, right, left)
    if height <= .05 or heads[head][1] - heads[root][1] <= .2 * height:
        raise ValueError('Prepare the rig in an upright humanoid rest pose.')
    for side in ('left', 'right'):
        chain = [joints[f'{side}_{role}'] for role in ('leg', 'shin', 'foot', 'toe')]
        arm = [joints[f'{side}_{role}'] for role in ('clavicle', 'arm', 'forearm', 'hand')]
        if any(hierarchy[b] != a for path in ([root, *chain], arm) for a, b in zip(path, path[1:])):
            raise ValueError('The saved humanoid limb chains do not match the rest rig.')
        thigh, knee, foot, toe = (heads[i] for i in chain)
        if min(thigh[1] - knee[1], knee[1] - foot[1]) < .065 * height or (toe - foot) @ forward < .005 * height:
            raise ValueError('The humanoid rest stance or forward direction is uncertain.')
    labels = {mapping[role]: label for role, label in HUMAN.items()
              if isinstance(mapping.get(role), str) and mapping[role] in index}
    return 'humanoid', right, left, forward, labels


def creature_plan(document, names, hierarchy, heads, root, surface_points):
    report = detect_creature_glb(document, surface_points=surface_points)
    family = report['family']
    if report['status'] != 'detected':
        raise ValueError(report['reason'])
    if family not in NATIVE_CREATURE_FAMILIES:
        raise ValueError('UniMate supports recognized birds, quadrupeds, four-legged dragons with two wings, and centaurs.')
    forward = np.array(report['forward'], dtype=float)
    legs = report['legs']
    if family == 'bird':
        left, right = (report['wings'][side][0] for side in ('left', 'right'))
    else:
        pairs = [(legs[f'{end}_right'][0], legs[f'{end}_left'][0]) for end in ('hind', 'front')]
        right, left = max(pairs, key=lambda pair: float(facing_from_pair(heads, *pair) @ forward))

    if facing_from_pair(heads, right, left) @ forward < .70:
        raise ValueError('The recognized creature has no reliable pair of forward-facing joints.')

    labels = {root: 'Hips'}
    for role, chain in legs.items():
        side = role.rsplit('_', 1)[-1].title()
        if family == 'centaur':
            front = role.startswith('front_')
            for joint in chain[:-1]:
                labels[joint] = f'{side} Front Leg' if front else f'{side} Hind Leg'
            labels[chain[-1]] = f'{side} Front Hoof' if front else f'{side} Rear Hoof'
            continue
        if family == 'bird':
            leg_parts = ('Thigh', 'Shin', 'Foot', 'Toe')
        else:
            leg_parts = (('Upper Arm', 'Forearm', 'Hand', 'Finger') if role.startswith('front_')
                         else ('Thigh', 'Shin', 'Foot', 'Toe') if len(chain) <= 3
                         else ('Thigh', 'Shin', 'Fetlock', 'Foot', 'Toe'))
        for step, j in enumerate(chain):
            labels[j] = f'{side} {leg_parts[min(step, len(leg_parts) - 1)]}'
    children = defaultdict(set)
    for j, parent in hierarchy.items():
        children[parent].add(j)
    if family == 'centaur':
        torso = report['torso']
        for joint in torso:
            if joint != root:
                labels[joint] = 'Spine'
        if len(torso) > 1 and torso[-2] != root:
            labels[torso[-2]] = 'Chest'
        if torso[-1] != root:
            labels[torso[-1]] = 'Neck'
        head = report['head']
        labels[head] = 'Head'
        pending = list(children[head])
        while pending:
            joint = pending.pop()
            labels[joint] = 'Head' if children[joint] else 'Head End'
            pending.extend(children[joint])
        for side, arm in report['arms'].items():
            side = side.title()
            parts = ('Shoulder', 'Upper Arm', 'Forearm', 'Hand') if len(arm) >= 4 else ('Upper Arm', 'Forearm', 'Hand')
            # A low clavicle helper can lead from the chest to the fitted shoulder.
            shoulder_parent = hierarchy[arm[0]]
            if shoulder_parent is not None and shoulder_parent not in torso and children[shoulder_parent] == {arm[0]}:
                labels[shoulder_parent] = f'{side} Shoulder'
            for joint, part in zip(arm, parts):
                labels[joint] = f'{side} {part}'
            wrist = arm[min(len(arm), len(parts)) - 1]
            fingers = list(children[wrist])
            while fingers:
                joint = fingers.pop()
                labels[joint] = f'{side} Finger' if children[joint] else f'{side} Finger End'
                fingers.extend(children[joint])
    for side, chain in report.get('wings', {}).items():
        if family == 'dragon':
            # A dragon membrane can have several fingers below one wing root.
            pending = [chain[0]]
            while pending:
                joint = pending.pop()
                labels[joint] = f'{side.title()} Wing' + ('' if children[joint] else ' End')
                pending.extend(children[joint])
        else:
            labels.update({j: f'{side.title()} Wing' for j in chain})
            labels[chain[-1]] += ' End'
    tail = report.get('tail', [])
    if tail:
        labels.update({j: 'Tail' for j in tail})
        labels[tail[-1]] = 'Tail End'

    if family == 'centaur':
        # In a hybrid the front of the horse lies underneath the human head.
        # The remaining central connectors are spine, irrespective of their forward position.
        for joint in list(labels):
            parent = hierarchy[joint]
            while parent is not None and parent not in labels:
                labels[parent] = 'Spine'
                parent = hierarchy[parent]
        return family, right, left, forward, {name: labels.get(j, 'Bone') for j, name in names.items()}

    # Label the limb-free central branches only where a head or tail is apparent
    # from the already validated axis. The facing direction never depends on them.
    central = [j for j in names if j not in labels]
    if central:
        points = np.array(list(heads.values()))
        projected = {j: float((heads[j] - heads[root]) @ forward) for j in central}
        span = float(np.ptp(points @ forward))
        for j in central:
            midpoint = projected[j]
            if midpoint < -.16 * span:
                part = 'Tail' if children[j] else 'Tail End'
            elif midpoint > .34 * span:
                part = 'Head' if children[j] else 'Head End'
            elif midpoint > .22 * span:
                part = 'Neck'
            else:
                part = 'Spine'
            labels[j] = part
    return family, right, left, forward, {names[j]: label for j, label in labels.items()}


def anatomy(document, model_result, *, surface_points=None):
    names, hierarchy, world, root = rest_rig(document)
    heads = {j: world[j][:3, 3] for j in names}
    mapping = (model_result or {}).get('humanoid_mapping')
    if mapping:
        family, right, left, forward, labels = humanoid_plan(mapping, names, hierarchy, heads)
    else:
        family, right, left, forward, labels = creature_plan(document, names, hierarchy, heads, root, surface_points)
    annotation = {'format': 'rig_preprocess-annotation/1', 'asset': 'studio_rig',
                  'face_pair': {'right': names[right], 'left': names[left], 'body_axis': False},
                  'joints': [{'raw': name, 'label': labels.get(name, 'Bone')} for name in names.values()]}
    return {'family': family, 'forward': forward.tolist(), 'joint_count': len(names), 'annotation': annotation}


def unweighted_root_prefix(document, binary):
    """Identify unweighted single-child root controls the preprocessor may omit."""
    names, hierarchy, _, root = rest_rig(document)
    children = defaultdict(list)
    for j, parent in hierarchy.items():
        children[parent].append(j)
    candidates = []
    while len(children[root]) == 1:
        candidates.append(root)
        root = children[root][0]
    if not candidates:
        return []

    skin = document['skins'][0]['joints']
    slots = {joint: i for i, joint in enumerate(skin)}
    weighted = set()
    for mesh in {node['mesh'] for node in document['nodes'] if node.get('skin') == 0 and 'mesh' in node}:
        for primitive in document['meshes'][mesh]['primitives']:
            attributes = primitive['attributes']
            sets = sorted(key[7:] for key in attributes if key.startswith('JOINTS_'))
            if not sets:
                raise ValueError('The mesh does not contain readable skin weights.')
            for number in sets:
                joints = accessor(document, binary, attributes['JOINTS_' + number])
                weights = accessor(document, binary, attributes['WEIGHTS_' + number])
                if joints.shape != weights.shape or not np.isfinite(weights).all() or np.any(joints >= len(skin)):
                    raise ValueError('The mesh contains invalid skin weights.')
                weighted.update(np.unique(joints[weights > 0]).tolist())
    allowed = []
    for joint in candidates:
        if slots[joint] in weighted:
            break
        allowed.append(names[joint])
    return allowed


def validate_conditioning_names(source_names, retained_names, allowed_prefix):
    source, retained = set(source_names), set(retained_names)
    cropped = source - retained
    if (len(retained_names) != len(retained) or retained - source
            or cropped != set(allowed_prefix[:len(cropped)])):
        raise ValueError('The prepared skeleton does not match the original rig.')
    return cropped


def rotation_6d(values):
    x, y = values[..., :3], values[..., 3:]
    x_norm = np.linalg.norm(x, axis=-1, keepdims=True)
    y_norm = np.linalg.norm(y, axis=-1, keepdims=True)
    with np.errstate(invalid='ignore', divide='ignore'):
        x = x / x_norm
        cross = np.cross(x, y / y_norm)
        sine = np.linalg.norm(cross, axis=-1, keepdims=True)
        z = cross / sine
        y = np.cross(z, x)
    valid = (x_norm[..., 0] > 1e-6) & (y_norm[..., 0] > 1e-6) & (sine[..., 0] > 1e-6)
    result = np.stack((x, y, z), axis=-1)
    result[~valid] = np.eye(3)
    return result


def decode(raw, parents, offsets):
    """Invert UniMate's parent-slot relative rotations and root trajectory."""
    frames, joints, _ = raw.shape
    slots = rotation_6d(np.asarray(raw[:, :, 3:9], dtype=float))
    copies = np.zeros((frames, joints, 3, 3))
    acted = np.unique(parents[1:])
    for index, parent in enumerate(parents[1:], 1):
        copies[:, parent] += slots[:, index]
    u, _, vh = np.linalg.svd(copies[:, acted])
    u[..., -1] *= np.sign(np.linalg.det(u @ vh))[..., None]
    local = np.broadcast_to(np.eye(3), (frames, joints, 3, 3)).copy()
    local[:, acted] = u @ vh
    velocities = np.zeros((frames, 3))
    velocities[1:, [0, 2]] = raw[:-1, 0][:, [9, 11]]
    root = np.cumsum(np.einsum('tji,tj->ti', slots[:, 0], velocities), axis=0)
    root[:, 1] = raw[:, 0, 1]
    world = local.copy()
    points = np.empty((frames, joints, 3))
    points[:, 0] = root
    rest = offsets.copy()
    for index, parent in enumerate(parents[1:], 1):
        rest[index] += rest[parent]
        points[:, index] = points[:, parent] + world[:, parent] @ offsets[index]
        world[:, index] = world[:, parent] @ local[:, index]
    return rest, world, points


def fit_similarity(before, after):
    centred_before, centred_after = before - before.mean(0), after - after.mean(0)
    squared_span = np.square(centred_before).sum()
    if squared_span < 1e-12:
        raise ValueError('The UniMate rest skeleton has no usable extent.')
    u, singular, vh = np.linalg.svd(centred_after.T @ centred_before)
    correction = np.array([1., 1., np.linalg.det(u @ vh)])
    rotation = (u * correction) @ vh
    scale = float((singular * correction).sum() / squared_span)
    translation = after.mean(0) - scale * (rotation @ before.mean(0))
    residual = np.linalg.norm(after - (scale * before @ rotation.T + translation), axis=1)
    if scale <= 0 or residual.max() > max(1e-6, .002 * np.ptp(after, axis=0).max()):
        raise ValueError('The original and UniMate rest skeletons differ.')
    return rotation, scale, translation, residual


def continuous_quaternions(values):
    quats = Rotation.from_matrix(values).as_quat()
    steps = np.sum(quats[1:] * quats[:-1], axis=1)
    quats[1:] *= np.cumprod(np.where(steps < 0., -1., 1.))[:, None]
    return quats.astype('<f4')


def encode(document, raw, condition, allowed_prefix=()):
    names, hierarchy, _, original_root = rest_rig(document)
    parents = np.asarray(condition['parents'], dtype=int)
    offsets = np.asarray(condition['tpos_offsets'], dtype=float)
    ordered_names = [str(name) for name in condition['joint_names']]
    joints = len(ordered_names)
    if raw.shape != (60, joints, 12) or not np.isfinite(raw).all():
        raise ValueError('UniMate must return 60 finite poses on the complete original skeleton.')
    validate_conditioning_names(names.values(), ordered_names, allowed_prefix)
    if (parents.shape != (joints,) or offsets.shape != (joints, 3) or parents[0] != -1
            or not np.isfinite(offsets).all() or any(not 0 <= parent < i for i, parent in enumerate(parents[1:], 1))):
        raise ValueError('Invalid UniMate parent order or rest offsets.')
    by_name = {name: i for i, name in names.items()}
    indices = [by_name[name] for name in ordered_names]
    canonical_order = {node: i for i, node in enumerate(indices)}
    for i, node in enumerate(indices):
        parent = hierarchy[node]
        while parent is not None and parent not in canonical_order:
            parent = hierarchy[parent]
        if canonical_order.get(parent, -1) != parents[i]:
            raise ValueError('The UniMate and Studio parent chains differ.')
    source_parents, local, rest, source_axes, order = gltf_rig(document)
    canonical_rest, canonical_axes, canonical_points = decode(raw, parents, offsets)
    original_rest = np.array([rest[i][:3, 3] for i in indices])
    alignment, scale, origin, residual = fit_similarity(canonical_rest, original_rest)
    desired_points = scale * canonical_points @ alignment.T + origin
    rotations, world = {}, {}
    root_basis = rest.get(source_parents.get(original_root), np.eye(4))
    travel = desired_points[:, 0] - rest[indices[0]][:3, 3]
    translation = (local[original_root][:3, 3] + travel @ np.linalg.inv(root_basis[:3, :3]).T).astype('<f4')
    for node in order:
        parent = source_parents.get(node)
        matrix = np.broadcast_to(local[node], (len(raw), 4, 4)).copy()
        if node in canonical_order:
            parent_axes = world[parent][:, :3, :3] if parent is not None else np.eye(3)
            parent_axes = parent_axes / np.linalg.norm(parent_axes, axis=-2, keepdims=True)
            wanted = alignment @ canonical_axes[:, canonical_order[node]] @ alignment.T @ source_axes[node]
            rotations[node] = continuous_quaternions(parent_axes.swapaxes(-1, -2) @ wanted)
            matrix[:, :3, :3] = Rotation.from_quat(rotations[node]).as_matrix() * np.linalg.norm(local[node][:3, :3], axis=0)
        if node == original_root:
            matrix[:, :3, 3] = translation
        world[node] = world[parent] @ matrix if parent is not None else matrix
    measured = np.stack([world[i][:, :3, 3] for i in indices], axis=1)
    error = float(np.linalg.norm(measured - desired_points, axis=-1).max())
    if error > max(1e-5, 4. * residual.max()):
        raise ValueError('The generated rotation does not reproduce the original joint positions.')
    return rotations, original_root, translation, {'joints': len(names), 'conditioned_joints': joints,
                                                   'rest_error_m': float(residual.max()), 'pose_error_m': error}

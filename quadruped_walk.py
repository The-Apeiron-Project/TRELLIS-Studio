"""Forward quadruped locomotion with validated skinned contacts on flat ground."""
from dataclasses import dataclass
import math

import numpy as np
from scipy.spatial.transform import Rotation, Slerp

from glb_data import accessor


UP = np.array([0., 1., 0.])
HORIZONTAL = [0, 2]
STANCE = .68
OFFSETS = {'hind_left': 0., 'front_left': .75, 'hind_right': .5, 'front_right': .25}
DIAGONALS = (('front_left', 'hind_right'), ('front_right', 'hind_left'))
TROT_OFFSETS = {role: phase for phase, pair in zip((0., .5), DIAGONALS) for role in pair}
SOLE_SAMPLES = 24


@dataclass(frozen=True)
class Gait:
    name: str
    stance: float
    offsets: dict[str, float]
    stride: float
    stride_limit: float
    lift: float
    lift_limit: float
    bounce: float = 0.


WALK_GAIT = Gait('walk', STANCE, OFFSETS, .55, 1.1, .075, .15)
CENTAUR_GAIT = Gait('walk', STANCE, OFFSETS, .68, 1.12, .09, .16, .012)
TROT_GAIT = Gait('trot', .52, TROT_OFFSETS, .68, 1.17, .12, .21, .012)
SUSPENDED_TROT_GAIT = Gait('trot', .43, TROT_OFFSETS, .68, 1.17, .12, .21, .012)


@dataclass
class Leg:
    role: str
    hip: int
    hinge: int
    paw: int
    upper: np.ndarray
    lower: np.ndarray
    plane: np.ndarray
    pole: np.ndarray
    span: float
    sample_points: np.ndarray
    sample_indices: np.ndarray
    sample_weights: np.ndarray
    rest_samples: np.ndarray
    sole_joint: int


@dataclass
class Walk:
    forward: np.ndarray
    legs: list[Leg]
    inverse_bind: np.ndarray
    ground: float
    document: dict
    binary: bytes
    upper_body: dict | None = None


def _unit(vector):
    length = np.linalg.norm(vector, axis=-1, keepdims=True)
    if np.any(~np.isfinite(length) | (length < 1e-8)):
        raise ValueError('A leg has a degenerate direction.')
    return vector / length


def _skin_primitives(data, binary):
    for mesh_index in {node['mesh'] for node in data['nodes'] if node.get('skin') == 0 and 'mesh' in node}:
        for primitive in data['meshes'][mesh_index]['primitives']:
            attrs = primitive['attributes']
            if 'POSITION' not in attrs or 'JOINTS_0' not in attrs:
                raise ValueError('Each part of the skin needs positions and skin weights.')
            position = accessor(data, binary, attrs['POSITION']).astype(float)
            sets = sorted(key[7:] for key in attrs if key.startswith('JOINTS_'))
            ids = np.concatenate([accessor(data, binary, attrs['JOINTS_' + number]) for number in sets], axis=1)
            weights = np.concatenate([accessor(data, binary, attrs['WEIGHTS_' + number]) for number in sets], axis=1)
            if len(position) != len(ids) or not np.isfinite(position).all():
                raise ValueError('The skinned surface data is invalid.')
            points = np.column_stack((position, np.ones(len(position))))
            weights = weights / weights.sum(axis=1, keepdims=True)
            yield points, ids, weights


def _inverse_bind(rig, data, binary):
    skin = data['skins'][0]
    if 'inverseBindMatrices' not in skin:
        return np.tile(np.eye(4), (len(rig.joints), 1, 1))
    values = accessor(data, binary, skin['inverseBindMatrices'])
    if values.shape != (len(rig.joints), 16) or not np.isfinite(values).all():
        raise ValueError('The skin has invalid inverse bind matrices.')
    return values.astype(float).reshape(-1, 4, 4).transpose(0, 2, 1)


def rest_surface(rig, data, binary):
    """Sample skinned world-space vertices for an independent indication of facing."""
    palette = np.stack([rig.world[joint] for joint in rig.joints]) @ _inverse_bind(rig, data, binary)
    rows = []
    for points, ids, weights in _skin_primitives(data, binary):
        step = max(1, math.ceil(len(points) / 32768))
        rows.append(np.einsum('nkij,nj,nk->ni', palette[ids[::step], :3], points[::step], weights[::step]))
    return np.concatenate(rows) if rows else np.empty((0, 3))


def _samples(rig, data, binary, legs, inverse_bind):
    palette = np.stack([rig.world[joint] for joint in rig.joints]) @ inverse_bind
    groups = {role: [] for role in legs}
    joint_indices = {index: number for number, index in enumerate(rig.joints)}
    distal_indices = {}
    for role, chain in legs.items():
        pending, used = [chain[-1]], []
        while pending:
            node = pending.pop()
            used.append(joint_indices[node])
            pending.extend(rig.children[node])
        distal_indices[role] = used

    for points, ids, weights in _skin_primitives(data, binary):
        for role, chain in legs.items():
            influence = np.sum(weights * np.isin(ids, distal_indices[role]), axis=1)
            selected = np.flatnonzero(influence >= .64)
            paw = rig.heads[chain[-1]]
            length = np.linalg.norm(rig.heads[chain[0]] - paw)
            for start in range(0, len(selected), 32768):
                chunk = selected[start:start + 32768]
                local_ids, local_weights, local_points = ids[chunk], weights[chunk], points[chunk]
                rest = np.einsum('nkij,nj,nk->ni', palette[local_ids, :3], local_points, local_weights)
                nearby = ((np.linalg.norm((rest - paw)[:, HORIZONTAL], axis=1) <= .48 * length)
                          & (np.abs(rest[:, 1] - paw[1]) <= .42 * length))
                if nearby.any():
                    groups[role].append((local_points[nearby], local_ids[nearby], local_weights[nearby], rest[nearby]))
    return groups


def plan_walk(rig, data, binary, detection):
    """Require four distinct, surface-supported paws before offering a planted walk."""
    if detection['family'] not in ('quadruped', 'centaur') or detection['status'] != 'detected':
        raise ValueError(detection.get('reason') or 'The rig has no confidently oriented quadruped anatomy.')
    chains = detection['legs']
    if set(chains) != OFFSETS.keys() or any(len(chain) < 3 for chain in chains.values()):
        raise ValueError('A planted walk needs separate upper leg, hinge, and paw joints on all four legs.')
    centaur = detection['family'] == 'centaur'
    walk = plan_grounded_legs(rig, data, binary, chains, detection['forward'], rigid_hooves=centaur)
    if centaur:
        walk.upper_body = detection
    return walk


def plan_grounded_legs(rig, data, binary, chains, forward, *, rigid_hooves=False):
    """Fit independent leg hinges and weighted plantar contacts after family detection."""
    if sum(map(len, chains.values())) != len({joint for chain in chains.values() for joint in chain}):
        raise ValueError('The leg chains must be separate.')
    forward = np.asarray(forward, dtype=float)
    if forward.shape != (3,) or abs(forward[1]) > 1e-6:
        raise ValueError('The rig needs a horizontal forward axis.')
    forward = _unit(forward)
    if any(any(node.get('weights', data['meshes'][node['mesh']].get('weights', [])))
           for node in data['nodes'] if node.get('skin') == 0 and 'mesh' in node):
        raise ValueError('Set the skinned model’s default morph weights to zero before generating this walk.')
    inverse_bind = _inverse_bind(rig, data, binary)
    groups = _samples(rig, data, binary, chains, inverse_bind)
    legs = []
    for role, chain in chains.items():
        if not groups[role]:
            raise ValueError(f'The {role.replace("_", " ")} foot has no usable weighted sole surface.')
        point, ids, weights, rest = (np.concatenate(rows) for rows in zip(*groups[role]))
        hip, paw = chain[0], chain[-1]
        sole_joint = paw
        if rigid_hooves and len(chain) >= 4:
            # Fit the common pivot when the hoof shell is skinned to both the hoof and its parent.
            # Otherwise those two rotations can deform a planted hoof even while its centre is locked.
            height = np.linalg.norm(rig.heads[hip] - rig.heads[paw])
            low = rest[:, 1] <= rest[:, 1].min() + .018 * height
            parent_weight = np.sum(weights[low] * (ids[low] == rig.joints.index(chain[-2])), axis=1)
            if parent_weight.max() > .02 and np.linalg.norm(rig.heads[chain[-2]] - rig.heads[paw]) < .49 * height:
                chain = chain[:-1]
                paw = chain[-1]
        axis = rig.heads[paw] - rig.heads[hip]
        direction = _unit(axis)
        # Prefer the existing bend over a midpoint when a hind leg has a hock.
        def hinge_score(index):
            offset = rig.heads[index] - rig.heads[hip]
            along = float(offset @ direction / np.linalg.norm(axis))
            if not .19 < along < .81:
                return -1.
            return np.linalg.norm(offset - direction * (offset @ direction)) / np.linalg.norm(axis) - .14 * abs(along - .5)
        hinge = max(chain[1:-1], key=hinge_score)
        if hinge_score(hinge) == -1.:
            raise ValueError('A supporting leg has no usable hinge between its hip and paw.')
        upper = rig.heads[hinge] - rig.heads[hip]
        lower = rig.heads[paw] - rig.heads[hinge]
        span = float(np.linalg.norm(upper) + np.linalg.norm(lower))
        pole = upper - direction * (upper @ direction)
        if np.linalg.norm(pole) < .008 * span:
            anatomical = -forward if role.startswith('front') else forward
            pole = anatomical - direction * (anatomical @ direction)
        pole = _unit(pole)
        plane = _unit(np.cross(direction, pole))
        order = np.argsort(rest[:, 1], kind='stable')
        selected = order[rest[order, 1] <= rest[order[0], 1] + .018 * span]
        if len(selected) > SOLE_SAMPLES:
            selected = selected[np.linspace(0, len(selected) - 1, SOLE_SAMPLES, dtype=int)]
        if len(np.unique(rest[selected].round(7), axis=0)) < 3:
            raise ValueError(f'The {role.replace("_", " ")} foot needs a wider weighted contact patch.')
        legs.append(Leg(role, hip, hinge, paw, upper, lower, plane, pole, span,
                        point[selected], ids[selected], weights[selected], rest[selected], sole_joint))
    heights = [float(leg.rest_samples[:, 1].min()) for leg in legs]
    if max(heights) - min(heights) > .09 * min(leg.span for leg in legs):
        raise ValueError('The supporting feet are too far from a common flat ground plane.')
    return Walk(forward, legs, inverse_bind, float(np.median(heights)), data, binary)


def _targets(walk, cycle, stride, lift, gait):
    targets, stances = {}, {}
    for leg in walk.legs:
        offset = gait.offsets[leg.role]
        phase = cycle + offset
        step = np.floor(phase + 1e-10)
        local = np.maximum(0., phase - step)
        swing = np.clip((local - gait.stance) / (1. - gait.stance), 0., 1.)
        ease = swing**3 * (10. + swing * (-15. + 6. * swing))
        travel = stride * (step - offset + gait.stance * .5 + ease)
        centre = leg.rest_samples.mean(axis=0)
        centre[1] += walk.ground - leg.rest_samples[:, 1].min()
        targets[leg.role] = centre + travel[:, None] * walk.forward + lift * np.sin(np.pi * swing[:, None])**2 * UP
        stances[leg.role] = local <= gait.stance + 1e-8
    return targets, stances


def _segment_frame(vector, side):
    along = _unit(vector)
    normal = _unit(side - np.sum(along * side, axis=-1, keepdims=True) * along)
    return np.stack([along, np.cross(normal, along), normal], axis=-1)


def _leg_rotations(rig, leg, root_offsets, target, foot_turn=None):
    hip = rig.heads[leg.hip] + root_offsets
    direction = _unit(target - hip)
    distance = np.linalg.norm(target - hip, axis=1)
    upper, lower = np.linalg.norm(leg.upper), np.linalg.norm(leg.lower)
    margin = .004 * leg.span
    if np.any((distance >= upper + lower - margin) | (distance <= abs(upper - lower) + margin)):
        raise ValueError('The foot cannot reach the step target without stretching.')
    pole = _unit(leg.pole - np.sum(leg.pole * direction, axis=1, keepdims=True) * direction)
    plane = _unit(np.cross(direction, pole))
    along = (upper**2 - lower**2 + distance**2) / (2 * distance)
    hinge = hip + along[:, None] * direction + np.sqrt(upper**2 - along**2)[:, None] * pole
    upper_rotation = _segment_frame(hinge - hip, plane) @ _segment_frame(leg.upper, leg.plane).T
    lower_rotation = _segment_frame(target - hinge, plane) @ _segment_frame(leg.lower, leg.plane).T
    hip_parent = rig.parents.get(leg.hip)
    hip_parent_frame = rig.rest[hip_parent] if hip_parent is not None else np.eye(3)
    hinge_parent = upper_rotation @ rig.rest[rig.parents[leg.hinge]]
    paw_parent = lower_rotation @ rig.rest[rig.parents[leg.paw]]
    foot_orientation = rig.rest[leg.paw]
    if foot_turn is not None:
        foot_orientation = foot_turn @ foot_orientation
    return {
        leg.hip: hip_parent_frame.T @ upper_rotation @ rig.rest[leg.hip],
        leg.hinge: hinge_parent.transpose(0, 2, 1) @ lower_rotation @ rig.rest[leg.hinge],
        leg.paw: paw_parent.transpose(0, 2, 1) @ foot_orientation,
    }


def _palette(rig, walk, rotations, root):
    count = len(root)
    world = {}
    for index in rig.order:
        parent = rig.parents.get(index)
        local = np.broadcast_to(rig.local[index], (count, 4, 4)).copy()
        if index in rotations:
            local[:, :3, :3] = rotations[index] * np.linalg.norm(rig.local[index][:3, :3], axis=0)
        if index == rig.root:
            local[:, :3, 3] = root
        world[index] = world[parent] @ local if parent is not None else local
    return np.stack([world[joint] for joint in rig.joints], axis=1) @ walk.inverse_bind


def _skin_paws(walk, palette):
    return {leg.role: np.einsum('tnkij,nj,nk->tni', palette[:, leg.sample_indices, :3],
                                leg.sample_points, leg.sample_weights) for leg in walk.legs}


def _trial(rig, walk, cycles, stride, lift, lowering, gait, upper_rotations=None):
    root_offsets = stride * cycles[:, None] * walk.forward - lowering * UP
    if walk.upper_body:
        # A splayed rest pose can place the hips in front of every supporting pivot.
        # Bring the body towards the middle of its support before reducing the step length.
        offsets = [(rig.heads[leg.paw] - rig.heads[leg.hip]) @ walk.forward for leg in walk.legs]
        limit = .18 * min(leg.span for leg in walk.legs)
        root_offsets += np.clip(np.mean(offsets), -limit, limit) * walk.forward
    if gait.bounce:
        # Rise around the exchange of the diagonals. The period is half a stride.
        exchange_midpoint = (gait.stance + .5) * .5
        bob = (1. + np.cos(2. * math.tau * (cycles - exchange_midpoint))) * .5
        root_offsets[:, 1] += min(leg.span for leg in walk.legs) * gait.bounce * bob
    targets, _ = _targets(walk, cycles, stride, lift, gait)
    foot_turns = {}
    if walk.upper_body:
        # A hoof releases toe-down and reaches toe-up. Both transitions ease to the flat stance orientation.
        axis = np.cross(UP, walk.forward)
        for leg in walk.legs:
            phase = (cycles + gait.offsets[leg.role]) % 1.
            swing = np.clip((phase - gait.stance) / (1. - gait.stance), 0., 1.)
            toe_angle = math.radians(17.) * min(1., lift / (gait.lift * leg.span))
            pitch = toe_angle * np.sin(np.pi * swing)**2 * np.sin(math.tau * swing)
            foot_turns[leg.role] = Rotation.from_rotvec(pitch[:, None] * axis).as_matrix()
    return _solve_targets(rig, walk, root_offsets, targets, upper_rotations, foot_turns)


def _solve_targets(rig, walk, root_offsets, targets, additional_rotations=None, foot_turns=None):
    parent = rig.parents.get(rig.root)
    linear = rig.world[parent][:3, :3] if parent is not None else np.eye(3)
    root = rig.local[rig.root][:3, 3] + root_offsets @ np.linalg.inv(linear).T
    foot_turns = foot_turns or {}
    ankles = {leg.role: targets[leg.role] - (leg.rest_samples.mean(axis=0) - rig.heads[leg.paw]) for leg in walk.legs}
    for iteration in range(5):
        rotations = dict(additional_rotations or {})
        for leg in walk.legs:
            rotations.update(_leg_rotations(rig, leg, root_offsets, ankles[leg.role], foot_turns.get(leg.role)))
        skin = _skin_paws(walk, _palette(rig, walk, rotations, root))
        corrections = {role: targets[role] - posed.mean(axis=1) for role, posed in skin.items()}
        if all(np.max(np.linalg.norm(delta, axis=1)) < .001 * min(leg.span for leg in walk.legs)
               for delta in corrections.values()):
            break
        if iteration < 4:
            for role, delta in corrections.items():
                ankles[role] += delta
    return rotations, root


def _mesh_clearance(walk, palette, limit):
    """Reject ground crossing outside the selected pads, including blended weights."""
    coefficients = palette[:, :, 1]
    coefficient_min, coefficient_max = coefficients.min(axis=0), coefficients.max(axis=0)
    minimum_by_sample = np.full(len(coefficients), math.inf)
    checked, vertices = 0, 0
    for points, ids, weights in _skin_primitives(walk.document, walk.binary):
        vertices += len(points)
        # A conservative lower bound lets all clearly high vertices skip full FK sampling.
        for start in range(0, len(points), 32768):
            stop = start + 32768
            local_points, local_ids, local_weights = points[start:stop], ids[start:stop], weights[start:stop]
            bound = np.minimum(coefficient_min[local_ids] * local_points[:, None],
                               coefficient_max[local_ids] * local_points[:, None])
            bound = np.einsum('nkj,nk->n', bound, local_weights)
            candidates = np.flatnonzero(bound <= walk.ground + limit)
            checked += len(candidates)
            block = max(64, 4_000_000 // (len(coefficients) * ids.shape[1] * 4))
            for offset in range(0, len(candidates), block):
                selected = candidates[offset:offset + block]
                heights = np.einsum('tnkj,nj,nk->tn', coefficients[:, local_ids[selected]],
                                    local_points[selected], local_weights[selected])
                np.minimum(minimum_by_sample, heights.min(axis=1), out=minimum_by_sample)
    minimum = float(minimum_by_sample.min())
    if not checked or not math.isfinite(minimum) or walk.ground - minimum > limit:
        raise ValueError('The skinned surface crosses the flat ground during this stride.')
    return dict(mesh_vertices_checked=vertices, low_vertices_sampled=checked, mesh_min_y_m=minimum,
                max_mesh_penetration_m=max(0., walk.ground - minimum)), minimum_by_sample


def _trot_report(walk, gait, times, stances, minimum, paws):
    active = np.stack(list(stances.values())).sum(axis=0)
    suspending = active == 0
    threshold = min(leg.span for leg in walk.legs) * .002
    airborne = suspending & (minimum >= walk.ground + threshold)
    gaps = np.flatnonzero(suspending)
    phases = [section for section in np.split(gaps, np.flatnonzero(np.diff(gaps) != 1) + 1) if len(section)]
    if gait.stance < .5 and (not phases or not all(airborne[section].any() for section in phases)):
        raise ValueError('A clear flight phase was not measured at every exchange of the two diagonals.')
    longest = 0.
    indices = np.flatnonzero(airborne)
    for section in np.split(indices, np.flatnonzero(np.diff(indices) != 1) + 1):
        if len(section):
            longest = max(longest, float(times[section[-1]] - times[section[0]]))
    return dict(gait='trot', diagonal_pairs=[list(pair) for pair in DIAGONALS],
                phase_offsets=dict(gait.offsets), stance_fraction=gait.stance,
                planned_suspension_samples=int(suspending.sum()), suspension_samples=int(airborne.sum()),
                suspension_phases=len(phases), longest_suspension_s=longest, suspension_clearance_m=threshold,
                max_contact_slip_m=max(paw['max_patch_slip_m'] for paw in paws.values()))


def _measure(rig, walk, cycles, times, rotations, root, stride, lift, gait, *, schedule=None, hold_from=None):
    mid = (times[:-1].astype(float) + times[1:]) * .5
    check_times = np.sort(np.r_[times, mid])
    check_cycle = np.interp(check_times, times, cycles)
    check_rotations = {index: Slerp(times, Rotation.from_quat(quats))(check_times).as_matrix()
                       for index, quats in rotations.items()}
    check_root = np.column_stack([np.interp(check_times, times, root[:, axis]) for axis in range(3)])
    targets, stances = (_targets(walk, check_cycle, stride, lift, gait) if schedule is None
                        else schedule(check_cycle))
    palette = _palette(rig, walk, check_rotations, check_root)
    skin = _skin_paws(walk, palette)
    limit = min(leg.span for leg in walk.legs) * (.004 if walk.upper_body else .012)
    result = {}
    for leg in walk.legs:
        role = leg.role
        held, posed = stances[role], skin[role]
        error = posed.mean(axis=1) - targets[role]
        horizontal = float(np.max(np.linalg.norm(error[held][:, HORIZONTAL], axis=1)))
        vertical = float(np.max(abs(posed[held, :, 1].min(axis=1) - walk.ground)))
        # Individual sampled vertices should not skid even when the centroid is held.
        segments = np.split(np.flatnonzero(held), np.flatnonzero(np.diff(np.flatnonzero(held)) != 1) + 1)
        slip = max(float(np.max(np.linalg.norm((posed[section] - posed[section[0]])[:, :, HORIZONTAL], axis=2)))
                   for section in segments if len(section))
        penetration = float(max(0., walk.ground - posed[:, :, 1].min()))
        if max(horizontal, vertical, slip, penetration) > limit:
            raise ValueError('The skinned feet could not hold stable contact on this rig.')
        result[role] = dict(hip=leg.hip, hinge=leg.hinge, paw=leg.sole_joint, sole_samples=len(leg.sample_points),
                            stance_samples=int(held.sum()), max_horizontal_error_m=horizontal,
                            max_ground_error_m=vertical, max_patch_slip_m=slip, max_penetration_m=penetration)
        if walk.upper_body:
            result[role]['contact_pivot'] = leg.paw
            hoof_heights = posed[:, :, 1].min(axis=1) - walk.ground
            # Some clips begin halfway through a swing. Measure the height at each complete swing apex.
            phase = (check_cycle + gait.offsets[role]) % 1.
            apex = (phase >= gait.stance + .40 * (1. - gait.stance)) & (phase <= gait.stance + .60 * (1. - gait.stance))
            if not apex.any() or hoof_heights[apex].min() < .55 * lift:
                raise ValueError('A swinging hoof does not clear the floor.')
            result[role].update(min_mid_swing_clearance_m=float(hoof_heights[apex].min()))
    clearance, minimum = _mesh_clearance(walk, palette, limit)
    if hold_from is not None:
        hold = check_times >= hold_from
        if not hold.any() or not all(np.all(stance[hold]) for stance in stances.values()):
            raise ValueError('All four paws must remain grounded after the stop.')
        root_slot = rig.joints.index(rig.root)
        root_positions = (palette[hold, root_slot] @ np.linalg.inv(walk.inverse_bind[root_slot]))[:, :3, 3]
        root_drift = float(np.max(np.linalg.norm(root_positions - root_positions[0], axis=1)))
        paw_drift = max(float(np.max(np.linalg.norm(poses[hold] - poses[hold][0], axis=2))) for poses in skin.values())
        if max(root_drift, paw_drift) > 1e-5:
            raise ValueError('The quadruped could not maintain a still final pose.')
        clearance.update(hold_start_s=float(hold_from), hold_duration_s=float(times[-1] - hold_from),
                         hold_root_drift_m=root_drift, hold_paw_drift_m=paw_drift, hold_feet=4)
    if gait.name == 'trot':
        clearance.update(_trot_report(walk, gait, check_times, stances, minimum, result))
    if walk.upper_body:
        clearance.update(stance_fraction=gait.stance,
                         footfall_order=sorted(gait.offsets, key=lambda role: -gait.offsets[role] % 1.))
    return dict(mode='planted', ground_y_m=walk.ground, check='skinned mesh at keys and half-frames',
                tolerance_m=limit, active_feet_min=int(np.stack(list(stances.values())).sum(axis=0).min()),
                paws=result, **clearance)


def solve_planted_gait(rig, walk, times, options, continuous, gait_options, upper_rotations=None):
    cycles = np.linspace(0., float(options['cycles']), len(times))
    span = min(leg.span for leg in walk.legs)
    last_error = None
    for reduction in (1., .8, .62, .45):
        for gait in gait_options:
            requested_stride = span * min(gait.stride_limit, gait.stride * options['amplitude'])
            stride = requested_stride * reduction
            lift = (span * min(gait.lift_limit, gait.lift * options['amplitude'])) * math.sqrt(reduction)
            for lowering in (.04, .065, .09, .125):
                lower_m = lowering * span
                try:
                    local_rotations, root = _trial(rig, walk, cycles, stride, lift, lower_m, gait, upper_rotations)
                    rotations = {index: continuous(Rotation.from_matrix(values).as_quat())
                                 for index, values in local_rotations.items()}
                    root = root.astype('<f4')
                    report = _measure(rig, walk, cycles, times, rotations, root, stride, lift, gait)
                except ValueError as error:
                    last_error = error
                    continue
                return rotations, {rig.root: root}, dict(stride_m=stride, travel_m=stride * options['cycles'],
                    body_lowering_m=lower_m, forward=walk.forward.tolist(), contact_report=report,
                    stride_reduced=reduction != 1.)
    raise ValueError(f'Unable to generate a stable flat-ground {gait_options[-1].name}. {last_error}')


def solve_walk(rig, walk, times, options, continuous):
    return solve_planted_gait(rig, walk, times, options, continuous, (WALK_GAIT,))


def solve_trot(rig, walk, times, options, continuous):
    cadence = options['cycles'] / options['duration_s']
    gait_options = (SUSPENDED_TROT_GAIT, TROT_GAIT) if cadence >= .85 and options['amplitude'] >= .65 else (TROT_GAIT,)
    rotations, translations, report = solve_planted_gait(rig, walk, times, options, continuous, gait_options)
    return rotations, translations, {**report, 'gait': 'trot', 'cycles_per_s': cadence}


def _rest_targets(walk, phase):
    targets, stances = _targets(walk, phase, 0., 0., WALK_GAIT)
    return targets, {role: np.ones(len(phase), dtype=bool) for role in stances}


def _stop_targets(walk, phase, stride, lift, final_phase):
    """Give each trailing paw a last full swing, then leave its target on the floor."""
    gait = WALK_GAIT
    targets, stances = _targets(walk, phase, stride, lift, gait)
    remaining = 1. - gait.stance
    for leg in walk.legs:
        role = leg.role
        offset = gait.offsets[role]
        strike = math.floor(final_phase + offset) - offset
        start = strike - remaining
        ending = phase >= start
        swing = np.clip((phase[ending] - start) / remaining, 0., 1.)
        ease = swing**3 * (10. + swing * (-15. + 6. * swing))
        previous = strike - 1. + gait.stance * .5
        progress = previous + (final_phase - previous) * ease
        centre = leg.rest_samples.mean(axis=0)
        centre[1] += walk.ground - leg.rest_samples[:, 1].min()
        targets[role][ending] = (centre + stride * progress[:, None] * walk.forward
                                 + lift * np.sin(np.pi * swing[:, None])**2 * UP)
        stances[role][ending] = (phase[ending] <= start + 1e-8) | (phase[ending] >= strike - 1e-8)
    return targets, stances


def _alert_head(rig, walk):
    # Prefer a weighted independent head/neck branch forward of the two shoulder joints.
    front = np.mean([rig.heads[leg.hip] for leg in walk.legs if leg.role.startswith('front_')], axis=0)
    span = min(leg.span for leg in walk.legs)
    lateral = np.cross(UP, walk.forward)
    leg_nodes = {leg.hip for leg in walk.legs}
    body_nodes = {node for hip in leg_nodes for node in _ancestors(rig, hip)}
    candidates = []
    for index in rig.influential - body_nodes - leg_nodes:
        node = index
        while node is not None and node not in leg_nodes:
            node = rig.parent[node]
        if node is not None:
            continue
        delta = rig.heads[index] - front
        if delta @ walk.forward > .04 * span and abs(delta @ lateral) < .22 * span and delta[1] > -.22 * span:
            candidates.append(index)
    if not candidates:
        raise ValueError('The quadruped alert needs a weighted head or neck branch ahead of the paws.')
    return min(candidates, key=lambda index: ((rig.heads[index] - front) @ walk.forward, index))


def _ancestors(rig, index):
    while (index := rig.parent[index]) is not None:
        yield index


def _joint_turn(rig, index, axis, angles):
    parent = rig.parents.get(index)
    parent_basis = rig.rest[parent] if parent is not None else np.eye(3)
    return parent_basis.T @ Rotation.from_rotvec(angles[:, None] * axis).as_matrix() @ rig.rest[index]


def solve_centaur_walk(rig, walk, times, options, continuous):
    anatomy = walk.upper_body
    if not anatomy or set(anatomy.get('arms', {})) != {'left', 'right'}:
        raise ValueError('The centaur walk needs four legs, an upright torso and two arms.')
    legs = {joint for leg in walk.legs for joint in (leg.hip, *_ancestors(rig, leg.hip))}
    torso = next((node for node in anatomy.get('torso', ()) if node not in legs), None)
    if torso is None:
        raise ValueError('The upright torso must move independently of the four supporting legs.')
    cycle = math.tau * times.astype(float) * options['cycles'] / float(times[-1])
    strength = math.tanh(options['amplitude']) / math.tanh(1.)
    side_axis = np.cross(UP, walk.forward)
    rotations = {torso: _joint_turn(rig, torso, UP, np.deg2rad(3.2 * strength) * np.sin(cycle))}
    for side, arm in anatomy['arms'].items():
        if len(arm) < 2 or arm[0] in legs:
            raise ValueError('Both centaur arms need separate, movable shoulder joints.')
        shoulder = arm[0]
        direction = _unit(rig.heads[arm[-1]] - rig.heads[shoulder])
        relax_axis = np.cross(direction, -UP)
        swing = np.deg2rad(13. * strength) * np.cos(cycle) * (1. if side == 'left' else -1.)
        rotation = Rotation.from_rotvec(swing[:, None] * side_axis)
        # Bring extended arms closer to a relaxed walking pose, respecting the source's rest angle.
        if np.linalg.norm(relax_axis) > 1e-6:
            angle = math.acos(float(np.clip(direction @ -UP, -1., 1.)))
            relax = min(math.radians(50.), max(0., angle - math.radians(19.)))
            rotation = rotation * Rotation.from_rotvec(_unit(relax_axis) * relax)
        parent_basis = rig.rest[rig.parents[shoulder]]
        rotations[shoulder] = parent_basis.T @ rotation.as_matrix() @ rig.rest[shoulder]
        if len(arm) >= 3:
            elbow = arm[1]
            bend = -np.deg2rad(9.) - .28 * swing
            rotations[elbow] = _joint_turn(rig, elbow, side_axis, bend)
    return solve_planted_gait(rig, walk, times, options, continuous, (CENTAUR_GAIT,), rotations)


def solve_alert(rig, walk, times, options, continuous):
    head = _alert_head(rig, walk)
    phase = times.astype(float) / float(times[-1])
    envelope = np.sin(np.pi * phase)**2
    intensity = math.tanh(options['amplitude']) / math.tanh(1.)
    span = min(leg.span for leg in walk.legs)
    pitch = _joint_turn(rig, head, np.cross(UP, walk.forward), np.deg2rad(-14. * intensity) * envelope)
    local_head = rig.rest[rig.parents[head]].T @ rig.rest[head]
    yaw = _joint_turn(rig, head, UP, np.deg2rad(16. * intensity) * envelope * np.sin(math.tau * phase))
    head_tracks = {head: yaw @ local_head.T @ pitch}
    head_tracks[head][-1] = head_tracks[head][0]
    targets, _ = _rest_targets(walk, phase)
    last_error = None
    for lowering in (.025, .04, .065):
        offsets = span * (-lowering + .01 * intensity * envelope[:, None]) * UP
        try:
            local_rotations, root = _solve_targets(rig, walk, offsets, targets, head_tracks)
            rotations = {index: continuous(Rotation.from_matrix(values).as_quat()) for index, values in local_rotations.items()}
            root = root.astype('<f4')
            report = _measure(rig, walk, phase, times, rotations, root, 0., 0., WALK_GAIT,
                              schedule=lambda points: _rest_targets(walk, points))
        except ValueError as error:
            last_error = error
            continue
        return rotations, {rig.root: root}, dict(travel_m=0., contact_report=report,
                                               alert_joint=rig.names[head], alert_pitch_degrees=14. * intensity)
    raise ValueError(f'Unable to maintain four planted paws during the alert motion. {last_error}')


def solve_walk_stop(rig, walk, times, options, continuous):
    duration = float(times[-1])
    hold_frame = int(np.searchsorted(times, duration - max(.8, .22 * duration), side='right')) - 1
    hold_from = float(times[hold_frame])
    progress = np.clip(times.astype(float) / hold_from, 0., 1.)
    # Integrate a cosine ease-out velocity profile, keeping walking speed steady before braking.
    braking = np.clip((progress - .62) / .38, 0., 1.)
    distance = np.minimum(progress, .62) + .19 * (braking + np.sin(np.pi * braking) / np.pi)
    final_phase = options['cycles']
    phases = np.minimum(distance / .81, 1.) * final_phase
    phases[hold_frame:] = final_phase
    span = min(leg.span for leg in walk.legs)
    last_error = None
    for reduction in (1., .8, .62, .45, .32):
        stride = span * min(WALK_GAIT.stride_limit, WALK_GAIT.stride * options['amplitude']) * reduction
        lift = span * min(WALK_GAIT.lift_limit, WALK_GAIT.lift * options['amplitude']) * math.sqrt(reduction)

        def schedule(points):
            return _stop_targets(walk, points, stride, lift, final_phase)

        targets, _ = schedule(phases)
        for lowering in (.04, .065, .09, .125):
            offsets = stride * phases[:, None] * walk.forward - span * lowering * UP
            try:
                local_rotations, root = _solve_targets(rig, walk, offsets, targets)
                rotations = {index: continuous(Rotation.from_matrix(values).as_quat())
                             for index, values in local_rotations.items()}
                root = root.astype('<f4')
                report = _measure(rig, walk, phases, times, rotations, root, stride, lift, WALK_GAIT,
                                  schedule=schedule, hold_from=hold_from)
            except ValueError as error:
                last_error = error
                continue
            return rotations, {rig.root: root}, dict(stride_m=stride, travel_m=stride * final_phase,
                contact_report=report, forward=walk.forward.tolist(), stride_reduced=reduction != 1.,
                stop_hold_s=report['hold_duration_s'])
    raise ValueError(f'Unable to walk to a stable stop on level ground. {last_error}')

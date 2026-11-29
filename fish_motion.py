"""Forward swimming for a skinned fish with a flexible spine and a vertical caudal fin."""
from dataclasses import dataclass

import numpy as np
from scipy.spatial.transform import Rotation

from quadruped_walk import rest_surface


UP = np.array([0., 1., 0.])


@dataclass
class Fish:
    spine: list[int]
    station: np.ndarray
    forward: np.ndarray
    length: float
    fins: list[tuple[int, float]]


def _end_profile(points, fraction, lateral):
    # A caudal fan is vertically deep but narrow across the body. It opens
    # out behind the narrow peduncle. Measure both so a tapered tail alone
    # (e.g. a lizard) does not select swimming.
    heights, widths = [], []
    for low, high in ((0., .16), (.16, .28), (.32, .68)):
        mask = (fraction >= low) & (fraction <= high)
        if mask.sum() < 5:
            return False
        heights.append(np.ptp(np.quantile(points[mask, 1], [.02, .98])))
        widths.append(np.ptp(np.quantile(lateral[mask], [.02, .98])))
    return (heights[0] > 1.18 * heights[1] and heights[0] > .3 * heights[2]
            and widths[0] < .58 * widths[2] and heights[0] > 2. * widths[0])


def fish_plan(rig, data, binary):
    candidates = []
    for leaf in rig.joints:
        if rig.children[leaf]:
            continue
        chain = [leaf]
        while rig.parent[chain[-1]] is not None:
            chain.append(rig.parent[chain[-1]])
        chain.reverse()
        if len(chain) < 4 or len(set(chain) & rig.weighted) < 3:
            continue
        heads = np.array([rig.heads[j] for j in chain])
        flat = heads[-1] - heads[0]
        flat[1] = 0.
        chord = np.linalg.norm(flat)
        arc = np.linalg.norm(np.diff(heads, axis=0), axis=1).sum()
        if chord > 1e-5 and chord > .93 * arc:
            candidates.append((chord, chain, flat / chord))
    if not candidates:
        raise ValueError('A fish needs a skinned, nearly horizontal spine extending into its tail.')
    points = rest_surface(rig, data, binary)
    if len(points) < 24:
        raise ValueError('The fish needs enough skin to distinguish the body and caudal fin.')
    for chord, chain, axis in sorted(candidates, key=lambda item: -item[0]):
        side = np.cross(UP, axis)
        along, lateral = points @ axis, points @ side
        low, high = along.min(), along.max()
        length = high - low
        if (length < 1e-5 or chord < .34*length or np.ptp(lateral) > .78*length
                or not .12*length < np.ptp(points[:, 1]) < 1.10*length):
            continue
        fraction = (along - low) / length
        tail_low = _end_profile(points, fraction, lateral)
        tail_high = _end_profile(points, 1.-fraction, lateral)
        if tail_low == tail_high:
            continue
        forward = axis if tail_low else -axis
        # Stations start at the nose and increase towards the caudal fin.
        nose = high if tail_low else -low
        station = np.array([(nose - rig.heads[j] @ forward) / length for j in chain])
        if station.max() < .72 or station.min() > .56:
            continue
        fins = []
        side = np.cross(UP, forward)
        for joint, s in zip(chain, station):
            if not .12 < s < .64:
                continue
            for child in rig.children[joint]:
                if child in chain or child not in rig.influential:
                    continue
                ray = rig.heads[child] - rig.heads[joint]
                spread = ray @ side
                if abs(spread) > max(.045*length, .6*np.linalg.norm(ray)):
                    fins.append((child, np.sign(spread)))
        return Fish(chain, station, forward, float(length), fins)
    raise ValueError('Swimming needs a weighted body spine and a distinguishable upright tail fan behind a narrow tail base.')


def _local_rotation(rig, joint, delta, continuous):
    parent = rig.parents.get(joint)
    frame = rig.rest[parent] if parent is not None else np.eye(3)
    values = Rotation.from_matrix(frame.T @ delta.as_matrix() @ rig.rest[joint]).as_quat()
    return continuous(values)


def solve_fish(rig, plan, times, options, continuous):
    cycles, amplitude = options['cycles'], options['amplitude']
    progress = np.asarray(times, dtype=float) / times[-1]
    phase = 2.*np.pi*cycles*progress
    rotations = {}
    parent_yaw = np.zeros_like(phase)
    anterior = int(np.argmin(plan.station))
    anchor_offset = np.zeros((len(times), 3))
    for i, (joint, s) in enumerate(zip(plan.spine, plan.station)):
        # Absolute tangents keep anterior sway small at any spine resolution.
        # The faster growth in the rear third concentrates thrust at the tail.
        envelope = .035 + .79*np.clip(s, 0., 1.)**2.5
        yaw = min(1.1, envelope*amplitude) * np.sin(phase - 2.*np.pi*.84*s)
        delta = Rotation.from_rotvec((yaw-parent_yaw)[:, None]*UP)
        rotations[joint] = _local_rotation(rig, joint, delta, continuous)
        if i < anterior:
            segment = rig.heads[plan.spine[i+1]] - rig.heads[joint]
            anchor_offset += segment - Rotation.from_rotvec(yaw[:, None]*UP).apply(segment)
        parent_yaw = yaw
    for joint, sign in plan.fins:
        stroke = sign * np.deg2rad(9.) * amplitude * np.sin(phase-.52)
        rotations[joint] = _local_rotation(rig, joint,
            Rotation.from_rotvec(stroke[:, None]*plan.forward), continuous)
    # Small double-frequency thrust ripple, with strictly positive forward
    # velocity and equal endpoint speed at the loop seam.
    travel = plan.length * cycles * (.35 + .15*amplitude)
    distance = travel * (progress - .055*np.sin(2.*phase)/(4.*np.pi*cycles))
    displacement = distance[:, None]*plan.forward + anchor_offset
    parent = rig.parents.get(rig.root)
    linear = rig.world[parent][:3, :3] if parent is not None else np.eye(3)
    root_translation = rig.local[rig.root][:3, 3] + displacement @ np.linalg.inv(linear).T
    return rotations, {rig.root: root_translation.astype('<f4')}, {}, dict(
        travel_m=float(travel), body_length_m=plan.length, tail_beats=cycles,
        spine_joints=len(plan.spine), pectoral_joints=len(plan.fins))

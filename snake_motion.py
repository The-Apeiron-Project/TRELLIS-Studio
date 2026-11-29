"""Level-ground locomotion for a skinned snake with an identifiable head and tail."""
from dataclasses import dataclass
import math
import re

import numpy as np
from scipy.spatial.transform import Rotation

from quadruped_walk import rest_surface


UP = np.array([0., 1., 0.])


@dataclass
class Snake:
    chain: list[int]
    forward: np.ndarray
    # Signed horizontal arc distance, starting at the head and decreasing to the tail.
    station: np.ndarray
    head: int
    ground: float


def _end_width(points, fraction, side):
    widths = []
    for start in (.02, .075, .13):
        section = points[(fraction >= start) & (fraction < start + .055)]
        if len(section) >= 4:
            cross = np.column_stack((section @ side, section[:, 1]))
            widths.append(np.linalg.norm(np.diff(np.quantile(cross, [.05, .95], axis=0), axis=0)))
    return float(np.median(widths)) if widths else 0.


def snake_plan(rig, data, binary):
    chain = rig.chain(rig.root)
    if len(chain) < 6 or len(chain) != len(rig.joints) or len(set(chain) & rig.weighted) < 5:
        raise ValueError('A moving serpent needs one unbranched body with at least six joints and skin along its length.')
    heads = np.array([rig.heads[index] for index in chain])
    segments = np.diff(heads, axis=0)
    lengths = np.linalg.norm(segments[:, [0, 2]], axis=1)
    arc = np.r_[0., np.cumsum(lengths)]
    length = arc[-1]
    chord = heads[0] - heads[-1]
    chord[1] = 0.
    distance = np.linalg.norm(chord)
    if (length < 1e-5 or distance < .65 * length or np.min(lengths) < .0001 * length
            or np.max(lengths) > .38 * length or np.ptp(heads[:, 1]) > .25 * length):
        raise ValueError('Use an extended serpent with a continuous body running along the ground plane.')
    axis = chord / distance
    if np.any(segments @ axis > .2 * lengths):
        raise ValueError('Uncoil the serpent so that its head and tail face opposite ends of its body.')

    points = rest_surface(rig, data, binary)
    if len(points) < 12:
        raise ValueError('The weighted surface is too sparse to identify a serpent.')
    projected = points @ axis
    span = np.ptp(projected)
    side = np.cross(UP, axis)
    if (span < .72 * distance or np.ptp(points[:, 1]) > .38 * length
            or np.ptp(points @ side) > .62 * length):
        raise ValueError('The body chain does not match an elongated, grounded skin.')
    fraction = (projected - projected.min()) / span
    first_width = _end_width(points, 1 - fraction, side)
    last_width = _end_width(points, fraction, side)
    ratio = max(first_width, last_width) / max(min(first_width, last_width), 1e-10)
    tapered_end = None
    if min(first_width, last_width) > 1e-6 * length and ratio >= 1.35:
        tapered_end = 0 if first_width > last_width else -1
    head_markers = set()
    for end, other in ((0, -1), (-1, 0)):
        name = re.sub(r'([a-z])([A-Z])', r'\1 \2', rig.names[chain[end]]).lower()
        tags = set(re.findall(r'[a-z]+', name))
        if tags & {'head', 'skull'}:
            head_markers.add(end)
        if tags & {'tailtip', 'tail'}:
            head_markers.add(other)
    head_end = next(iter(head_markers)) if len(head_markers) == 1 else tapered_end
    if (head_end is None or len(head_markers) > 1
            or tapered_end is not None and head_end != tapered_end and ratio >= 1.6):
        raise ValueError('The head and tail are ambiguous. Check the end-joint names and the taper of the skin.')
    station = -arc if head_end == 0 else arc - length
    return Snake(chain, axis if head_end == 0 else -axis, station, chain[head_end], float(points[:, 1].min()))


def _local_offset(rig, index, world_offset):
    parent = rig.parents.get(index)
    linear = rig.world[parent][:3, :3] if parent is not None else np.eye(3)
    return (rig.local[index][:3, 3] + world_offset @ np.linalg.inv(linear).T).astype('<f4')


def _straight(rig, snake, phase, amplitude):
    length = np.ptp(snake.station)
    wavelength = length / 1.10
    stride = length * min(.118, .092 * amplitude)
    local_phase = phase[:, None] + snake.station / wavelength
    fraction = local_phase % 1.
    # Each region holds for a quarter cycle while other regions advance. Small local
    # changes of joint spacing represent the moving ventral skin on a simple spine.
    u = np.clip((fraction - .25) / .75, 0., 1.)
    advance = stride * (np.floor(local_phase) + u*u*(3. - 2.*u) - snake.station / wavelength)
    translations = {}
    for i, joint in enumerate(snake.chain):
        delta = advance[:, i] - advance[:, i - 1] if i else advance[:, 0]
        translations[joint] = _local_offset(rig, joint, delta[:, None] * snake.forward)
    return {}, translations, stride * phase[-1]


def _slither(rig, snake, phase, amplitude, continuous):
    wavelength = np.ptp(snake.station) / 1.18
    bend = min(.85, .59 * amplitude)
    side = np.cross(UP, snake.forward)
    # Travel along a fixed curve parameterized by arc length. Integrating the root's
    # tangent keeps the wave stationary on the ground as the body passes through it.
    u = phase + snake.station[0] / wavelength
    nodes, weights = np.polynomial.legendre.leggauss(4)
    delta = np.diff(u)
    samples = u[:-1, None] + .5 * delta[:, None] * (nodes + 1.)
    tangent = bend * np.sin(math.tau * samples)
    steps = (.5 * wavelength * delta[:, None]
             * ((np.cos(tangent) @ weights)[:, None] * snake.forward
                + (np.sin(tangent) @ weights)[:, None] * side))
    path = np.vstack((np.zeros(3), np.cumsum(steps, axis=0)))
    translations = {rig.root: _local_offset(rig, rig.root, path)}
    rotations = {}
    parent_yaw = np.zeros_like(phase)
    for i, joint in enumerate(snake.chain[:-1]):
        child = snake.chain[i+1]
        segment = rig.heads[child] - rig.heads[joint]
        direction = snake.forward * np.sign(snake.station[i+1] - snake.station[i])
        rest_turn = np.arctan2(np.cross(segment, direction) @ UP, segment @ direction)
        middle = .5 * (snake.station[i] + snake.station[i+1]) / wavelength
        yaw = rest_turn + bend * np.sin(math.tau * (phase + middle))
        parent = rig.parents.get(joint)
        basis = rig.rest[parent] if parent is not None else np.eye(3)
        turn = Rotation.from_rotvec((yaw - parent_yaw)[:, None] * UP).as_matrix()
        rotations[joint] = continuous(Rotation.from_matrix(basis.T @ turn @ rig.rest[joint]).as_quat())
        parent_yaw = yaw
    return rotations, translations, float(path[-1] @ snake.forward)


def solve_snake(rig, plan, times, options, continuous):
    phase = np.asarray(times, dtype=float) / times[-1] * options['cycles']
    if options['motion'] == 'serpent_straight':
        rotations, translations, travel = _straight(rig, plan, phase, options['amplitude'])
    elif options['motion'] == 'serpent_slither':
        rotations, translations, travel = _slither(rig, plan, phase, options['amplitude'], continuous)
    else:
        raise ValueError('Unknown serpent locomotion.')
    details = dict(travel_m=float(travel), ground_y_m=plan.ground, head_node=plan.head,
                   body_length_m=float(np.ptp(plan.station)))
    return rotations, translations, {}, details

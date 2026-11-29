"""CPU-only procedural clips for an existing glTF skin, including planted walks."""
from collections import defaultdict
import copy
from functools import partial
import hashlib
import json
import math
from pathlib import Path
from unicodedata import category

import numpy as np
from scipy.spatial.transform import Rotation

from creature_rig import BODY_PRESET_FAMILY
from creature_rig_detection import detect_creature_glb
from generated_motion import _write_atomic, append_access, gltf_rig, verify_preservation
from glb_data import accessor, read
from quadruped_walk import plan_walk, rest_surface, solve_alert, solve_centaur_walk, solve_trot, solve_walk, solve_walk_stop
from snake_motion import snake_plan, solve_snake
from jellyfish_motion import jellyfish_plan, solve_jellyfish
from fish_motion import fish_plan, solve_fish
from hexapod_motion import hexapod_plan, solve_hexapod
from studio_import import animation_recipe


FPS = 30
UP = np.array([0., 1., 0.])
MOTIONS = {
    'test': ('Creature deformation', 'A small anchored deformation loop through the existing joint chains.'),
    'quadruped_walk': ('Quadruped walk', 'A forward walk on flat ground with four-beat footfalls and checked paw contacts.'),
    'quadruped_trot': ('Quadruped trot', 'A forward trot on flat ground with alternating diagonal pairs and checked paw contacts.'),
    'quadruped_alert': ('Quadruped alert', 'Raise and turn the head while four paws stay planted.'),
    'quadruped_walk_stop': ('Quadruped walk and stop', 'Walk forward, settle all four paws and hold the final stance.'),
    'centaur_walk': ('Centaur walk', 'Walk on four planted hooves with a gentle swing through the shoulders and arms.'),
    'quadruped': ('Creature quadruped stride', 'A geometric four-leg stride preview without foot-contact locking.'),
    'serpentine': ('Creature serpentine wave', 'A length-weighted wave along one continuous articulated chain.'),
    'serpent_straight': ('Serpent straight crawl', 'Crawl forward with a subtle ripple along the body.'),
    'serpent_slither': ('Serpent S-slither', 'Travel forward as S-shaped bends pass from head to tail.'),
    'bird_flight': ('Bird flight', 'An in-place flight loop with measured wing chains, coordinated flaps and body lift.'),
    'bird_glide': ('Bird glide', 'Glide forward on outstretched wings with a gentle descent.'),
    'bird_flap_glide': ('Bird flap and glide', 'Three coordinated wingbeats lead into a steady forward glide.'),
    'dragon_flap_glide': ('Dragon flap and glide', 'Tuck all four legs, drive three wingbeats and settle into a forward glide.'),
    'winged': ('Creature wing flap', 'A flap preview for two distinct lateral joint chains.'),
    'swim': ('Creature swim', 'The bell contracts quickly, reopens slowly and sends a delayed wave down the trailing branches.'),
    'jellyfish_pulse': ('Jellyfish slow pulse', 'Hover as the bell contracts and opens slowly, with the tentacles trailing behind.'),
    'jellyfish_turn': ('Jellyfish turning swim', 'Pulse twice and tilt the bell to steer into a new direction.'),
    'fish_swim': ('Fish swim', 'Swim forward with a wave that grows stronger toward the tail.'),
    'hexapod_walk': ('Hexapod tripod walk', 'Walk forward on level ground, alternating two sets of three feet.'),
}
DEFAULTS = dict(motion='test', duration_s=4., amplitude=1., cycles=2, phase_lag=.45, travel_m=0.)
LIMITS = dict(duration_s=[2., 12.], amplitude=[.1, 2.], cycles=[1, 4],
              phase_lag=[0., 1.2], travel_m=[0., .35])
GAIT_SOLVERS = {'centaur_walk': solve_centaur_walk, 'quadruped_walk': solve_walk, 'quadruped_trot': solve_trot,
                'quadruped_alert': solve_alert, 'quadruped_walk_stop': solve_walk_stop}
BIRD_MOTIONS = frozenset({'bird_flight', 'bird_glide', 'bird_flap_glide'})
FLIGHT_MOTIONS = BIRD_MOTIONS | {'dragon_flap_glide'}
THREE_WINGBEATS = frozenset({'bird_flap_glide', 'dragon_flap_glide'})
ONE_SHOT_MOTIONS = THREE_WINGBEATS | {'quadruped_walk_stop', 'jellyfish_turn'}
FIXED_CYCLES = {'quadruped_alert': 1, 'bird_glide': 1, **dict.fromkeys(THREE_WINGBEATS, 3), 'jellyfish_turn': 2}
MOTION_DEFAULTS = {
    'quadruped_trot': {'cycles': 4},
    'quadruped_alert': {'cycles': 1},
    'quadruped_walk_stop': {'duration_s': 5.},
    'bird_flight': {'cycles': 4, 'duration_s': 3.},
    'bird_glide': {'cycles': 1},
    'bird_flap_glide': {'cycles': 3, 'duration_s': 5.},
    'dragon_flap_glide': {'cycles': 3, 'duration_s': 5.},
    'serpent_straight': {'duration_s': 4.},
    'serpent_slither': {'duration_s': 4.},
    'jellyfish_pulse': {'duration_s': 6., 'cycles': 1},
    'jellyfish_turn': {'duration_s': 5., 'cycles': 2},
    'fish_swim': {'cycles': 3},
    'hexapod_walk': {'cycles': 2},
}

BODY_PLAN_REASONS = {
    'serpentine': 'A weighted, elongated body chain was recognized.',
    'jellyfish': 'A weighted bell with trailing radial branches was recognized.',
    'fish': 'An articulated swimming body and tail were recognized.',
    'hexapod': 'Three pairs of articulated legs reach the ground.',
}
BODY_PLANNERS = {'serpentine': snake_plan, 'fish': fish_plan, 'hexapod': hexapod_plan}
BODY_SOLVERS = {'serpentine': solve_snake, 'fish': solve_fish, 'hexapod': solve_hexapod}


def _motion_defaults(motion):
    return {**DEFAULTS, 'motion': motion, **MOTION_DEFAULTS.get(motion, {})}


def validate_creature_motion_recipe(value):
    if not isinstance(value, dict) or value.keys() - {*DEFAULTS, 'name'}:
        raise ValueError('Use the supported creature motion settings.')
    motion = value.get('motion', DEFAULTS['motion'])
    if not isinstance(motion, str) or motion not in MOTIONS:
        raise ValueError('Choose a supported creature motion.')
    result = _motion_defaults(motion) | value
    for key, (low, high) in LIMITS.items():
        number = result[key]
        if (type(number) not in (int, float) or not low <= number <= high
                or key == 'cycles' and type(number) is not int):
            raise ValueError(f'Creature {key} must be between {low:g} and {high:g}.')
        result[key] = int(number) if key == 'cycles' else float(number)
    if motion in FIXED_CYCLES and result['cycles'] != FIXED_CYCLES[motion]:
        raise ValueError(f'{MOTIONS[motion][0]} requires {FIXED_CYCLES[motion]} cycles.')
    if motion == 'quadruped_walk_stop' and result['duration_s'] < max(3., result['cycles'] * 1.25 + .8):
        raise ValueError('Allow at least 1.25 seconds per walking cycle and 0.8 seconds to hold the final stance.')
    if motion in THREE_WINGBEATS and result['duration_s'] < 4.:
        raise ValueError('Allow at least four seconds for three wingbeats and a terminal glide.')
    if motion == 'jellyfish_turn' and result['duration_s'] < 3.:
        raise ValueError('Allow at least three seconds for the two steering pulses.')
    if result['motion'] != 'swim' and (result['phase_lag'] != .45 or result['travel_m'] != 0):
        raise ValueError('Phase lag and vertical travel are available for swimming only.')
    if 'name' in result:
        name = result['name']
        if (not isinstance(name, str) or not name.strip() or len(name.strip()) > 80
                or any(category(char).startswith('C') for char in name)):
            raise ValueError('Use an animation name of 1 to 80 printable characters.')
        result['name'] = name.strip()
        if animation_recipe(result['name']):
            raise ValueError('TS_* names are reserved for the standard animation library.')
    return result


def _digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _unit(vector):
    length = float(np.linalg.norm(vector))
    if not math.isfinite(length) or length < 1e-8:
        raise ValueError('The selected joint chain has coincident or invalid origins.')
    return np.asarray(vector) / length


class Rig:
    def __init__(self, data, binary):
        skins = data.get('skins', [])
        if len(skins) != 1:
            raise ValueError('Creature motion requires one existing skin.')
        self.joints = list(skins[0].get('joints', []))
        if (not 2 <= len(self.joints) <= 512 or len(set(self.joints)) != len(self.joints)
                or any(type(index) is not int or not 0 <= index < len(data['nodes']) for index in self.joints)):
            raise ValueError('Use a skin with 2 to 512 distinct valid joints.')
        self.parents, self.local, self.world, self.rest, self.order = gltf_rig(data)
        joint_set = set(self.joints)
        names = [data['nodes'][i].get('name') for i in self.joints]
        if any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
            raise ValueError('The rig joints need distinct nonempty names.')
        self.names = dict(zip(self.joints, names))
        self.parent, self.children = {}, defaultdict(list)
        for index in self.joints:
            parent = self.parents.get(index)
            while parent is not None and parent not in joint_set:
                parent = self.parents.get(parent)
            self.parent[index] = parent
            self.children[parent].append(index)
        roots = self.children[None]
        if len(roots) != 1:
            raise ValueError('The skin needs one connected joint root.')
        self.root = roots[0]
        self.heads = {i: self.world[i][:3, 3] for i in self.joints}
        self.vectors = {}
        for index in self.joints:
            children = self.children[index]
            if children:
                child = max(children, key=lambda i: np.linalg.norm(self.heads[i] - self.heads[index]))
                vector = self.heads[child] - self.heads[index]
            else:
                parent = self.parent[index]
                vector = self.heads[index] - self.heads[parent]
            self.vectors[index] = vector
        points = np.array([self.heads[i] for i in self.joints] +
                          [self.heads[i] + self.vectors[i] for i in self.joints])
        self.low, self.high = points.min(axis=0), points.max(axis=0)
        self.size = self.high - self.low
        if max(self.size) < 1e-6:
            raise ValueError('The rig has no usable joint extent.')
        self.center = (self.low + self.high) * .5
        weighted = set()
        for mesh in data.get('meshes', []):
            for primitive in mesh.get('primitives', []):
                attrs = primitive.get('attributes', {})
                if 'JOINTS_0' not in attrs:
                    continue
                sets = sorted(key.split('_')[1] for key in attrs if key.startswith('JOINTS_'))
                total = None
                for number in sets:
                    if 'WEIGHTS_' + number not in attrs:
                        raise ValueError('The skin has incomplete joint/weight attributes.')
                    if data['accessors'][attrs['JOINTS_' + number]]['componentType'] not in (5121, 5123):
                        raise ValueError('The skin joint indices must use unsigned integers.')
                    indices = accessor(data, binary, attrs['JOINTS_' + number]).astype(int)
                    weights = accessor(data, binary, attrs['WEIGHTS_' + number])
                    if (indices.shape != weights.shape or indices.shape[1] != 4
                            or not np.isfinite(weights).all() or (weights < 0).any()
                            or (indices < 0).any() or (indices >= len(self.joints)).any()):
                        raise ValueError('The rig has invalid skin weights.')
                    total = weights.sum(axis=1) if total is None else total + weights.sum(axis=1)
                    weighted.update(indices[weights > 0].tolist())
                if total is None or not np.allclose(total, 1, atol=.002):
                    raise ValueError('The existing skin weights must be normalized.')
        if not weighted:
            raise ValueError('The model has no weighted skin surface.')
        self.weighted = {self.joints[i] for i in weighted}
        self.influential = set(self.weighted)
        for index in self.weighted:
            parent = self.parent[index]
            while parent is not None:
                self.influential.add(parent)
                parent = self.parent[parent]

    def chain(self, start, eligible=lambda _: True):
        pending, distance, following = [(start, False)], {}, {}
        while pending:
            index, visited = pending.pop()
            children = [child for child in self.children[index] if eligible(child)]
            if not visited:
                pending.append((index, True))
                pending.extend((child, False) for child in reversed(children))
                continue
            child = max(children, key=lambda i: distance[i], default=None)
            following[index] = child
            distance[index] = np.linalg.norm(self.vectors[index]) + (distance[child] if child is not None else 0)
        result, index = [], start
        while index is not None:
            result.append(index)
            index = following[index]
        return result


def _deformation(rig):
    motions, pending = {}, [(rig.root, 0, 0.)]
    while pending:
        index, depth, phase = pending.pop()
        if depth and np.linalg.norm(rig.vectors[index]) > 1e-8:
            direction = _unit(rig.vectors[index])
            reference = UP if abs(direction @ UP) < .9 else np.array([1., 0., 0.])
            motions[index] = (_unit(np.cross(direction, reference)), 18. / (1 + depth * .45), phase, False)
        pending.extend((child, depth + 1, phase + .12 + order * .17)
                       for order, child in enumerate(rig.children[index]))
    if not motions:
        raise ValueError('No articulated chain is available for a deformation loop.')
    return motions


def _quadruped(rig):
    def descends(index):
        vector = rig.vectors[index]
        return vector[1] < -max(.2 * np.linalg.norm(vector), .015 * rig.size[1])
    legs = []
    for index in rig.joints:
        parent = rig.parent[index]
        if parent is None or not descends(index) or parent != rig.root and descends(parent):
            continue
        chain = rig.chain(index, descends)
        end = rig.heads[chain[-1]] + rig.vectors[chain[-1]]
        if len(chain) >= 2 and end[1] <= rig.low[1] + .17 * rig.size[1] and rig.heads[index][1]-end[1] > .24 * rig.size[1]:
            legs.append(chain)
    if len(legs) != 4:
        raise ValueError('Four distinct downward supporting leg chains were not recognized.')
    heads = np.array([rig.heads[chain[0]] for chain in legs])[:, [0, 2]]
    pairs = [((0, 1), (2, 3)), ((0, 2), (1, 3)), ((0, 3), (1, 2))]
    ranked = sorted((sum(np.linalg.norm(heads[a]-heads[b]) for a, b in pairing), pairing) for pairing in pairs)
    if ranked[-1][0] <= 1.04 * ranked[-2][0]:
        raise ValueError('The four leg attachments do not form a clear diagonal pairing.')
    _, vectors = np.linalg.eigh(np.cov(heads.T))
    forward = np.array([vectors[0, -1], 0., vectors[1, -1]])
    axis = _unit(np.cross(UP, forward))
    motions = {}
    for pair_index, pair in enumerate(ranked[-1][1]):
        for index in pair:
            hip, knee = legs[index][:2]
            motions[hip] = (axis, 16., pair_index*.5, False)
            motions[knee] = (axis, -19., pair_index*.5+.16, True)
    return motions


def _serpentine(rig):
    if any(len(rig.children[i]) > 1 for i in rig.joints):
        raise ValueError('Serpentine motion requires one continuous, unbranched body chain.')
    chain = rig.chain(rig.root)[1:]
    if len(chain) < 4:
        raise ValueError('At least four articulated body joints are needed after the root.')
    lengths = [np.linalg.norm(rig.vectors[i]) for i in chain]
    total = sum(lengths)
    if total < .8 * max(rig.size):
        raise ValueError('The body chain does not span the rig.')
    horizontal = sum(np.linalg.norm(rig.vectors[i][[0, 2]]) for i in chain)
    axis = UP if horizontal > total*.5 else np.array([1., 0., 0.])
    motions, distance = {}, 0.
    for index, length in zip(chain, lengths):
        position = (distance + length*.5) / total
        motions[index] = (axis, min(17., 77.*length/total)*(.5+.5*position), -1.1*position, False)
        distance += length
    return motions


def _winged(rig):
    found = []
    for side in (-1, 1):
        def extends(index):
            vector = rig.vectors[index]
            return side*vector[0] > .4*np.linalg.norm(vector) and abs(vector[1]) <= .65*np.linalg.norm(vector)
        choices = []
        for index in rig.joints:
            parent = rig.parent[index]
            if parent is None or not extends(index) or parent != rig.root and extends(parent):
                continue
            head = rig.heads[index]
            if abs(head[0]-rig.center[0]) > .23*rig.size[0] or head[1] < rig.low[1]+.3*rig.size[1]:
                continue
            chain = rig.chain(index, extends)
            end = rig.heads[chain[-1]] + rig.vectors[chain[-1]]
            reach = side*(end[0]-head[0])
            if len(chain) >= 2 and reach > .19*rig.size[0]:
                choices.append((reach, chain))
        found.append(max(choices, default=(0., [])))
    (left_reach, left), (right_reach, right) = found
    if not left or not right or min(left_reach, right_reach) < .45*max(left_reach, right_reach):
        raise ValueError('Two sufficiently long, paired lateral chains were not recognized.')
    if abs(rig.heads[left[0]][1]-rig.heads[right[0]][1]) > .25*rig.size[1]:
        raise ValueError('The lateral chain attachments have incompatible heights.')
    motions, axis = {}, np.array([0., 0., 1.])
    for side, chain in ((-1, left), (1, right)):
        motions[chain[0]] = (axis, side*31., 0., False)
        for index in chain[1:]:
            motions[index] = (axis, side*18./(len(chain)-1), -.13, False)
    return motions


PLANNERS = dict(test=_deformation, quadruped=_quadruped, serpentine=_serpentine, winged=_winged)


def _swimmer(rig):
    hubs = [i for i in rig.joints if len(rig.children[i]) >= 3]
    if hubs != [rig.root] or len(rig.joints) < 7:
        raise ValueError('Swimming needs an upright radial rig with one branching body hub at its root.')
    hub = rig.root
    height = float(np.ptp(np.array(list(rig.heads.values()))[:, 1]))
    if height < 1e-5:
        raise ValueError('Orient the swimmer upright in Y-up coordinates before generating a clip.')
    upper, lower, rim, radial_chains = [], [], [], []
    for child in rig.children[hub]:
        chain = rig.chain(child)
        delta = rig.heads[child]-rig.heads[hub]
        radial = float(np.linalg.norm(delta[[0, 2]]))
        end = rig.heads[chain[-1]]
        if delta[1] > height*.12:
            upper.append(chain)
        elif len(chain) >= 2 and end[1] < rig.heads[hub][1]-height*.20:
            lower.append(chain)
            if len(chain) >= 3 and np.linalg.norm((rig.heads[chain[1]]-rig.heads[hub])[[0, 2]]) > height*.03:
                radial_chains.append(chain)
        elif len(chain) == 1 and radial > height*.035 and abs(delta[1]) < height*.20:
            rim.append(child)
    hybrid = bool(upper and len(lower) >= 2 and len(rim) >= 2)
    radial = len(radial_chains) >= 3 and not upper
    if not (hybrid or radial):
        raise ValueError('The rig lacks a distinguishable bell/upper support and independent trailing branches.')
    return dict(hub=hub, upper=upper, lower=lower, rim=rim, radial=radial,
                description='A radial bell pulse with slower recovery and delayed movement along the existing trailing chains.',
                warnings=['Short branches have limited articulation; this clip cannot create joints or fix skin weights.'])


def _continuous(values, *, loop=True):
    values = np.asarray(values, dtype=float)
    for index in range(1, len(values)):
        if values[index-1] @ values[index] < 0:
            values[index] *= -1
    if loop:
        values[-1] = values[0]
    if (not np.isfinite(values).all() or not np.allclose(np.linalg.norm(values, axis=1), 1, atol=1e-6)
            or np.any(np.sum(values[1:]*values[:-1], axis=1) < 0)):
        raise ValueError('The procedural rotation sequence is not finite and continuous.')
    return values.astype('<f4')


def _rotation(rig, index, axis, angle, *, rest_offset=None):
    local = rig.local[index][:3, :3]
    base = local / np.linalg.norm(local, axis=0)
    delta = Rotation.from_rotvec(angle[:, None] * (rig.rest[index].T @ _unit(axis))).as_matrix()
    if rest_offset is not None:
        delta = rest_offset @ delta
    return _continuous(Rotation.from_matrix(base @ delta).as_quat())


def _flight_setup(rig, detection, dragon):
    if dragon and (detection['family'] != 'dragon' or detection['status'] != 'detected'):
        raise ValueError('Dragon flight needs four supporting legs and two distinct wings on the same rig.')
    if not dragon and (detection['family'] != 'bird' or detection['status'] != 'detected'):
        raise ValueError('Bird flight needs a recognized avian rig with two lateral wings and a forward direction.')
    wings = detection.get('wings') or {}
    if set(wings) != {'left', 'right'} or any(len(chain) < 2 for chain in wings.values()):
        raise ValueError('Flight needs two articulated wing chains.')
    left, right = set(wings['left']), set(wings['right'])
    wing_joints = left | right
    if left & right or rig.root in wing_joints or not wing_joints <= set(rig.joints):
        raise ValueError('The wing chains must be distinct joints of the existing skin.')
    if any(not set(chain[1:]) & rig.influential for chain in wings.values()):
        raise ValueError('Both wings need skin influence beyond their attachment.')

    forward = _unit(np.asarray(detection['forward'], dtype=float))
    lateral = _unit(np.cross(UP, forward))
    tips = np.array([rig.heads[chain[-1]] for chain in wings.values()])
    span = float(abs((tips[0] - tips[1]) @ lateral))
    if span < 1e-5:
        raise ValueError('The wings need a measurable span in the rest pose.')
    extensions = [float((rig.heads[chain[-1]] - rig.heads[chain[0]]) @ lateral)
                  for chain in wings.values()]
    if extensions[0] * extensions[1] >= 0:
        raise ValueError('The wings do not extend out to opposite sides.')
    if min(map(abs, extensions)) < .18 * span:
        raise ValueError('A wing is folded inward in the rest pose. Spread both wings before generating flight.')
    return wings, forward, lateral, extensions, span


def _open_wing_loop(rig, detection, wings, forward, lateral, extensions, phase, amplitude):
    # The lifted rest pose represents an already airborne bird. Timing and bend
    # offsets keep the inner wing and tip from moving as a single rigid flap.
    rotations = {}
    for chain, along in zip(wings.values(), extensions):
        direction = math.copysign(1., along)
        for index, degrees, lag in zip(chain, (27., 10., 5.), (0., .34, .68)):
            offset = degrees * amplitude * (np.sin(phase-lag) + .12*np.sin(2*(phase-lag)))
            rotations[index] = _rotation(rig, index, forward, direction * np.deg2rad(offset))

    legs = detection.get('legs') or {}
    tucked = 0
    for chain in legs.values():
        if not chain or chain[0] == rig.root or chain[0] in rotations or chain[0] not in rig.influential:
            continue
        rotations[chain[0]] = _rotation(rig, chain[0], lateral, np.deg2rad(38. + 2.*np.sin(phase)))
        tucked += 1
    rotations[rig.root] = _rotation(rig, rig.root, lateral, np.deg2rad(2.5*amplitude*np.sin(phase+.65)))
    return rotations, tucked


def _in_place_flight(rig, wings, forward, span, lift, cycles, phase, amplitude, rotations, tucked):
    rise = lift + .018 * span * amplitude * (np.sin(phase-.3) + math.sin(.3))
    parent = rig.parents.get(rig.root)
    linear = rig.world[parent][:3, :3] if parent is not None else np.eye(3)
    direction = np.linalg.solve(linear, UP)
    root_values = (rig.local[rig.root][:3, 3] + rise[:, None] * direction).astype('<f4')
    root_values[-1] = root_values[0]
    return rotations, {rig.root: root_values}, dict(
        flight='flapping', wingspan_m=span, lift_m=lift, cycles=cycles, tucked_legs=tucked,
        wing_chains=copy.deepcopy(wings), forward=forward.tolist())


def _leg_tuck_plan(rig, chain, forward, lateral, blocked, body_pitch):
    """Aim a weighted leg's sagittal segments rearwards without changing their lengths."""
    if len(chain) < 2 or set(chain) & blocked or not set(chain[1:]) & rig.weighted:
        return None
    joints = list(chain)
    while len(joints) < 8:
        children = [child for child in rig.children[joints[-1]] if child in rig.influential]
        if len(children) != 1 or children[0] in blocked:
            break
        joints.append(children[0])

    segments = np.array([rig.heads[end] - rig.heads[start] for start, end in zip(joints, joints[1:])])
    length = np.linalg.norm(segments, axis=1)
    if np.any(length < 1e-6) or np.dot(segments[0], UP) >= -.35 * length[0]:
        return None
    heading = np.arctan2(-segments @ forward, -segments @ UP)
    angles, poses, cumulative = [], [], body_pitch
    # On a pitched body, fold the shank under the belly and align the toes
    # behind it. Applying the old tuck on top of pitch straightens the leg.
    rearward_headings = (26., 106., 95., 82., 80.) if body_pitch else (57., 75., 74., 58., 56.)
    for index, angle in enumerate(heading):
        # Draw the lower leg back while leaving the foot slightly down to soften the ankle bend.
        desired = math.radians(rearward_headings[min(index, len(rearward_headings)-1)])
        wanted = desired - angle - cumulative
        limit = math.radians(100. if body_pitch and index == 1 else 84. if index == 0 else 55.)
        change = float(np.clip(math.atan2(math.sin(wanted), math.cos(wanted)), -limit, limit))
        cumulative += change
        angles.append(change)
        poses.append(Rotation.from_rotvec(cumulative * lateral).apply(segments[index]))
    pose = np.cumsum(poses, axis=0)
    reach = float(length.sum())
    if (np.max(pose @ UP) > -.025 * reach or pose[-1] @ UP > -.075 * reach
            or -pose[-1] @ forward < .60 * reach):
        return None
    return joints, angles


def _bird_tucked_legs(rig, detection, forward, lateral, wings, pressure, tuck_amount, body_pitch):
    legs = detection.get('legs') or {}
    if set(legs) != {'left', 'right'} or set(legs['left']) & set(legs['right']):
        return {}, {}
    blocked = {rig.root, *(joint for chain in wings.values() for joint in chain)}
    plans = {side: _leg_tuck_plan(rig, chain, forward, lateral, blocked, body_pitch) for side, chain in legs.items()}
    if any(plan is None for plan in plans.values()):
        return {}, {}
    tracks, chains = {}, {}
    for side, (joints, angles) in plans.items():
        chains[side] = joints
        for index, (joint, angle) in enumerate(zip(joints, angles)):
            flex = math.radians(1.5 if index == 0 else -.75 if index == 1 else 0.)
            tracks[joint] = _rotation(rig, joint, lateral, tuck_amount * (angle + flex * pressure))
    return tracks, chains


def _glide_wing_spread(rig, chain, outward, flight_up=UP):
    """Fit the frontal angles of a hanging wing while preserving its rearward sweep."""
    segments = np.diff([rig.heads[j] for j in chain], axis=0)
    reach = segments @ outward
    rise = segments @ UP
    lengths = np.hypot(reach, rise)
    if len(segments) < 2 or lengths.sum() < 1e-6 or rise.sum() > -.32 * lengths.sum():
        return {}
    # Only unfold an outward chain with a descending outer wing. Feathers on
    # a folded-back branch cannot be placed from the frontal projection alone.
    if np.any(reach < -.12 * lengths) or rise[-1] > -.42 * lengths[-1]:
        return {}
    # After pitching a perched bird, level the primaries against the flight
    # horizon. Both the new up vector and the segment vectors are in rest space.
    rise = segments @ flight_up
    lengths = np.hypot(reach, rise)
    if lengths.sum() < 1e-6:
        return {}
    station = (np.cumsum(lengths) - .5 * lengths) / lengths.sum()
    target = np.deg2rad(np.interp(station, [0., .45, 1.], [8., 5., -4.]))
    absolute = np.clip(target - np.arctan2(rise, reach), -np.pi/2, np.pi/2)
    return dict(zip(chain[:-1], np.diff(absolute, prepend=0.)))


def _perched_body_pitch(rig, detection, wings, forward):
    """Estimate flight pitch only on a perched body with an identifiable neck and beak."""
    legs = detection.get('legs') or {}
    chest = rig.parent[wings['left'][0]]
    if (chest is None or chest != rig.parent[wings['right'][0]]
            or set(legs) != {'left', 'right'} or not all(legs.values())):
        return 0., []
    neck = [j for j in rig.children[chest] if j not in (wings['left'][0], wings['right'][0])]
    if len(neck) != 1:
        return 0., []
    while len(rig.children[neck[-1]]) == 1:
        neck.append(rig.children[neck[-1]][0])
    if len(neck) < 2 or rig.children[neck[-1]]:
        return 0., []
    beak = rig.heads[neck[-1]] - rig.heads[neck[-2]]
    if beak @ forward <= 0 or beak @ UP >= 0:
        return 0., []
    hips = np.mean([rig.heads[leg[0]] for leg in legs.values()], axis=0)
    body = rig.heads[chest] - hips
    elevation = math.atan2(body @ UP, body @ forward)
    if not math.radians(42.) < elevation < math.radians(94.):
        return 0., []
    return min(elevation - math.radians(14.), math.radians(54.)), neck[:-1]


def _dragon_spread(rig, chain, outward):
    # A bat-like wrist can stand above the shoulder even when the outer tip points down.
    # Fit the leading edge in the frontal plane while retaining its rearward sweep.
    segments = np.diff([rig.heads[j] for j in chain], axis=0)
    reach, rise = segments @ outward, segments @ UP
    current = np.arctan2(rise, reach)
    desired = np.deg2rad(np.linspace(16., -4., len(segments)))
    cumulative, spread = 0., {}
    for j, angle, target, extent in zip(chain, current, desired, np.hypot(reach, rise)):
        if extent < 1e-6:
            continue
        delta = target - angle - cumulative
        adjust = np.clip(math.atan2(math.sin(delta), math.cos(delta)), -1.18, 1.18)
        spread[j] = adjust
        cumulative += adjust
    return spread


def _dragon_limbs(rig, detection, forward, lateral, pressure, rhythm):
    legs, wings = detection['legs'], detection['wings']
    if set(legs) != {'front_left', 'front_right', 'hind_left', 'hind_right'}:
        raise ValueError('Dragon flight requires two front and two hind leg chains.')
    occupied = {rig.root, *(j for chain in wings.values() for j in chain)}
    rotations = {}
    for role, chain in legs.items():
        if len(chain) < 2 or occupied.intersection(chain) or not rig.influential.intersection(chain[1:]):
            raise ValueError('Each dragon leg must have a separate, weighted joint chain.')
        occupied.update(chain)
        # Front elbows turn back under the chest; hind knees turn forward under the hips.
        targets = (72., -85., 86.) if role.startswith('front') else (-65., 94., 76.)
        joints = list(chain)
        lengths = np.linalg.norm(np.diff([rig.heads[j] for j in joints], axis=0), axis=1)
        if role.startswith('front') and len(lengths) >= 3 and lengths[0] < .60 * min(lengths[1:3]):
            # A short shoulder link places the upper arm out on the side of the ribcage.
            joints = joints[1:]
        cumulative = 0.
        for k, (j, end) in enumerate(zip(joints, joints[1:])):
            segment = rig.heads[end] - rig.heads[j]
            heading = math.atan2(-segment @ forward, -segment @ UP)
            delta = math.radians(targets[min(k, 2)]) - heading - cumulative
            limit = math.radians(75. if k == 0 else 105. if k == 1 else 78.)
            adjust = float(np.clip(delta, -limit, limit))
            cumulative += adjust
            rotations[j] = _rotation(rig, j, lateral, adjust * (.95 + .05 * pressure))
        paw = chain[-1]
        if rig.children[paw]:
            # Let the claws hang naturally under the tucked wrist or ankle.
            cancel = np.clip(-cumulative, -math.pi/3, math.pi/3)
            rotations[paw] = _rotation(rig, paw, lateral, cancel * (.95 + .05 * pressure))
    tail = detection.get('tail') or []
    if tail and not occupied.intersection(tail) and rig.influential.intersection(tail):
        for k, j in enumerate(tail[:-1]):
            station = (k + 1) / len(tail)
            offset = math.radians(3.5) * np.sin(math.tau * rhythm - 1.8 * station) * pressure
            rotations[j] = _rotation(rig, j, lateral, offset)
    return rotations, legs


def _flight_solve(rig, detection, times, options):
    dragon = options['motion'] == 'dragon_flap_glide'
    wings, forward, lateral, extensions, span = _flight_setup(rig, detection, dragon)
    elapsed = times.astype(float)
    duration = elapsed[-1]
    amplitude = math.tanh(options['amplitude']) / math.tanh(1.)
    sides = [math.copysign(1., along) * lateral for along in extensions]
    spread_wing = _dragon_spread if dragon else _glide_wing_spread
    spreads = [spread_wing(rig, chain, side) for chain, side in zip(wings.values(), sides)]
    # A verified pair of hanging wings distinguishes a perched bird from
    # an already airborne rig, whose established motion needs no body fitting.
    pitch, neck = _perched_body_pitch(rig, detection, wings, forward) if all(spreads) else (0., [])
    loop = options['motion'] == 'bird_flight'
    if loop:
        flaps = options['cycles']
        loop_angle = math.tau * flaps * elapsed / duration
        if not pitch:
            rotations, tucked = _open_wing_loop(rig, detection, wings, forward, lateral, extensions, loop_angle, amplitude)
            return _in_place_flight(rig, wings, forward, span, .16 * span, flaps, loop_angle, amplitude, rotations, tucked)
        phase = elapsed / duration
    else:
        flaps = 3 if options['motion'] in THREE_WINGBEATS else 0
        glide_start = float(times[int(np.searchsorted(times, .56 * duration))]) if flaps else 0.
        phase = np.clip(elapsed / glide_start, 0., 1.) if flaps else np.zeros(len(times))
        glide = np.clip((elapsed - glide_start) / (duration - glide_start), 0., 1.)
    stroke_strength = .6 + .4 * amplitude
    rhythm = flaps * phase
    stroke = rhythm - np.floor(rhythm)
    pressure = np.sin(np.pi * stroke)**2
    rotations = {}
    stroke_axis = forward
    # The shoulder articulates relative to the pitched trunk. Limit the
    # whole wing's forward tilt to keep the primary feathers extended laterally.
    wing_pitch = min(pitch, math.radians(12.))
    if pitch:
        back_to_rest = Rotation.from_rotvec(-wing_pitch * lateral)
        stroke_axis = back_to_rest.apply(forward)
        spreads = [_glide_wing_spread(rig, chain, side, back_to_rest.apply(UP))
                   for chain, side in zip(wings.values(), sides)]
    for chain, along, spread in zip(wings.values(), extensions, spreads):
        direction = math.copysign(1., along)
        stroke_profile = ((4., 32., 0., 1.4), (-2.5, 10., .10, .4), (-1., 6., .18, .2))
        for i, index in enumerate(chain):
            if i >= len(stroke_profile) and index not in spread:
                break
            camber, degrees, lag, trim = stroke_profile[i] if i < len(stroke_profile) else (0., 0., 0., 0.)
            feather_phase = stroke - lag * np.sin(np.pi * stroke)
            lift = np.sin(np.pi * feather_phase)**2
            drift = trim * amplitude * np.sin(math.tau * glide - lag) if not flaps else 0.
            offset = camber - degrees * stroke_strength * lift + drift
            rest_offset = None
            if pitch and i == 0:
                rest_offset = Rotation.from_rotvec((wing_pitch - pitch) * (rig.rest[index].T @ lateral)).as_matrix()
            rotations[index] = _rotation(rig, index, stroke_axis, direction * (np.deg2rad(offset) + spread.get(index, 0.)),
                                         rest_offset=rest_offset)

    # On a perched rest pose, a full tuck can drag the hindquarters with the feet.
    tuck_amount = .45 if all(spreads) and not pitch else 1.
    if dragon:
        leg_tracks, leg_chains = _dragon_limbs(rig, detection, forward, lateral, pressure, rhythm)
    else:
        leg_tracks, leg_chains = _bird_tucked_legs(rig, detection, forward, lateral, wings, pressure, tuck_amount, pitch)
    rotations.update(leg_tracks)
    body_pitch = pitch + np.deg2rad(-1.5 + 2.5 * amplitude * pressure)
    rotations[rig.root] = _rotation(rig, rig.root, lateral, body_pitch)
    if neck:
        # Distribute gaze stabilization along the neck; a hooked bill retains
        # its natural downward bend while the skull keeps its rest orientation.
        neck_share = np.linspace(2., 1., len(neck))
        for joint, share in zip(neck, neck_share / neck_share.sum()):
            rotations[joint] = _rotation(rig, joint, lateral, -share * body_pitch)
    if loop:
        return _in_place_flight(rig, wings, forward, span, .24 * span, flaps, loop_angle, amplitude, rotations, len(leg_chains))
    lift = span * (.24 + .045 * phase**2 * (3. - 2. * phase) + .014 * amplitude * pressure)
    drop = span * min(.13, .020 * (duration - glide_start)) * (.75 + .25 * amplitude)
    descent = drop * (glide if not flaps else glide**2 * (2. - glide))
    travel = span * duration * (.34 + .14 * amplitude)
    displacement = (travel * elapsed[:, None] / duration * forward + (lift - descent)[:, None] * UP)
    parent = rig.parents.get(rig.root)
    linear = rig.world[parent][:3, :3] if parent is not None else np.eye(3)
    root_values = rig.local[rig.root][:3, 3] + displacement @ np.linalg.inv(linear).T
    return rotations, {rig.root: root_values.astype('<f4')}, dict(
        flight='flap_glide' if flaps else 'glide', wingspan_m=span, travel_m=travel, descent_m=drop,
        flap_count=flaps, glide_start_s=glide_start, glide_duration_s=float(duration - glide_start),
        tucked_legs=len(leg_chains), tucked_leg_chains=leg_chains, wing_chains=copy.deepcopy(wings),
        forward=forward.tolist())


def _pulse(phase):
    p = phase % 1
    def smooth(value):
        value = np.clip(value, 0, 1)
        return value**3 * (10 + value*(-15+6*value))
    return np.where(p < .26, smooth(p/.26), 1-smooth((p-.26)/.55))


def _bell_tracks(rig, topology, amount, translations):
    hub = topology['hub']
    bell_height = max((rig.heads[index][1] - rig.heads[hub][1]
                       for chain in topology['upper'] for index in chain),
                      default=.25*rig.size[1])
    world_scales = {hub: 1-amount}
    offsets = {hub: np.zeros((len(amount), 3))}
    scales = {hub: world_scales[hub][:, None] * np.linalg.norm(rig.local[hub][:3, :3], axis=0)}

    def set_joint(index, scale, offset):
        parent = rig.parent[index]
        parent_scale = world_scales[parent]
        rest_delta = rig.heads[index] - rig.heads[parent]
        # Compensate for inherited contraction before placing this joint in the bell frame.
        parent_linear = rig.world[rig.parents[index]][:3, :3]
        adjustment = ((rest_delta + offset - offsets[parent])/parent_scale[:, None] - rest_delta)
        translations[index] = rig.local[index][:3, 3] + adjustment @ np.linalg.inv(parent_linear).T
        scales[index] = (scale/parent_scale)[:, None] * np.linalg.norm(rig.local[index][:3, :3], axis=0)
        offsets[index], world_scales[index] = offset, scale

    for chain in topology['upper']:
        for index in chain:
            elevation = np.clip((rig.heads[index][1]-rig.heads[hub][1])/bell_height, 0, 1)
            radial = rig.heads[index] - rig.heads[hub]
            radial[1] = 0
            # Keep the dome rounded and lengthen it slightly as the lip closes.
            strength = 1-.52*elevation
            rise = elevation*(1.9*elevation-1.35)*bell_height
            offset = amount[:, None] * (-strength*radial + rise*UP)
            set_joint(index, 1-strength*amount, offset)
    for index in topology['rim']:
        radial = rig.heads[index]-rig.heads[hub]
        radial[1] = 0
        offset = amount[:, None] * (-1.10*radial - .33*bell_height*UP)
        set_joint(index, 1-amount, offset)
    for chain in topology['lower']:
        index = chain[0]
        radial = rig.heads[index]-rig.heads[hub]
        radial[1] = 0
        # Follow the attachment point without shortening the dangling chain.
        set_joint(index, np.ones_like(amount), -.65*amount[:, None]*radial)
    return scales


def _body_plan(family, rig, data, binary):
    if family == 'jellyfish':
        return jellyfish_plan(rig, _swimmer(rig))
    return BODY_PLANNERS[family](rig, data, binary)


def _body_tracks(family, rig, plan, times, options):
    continuous = partial(_continuous, loop=options['motion'] not in ONE_SHOT_MOTIONS)
    if family == 'jellyfish':
        return solve_jellyfish(rig, plan, times, options, continuous, bell_tracks=_bell_tracks)
    return BODY_SOLVERS[family](rig, plan, times, options, continuous)


def _solve(rig, data, binary, options):
    frames = round(options['duration_s']*FPS)
    computations = np.arange(frames+1, dtype=float)
    phase = (computations % frames) / frames
    times = np.linspace(0, options['duration_s'], frames+1, dtype='<f4')
    rotations, translations, scales = {}, {}, {}
    family = BODY_PRESET_FAMILY.get(options['motion'])
    if family:
        tracks = _body_tracks(family, rig, _body_plan(family, rig, data, binary), times, options)
        return (times, *tracks)
    if options['motion'] in GAIT_SOLVERS:
        walk = _planned_walk(rig, data, binary, _detect_rig(rig, data, binary))
        gait_solver = _compatible_gait(options['motion'], walk)
        continuous = partial(_continuous, loop=options['motion'] not in ONE_SHOT_MOTIONS)
        rotations, translations, details = gait_solver(rig, walk, times, options, continuous)
        return times, rotations, translations, scales, details
    if options['motion'] in FLIGHT_MOTIONS:
        rotations, translations, details = _flight_solve(rig, _detect_rig(rig, data, binary), times, options)
        return times, rotations, translations, scales, details
    if options['motion'] != 'swim':
        for index, (axis, degrees, offset, lift) in PLANNERS[options['motion']](rig).items():
            wave = np.sin(math.tau*(phase*options['cycles']+offset))
            if lift:
                wave = np.maximum(0, wave)**2
            rotations[index] = _rotation(rig, index, axis, math.radians(degrees*options['amplitude'])*wave)
        return times, rotations, translations, scales, {}

    topology = _swimmer(rig)
    hub = topology['hub']
    slow, pulse_phase = phase*math.tau, phase*options['cycles']
    contraction = _pulse(pulse_phase)
    amplitude = options['amplitude']
    drift = (Rotation.from_rotvec(np.outer(.035*amplitude*np.sin(slow), [1, 0, 0])).as_matrix()
             @ Rotation.from_rotvec(np.outer(.045*amplitude*(np.sin(slow+.5)-math.sin(.5)), [0, 0, 1])).as_matrix())
    parent = rig.parents.get(hub)
    parent_rest = rig.rest[parent] if parent is not None else np.eye(3)
    rotations[hub] = _continuous(Rotation.from_matrix(parent_rest.T @ drift @ rig.rest[hub]).as_quat())
    if options['travel_m']:
        travel = options['travel_m'] * np.column_stack([.12*np.sin(slow), .5*(1-np.cos(math.tau*pulse_phase)), .08*(np.cos(slow)-1)])
        linear = rig.world[parent][:3, :3] if parent is not None else np.eye(3)
        translations[hub] = (rig.local[hub][:3, 3] + travel @ np.linalg.inv(linear).T).astype('<f4')
    scales = _bell_tracks(rig, topology, min(.36, .26*amplitude)*contraction, translations)
    for index in topology['rim']:
        radial = rig.heads[index]-rig.heads[hub]
        radial[1] = 0
        rotations[index] = _rotation(rig, index, np.cross(UP, _unit(radial)), math.radians(12*amplitude)*contraction)
    longest = max(sum(np.linalg.norm(rig.vectors[i]) for i in chain) for chain in topology['lower'])
    for branch, chain in enumerate(topology['lower']):
        radial = rig.heads[chain[-1]]-rig.heads[hub]
        radial[1] = 0
        if np.linalg.norm(radial) < longest*.02:
            radial = np.array([math.cos(branch*math.tau/len(topology['lower'])), 0., math.sin(branch*math.tau/len(topology['lower']))])
        axis = np.cross(UP, _unit(radial))
        distance = 0.
        total = sum(np.linalg.norm(rig.vectors[i]) for i in chain)
        for step, index in enumerate(chain):
            length = np.linalg.norm(rig.vectors[index])
            along = (distance + length*.5)/max(longest, 1e-8)
            delay = along*options['phase_lag']*options['cycles']/options['duration_s']
            delayed = pulse_phase-delay
            wave = .68*_pulse(delayed) + .32*np.sin(math.tau*delayed+branch*.55)
            freedom = (.25+.75*along)*min(1., math.sqrt(length/max(total, 1e-8))*2)
            angle = math.radians(14*amplitude)*freedom*wave
            if topology['radial'] and step == 0:
                angle = math.radians(12*amplitude)*contraction
            rotations[index] = _rotation(rig, index, axis, angle)
            distance += length
    return times, rotations, translations, scales, dict(swim_topology=topology['description'],
        trailing_branches=len(topology['lower']), radial_short_branches=len(topology['rim']), warnings=topology['warnings'])


def _inspect(path):
    data, binary = read(path)
    if len(data.get('buffers', [])) != 1 or data['buffers'][0].get('uri') or not binary:
        raise ValueError('Creature motion requires a GLB with one embedded binary buffer.')
    rig = Rig(data, binary)
    return data, binary, rig


def _compatible_gait(motion, walk):
    if (motion == 'centaur_walk') != bool(walk.upper_body):
        raise ValueError('Choose the walk for the detected skeleton family.')
    return GAIT_SOLVERS[motion]


def _planned_walk(rig, data, binary, detection):
    walk = plan_walk(rig, data, binary, detection)
    animated = {rig.root, *(joint for leg in walk.legs for joint in (leg.hip, leg.hinge, leg.paw))}
    if any('matrix' in data['nodes'][index] for index in animated):
        raise ValueError('A walk needs editable translation and rotation transforms on the root and leg joints.')
    return walk


def _detect_rig(rig, data, binary):
    detection = detect_creature_glb(data)
    if detection['status'] == 'detected':
        try:
            points = rest_surface(rig, data, binary)
        except (ValueError, TypeError, KeyError, IndexError):
            detection['evidence']['surface_orientation'] = 'unavailable'
        else:
            detection = detect_creature_glb(data, surface_points=points)
    return detection


def creature_motion_capabilities(source):
    result = dict(available=False, reason='', motions=[], defaults=dict(DEFAULTS), limits=copy.deepcopy(LIMITS))
    try:
        data, binary, rig = _inspect(Path(source))
    except (ValueError, TypeError, KeyError, IndexError, RecursionError, np.linalg.LinAlgError) as error:
        result['reason'] = str(error)
        return result
    except OSError:
        result['reason'] = 'The completed rig GLB is unavailable.'
        return result
    detection = _detect_rig(rig, data, binary)
    result.update(joint_count=len(rig.joints), source_sha256=_digest(source), creature_family=detection)
    plan, plan_error = None, ''
    try:
        plan = _planned_walk(rig, data, binary, detection)
    except (ValueError, np.linalg.LinAlgError) as error:
        plan_error = str(error)
    body_plans, body_errors = {}, {}
    for family in dict.fromkeys(BODY_PRESET_FAMILY.values()):
        try:
            body_plans[family] = _body_plan(family, rig, data, binary)
        except (ValueError, np.linalg.LinAlgError) as error:
            body_errors[family] = str(error)
    for motion, (name, description) in MOTIONS.items():
        try:
            if motion in BODY_PRESET_FAMILY:
                family = BODY_PRESET_FAMILY[motion]
                if family in body_errors:
                    raise ValueError(body_errors[family])
                defaults = _motion_defaults(motion)
                times = np.linspace(0., defaults['duration_s'], round(defaults['duration_s'] * FPS) + 1, dtype='<f4')
                rotations, translations, scales, _ = _body_tracks(family, rig, body_plans[family], times, defaults)
                animated = rotations.keys() | translations.keys() | scales.keys()
            elif motion in GAIT_SOLVERS:
                if plan is None:
                    raise ValueError(plan_error)
                defaults = _motion_defaults(motion)
                times = np.linspace(0., defaults['duration_s'], round(defaults['duration_s'] * FPS) + 1, dtype='<f4')
                continuous = partial(_continuous, loop=motion not in ONE_SHOT_MOTIONS)
                rotations, translations, _ = _compatible_gait(motion, plan)(rig, plan, times, defaults, continuous)
                animated = rotations.keys() | translations.keys()
            elif motion in FLIGHT_MOTIONS:
                defaults = _motion_defaults(motion)
                times = np.linspace(0., defaults['duration_s'], round(defaults['duration_s']*FPS)+1)
                rotations, translations, _ = _flight_solve(rig, detection, times, defaults)
                animated = rotations.keys() | translations.keys()
            elif motion == 'swim':
                swimmer = _swimmer(rig)
                animated = {swimmer['hub'], *swimmer['rim'],
                            *(i for chain in swimmer['upper'] + swimmer['lower'] for i in chain)}
            else:
                animated = PLANNERS[motion](rig).keys()
            if any('matrix' in data['nodes'][i] for i in animated):
                raise ValueError('Animated joints need translation/rotation/scale, not matrix transforms.')
            if not animated & rig.influential:
                raise ValueError('The selected chains have no skin influence.')
            reason = ''
        except (ValueError, np.linalg.LinAlgError) as error:
            reason = str(error)
        entry = dict(id=motion, name=name, description=description, available=not reason, reason=reason,
                     preview_available=not reason, loop=motion not in ONE_SHOT_MOTIONS)
        if motion in MOTION_DEFAULTS:
            entry['defaults'] = _motion_defaults(motion)
        if motion in FIXED_CYCLES:
            entry['fixed_cycles'] = True
        if motion == 'quadruped_walk_stop':
            entry['limits'] = {'duration_s': [3., LIMITS['duration_s'][1]]}
        if motion in THREE_WINGBEATS:
            entry['limits'] = {'duration_s': [4., LIMITS['duration_s'][1]]}
        if motion == 'jellyfish_turn':
            entry['limits'] = {'duration_s': [3., LIMITS['duration_s'][1]]}
        result['motions'].append(entry)
    result['available'] = any(item['available'] for item in result['motions'])
    recognized = {BODY_PRESET_FAMILY[item['id']] for item in result['motions']
                  if item['available'] and item['id'] in BODY_PRESET_FAMILY}
    if detection['status'] != 'detected' and len(recognized) == 1:
        family, = recognized
        result['creature_family'] = dict(status='detected', family=family, reason=BODY_PLAN_REASONS[family],
                                         evidence={'joints': len(rig.joints), 'source': 'skinned_model'})
    if not result['available']:
        result['reason'] = 'No supported articulated motion was recognized on this rig.'
    return result


def _plan_clip(before, oldbin, rig, options):
    times, rotations, translations, scales, details = _solve(rig, before, oldbin, options)
    animated = rotations.keys() | translations.keys() | scales.keys()
    if any('matrix' in before['nodes'][index] for index in animated):
        raise ValueError('Animated joints need translation/rotation/scale, not matrix transforms.')
    if not animated & rig.influential:
        raise ValueError('The selected chains have no skin influence.')
    existing = {clip.get('name') for clip in before.get('animations', [])}
    name = options.get('name') or MOTIONS[options['motion']][0]
    if 'name' in options and name in existing:
        raise ValueError('This animation name already exists on the model.')
    if 'name' not in options:
        base, count = name, 2
        while name in existing:
            name, count = f'{base} {count}', count+1
    return name, times, rotations, translations, scales, details


def preview_creature_clip(source, options, revision):
    data, binary, rig = _inspect(source)
    name, times, rotations, translations, scales, _ = _plan_clip(data, binary, rig, options)
    tracks = [dict(node=index, path=path, values=np.asarray(values, dtype='<f4').ravel().tolist())
              for path, channels in (('rotation', rotations), ('translation', translations), ('scale', scales))
              for index, values in channels.items()]
    return dict(revision=revision, motion=options['motion'], name=name, root_node=rig.root, duration_s=options['duration_s'],
                loop=options['motion'] not in ONE_SHOT_MOTIONS, times=times.astype('<f4').tolist(), tracks=tracks)


def write_creature_clip(source, destination, recipe):
    options = validate_creature_motion_recipe(recipe)
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve() or destination.exists():
        raise ValueError('Write the creature animation to a new staged GLB, preserving the source.')
    source_hash = _digest(source)
    before, oldbin, rig = _inspect(source)
    name, times, rotations, translations, scales, details = _plan_clip(before, oldbin, rig, options)
    animated = rotations.keys() | translations.keys() | scales.keys()
    data, binary = copy.deepcopy(before), bytearray(oldbin)
    time_index = append_access(data, binary, times, 'SCALAR')
    samplers, channels = [], []
    for path, tracks, kind in (('rotation', rotations, 'VEC4'), ('translation', translations, 'VEC3'),
                               ('scale', scales, 'VEC3')):
        for index, values in tracks.items():
            value_index = append_access(data, binary, values, kind)
            samplers.append(dict(input=time_index, output=value_index, interpolation='LINEAR'))
            channels.append(dict(sampler=len(samplers)-1, target=dict(node=index, path=path)))
    saved_recipe = {**options, 'name': name}
    motion = options['motion']
    planted = motion in GAIT_SOLVERS
    locomotion = planted and motion != 'quadruped_alert'
    trot = motion == 'quadruped_trot'
    flight = motion in FLIGHT_MOTIONS
    gliding = flight and motion != 'bird_flight'
    body_family = BODY_PRESET_FAMILY.get(motion)
    new_motion = bool(body_family) or motion in (ONE_SHOT_MOTIONS | FIXED_CYCLES.keys())
    root_motion = ('forward_and_vertical' if gliding else 'forward' if locomotion else
                   'looped_vertical_drift' if flight or options['travel_m'] else 'in_place')
    version = 6 if new_motion else 5 if flight else 4 if trot else 3 if locomotion else 2 if scales else 1
    motion_metadata = dict(version=version, recipe=saved_recipe, effective_motion=motion)
    if body_family:
        root_motion = {'jellyfish_pulse': 'in_place', 'jellyfish_turn': 'forward_and_vertical'}.get(motion, 'forward')
        motion_metadata.update(version=7, root_motion=root_motion, family=body_family)
    if new_motion:
        motion_metadata.update(loop=motion not in ONE_SHOT_MOTIONS, root_node=rig.root)
    if locomotion:
        motion_metadata.update(root_motion=root_motion, travel_m=details['travel_m'], stride_m=details['stride_m'])
    if motion == 'centaur_walk':
        motion_metadata.update(version=7, family='centaur', loop=True, root_node=rig.root, gait='walk')
    if motion == 'quadruped_walk_stop':
        motion_metadata['stop_hold_s'] = details['stop_hold_s']
    if trot:
        motion_metadata.update(gait='trot', stance_fraction=details['contact_report']['stance_fraction'],
                               diagonal_pairs=details['contact_report']['diagonal_pairs'],
                               suspension_samples=details['contact_report']['suspension_samples'])
    if flight:
        motion_metadata.update(flight=details['flight'], root_motion=root_motion,
                               wingspan_m=details['wingspan_m'])
        if motion == 'dragon_flap_glide':
            motion_metadata.update(family='dragon', tucked_legs=details['tucked_legs'])
    if gliding:
        motion_metadata.update({key: details[key] for key in ('flap_count', 'glide_start_s', 'glide_duration_s', 'travel_m', 'descent_m')})
    data.setdefault('animations', []).append(dict(name=name, samplers=samplers, channels=channels,
                                                  extras={'trellis_creature_motion': motion_metadata}))
    data['buffers'][0]['byteLength'] = len(binary)
    preservation = verify_preservation(before, oldbin, data, binary)
    if _digest(source) != source_hash:
        raise ValueError('The source model changed while the creature clip was being prepared.')
    _write_atomic(destination, data, binary)
    final, saved_binary = read(destination)
    verify_preservation(before, oldbin, final, saved_binary)
    limitations = ('Skinned paw contacts are checked on level ground. Review body clearance and limb overlap on the model.'
                   if planted else 'Procedural preview: review deformation. Existing topology, weights and joint count are unchanged; no contact or collision correction.')
    if motion == 'hexapod_walk':
        limitations = 'Foot contacts are fitted on level ground. Check clearance on uneven terrain.'
    if motion == 'centaur_walk':
        limitations = 'Hoof contacts are fitted on level ground. Check the stance against the floor grid.'
    return dict(clip=name, duration_s=options['duration_s'], effective_motion=motion,
        animated_bones=len(animated), fps=FPS, frames=len(times), recipe=saved_recipe,
        root_motion=root_motion, loop=motion not in ONE_SHOT_MOTIONS,
        source_sha256=source_hash, output_sha256=_digest(destination),
        preservation=preservation, **details,
        limitations=limitations)

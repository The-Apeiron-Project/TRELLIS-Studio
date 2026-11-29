"""Recognize supported creature anatomies and their signed rest-space axes."""
from collections import defaultdict
from itertools import combinations
import re

import numpy as np

from creature_rig import MAX_CREATURE_BONES, validate_creature_bones
from generated_motion import gltf_rig


GLTF_UP = (0., 1., 0.)
AXLE_PAIRINGS = (((0, 1), (2, 3)), ((0, 2), (1, 3)), ((0, 3), (1, 2)))
FACE = frozenset(('head', 'snout', 'muzzle', 'nose', 'jaw', 'skull'))
BIRD_FACE = FACE | {'beak', 'bill'}
WING = frozenset(('wing', 'feather', 'primary', 'pinion'))
HUMANOID_HAND = frozenset(('finger', 'thumb', 'pinky', 'index', 'ring', 'hand'))


def _report(status, reason, evidence, *, family='quadruped', forward=None, legs=None, wings=None):
    report = dict(family=family if status == 'detected' else 'unknown',
                  status=status, reason=reason, evidence=evidence,
                  legs=legs or {}, forward=forward, up=list(GLTF_UP))
    if wings is not None:
        report['wings'] = wings
    return report


def _support_chains(heads, parents, children, floor, height, *, minimum_drop=.28, attachment_height=.42):
    floor_band = floor + .14 * height
    columns = defaultdict(list)
    for endpoint in heads:
        if children[endpoint] or heads[endpoint][1] > floor_band:
            continue
        path = [endpoint]
        while (parent := parents[path[-1]]) is not None:
            if len(children[parent]) > 1 and heads[parent][1] >= floor + attachment_height * height:
                if len(path) >= 2 and heads[path[-1]][1] - heads[endpoint][1] >= minimum_drop * height:
                    columns[path[-1]].append(path[::-1])
                break
            path.append(parent)

    chains, branched = [], False
    for paths in columns.values():
        # Several terminal toes can share a paw. Stop at their first common low joint.
        shared = []
        for siblings in zip(*paths):
            if len(set(siblings)) != 1:
                break
            shared.append(siblings[0])
        for count, index in enumerate(shared, 1):
            if count >= 2 and heads[index][1] <= floor_band:
                chains.append(shared[:count])
                break
        else:
            branched = True
    return chains, branched


def _tokens(name):
    separated = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', name)
    return set(re.findall(r'[a-z]+', separated.lower()))


def _axles(heads, chains, pairing, height):
    attachments = np.array([heads[chain[0]] for chain in chains])[:, (0, 2)]
    paws = np.array([heads[chain[-1]] for chain in chains])[:, (0, 2)]
    centres = [attachments[list(pair)].mean(axis=0) for pair in pairing]
    across = [attachments[a] - attachments[b] for a, b in pairing]
    widths = [float(np.linalg.norm(vector)) for vector in across]
    axis = centres[1] - centres[0]
    length = float(np.linalg.norm(axis))
    if length < .26 * height or min(widths) < .13 * height or max(widths) > 1.65 * min(widths):
        return None
    axis /= length
    if any(abs(axis @ vector) > .28 * width for vector, width in zip(across, widths)):
        return None
    centre = (centres[0] + centres[1]) * .5
    lateral = np.array([axis[1], -axis[0]])
    for pair, width in zip(pairing, widths):
        a, b = pair
        for points in (attachments, paws):
            sides = (points[list(pair)] - centre) @ lateral
            if sides[0] * sides[1] >= 0 or abs(sides[0] - sides[1]) < .45 * width:
                return None
        if abs(heads[chains[a][0]][1] - heads[chains[b][0]][1]) > .16 * height:
            return None
    paw_centres = [paws[list(pair)].mean(axis=0) for pair in pairing]
    if (paw_centres[1] - paw_centres[0]) @ axis < .55 * length:
        return None
    return axis, centre, length, float(np.mean(widths))


def _oriented_axis(heads, parents, names, chains, pairing, footprint, height):
    axis, centre, length, width = footprint
    lateral = np.array([axis[1], -axis[0]])
    leg_nodes = {index for chain in chains for index in chain}
    leg_y = max(heads[chain[0]][1] for chain in chains)
    explicit, geometric, wide_branches = [], [], set()
    for group, pair in zip((-1, 1), pairing):
        for index in pair:
            tokens = set.union(*(names[joint] for joint in chains[index]))
            if tokens & {'front', 'fore', 'foreleg'}:
                explicit.append((group, 'named leg joints'))
            if tokens & {'hind', 'hindleg', 'rear', 'backleg'}:
                explicit.append((-group, 'named leg joints'))

    for index, point in heads.items():
        parent = parents[index]
        if index in leg_nodes or parent is None or parent in leg_nodes:
            continue
        offset = point[[0, 2]] - centre
        parent_offset = heads[parent][[0, 2]] - centre
        ahead = float(offset @ axis)
        side = float(offset @ lateral)
        parent_side = float(parent_offset @ lateral)
        toward = -1 if ahead < 0 else 1
        tokens = names[index]
        if (point[1] >= leg_y - .30 * height and abs(side) > .92 * width
                and abs(side) - abs(parent_side) > .20 * width and abs(parent_side) > .15 * width):
            wide_branches.add(-1 if side < 0 else 1)
        if abs(side) > .33 * width or abs(ahead) < .56 * length:
            continue
        if tokens & FACE:
            explicit.append((toward, 'named head joint'))
        if 'tail' in tokens:
            explicit.append((-toward, 'named tail joint'))
        if ('tail' not in (tokens | names[parent]) and point[1] >= leg_y + .05 * height
                and abs(ahead) >= .62 * length and abs(parent_side) < .33 * width
                and (offset - parent_offset) @ axis * toward > .08 * length
                and point[1] - heads[parent][1] > .045 * height
                and heads[parent][1] >= leg_y - .10 * height
                and abs(parent_offset @ axis) >= .34 * length):
            geometric.append((toward, 'rising central neck chain'))

    if len(wide_branches) == 2:
        return None, 'paired lateral branches'
    # A named head/tail or paired leg labels can distinguish a raised tail from a neck.
    votes = explicit or geometric
    if len({sign for sign, _ in votes}) != 1:
        return None, 'unresolved head direction'
    if len(votes) == 1 and votes[0][1] == 'named leg joints':
        return None, 'one leg label'
    return votes[0][0], ', '.join(sorted({cause for _, cause in votes}))


def _upper_surface_direction(surface_points, axis, centre, length, width):
    if surface_points is None:
        return None
    points = np.asarray(surface_points)
    if points.ndim != 2 or points.shape[1] != 3:
        raise ValueError('Use world-space XYZ positions for the optional surface evidence.')
    points = points[::max(1, (len(points) + 65535) // 65536)]
    if len(points) < 32 or not np.isfinite(points).all():
        return None
    low, high = np.quantile(points[:, 1], [.01, .99])
    if high - low <= 1e-6:
        return None
    upper = points[points[:, 1] >= low + .80 * (high - low)][:, (0, 2)] - centre
    lateral = np.array([axis[1], -axis[0]])
    central = upper[abs(upper @ lateral) <= .42 * width]
    if len(central) < 16:
        return None
    rear, front = np.quantile(central @ axis, [.20, .80])
    if front > .58 * length and rear > .18 * length:
        return 1
    if rear < -.58 * length and front < -.18 * length:
        return -1
    return None


def _lateral_branches(heads, parents, children, floor, height):
    """Find opposing lateral chains that meet at a common upper-body joint."""
    pairs = []
    for trunk, point in heads.items():
        if len(children[trunk]) < 2 or point[1] < floor + .05 * height:
            continue
        centre = point[[0, 2]]
        branches = []
        for branch in children[trunk]:
            pending, best = list(children[branch]), None
            while pending:
                joint = pending.pop()
                pending.extend(children[joint])
                tip = heads[joint]
                reach = float(np.linalg.norm(tip[[0, 2]] - centre))
                if (tip[1] >= max(floor + .10 * height, point[1] - .32 * height) and reach >= .48 * height
                        and (best is None or reach > best[0])):
                    best = reach, joint
            if best is not None:
                path = [best[1]]
                while path[-1] != branch:
                    path.append(parents[path[-1]])
                branches.append(path[::-1])
        for left, right in combinations(branches, 2):
            ends = [heads[path[-1]] for path in (left, right)]
            lateral = (ends[0] - ends[1])[[0, 2]]
            span = float(np.linalg.norm(lateral))
            if span < .96 * height or abs(ends[0][1] - ends[1][1]) > .22 * height:
                continue
            lateral /= span
            reach = np.array([(head[[0, 2]] - centre) @ lateral for head in ends]) * [1, -1]
            if min(reach) < .43 * height or max(reach) > 1.55 * min(reach):
                continue
            axis = np.array([-lateral[1], lateral[0]])
            swept = abs(float((ends[0][[0, 2]] - centre) @ axis))
            if swept > .56 * min(reach):
                continue
            separated = []
            for sign, path, extent in zip((1, -1), (left, right), reach):
                stations = (np.array([heads[index][[0, 2]] for index in path]) - centre) @ lateral * sign
                if (stations[0] < -.06 * height or stations[0] > .72 * extent
                        or (np.diff(stations) < -.09 * extent).any()):
                    break
                first = 0
                for offset, (joint, next_joint) in enumerate(zip(path, path[1:])):
                    if abs(stations[offset]) > .13 * height:
                        break
                    # A central fork can lead to both an actual wing and a neck or trunk branch.
                    siblings = [index for index in children[joint] if index != next_joint]
                    if any(abs((heads[index][[0, 2]] - centre) @ lateral) < .15 * height for index in siblings):
                        first = offset + 1
                if len(path) - first < 2 or stations[first] > .72 * extent:
                    break
                separated.append(path[first:])
            else:
                pairs.append((float(min(reach)), trunk, tuple(separated), lateral, axis))
    return pairs


def _bird_orientation(heads, parents, named, trunk, lateral, axis, wing_nodes, height):
    centre = heads[trunk][[0, 2]]
    explicit, geometry, tail_ends = [], [], []
    for joint, point in heads.items():
        parent = parents[joint]
        if parent is None or joint == trunk or joint in wing_nodes or parent in wing_nodes:
            continue
        offset = point[[0, 2]] - centre
        ahead = float(offset @ axis)
        if abs(offset @ lateral) > .23 * height or abs(ahead) < .14 * height:
            continue
        sign = 1 if ahead > 0 else -1
        rise = float(point[1] - heads[trunk][1])
        progression = float((point - heads[parent])[[0, 2]] @ axis) * sign
        if named[joint] & BIRD_FACE and rise > -.12 * height:
            explicit.append((sign, 'named head or beak'))
        if 'tail' in named[joint]:
            explicit.append((-sign, 'named tail'))
        if rise >= .12 * height and progression >= .065 * height and abs(ahead) >= .21 * height:
            if (heads[parent][1] >= heads[trunk][1] - .05 * height
                    and point[1] >= heads[parent][1] - .07 * height
                    and 'tail' not in (named[joint] | named[parent])):
                geometry.append((sign, 'raised forward neck and head'))
        if ('tail' in named[joint] or (abs(offset @ lateral) < .13 * height and -.25 * height < rise < .14 * height
                                      and abs(ahead) >= .26 * height and progression >= .07 * height)):
            tail_ends.append(sign)
    votes = explicit or geometry
    directions = {sign for sign, _ in votes}
    if len(directions) != 1:
        return None, '', False, False
    direction = directions.pop()
    return (direction, ', '.join(sorted({label for _, label in votes})), -direction in tail_ends,
            any(sign == direction for sign, _ in geometry))


def _perched_bird(heads, children, trunk, wings, feet, axis, lateral, height):
    """Resolve an upright bird from a hooked beak, two forward feet and two drooping wing tips."""
    chest = heads[trunk]
    full_wings = []
    for wing in wings:
        chain = list(wing)
        station = (heads[chain[-1]] - chest)[[0, 2]] @ lateral
        while len(children[chain[-1]]) == 1:
            child, = children[chain[-1]]
            pos = heads[child]
            reach = (pos - chest)[[0, 2]] @ lateral
            if reach * np.sign(station) < .85 * abs(station) or pos[1] >= heads[chain[-1]][1]:
                break
            chain.append(child)
        if len(chain) == len(wing) or chest[1] - heads[chain[-1]][1] < .29 * height:
            return None
        full_wings.append(chain)

    # The face must be a separate midline branch above the wing attachment.
    signs = set()
    for joint in children[trunk]:
        if joint in {wing[0] for wing in wings}:
            continue
        previous = chest
        while len(children[joint]) == 1:
            crown = heads[joint]
            joint, = children[joint]
            tip = heads[joint]
            extent = (tip - chest)[[0, 2]]
            bill = (tip - crown)[[0, 2]]
            ahead = extent @ axis
            if (not children[joint] and crown[1] - chest[1] > .16 * height
                    and crown[1] > previous[1] and .025 * height < crown[1] - tip[1] < .20 * height
                    and abs(ahead) > .12 * height and abs(extent @ lateral) < .10 * height
                    and bill @ axis * np.sign(ahead) > .055 * height):
                signs.add(int(np.sign(ahead)))
            previous = crown
    if len(signs) != 1:
        return None
    direction, = signs
    for leg in feet:
        ankle = leg[-1]
        toe = ankle
        while len(children[toe]) == 1:
            toe, = children[toe]
        reach = heads[toe] - heads[ankle]
        if (reach[[0, 2]] @ axis * direction < .08 * height or abs(reach[1]) > .10 * height
                or abs(reach[[0, 2]] @ lateral) > .09 * height):
            return None
    return direction, tuple(full_wings)


def _detect_bird(heads, parents, children, names, floor, height, evidence, surface_points):
    pairs = _lateral_branches(heads, parents, children, floor, height)
    if not pairs:
        return None
    named = {index: _tokens(name) for index, name in names.items()}
    feet, branched = _support_chains(heads, parents, children, floor, height,
                                    minimum_drop=.09, attachment_height=.20)
    if branched or len(feet) > 2:
        return None
    candidates = []
    for score, trunk, wings, lateral, axis in pairs:
        named_wings = all(any(named[index] & WING for index in path) for path in wings)
        if not named_wings and any(named[index] & HUMANOID_HAND for path in wings for index in path):
            continue
        wing_nodes = {index for path in wings for index in path}
        direction, orientation, tail, raised_head = _bird_orientation(
            heads, parents, named, trunk, lateral, axis, wing_nodes, height)
        centre = heads[trunk][[0, 2]]
        feet_off_axis = [path for path in feet if abs((heads[path[-1]][[0, 2]] - centre) @ lateral) > .035 * height]
        support_profile = ''
        if len(feet_off_axis) == 2:
            sides = [(heads[path[-1]][[0, 2]] - centre) @ lateral for path in feet_off_axis]
            lengths = [heads[path[0]][1] - heads[path[-1]][1] for path in feet_off_axis]
            paired = (sides[0] * sides[1] < 0 and .07 * height < abs(sides[0] - sides[1]) < .71 * height
                      and min(lengths) >= .60 * max(lengths)
                      and min(heads[path[-1]][1] for path in wings) >= floor + .34 * height)
            if paired and max(lengths) <= (.52 if named_wings and tail else .42) * height:
                support_profile = 'short bilateral supports'
                perched = _perched_bird(heads, children, trunk, wings, feet_off_axis, axis, lateral, height)
                if perched and direction in (None, perched[0]):
                    perched_direction, full_wings = perched
                    labelled_body = any(tokens & (BIRD_FACE | {'tail'}) for joint, tokens in named.items()
                                        if joint not in wing_nodes)
                    named_hand = any(named[joint] & HUMANOID_HAND for path in full_wings for joint in path)
                    if not named_hand and (direction is not None or not labelled_body):
                        direction, wings = perched_direction, full_wings
                        orientation = 'descending beak and two forward feet'
            if paired and not support_profile and direction is not None and tail and raised_head:
                pelvis = np.mean([heads[path[0]][[0, 2]] for path in feet_off_axis], axis=0)
                # Long-legged birds still carry a horizontally separated chest, neck and tail.
                if (centre - pelvis) @ axis * direction >= .28 * height and score >= .70 * height:
                    support_profile = 'bilateral supports below an elongated bird body'
        elif not feet_off_axis and tail and raised_head:
            support_profile = 'distinct raised head and tail'
        if not support_profile:
            continue
        candidates.append((score, trunk, wings, axis, direction, orientation, centre, feet_off_axis, support_profile))
    if not candidates:
        return None
    evidence = {**evidence, 'candidate_family': 'bird'}
    candidates.sort(key=lambda item: item[0], reverse=True)
    score, trunk, wings, axis, direction, orientation, centre, feet, support_profile = candidates[0]
    if direction is None or len(candidates) > 1 and candidates[1][0] >= .92 * score:
        return _report('ambiguous', 'Paired wings were found, but their forward direction or attachment is uncertain.',
                       evidence, wings={})
    surface_direction = _upper_surface_direction(surface_points, axis, centre, .48 * height, .54 * height)
    if surface_direction is not None:
        if surface_direction != direction:
            evidence['surface_orientation'] = 'conflicting'
            return _report('ambiguous', 'The upper surface and bird skeleton suggest opposite head directions.',
                           evidence, wings={})
        evidence['surface_orientation'] = 'consistent'
    axis = axis * direction
    lateral = np.array([axis[1], -axis[0]])

    def sides(paths):
        return {'left' if (heads[path[-1]][[0, 2]] - centre) @ lateral > 0 else 'right': path for path in paths}

    evidence.update(orientation=orientation, trunk=trunk, wing_span_over_height=round(
        float(np.linalg.norm(heads[wings[0][-1]] - heads[wings[1][-1]]) / height), 4),
        minimum_wing_joints=min(map(len, wings)), short_supports=support_profile == 'short bilateral supports',
        support_profile=support_profile)
    return _report('detected', 'Two lateral wing chains and a forward-facing bird body were recognized.', evidence,
                   family='bird', forward=[float(axis[0]), 0., float(axis[1])],
                   legs=sides(feet), wings=sides(wings))


def _descendants(roots, children):
    pending, found = list(roots), set()
    while pending:
        joint = pending.pop()
        found.add(joint)
        pending.extend(children[joint])
    return found


def _rear_tail(heads, parents, children, rear, axis, centre, length, width):
    left, right = (path[0] for path in rear)
    pelvis = parents[left]
    if pelvis is None or parents[right] != pelvis:
        return []
    lateral = np.array([axis[1], -axis[0]])
    found = []
    for joint in children[pelvis]:
        if joint in (left, right):
            continue
        path = [joint]
        while len(children[path[-1]]) == 1:
            path.extend(children[path[-1]])
        if len(path) < 3 or children[path[-1]]:
            continue
        offsets = np.array([heads[index][[0, 2]] - centre for index in path])
        rearward = offsets @ -axis
        if (abs(offsets[0] @ lateral) < .40 * width and rearward[0] > .16 * length
                and rearward[1] > rearward[0] + .06 * length
                and max(rearward) > .80 * length):
            found.append(path)
    return found[0] if len(found) == 1 else []


def _duplicate_wings(keep, other, heads, children, height):
    # A bat-like finger fan starts at the wrist. Only coincide-at-the-shoulder
    # predictions with a second matching elbow AND wrist may be merged.
    if len(other) != len(keep) or len(keep) < 4:
        return False
    gap = [np.linalg.norm(heads[a] - heads[b]) / height for a, b in zip(keep, other)]
    if max(gap[:-1]) > .045 or gap[-1] > .18:
        return False
    extras = _descendants([other[0]], children) - set(other)
    return all(np.linalg.norm(heads[j] - heads[other[-2]]) < .15 * height for j in extras)


def _dragon_wings(pairs, heads, children, named, lateral, centre, width, floor, height):
    def wing_path(path):
        if len(path) < 3:
            return False
        tokens = set.union(*(named[j] for j in _descendants([path[0]], children)))
        if tokens & HUMANOID_HAND:
            return False
        tip = heads[path[-1]]
        rises = max(heads[j][1] for j in path) - heads[path[0]][1] > .10 * height
        return (tip[1] > floor + .44 * height and (rises or bool(tokens & WING))
                and abs((tip[[0, 2]] - centre) @ lateral) > 1.1 * width)

    eligible = [(trunk, wings) for _, trunk, wings, wing_axis, _ in pairs
                if abs(wing_axis @ lateral) > .93 and all(wing_path(p) for p in wings)]
    trunks = {trunk for trunk, _ in eligible}
    if len(trunks) != 1:
        return None
    candidates = {path[0]: path for _, wings in eligible for path in wings}
    wings, duplicates = {}, []
    for side, sign in (('left', 1), ('right', -1)):
        paths = [p for p in candidates.values() if (heads[p[-1]][[0, 2]] - centre) @ lateral * sign > 0]
        paths.sort(key=lambda p: len(_descendants([p[0]], children)), reverse=True)
        if not paths or not all(_duplicate_wings(paths[0], p, heads, children, height) for p in paths[1:]):
            return None
        wings[side] = paths[0]
        duplicates.extend(p[0] for p in paths[1:])
    return trunks.pop(), wings, duplicates


def _detect_dragon(heads, parents, children, names, chains, floor, height, evidence):
    if len(chains) not in (4, 5):
        return None
    pairs = _lateral_branches(heads, parents, children, floor, height)
    if not pairs:
        return None
    named = {j: _tokens(n) for j, n in names.items()}
    layouts = []
    for four in combinations(chains, 4):
        for pairing in AXLE_PAIRINGS:
            footprint = _axles(heads, four, pairing, height)
            if footprint is None:
                continue
            axis, centre, length, width = footprint
            for direction, (rear, front) in ((1, pairing), (-1, pairing[::-1])):
                forward = direction * axis
                tail = _rear_tail(heads, parents, children, [four[i] for i in rear],
                                  forward, centre, length, width)
                if not tail or any(x not in four and x[0] != tail[0] for x in chains):
                    continue
                lateral = np.array([forward[1], -forward[0]])
                fitted = _dragon_wings(pairs, heads, children, named, lateral, centre, width, floor, height)
                if fitted is None:
                    continue
                trunk, wings, duplicates = fitted
                wing_roots = [p[0] for p in wings.values()] + duplicates
                blocked = _descendants(wing_roots, children) | set(tail)
                # Direction must agree with independent evidence from the
                # neck/head or the named legs, even when the tail curls back.
                remaining = {j: point for j, point in heads.items() if j not in blocked}
                sign, why = _oriented_axis(remaining, parents, named, four, pairing, footprint, height)
                if sign != direction:
                    continue
                legs = {}
                for end, axle in (('front', front), ('hind', rear)):
                    for i in axle:
                        side = 'left' if (heads[four[i][0]][[0, 2]] - centre) @ lateral > 0 else 'right'
                        legs[f'{end}_{side}'] = four[i]
                layouts.append((wings, legs, tail, forward, why, trunk, duplicates))
    if len(layouts) != 1:
        return None
    wings, legs, tail, forward, why, trunk, duplicates = layouts[0]
    details = dict(evidence, candidate_family='dragon', support_chains=4, trunk=trunk, orientation=why)
    if duplicates:
        details['overlapping_wing_roots'] = duplicates
        return _report('ambiguous', 'The predicted skeleton has overlapping chains on one wing.', details)
    result = _report('detected', 'Four legs, two independent wings and an articulated tail were recognized.',
                     details, family='dragon', wings=wings, legs=legs,
                     forward=[float(forward[0]), 0., float(forward[1])])
    return dict(result, tail=tail)


def _human_bust(heads, parents, children, floor, height):
    """Look for two opposed articulated arms and a central rising head on the same chest."""
    candidates = []
    for joint, origin in heads.items():
        if len(children[joint]) < 3 or origin[1] < floor + .55 * height:
            continue
        branches = []
        for start in children[joint]:
            path = [start]
            while len(children[path[-1]]) == 1:
                path.append(children[path[-1]][0])
            branches.append(path)
        for a, b in combinations(branches, 2):
            # A low, short clavicle helper can precede the actual shoulder.
            arms = []
            for path in (a, b):
                path = path[1:] if len(path) >= 4 and heads[path[1]][1] > heads[path[0]][1] + .08 * height else path
                if len(path) < 3:
                    break
                shoulder, end = heads[path[0]], heads[path[-1]]
                reach = end[[0, 2]] - origin[[0, 2]]
                if (end[1] < floor + .36 * height or end[1] > shoulder[1] + .045 * height
                        or np.linalg.norm(reach) < .145 * height):
                    break
                arms.append((path, reach))
            if len(arms) != 2:
                continue
            (left, u), (right, v) = arms
            if u @ v >= -.80 * np.linalg.norm(u) * np.linalg.norm(v):
                continue
            shoulder_y = max(heads[left[0]][1], heads[right[0]][1])
            for neck in branches:
                if neck is a or neck is b:
                    continue
                head = next((i for i in neck if heads[i][1] >= shoulder_y + .055 * height
                             and heads[i][1] >= origin[1] + .12 * height), None)
                if head is None or np.linalg.norm(heads[head][[0, 2]] - origin[[0, 2]]) > .14 * height:
                    continue
                torso = [joint]
                while (p := parents[torso[0]]) is not None:
                    delta = heads[torso[0]] - heads[p]
                    if delta[1] < .035 * height or delta[1] < .72 * np.linalg.norm(delta[[0, 2]]):
                        break
                    torso.insert(0, p)
                # The equine chest can itself carry both forelegs. Never rotate that attachment as a waist.
                if len(torso) > 1 and len(children[torso[0]]) > 1:
                    torso.pop(0)
                torso.extend(neck[:neck.index(head)])
                candidates.append((joint, torso, head, (left, right), (u - v) / np.linalg.norm(u - v)))
    return candidates[0] if len(candidates) == 1 else None


def _detect_centaur(heads, parents, children, chains, floor, height, evidence):
    if len(chains) != 4:
        return None
    bust = _human_bust(heads, parents, children, floor, height)
    if bust is None:
        return None
    chest, torso, head, arms, across = bust
    for pairing in AXLE_PAIRINGS:
        footprint = _axles(heads, chains, pairing, height)
        if footprint is None:
            continue
        axis, centre, length, width = footprint
        distance = (heads[chest][[0, 2]] - centre) @ axis
        if abs(distance) < .29 * length or abs(across @ axis) > .35:
            continue
        forward = axis if distance > 0 else -axis
        lateral = np.array([forward[1], -forward[0]])
        def side(i):
            return 'left' if (heads[i][[0, 2]] - centre) @ lateral > 0 else 'right'
        fronts, hinds = pairing[::-1] if distance > 0 else pairing
        legs = {f'{end}_{side(chains[i][0])}': chains[i] for end, axle in (('front', fronts), ('hind', hinds)) for i in axle}
        for key, path in legs.items():
            # Continue through a single lower pastern to the hoof; toes that fan out remain a unit.
            path = list(path)
            while len(children[path[-1]]) == 1:
                end = children[path[-1]][0]
                if heads[end][1] > heads[path[-1]][1] + .015 * height:
                    break
                path.append(end)
            legs[key] = path
        arm_chains = {side(path[0]): path for path in arms}
        if len(legs) != 4 or len(arm_chains) != 2:
            continue
        # A tail is optional; follow a medial rear-going branch off the equine spine.
        excluded = set()
        for chain in [*chains, *arms, torso, [head]]:
            j = chain[0]
            while j is not None:
                excluded.add(j)
                j = parents[j]
            excluded.update(_descendants([chain[0]], children))
        tails = []
        for joint in heads:
            if joint in excluded or parents[joint] not in excluded:
                continue
            path = [joint]
            while len(children[path[-1]]) == 1:
                path.append(children[path[-1]][0])
            p = heads[path[-1]][[0, 2]] - centre
            if (len(path) >= 2 and p @ forward < -.65 * length and abs(p @ lateral) < .55 * width):
                tails.append(path)
        result = _report('detected', 'Four hoof chains and a separate upright torso, head and two arms were recognized.',
                         dict(evidence, candidate_family='centaur', orientation='upright torso over the forelegs'),
                         family='centaur', legs=legs, forward=[float(forward[0]), 0., float(forward[1])])
        return dict(result, torso=torso, arms=arm_chains, head=head, tail=tails[0] if len(tails) == 1 else [])
    return None


def _surface_positions(source):
    from glb_data import read, accessor
    document, binary = read(source)
    _, _, world, _, _ = gltf_rig(document)
    instances = [(world[i], primitive['attributes']['POSITION'])
                 for i, node in enumerate(document['nodes']) if 'mesh' in node
                 for primitive in document['meshes'][node['mesh']]['primitives']]
    count = sum(document['accessors'][idx]['count'] for _, idx in instances)
    stride = max(1, (count + 99999) // 100000)
    parts = []
    for transform, idx in instances:
        positions = accessor(document, binary, idx)[::stride]
        parts.append(positions @ transform[:3, :3].T + transform[:3, 3])
    return np.unique(np.concatenate(parts), axis=0) if parts else np.empty((0, 3))


def _hoof_patches(points, floor, height):
    from scipy.ndimage import binary_dilation, label
    samples = points[points[:, 1] < floor + .055 * height][:, (0, 2)]
    if len(samples) < 24:
        return []
    cells = np.floor((samples - samples.min(0)) / (.012 * height)).astype(int) + 1
    size = cells.max(0) + 2
    if max(size) > 1024:
        return []
    grid = np.zeros(size, dtype=bool)
    grid[tuple(cells.T)] = True
    structure = np.ones((3, 3), dtype=bool)
    regions, _ = label(binary_dilation(grid, structure), structure)
    ids = regions[tuple(cells.T)]
    patches = [samples[ids == i] for i in np.unique(ids)]
    substantial = [p for p in patches if len(p) >= max(6, .03 * len(samples))]
    if len(substantial) != 4 or any(np.linalg.norm(np.ptp(p, axis=0)) >= .18 * height for p in substantial):
        return []
    return [np.median(p, axis=0) for p in substantial]


def _fit_forelegs(points, heads, rear, chest):
    if len(points) < 64 or not np.isfinite(points).all():
        return None
    floor = points[:, 1].min()
    height = np.ptp(points[:, 1])
    if height < 1.e-6:
        return None
    back = np.array([heads[leg[-1]][[0, 2]] for leg in rear])
    transverse = back[0] - back[1]
    if np.linalg.norm(transverse) < .11 * height:
        return None
    transverse /= np.linalg.norm(transverse)
    forward = np.array([-transverse[1], transverse[0]])
    ahead = (heads[chest][[0, 2]] - back.mean(0)) @ forward
    if abs(ahead) < .27 * height:
        return None
    if ahead < 0:
        forward *= -1
    patches = _hoof_patches(points, floor, height)
    if len(patches) != 4:
        return None
    ordered = sorted(patches, key=lambda p: (p - back.mean(0)) @ forward)
    errors = np.linalg.norm(np.asarray(ordered[:2])[:, None] - back[None, :], axis=2)
    if min(max(errors[0, 0], errors[1, 1]), max(errors[0, 1], errors[1, 0])) > .085 * height:
        return None
    left, right = ordered[2:]
    gap = left - right
    if (abs(gap @ forward) > .075 * height or abs(gap @ transverse) < .12 * height
            or np.linalg.norm((left + right) / 2 - heads[chest][[0, 2]]) > .13 * height):
        return None
    # Trace each column upward through separate cross-sections. A skirt, dropped hand or tail
    # may reach the floor without supplying two narrow load-bearing columns at shin height.
    legs = {}
    lateral = np.array([forward[1], -forward[0]])
    for hoof in (left, right):
        sign = (hoof - back.mean(0)) @ lateral
        levels = []
        anchor = hoof
        for band in (.035, .13, .285, .445):
            slab = points[abs(points[:, 1] - (floor + height * band)) < .027 * height]
            nearby = slab[np.linalg.norm(slab[:, (0, 2)] - anchor, axis=1) < .115 * height]
            nearby = nearby[((nearby[:, (0, 2)] - back.mean(0)) @ lateral) * np.sign(sign) > .018 * height]
            if len(nearby) < 6:
                return None
            if band <= .285 and np.max(np.ptp(nearby[:, (0, 2)], axis=0)) > .18 * height:
                return None
            anchor = np.median(nearby[:, (0, 2)], axis=0)
            levels.append([float(anchor[0]), float(floor + height * band), float(anchor[1])])
        toe = hoof + forward * .027 * height
        legs['left' if sign > 0 else 'right'] = levels[::-1] + [[float(toe[0]), float(floor + height * .008), float(toe[1])]]
    return legs if len(legs) == 2 else None


def complete_predicted_centaur(bones, source):
    """Fit absent forelegs only on a fresh two-support prediction with four corroborating mesh contacts."""
    indices = {bone['name']: i for i, bone in enumerate(bones)}
    heads = {i: np.asarray(b['head']) for i, b in enumerate(bones)}
    parents = {i: indices.get(b['parent']) for i, b in enumerate(bones)}
    children = defaultdict(list)
    for i, p in parents.items():
        children[p].append(i)
    floor = min(p[1] for p in heads.values())
    height = max(p[1] for p in heads.values()) - floor
    rear, branched = _support_chains(heads, parents, children, floor, height)
    if branched or len(rear) != 2 or height <= 1.e-6:
        return bones
    bust = _human_bust(heads, parents, children, floor, height)
    if bust is None:
        return bones
    chest, _, head, _, _ = bust
    rear_midpoint = np.mean([heads[path[-1]][[0, 2]] for path in rear], axis=0)
    if np.linalg.norm(heads[chest][[0, 2]] - rear_midpoint) < .27 * height:
        return bones
    try:
        forelegs = _fit_forelegs(_surface_positions(source), heads, rear, chest)
    except ValueError:
        return bones
    if forelegs is None:
        return bones
    # Use the nearest shared equine-spine ancestor below the human torso.
    target = np.mean([p[0] for p in forelegs.values()], axis=0)
    ancestors = []
    j = parents[chest]
    while j is not None:
        ancestors.append(j)
        j = parents[j]
    if not ancestors:
        return bones
    parent = min(ancestors, key=lambda i: np.linalg.norm(heads[i] - target))
    # UniMate accepts 71 joints. Merge only sub-cranial terminal helpers clustered
    # around the same parent before the first skin solve. Keep fingers, jaw branches and neck.
    # Limit pruning to a small near-capacity draft. Large or facially detailed rigs keep their joints.
    from unimate_rig import MAX_JOINTS
    excess = len(bones) + 8 - MAX_JOINTS
    if not 0 < excess <= 4:
        excess = 0
    cranial = _descendants([head], children) - {head}
    leaves = [i for i in cranial if not children[i] and len(children[parents[i]]) >= 3
              and np.linalg.norm(heads[i] - heads[parents[i]]) < .11 * height]
    leaves.sort(key=lambda i: np.linalg.norm(heads[i] - heads[parents[i]]))
    removed = set(leaves[:excess])
    fitted = [b for i, b in enumerate(bones) if i not in removed]
    for side, joints in forelegs.items():
        previous = bones[parent]['name']
        for role, start, end in zip(('upper', 'knee', 'pastern', 'hoof'), joints, joints[1:]):
            name = 'fore_' + side + '_' + role
            if name in indices:
                return bones
            fitted.append(dict(name=name, parent=previous, head=start, tail=end))
            previous = name
    return fitted if detect_creature_draft(fitted)['family'] == 'centaur' else bones




def _detect(heads, parents, names, surface_points=None):
    evidence = dict(joints=len(heads))
    if len(heads) < 7:
        return _report('unsupported', 'The skeleton has too few joints for automatic creature recognition.', evidence)
    floor, top = min(p[1] for p in heads.values()), max(p[1] for p in heads.values())
    height = top - floor
    if not np.isfinite(height) or height <= 1e-6:
        return _report('unsupported', 'The rest skeleton has no usable vertical extent.', evidence)
    children = defaultdict(list)
    for joint, parent in parents.items():
        children[parent].append(joint)
    chains, branched = _support_chains(heads, parents, children, floor, height)
    evidence['support_chains'] = len(chains)
    if not branched:
        centaur = _detect_centaur(heads, parents, children, chains, floor, height, evidence)
        if centaur is not None:
            return centaur
        dragon = _detect_dragon(heads, parents, children, names, chains, floor, height, evidence)
        if dragon is not None:
            return dragon
    if branched or len(chains) > 4:
        return _report('ambiguous', 'The ground-level joint branches do not identify four individual paws.', evidence)
    if len(chains) != 4:
        bird = _detect_bird(heads, parents, children, names, floor, height, evidence, surface_points)
        if bird is not None:
            return bird
        return _report('unsupported', 'The rest skeleton does not have four distinct articulated support chains.', evidence)

    evidence.update(minimum_chain_joints=min(map(len, chains)), candidate_family='quadruped')
    lifts = [heads[chain[0]][1] - heads[chain[-1]][1] for chain in chains]
    if min(lifts) < .64 * max(lifts):
        return _report('ambiguous', 'The four chains have inconsistent standing heights.', evidence)
    named = {index: _tokens(name) for index, name in names.items()}
    matches, alternatives = [], []
    for pairing in AXLE_PAIRINGS:
        if (footprint := _axles(heads, chains, pairing, height)) is None:
            continue
        axis, centre, length, width = footprint
        direction, marker = _oriented_axis(heads, parents, named, chains, pairing, footprint, height)
        if direction is None:
            alternatives.append(marker)
        else:
            matches.append((pairing, axis, centre, direction, marker, length, width))
    if len(matches) != 1:
        evidence['direction_checks'] = alternatives
        if not matches and not alternatives:
            reason = 'The four supports do not form two clear bilateral pairs.'
        elif not matches and 'paired lateral branches' in alternatives:
            reason = 'Additional paired lateral branches make this family ambiguous.'
        else:
            reason = 'The front of the skeleton could not be distinguished from its rear.'
        return _report('ambiguous', reason, evidence)

    pairing, axis, centre, direction, marker, length, width = matches[0]
    surface_direction = _upper_surface_direction(surface_points, axis, centre, length, width)
    if surface_direction is not None:
        if surface_direction != direction:
            evidence['surface_orientation'] = 'conflicting'
            return _report('ambiguous', 'The upper surface and skeleton suggest opposite head directions.', evidence)
        evidence['surface_orientation'] = 'consistent'
    axis = axis * direction
    lateral = np.array([axis[1], -axis[0]])
    front, hind = (pairing[1], pairing[0]) if direction > 0 else pairing
    legs = {}
    for end, pair in (('front', front), ('hind', hind)):
        for index in pair:
            offset = heads[chains[index][0]][[0, 2]] - centre
            side = 'left' if offset @ lateral > 0 else 'right'
            legs[f'{end}_{side}'] = chains[index]
    evidence.update(orientation=marker, support_length_to_width=round(length / width, 4),
                    support_plane_span_over_height=round(float(np.ptp([heads[chain[-1]][1]
                                                                      for chain in chains]) / height), 4))
    return _report('detected', 'Four standing leg chains form two bilateral pairs.', evidence,
                   forward=[float(axis[0]), 0., float(axis[1])], legs=legs)


def detect_creature_draft(bones, *, coordinate_system='gltf'):
    """Classify draft bones, using list indices as joint IDs in the report.

    Studio draft JSON uses glTF Y-up. The optional Blender frame accepts Z-up
    world coordinates and returns the resulting direction in that frame.
    """
    if coordinate_system not in ('gltf', 'blender'):
        raise ValueError('Use the glTF or Blender world coordinate system.')
    validated = validate_creature_bones(bones)
    indices = {bone['name']: index for index, bone in enumerate(bones)}
    parents = {indices[bone['name']]: indices.get(bone['parent']) for bone in validated}
    names = {index: name for name, index in indices.items()}
    heads = {indices[bone['name']]: np.array(bone['head']) for bone in validated}
    if coordinate_system == 'blender':
        heads = {index: point[[0, 2, 1]] * (1, 1, -1) for index, point in heads.items()}
    report = _detect(heads, parents, names)
    if coordinate_system == 'blender':
        report['up'] = [0., 0., 1.]
        if report['forward'] is not None:
            x, y, z = report['forward']
            report['forward'] = [x, -z, y]
    return report


def normalize_predicted_wings(bones):
    """Collapse duplicate predictions only on an otherwise complete six-limb draft."""
    diagnosis = detect_creature_draft(bones)
    repeated = diagnosis['evidence'].get('overlapping_wing_roots')
    if not repeated:
        return bones, diagnosis
    children = defaultdict(list)
    for bone in bones:
        children[bone['parent']].append(bone['name'])
    omitted = _descendants([bones[index]['name'] for index in repeated], children)
    fitted = [b for b in bones if b['name'] not in omitted]
    checked = detect_creature_draft(fitted)
    if checked['family'] != 'dragon':
        return bones, diagnosis
    checked['evidence']['duplicate_wing_bones_removed'] = len(omitted)
    return fitted, checked


def detect_creature_glb(document, *, surface_points=None):
    """Classify glTF world-space joints, returning their node indices.

    Optional world-space rest surface positions can rule out a reliable
    skeleton direction when they strongly suggest the opposite orientation.
    """
    skins = document.get('skins', [])
    joints = skins[0].get('joints', []) if len(skins) == 1 else []
    nodes = document.get('nodes', [])
    if (not 2 <= len(joints) <= MAX_CREATURE_BONES
            or any(type(index) is not int or not 0 <= index < len(nodes) for index in joints)
            or len(set(joints)) != len(joints)):
        return _report('unsupported', 'Use a single skin with distinct joint nodes.', {})
    scene_parents, _, world, _, _ = gltf_rig(document)
    joint_set = set(joints)
    parents = {}
    for index in joints:
        parent = scene_parents.get(index)
        while parent is not None and parent not in joint_set:
            parent = scene_parents.get(parent)
        parents[index] = parent
    if sum(parent is None for parent in parents.values()) != 1:
        return _report('unsupported', 'The skin needs one connected joint tree.', {'joints': len(joints)})
    heads = {index: world[index][:3, 3] for index in joints}
    names = {index: str(nodes[index].get('name', '')) for index in joints}
    return _detect(heads, parents, names, surface_points)

"""Fit an alternating tripod gait to six independently articulated, grounded legs."""

import re

import numpy as np

from quadruped_walk import Gait, UP, plan_grounded_legs, solve_planted_gait


TRIPODS = (('front_left', 'middle_right', 'hind_left'),
           ('front_right', 'middle_left', 'hind_right'))
TRIPOD_GAIT = Gait('tripod walk', .59,
                   {role: offset for offset, roles in zip((0., .5), TRIPODS) for role in roles},
                   stride=.70, stride_limit=1.05, lift=.14, lift_limit=.22)


def _joint_words(name):
    split = re.sub(r'([a-z])([A-Z])', r'\1 \2', name)
    return set(re.findall(r'[a-z]+', split.lower()))


def _grounded_chains(rig):
    positions = np.array(list(rig.heads.values()))
    floor = positions[:, 1].min()
    height = positions[:, 1].max() - floor
    if height < 1e-5:
        raise ValueError('The insect needs an upright rig with legs above a shared ground plane.')
    chains = []
    for tip in rig.joints:
        children = rig.children[tip]
        if children:
            # A fork at ground level may carry short terminal claws.
            if (len(children) < 2 or rig.heads[tip][1] > floor + .16 * height or
                    any(rig.children[j] or np.linalg.norm(rig.heads[j] - rig.heads[tip]) > .24 * height
                        for j in children)):
                continue
        chain = [tip]
        while (parent := rig.parent[chain[-1]]) is not None and len(rig.children[parent]) == 1:
            chain.append(parent)
        chain.reverse()
        # Exporters can append an unweighted end marker beyond the physical foot.
        if not children:
            while chain and chain[-1] not in rig.weighted:
                chain.pop()
        if len(chain) < 3 or not rig.weighted.intersection(chain[-2:]):
            continue
        foot = chain[-1]
        if rig.heads[foot][1] > floor + .16 * height:
            continue
        tags = set.union(*(_joint_words(rig.names[j]) for j in chain))
        if tags & {'wing', 'elytron', 'antenna', 'antennae', 'feeler', 'tail', 'arm', 'finger'}:
            continue
        reach = rig.heads[foot] - rig.heads[chain[0]]
        if reach[1] < -.25 * height and np.linalg.norm(reach[[0, 2]]) > .12 * height:
            chains.append(chain)
    if len(chains) != 6:
        raise ValueError('This walk needs exactly six separate, weighted leg chains with low foot joints.')
    return chains


def _facing(rig, chains, centre):
    body = set(rig.joints).difference(*(set(chain) for chain in chains))
    heads = [rig.heads[j] for j in body if _joint_words(rig.names[j]) & {'head', 'cephalon', 'caput'}]
    if heads:
        direction = np.mean(heads, axis=0) - centre
    else:
        # Two independent head appendages provide a facing cue on unnamed insects.
        # Wing tips and abdomen-only branches leave the orientation ambiguous.
        forks = []
        for joint in body:
            children = [j for j in rig.children[joint] if j in body]
            if len(children) != 2 or len(rig.children[joint]) != 2:
                continue
            ends = [rig.chain(j, lambda k: k in body) for j in children]
            if any(len(chain) < 2 for chain in ends):
                continue
            tips = np.array([rig.heads[chain[-1]] for chain in ends])
            radial = rig.heads[joint] - centre
            radial[1] = 0.
            if (np.linalg.norm(radial) > 1e-5 and np.all((tips - rig.heads[joint]) @ radial > 0.)
                    and np.linalg.norm(np.diff(tips[:, [0, 2]], axis=0)) > .2 * np.linalg.norm(radial)):
                forks.append(radial)
        if len(forks) != 1:
            raise ValueError('A distinct head or pair of forward feelers is needed to orient the six-legged walk.')
        direction = forks[0]
    direction[1] = 0.
    length = np.linalg.norm(direction)
    if length < 1e-5:
        raise ValueError('The head needs to sit ahead of the three leg pairs.')
    return direction / length


def hexapod_plan(rig, data, binary):
    chains = _grounded_chains(rig)
    hips = np.array([rig.heads[chain[0]] for chain in chains])
    centre = hips.mean(axis=0)
    heading = _facing(rig, chains, centre)
    side = np.cross(UP, heading)
    sides = (hips - centre) @ side
    if (sides < 0).sum() != 3 or (sides > 0).sum() != 3:
        raise ValueError('The legs must attach in three distinct pairs on opposite sides of the body.')
    stations = (hips - centre) @ heading
    ordered = [indices[np.argsort(stations[indices])[::-1]]
               for indices in (np.flatnonzero(sides > 0), np.flatnonzero(sides < 0))]
    left, right = ordered
    middle = .5 * (hips[left] + hips[right])
    forward = middle[0] - middle[2]
    forward[1] = 0.
    length = np.linalg.norm(forward)
    if length < 1e-5:
        raise ValueError('The front and hind leg pairs need separate attachment points.')
    forward /= length
    if (forward @ heading < .82 or np.max(np.abs((hips[left] - hips[right]) @ forward)) > .3 * length
            or np.any(-np.diff(middle @ forward) < .16 * length)):
        raise ValueError('The front, middle and hind leg pairs must be identifiable along the body.')
    lateral = np.cross(UP, forward)
    fitted = {}
    for sign, label, indices in ((1, 'left', left), (-1, 'right', right)):
        for station, i in zip(('front', 'middle', 'hind'), indices):
            foot = rig.heads[chains[i][-1]]
            if sign * ((foot - hips[i]) @ lateral) < .07 * length:
                raise ValueError('The six supporting feet must extend to either side of the body.')
            fitted[f'{station}_{label}'] = chains[i]
    return plan_grounded_legs(rig, data, binary, fitted, forward)


def solve_hexapod(rig, plan, times, options, continuous):
    rotations, translations, details = solve_planted_gait(rig, plan, times, options, continuous, (TRIPOD_GAIT,))
    report = details['contact_report']
    report.update(gait='alternating_tripod', tripod_groups=[list(group) for group in TRIPODS],
                  stance_fraction=TRIPOD_GAIT.stance,
                  max_contact_slip_m=max(foot['max_patch_slip_m'] for foot in report['paws'].values()))
    return rotations, translations, {}, details

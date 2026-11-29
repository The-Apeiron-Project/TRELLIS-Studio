"""Bell-first swimming on an upright jellyfish with articulated, skinned trailing arms."""

import numpy as np
from scipy.spatial.transform import Rotation


UP = np.array([0., 1., 0.])


def _radial(rig, joint):
    offset = (rig.heads[joint] - rig.heads[rig.root]).copy()
    offset[1] = 0.
    return offset


def jellyfish_plan(rig, topology):
    supports = {rig.root, *topology['rim'], *(j for chain in topology['upper'] for j in chain)}
    if not supports & rig.weighted:
        raise ValueError('The bell needs skin weights on the hub, dome or rim.')
    trailing = [chain for chain in topology['lower'] if rig.weighted.intersection(chain[1:])]
    if len(trailing) < 2:
        raise ValueError('At least two trailing arms need skin weights beyond their attachments.')
    # Some rigs place the first joint at the centre and fan out at the second joint.
    radial_joints = topology['rim'] or [max(chain[:2], key=lambda j: np.linalg.norm(_radial(rig, j)))
                                         for chain in trailing]
    rays = np.array([_radial(rig, j) for j in radial_joints])
    rays = rays[np.linalg.norm(rays, axis=1) > rig.size[1] * .01]
    if len(rays) < 2:
        raise ValueError('The bell needs distinct radial supports around its hub.')
    angles = np.sort(np.arctan2(rays[:, 2], rays[:, 0]))
    if np.diff(np.r_[angles, angles[0] + 2 * np.pi]).max() > np.deg2rad(200):
        raise ValueError('The bell supports must extend on opposite sides of the hub.')
    crown_height = max((rig.heads[j][1] - rig.heads[rig.root][1]
                        for chain in topology['upper'] for j in chain), default=0.)
    width = max(2 * np.median(np.linalg.norm(rays, axis=1)), crown_height)
    return dict(**topology, trailing=trailing, bell_width_m=float(width))


def _ease(value):
    u = np.clip(value, 0., 1.)
    return u**3 * (10. - 15.*u + 6.*u*u)


def _contraction(phase):
    # Compression is followed by a longer refill and a short open interval.
    p = np.remainder(phase, 1.)
    return np.where(p < .32, _ease(p/.32), 1. - _ease((p - .32)/.59))


def solve_jellyfish(rig, plan, times, options, continuous, *, bell_tracks):
    time = np.asarray(times, dtype=float)
    progress = time / time[-1]
    cycles, amplitude = options['cycles'], options['amplitude']
    phase = progress * cycles
    beat = _contraction(phase)
    turning = options['motion'] == 'jellyfish_turn'
    hub = plan['hub']
    width = plan['bell_width_m']
    # The bell points up in the reference pose. Select a horizontal direction
    # in the rig's own frame so a rotated import swims with its model.
    side = rig.rest[hub][:, 0].copy()
    if abs(side[1]) > .93:
        side = rig.rest[hub][:, 2].copy()
    side[1] = 0.
    side /= np.linalg.norm(side)
    axis = np.cross(UP, side)
    angle = np.deg2rad(50.) * np.sqrt(amplitude) if turning else 0.
    turn = _ease((progress - .08)/.70) if turning else np.zeros_like(time)
    tilt = angle * turn
    if turning:
        velocity = (.28 + 1.65 * _contraction(phase - .08)) * (1. - _ease((progress-.88)/.12))
        velocity *= width * cycles * (.65 + .35*amplitude) / time[-1]
        tangent = np.cos(tilt)[:, None]*UP + np.sin(tilt)[:, None]*side
        velocity = velocity[:, None] * tangent
        steps = (velocity[1:] + velocity[:-1]) * (.5 * np.diff(time)[:, None])
        displacement = np.vstack([np.zeros(3), np.cumsum(steps, axis=0)])
    else:
        displacement = (.11 * width * amplitude * _contraction(phase - .11))[:, None] * UP
        displacement -= displacement[0].copy()
    parent = rig.parents.get(hub)
    linear = rig.world[parent][:3, :3] if parent is not None else np.eye(3)
    translations = {hub: (rig.local[hub][:3, 3] + displacement @ np.linalg.inv(linear).T).astype('<f4')}
    scales = bell_tracks(rig, plan, min(.32, .20 * amplitude)*beat, translations)
    rotations = {}

    def local_rotation(joint, world_delta):
        parent = rig.parents.get(joint)
        parent_frame = rig.rest[parent] if parent is not None else np.eye(3)
        return continuous(Rotation.from_matrix(parent_frame.T @ world_delta @ rig.rest[joint]).as_quat())

    if turning:
        rotations[hub] = local_rotation(hub, Rotation.from_rotvec(tilt[:, None]*axis).as_matrix())
    steering = 4. * turn * (1. - turn)
    for rim in plan['rim']:
        ray = _radial(rig, rim)
        radial = ray / np.linalg.norm(ray)
        # During a turn, one lip closes more strongly and redirects the thrust.
        bias = 1. + .65 * steering * (side @ radial)
        rim_angle = np.deg2rad(10.) * amplitude * bias * beat
        rotations[rim] = local_rotation(rim, Rotation.from_rotvec(
            rim_angle[:, None]*np.cross(UP, radial)).as_matrix())

    period = time[-1] / cycles
    for branch, chain in enumerate(plan['trailing']):
        ray = max((_radial(rig, j) for j in chain), key=np.linalg.norm)
        if np.linalg.norm(ray) < width*.025:
            # A central oral arm has no preferred radial direction.
            ray = side
        flex_axis = np.cross(UP, ray / np.linalg.norm(ray))
        lengths = np.array([np.linalg.norm(rig.vectors[j]) for j in chain])
        fraction = lengths / lengths.sum()
        along = np.cumsum(fraction) - .5*fraction
        for joint, weight, depth in zip(chain, fraction, along):
            lag = (depth * min(.19*period, .74) + .03*period*(branch%3)/2) / period
            delayed = _contraction(phase-lag)
            rebound = _contraction(phase-lag-.26)
            bend = np.deg2rad(43.) * amplitude * weight * (.55 + .8*depth) * (delayed-.36*rebound)
            flex = Rotation.from_rotvec(bend[:, None] * flex_axis)
            if turning:
                drag = -angle * weight * (.4 + depth*.4) * steering
                flex = Rotation.from_rotvec(drag[:, None]*axis) * flex
            rotations[joint] = local_rotation(joint, flex.as_matrix())

    for channels in (translations, scales):
        for joint, values in channels.items():
            values = values.astype('<f4')
            if not turning:
                values[-1] = values[0]
            channels[joint] = values
    travel = np.linalg.norm(np.diff(displacement, axis=0), axis=1).sum() if turning else 0.
    return rotations, translations, scales, dict(
        pulse_count=cycles, trailing_branches=len(plan['trailing']), bell_width_m=width,
        heading_change_deg=float(np.rad2deg(angle)), travel_m=float(travel),
        rise_m=float(displacement[-1, 1]), lateral_travel_m=float(displacement[-1] @ side))

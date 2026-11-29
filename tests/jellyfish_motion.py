"""Verify the authored jellyfish curves after skinning and in the rig's actual frame."""

from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np
from scipy.signal import find_peaks
from scipy.spatial.transform import Rotation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from creature_motion_edit import _bell_tracks, _continuous, _swimmer, Rig, write_creature_clip
from generated_motion import gltf_rig
from glb_data import accessor, read
from jellyfish_motion import jellyfish_plan, solve_jellyfish


def inspect_clip(source, target, motion):
    original, original_buffer = read(source)
    data, binary = read(target)
    for key in ('nodes', 'skins', 'meshes', 'materials', 'textures', 'images'):
        assert data.get(key) == original.get(key), key
    assert data['animations'][:-1] == original['animations'] and binary.startswith(original_buffer)
    clip = data['animations'][-1]
    times = accessor(data, binary, clip['samplers'][0]['input']).ravel()
    tracks = {(c['target']['node'], c['target']['path']): accessor(data, binary, clip['samplers'][c['sampler']]['output'])
              for c in clip['channels']}
    pulse = motion == 'jellyfish_pulse'
    assert all(np.isfinite(values).all() for values in tracks.values())
    if pulse:
        assert all(np.array_equal(v[0], v[-1]) for v in tracks.values())
    rig = Rig(data, binary)
    plan = jellyfish_plan(rig, _swimmer(rig))
    parent, local, _, rest, order = gltf_rig(data)
    skin, = data['skins']
    bind = accessor(data, binary, skin['inverseBindMatrices']).reshape(-1, 4, 4).transpose(0, 2, 1)
    primitive, = data['meshes'][0]['primitives']
    attrs = primitive['attributes']
    count = data['accessors'][attrs['POSITION']]['count']
    sample = np.arange(0, count, max(1, count//1800))
    vertices = accessor(data, binary, attrs['POSITION'])[sample]
    vertices = np.column_stack([vertices, np.ones(len(vertices))])
    joints = accessor(data, binary, attrs['JOINTS_0'])[sample]
    weights = accessor(data, binary, attrs['WEIGHTS_0'])[sample]
    hub = rig.root

    def evaluate(k):
        world = {}
        for node in order:
            linear = local[node][:3, :3]
            base_scale = np.linalg.norm(linear, axis=0)
            rotation = (Rotation.from_quat(tracks[node, 'rotation'][k]).as_matrix()
                        if (node, 'rotation') in tracks else linear/base_scale)
            matrix = local[node].copy()
            scale = tracks[node, 'scale'][k] if (node, 'scale') in tracks else base_scale
            matrix[:3, :3] = rotation * scale
            if (node, 'translation') in tracks:
                matrix[:3, 3] = tracks[node, 'translation'][k]
            world[node] = world[parent[node]] @ matrix if node in parent else matrix
        matrices = np.stack([world[j] for j in skin['joints']]) @ bind
        points = np.einsum('nk,nkij,nj->ni', weights, matrices[joints], vertices)[:, :3]
        rigid = world[hub][:3, :3] / np.linalg.norm(world[hub][:3, :3], axis=0)
        points = (points-world[hub][:3, 3]) @ rigid @ rest[hub].T
        return points, world[hub][:3, 3], rigid @ rest[hub].T @ [0, 1, 0]

    baseline, _, _ = evaluate(0)
    crown = baseline[:, 1] >= -.05*np.ptp(baseline[:, 1])
    widths, root, axis = [], [], []
    for k in range(len(times)):
        cloud, pos, up = evaluate(k)
        widths.append(np.quantile(np.linalg.norm(cloud[crown][:, [0, 2]], axis=1), .93))
        root.append(pos)
        axis.append(up)
    widths = np.asarray(widths)
    contraction = 1. - widths/widths[0]
    peaks = find_peaks(contraction, prominence=.03)[0]
    assert len(peaks) == (1 if pulse else 2) and contraction[peaks].min() > .045, contraction[peaks]
    root, axis = np.asarray(root), np.asarray(axis)
    change = np.rad2deg(np.arccos(np.clip(axis[0] @ axis[-1], -1., 1.)))
    if pulse:
        assert np.linalg.norm(root[-1]-root[0]) < 1e-6
        assert np.ptp(root[:, 1]) > .02*plan['bell_width_m']
        chain = max(plan['trailing'], key=len)
        def max_flex(j):
            base = local[j][:3, :3] / np.linalg.norm(local[j][:3, :3], axis=0)
            rotation = Rotation.from_matrix(base).inv() * Rotation.from_quat(tracks[j, 'rotation'])
            return times[np.argmax(rotation.magnitude())]
        delay = float(max_flex(chain[-1]) - max_flex(chain[0]))
        assert .05 < delay < 1.2, delay
    else:
        assert 49.9 < change < 50.1
        step = np.diff(root, axis=0)
        assert np.linalg.norm(step[-1]) < .005*np.linalg.norm(step, axis=1).max()
        direction = root[-9]-root[-15]
        assert direction @ axis[-1] / np.linalg.norm(direction) > .998
        assert np.all(step[:, 1] >= -1e-6)
    return dict(bell_contraction_percent=np.round(100*contraction[peaks], 2).tolist(),
                contraction_times_s=np.round(times[peaks].astype(float), 3).tolist(),
                heading_deg=round(float(change), 3), tentacle_lag_s=round(delay, 3) if pulse else None,
                travelled_m=round(float(np.linalg.norm(np.diff(root, axis=0), axis=1).sum()), 4))


def check_topology(source):
    data, binary = read(source)
    rig = Rig(data, binary)
    topology = _swimmer(rig)
    # Hub skinning can support a bell without weighted rim helpers.
    rig.weighted -= set(topology['rim'])
    jellyfish_plan(rig, topology)
    saved = rig.weighted.copy()
    for allowed, reason in [
        ({j for c in topology['lower'] for j in c}, 'bell needs skin weights'),
        ({rig.root, *topology['lower'][0]}, 'two trailing arms'),
    ]:
        rig.weighted = allowed
        try:
            jellyfish_plan(rig, topology)
        except ValueError as err:
            assert reason in str(err)
        else:
            raise AssertionError('An unsupported radial rig was accepted.')
    rig.weighted = saved


def check_control_limits(source):
    data, binary = read(source)
    rig = Rig(data, binary)
    plan = jellyfish_plan(rig, _swimmer(rig))
    for motion, duration, cycles, amp in [
        ('jellyfish_pulse', 2., 4, 2.), ('jellyfish_pulse', 12., 1, .1),
        ('jellyfish_turn', 3., 2, 2.), ('jellyfish_turn', 12., 2, .1),
    ]:
        loop = motion == 'jellyfish_pulse'
        timing = np.linspace(0., duration, round(duration*30)+1)
        options = dict(motion=motion, amplitude=amp, cycles=cycles)
        rotations, translations, scales, _ = solve_jellyfish(
            rig, plan, timing, options, partial(_continuous, loop=loop), bell_tracks=_bell_tracks)
        for track in (*rotations.values(), *translations.values(), *scales.values()):
            assert np.isfinite(track).all()
            if loop:
                np.testing.assert_array_equal(track[0], track[-1])
        assert all((scale > 0).all() for scale in scales.values())
        for rotation in rotations.values():
            np.testing.assert_allclose(np.linalg.norm(rotation, axis=1), 1., atol=1e-6)
            assert (np.sum(rotation[:-1]*rotation[1:], axis=1) >= 0.).all()


if __name__ == '__main__':
    source = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT/'animations/creature-previews/jellyfish.glb'
    with TemporaryDirectory() as tmp:
        for motion in ('jellyfish_pulse', 'jellyfish_turn'):
            out = Path(tmp)/(motion+'.glb')
            write_creature_clip(source, out, {'motion': motion})
            print(motion, inspect_clip(source, out, motion))
        check_topology(source)
        check_control_limits(source)

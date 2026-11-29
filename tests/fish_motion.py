"""Check axial travel and the head-to-tail wave on two independently rigged fish."""
from pathlib import Path
import sys
import unittest

import numpy as np
from scipy.signal import find_peaks
from scipy.spatial.transform import Rotation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from creature_motion_edit import Rig, _continuous
from fish_motion import fish_plan, solve_fish
from generated_bound_preview import append_accessor
from glb_data import accessor, read


def tail_rooted_fish(*, fan=True):
    # A second, deeper-bodied fish. Its generic bones run in the opposite
    # hierarchy, with no pectoral bones and an outer scene placement.
    xs = np.array([-.47, -.34, -.235, -.055, .135, .32, .425])
    nodes = []
    for i, x in enumerate(xs):
        node = dict(name=f'Joint {i}', translation=[float(x if i == 0 else x-xs[i-1]), 0., 0.])
        if i+1 < len(xs):
            node['children'] = [i+1]
        nodes.append(node)
    nodes.extend([dict(name='Body', mesh=0, skin=0), dict(name='Placement', children=[0, len(xs)],
                  scale=[1.85]*3, rotation=Rotation.from_euler('y', 63., degrees=True).as_quat().tolist(),
                  translation=[.45, .38, -.31])])
    doc = dict(asset=dict(version='2.0'), nodes=nodes, scenes=[dict(nodes=[len(nodes)-1])], scene=0,
               skins=[dict(joints=list(range(len(xs))))], accessors=[], bufferViews=[], buffers=[dict(byteLength=0)])
    binary = bytearray()
    def array(values, kind, component=5126):
        return append_accessor(doc, binary, values, kind, component)
    pos, ids, weights = [], [], []
    profile = [0., .055, .12, .19, .24, .40, .56, .73, .91, 1.]
    heights = [.18, .22, .15, .043, .037, .16, .20, .18, .11, .024]
    if not fan:
        heights[:5] = [.01, .012, .019, .032, .04]
    for u in np.linspace(0., 1., 61):
        x = u-.5
        y = np.interp(u, profile, heights)
        z = np.interp(u, profile, [.009, .011, .012, .015, .02, .08, .12, .11, .07, .02])
        joint = np.interp(x, xs, np.arange(len(xs)))
        lo = int(joint)
        for angle in np.arange(20) * (np.pi/10.):
            pos.append([x, y*np.cos(angle), z*np.sin(angle)])
            ids.append([lo, min(lo+1, len(xs)-1), 0, 0])
            weights.append([1.-(joint-lo), joint-lo, 0., 0.])
    at = dict(POSITION=array(pos,'VEC3'), JOINTS_0=array(ids,'VEC4',5121), WEIGHTS_0=array(weights,'VEC4'))
    doc['meshes'] = [dict(primitives=[dict(attributes=at, mode=0)])]
    inverse = np.broadcast_to(np.eye(4),(len(xs),4,4)).copy()
    inverse[:,0,3] = -xs
    doc['skins'][0]['inverseBindMatrices'] = array(inverse.transpose(0,2,1).reshape(-1,16),'MAT4')
    return doc, binary


def measure(data, binary):
    rig = Rig(data, binary)
    fish = fish_plan(rig, data, binary)
    times = np.linspace(0., 4., 121)
    rotations, translations, scales, details = solve_fish(rig, fish, times,
        dict(motion='fish_swim', cycles=3, amplitude=1.), _continuous)
    assert not scales and rotations and set(translations) == {rig.root}
    primitives = data['meshes'][0]['primitives']
    def samples(key):
        return np.concatenate([accessor(data,binary,p['attributes'][key])[::3] for p in primitives])
    pos = samples('POSITION')
    pos = np.column_stack([pos,np.ones(len(pos))])
    ids, wt = samples('JOINTS_0'), samples('WEIGHTS_0')
    inverse = accessor(data,binary,data['skins'][0]['inverseBindMatrices']).reshape(-1,4,4).transpose(0,2,1)

    def skin(world):
        palette = np.stack([world[j] for j in rig.joints]) @ inverse
        return np.einsum('nkij,nj,nk->ni', palette[ids,:3],pos,wt)
    neutral = skin(rig.world)
    station = neutral @ fish.forward
    nose, tail = station >= np.quantile(station,.96), station <= np.quantile(station,.04)
    side = np.cross([0.,1.,0.], fish.forward)
    def centroid(group):
        # Cancel camera placement and measure the flesh of the muzzle and the
        # caudal membrane, including the extension past the distal joint.
        return np.mean(group,axis=0)
    snout, caudal = [], []
    for frame in range(len(times)):
        world = {}
        for j in rig.order:
            local = rig.local[j].copy()
            if j in rotations:
                local[:3,:3] = Rotation.from_quat(rotations[j][frame]).as_matrix() * np.linalg.norm(local[:3,:3],axis=0)
            if j in translations:
                local[:3,3] = translations[j][frame]
            parent = rig.parents.get(j)
            world[j] = world[parent] @ local if parent is not None else local
        surface = skin(world)
        snout.append(centroid(surface[nose]))
        caudal.append(centroid(surface[tail]))
        if frame == 0:
            start = surface
    np.testing.assert_allclose(surface-start, np.broadcast_to(details['travel_m']*fish.forward, surface.shape), atol=2e-6)
    nose_motion = np.asarray(snout) @ side
    tail_motion = np.asarray(caudal) @ side
    mouth_excursion, tail_excursion = np.ptp(nose_motion), np.ptp(tail_motion)
    assert tail_excursion > max(.08*fish.length, 3.5*mouth_excursion)
    assert np.min(np.diff(np.asarray(snout) @ fish.forward)) > 0.
    assert len(find_peaks(tail_motion)[0]) == len(find_peaks(-tail_motion)[0]) == 3
    np.testing.assert_allclose(np.diff(tail_motion[:2]), np.diff(tail_motion[-2:]), atol=.006*fish.length)
    return dict(**details, head_lateral_m=float(mouth_excursion), tail_lateral_m=float(tail_excursion))


class FishMotionTests(unittest.TestCase):
    def test_swim_on_normal_and_reversed_placed_skeletons(self):
        for args in (read(ROOT/'animations/creature-previews/fish.glb'), tail_rooted_fish()):
            with self.subTest(joints=len(args[0]['skins'][0]['joints'])):
                self.assertGreater(measure(*args)['travel_m'], 1.)

    def test_taper_alone_cannot_classify_a_fish(self):
        for args in (tail_rooted_fish(fan=False), read(ROOT/'animations/creature-previews/serpentine.glb'),
                     read(ROOT/'animations/creature-previews/bird.glb')):
            with self.assertRaises(ValueError):
                fish_plan(Rig(*args), *args)


if __name__ == '__main__':
    unittest.main()

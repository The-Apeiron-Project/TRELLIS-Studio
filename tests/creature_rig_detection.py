"""CPU regression tests for quadruped and bird rig classification."""
import copy
import math
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from creature_rig_detection import detect_creature_draft, detect_creature_glb, normalize_predicted_wings


def bone(name, parent, x, y, z):
    return dict(name=name, parent=parent, head=[x, y, z], tail=[x, y + .12, z])


def stand(*, generic=True, two_nodes=False):
    bones = [bone('root', None, 0., 1.02, 0.)]
    labels = {}
    for front, label in ((-1, 'hind'), (1, 'front')):
        for lateral, side in ((-1, 'right'), (1, 'left')):
            group = f'{label}_{side}'
            index = len(bones)
            name = f'bone_{index}' if generic else group
            x, z = .36 * lateral, .65 * front
            bones.append(bone(name, 'root', x, .90, z))
            parent = name
            if not two_nodes:
                parent = name + '_middle'
                bones.append(bone(parent, name, x, .48, z - .08))
            bones.append(bone(name + '_end', parent, x, .04, z))
            labels[group] = list(range(index, len(bones)))
    bones.extend([bone('bone_neck', 'root', 0., 1.06, .78),
                  bone('bone_end' if generic else 'head', 'bone_neck', 0., 1.28, 1.08)])
    return bones, labels


def bird(*, generic=True, feet=True):
    bones = [bone('trunk', None, 0., .67, 0.)]
    wings, legs = {}, {}
    for sign, side in ((1, 'left'), (-1, 'right')):
        index = len(bones)
        base, bend, tip = (f'{side}_wing_{part}' for part in ('base', 'bend', 'tip'))
        bones.extend([bone(base, 'trunk', sign * .23, .70, .03),
                      bone(bend, base, sign * .69, .78, .02),
                      bone(tip, bend, sign * 1.15, .75, -.09)])
        wings[side] = list(range(index, len(bones)))
        if feet:
            index = len(bones)
            knee, ankle = f'{side}_leg', f'{side}_foot'
            bones.extend([bone(knee, 'trunk', sign * .13, .23, -.01),
                          bone(ankle, knee, sign * .16, .03, .08)])
            legs[side] = list(range(index, len(bones)))
    bones.extend([bone('neck', 'trunk', 0., .80, .24),
                  bone('head', 'neck', 0., 1.04, .46),
                  bone('beak', 'head', 0., .97, .67),
                  bone('tail', 'trunk', 0., .58, -.59)])
    if generic:
        aliases = {entry['name']: f'joint_{index}' for index, entry in enumerate(bones)}
        for entry in bones:
            entry['name'] = aliases[entry['name']]
            entry['parent'] = aliases.get(entry['parent'])
    return bones, wings, legs


def as_document(bones, *, rotate_deg=0, scale=1., translate=None):
    """Represent identical joint data beneath a non-joint glTF transform."""
    theta = math.radians(rotate_deg) * .5
    wrapper = dict(name='scene_wrapper', rotation=[0., math.sin(theta), 0., math.cos(theta)],
                   scale=[scale] * 3, translation=translate or [0., 0., 0.], children=[1])
    nodes = [wrapper]
    ids = {entry['name']: index + 1 for index, entry in enumerate(bones)}
    joint_heads = {entry['name']: np.array(entry['head']) for entry in bones}
    for entry in bones:
        parent = entry['parent']
        offset = (joint_heads[entry['name']] - joint_heads[parent]
                  if parent else joint_heads[entry['name']])
        nodes.append(dict(name=entry['name'], children=[], translation=offset.tolist()))
        if parent:
            nodes[ids[parent]]['children'].append(ids[entry['name']])
    return dict(nodes=nodes, skins=[dict(joints=list(ids.values()))],
                scenes=[dict(nodes=[0])])


def perched_bird(*, reverse_toe=False, hooked=True):
    bones = [bone('j0', None, 0., .42, -.03), bone('j1', 'j0', 0., .71, .10)]
    def chain(parent, poses):
        result = []
        for xyz in poses:
            result.append(len(bones))
            name = f'j{len(bones)}'
            bones.append(bone(name, parent, *xyz))
            parent = name
        return result

    chain('j1', [(0., .82, .12), (0., .95, .18), (0., .88 if hooked else .97, .26)])
    wings = {}
    for sign, side in ((1, 'left'), (-1, 'right')):
        wings[side] = chain('j1', [(sign*x, y, z) for x, y, z in (
            (.09, .73, .08), (.28, .82, .08), (.49, .63, .05), (.52, .32, .01))])
        toe_z = -.18 if reverse_toe and sign < 0 else .10
        chain('j0', [(sign*.12, .41, -.03), (sign*.14, .25, -.08), (sign*.13, .06, -.04),
                     (sign*.13, .04, .02), (sign*.13, .04, toe_z)])
    return bones, wings


class CreatureRigDetectionTest(unittest.TestCase):
    def centaur(self, *, forelegs=True):
        bones = [bone('root', None, 0., .95, -.43), bone('withers', 'root', 0., .98, .50),
                 bone('waist', 'withers', 0., 1.19, .50), bone('chest', 'waist', 0., 1.48, .50),
                 bone('neck', 'chest', 0., 1.64, .50), bone('skull', 'neck', 0., 1.84, .50)]
        for sign, side in ((1, 'left'), (-1, 'right')):
            chains = [(side, 'chest', ((.17, 1.59, .50), (.31, 1.38, .52), (.45, 1.18, .55))),
                      (side + 'hind', 'root', ((.19, .90, -.45), (.20, .52, -.51), (.20, .06, -.50)))]
            if forelegs:
                chains.append((side + 'fore', 'withers', ((.18, .90, .50), (.17, .49, .48), (.17, .06, .50))))
            for tag, parent, positions in chains:
                for i, (x, y, z) in enumerate(positions):
                    name = f'{tag}_{i}'
                    bones.append(bone(name, parent, sign * x, y, z))
                    parent = name
        return bones

    def test_centaur_uses_bust_head_and_arms_on_the_front_axle(self):
        bones = self.centaur()
        document = as_document(bones, rotate_deg=42, scale=.3, translate=[2., .7, -3.])
        for node in document['nodes']:
            node['name'] = ''
        family = detect_creature_glb(document)
        self.assertEqual(family['family'], 'centaur')
        self.assertEqual(family['head'], 6)
        self.assertEqual(family['torso'], [3, 4, 5])
        self.assertEqual(set(family['arms']), {'left', 'right'})
        self.assertTrue(all(len(p) == 3 for p in family['legs'].values()))
        np.testing.assert_allclose(family['forward'], [math.sin(math.radians(42)), 0., math.cos(math.radians(42))])

    def test_centaur_with_level_outstretched_arms_keeps_its_four_hoof_chains(self):
        bones = self.centaur()
        for entry in bones:
            if entry['name'].split('_')[0] in ('left', 'right'):
                entry['head'][1] = 1.59
        family = detect_creature_draft(bones)
        self.assertEqual(family['family'], 'centaur')
        self.assertEqual(len(family['legs']), 4)

    def test_two_supports_need_four_separate_grounded_mesh_columns(self):
        from unittest.mock import patch
        from creature_rig_detection import complete_predicted_centaur
        raw = self.centaur(forelegs=False)
        def column(x, z):
            return [(x + .046 * math.cos(theta), y, z + .048 * math.sin(theta))
                    for y in np.linspace(0, .94, 65) for theta in np.linspace(0, 2 * math.pi, 18, endpoint=False)]
        base = column(.20,-.50) + column(-.20,-.50) + [(0.,1.90,.50)]
        four = base + column(.17,.50) + column(-.17,.50)
        skirt = base + [(x,y,.50) for x in np.linspace(-.35,.35,51) for y in np.linspace(0,.8,25)]
        for points, fitted in ((four, True), (base, False), (skirt, False),
                               (base + column(0.,-.95), False), (four + column(0.,-.95), False)):
            with self.subTest(point_count=len(points)), patch('creature_rig_detection._surface_positions', return_value=np.array(points)):
                result = complete_predicted_centaur(raw, None)
                if fitted:
                    self.assertEqual(detect_creature_draft(result)['family'], 'centaur')
                    self.assertEqual(len(result), len(raw) + 8)
                else:
                    self.assertIs(result, raw)
        quadruped, _ = stand()
        self.assertIs(complete_predicted_centaur(quadruped, None), quadruped)
        human = self.centaur(forelegs=False)
        for entry in human:
            if entry['name'].endswith(('hind_0','hind_1','hind_2')) or entry['name'] == 'root':
                entry['head'][2] += 1.
        with patch('creature_rig_detection._surface_positions', return_value=np.array(four)):
            self.assertIs(complete_predicted_centaur(human, None), human)


    def dragon(self, duplicated=False):
        bones, legs = stand()
        def chain(points):
            path, parent = [], 'root'
            for xyz in points:
                path.append(len(bones))
                name = f'joint_{len(bones)}'
                bones.append(bone(name, parent, *xyz))
                parent = name
            return path
        left = [(.18, 1.08, .17), (.58, 1.13, .16), (.84, 1.25, .12), (1.30, 1.17, -.10)]
        wings = {'left': chain(left), 'right': chain([(-x,y,z) for x,y,z in left])}
        # The curved terminal tail enters the floor band and resembles a fifth support.
        tail = chain([(0., .92, -.52), (.12, .70, -.90), (.40, .45, -1.32), (.74, .12, -1.18)])
        if duplicated:
            chain([(x+.015, y, z+.01) for x,y,z in left])
        return bones, wings, legs, tail

    def test_six_limb_dragon_keeps_tail_out_of_floor_contacts(self):
        bones, wings, legs, tail = self.dragon()
        actual = detect_creature_draft(bones)
        self.assertEqual((actual['family'], actual['legs'], actual['wings'], actual['tail']),
                         ('dragon', legs, wings, tail))
        document = as_document(bones, rotate_deg=38, scale=.4, translate=[2., 1., -3.])
        glb = detect_creature_glb(document)
        self.assertEqual(glb['family'], 'dragon')
        self.assertEqual(glb['tail'], [j+1 for j in tail])
        self.assertEqual(glb['legs'], {k:[j+1 for j in v] for k,v in legs.items()})
        self.assertEqual(glb['wings'], {k:[j+1 for j in v] for k,v in wings.items()})
        np.testing.assert_allclose(glb['forward'], [math.sin(math.radians(38)),0.,math.cos(math.radians(38))])

    def test_only_overlapping_predicted_chain_is_removed_before_skinning(self):
        bones, wings, _, _ = self.dragon(duplicated=True)
        self.assertEqual(detect_creature_draft(bones)['status'], 'ambiguous')
        fit, report = normalize_predicted_wings(bones)
        self.assertEqual(fit, bones[:-4])
        self.assertEqual(report['wings'], wings)
        self.assertEqual(report['evidence']['duplicate_wing_bones_removed'], 4)
        self.assertIs(normalize_predicted_wings(fit)[0], fit)
        for entry in bones[-4:]:
            entry['head'][2] -= .28
        self.assertIs(normalize_predicted_wings(bones)[0], bones)
        self.assertNotEqual(detect_creature_draft(bones)['family'], 'dragon')

    def test_hybrid_with_hands_has_no_dragon_wing_preset(self):
        bones, wings, _, _ = self.dragon()
        for side, path in wings.items():
            bones[path[-1]]['name'] = f'{side}_hand'
        self.assertNotEqual(detect_creature_draft(bones)['family'], 'dragon')

    def test_perched_bird_keeps_drooping_wings_and_direction_on_an_unnamed_rig(self):
        bones, wings = perched_bird()
        draft = detect_creature_draft(bones)
        self.assertEqual(draft['family'], 'bird')
        self.assertEqual(draft['wings'], wings)
        np.testing.assert_allclose(draft['forward'], [0., 0., 1.])
        glb = as_document(bones, rotate_deg=65, scale=.34, translate=[1., -2., 3.])
        detected = detect_creature_glb(glb)
        self.assertEqual(detected['family'], 'bird')
        self.assertEqual(detected['wings'], {side: [j+1 for j in chain] for side, chain in wings.items()})
        np.testing.assert_allclose(detected['forward'], [math.sin(math.radians(65)), 0., math.cos(math.radians(65))])

    def test_perched_bird_needs_agreement_between_head_and_both_feet(self):
        for options in ({'reverse_toe': True}, {'hooked': False}):
            with self.subTest(options=options):
                bones, _ = perched_bird(**options)
                self.assertNotEqual(detect_creature_draft(bones)['family'], 'bird')

    def test_generic_quadruped_four_roles_and_signed_axis(self):
        bones, expected = stand()
        result = detect_creature_draft(bones)
        self.assertEqual(result['family'], 'quadruped')
        self.assertEqual(result['status'], 'detected')
        self.assertEqual(result['legs'], expected)
        np.testing.assert_allclose(result['forward'], [0., 0., 1.])
        self.assertEqual(result['evidence']['orientation'], 'rising central neck chain')

    def test_two_real_joint_chains_need_no_invented_tips(self):
        bones, expected = stand(two_nodes=True)
        for path in expected.values():
            bones[path[-1]]['tail'][1] = -.46
        result = detect_creature_draft(bones)
        self.assertEqual(result['legs'], expected)
        self.assertEqual(result['evidence']['minimum_chain_joints'], 2)

    def test_blender_z_up_equivalent_to_studio_gltf_draft(self):
        bones, expected = stand()
        for entry in bones:
            for key in ('head', 'tail'):
                x, y, z = entry[key]
                entry[key] = [x, -z, y]
        result = detect_creature_draft(bones, coordinate_system='blender')
        self.assertEqual(result['legs'], expected)
        np.testing.assert_allclose(result['forward'], [0., -1., 0.])
        self.assertEqual(result['up'], [0., 0., 1.])

    def test_glb_world_space_wrapper_scale_yaw_and_translation(self):
        bones, expected = stand(generic=False)
        document = as_document(bones, rotate_deg=63, scale=.02, translate=[2., 3., -1.])
        result = detect_creature_glb(document)
        self.assertEqual(result['family'], 'quadruped')
        self.assertEqual(result['legs'], {role: [index + 1 for index in chain]
                                          for role, chain in expected.items()})
        np.testing.assert_allclose(result['forward'], [math.sin(math.radians(63)), 0.,
                                                      math.cos(math.radians(63))], atol=1e-7)
        self.assertEqual(result['up'], [0., 1., 0.])

    def test_upper_surface_can_confirm_or_conflict_with_joint_orientation(self):
        bones, expected = stand()
        document = as_document(bones)
        surface = np.asarray([[x, 0., z] for x in (-.36, .36) for z in np.linspace(-.7, .7, 20)]
                             + [[x, 1.22, z] for x in np.linspace(-.14, .14, 8)
                                for z in np.linspace(.82, 1.16, 12)])
        result = detect_creature_glb(document, surface_points=surface)
        self.assertEqual(result['status'], 'detected')
        self.assertEqual(result['evidence']['surface_orientation'], 'consistent')
        self.assertEqual(len(result['legs']), len(expected))
        surface[:, 2] *= -1
        result = detect_creature_glb(document, surface_points=surface)
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['evidence']['surface_orientation'], 'conflicting')
        self.assertIsNone(result['forward'])
        self.assertEqual(result['legs'], {})

    def test_uninformative_surface_does_not_invent_orientation(self):
        bones, _ = stand()
        document = as_document(bones[:-2])
        dense_head = np.asarray([[0., y, z] for y in np.linspace(.85, 1.25, 16)
                                 for z in np.linspace(.9, 1.2, 8)])
        result = detect_creature_glb(document, surface_points=dense_head)
        self.assertEqual(result['status'], 'ambiguous')
        self.assertIsNone(result['forward'])

    def test_multi_toe_paw_resolves_to_shared_distal_joint(self):
        bones, expected = stand()
        for path in expected.values():
            paw = bones[path[-1]]
            x, _, z = paw['head']
            for number in (-1, 1):
                bones.append(bone(f"{paw['name']}_toe_{number}", paw['name'],
                                  x + number * .03, .015, z + .05))
        self.assertEqual(detect_creature_draft(bones)['legs'], expected)

    def test_ambiguous_orientation_with_symmetric_body_and_no_head(self):
        bones, _ = stand()
        result = detect_creature_draft(bones[:-2])
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['evidence']['support_chains'], 4)
        self.assertEqual(result['legs'], {})
        self.assertIsNone(result['forward'])

    def test_conflicting_named_ends(self):
        bones, _ = stand(generic=False)
        bones[-2]['head'][2] *= -1
        bones[-1]['head'][2] *= -1
        result = detect_creature_draft(bones)
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['legs'], {})

    def test_biped_and_bird_do_not_acquire_four_legs(self):
        bones, _ = stand(generic=False)
        wing = [bone(f'wing_base_{side}', 'root', .2 * side, 1.08, .15) for side in (-1, 1)]
        tips = [bone(f'wing_tip_{side}', f'wing_base_{side}', 1.2 * side, 1.20, .27) for side in (-1, 1)]
        for wings in ([], wing + tips):
            with self.subTest(wings=bool(wings)):
                biped = [entry for entry in bones if not entry['name'].startswith('front_')]
                result = detect_creature_draft(biped + wings)
                self.assertEqual(result['status'], 'unsupported')
                self.assertEqual(result['evidence']['support_chains'], 2)

    def test_generic_bird_returns_two_wings_and_short_supports(self):
        bones, wings, legs = bird()
        result = detect_creature_draft(bones)
        self.assertEqual(result['status'], 'detected')
        self.assertEqual(result['family'], 'bird')
        self.assertEqual(result['wings'], wings)
        self.assertEqual(result['legs'], legs)
        self.assertTrue(result['evidence']['short_supports'])
        np.testing.assert_allclose(result['forward'], [0., 0., 1.])

    def test_bird_world_axes_rotated_and_joint_ids_from_glb(self):
        bones, wings, legs = bird(generic=False)
        angle = 111
        result = detect_creature_glb(as_document(bones, rotate_deg=angle, scale=.07, translate=[1., .5, 2.]))
        self.assertEqual(result['family'], 'bird')
        for key, expected in (('wings', wings), ('legs', legs)):
            self.assertEqual(result[key], {role: [index + 1 for index in chain] for role, chain in expected.items()})
        np.testing.assert_allclose(result['forward'], [math.sin(math.radians(angle)), 0.,
                                                       math.cos(math.radians(angle))], atol=1e-7)

    def test_bird_without_feet_needs_distinct_raised_head_and_tail(self):
        bones, wings, _ = bird(feet=False)
        result = detect_creature_draft(bones)
        self.assertEqual(result['family'], 'bird')
        self.assertEqual(result['wings'], wings)
        self.assertEqual(result['legs'], {})
        self.assertNotEqual(detect_creature_draft(bones[:-1])['family'], 'bird')

    def test_symmetric_wings_without_forward_evidence_are_ambiguous(self):
        bones, _, _ = bird()
        result = detect_creature_draft(bones[:-4])
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['evidence']['candidate_family'], 'bird')
        self.assertIsNone(result['forward'])
        self.assertEqual(result['wings'], {})

    def test_shortened_single_wing_does_not_yield_bilateral_classification(self):
        bones, wings, _ = bird()
        for index in wings['left']:
            for key in ('head', 'tail'):
                bones[index][key][0] *= .5
        result = detect_creature_draft(bones)
        self.assertNotEqual(result['family'], 'bird')

    def test_surface_can_reject_an_inverted_bird_profile(self):
        bones, _, _ = bird()
        plane = [[x, .03, z] for x in (-.16, .16) for z in np.linspace(-.2, .2, 20)]
        high_head = [[x, 1.04, z] for x in np.linspace(-.08, .08, 8) for z in np.linspace(-.66, -.45, 12)]
        result = detect_creature_glb(as_document(bones), surface_points=np.asarray(plane + high_head))
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['evidence']['surface_orientation'], 'conflicting')

    def test_generic_humanoid_t_pose_with_tail_does_not_become_bird(self):
        bones, wings, legs = bird()
        for path in legs.values():
            for key in ('head', 'tail'):
                bones[path[0]][key][1] += .38
        for path in wings.values():
            for index in path:
                for key in ('head', 'tail'):
                    bones[index][key][1] += .05
        result = detect_creature_draft(bones)
        self.assertNotEqual(result['family'], 'bird')

    def test_long_legs_require_a_separate_forward_chest_and_raised_head(self):
        bones, wings, legs = bird(generic=False)
        for chain in legs.values():
            upper, lower = (bones[index] for index in chain)
            for key in ('head', 'tail'):
                upper[key][1] += .4
                upper[key][2] -= .42
                lower[key][2] -= .42
        result = detect_creature_draft(bones)
        self.assertEqual(result['family'], 'bird')
        self.assertEqual(result['wings'], wings)
        self.assertEqual(result['legs'], legs)
        self.assertFalse(result['evidence']['short_supports'])
        for chain in legs.values():
            for index in chain:
                for key in ('head', 'tail'):
                    bones[index][key][2] += .42
        self.assertNotEqual(detect_creature_draft(bones)['family'], 'bird')

    def test_central_spine_parent_is_excluded_from_the_wing(self):
        bones, wings, _ = bird(generic=False)
        bones.append(bone('shoulder_line', 'trunk', 0., .71, .03))
        bones[wings['right'][0]]['parent'] = 'shoulder_line'
        next(entry for entry in bones if entry['name'] == 'neck')['parent'] = 'shoulder_line'
        result = detect_creature_draft(bones)
        self.assertEqual(result['family'], 'bird')
        self.assertEqual(result['wings'], wings)

    def test_four_supports_plus_lateral_branches_is_ambiguous(self):
        bones, _ = stand()
        for side in (-1, 1):
            bones.extend([bone(f'wing_base_{side}', 'root', .32 * side, 1.08, .15),
                          bone(f'wing_tip_{side}', f'wing_base_{side}', 1.2 * side, 1.26, .27)])
        result = detect_creature_draft(bones)
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['legs'], {})

    def test_serpentine_and_radial_skeletons(self):
        snake = [bone('root', None, 0., .2, 0.)]
        for index in range(10):
            snake.append(bone(f'depth_{index}', snake[-1]['name'], 0., .1, .3 + index * .14))
        self.assertEqual(detect_creature_draft(snake)['status'], 'unsupported')
        radial = [bone('root', None, 0., 1., 0.)]
        for index in range(6):
            angle = math.tau * index / 6
            x, z = .5 * math.cos(angle), .5 * math.sin(angle)
            radial.extend([bone(f'tentacle_{index}', 'root', x, .8, z),
                           bone(f'last_{index}', f'tentacle_{index}', x, 0., z)])
        result = detect_creature_draft(radial)
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['evidence']['support_chains'], 6)
        self.assertEqual(result['family'], 'unknown')

    def test_multiple_skins_are_unsupported(self):
        document = as_document(stand()[0])
        document['skins'].append(copy.deepcopy(document['skins'][0]))
        self.assertEqual(detect_creature_glb(document)['status'], 'unsupported')


if __name__ == '__main__':
    unittest.main()

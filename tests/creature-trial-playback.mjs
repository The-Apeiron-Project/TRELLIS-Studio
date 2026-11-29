import assert from 'node:assert/strict';
import {test} from 'node:test';
import {AnimationMixer, Bone, Group, MathUtils, PerspectiveCamera, Quaternion, Vector3} from 'three';
import {createCreatureCameraFollow, createCreatureTrialClip, creatureTrialRoot, playCreatureTrial, savedCreatureMotionRoot} from '../web/creature-trial-playback.js';

function fixture() {
  const scene = new Group();
  const root = new Bone();
  const leg = new Bone();
  root.name = leg.name = 'Joint';
  scene.add(root);
  root.add(leg);
  const nodes = new Map([[30, root], [31, leg]]);
  const mixer = new AnimationMixer(scene);
  const preview = {
    name: 'Try on my model', times: [0, 1], tracks: [
      {node: 31, path: 'translation', values: [0, 0, 0, 0, 1, 0]},
      {node: 30, path: 'translation', values: [0, 0, 0, 0, 0, 2]},
      {node: 31, path: 'rotation', values: [0, 0, 0, 1, 0, 0, 1, 0]},
      {node: 30, path: 'scale', values: [1, 1, 1, 1, 1, 2]},
    ],
  };
  return {root, leg, nodes, mixer, preview};
}

test('uses glTF node bindings and stops on the final pose of a one-shot', () => {
  const {root, leg, nodes, mixer, preview} = fixture();
  const clip = createCreatureTrialClip(preview, nodes);
  const action = playCreatureTrial(mixer, clip, false);
  const finished = [];
  mixer.addEventListener('finished', event => finished.push(event.action));

  mixer.update(0.5);
  assert.equal(root.position.z, 1);
  assert.equal(leg.position.y, 0.5);
  assert.equal(root.scale.z, 1.5);
  const expected = new Quaternion().setFromAxisAngle(new Vector3(0, 0, 1), MathUtils.degToRad(90));
  assert.ok(leg.quaternion.angleTo(expected) < 0.001);

  mixer.update(1);
  assert.deepEqual(finished, [action]);
  assert.equal(action.paused, true);
  assert.equal(root.position.z, 2);
  mixer.update(1);
  assert.equal(root.position.z, 2);

  action.reset().play();
  mixer.update(0);
  assert.equal(root.position.z, 0);
  mixer.update(0.5);
  action.stop();
  mixer.uncacheClip(clip);
  assert.equal(root.position.z, 0);
  assert.equal(leg.position.y, 0);
  assert.equal(root.scale.z, 1);
});

test('loops only a looping preview and picks its translated root for framing', () => {
  const {root, leg, mixer, nodes, preview} = fixture();
  assert.equal(creatureTrialRoot(preview, nodes), root);
  assert.equal(creatureTrialRoot({...preview, root_node: 31}, nodes), leg);
  assert.equal(creatureTrialRoot({...preview, tracks: []}, nodes), undefined);
  playCreatureTrial(mixer, createCreatureTrialClip(preview, nodes), true);
  mixer.update(1.25);
  assert.equal(root.position.z, 0.5);
});

test('rejects malformed data and tracks for a different loaded rig', () => {
  const {nodes, preview} = fixture();
  assert.throws(() => createCreatureTrialClip({...preview, times: [0, 0]}, nodes), /timing/);
  assert.throws(() => createCreatureTrialClip({...preview, tracks: [{...preview.tracks[0], node: 29}]}, nodes), /loaded rig/);
  assert.throws(() => createCreatureTrialClip({...preview, tracks: [{...preview.tracks[0], path: 'constructor'}]}, nodes), /loaded rig/);
  assert.throws(() => createCreatureTrialClip({...preview, tracks: [{...preview.tracks[0], values: [0, 0, 0]}]}, nodes), /joint tracks/);
  assert.throws(() => createCreatureTrialClip({...preview, tracks: [preview.tracks[0], preview.tracks[0]]}, nodes), /joint tracks/);
});

test('locates the loaded glTF root channel for saved traveling presets only', () => {
  const {root, leg, nodes, preview} = fixture();
  const motion = {effective_motion: 'bird_flap_glide', root_motion: 'forward_and_vertical'};
  const animation = {
    channels: preview.tracks.map(({node, path}) => ({target: {node, path}})),
    extras: {trellis_creature_motion: motion},
  };
  assert.equal(savedCreatureMotionRoot(animation, nodes), root);
  for (const preset of ['fish_swim', 'hexapod_walk']) {
    motion.effective_motion = preset;
    motion.root_motion = 'forward';
    assert.equal(savedCreatureMotionRoot(animation, nodes), root);
  }
  motion.root_node = 31;
  assert.equal(savedCreatureMotionRoot(animation, nodes), leg);
  motion.effective_motion = 'quadruped_walk';
  assert.equal(savedCreatureMotionRoot(animation, nodes), undefined);
  motion.effective_motion = 'quadruped_alert';
  motion.root_motion = 'in_place';
  assert.equal(savedCreatureMotionRoot(animation, nodes), undefined);
  assert.equal(savedCreatureMotionRoot({channels: animation.channels}, nodes), undefined);
});

test('camera follows the horizontal root and restores framing while preserving a manual pan', () => {
  const {root} = fixture();
  const camera = new PerspectiveCamera();
  camera.position.set(5, 4, 3);
  const target = new Vector3(0, 2, 0);
  const follow = createCreatureCameraFollow(root, camera, target);

  root.position.set(1, 6, 2);
  follow.update();
  assert.deepEqual(camera.position.toArray(), [6, 4, 5]);
  assert.deepEqual(target.toArray(), [1, 2, 2]);

  camera.position.x += 2;
  target.x += 2;
  root.position.set(3, 7, 4);
  follow.update();
  assert.deepEqual(camera.position.toArray(), [10, 4, 7]);
  follow.clear();
  follow.clear();
  assert.deepEqual(camera.position.toArray(), [7, 4, 3]);
  assert.deepEqual(target.toArray(), [2, 2, 0]);
});

test('a steering swim stays in frame as the bell rises and moves sideways', () => {
  const {root} = fixture();
  const camera = new PerspectiveCamera();
  const target = new Vector3();
  const follow = createCreatureCameraFollow(root, camera, target, true);
  root.position.set(.35, .67, 0);
  follow.update();
  assert.deepEqual(target.toArray(), [.35, .67, 0]);
  follow.clear();
  assert.deepEqual(target.toArray(), [0, 0, 0]);
});

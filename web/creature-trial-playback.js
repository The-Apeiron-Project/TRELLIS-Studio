import * as THREE from 'three';

const channels = {
  translation: ['position', 3, THREE.VectorKeyframeTrack],
  rotation: ['quaternion', 4, THREE.QuaternionKeyframeTrack],
  scale: ['scale', 3, THREE.VectorKeyframeTrack],
};

export function createCreatureTrialClip(preview, nodes) {
  const {times, tracks, name} = preview;
  if (!Array.isArray(times) || times.length < 2 || times[0] !== 0
    || !times.every((value, index) => Number.isFinite(value) && (!index || value > times[index - 1]))
    || !Array.isArray(tracks) || !tracks.length) {
    throw Error('The preview has invalid animation timing.');
  }
  const bindings = new Set();
  const animation = tracks.map(({node, path, values}) => {
    const object = nodes.get(node);
    const channel = Object.hasOwn(channels, path) ? channels[path] : null;
    if (!object || !channel) throw Error('The preview does not match the loaded rig.');
    const [property, size, Track] = channel;
    const binding = `${object.uuid}.${property}`;
    if (bindings.has(binding) || !Array.isArray(values) || values.length !== times.length * size
      || !values.every(Number.isFinite)) {
      throw Error('The preview has invalid joint tracks.');
    }
    bindings.add(binding);
    return new Track(binding, times, values, THREE.InterpolateLinear);
  });
  return new THREE.AnimationClip(name, times.at(-1), animation);
}

export function playCreatureTrial(mixer, clip, loop) {
  const action = mixer.clipAction(clip).reset();
  action.setLoop(loop ? THREE.LoopRepeat : THREE.LoopOnce, loop ? Infinity : 1);
  action.clampWhenFinished = !loop;
  return action.play();
}

export function creatureTrialRoot(preview, nodes) {
  return translatedCreatureRoot(preview.tracks.filter(track => track.path === 'translation').map(track => track.node),
    nodes, preview.root_node);
}

const travelingPresets = new Set(['quadruped_walk_stop', 'bird_glide', 'bird_flap_glide', 'dragon_flap_glide', 'centaur_walk',
  'serpent_straight', 'serpent_slither', 'jellyfish_turn', 'fish_swim', 'hexapod_walk']);

export function savedCreatureMotionRoot(animation, nodes) {
  const motion = animation?.extras?.trellis_creature_motion;
  if (!travelingPresets.has(motion?.effective_motion) || !['forward', 'forward_and_vertical'].includes(motion.root_motion)) return undefined;
  const translated = animation.channels.filter(channel => channel.target.path === 'translation').map(channel => channel.target.node);
  return translatedCreatureRoot(translated, nodes, motion.root_node);
}

function translatedCreatureRoot(translatedIds, nodes, declaredId) {
  const translated = new Set(translatedIds.map(id => nodes.get(id)).filter(Boolean));
  const declared = nodes.get(declaredId);
  if (translated.has(declared)) return declared;
  return Array.from(translated).find(node => {
    for (let parent = node.parent; parent; parent = parent.parent) {
      if (translated.has(parent)) return false;
    }
    return true;
  });
}

export function createCreatureCameraFollow(root, camera, target, followHeight = false) {
  const origin = root.getWorldPosition(new THREE.Vector3());
  const offset = new THREE.Vector3(), position = new THREE.Vector3();
  return {
    update() {
      root.getWorldPosition(position).sub(origin);
      if (!followHeight) position.y = 0;
      camera.position.sub(offset).add(position);
      target.sub(offset).add(position);
      offset.copy(position);
    },
    clear() {
      camera.position.sub(offset);
      target.sub(offset);
      offset.set(0, 0, 0);
    },
  };
}

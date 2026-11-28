import * as THREE from 'three';
import {TransformControls} from 'three/addons/controls/TransformControls.js';
import {clone as cloneSkinnedModel} from 'three/addons/utils/SkeletonUtils.js';

export function captureRigRestPose(gltf) {
  if (!gltf.parser.json.skins?.length) return null;
  const rest = new Map();
  gltf.scene.traverse(object => {
    rest.set(object, {
      id: gltf.parser.associations.get(object)?.nodes,
      position: object.position.clone(),
      rotation: object.quaternion.clone(),
      scale: object.scale.clone(),
      morphs: object.morphTargetInfluences?.slice(),
    });
  });
  return rest;
}

function makePreview(source, rest) {
  const materialState = new Map();
  // The Studio annotates meshes with their materials; keep those out of Object3D's JSON copy.
  for (const object of rest.keys()) {
    if (!object.userData.baseMaterials) continue;
    materialState.set(object, object.userData);
    const {baseMaterials, ...data} = object.userData;
    object.userData = data;
  }
  let model;
  try { model = cloneSkinnedModel(source); }
  finally { for (const [object, data] of materialState) object.userData = data; }
  const sourceObjects = [...rest.keys()];
  const nodes = new Map(), entries = new Map(), skins = new Map();
  let cursor = 0;
  model.traverse(object => {
    const {id, position, rotation, scale, morphs} = rest.get(sourceObjects[cursor++]);
    if (id !== undefined) nodes.set(String(id), object);
    object.position.copy(position);
    object.quaternion.copy(rotation);
    object.scale.copy(scale);
    if (morphs) object.morphTargetInfluences = morphs.slice();
    entries.set(object, {position, rotation});
    if (object.isSkinnedMesh) {
      const {skeleton} = object;
      const base = skeleton.boneInverses.map(inverse => inverse.clone());
      skeleton.boneInverses = base.map(inverse => inverse.clone());
      skins.set(skeleton, base);
      // The original GLB bounding sphere does not include the test pose.
      object.frustumCulled = false;
    }
  });
  model.updateMatrixWorld(true);
  for (const [object, entry] of entries) {
    entry.world = object.matrixWorld.clone();
    entry.worldToLocal = new THREE.Matrix3().setFromMatrix4(entry.world.clone().invert());
  }
  return {model, nodes, entries, skins};
}

function applyRestOffsets(preview, offsets) {
  const {model, nodes, entries, skins} = preview;
  const offsetByNode = new Map();
  for (const [id, delta] of offsets) {
    const node = nodes.get(id);
    if (node) offsetByNode.set(node, new THREE.Vector3(...delta));
  }
  const delta = new THREE.Vector3();
  for (const [object, entry] of entries) {
    object.position.copy(entry.position);
    object.quaternion.copy(entry.rotation);
    const offset = offsetByNode.get(object), parentOffset = offsetByNode.get(object.parent);
    if (!offset && !parentOffset) continue;
    if (offset) delta.copy(offset);
    else delta.set(0, 0, 0);
    if (parentOffset) delta.sub(parentOffset);
    const parentFrame = entries.get(object.parent)?.worldToLocal;
    if (parentFrame) delta.applyMatrix3(parentFrame);
    object.position.add(delta);
  }
  model.updateMatrixWorld(true);
  for (const [skeleton, base] of skins) {
    skeleton.bones.forEach((bone, index) => {
      const inverse = skeleton.boneInverses[index];
      if (!offsetByNode.has(bone)) inverse.copy(base[index]);
      else inverse.copy(bone.matrixWorld).invert().multiply(entries.get(bone).world).multiply(base[index]);
    });
  }
}

function bendElbow({model, nodes, entries}, semantics, side, angle) {
  const joint = name => nodes.get(String(semantics[name]));
  const shoulder = joint(`${side}_shoulder`), elbow = joint(`${side}_elbow`), wrist = joint(`${side}_wrist`);
  if (!angle || !shoulder || !elbow || !wrist || !elbow.parent) return;
  const position = object => new THREE.Vector3().setFromMatrixPosition(entries.get(object).world);
  const upper = position(elbow).sub(position(shoulder)).normalize();
  const forearm = position(wrist).sub(position(elbow)).normalize();
  const axis = upper.cross(forearm);
  if (axis.lengthSq() < 0.01) {
    const forward = new THREE.Vector3(0, 0, 1).transformDirection(model.matrixWorld);
    axis.crossVectors(forearm, forward);
    if (axis.lengthSq() < 0.01) axis.crossVectors(forearm, new THREE.Vector3(0, 1, 0));
  }
  if (axis.lengthSq() < 1e-10) return;
  const inverseParent = elbow.parent.getWorldQuaternion(new THREE.Quaternion()).invert();
  axis.normalize().applyQuaternion(inverseParent);
  elbow.quaternion.premultiply(new THREE.Quaternion().setFromAxisAngle(axis, THREE.MathUtils.degToRad(angle)));
  model.updateMatrixWorld(true);
}

export function createRigRefinementViewer({scene, camera, controls, canvas, viewport, getSource, prepare, restore}) {
  const anchor = new THREE.Object3D();
  const marker = new THREE.Mesh(new THREE.SphereGeometry(1, 12, 8),
    new THREE.MeshBasicMaterial({color: 0xc4f17d, depthTest: false, depthWrite: false}));
  marker.renderOrder = 13;
  anchor.add(marker);
  const gizmo = new TransformControls(camera, canvas);
  gizmo.enabled = false;
  gizmo.setMode('translate');
  gizmo.setSize(0.62);
  const label = document.createElement('div');
  label.className = 'rig-refinement-preview-label';
  label.hidden = true;
  viewport.append(label);
  let active = null, orbitEnabled = true, change = null;

  gizmo.addEventListener('dragging-changed', event => {
    if (event.value) {
      orbitEnabled = controls.enabled;
      controls.enabled = false;
    } else controls.enabled = orbitEnabled;
  });
  gizmo.addEventListener('objectChange', () => {
    if (gizmo.dragging) change?.(anchor.position.toArray());
  });

  function close() {
    if (!active) return;
    if (gizmo.dragging) {
      gizmo.dragging = false;
      controls.enabled = orbitEnabled;
    }
    gizmo.detach();
    gizmo.enabled = false;
    scene.remove(gizmo.getHelper(), anchor, active.model, active.lines);
    active.lines.geometry.dispose();
    active.lines.material.dispose();
    for (const skeleton of active.skins.keys()) skeleton.dispose();
    active.source.visible = active.sourceVisible;
    active = null;
    change = null;
    label.hidden = true;
    restore();
  }

  return {
    ready(job) { return Boolean(getSource(job)?.rest?.size); },
    open(job, joints) {
      close();
      const source = getSource(job);
      if (!source?.rest?.size) return false;
      const preview = makePreview(source.model, source.rest);
      if (!joints.every(joint => preview.nodes.has(joint.id))) return false;
      const lines = new THREE.SkeletonHelper(preview.model);
      lines.material.depthTest = false;
      lines.material.depthWrite = false;
      lines.material.vertexColors = false;
      lines.material.color.set(0xa9bd8a);
      lines.material.transparent = true;
      lines.material.opacity = 0.62;
      lines.renderOrder = 12;
      const bounds = new THREE.Box3();
      for (const joint of joints) bounds.expandByPoint(new THREE.Vector3(...joint.position));
      const height = bounds.getSize(new THREE.Vector3()).y;
      bounds.expandByScalar(Math.max(height * 0.09, 0.01));
      marker.scale.setScalar(Math.max(height * 0.006, 0.001));
      prepare();
      active = {...preview, source: source.model, sourceVisible: source.model.visible, lines, bounds};
      source.model.visible = false;
      scene.add(preview.model, lines, anchor, gizmo.getHelper());
      return true;
    },
    update({offsets, joint, side, angle, semantics, original, movable, onMove}) {
      if (!active) return;
      applyRestOffsets(active, offsets);
      bendElbow(active, semantics, side, angle);
      active.lines.visible = !angle;
      anchor.visible = !angle;
      const selected = active.nodes.get(joint.id);
      if (selected) anchor.position.setFromMatrixPosition(selected.matrixWorld);
      if (movable && selected) gizmo.attach(anchor);
      else gizmo.detach();
      gizmo.enabled = movable && Boolean(selected);
      change = onMove;
      label.textContent = `${original ? 'Original' : 'Adjusted'} · ${angle ? `${side === 'left' ? 'Left' : 'Right'} elbow · ${angle}°` : 'Rest pose'}`;
      label.hidden = false;
    },
    close,
    get model() { return active?.model; },
    get bounds() { return active?.bounds; },
  };
}

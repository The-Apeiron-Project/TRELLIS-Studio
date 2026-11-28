const positionOf = (joint, edits) => edits.get(joint.id) ?? joint.position;
const difference = (a, b) => a.map((value, axis) => value - b[axis]);
const rigKey = job => JSON.stringify([job.id, job.result?.revision, job.media?.animation_revision]);
const numberLabel = value => String(Number(value.toFixed(4)));
const limitLabel = joint => String(Number((joint.max_offset_m * 100).toFixed(2))) + ' cm';

function offsetsFor(joints, edits, derivedJoints) {
  const offsets = new Map();
  for (const [id, position] of edits) offsets.set(id, difference(position, joints.get(id).position));
  for (const {id, anchors, factor} of derivedJoints) {
    const [first, last] = anchors;
    if (!offsets.has(first) && !offsets.has(last)) continue;
    const a = positionOf(joints.get(first), edits), b = positionOf(joints.get(last), edits);
    const position = a.map((value, axis) => value + (b[axis] - value) * factor);
    offsets.set(id, difference(position, joints.get(id).position));
  }
  return offsets;
}

function groupOf(joint) {
  if (/clavicle|shoulder|elbow|forearm|wrist|hand|finger/.test(joint.semantic ?? '')) return 'Arms';
  if (/hip|knee|ankle|foot|toe/.test(joint.semantic ?? '')) return 'Legs';
  return joint.semantic ? 'Body' : 'Other joints';
}

function jointLabel(joint) {
  if (!joint.semantic) return joint.name;
  const label = joint.semantic.replaceAll('_', ' ');
  return label[0].toUpperCase() + label.slice(1);
}

export function createRigRefinement({api, getJob, isBusy, startJob, viewer, onVisibility, onClose}) {
  const $ = id => document.getElementById(id);
  const openButton = $('editRig'), panel = $('rigRefinement'), form = $('rigRefinementForm');
  const jointField = $('rigRefinementJoint'), positionField = $('rigRefinementPosition');
  const positionInputs = ['X', 'Y', 'Z'].map(axis => $(`rigRefine${axis}`));
  const status = $('rigRefinementStatus'), limit = $('rigRefinementLimit');
  const closeButton = $('rigRefinementClose'), reload = $('rigRefinementReload');
  const before = $('rigRefinementOriginal'), after = $('rigRefinementAdjusted');
  const bendField = $('rigRefinementBendField'), bend = $('rigRefinementBend');
  const save = $('rigRefinementSave'), reset = $('rigRefinementReset'), resetAll = $('rigRefinementResetAll');
  const saveLabel = save.querySelector('span');
  const clipNote = $('rigRefinementClipNote');
  const emptyEdits = new Map();
  let draft = null, pendingCopy = null, saving = false, invalid = false;

  function message(value = '', tone = '') {
    status.textContent = value;
    status.dataset.tone = tone;
  }

  function close() {
    if (!draft) return;
    draft.controller.abort();
    draft = null;
    viewer?.close();
    panel.hidden = form.hidden = true;
    onVisibility(false);
  }

  function sideOf(joint) {
    const preferred = joint.semantic?.startsWith('right_') ? 'right' : 'left';
    const options = [preferred, preferred === 'left' ? 'right' : 'left'];
    return options.find(side => ['shoulder', 'elbow', 'wrist'].every(name =>
      draft.joints.has(String(draft.preview[`${side}_${name}`]))));
  }

  function render({values = false, pose = true} = {}) {
    if (!draft?.joints) return;
    const {joints, edits, derived, preview, original} = draft;
    const joint = joints.get(jointField.value);
    if (!joint) return;
    const side = sideOf(joint), angle = side ? bend.valueAsNumber : 0;
    const position = positionOf(joint, original ? emptyEdits : edits);
    const editable = joint.editable && !original && !angle && !saving;
    positionField.disabled = !editable;
    if (values) {
      positionInputs.forEach((input, axis) => {input.value = numberLabel(position[axis]);});
      for (const input of positionInputs) input.removeAttribute('aria-invalid');
      invalid = false;
      limit.dataset.tone = '';
    }
    if (!invalid) {
      limit.textContent = !joint.editable ? 'This joint moves with the rig.' : angle ? 'Set the bend to 0° to place joints.'
        : original ? 'Select Adjusted to place joints.' : `Drag an axis or enter coordinates. Up to ${limitLabel(joint)} from the original joint.`;
    }
    before.setAttribute('aria-pressed', String(original));
    after.setAttribute('aria-pressed', String(!original));
    bendField.hidden = !side;
    $('rigRefinementBendLabel').textContent = side === 'right' ? 'Right elbow bend' : 'Left elbow bend';
    $('rigRefinementBendValue').value = `${angle}°`;
    reset.disabled = saving || (!edits.has(joint.id) && !invalid);
    resetAll.disabled = saving || (!edits.size && !invalid);
    jointField.disabled = before.disabled = after.disabled = bend.disabled = closeButton.disabled = saving;
    save.disabled = saving || invalid || !edits.size || isBusy();
    const buttonLabel = saving ? 'Saving…' : 'Save rig copy';
    if (saveLabel.textContent !== buttonLabel) saveLabel.textContent = buttonLabel;
    if (pose) viewer.update({joint, side, angle, semantics: preview, original, movable: editable,
      offsets: original ? emptyEdits : offsetsFor(joints, edits, derived), onMove: moveFromViewer});
  }

  function applyPosition(joint, position) {
    if (Math.hypot(...difference(position, joint.position)) <= 1e-7) draft.edits.delete(joint.id);
    else draft.edits.set(joint.id, position);
  }

  function moveFromViewer(position) {
    const joint = draft?.joints.get(jointField.value);
    if (!joint?.editable || !position.every(Number.isFinite)) return;
    const offset = difference(position, joint.position);
    const distance = Math.hypot(...offset);
    const factor = distance > joint.max_offset_m ? joint.max_offset_m / distance : 1;
    applyPosition(joint, joint.position.map((value, axis) => value + offset[axis] * factor));
    render({values: true});
  }

  async function open(job) {
    if (!job || !viewer?.ready(job)) return;
    close();
    const request = {id: job.id, key: rigKey(job), controller: new AbortController()};
    draft = request;
    panel.hidden = false;
    form.hidden = reload.hidden = true;
    closeButton.disabled = false;
    onVisibility(true);
    $('rigRefinementTitle').focus({preventScroll: true});
    message('Loading the rig…');
    try {
      const data = await api(`/api/jobs/${encodeURIComponent(job.id)}/rig-refinement`, {
        cache: 'no-store', signal: request.controller.signal,
      });
      if (draft !== request) return;
      if (!data.available) throw Error(data.reason || 'This model has no editable humanoid rig.');
      const joints = new Map(data.joints.map(joint => [String(joint.id), {...joint, id: String(joint.id)}]));
      const preview = data.preview ?? {};
      if (!joints.size || ![...joints.values()].some(joint => joint.editable)) throw Error('No editable joints were found.');
      if (!viewer.open(job, [...joints.values()])) throw Error('The 3D preview and the saved rig do not match. Reload the model and try again.');
      const groups = new Map();
      for (const joint of joints.values()) {
        const group = groupOf(joint);
        if (!groups.has(group)) {
          const item = document.createElement('optgroup');
          item.label = group;
          groups.set(group, item);
        }
        const option = new Option(jointLabel(joint), joint.id);
        option.title = joint.name;
        option.disabled = !joint.editable;
        groups.get(group).append(option);
      }
      jointField.replaceChildren(...groups.values());
      const firstElbow = [preview.left_elbow, preview.right_elbow].map(String).find(id => joints.get(id)?.editable);
      jointField.value = firstElbow ?? [...joints.values()].find(joint => joint.editable).id;
      const derived = (data.derived_joints ?? []).map(joint => ({...joint, id: String(joint.id), anchors: joint.anchors.map(String)}))
        .filter(joint => joints.has(joint.id) && joint.anchors.every(id => joints.has(id)));
      Object.assign(request, {joints, preview, derived, revision: data.revision, edits: new Map(), original: false});
      clipNote.textContent = data.clip_count ? `The copy keeps ${data.clip_count} existing ${data.clip_count === 1 ? 'clip' : 'clips'}. Review them after moving joints.`
        : 'Save the adjusted rest pose as a new model in your collection.';
      bend.value = '0';
      form.hidden = false;
      message();
      render({values: true});
    } catch (error) {
      if (draft !== request) return;
      viewer?.close();
      message(error.message, 'error');
      reload.hidden = false;
    }
  }

  openButton.onclick = () => { if (!openButton.disabled) void open(getJob()); };
  closeButton.onclick = () => {close(); onClose(); openButton.focus();};
  reload.onclick = () => { void open(getJob()); };
  jointField.onchange = () => render({values: true});
  before.onclick = () => {draft.original = true; render({values: true});};
  after.onclick = () => {draft.original = false; render({values: true});};
  bend.oninput = () => render({values: true});
  reset.onclick = () => {draft.edits.delete(jointField.value); render({values: true});};
  resetAll.onclick = () => {draft.edits.clear(); render({values: true});};

  positionInputs.forEach((input, axis) => {
    input.oninput = () => {
      const joint = draft.joints.get(jointField.value);
      const position = [...positionOf(joint, draft.edits)];
      position[axis] = input.valueAsNumber;
      const distance = Math.hypot(...difference(position, joint.position));
      if (!Number.isFinite(distance) || distance > joint.max_offset_m + 1e-9) {
        input.setAttribute('aria-invalid', 'true');
        limit.textContent = Number.isFinite(distance) ? `Stay within ${limitLabel(joint)} of the original joint.` : 'Enter a coordinate in metres.';
        limit.dataset.tone = 'error';
        invalid = true;
        render({pose: false});
        return;
      }
      input.removeAttribute('aria-invalid');
      invalid = positionInputs.some(item => item.hasAttribute('aria-invalid'));
      if (!invalid) limit.dataset.tone = '';
      applyPosition(joint, position);
      render();
    };
  });

  form.noValidate = true;
  form.onsubmit = async event => {
    event.preventDefault();
    if (!draft?.edits.size || save.disabled) return;
    const request = draft;
    const job = getJob();
    if (!job || job.id !== request.id || rigKey(job) !== request.key) return;
    saving = true;
    render();
    message('Queueing the rig copy…');
    try {
      const result = await api(`/api/jobs/${encodeURIComponent(job.id)}/rig-refinement`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({revision: request.revision, joints: [...request.edits].map(([id, position]) => ({id, position}))}),
      });
      if (draft === request) {close(); onClose();}
      pendingCopy = result.id;
      $('animationNotice').textContent = 'Rig copy queued.';
      await startJob(result.id);
    } catch (error) {
      if (draft !== request) return;
      message(error.message, 'error');
      reload.hidden = false;
    } finally {
      saving = false;
      render();
    }
  };

  return {
    close,
    sync(job, available, canEdit) {
      if (job && job.id === pendingCopy && job.state === 'done') {
        pendingCopy = null;
        $('animationNotice').textContent = 'Rig copy saved.';
      }
      openButton.hidden = !available;
      openButton.disabled = !canEdit || !viewer?.ready(job);
      if (!draft) return false;
      if (!available || job?.id !== draft.id) {close(); return false;}
      if (draft.key !== rigKey(job) || job.state !== 'done') {
        draft.controller.abort();
        draft.joints = null;
        viewer?.close();
        form.hidden = true;
        reload.hidden = false;
        reload.disabled = job.state !== 'done';
        message('The source changed. Reload the rig to use its current version.', 'error');
      } else if (!form.hidden) render({pose: false});
      else reload.disabled = false;
      return true;
    },
  };
}

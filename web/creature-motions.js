import {createCreaturePresetGallery} from './creature-preset-gallery.js?v=creature-centaur';

const quadrupedWalk = 'quadruped_walk';
const quadrupedTrot = 'quadruped_trot';
const trialMotions = new Set(['quadruped_alert', 'quadruped_walk_stop', 'bird_glide', 'bird_flap_glide', 'dragon_flap_glide', 'centaur_walk',
  'serpent_straight', 'serpent_slither', 'jellyfish_pulse', 'jellyfish_turn', 'fish_swim', 'hexapod_walk']);
const fixedCycles = new Map([['quadruped_alert', 1], ['bird_glide', 1], ['bird_flap_glide', 3], ['dragon_flap_glide', 3], ['jellyfish_turn', 2]]);
const creatureFamilies = new Map([
  ['quadruped', {id: 'quadruped', label: 'Quadruped', firstMotion: quadrupedWalk}],
  ['bird', {id: 'bird', label: 'Bird', firstMotion: 'bird_flight'}],
  ['centaur', {id: 'centaur', label: 'Centaur', firstMotion: 'centaur_walk'}],
  ['dragon', {id: 'dragon', label: 'Dragon', firstMotion: 'dragon_flap_glide'}],
  ['serpentine', {id: 'serpentine', label: 'Serpentine', firstMotion: 'serpent_straight'}],
  ['jellyfish', {id: 'jellyfish', label: 'Jellyfish', firstMotion: 'jellyfish_pulse'}],
  ['fish', {id: 'fish', label: 'Fish', firstMotion: 'fish_swim'}],
  ['hexapod', {id: 'hexapod', label: 'Six-legged insect', firstMotion: 'hexapod_walk'}],
]);

export function detectedCreatureFamily(report) {
  return report?.status === 'detected' ? creatureFamilies.get(report.family) : undefined;
}

export function createCreatureMotions({api, canEdit, apply, onCapabilitiesChanged, previewViewer}) {
  const $ = id => document.getElementById(id);
  const panel = $('creatureMotionPanel');
  const settings = $('creatureMotionSettings');
  const form = $('creatureMotionForm');
  const fields = $('creatureMotionFields');
  const status = $('creatureMotionPanelNotice');
  const retry = $('creatureMotionReload');
  const selector = $('creatureMotionKind');
  const name = $('creatureMotionName');
  const submit = $('creatureMotionAdd');
  const swimFields = $('creatureMotionSwimFields');
  const duration = form.elements.namedItem('duration_s');
  const cycles = form.elements.namedItem('cycles');
  const timingHint = $('creatureMotionTimingHint');
  const trialPanel = $('creatureMotionTrial');
  const trialCancel = $('creatureTrialCancel');
  const trialAdd = $('creatureTrialAdd');
  const trialStatus = $('creatureTrialStatus');
  const commonFields = ['duration_s', 'amplitude', 'cycles'];
  const swimmingFields = ['phase_lag', 'travel_m'];
  const presetFields = [...commonFields, ...swimmingFields];
  const edited = new Set();
  let target = null, eligible = false, options = null, modelVersion = null, loading = null, submitting = null, chosenPreset = null, trial = null;
  const gallery = createCreaturePresetGallery({api, usePreset, openSettings});

  function chosen() {
    return options?.motions.find(motion => motion.id === selector.value);
  }

  function supportsMotions() {
    return eligible && options && options.available !== false && options.rig_supported !== false;
  }

  function previewsMotion(motion) {
    return motion && (typeof motion.preview_available === 'boolean' || trialMotions.has(motion.id));
  }

  function canTry(motion) {
    return previewsMotion(motion) && (motion.preview_available ?? motion.available);
  }

  function canSave(motion) {
    return options?.creation_available !== false && motion?.available;
  }

  function saveReason(motion) {
    return motion.reason || options?.creation_reason || 'The selected rig does not support this motion.';
  }

  function canConfigure() {
    return supportsMotions() && canEdit(target) && !submitting && !loading && Boolean(options.revision);
  }

  function syncControls() {
    const motion = chosen();
    const blocked = !target || !canEdit(target) || Boolean(submitting || loading);
    const swim = motion?.id === 'swim';
    const fixed = motion?.fixed_cycles ?? fixedCycles.has(motion?.id);
    fields.disabled = blocked;
    swimFields.hidden = !swim;
    swimFields.disabled = !swim;
    $('creatureMotionTiming').classList.toggle('single-field', fixed);
    $('creatureMotionCyclesField').hidden = fixed;
    cycles.disabled = fixed;
    if (motion?.id === 'quadruped_walk_stop') {
      const minimum = walkStopMinimum(options, motion);
      duration.min = minimum;
      timingHint.textContent = `Allow at least ${minimum.toLocaleString('en-US')} s for walking and the final stop.`;
    } else {
      timingHint.textContent = ['bird_flap_glide','dragon_flap_glide'].includes(motion?.id) ? 'Three wingbeats, then glide.' : '';
    }
    timingHint.hidden = !timingHint.textContent;
    $('creatureMotionDescription').textContent = motion?.description || '';
    const reason = $('creatureMotionReason');
    reason.hidden = !motion || canSave(motion);
    reason.textContent = reason.hidden ? '' : saveReason(motion);
    $('creatureMotionGroundHint').hidden = !motion || !(canSave(motion) || canTry(motion))
      || ![quadrupedWalk, quadrupedTrot, 'quadruped_walk_stop', 'centaur_walk'].includes(motion.id);
    const ready = canConfigure();
    const previewReady = ready && previewViewer?.ready(target);
    const inPreview = trial && !trial.failed;
    submit.disabled = !ready || (previewsMotion(motion) ? !previewReady || !canTry(motion) || Boolean(inPreview) : !canSave(motion));
    submit.querySelector('span').textContent = previewsMotion(motion) ? 'Try on my model' : submitting ? 'Adding motion…' : 'Add motion';
    submit.querySelector('use').setAttribute('href', `/web/icons.svg#${previewsMotion(motion) ? 'play' : 'plus'}`);
    trialAdd.disabled = !trial?.preview || !ready || !canSave(motion);
    trialCancel.disabled = Boolean(submitting);
    const family = options?.creature_family ?? target?.result?.creature_family;
    gallery.updateTarget({id: target?.id ?? null, family: family?.status === 'detected' ? family.family : '',
      motions: eligible && options && !loading ? options.motions.map(item => ({
      ...item, canTry: canTry(item), canSave: canSave(item), currentTrial: inPreview && trial.recipe.motion === item.id,
    })) : [], ready, previewReady,
      showSettings: eligible && !form.hidden});
  }

  function defaultValue(data, motion, field) {
    return motion?.defaults?.[field] ?? data?.defaults?.[field];
  }

  function walkStopMinimum(data, motion) {
    const floor = motion?.limits?.duration_s?.[0] ?? data?.limits?.duration_s?.[0] ?? 3;
    return Math.max(3, floor, (cycles.valueAsNumber || 0) * 1.25 + 0.8);
  }

  function applyPreset(data, motion) {
    for (const field of presetFields) {
      const input = form.elements.namedItem(field);
      const [min, max] = motion?.limits?.[field] ?? data?.limits?.[field] ?? [];
      if (Number.isFinite(min) && Number.isFinite(max)) {
        input.min = min;
        input.max = max;
      }
      const isFixed = field === 'cycles' && (motion?.fixed_cycles ?? fixedCycles.has(motion?.id));
      const value = isFixed ? motion?.defaults?.cycles ?? fixedCycles.get(motion?.id) : defaultValue(data, motion, field);
      if ((isFixed || !edited.has(field) || !input.validity.valid) && Number.isFinite(value)) {
        input.value = value;
        edited.delete(field);
      }
    }
    if (motion?.id === 'quadruped_walk_stop') {
      duration.min = walkStopMinimum(data, motion);
      if (!duration.validity.valid) {
        duration.value = Math.max(defaultValue(data, motion, 'duration_s'), Number(duration.min));
        edited.delete('duration_s');
      }
    }
  }

  function configure(next) {
    const family = detectedCreatureFamily(next.creature_family) ?? detectedCreatureFamily(target?.result?.creature_family);
    const recommended = family?.firstMotion ?? quadrupedWalk;
    const compatible = motion => motion.available || canTry(motion);
    selector.replaceChildren(...next.motions.map(motion => new Option(
      motion.name + (compatible(motion) ? '' : ' (unavailable)'), motion.id,
    )));
    const preferred = next.motions.find(motion => motion.id === chosenPreset)
      || next.motions.find(motion => motion.id === recommended && compatible(motion))
      || next.motions.find(motion => motion.id === next.defaults?.motion && compatible(motion))
      || next.motions.find(compatible) || next.motions[0];
    selector.value = preferred?.id || '';
    applyPreset(next, preferred);
    form.hidden = !next.motions.length;
  }

  async function load(version) {
    if (!target) return;
    loading?.controller.abort();
    const request = {id: target.id, controller: new AbortController()};
    loading = request;
    modelVersion = version;
    retry.hidden = true;
    status.textContent = 'Checking the selected rig…';
    syncControls();
    try {
      const data = await api(`/api/jobs/${encodeURIComponent(request.id)}/creature-motions`, {
        cache: 'no-store', signal: request.controller.signal,
      });
      if (loading !== request) return;
      if (!Array.isArray(data.motions)) throw Error('Creature motion options are unavailable.');
      configure(data);
      options = data;
      if (trial?.preview && trial.recipe.revision !== data.revision) cancelPreview();
      if (data.available === false || data.rig_supported === false || !data.motions.some(motion => motion.available || canTry(motion))) {
        status.textContent = data.reason || 'This rig has no compatible creature motions.';
      } else {
        status.textContent = data.creation_available === false ? data.creation_reason || 'Motion creation is unavailable.' : '';
      }
    } catch (error) {
      if (loading !== request) return;
      form.hidden = true;
      status.textContent = error.message;
      retry.hidden = false;
    } finally {
      if (loading === request) {
        loading = null;
        syncControls();
        onCapabilitiesChanged?.(request.id);
      }
    }
  }

  function selectPreset() {
    cancelPreview();
    chosenPreset = selector.value;
    applyPreset(options, chosen());
    syncControls();
  }

  function openSettings() {
    settings.scrollIntoView({block: 'start'});
    selector.focus({preventScroll: true});
  }

  function usePreset(id, trigger) {
    if (!canConfigure() || !options.motions.some(motion => motion.id === id && (canTry(motion) || canSave(motion)))) return;
    selector.value = id;
    selectPreset();
    if (canTry(chosen())) void beginTrial(trigger);
    else openSettings();
  }

  function cancelPreview(restoreFocus = false) {
    if (!trial) return;
    const {controller, trigger} = trial;
    trial = null;
    controller.abort();
    previewViewer.stop();
    trialPanel.hidden = true;
    if (restoreFocus) {
      syncControls();
      if (trigger?.isConnected && !trigger.disabled && !trigger.hidden) trigger.focus();
      else if (!settings.hidden) openSettings();
    }
  }

  function describeTrial(message, error = false) {
    trialStatus.textContent = message;
    trialStatus.toggleAttribute('data-error', error);
  }

  function motionRecipe(motion) {
    const recipe = {revision: options.revision, motion: motion.id};
    if (name.value.trim()) recipe.name = name.value.trim();
    const parameters = motion.id === 'swim' ? [...commonFields, ...swimmingFields] : commonFields;
    for (const field of parameters) recipe[field] = form.elements.namedItem(field).valueAsNumber;
    return recipe;
  }

  async function beginTrial(trigger) {
    const job = target, motion = chosen();
    if (panel.hidden || !canConfigure() || !canTry(motion) || !previewViewer?.ready(job)) return;
    if (!form.checkValidity()) {
      openSettings();
      form.reportValidity();
      return;
    }
    const recipe = motionRecipe(motion);
    cancelPreview();
    const request = {job, recipe, trigger, controller: new AbortController()};
    trial = request;
    $('creatureTrialName').textContent = recipe.name || motion.name;
    describeTrial('Preparing preview…');
    trialAdd.hidden = true;
    trialPanel.hidden = false;
    previewViewer.reveal();
    trialCancel.focus({preventScroll: true});
    syncControls();
    try {
      const preview = await api(`/api/jobs/${encodeURIComponent(job.id)}/creature-motions/preview`, {
        method: 'POST', cache: 'no-store', signal: request.controller.signal,
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(recipe),
      });
      if (trial !== request) return;
      if (preview.revision !== recipe.revision || preview.motion !== recipe.motion || typeof preview.loop !== 'boolean') {
        throw Error('This preview is out of date. Try the motion again.');
      }
      previewViewer.start(job, preview);
      request.preview = preview;
      $('creatureTrialName').textContent = preview.name || motion.name;
      describeTrial(`Unsaved preview · ${preview.loop ? 'Loop' : 'Plays once'}${canSave(motion) ? '' : ` · ${saveReason(motion)}`}`);
      trialAdd.hidden = false;
    } catch (error) {
      if (trial !== request) return;
      request.failed = true;
      describeTrial(error.message, true);
      if (error.status === 409) void load(modelVersion);
    } finally {
      if (trial === request) syncControls();
    }
  }

  async function applyRecipe(job, recipe, currentTrial = null) {
    submitting = job.id;
    retry.hidden = true;
    if (currentTrial) describeTrial('Adding motion…');
    syncControls();
    try {
      const result = await apply(job, recipe);
      if (target?.id === job.id && !result.ok) {
        if (currentTrial && trial === currentTrial) describeTrial(result.error || 'The motion could not be added.', true);
        retry.hidden = false;
        if (result.status === 409 && currentTrial && trial === currentTrial) {
          currentTrial.preview = null;
          currentTrial.failed = true;
          previewViewer.stop();
          void load(modelVersion);
        }
      }
    } catch (error) {
      if (target?.id === job.id) {
        status.textContent = error.message;
        if (currentTrial && trial === currentTrial) describeTrial(error.message, true);
        retry.hidden = false;
      }
    } finally {
      if (submitting === job.id) submitting = null;
      syncControls();
    }
  }

  selector.onchange = selectPreset;
  for (const field of presetFields) {
    const input = form.elements.namedItem(field);
    input.addEventListener('input', () => {
      if (input.valueAsNumber === defaultValue(options, chosen(), field)) edited.delete(field);
      else edited.add(field);
      cancelPreview();
      syncControls();
    });
  }
  name.addEventListener('input', () => {cancelPreview();syncControls();});
  retry.onclick = () => {cancelPreview();void load(modelVersion);};
  form.onsubmit = event => {
    event.preventDefault();
    if (panel.hidden || !target || submit.disabled || !form.reportValidity()) return;
    const motion = chosen();
    if (previewsMotion(motion)) void beginTrial(submit);
    else void applyRecipe(target, motionRecipe(motion));
  };
  trialCancel.onclick = () => cancelPreview(true);
  trialPanel.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !submitting) {
      event.preventDefault();
      cancelPreview(true);
    }
  });
  trialAdd.onclick = () => {
    if (trial?.preview && trial.job.id === target?.id && !trialAdd.disabled && trial.recipe.revision === options?.revision) {
      void applyRecipe(target, trial.recipe, trial);
    }
  };

  return {
    cancelPreview() {cancelPreview();},
    inspected(job) {
      return job?.id === target?.id && modelVersion !== null && !loading;
    },
    family(job) {
      return job?.id === target?.id ? options?.creature_family : null;
    },
    update(job, visible, inspect = false, canShowSettings = false) {
      const version = JSON.stringify([job?.media?.animation_revision, job?.result?.revision]);
      if (!visible || !canShowSettings || target?.id !== job?.id || version !== modelVersion) cancelPreview();
      panel.hidden = !visible;
      eligible = canShowSettings;
      settings.hidden = !eligible;
      gallery.setVisible(visible);
      if (target?.id !== job?.id) {
        loading?.controller.abort();
        form.reset();
        edited.clear();
        chosenPreset = null;
        form.hidden = true;
        retry.hidden = true;
        status.textContent = '';
        selector.replaceChildren();
        options = modelVersion = loading = null;
      }
      target = job;
      if (!job || (!(visible && eligible) && !inspect)) {
        syncControls();
        return;
      }
      if (job.state === 'done' && submitting !== job.id && version !== modelVersion) void load(version);
      syncControls();
    },
  };
}

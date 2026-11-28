import {createCreaturePresetGallery} from './creature-preset-gallery.js?v=creature-presets';

const quadrupedWalk = 'quadruped_walk';
const quadrupedTrot = 'quadruped_trot';
const creatureFamilies = new Map([
  ['quadruped', {id: 'quadruped', label: 'Quadruped', firstMotion: quadrupedWalk}],
  ['bird', {id: 'bird', label: 'Bird', firstMotion: 'bird_flight'}],
]);

export function detectedCreatureFamily(report) {
  return report?.status === 'detected' ? creatureFamilies.get(report.family) : undefined;
}

export function createCreatureMotions({api, canEdit, apply, onCapabilitiesChanged}) {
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
  const commonFields = ['duration_s', 'amplitude', 'cycles'];
  const swimmingFields = ['phase_lag', 'travel_m'];
  const presetFields = [...commonFields, ...swimmingFields];
  const edited = new Set();
  let target = null, eligible = false, options = null, modelVersion = null, loading = null, submitting = null, chosenPreset = null;
  const gallery = createCreaturePresetGallery({api, usePreset, openSettings});

  function chosen() {
    return options?.motions.find(motion => motion.id === selector.value);
  }

  function supportsMotions() {
    return eligible && options && options.available !== false && options.rig_supported !== false
      && options.creation_available !== false;
  }

  function canConfigure() {
    return supportsMotions() && canEdit(target) && !submitting && !loading && Boolean(options.revision);
  }

  function syncControls() {
    const motion = chosen();
    const blocked = !target || !canEdit(target) || Boolean(submitting || loading);
    const swim = motion?.id === 'swim';
    fields.disabled = blocked;
    swimFields.hidden = !swim;
    swimFields.disabled = !swim;
    $('creatureMotionDescription').textContent = motion?.description || '';
    const reason = $('creatureMotionReason');
    reason.hidden = !motion || motion.available;
    reason.textContent = reason.hidden ? '' : motion.reason || 'The selected rig does not support this motion.';
    $('creatureMotionGroundHint').hidden = !motion?.available || ![quadrupedWalk, quadrupedTrot].includes(motion.id);
    const ready = canConfigure();
    submit.disabled = !ready || !motion?.available;
    submit.querySelector('span').textContent = submitting ? 'Adding motion…' : 'Add motion';
    gallery.updateTarget({motions: supportsMotions() && !loading ? options.motions : [], ready,
      showSettings: eligible && !form.hidden});
  }

  function defaultValue(data, motion, field) {
    return motion?.defaults?.[field] ?? data?.defaults?.[field];
  }

  function applyPreset(data, motion) {
    for (const field of presetFields) {
      const input = form.elements.namedItem(field);
      const [min, max] = data?.limits?.[field] || [];
      if (Number.isFinite(min) && Number.isFinite(max)) {
        input.min = min;
        input.max = max;
      }
      const value = defaultValue(data, motion, field);
      if ((!edited.has(field) || !input.validity.valid) && Number.isFinite(value)) {
        input.value = value;
        edited.delete(field);
      }
    }
  }

  function configure(next) {
    const family = detectedCreatureFamily(next.creature_family) ?? detectedCreatureFamily(target?.result?.creature_family);
    const recommended = family?.firstMotion ?? quadrupedWalk;
    selector.replaceChildren(...next.motions.map(motion => new Option(
      motion.name + (motion.available ? '' : ' (unavailable)'), motion.id,
    )));
    const preferred = next.motions.find(motion => motion.id === chosenPreset)
      || next.motions.find(motion => motion.id === recommended && motion.available)
      || next.motions.find(motion => motion.id === next.defaults?.motion && motion.available)
      || next.motions.find(motion => motion.available) || next.motions[0];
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
      if (data.available === false || data.rig_supported === false || !data.motions.some(motion => motion.available)) {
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
    chosenPreset = selector.value;
    applyPreset(options, chosen());
    syncControls();
  }

  function openSettings() {
    settings.scrollIntoView({block: 'start'});
    selector.focus({preventScroll: true});
  }

  function usePreset(id) {
    if (!canConfigure() || !options.motions.some(motion => motion.id === id && motion.available)) return;
    selector.value = id;
    selectPreset();
    openSettings();
  }

  selector.onchange = selectPreset;
  for (const field of presetFields) {
    const input = form.elements.namedItem(field);
    input.addEventListener('input', () => {
      if (input.valueAsNumber === defaultValue(options, chosen(), field)) edited.delete(field);
      else edited.add(field);
    });
  }
  retry.onclick = () => load(modelVersion);
  form.onsubmit = async event => {
    event.preventDefault();
    if (panel.hidden || !target || submit.disabled || !form.reportValidity()) return;
    const job = target;
    const motion = chosen();
    const recipe = {revision: options.revision, motion: motion.id};
    if (name.value.trim()) recipe.name = name.value.trim();
    const parameters = motion.id === 'swim' ? [...commonFields, ...swimmingFields] : commonFields;
    for (const field of parameters) recipe[field] = form.elements.namedItem(field).valueAsNumber;
    submitting = job.id;
    retry.hidden = true;
    syncControls();
    try {
      const result = await apply(job, recipe);
      if (target?.id === job.id && !result.ok) retry.hidden = false;
    } catch (error) {
      if (target?.id === job.id) {
        status.textContent = error.message;
        retry.hidden = false;
      }
    } finally {
      if (submitting === job.id) submitting = null;
      syncControls();
    }
  };

  return {
    inspected(job) {
      return job?.id === target?.id && modelVersion !== null && !loading;
    },
    family(job) {
      return job?.id === target?.id ? options?.creature_family : null;
    },
    update(job, visible, inspect = false, canShowSettings = false) {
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
      const version = JSON.stringify([job.media?.animation_revision, job.result?.revision]);
      if (job.state === 'done' && submitting !== job.id && version !== modelVersion) void load(version);
      syncControls();
    },
  };
}

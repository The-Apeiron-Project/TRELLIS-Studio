import {icon} from './card-menu.js?v=2.6.1';
import {createPersonalMotionPreviews} from './personal-animation-previews.js?v=creature-body-presets';

export function createCreaturePresetGallery({api, usePreset, openSettings}) {
  const $ = id => document.getElementById(id);
  const host = $('creaturePresetCards'), filter = $('creaturePresetFilter'), status = $('creaturePresetGalleryStatus');
  const retry = $('creaturePresetGalleryRetry'), settings = $('creaturePresetOpenSettings');
  const cards = new Map();
  let presets = null, previews = null, loading = false, visible = false;
  let capabilities = new Map(), canUse = false, canPreview = false;
  let modelId = null, suggestedFamily = '', manualFilter = false;

  function text(tag, className, content) {
    const element = document.createElement(tag);
    element.className = className;
    element.textContent = content;
    return element;
  }

  function addCard(preset) {
    const card = text('article', 'animation-card creature-preset-card', '');
    card.dataset.preset = preset.id;
    const preview = text('div', 'motion-preview personal-motion-preview creature-preset-preview', '');
    const heading = text('h3', '', preset.name);
    const duration = Number(preset.duration_s);
    const label = [preset.family_label, duration > 0 ? `${duration.toLocaleString('en-US')} s` : null,
      preset.loop === false ? 'Plays once' : null].filter(Boolean).join(' · ');
    const details = text('div', 'creature-preset-details', '');
    details.append(heading, text('span', 'creature-preset-meta', label), text('p', '', preset.description || ''));
    const use = text('button', 'secondary creature-preset-use', '');
    const useLabel = text('span', '', 'Use preset');
    const reason = text('p', 'creature-preset-reason', '');
    use.type = 'button';
    use.append(icon('motion'), useLabel);
    use.onclick = () => usePreset(preset.id, use);
    card.append(preview, details, use, reason);
    host.append(card);
    let release;
    if (preset.preview_url) {
      previews ??= createPersonalMotionPreviews({landscape: true});
      release = previews.attach(preview, preset);
    } else {
      preview.dataset.error = 'Preview unavailable';
    }
    cards.set(preset.id, {card, preset, use, useLabel, reason, release});
  }

  function updateActions() {
    for (const [id, {preset, use, useLabel, reason}] of cards) {
      const motion = capabilities.get(id);
      const tryOnModel = motion?.canTry;
      const supported = tryOnModel || motion?.canSave;
      const label = tryOnModel ? 'Try on my model' : 'Use preset';
      use.hidden = !supported;
      use.disabled = tryOnModel ? !canPreview || motion.currentTrial : !canUse;
      useLabel.textContent = label;
      use.setAttribute('aria-label', `${label}: ${preset.name}`);
      use.querySelector('use').setAttribute('href', `/web/icons.svg#${tryOnModel ? 'play' : 'motion'}`);
      reason.hidden = !capabilities.size || supported;
      reason.textContent = reason.hidden ? '' : preset.family_label
        ? `Requires a compatible ${preset.family_label.toLowerCase()} rig.` : 'Requires a compatible rig.';
    }
  }

  function render() {
    if (!presets) return;
    const shown = presets.filter(preset => !filter.value || preset.family === filter.value);
    for (const [id, entry] of cards) {
      if (shown.some(preset => preset.id === id)) continue;
      entry.release?.();
      entry.card.remove();
      cards.delete(id);
    }
    for (const preset of shown) if (!cards.has(preset.id)) addCard(preset);
    host.append(...shown.map(preset => cards.get(preset.id).card));
    previews?.setActive(visible);
    updateActions();
  }

  function applySuggestedFilter() {
    if (!presets || manualFilter) return false;
    const value = [...filter.options].some(option => option.value === suggestedFamily) ? suggestedFamily : '';
    if (filter.value === value) return false;
    filter.value = value;
    return true;
  }

  async function load() {
    if (loading) return;
    loading = true;
    retry.hidden = true;
    status.textContent = 'Loading preset previews…';
    try {
      const data = await api('/api/creature-presets');
      if (!Array.isArray(data.presets)) throw Error();
      presets = data.presets;
      const families = new Map(presets.map(preset => [preset.family, preset.family_label]));
      filter.replaceChildren(new Option('All types', ''), ...[...families].map(([family, label]) => new Option(label, family)));
      filter.disabled = !families.size;
      status.textContent = presets.length ? '' : 'No preset previews are available.';
      applySuggestedFilter();
      render();
    } catch {
      status.textContent = 'Preset previews could not be loaded.';
      retry.hidden = false;
    } finally {
      loading = false;
    }
  }

  filter.onchange = () => {manualFilter = true;render();};
  retry.onclick = load;
  settings.onclick = openSettings;

  return {
    setVisible(value) {
      const opened = value && !visible;
      visible = value;
      previews?.setActive(visible);
      if (opened && !presets) void load();
    },
    updateTarget({id, family, motions, ready, previewReady, showSettings}) {
      if (modelId !== id) {
        modelId = id;
        manualFilter = false;
      }
      suggestedFamily = family;
      capabilities = new Map(motions.map(motion => [motion.id, motion]));
      canUse = ready;
      canPreview = previewReady;
      settings.hidden = !showSettings;
      if (applySuggestedFilter()) render();
      else updateActions();
    },
  };
}

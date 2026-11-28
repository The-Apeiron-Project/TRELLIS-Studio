import {createCapture} from './collection-preview-capture.js';

async function post(name, body, headers = {}) {
  const reply = await fetch(`result/${name}`, {method: 'POST', body, headers});
  if (!reply.ok) throw new Error('The renderer could not return its result.');
}

async function readReference(signal) {
  // Older running servers only expose the GLB and the two thumbnail modules.
  const source = document.querySelector('meta[name="collection-reference"]')?.content;
  if (!source) return null;
  try {
    const ref = await fetch(source, {signal});
    if (ref.status !== 200) return null;
    const bitmap = await createImageBitmap(await ref.blob());
    try {
      const canvas = document.createElement('canvas');
      canvas.width = bitmap.width;
      canvas.height = bitmap.height;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(bitmap, 0, 0);
      return ctx.getImageData(0, 0, canvas.width, canvas.height);
    } finally { bitmap.close(); }
  } catch (error) {
    signal.throwIfAborted();
    console.warn('Could not read the optional Collection reference.', error);
    return null;
  }
}

let capture;
try {
  const signal = AbortSignal.timeout(45000);
  const model = await fetch('model.glb', {signal});
  if (!model.ok) throw new Error('The GLB could not be read.');
  capture = createCapture();
  const reference = await readReference(signal);
  const {textured, neutral, frontYaw} = await capture.render(await model.arrayBuffer(), signal, reference);
  await post('textured', textured, frontYaw == null ? {} : {'X-Front-Yaw': String(frontYaw)});
  await post('clay', neutral);
} catch (error) {
  await post('error', String(error.message || error).slice(0, 1000));
} finally {
  capture?.dispose();
}

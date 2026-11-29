"""Local, optional UniMate CUDA bridge for Studio on Windows/WSL."""

from functools import lru_cache
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from types import SimpleNamespace

import numpy as np

from generated_animation_runtime import linux_path
from generated_motion import append_clip, verify_preservation, write_glb
from glb_data import read as read_glb
from studio_import import validate_glb
from studio_workspace import read, write
from unimate_rig import anatomy, encode, rest_rig, unweighted_root_prefix


CONFIG = 'runtime/unimate/local.json'
RUNTIME = 'runtime/unimate'
MOTION = 'models/unimate/unimate_uniml3d_f60_v3'
ENCODER = 'models/unimate/flan-t5-base'
UPSTREAM = 'b78c7807df7cf4231d4e67f8d0ece29c5e11025b'
CHECKPOINT = 'checkpoints/checkpoint_step_150000.pt'
CHECKPOINT_SHA = 'f991ddd87262c251f4681d18297a6163ab4f139daa28c86d5ef0a66771df7bc6'
TEXT_SHA = '1dfb70afdcedceb9f9fae2f9b68e004ad934361fb35b9b2bd50b45ea90790fc8'
ENCODER_REVISION = '7bcac572ce56db69c1ea7c8af255c5d7c9672fc2'
MODEL_FILES = {
    f'{MOTION}/{CHECKPOINT}': (1185836040, CHECKPOINT_SHA),
    f'{MOTION}/config.json': (3530, '1ffbd379d3667de7d701ed6f3418f1c9d1a66f35d2653776255008c07c051aaa'),
    f'{MOTION}/dataset_stats.npy': (950, '0ff2b9ef3ea9a15b024ab0670e55f659478251501e5596f9011d5bca4cf67773'),
    f'{ENCODER}/model.safetensors': (990345061, TEXT_SHA),
    f'{ENCODER}/config.json': (1404, '7c1853dbfa0e4aac093eb109a358b6ab25fe86b7c15185a91322f0ed26f0f940'),
    f'{ENCODER}/tokenizer_config.json': (2537, '4c55124402e4ce48c7125d04b9af152a125eda9e7c80829f8f99f2ec69f3f68d'),
    f'{ENCODER}/special_tokens_map.json': (2201, '5c87151ef0f72a99d1f766a4c418bd2a1f90aaa30a8e22fe5eca9641daebb64f'),
    f'{ENCODER}/spiece.model': (791656, 'd60acb128cf7b7f2536e8f38a5b18a05535c9e14c7a355904270e15b0945ea86'),
    f'{ENCODER}/tokenizer.json': (2424064, 'fe2ebbbbde2985be723e0ce18217853e4020c5e9d35bd07be2c27ab9d3ead57a'),
}
BOARD_LIMIT_MIB = 11450
MAX_SOURCE_BYTES = 512 * 1024**2
FRAMES, FPS = 60, 30
LABEL = 'UniMate v3 (local CUDA)'
FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def installation_root(root):
    """Resolve the administrator-selected Studio installation holding the UniMate component."""
    override = os.environ.get('TRELLIS_UNIMATE_HOME')
    if not override:
        return Path(root)
    location = Path(override)
    if not location.is_absolute():
        raise ValueError('TRELLIS_UNIMATE_HOME must be an absolute Studio installation path.')
    return location


def load_config(root):
    root = installation_root(root)
    local = read(root / CONFIG, {})
    if not isinstance(local, dict) or local.get('enabled') is not True or local.get('source_revision') != UPSTREAM:
        raise ValueError('The optional local UniMate runtime is disabled or has not been installed.')
    distro = local.get('distribution')
    if os.name != 'nt' or not shutil.which('wsl.exe') or not isinstance(distro, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', distro):
        raise ValueError('UniMate requires the configured Windows WSL CUDA runtime.')
    for key in ('python', 'site', 'state', 'library'):
        value = local.get(key)
        if (not isinstance(value, str) or not PurePosixPath(value).is_absolute() or ':' in value
                or '..' in PurePosixPath(value).parts or any(ord(c) < 32 for c in value)):
            raise ValueError('The UniMate runtime needs valid local Linux paths.')
    timeout = local.get('timeout_seconds', 300)
    if type(timeout) is not int or not 60 <= timeout <= 900:
        raise ValueError('The UniMate runtime timeout is invalid.')
    for path, (size, _) in MODEL_FILES.items():
        if (root / path).stat().st_size != size:
            raise ValueError('A pinned UniMate model file is missing or incomplete.')
    for path in ('UniMate/unimate/inference/sample.py', 'Motion/Animation.py', 'CLIP/clip/__init__.py'):
        if not (root / RUNTIME / path).is_file():
            raise ValueError('The pinned UniMate runtime source is unavailable.')
    return {**local, 'timeout_seconds': timeout, 'runtime': linux_path(root / RUNTIME),
            'exp_dir': linux_path(root / MOTION), 'checkpoint': linux_path(root / MOTION / CHECKPOINT),
            'encoder': linux_path(root / ENCODER), 'encoder_revision': ENCODER_REVISION,
            'board_limit_mib': BOARD_LIMIT_MIB}


def public_status(root):
    status = dict(backend='CUDA', label=LABEL, engine='unimate', experimental=True, frames=FRAMES, fps=FPS,
                  duration=FRAMES / FPS)
    try:
        load_config(root)
    except (OSError, ValueError, TypeError):
        message = 'An administrator must enable the local UniMate CUDA component and its verified model files.'
        return {**status, 'ready': False, 'reason': message, 'message': message}
    message = 'UniMate generates a short experimental motion on supported rigs. Review the result before applying it.'
    return {**status, 'ready': True, 'message': message}


def target_options(model_path, model_result):
    try:
        model_path = Path(model_path)
        if model_path.is_symlink() or model_path.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError('The UniMate source exceeds the local preview size limit.')
        plan = anatomy(validate_glb(model_path), model_result)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, np.linalg.LinAlgError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and not any(c in str(exc) for c in ('/', '\\')) else None
        return {'ready': False, 'family': 'unknown', 'reason': reason or 'This rig cannot be verified for UniMate.'}
    return {'ready': True, 'family': plan['family'], 'reason': '', 'joint_count': plan['joint_count']}


@lru_cache(maxsize=16)
def fingerprint(path, _size, _mtime_ns):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_models(root):
    root = installation_root(root)
    for relative, (_, expected) in MODEL_FILES.items():
        path = root / relative
        stat = path.stat()
        if fingerprint(path, stat.st_size, stat.st_mtime_ns) != expected:
            raise ValueError('A pinned UniMate model file has changed. Verify the local installation.')


def command(root, folder, config, *, cancel=False):
    args = ['wsl.exe', '-d', config['distribution'], '--exec', 'python3',
            linux_path(root / 'unimate_runner.py'), linux_path(folder)]
    return [*args, '--cancel'] if cancel else args


def stop_runtime(root, folder):
    """Stop only the process group owned by this job, including Blender helpers."""
    root, folder = Path(root), Path(folder)
    cancel = folder / '.unimate/cancel'
    if cancel.parent.is_dir():
        try:
            cancel.touch(exist_ok=True)
        except OSError:
            pass
    if not (folder / 'unimate-process.json').is_file():
        return
    try:
        config = read(folder / 'unimate-runtime.json')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', config['distribution']):
            return
        subprocess.run(command(root, folder, config, cancel=True), timeout=12, capture_output=True, creationflags=FLAGS)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass


def checked_manifest(manifest):
    if not isinstance(manifest, dict):
        raise ValueError('UniMate needs a generation request.')
    prompt, seed, name = (manifest.get(k) for k in ('prompt', 'seed', 'clip_name'))
    if not isinstance(prompt, str) or not 3 <= len(prompt.strip()) <= len(prompt) <= 1000 or '\x00' in prompt:
        raise ValueError('Enter a prompt between 3 and 1000 characters.')
    if type(seed) is not int or not 0 <= seed <= 2**31 - 1:
        raise ValueError('The seed is out of range.')
    if not isinstance(name, str) or not name.strip() or len(name) > 200 or any(ord(c) < 32 for c in name):
        raise ValueError('The generated clip needs a valid name.')
    if manifest.get('frames', FRAMES) != FRAMES or manifest.get('fps', FPS) != FPS:
        raise ValueError('UniMate generates 60 poses at 30 fps.')
    return prompt, seed, name


def generate(root, folder):
    root, folder = Path(root).resolve(), Path(folder).resolve()
    config = load_config(root)
    prompt, seed, clip_name = checked_manifest(read(folder / 'manifest.json'))
    source = folder / 'source.glb'
    output = folder / 'candidate.glb'
    scratch = folder / '.unimate'
    if source.is_symlink() or output.exists() or scratch.exists():
        raise ValueError('UniMate requires a fresh local generation directory.')
    if source.stat().st_size > MAX_SOURCE_BYTES:
        raise ValueError('The UniMate source exceeds the local preview size limit.')
    model_result = read(folder / 'source-result.json', {})
    before, binary = read_glb(source)
    plan = anatomy(before, model_result)
    if plan['family'] != 'humanoid':
        from quadruped_walk import rest_surface
        names, _, world, _ = rest_rig(before)
        rig = SimpleNamespace(joints=list(names), world=world)
        plan = anatomy(before, model_result, surface_points=rest_surface(rig, before, binary))
    if any(clip.get('name') == clip_name for clip in before.get('animations', [])):
        raise ValueError('The rig already contains a clip with this name.')

    verify_models(root)
    scratch.mkdir()
    write(folder / 'unimate-runtime.json', config)
    allowed_prefix = unweighted_root_prefix(before, binary)
    write(scratch / 'annotation.json', {**plan['annotation'], 'allowed_root_prefix': allowed_prefix})
    rest = copy.deepcopy(before)
    rest.pop('animations', None)
    write_glb(scratch / 'rest.glb', rest, binary)
    write(folder / 'status.json', dict(state='running', stage='Preparing the rest rig for UniMate', progress=12))
    try:
        with (folder / 'unimate.log').open('w', encoding='utf-8') as log:
            result = subprocess.run(command(root, folder, config), timeout=config['timeout_seconds'] + 20,
                                    stdout=log, stderr=subprocess.STDOUT, creationflags=FLAGS)
        if result.returncode != 0:
            receipt = read(folder / 'unimate-telemetry.json', {})
            reason = receipt.get('failure')
            message = {'busy': 'Another UniMate job is using the local GPU.',
                       'headroom': 'There is not enough free GPU memory for UniMate.',
                       'board_limit': 'UniMate stopped at the configured 12 GiB GPU limit.',
                       'telemetry': 'UniMate stopped because fresh GPU memory readings were unavailable.',
                       'cancelled': 'The UniMate job was cancelled.',
                       'timeout': 'UniMate exceeded its time limit.',
                       'shape': 'The prepared skeleton does not match the original rig.'}.get(reason)
            raise ValueError(message or 'The local UniMate runtime could not generate this motion.')
    except subprocess.TimeoutExpired as exc:
        raise ValueError('UniMate exceeded its time limit.') from exc
    finally:
        if (folder / 'unimate-process.json').is_file():
            stop_runtime(root, folder)

    write(folder / 'status.json', dict(state='running', stage='Transferring the generated clip to the original rig', progress=92))
    receipt = read(folder / 'unimate-telemetry.json')
    if ((scratch / 'cancel').is_file() or receipt.get('status') != 'ok'
            or receipt.get('board_peak_mib', BOARD_LIMIT_MIB) >= BOARD_LIMIT_MIB
            or receipt.get('seed') != seed or receipt.get('prompt') != prompt):
        raise ValueError('The UniMate measurement could not be verified.')
    # This pickled conditioning is generated locally by the pinned preprocessor from our job snapshot.
    condition = np.load(scratch / 'rig/cond.npy', allow_pickle=True).item()['studio_rig']
    raw = np.load(scratch / 'motion.npy', allow_pickle=False)
    rotations, bone, translation, report = encode(before, raw, condition, allowed_prefix)
    provenance = dict(engine='unimate', model='UniMate v3', runtime='WSL CUDA', source_revision=UPSTREAM,
                      model_sha256=CHECKPOINT_SHA, text_encoder_sha256=TEXT_SHA, seed=seed, prompt=prompt,
                      duration=FRAMES / FPS, frames=FRAMES, fps=FPS, sampler='dopri5', guidance=3.0,
                      animation_id=folder.name, family=plan['family'], license='CC BY-NC 4.0',
                      board_total_mib=receipt['board_total_mib'], board_peak_mib=receipt['board_peak_mib'],
                      pytorch_peak_reserved_mib=receipt['pytorch_peak_reserved_mib'], elapsed_s=receipt['elapsed_s'])
    document = rest
    if before.get('animations'):
        document['animations'] = list(before['animations'])
    buffer = bytearray(binary)
    times = (np.arange(FRAMES) / FPS).astype('<f4')
    append_clip(document, buffer, clip_name, times, rotations, translation, bone, {'trellis_unimate': provenance})
    temporary = scratch / 'candidate.glb'
    write_glb(temporary, document, buffer)
    after, new_binary = read_glb(temporary)
    report['preservation'] = verify_preservation(before, binary, after, new_binary)
    write(folder / 'unimate-transfer.json', report)
    temporary.replace(output)
    return output, provenance

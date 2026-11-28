"""Verify and provision an offline UniMate package overlay under WSL2."""

import argparse
import csv
from email.parser import BytesParser
import fcntl
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from kimodo_install_common import atomic_json, verified


STATE = Path.home() / '.local/share/trellis-studio/unimate-v3'


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def version(value):
    return tuple(int(part) for part in value.split('.'))


def gpu(policy):
    if platform.machine() not in ('x86_64', 'AMD64') or not Path('/dev/dxg').exists():
        raise RuntimeError('An initialized x86_64 WSL2 distribution with Windows NVIDIA support is required.')
    query = ['nvidia-smi', '--query-gpu=name,compute_cap,memory.total,driver_version',
             '--format=csv,noheader,nounits']
    result = subprocess.run(query, check=True, capture_output=True, text=True, timeout=10)
    rows = list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))
    if len(rows) != 1:
        raise RuntimeError('This UniMate package requires one NVIDIA device visible to WSL for its VRAM guard.')
    (name, compute, memory, driver), = rows
    if (compute not in policy['compute_capabilities'] or int(memory) < policy['minimum_vram_mib']
            or version(driver) < version(policy['minimum_driver_version'])):
        raise RuntimeError('The first WSL CUDA device does not meet the supported UniMate GPU and driver profile.')
    return dict(name=name, compute=compute, memory_mib=int(memory), driver=driver)


def has_overlay(site, deps):
    if not site.is_dir():
        return False
    available = {}
    for folder in site.glob('*.dist-info'):
        with (folder / 'METADATA').open('rb') as stream:
            record = BytesParser().parse(stream, headersonly=True)
        name = record['Name'].lower().replace('_', '-')
        available[name] = record['Version']
    return all(available.get(item['name']) == item['version'] for item in deps['wheels'])


def base_candidates(root):
    script = root / 'UniRig/runtime.sh'
    result = subprocess.run(
        ['bash', '-c', 'source "$1" >/dev/null && printf "%s\\n" "$UNIRIG_ENV"', 'unimate', str(script)],
        check=False, capture_output=True, text=True, timeout=25,
    )
    selected = result.stdout.strip().splitlines()
    if result.returncode == 0 and selected:
        yield Path(selected[-1])
    # A source Studio installation and a packaged Workshop can share an
    # already verified base without copying its interpreter or Torch wheels.
    yield Path.home() / '.local/share/trellis-unirig'
    yield Path.home() / '.local/share/trellis-unirig-setup'


def environment(base):
    return {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1', 'CUDA_VISIBLE_DEVICES': '0',
            'LD_LIBRARY_PATH': str(base / 'runtime/usr/lib/x86_64-linux-gnu') + ':/usr/lib/wsl/lib',
            'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1', 'HF_HUB_DISABLE_TELEMETRY': '1',
            'TORCH_FORCE_WEIGHTS_ONLY_LOAD': '1', 'OMP_NUM_THREADS': '4', 'MKL_NUM_THREADS': '4'}


def probe(root, request):
    hardware = gpu(request['hardware'])
    main_version = request['manifest_id'][:16]
    sites = [STATE / 'sites' / main_version, STATE / 'site']
    site = next((path for path in sites if has_overlay(path, request['deps'])), None)
    for base in dict.fromkeys(base_candidates(root)):
        python = base / 'venv/bin/python'
        uv = base / 'tools/uv'
        if not python.is_file() or not uv.is_file():
            continue
        process = subprocess.run([str(python), '-B', str(Path(__file__).resolve()), '--cuda-probe'],
                                 check=False, capture_output=True, env=environment(base), timeout=80)
        if process.returncode == 0:
            return dict(ok=True, base_ready=True, site_ready=site is not None, site=str(site or sites[0]),
                        base=str(base), gpu=hardware)
        print('An existing Studio CUDA environment did not pass the Python/CUDA probe.', flush=True)
    return dict(ok=True, base_ready=False, site_ready=site is not None, site=str(site or sites[0]), gpu=hardware)


def cuda_probe():
    import bpy
    import torch
    import torchvision
    import transformers

    if (sys.version_info[:2] != (3, 11) or torch.__version__ != '2.5.1+cu124'
            or torchvision.__version__ != '0.20.1+cu124' or torch.version.cuda != '12.4'
            or bpy.app.version[:2] != (4, 2) or transformers.__version__ != '4.51.3'):
        raise RuntimeError('The shared Studio CUDA Python stack does not match the UniMate profile.')
    tensor = torch.arange(8, device='cuda', dtype=torch.float32)
    if (tensor * tensor).sum().item() != 140:
        raise RuntimeError('The CUDA kernel test returned an unexpected result.')
    torch.cuda.synchronize()


def prepare_site(base, site, deps, wheels):
    if has_overlay(site, deps):
        print('Verified existing UniMate Python package versions.', flush=True)
        return
    if site.exists():
        raise RuntimeError('The pre-existing UniMate dependency directory was preserved. Its packages differ.')
    site.parent.mkdir(parents=True, exist_ok=True)
    paths = [wheels / entry['filename'] for entry in deps['wheels']]
    if not all(verified(path, entry) for path, entry in zip(paths, deps['wheels'], strict=True)):
        raise RuntimeError('The offline package group failed SHA-256 verification.')
    with TemporaryDirectory(prefix='.unimate-wheels-', dir=site.parent) as temporary:
        staged = Path(temporary) / 'site'
        subprocess.run([str(base / 'tools/uv'), '--no-cache', 'pip', 'install', '--offline', '--no-index', '--no-deps',
                        '--link-mode', 'copy', '--python', str(base / 'venv/bin/python'), '--target', str(staged),
                        *map(str, paths)], check=True, env=environment(base), timeout=240)
        if not has_overlay(staged, deps):
            raise RuntimeError('The installed Python package group failed version verification.')
        staged.rename(site)


def smoke(root):
    import numpy as np
    import torch
    import transformers
    from data_process.rig_preprocess.pipeline import preprocess
    from unimate.inference.sample import _load_checkpoint
    from unimate.models.factory import create_model
    from unimate.configs.schema import MainConfig

    assert callable(preprocess)
    model_root = root / 'models/unimate'
    text_model = model_root / 'flan-t5-base'
    sampler = model_root / 'unimate_uniml3d_f60_v3'
    tokenizer = transformers.AutoTokenizer.from_pretrained(str(text_model), local_files_only=True)
    encoder = transformers.T5EncoderModel.from_pretrained(str(text_model), local_files_only=True).eval()
    with torch.inference_mode():
        encoded = encoder(**tokenizer('An animal walks.', return_tensors='pt')).last_hidden_state
        if not torch.isfinite(encoded).all().item():
            raise RuntimeError('The FLAN-T5 encoder did not produce a finite embedding.')
    config = MainConfig.from_json(str(sampler / 'config.json'))
    if config.dataset.max_motion_length != 60 or config.dataset.max_joints != 71:
        raise RuntimeError('The UniMate weights do not match the Studio sampling profile.')
    model = create_model(dataset_config=config.dataset, model_config=config.model)
    _load_checkpoint(model, str(sampler / 'checkpoints/checkpoint_step_150000.pt'), config)
    # Keep the inference model on CPU for setup. A kernel separately verifies
    # the compatible shared CUDA stack using only an eight-value tensor.
    if not np.isfinite(float(next(model.parameters()).detach().float().square().mean())):
        raise RuntimeError('The UniMate motion checkpoint failed to load.')
    cuda_probe()
    print('Verified offline FLAN-T5 encoding, UniMate EMA weights and a CUDA kernel.', flush=True)


def prepare(root, request):
    configured = request['preflight']
    base, site = Path(configured['base']), Path(configured['site'])
    runtime = root / 'runtime/unimate'
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / 'cuda.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Wait for the current UniMate task to finish before repairing this component.') from error
        prepare_site(base, site, request['deps'], Path(request['wheels']))
        env = environment(base)
        python_path = [str(site), *(str(runtime / name) for name in ('UniMate', 'Motion', 'CLIP'))]
        env.update(PYTHONPATH=':'.join(python_path), HF_HOME=str(STATE / 'hf-home'), WANDB_MODE='disabled')
        python = base / 'venv/bin/python'
        with TemporaryDirectory(prefix='.unimate-smoke-', dir=STATE) as temporary:
            env['MPLCONFIGDIR'] = temporary
            subprocess.run([str(python), '-B', str(Path(__file__).resolve()), '--smoke', str(root)],
                           check=True, env=env, cwd=runtime / 'UniMate', timeout=240)
    return dict(ok=True, smoke=True, noncommercial_license_accepted=True, manifest_id=request['manifest_id'],
                runtime=dict(python=str(python), site=str(site), state=str(STATE),
                             library=str(base / 'runtime/usr/lib/x86_64-linux-gnu')),
                gpu=configured['gpu'])


def main():
    if sys.argv[1:] == ['--cuda-probe']:
        cuda_probe()
        return
    if len(sys.argv) == 3 and sys.argv[1] == '--smoke':
        smoke(Path(sys.argv[2]).resolve())
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('request', type=Path)
    parser.add_argument('receipt', type=Path)
    parser.add_argument('mode', choices=('probe', 'prepare'))
    args = parser.parse_args()
    root, request = args.root.resolve(), read(args.request)
    result = probe(root, request) if args.mode == 'probe' else prepare(root, request)
    atomic_json(args.receipt, result)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('UniMate WSL: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

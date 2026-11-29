"""WSL process supervision and offline inference for the pinned UniMate runtime."""

import csv
from contextlib import ExitStack
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time


QUERY = ['nvidia-smi', '--query-gpu=timestamp,memory.total,memory.used,memory.free',
         '--format=csv,noheader,nounits', '-i', '0', '-lms', '100']
FRESH_SECONDS = 4.
MARKER = 'unimate-process.json'


def save(path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


class TelemetryError(ValueError):
    """VRAM headroom cannot be established from a fresh sample."""


def gpu_readings(resources):
    """Keep one WSL probe alive and consume every complete sample, including buffered peaks."""
    try:
        devices = subprocess.check_output(['nvidia-smi', '--query-gpu=index', '--format=csv,noheader,nounits'],
                                          timeout=FRESH_SECONDS, text=True)
        if devices.split() != ['0']:
            raise TelemetryError('UniMate requires a single visible NVIDIA device.')
        started = time.monotonic()
        probe = subprocess.Popen(QUERY, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=0)
        resources.enter_context(probe)
        resources.callback(probe.kill)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TelemetryError('Could not start the VRAM probe.') from exc
    pending = bytearray()
    deadline = started + FRESH_SECONDS
    first_stamp = previous = None
    try:
        while True:
            wait = deadline - time.monotonic()
            if wait <= 0:
                raise TelemetryError('No fresh VRAM sample within four seconds.')
            end = pending.find(b'\n')
            if end < 0:
                if len(pending) > 256:
                    raise TelemetryError('Invalid VRAM sample.')
                if not select.select([probe.stdout], [], [], wait)[0]:
                    raise TelemetryError('No fresh VRAM sample within four seconds.')
                chunk = os.read(probe.stdout.fileno(), 4096)
                if not chunk:
                    raise TelemetryError('VRAM probe ended unexpectedly.')
                pending.extend(chunk)
                continue
            line = pending[:end].decode('ascii')
            del pending[:end + 1]
            timestamp, total, used, free = (field.strip() for field in line.split(','))
            stamp = datetime.strptime(timestamp, '%Y/%m/%d %H:%M:%S.%f')
            total, used, free = int(total), int(used), int(free)
            if total <= 0 or not (0 <= used <= total and 0 <= free <= total):
                raise TelemetryError('Invalid VRAM counters.')
            if previous is not None and stamp <= previous:
                raise TelemetryError('VRAM sample timestamp did not advance.')
            if first_stamp is None:
                first_stamp = stamp
            previous = stamp
            # The first sample cannot predate probe startup. This conservative clock
            # mapping works across Windows/WSL time zones and rejects delayed pipe data.
            sample_time = started + (stamp - first_stamp).total_seconds()
            now = time.monotonic()
            if sample_time > now + .25 or now - sample_time >= FRESH_SECONDS:
                raise TelemetryError('VRAM probe returned a stale or discontinuous timestamp.')
            deadline = min(sample_time, now) + FRESH_SECONDS
            yield sample_time, (total, used, free)
    except TelemetryError:
        raise
    except (OSError, ValueError) as exc:
        raise TelemetryError('Could not read a valid VRAM sample.') from exc


def identity(pid):
    # /proc stat field 22 is process start time. The comm field can contain spaces.
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return fields[19]


def stop(folder):
    try:
        here = Path(__file__).resolve()
        marker = load(folder / MARKER)
        pid = marker['pid']
        if type(pid) is not int or pid <= 1 or identity(pid) != marker['start_time']:
            return
        args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        if (bytes(here) not in args or bytes(folder) not in args or b'--child' not in args
                or os.getpgid(pid) != pid):
            return
        kill_group(pid)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return


def kill_group(pid):
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(15):
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(.10)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def runtime_environment(config, scratch):
    runtime, state = Path(config['runtime']), Path(config['state'])
    env = os.environ.copy()
    cache = state / 'hf-home'
    base = cache / 'hub/models--google--flan-t5-base'
    snapshot = base / 'snapshots' / config['encoder_revision']
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    if snapshot.is_symlink() and os.readlink(snapshot) != config['encoder']:
        snapshot.unlink()
    if not snapshot.is_symlink():
        snapshot.symlink_to(config['encoder'], target_is_directory=True)
    (base / 'refs').mkdir(exist_ok=True)
    (base / 'refs/main').write_text(config['encoder_revision'], encoding='utf-8')
    env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1', PYTHONUNBUFFERED='1',
               PYTHONPATH=':'.join([config['site'], *(str(runtime / name) for name in ('UniMate', 'Motion', 'CLIP'))]),
               LD_LIBRARY_PATH=':'.join([config['library'], '/usr/lib/wsl/lib']),
               HF_HOME=str(cache), HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
               TORCH_FORCE_WEIGHTS_ONLY_LOAD='1', WANDB_MODE='disabled', CUDA_VISIBLE_DEVICES='0',
               MPLCONFIGDIR=str(scratch / 'mpl'), OMP_NUM_THREADS='4', MKL_NUM_THREADS='4', OPENBLAS_NUM_THREADS='4')
    return env


def supervise(folder):
    config = load(folder / 'unimate-runtime.json')
    manifest = load(folder / 'manifest.json')
    state = Path(config['state'])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = folder / MARKER
    receipt = folder / 'unimate-telemetry.json'
    report = {'status': 'error', 'prompt': manifest['prompt'], 'seed': manifest['seed'],
              'board_limit_mib': config['board_limit_mib'], 'failure': None}
    started = time.monotonic()
    process = None
    probes = ExitStack()
    readings = gpu_readings(probes)
    try:
        with (state / 'cuda.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                report['failure'] = 'busy'
                return 1
            try:
                scratch = folder / '.unimate'
                if (scratch / 'cancel').is_file():
                    report['failure'] = 'cancelled'
                    return 1
                _, (total, used, free) = next(readings)
                board_limit = min(config['board_limit_mib'], total - 256)
                cap = min(7350, free - 768, board_limit - used - 768)
                report.update(board_total_mib=total, board_baseline_mib=used, board_peak_mib=used,
                              pytorch_cap_mib=cap, board_limit_mib=board_limit)
                if cap < 800:
                    report['failure'] = 'headroom'
                    return 1
                env = runtime_environment(config, scratch)
                arguments = [config['python'], '-B', str(Path(__file__).resolve()), str(folder), '--child', str(cap)]
                process = subprocess.Popen(arguments, start_new_session=True, stdin=subprocess.PIPE, env=env,
                                           cwd=Path(config['runtime']) / 'UniMate')
                save(marker, {'pid': process.pid, 'start_time': identity(process.pid)})
                samples = 0
                with (scratch / 'vram.csv').open('w', newline='', encoding='utf-8') as stream:
                    writer = csv.writer(stream)
                    writer.writerow(['elapsed_s', 'memory_total_mib', 'memory_used_mib', 'memory_free_mib'])
                    finished_at = None
                    while True:
                        if (scratch / 'cancel').is_file():
                            report['failure'] = 'cancelled'
                            return 1
                        if time.monotonic() - started > config['timeout_seconds']:
                            report['failure'] = 'timeout'
                            return 1
                        if finished_at is None and process.poll() is not None:
                            finished_at = time.monotonic()
                        sampled_at, reading = next(readings)
                        writer.writerow([round(time.monotonic() - started, 3), *reading])
                        samples += 1
                        report['nvidia_samples'] = samples
                        report['board_peak_mib'] = max(report['board_peak_mib'], reading[1])
                        if reading[1] >= board_limit:
                            report['failure'] = 'board_limit'
                            return 1
                        if finished_at is not None and sampled_at >= finished_at:
                            break
                if process.returncode:
                    reason = (scratch / 'failure.txt')
                    report['failure'] = reason.read_text(encoding='utf-8').strip() if reason.is_file() else 'runtime'
                    return 1
                report.update(load(scratch / 'torch-result.json'))
                if samples < 2:
                    report['failure'] = 'telemetry'
                    return 1
                report['status'] = 'ok'
                return 0
            finally:
                if process is not None:
                    if process.poll() is None:
                        kill_group(process.pid)
                    process.stdin.close()
                    process.wait(timeout=4)
    except TelemetryError as exc:
        print(f'UniMate VRAM monitoring stopped: {exc}', file=sys.stderr)
        report['failure'] = 'telemetry'
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'UniMate supervision failed: {exc}', file=sys.stderr)
        report['failure'] = report['failure'] or 'runtime'
        return 1
    finally:
        readings.close()
        probes.close()
        marker.unlink(missing_ok=True)
        report['elapsed_s'] = round(time.monotonic() - started, 3)
        save(receipt, report)


def child(folder, cap):
    # The wrapper holds a pipe open. Its loss also stops this group if Windows
    # terminates WSL before the explicit cancel handler can be reached.
    def lifeline():
        os.read(0, 1)
        os.killpg(os.getpgrp(), signal.SIGKILL)

    threading.Thread(target=lifeline, daemon=True).start()
    import numpy as np
    from data_process.rig_preprocess import pipeline

    config = load(folder / 'unimate-runtime.json')
    manifest = load(folder / 'manifest.json')
    scratch = folder / '.unimate'
    rig = scratch / 'rig'
    annotation = scratch / 'annotation.json'
    original_annotation = load(annotation)
    loader = pipeline.load_annotation

    def preserve_known_roots(path, names, positions):
        retained = set(names)
        joints = original_annotation['joints']
        allowed = original_annotation['allowed_root_prefix']
        source = {joint['raw'] for joint in joints}
        omitted = source - retained
        if retained - source or omitted != set(allowed[:len(omitted)]):
            raise ValueError('The prepared skeleton dropped or changed a required joint.')
        if not omitted:
            return loader(path, names, positions)
        # The prepared hips now serve as model-space root. Studio retains the
        # untouched controllers and applies the translation to its actual root.
        kept = [dict(joint) for joint in joints if joint['raw'] in retained]
        root = next(joint for joint in kept if joint['raw'] == names[0])
        root['label'] = 'Hips'
        adjusted = scratch / 'annotation-prepared.json'
        save(adjusted, {**original_annotation, 'joints': kept})
        return loader(str(adjusted), names, positions)

    pipeline.load_annotation = preserve_known_roots
    try:
        result = pipeline.preprocess([str(scratch / 'rest.glb')], str(rig), profile='general', name='studio_rig',
                                     exp_dir=config['exp_dir'], annotation=str(annotation), preview=False)
        if not result['model_joint_limit']['fits']:
            raise ValueError('The prepared rig exceeds the model joint limit.')
    except ValueError:
        (scratch / 'failure.txt').write_text('shape', encoding='utf-8')
        raise
    finally:
        pipeline.load_annotation = loader

    import torch
    from unimate.inference.sample import InferenceArgs, main as sample

    save(folder / 'status.json', dict(state='running', stage='Generating motion on CUDA', progress=45))
    device = torch.cuda.get_device_properties(0)
    mib = 1024**2
    torch.cuda.set_per_process_memory_fraction(min(cap * mib / device.total_memory, 1.), 0)
    torch.cuda.reset_peak_memory_stats(0)
    output = scratch / 'native'
    start = time.monotonic()
    sample(InferenceArgs(exp_dir=config['exp_dir'], model_path=config['checkpoint'], seed=manifest['seed'],
                         asset=(str(rig),), prompt=(manifest['prompt'],), output_dir=str(output),
                         batch_size=1, only_save_motion=True))
    torch.cuda.synchronize()
    motion, = sorted((output / 'motions').glob('*.npy'))
    raw = np.load(motion, allow_pickle=False)
    if raw.shape != (60, result['n_joints'], 12) or not np.isfinite(raw).all():
        (scratch / 'failure.txt').write_text('shape', encoding='utf-8')
        raise ValueError('Invalid native UniMate motion shape.')
    motion.replace(scratch / 'motion.npy')
    save(scratch / 'torch-result.json', dict(device=device.name, torch=torch.__version__, cuda=torch.version.cuda,
                                             frames=60, fps=30, sampling_s=round(time.monotonic()-start, 3),
                                             pytorch_peak_allocated_mib=round(torch.cuda.max_memory_allocated(0) / mib, 3),
                                             pytorch_peak_reserved_mib=round(torch.cuda.max_memory_reserved(0) / mib, 3)))


def main():
    folder = Path(sys.argv[1]).resolve()
    if sys.argv[2:] == ['--cancel']:
        stop(folder)
        return 0
    if len(sys.argv) == 4 and sys.argv[2] == '--child':
        child(folder, int(sys.argv[3]))
        return 0
    return supervise(folder)


if __name__ == '__main__':
    raise SystemExit(main())

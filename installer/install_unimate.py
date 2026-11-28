"""Provision the optional local UniMate CUDA component on Windows with WSL2."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from kimodo_install_common import atomic_json, child, extract, fetch, lock, manifest_digest, tree_inventory, verified


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = Path(__file__).resolve().parent
MANAGED_BY = 'trellis-studio-unimate-installer-v1'
FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def linux_path(path):
    match = re.fullmatch(r'([A-Za-z]):[\\/](.*)', str(Path(path).resolve()))
    if not match:
        raise ValueError('UniMate installation requires a local Windows drive.')
    return '/mnt/' + match[1].lower() + '/' + match[2].replace('\\', '/')


def provision_file(entry, destination, *, offline):
    """Resume beside the canonical destination and rename the verified bytes."""
    if verified(destination, entry):
        print('Verified existing file: ' + destination.name, flush=True)
        return False
    if destination.exists():
        raise RuntimeError('An existing file failed verification and was preserved: ' + destination.name)
    staged = child(destination.parent, entry['sha256'] + '-' + entry['filename'])
    if not verified(staged, entry):
        if offline:
            raise RuntimeError('Offline setup needs the pinned file: ' + entry['filename'])
        staged = fetch(entry, destination.parent)
    staged.replace(destination)
    return True


def verified_checkout(path, revision):
    git = shutil.which('git')
    if not git or not (path / '.git').exists():
        return False
    args = dict(capture_output=True, text=True, timeout=15, creationflags=FLAGS)
    head = subprocess.run([git, '-C', str(path), 'rev-parse', 'HEAD'], **args)
    status = subprocess.run([git, '-C', str(path), 'status', '--porcelain', '--untracked-files=all'], **args)
    return head.returncode == 0 and status.returncode == 0 and head.stdout.strip() == revision and not status.stdout.strip()


def ensure_source(runtime, cache, entry, *, offline):
    path = child(runtime, entry['name'])
    marker, inventory = path / '.archive-sha256', path / '.archive-files.json'
    expected = None
    if path.exists():
        if verified_checkout(path, entry['revision']):
            print('Verified existing source: ' + entry['name'], flush=True)
            return False
        if not marker.is_file() or marker.read_text().strip() != entry['sha256'] or not inventory.is_file():
            raise RuntimeError('An unmanaged source directory was preserved: ' + entry['name'])
        expected = read(inventory)
        actual = tree_inventory(path)
        if actual == expected:
            print('Verified existing source: ' + entry['name'], flush=True)
            return False
        if any(expected.get(name) != value for name, value in actual.items()):
            raise RuntimeError('Changed source files were preserved: ' + entry['name'])
    archive = child(cache, entry['filename'])
    provision_file(entry, archive, offline=offline)
    if expected is None:
        extract(archive, path, entry)
    else:
        with TemporaryDirectory(prefix='.source-repair-', dir=runtime) as temporary:
            complete = Path(temporary) / entry['name']
            extract(archive, complete, entry)
            if read(complete / '.archive-files.json') != expected:
                raise RuntimeError('The existing source inventory did not match the official archive.')
            for name in expected.keys() - actual.keys():
                target = child(path, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                with (complete / name).open('rb') as incoming, target.open('xb') as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
    archive.unlink(missing_ok=True)
    return True


def wsl(distribution, *args):
    return ['wsl.exe', '-d', distribution, '--exec', *args]


def run(args, *, timeout):
    subprocess.run(args, check=True, timeout=timeout, creationflags=FLAGS)


def bridge(distribution, root, request, receipt, mode):
    helper = linux_path(INSTALLER / 'unimate_install_linux.py')
    args = wsl(distribution, 'python3', '-B', helper, linux_path(root), linux_path(request), linux_path(receipt), mode)
    run(args, timeout=600 if mode == 'prepare' else 120)
    result = read(receipt)
    if not isinstance(result, dict) or not result.get('ok'):
        raise RuntimeError('UniMate WSL readiness was not verified.')
    return result


def install(root, distribution, accept, *, offline=False):
    root = Path(root).resolve()
    if not root.is_dir() or not (root / 'app.py').is_file():
        raise ValueError('Choose an existing TRELLIS Studio installation.')
    if not accept:
        raise ValueError('Read the UniMate and FLAN-T5 model terms, then pass --accept-model-licenses.')
    if (os.name != 'nt' or platform.machine().lower() not in ('amd64', 'x86_64') or not shutil.which('wsl.exe')
            or not isinstance(distribution, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', distribution)):
        raise ValueError('Choose an initialized Windows x64 WSL2 distribution with --distribution.')
    manifest = read(INSTALLER / 'unimate-manifest.json')
    deps = read(INSTALLER / 'requirements-unimate.lock.json')
    runtime = child(root, 'runtime/unimate')
    local = child(runtime, 'local.json')
    with lock(child(runtime, '.install.lock')):
        previous = read(local) if local.is_file() else {}
        if not isinstance(previous, dict) or previous and previous.get('source_revision') != manifest['source_revision']:
            raise RuntimeError('The existing UniMate configuration was preserved. It points to a different engine version.')
        if previous.get('distribution', distribution) != distribution:
            raise RuntimeError('The existing UniMate configuration uses a different WSL distribution and was preserved.')
        with TemporaryDirectory(prefix='.setup-', dir=runtime) as temporary:
            files = Path(temporary)
            request, response = files / 'request.json', files / 'response.json'
            manifest_id = manifest_digest({'manifest': manifest, 'dependencies': deps})
            options = {'hardware': manifest['hardware'], 'deps': deps, 'manifest_id': manifest_id,
                       'encoder_revision': manifest['encoder_revision']}
            atomic_json(request, options)
            preflight = bridge(distribution, root, request, response, 'probe')
            if not preflight.get('base_ready'):
                if offline:
                    raise RuntimeError('Offline setup requires the compatible UniRig CUDA packages already installed.')
                source = child(root, 'installer/install_unirig.sh')
                print('Preparing the shared Studio CUDA packages without downloading UniRig models.', flush=True)
                run(wsl(distribution, 'env', 'UV_LINK_MODE=copy', 'bash', linux_path(source), '--packages-only'),
                    timeout=5400)
                preflight = bridge(distribution, root, request, response, 'probe')
                if not preflight.get('base_ready'):
                    raise RuntimeError('The compatible UniRig CUDA and Blender Python packages did not pass the probe.')
            repaired = []
            for entry in manifest['models']:
                filename = child(root, 'models/unimate/' + entry['path'])
                if provision_file(entry, filename, offline=offline):
                    repaired.append(entry['path'])
            cache = child(runtime, '.artifacts')
            for entry in manifest['sources']:
                if ensure_source(runtime, cache, entry, offline=offline):
                    repaired.append(entry['name'])
            wheels = child(runtime, '.artifacts/wheels')
            if not preflight.get('site_ready'):
                for entry in deps['wheels']:
                    provision_file(entry, child(wheels, entry['filename']), offline=offline)
            atomic_json(request, {**options, 'preflight': preflight, 'wheels': linux_path(wheels)})
            result = bridge(distribution, root, request, response, 'prepare')
            if result.get('manifest_id') != manifest_id or not result.get('smoke'):
                raise RuntimeError('The UniMate runtime did not return a matching model load receipt.')
            config = dict(result['runtime'], enabled=previous.get('enabled', True), distribution=distribution,
                          source_revision=manifest['source_revision'], managed_by=MANAGED_BY,
                          manifest_id=manifest_id, license=manifest['license'])
            if 'timeout_seconds' in previous:
                config['timeout_seconds'] = previous['timeout_seconds']
            result['repaired_files'] = repaired
            atomic_json(child(runtime, 'install-receipt.json'), result)
            if config != previous:
                atomic_json(local, config)
            for entry in deps['wheels']:
                child(wheels, entry['filename']).unlink(missing_ok=True)
            print('Local UniMate CUDA is verified and enabled.' if config['enabled'] else
                  'Local UniMate CUDA is verified. The previous disabled setting was preserved.', flush=True)
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install-root', type=Path, default=ROOT)
    parser.add_argument('--distribution')
    parser.add_argument('--accept-model-licenses', action='store_true')
    parser.add_argument('--offline', action='store_true', help='Use verified files already present, with no downloads.')
    parser.add_argument('--plan', action='store_true', help='Describe the pinned optional component without writing files.')
    args = parser.parse_args()
    if args.plan:
        manifest = read(INSTALLER / 'unimate-manifest.json')
        deps = read(INSTALLER / 'requirements-unimate.lock.json')
        print(json.dumps(dict(model=manifest['model'], license_urls=manifest['license_urls'], hardware=manifest['hardware'],
                              model_bytes=sum(x['bytes'] for x in manifest['models']),
                              source_bytes=sum(x['bytes'] for x in manifest['sources']),
                              wheel_bytes=sum(x['bytes'] for x in deps['wheels'])), indent=2))
        return
    install(args.install_root, args.distribution, args.accept_model_licenses, offline=args.offline)


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('UniMate setup: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

"""Save a refined GLB and its companions as one prepared model."""

import hashlib
from pathlib import Path
import shutil
import sys
import traceback

from rig_refinement_api import KIND, RECIPE
from studio_workspace import ID, read, write


STAGE = '.rig-refine-stage'
REFERENCES = ('input.png', 'left.png', 'back.png', 'right.png', 'prepared.png', 'prepared-left.png',
              'prepared-back.png', 'prepared-right.png', 'conditioning.png')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def safe_file(folder, name):
    path = folder / name
    if path.resolve() != path or not path.is_file():
        raise ValueError('A source model file is missing or is no longer available.')
    return path


def source_inventory(folder):
    """Pin companion files so a queued edit cannot mix source revisions."""
    names = [name for name in (*REFERENCES, 'physics.json', 'motion-report.json', 'Collisions/collision.glb')
             if (folder / name).exists()]
    lods = []
    if (folder / 'lod-manifest.json').exists():
        manifest = read(safe_file(folder, 'lod-manifest.json'))
        levels = manifest.get('levels') if isinstance(manifest, dict) else None
        if not isinstance(levels, list) or not 1 <= len(levels) <= 5:
            raise ValueError('The prepared LOD manifest is invalid.')
        numbers = set()
        for level in levels:
            number = level.get('level') if isinstance(level, dict) else None
            if (type(number) is not int or not 0 <= number <= 4 or number in numbers
                    or level.get('file') != f'LOD{number}.glb'):
                raise ValueError('The prepared LOD manifest is invalid.')
            numbers.add(number)
            lods.append(f'LODs/LOD{number}.glb')
        names.extend(['lod-manifest.json', *lods])
    files = {}
    for name in names:
        path = safe_file(folder, name)
        files[name] = dict(bytes=path.stat().st_size, sha256=digest(path))
    return dict(model_bytes=safe_file(folder, 'model.glb').stat().st_size, lods=lods, files=files)


def discard_outputs(folder):
    stage = folder / STAGE
    if stage.is_dir() and stage.resolve() == stage:
        shutil.rmtree(stage)
    for name in ('model.glb', 'result.json', 'lod-manifest.json', 'physics.json', 'motion-report.json', *REFERENCES):
        (folder / name).unlink(missing_ok=True)
    for name in ('LODs', 'Collisions'):
        path = folder / name
        if path.is_dir() and path.resolve() == path:
            shutil.rmtree(path)


def refine_lod(source, destination, mapping, base, recipe, expected):
    from rig_refinement import inspect_rig, write_refined_rig

    lod = inspect_rig(source, mapping)
    if lod['revision'] != expected:
        raise ValueError('A prepared LOD changed. Reopen Edit rig before saving.')
    by_name = {joint['name']: joint for joint in lod['joints']}
    changes = []
    for edit in recipe['joints']:
        original = base[edit['id']]
        target = by_name.get(original['name'])
        if not target or target['semantic'] != original['semantic']:
            raise ValueError('A prepared LOD does not match the source humanoid rig.')
        offsets = [end - start for end, start in zip(edit['position'], original['position'])]
        position = [start + offset for start, offset in zip(target['position'], offsets)]
        changes.append(dict(id=target['id'], position=position))
    write_refined_rig(source, destination, dict(revision=expected, joints=changes), mapping)


def run(folder):
    from rig_refinement import inspect_rig, write_refined_rig

    settings = read(folder / 'settings.json')
    payload = read(folder / RECIPE)
    recipe, inventory = payload['recipe'], payload['inventory']
    previous = payload['result']
    mapping = previous.get('humanoid_mapping')
    parent_id = settings.get('parent_id', '')
    parent = folder.parent / parent_id
    stage = folder / STAGE

    def status(state, message, progress, **extra):
        write(folder / 'status.json', dict(state=state, stage=message, progress=progress, operation=KIND, **extra))
        print(message, flush=True)

    try:
        if not ID.fullmatch(parent_id) or parent.resolve() != parent or parent == folder:
            raise ValueError('The source model is unavailable.')
        original = safe_file(parent, 'model.glb')
        base = inspect_rig(original, mapping)
        if base['revision'] != recipe['revision']:
            raise ValueError('The source rig changed. Reopen Edit rig before saving.')
        stage.mkdir()
        status('running', 'Updating the rest pose and animation tracks', 15)
        report = write_refined_rig(original, stage / 'model.glb', recipe, mapping)
        joints = {joint['id']: joint for joint in base['joints']}
        for name, expected in inventory['files'].items():
            source = safe_file(parent, name)
            target = stage / name
            if source.stat().st_size != expected['bytes'] or digest(source) != expected['sha256']:
                raise ValueError('A source model file changed. Reopen Edit rig before saving.')
            target.parent.mkdir(exist_ok=True)
            if name in inventory['lods']:
                status('running', 'Updating the prepared detail levels', 45)
                if expected['sha256'] == recipe['revision']:
                    shutil.copy2(stage / 'model.glb', target)
                else:
                    refine_lod(source, target, mapping, joints, recipe, expected['sha256'])
            else:
                shutil.copy2(source, target)
                if digest(target) != expected['sha256']:
                    raise ValueError('A source model file changed. Reopen Edit rig before saving.')

        if digest(original) != recipe['revision']:
            raise ValueError('The source rig changed. Reopen Edit rig before saving.')
        result = dict(previous, rigged=True, rig_refinement=report)
        write(stage / 'result.json', result)
        for path in list(stage.iterdir()):
            path.replace(folder / path.name)
        status('done', 'Refined rig copy saved', 100, result=result)
        (folder / RECIPE).unlink(missing_ok=True)
    except Exception as error:
        traceback.print_exc()
        discard_outputs(folder)
        status('error', 'Rig copy could not be saved', 0,
               error=str(error) if isinstance(error, ValueError) else 'See the calculation log for details.')
        raise
    finally:
        if stage.is_dir() and stage.resolve() == stage:
            shutil.rmtree(stage)


if __name__ == '__main__':
    run(Path(sys.argv[1]).resolve())

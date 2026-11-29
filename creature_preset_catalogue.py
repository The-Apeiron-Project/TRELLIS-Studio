"""Curated creature motions and their shared, read-only previews."""

from functools import lru_cache
import math
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from creature_motion_edit import MOTIONS, ONE_SHOT_MOTIONS, validate_creature_motion_recipe
from studio_import import validate_glb


PRESETS = (
    ('quadruped_walk', 'quadruped', 'Quadruped', 'Quadruped walk'),
    ('quadruped_trot', 'quadruped', 'Quadruped', 'Quadruped trot'),
    ('quadruped_alert', 'quadruped', 'Quadruped', 'Quadruped alert'),
    ('quadruped_walk_stop', 'quadruped', 'Quadruped', 'Quadruped walk and stop'),
    ('bird_flight', 'bird', 'Bird', 'Bird flight'),
    ('bird_glide', 'bird', 'Bird', 'Bird glide'),
    ('bird_flap_glide', 'bird', 'Bird', 'Bird flap and glide'),
    ('dragon_flap_glide', 'dragon', 'Dragon', 'Dragon flap and glide'),
    ('centaur_walk', 'centaur', 'Centaur', 'Centaur walk'),
    ('swim', 'jellyfish', 'Jellyfish', 'Jellyfish swim'),
    ('jellyfish_pulse', 'jellyfish', 'Jellyfish', 'Jellyfish slow pulse'),
    ('jellyfish_turn', 'jellyfish', 'Jellyfish', 'Jellyfish turning swim'),
    ('serpentine', 'serpentine', 'Serpentine', 'Serpentine wave'),
    ('serpent_straight', 'serpentine', 'Serpentine', 'Serpent straight crawl'),
    ('serpent_slither', 'serpentine', 'Serpentine', 'Serpent S-slither'),
    ('fish_swim', 'fish', 'Fish', 'Fish swim'),
    ('hexapod_walk', 'hexapod', 'Six-legged insect', 'Hexapod tripod walk'),
)
ASSETS = {f'{family}.glb': tuple(MOTIONS[id][0] for id, group, _, _ in PRESETS if group == family)
          for _, family, _, _ in PRESETS}


def clip_duration(document, clip):
    starts, ends = [], []
    for sampler in clip['samplers']:
        accessor = document['accessors'][sampler['input']]
        start, = accessor['min']
        end, = accessor['max']
        if accessor.get('type') != 'SCALAR' or not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
            raise ValueError('Invalid preset clip timing.')
        starts.append(start)
        ends.append(end)
    return round(max(ends) - min(starts), 3)


@lru_cache(maxsize=16)
def read_preview(path, size, mtime):
    """Read the GLB descriptor once for each installed file revision."""
    document = validate_glb(path)
    assets = document.get('animations', [])
    expected = ASSETS[path.name]
    if sorted(clip.get('name', '') for clip in assets) != sorted(expected):
        raise ValueError('The preset preview does not contain the expected clips.')
    skins = document.get('skins', [])
    joints = {document['nodes'][i].get('name') for skin in skins for i in skin['joints']}
    if not joints:
        raise ValueError('The preset preview has no skin.')
    extras = document.get('asset', {}).get('extras', {})
    meta = extras.get('trellis_creature_preview', {})
    root = meta.get('preview_root')
    if root is not None and (not isinstance(root, str) or root not in joints):
        raise ValueError('The preset preview root is not a named joint.')
    if root is None:
        translated = {document['nodes'][channel['target']['node']].get('name')
                      for clip in assets for channel in clip['channels']
                      if channel['target']['path'] == 'translation'}
        if len(translated) == 1 and translated <= joints:
            root = translated.pop()
    return root, {clip['name']: clip_duration(document, clip) for clip in assets}, f'{mtime:x}-{size:x}'


def installed_preview(directory, filename):
    if filename not in ASSETS:
        return None
    path = directory / filename
    try:
        if path.resolve() != path or not path.is_file():
            return None
        stats = path.stat()
        return (path, *read_preview(path, stats.st_size, stats.st_mtime_ns))
    except (OSError, ValueError, AttributeError, IndexError, KeyError, TypeError):
        return None


def catalogue(directory, base='/api/creature-presets'):
    files = {name: installed_preview(directory, name) for name in ASSETS}
    items = []
    for id, family, family_label, name in PRESETS:
        filename = f'{family}.glb'
        clip_name, description = MOTIONS[id]
        duration = validate_creature_motion_recipe({'motion': id})['duration_s']
        entry = dict(id=id, name=name, family=family, family_label=family_label, description=description,
                     preview_url=None, clip_name=clip_name, duration_s=duration, loop=id not in ONE_SHOT_MOTIONS)
        if files[filename] is not None:
            _, root, durations, version = files[filename]
            entry.update(preview_url=f'{base}/previews/{filename}?v={version}',
                         duration_s=durations[clip_name])
            if root:
                entry['preview_root'] = root
        items.append(entry)
    return {'presets': items}


def install(app, root):
    directory = Path(root).resolve() / 'animations' / 'creature-previews'

    @app.get('/api/v1/creature-presets', tags=['Animation'], summary='Browse built-in creature motion presets')
    @app.get('/api/creature-presets', include_in_schema=False)
    def creature_presets(request: Request):
        return catalogue(directory, request.url.path)

    @app.get('/api/v1/creature-presets/previews/{filename}', include_in_schema=False)
    @app.get('/api/creature-presets/previews/{filename}', include_in_schema=False)
    def creature_preset_preview(filename: str):
        preview = installed_preview(directory, filename)
        if preview is None:
            raise HTTPException(404, 'Creature preset preview not found.')
        return FileResponse(preview[0], media_type='model/gltf-binary',
                            headers={'Cache-Control': 'public, max-age=3600'})

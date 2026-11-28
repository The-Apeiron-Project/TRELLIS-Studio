"""Studio 3 workspace services. All state is local and scoped to the library."""
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
import asyncio,copy,json,math,os,re,shutil,time,uuid
from fastapi import HTTPException,Request,UploadFile,File,Form
from fastapi.responses import FileResponse
from PIL import Image
from studio_workspace import Workspace,read,write,name,checkpoint,revisions,ID,SNAPSHOT_FILES,SNAPSHOT_DIRS,finishing_source
from generation_timings import stopped_generation
from library_actions import validate_ids
from glb_data import read as read_glb,animation_info
from generation_options import (DENSE_MASTER, DENSE_MASTER_TRIANGLES, GENERATION_PRESETS,
                                HD_RECONSTRUCTION_FINISHING, MASTER_FINISHING_METHODS, CREATE_MASTER_FINISHING_METHODS,
                                HI3D_FINISHING_METHODS, MASTER_FINISHING_TEXTURE, MASTER_FINISHING_TRIANGLES, TRIANGLE_MAX, TRIANGLE_MIN,
                                hi3d_refinement_options, options_for_job, validate_hd_reconstruction,
                                validate_hi3d_overrides, validate_post_refinement_texturing,
                                resolve_texture_method, validate_texture_method)
from generation_profiles import STANDALONE_PROFILES, COMFY_INPUT_FILES
from native_workflow_options import settings as workflow_settings, summary as workflow_summary
from pixal3d_runtime import validate_views
from reference_preparation import PREPARED_VIEWS
from rig_refinement_api import KIND as RIG_REFINEMENT, SCRIPT as RIG_REFINEMENT_WORKER
from wtivo_runtime import validate_wtivo_recipe, wtivo_capability
from hi3d_runtime import HI3D_TRIANGLE_CAP, hi3d_source_status, hi3d_status

RETRY_STATES = {'error', 'cancelled'}
RETRY_FIELDS = {'resolution', 'texture_size', 'triangles', 'height_m', 'priority',
                'mesh_mode', 'pre_simplify', 'repair_holes', 'bake_normals', 'repair_surface', 'hd_reconstruction',
                'wtivo_reconstruction', 'multiview_texture_refinement', 'texture_method', 'workflow_options'}
RETRY_FINISHING_FIELDS = ('mesh_mode', 'pre_simplify', 'repair_holes')
PREPARED_REFERENCES = (*PREPARED_VIEWS.values(), 'conditioning.png')
PRESENTATION_FILES = dict(thumbnail='thumbnail.png', capture='capture.png', turntable='turntable.webm')
LIBRARY_TURNTABLE_LIMIT = 6 * 1024**2
LIBRARY_TURNTABLE_FILE = 'library-turntable.webm'
LIBRARY_TURNTABLE_STORAGE = re.compile(r'library-turntable-[a-f0-9]{32}\.webm')
WEBM_SIGNATURE = b'\x1aE\xdf\xa3'
WEBM_DOCTYPE = b'\x42\x82\x84webm'


def presentation_directory(folder):
    target = folder / 'Presentation'
    if target.resolve().parent != folder.resolve():
        raise HTTPException(403, 'Presentation path rejected.')
    return target


def library_turntable_path(target, manifest):
    entry = manifest.get('library_turntable')
    if isinstance(entry, dict):
        filename = entry.get('file')
        if isinstance(filename, str) and LIBRARY_TURNTABLE_STORAGE.fullmatch(filename):
            path = target / filename
            if not path.is_symlink():
                return path
    return None


def save_library_turntable(target, content, recipe):
    """Publish the new revision only after its complete WebM has been written."""
    target.mkdir(exist_ok=True)
    manifest_path = target / 'presentation.json'
    manifest = read(manifest_path, {})
    previous = library_turntable_path(target, manifest)
    revision = uuid.uuid4().hex
    path = target / ('library-turntable-' + revision + '.webm')
    manifest['library_turntable'] = dict(file=path.name, revision=revision, bytes=len(content), recipe=recipe)
    try:
        path.write_bytes(content)
        write(manifest_path, manifest)
    except (OSError, ValueError):
        path.unlink(missing_ok=True)
        raise
    if previous is not None:
        try:
            previous.unlink(missing_ok=True)
        except PermissionError:
            # A range reader can still hold the previous recording on Windows.
            pass
    return manifest


class FinishingRecipe(NamedTuple):
    triangles: int
    texture_size: int
    mesh_mode: str
    repair_holes: bool
    pre_simplify: bool
    adaptive: bool
    preset: str | None
    bake_normals: bool
    repair_surface: bool
    remesh_resolution: int
    texture_sampling: str
    normal_source: str
    hd_reconstruction: bool
    wtivo_reconstruction: bool
    master_finishing: str | None
    hi3d_options: tuple[tuple[str, int | float | bool | str], ...] = ()
    retexture_after_refinement: bool = False


def cached_source_resolution(source):
    result = read(source / 'result.json', {})
    if isinstance(result, dict) and type(result.get('resolution')) is int:
        return result['resolution']
    settings = read(source / 'settings.json', {})
    if isinstance(settings, dict) and type(settings.get('resolution')) is int:
        return settings['resolution']
    return 512


def master_finishing_capability(resolution, textures, wtivo, wtivo_reason, blender, hi3d=None):
    studio = resolution >= 1024
    if wtivo and not blender:
        wtivo = False
        wtivo_reason = 'Install Blender for WTiVo HD Master Finishing or choose Studio 768.'
    methods = {
        'wtivo_1024': dict(available=wtivo, reason=wtivo_reason),
        'studio_768': dict(available=studio, reason='' if studio else 'Use a saved 1024 or 1536 source.'),
    }
    hi3d = hi3d or dict(available=False, reason='Use a saved TRELLIS.2 single-image source with its cutout.')
    methods.update({method: dict(available=hi3d['available'], reason=hi3d['reason']) for method in HI3D_FINISHING_METHODS})
    return dict(source_resolution=resolution, methods=methods,
                default_method=next((method for method in MASTER_FINISHING_METHODS if methods[method]['available']), None),
                triangle_ceiling=HI3D_TRIANGLE_CAP if hi3d['available'] and not studio else MASTER_FINISHING_TRIANGLES,
                default_texture_size=min(MASTER_FINISHING_TEXTURE, max(textures)))


def triangle_presets(record):
    asset_type = record['metadata'].get('asset_type') or record['settings'].get('asset_type')
    if asset_type == 'humanoid':
        return dict(low=6_000, medium=14_000, high=100_000, ultra=TRIANGLE_MAX)
    return dict(low=12_000, medium=28_000, high=150_000, ultra=TRIANGLE_MAX)


def finishing_source_triangles(source):
    """Read source provenance without deserializing the geometry cache."""
    try:
        result = read(source / 'result.json', {})
        count = result.get('raw_triangles') if isinstance(result, dict) else None
        if type(count) is int and count > 0:
            return count
        settings = read(source / 'settings.json')
        if not isinstance(settings, dict) or options_for_job(settings)['pre_simplify']:
            return None
        # Older exporters logged this before finishing, but after pre-simplification.
        with (source / 'generation.log').open('rb') as log:
            match = re.search(rb'^Original mesh: \d+ vertices, (\d+) faces\r?$', log.read(256 * 1024), re.MULTILINE)
        return int(match[1]) if match else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def install(app,g):
    return StudioServices(app,g)

class StudioServices:
    def __init__(self,app,g):
        self.g=g;self.output=g['OUTPUT'];self.root=g['ROOT'];self.task=None;self.face_gc=None
        default=self.root/'config'/'studio-state' if self.output==self.root/'outputs' else self.output.parent/(self.output.name+'-state')
        environment=g.get('workspace_environment',os.environ)
        self.workspace=Workspace(g.get('WORKSPACE_CONFIG',{}).get('state',environment.get('TRELLIS_STATE_DIR',str(default))))
        self.register(app)
    def queued(self,identifier):return self.workspace.pending(identifier)
    def job_folder(self,identifier):
        generated=(self.workspace.root/'generated-animations').resolve()/identifier
        if ID.fullmatch(identifier) and generated.is_dir() and generated.resolve()==generated:
            return generated
        preview=(self.workspace.root/'face-previews').resolve()/identifier
        if ID.fullmatch(identifier) and preview.is_dir() and preview.resolve()==preview:
            return preview
        return self.output/identifier
    def cancel_pending(self,identifier,folder):
        state=read(folder/'status.json',{})
        if state.get('state')!='queued' or not self.queued(identifier):return
        for entry in self.workspace.queue['items']:
            if entry['id']==identifier:entry['cancelled']=True
        self.workspace.save_queue()
        write(folder/'status.json',dict(state='cancelled',stage='Removed from generation queue',progress=0))
    async def start(self):
        # A stopped calculation cannot resume inside a GPU phase. Retain every input
        # and require an explicit retry; pending jobs can continue after Resume.
        interrupted=False
        for entry in self.workspace.queue['items']:
            folder=self.job_folder(entry['id']);state=read(folder/'status.json',{})
            if state.get('state') in ('running', 'error', 'cancelled') and read(folder/'settings.json', {}).get('source_kind') == RIG_REFINEMENT:
                from rig_refinement_worker import discard_outputs
                discard_outputs(folder)
                if state.get('state') == 'running':
                    write(folder/'status.json', dict(state='error', stage='Rig copy interrupted', progress=0,
                          error='Open Edit rig on the original model to start again.'))
                    interrupted = True
                continue
            if state.get('state') in ('running','error','cancelled') and (folder/'face-request.json').is_file():
                if read(folder/'settings.json', {}).get('source_kind') == 'face_refinement':
                    from face_refine_api import clear_copy_inputs
                    clear_copy_inputs(folder)
                    if state.get('state') == 'running':
                        write(folder/'status.json', dict(state='error',stage='Face copy interrupted',progress=0,
                              error='Open Refine face on the original model to start again.'))
                        interrupted=True
                    continue
            if state.get('state') == 'running':
                write(folder / 'status.json', stopped_generation(state, 'error', 'Interrupted · retry available',
                      error='The studio stopped during this calculation. Retry starts it from its saved recipe.'))
                interrupted = True
        if interrupted:self.workspace.queue['paused']=True;self.workspace.save_queue()
        self.face_gc=asyncio.create_task(self.expire_face_previews())
        if not self.g.get('WORKSPACE_CONFIG'):
            self.task=asyncio.create_task(self.scheduler())
    async def expire_face_previews(self):
        from face_refine_api import prune
        while True:
            async with self.g['LOCK']:
                try:
                    prune(self.g, time.time())
                except (OSError, ValueError):
                    pass
            await asyncio.sleep(600)
    async def close(self):
        if self.task:self.task.cancel()
        if self.face_gc:self.face_gc.cancel()
    async def scheduler(self):
        while True:
            await asyncio.sleep(1)
            if self.workspace.queue.get('paused'):continue
            async with self.g['LOCK']:
                if self.g.get('SHUTTING_DOWN'):continue
                process=self.g['PROCESS']
                if self.g['TERRAIN_ACTIVE'] or process is not None and process.poll() is None:continue
                for item in self.workspace.ordered():
                    folder=self.job_folder(item['id']);state=read(folder/'status.json',{})
                    if item.get('cancelled') or item.get('held') or state.get('state')!='queued':continue
                    try:
                        settings = read(folder / 'settings.json', {})
                        if not isinstance(settings, dict):
                            raise ValueError('Generation settings must be an object.')
                    except (OSError, ValueError) as error:
                        write(folder/'status.json',dict(state='error',stage='Invalid saved generation settings',
                                                        progress=0,error=str(error)))
                        continue
                    write(folder/'status.json',dict(state='running',stage='Starting queued generation',progress=1))
                    try:
                        if settings.get('generated_animation_action') in ('generate','apply'):
                            self.g['launch_worker'](folder,'generated_animation_worker.py')
                        elif settings.get('source_kind') in ('face_refine_preview', 'face_refinement'):
                            self.g['launch_worker'](folder, 'face_refine_worker.py', source_id=settings.get('parent_id'))
                        elif settings.get('source_kind') == RIG_REFINEMENT:
                            self.g['launch_worker'](folder, RIG_REFINEMENT_WORKER, source_id=settings.get('parent_id'))
                        elif settings.get('source_kind') == 'multiview_texture_refinement':
                            self.g['launch_worker'](folder, 'model_finishing_worker.py', source_id=settings.get('parent_id'))
                        elif settings.get('source_kind') == 'refinish':
                            source_id = finishing_source(folder, settings)
                            if not source_id:
                                write(folder/'status.json', dict(state='error', stage='Finishing source unavailable',
                                                                 progress=0, error='Restore the source model and its cache, then retry.'))
                                continue
                            self.g['launch_worker'](folder, 'worker.py', source_id=source_id)
                        else:
                            script = 'pixal3d_worker.py' if settings.get('engine') == 'pixal3d' else 'worker.py'
                            self.g['launch_worker'](folder, script)
                    except OSError as error:write(folder/'status.json',dict(state='error',stage='Unable to launch generation',progress=0,error=str(error)))
                    break
    def available(self,identifier):
        folder=self.g['job_path'](identifier);record=self.g['job_record'](folder);self.g['refresh_export']()
        if (not record or record['state'] != 'done' or self.g['active_job'](identifier)
                or identifier in self.g['EXPORTING']
                or record['settings'].get('creature_phase') and not self.g['prepared_output_ready'](record['settings'], record)):
            raise HTTPException(409, 'Wait for this model to finish computing or exporting.')
        return folder,record

    def finishing_model(self, identifier, available=False):
        if available:
            folder, record = self.available(identifier)
        else:
            folder = self.g['job_path'](identifier)
            record = self.g['job_record'](folder)
        if not record or record['state'] != 'done':
            raise HTTPException(409, 'Wait for this model to finish computing.')
        source_id = finishing_source(folder, record['settings'])
        if not source_id:
            raise HTTPException(409, 'This model has no reusable finishing source.')
        return folder, record, source_id

    def finishing_recipe(self, data, record, options, source_resolution):
        if isinstance(data, dict) and 'master_finishing' in data:
            method = data['master_finishing']
            hi3d = method in HI3D_FINISHING_METHODS
            allowed = {'master_finishing', 'texture_size'}
            if hi3d:
                allowed.update(('hi3d_options', 'retexture_after_refinement'))
            if method not in MASTER_FINISHING_METHODS or data.keys() - allowed:
                raise ValueError('Choose an HD Master Finishing method and texture size.')
            hi3d_options = ()
            retexture = data.get('retexture_after_refinement', False)
            if hi3d:
                overrides = validate_hi3d_overrides(data.get('hi3d_options', {}))
                hi3d_options = tuple(hi3d_refinement_options({**options, **overrides}).items())
            if not hi3d and source_resolution < 1024:
                raise ValueError('HD Master Finishing requires a saved 1024 or 1536 source.')
            textures = self.g['generation_capabilities']()[1]
            texture_size = data.get('texture_size', min(MASTER_FINISHING_TEXTURE, max(textures)))
            if type(texture_size) is not int or texture_size not in textures:
                raise ValueError('Choose a supported texture size.')
            if method == 'wtivo_1024':
                ready, reason = wtivo_capability(self.root, source_resolution)
                if not ready:
                    raise HTTPException(503, reason)
                if not self.g['find_blender']():
                    raise HTTPException(503, 'Install Blender for WTiVo HD Master Finishing or choose Studio 768.')
            if hi3d:
                folder = self.output / record['id']
                settings = record['settings']
                validate_post_refinement_texturing(retexture, preset=settings.get('preset'), resolution=source_resolution,
                                                   master_finishing=method, engine=settings.get('engine', 'trellis2'),
                                                   view_mode=settings.get('view_mode', 'single'), refinish=True)
                source_id = finishing_source(folder, settings)
                if not source_id:
                    raise ValueError('Restore the original model and its finishing cache before using Hi3D.')
                source = hi3d_source_status(self.output / source_id, source_resolution)
                if not source['available']:
                    raise ValueError(source['reason'])
                runtime = hi3d_status(self.root)
                if not runtime['available']:
                    raise HTTPException(503, runtime['reason'])
                if retexture:
                    material_runtime = self.g['detail_texturing_capability']()
                    if not material_runtime['available']:
                        raise HTTPException(503, material_runtime['reason'])
            grid = {'studio_768': 768, 'wtivo_1024': 1024, 'hi3d_512': 512, 'hi3d_1024': 1024}[method]
            ceiling = HI3D_TRIANGLE_CAP if hi3d else MASTER_FINISHING_TRIANGLES
            return FinishingRecipe(ceiling, texture_size, 'direct' if hi3d else 'remesh', method == 'studio_768',
                                   False, False, None, False, False,
                                   grid, 'trilinear', 'decoded',
                                   method == 'studio_768', method == 'wtivo_1024', method, hi3d_options, retexture)
        if not isinstance(data, dict) or set(data) - {'triangles', 'texture_size', 'mesh_mode', 'repair_holes',
                                                        'pre_simplify', 'adaptive_finishing',
                                                        'budget_preset', 'bake_normals', 'repair_surface',
                                                        'remesh_resolution', 'texture_sampling', 'normal_source',
                                                        'hd_reconstruction', 'wtivo_reconstruction'}:
            raise ValueError('Only finishing settings can be changed.')
        settings = record['settings']
        preset = data.get('budget_preset')
        hd_reconstruction = data.get('hd_reconstruction', False)
        wtivo = data.get('wtivo_reconstruction', False)
        triangles = data.get('triangles', DENSE_MASTER_TRIANGLES if hd_reconstruction or wtivo else settings['triangles'])
        if 'budget_preset' in data:
            budgets = triangle_presets(record)
            if not isinstance(preset, str) or preset not in budgets or 'triangles' in data:
                raise ValueError('Choose one triangle preset or enter a manual triangle target.')
            triangles = budgets[preset]
        texture_size = data.get('texture_size', settings['texture_size'])
        mesh_mode = data.get('mesh_mode', options['mesh_mode'])
        repair = data.get('repair_holes', options['repair_holes'])
        pre_simplify = data.get('pre_simplify', options['pre_simplify'])
        adaptive = data.get('adaptive_finishing', False)
        repair_surface = data.get('repair_surface', False)
        validate_hd_reconstruction(hd_reconstruction, resolution=source_resolution, repair_surface=repair_surface,
                                   refinish=True)
        validate_wtivo_recipe(wtivo, source_resolution, hd_reconstruction=hd_reconstruction,
                              repair_surface=repair_surface, adaptive=adaptive, budget_preset=preset)
        if wtivo:
            if set(data) & {'mesh_mode', 'pre_simplify', 'repair_holes', 'remesh_resolution'}:
                raise ValueError('WTiVo controls the reconstruction grid, pre-decimation and hole repair.')
            ready, reason = wtivo_capability(self.root, source_resolution)
            if not ready:
                raise HTTPException(503, reason)
        if hd_reconstruction and (adaptive or preset):
            raise ValueError('HD Reconstruction uses a fixed triangle ceiling. Choose a manual budget or use 1.2M.')
        bake_normals = data.get('bake_normals', preset == 'medium' and bool(self.g['find_blender']()))
        remesh_resolution = data.get('remesh_resolution', options['remesh_resolution'])
        texture_sampling = data.get('texture_sampling', options['texture_sampling'])
        normal_source = data.get('normal_source', 'decoded')
        if type(triangles) is not int or not TRIANGLE_MIN <= triangles <= TRIANGLE_MAX:
            raise ValueError(f'Choose a target of {TRIANGLE_MIN:,}–{TRIANGLE_MAX:,} triangles.')
        if type(texture_size) is not int or texture_size not in self.g['generation_capabilities']()[1]:
            raise ValueError('Choose a supported texture size.')
        if mesh_mode not in ('direct', 'remesh') or any(type(flag) is not bool for flag in
                (repair, pre_simplify, adaptive, bake_normals, repair_surface)):
            raise ValueError('Choose valid mesh finishing options.')
        if bake_normals and not self.g['find_blender']():
            raise HTTPException(503, 'Install Blender to bake detail from the master, or disable the normal map.')
        if type(remesh_resolution) is not int or remesh_resolution not in (512, 768, 1024):
            raise ValueError('Reconstruction grid ceiling: choose 512, 768 or 1024.')
        if not isinstance(texture_sampling, str) or texture_sampling not in ('trilinear', 'nearest'):
            raise ValueError('Material voxel interpolation: choose trilinear or nearest.')
        if not isinstance(normal_source, str) or normal_source not in ('decoded', 'parent'):
            raise ValueError('Normal source: choose decoded or parent.')
        if normal_source == 'parent':
            if not bake_normals:
                raise ValueError('Enable the normal map to use the selected HD parent as its donor.')
            from normal_bake import inspect_parent_normal_source
            parent = self.output / record['id']
            inspect_parent_normal_source(self.output, parent.name, finishing_source(parent, settings))
        if adaptive or preset:
            mesh_mode, repair, pre_simplify = 'direct', False, False
        if hd_reconstruction or wtivo:
            # Keep the base options so a retry can turn off HD Reconstruction.
            # The effective recipe is applied by options_for_job while enabled.
            mesh_mode = options['mesh_mode']
            repair = options['repair_holes']
            pre_simplify = options['pre_simplify']
            remesh_resolution = options['remesh_resolution']
        return FinishingRecipe(triangles, texture_size, mesh_mode, repair, pre_simplify, adaptive, preset,
                               bake_normals, repair_surface, remesh_resolution, texture_sampling, normal_source,
                               hd_reconstruction, wtivo, None)

    def create_finishing_variant(self, variant, folder, record, source_id, options, recipe):
        (triangles, texture_size, mesh_mode, repair, pre_simplify, adaptive, preset, bake_normals,
         repair_surface, remesh_resolution, texture_sampling, normal_source, hd_reconstruction, wtivo,
         master_finishing, hi3d_options, retexture) = recipe
        variant_options = {**options, **dict(hi3d_options), 'mesh_mode': mesh_mode, 'repair_holes': repair,
                           'pre_simplify': pre_simplify, 'remesh_resolution': remesh_resolution,
                           'texture_sampling': texture_sampling}
        variant.mkdir()
        settings = dict(record['settings'])
        settings.pop('keep_finishing_source', None)
        settings.pop('adaptive_finishing', None)
        settings.pop('budget_preset', None)
        settings.pop('bake_normals', None)
        settings.pop('repair_surface', None)
        settings.pop('hd_reconstruction', None)
        settings.pop('wtivo_reconstruction', None)
        settings.pop('master_finishing', None)
        settings.pop('retexture_after_refinement', None)
        settings.pop('multiview_texture_refinement', None)
        settings.pop('texture_method', None)
        for key in ('normal_source', 'normal_source_id', 'normal_source_model_sha256', 'normal_source_normalization'):
            settings.pop(key, None)
        if adaptive:
            settings['adaptive_finishing'] = True
        if preset:
            settings['budget_preset'] = preset
        if bake_normals:
            settings['bake_normals'] = True
            settings['normal_source'] = normal_source
            if normal_source == 'parent':
                from normal_bake import inspect_parent_normal_source
                donor = inspect_parent_normal_source(self.output, folder.name, source_id)
                settings.update(normal_source_id=folder.name, normal_source_model_sha256=donor['model_sha256'],
                                normal_source_normalization=donor['normalization'])
        if repair_surface:
            settings['repair_surface'] = True
        if hd_reconstruction:
            settings['hd_reconstruction'] = True
        if wtivo:
            settings['wtivo_reconstruction'] = True
        if master_finishing:
            settings['master_finishing'] = master_finishing
            settings.pop('reproject_face', None)
        if retexture:
            settings['retexture_after_refinement'] = True
        if isinstance(settings.get('profile_snapshot'), dict):
            snapshot = settings['profile_snapshot'].copy()
            snapshot.pop('adaptive_finishing', None)
            snapshot.pop('repair_surface', None)
            snapshot.pop('hd_reconstruction', None)
            snapshot.pop('wtivo_reconstruction', None)
            snapshot.pop('master_finishing', None)
            snapshot.pop('retexture_after_refinement', None)
            snapshot.pop('multiview_texture_refinement', None)
            snapshot.pop('texture_method', None)
            if repair_surface:
                snapshot['repair_surface'] = True
            if hd_reconstruction:
                snapshot['hd_reconstruction'] = True
            if wtivo:
                snapshot['wtivo_reconstruction'] = True
            if master_finishing:
                snapshot['master_finishing'] = master_finishing
                snapshot.pop('reproject_face', None)
            if hi3d_options:
                snapshot['generation_options'] = variant_options
            if retexture:
                snapshot['retexture_after_refinement'] = True
            settings['profile_snapshot'] = snapshot
        settings.update(created=time.time(), parent_id=folder.name, source_kind='refinish',
                        finish_source_id=source_id, triangles=triangles, texture_size=texture_size,
                        generation_options=variant_options)
        write(variant / 'settings.json', settings)
        for filename in (*self.g['REFERENCE_FILES'], *PREPARED_REFERENCES):
            if (folder / filename).is_file():
                shutil.copy2(folder / filename, variant / filename)
        metadata = dict(record['metadata'])
        label = metadata.get('display_name') or settings['name']
        mode_label = 'adaptive ≤' if adaptive else preset.title() if preset else mesh_mode
        if repair_surface:
            mode_label = 'Repair · adaptive ≤' if adaptive else 'Repair'
        if hd_reconstruction:
            mode_label = 'HD 768 ≤'
        if wtivo:
            mode_label = 'WTiVo 1024 ≤'
        if master_finishing:
            mode_label = ('Hi3D ' + master_finishing.rsplit('_', 1)[-1] + ' ≤' if master_finishing in HI3D_FINISHING_METHODS
                          else 'HD Master ' + mode_label)
        normal_label = ' + normal map' if bake_normals else ''
        suffix = f' · {mode_label} {triangles / 1000:g}k · {texture_size // 1024}K{normal_label}'
        metadata.update(display_name=label[:80-len(suffix)] + suffix, review_state='review', favorite=False)
        write(variant / 'metadata.json', metadata)
        write(variant / 'status.json', dict(state='queued', stage='Waiting for finishing', progress=0))

    def queue_finishing_variants(self, folder, record, source_id, options, recipes):
        identifiers = [uuid.uuid4().hex for _ in recipes]
        # Stage copies on the same volume. A failed queue write rolls back every new card.
        with TemporaryDirectory(prefix='finish-board-', dir=self.output) as staging:
            staged = Path(staging)
            for identifier, recipe in zip(identifiers, recipes):
                self.create_finishing_variant(staged / identifier, folder, record, source_id, options, recipe)
            published = []
            try:
                for identifier in identifiers:
                    target = self.output / identifier
                    (staged / identifier).rename(target)
                    published.append(target)
                self.workspace.enqueue_many(identifiers)
            except OSError:
                for target in published:
                    try:
                        target.rename(staged / target.name)
                    except OSError:
                        write(target/'status.json', dict(state='error', stage='Unable to queue this finishing variant',
                                                        progress=0, error='The batch was not submitted.'))
                raise
        return identifiers

    def retry_recipe(self, folder, saved, priority, changes):
        if saved.get('source_kind') == 'face_refinement':
            raise ValueError('Open Refine face on the original model to make a new preview.')
        if saved.get('source_kind') == RIG_REFINEMENT:
            raise ValueError('Open Edit rig on the original model to start again.')
        if saved.get('source_kind') == 'multiview_texture_refinement':
            raise ValueError('Open the original model in Finishing board to queue a new multiview texture copy.')
        if not isinstance(changes, dict) or set(changes) - RETRY_FIELDS:
            raise ValueError('Choose only editable queue settings.')
        if workflow_id := saved.get('workflow_id'):
            if workflow_id not in STANDALONE_PROFILES:
                raise HTTPException(409, 'Choose a current generation profile to run a new job.')
            if set(changes) - {'height_m', 'priority', 'workflow_options'}:
                raise ValueError('Use the workflow advanced settings to adjust this recipe.')
            height = changes.get('height_m', saved['height_m'])
            priority = changes.get('priority', priority)
            if type(height) not in (int, float) or not .01 <= height <= 100:
                raise ValueError('Choose a height between 0.01 and 100 metres.')
            if type(priority) is not int or not -2 <= priority <= 2:
                raise ValueError('Choose a valid queue priority.')
            filename = saved.get('workflow_input')
            if filename not in COMFY_INPUT_FILES:
                raise HTTPException(409, 'Restore the original workflow image before retrying.')
            sources = [folder / 'input.png', folder / filename]
            if any(not source.is_file() or source.is_symlink() for source in sources):
                raise HTTPException(409, 'Restore the original workflow image before retrying.')
            options = workflow_settings(workflow_id, changes.get('workflow_options', saved.get('workflow_options')))
            self.g['require_workflow_options'](workflow_id, options)
            revised = dict(saved, created=time.time(), parent_id=folder.name, retry_of=folder.name,
                           height_m=height, workflow_options=options)
            revised.update(workflow_summary(workflow_id, options))
            return revised, priority, sources
        if 'workflow_options' in changes:
            raise ValueError('Choose a profile that uses workflow settings.')
        if saved.get('master_finishing') and set(changes) - {
                'resolution', 'texture_size', 'height_m', 'priority', 'multiview_texture_refinement', 'texture_method'}:
            raise ValueError('HD Master Finishing fixes the reconstruction and triangle ceiling.')

        refinish = saved.get('source_kind') == 'refinish'
        pixal = saved.get('engine') == 'pixal3d'
        resolution = changes.get('resolution', saved.get('resolution', 512))
        supported_resolutions, supported_textures = self.g['generation_capabilities']()
        reference_files = ['input.png']
        if refinish:
            source_id = finishing_source(folder, saved)
            if not source_id:
                raise HTTPException(409, 'Restore the source model and its finishing cache before retrying.')
            supported_resolutions = [saved.get('resolution', 512)]
        elif pixal:
            runtime = self.g['pixal3d_capabilities']()
            single_image = saved.get('view_mode') == 'single'
            readiness = runtime.get('single_image', {}) if single_image else runtime
            if not readiness.get('ready'):
                raise HTTPException(503, readiness.get('message', 'Install the selected Pixal3D method.'))
            if saved.get('reproject_face') and not runtime['face_projection']['ready']:
                raise HTTPException(503, runtime['face_projection']['message'])
            supported_resolutions = [1024]
            supported_textures = runtime['texture_sizes']
            if not single_image:
                reference_files = [view['file'] for view in validate_views(saved.get('views'))]
        else:
            if saved.get('preset') not in GENERATION_PRESETS:
                raise HTTPException(409, 'This queued item has no saved generation recipe.')
            if not self.g['status']()['ready']:
                raise HTTPException(503, 'Install the TRELLIS.2 model weights before retrying.')

        if type(resolution) is not int or resolution not in supported_resolutions:
            raise ValueError('Choose a geometry resolution available for this job.')
        texture_size = changes.get('texture_size', saved.get('texture_size'))
        if type(texture_size) is not int or texture_size not in supported_textures:
            raise ValueError('Choose a texture size available for this job.')
        triangles = changes.get('triangles', saved.get('triangles'))
        if type(triangles) is not int or not TRIANGLE_MIN <= triangles <= TRIANGLE_MAX:
            raise ValueError(f'Choose a triangle target between {TRIANGLE_MIN:,} and {TRIANGLE_MAX:,}.')
        height = changes.get('height_m', saved.get('height_m'))
        if type(height) not in (int, float) or not .01 <= height <= 100:
            raise ValueError('Choose a height between 0.01 and 100 metres.')
        priority = changes.get('priority', priority)
        if type(priority) is not int or not -2 <= priority <= 2:
            raise ValueError('Choose a valid queue priority.')

        settings = dict(saved, created=time.time(), parent_id=folder.name, retry_of=folder.name,
                        resolution=resolution, triangles=triangles, texture_size=texture_size, height_m=height)
        texture_method = resolve_texture_method(changes.get('texture_method'),
            changes.get('multiview_texture_refinement'),
            resolve_texture_method(saved.get('texture_method'), saved.get('multiview_texture_refinement')))
        validate_texture_method(texture_method, engine=settings.get('engine', 'trellis2'),
                                view_mode=settings.get('view_mode') or ('multi' if settings.get('views') else 'single'),
                                texture_size=texture_size)
        if refinish and texture_method == 'multiview':
            raise ValueError('Use a texture refinement copy to apply multiview textures to an existing model.')
        self.g['require_texture_method'](texture_method)
        settings['texture_method'] = texture_method
        multiview_texture = texture_method == 'multiview'
        if multiview_texture:
            settings['multiview_texture_refinement'] = True
        else:
            settings.pop('multiview_texture_refinement', None)
        if settings.get('retexture_after_refinement'):
            validate_post_refinement_texturing(settings['retexture_after_refinement'], preset=settings.get('preset'),
                                               resolution=resolution, master_finishing=settings.get('master_finishing'),
                                               engine=settings.get('engine', 'trellis2'),
                                               view_mode=settings.get('view_mode', 'single'), refinish=refinish)
            capability = self.g['detail_texturing_capability']()
            if not capability['available']:
                raise HTTPException(503, capability['reason'])
        if triangles != saved.get('triangles'):
            settings.pop('budget_preset', None)
        if 'repair_surface' in changes:
            repair_surface = changes['repair_surface']
            if type(repair_surface) is not bool or not (refinish or saved.get('preset') == DENSE_MASTER):
                raise ValueError('Choose a valid surface repair setting for this job.')
            if repair_surface:
                settings['repair_surface'] = True
            else:
                settings.pop('repair_surface', None)
        hd_reconstruction = changes.get('hd_reconstruction', saved.get('hd_reconstruction', False))
        source_resolution = cached_source_resolution(self.output / source_id) if refinish else resolution
        if saved.get('master_finishing') in HI3D_FINISHING_METHODS:
            if refinish:
                eligible = hi3d_source_status(self.output / source_id, source_resolution)
                if not eligible['available']:
                    raise ValueError(eligible['reason'])
            elif resolution not in (512, 1024, 1536) or pixal or saved.get('view_mode') not in (None, 'single'):
                raise ValueError('Hi3D requires supported TRELLIS.2 single-image generation with a cutout.')
            runtime = hi3d_status(self.root)
            if not runtime['available']:
                raise HTTPException(503, runtime['reason'])
        validate_hd_reconstruction(hd_reconstruction, preset=saved.get('preset'), resolution=source_resolution,
                                   repair_surface=settings.get('repair_surface', False), refinish=refinish,
                                   inline_master=settings.get('master_finishing') == 'studio_768')
        if 'hd_reconstruction' in changes:
            if hd_reconstruction:
                settings['hd_reconstruction'] = True
                settings.pop('adaptive_finishing', None)
                settings.pop('budget_preset', None)
            else:
                settings.pop('hd_reconstruction', None)
                if not refinish and saved.get('preset') == DENSE_MASTER:
                    settings['adaptive_finishing'] = True
        wtivo = changes.get('wtivo_reconstruction', saved.get('wtivo_reconstruction', False))
        validate_wtivo_recipe(wtivo, source_resolution, refinish=refinish, hd_reconstruction=hd_reconstruction,
                              inline_master=bool(saved.get('master_finishing')),
                              repair_surface=settings.get('repair_surface', False),
                              adaptive=settings.get('adaptive_finishing', False), budget_preset=settings.get('budget_preset'))
        if wtivo:
            ready, reason = wtivo_capability(self.root, source_resolution)
            if not ready:
                raise HTTPException(503, reason)
            if saved.get('master_finishing') and not self.g['find_blender']():
                raise HTTPException(503, 'Install Blender for WTiVo HD Master Finishing or choose Studio 768.')
            settings['wtivo_reconstruction'] = True
        else:
            settings.pop('wtivo_reconstruction', None)
        if 'bake_normals' in changes:
            bake_normals = changes['bake_normals']
            if not refinish or type(bake_normals) is not bool:
                raise ValueError('Normal baking is only available when refinishing a saved master.')
            if bake_normals:
                settings['bake_normals'] = True
            else:
                settings.pop('bake_normals', None)
        if settings.get('bake_normals') and not self.g['find_blender']():
            raise HTTPException(503, 'Install Blender to bake detail from the master, or disable the normal map.')
        if not refinish and not pixal:
            settings['pipeline_type'] = {512: '512', 1024: '1024_cascade', 1536: '1536_cascade'}[resolution]
        finishing = {key: changes[key] for key in RETRY_FINISHING_FIELDS if key in changes}
        if finishing:
            if (refinish and settings.get('adaptive_finishing')) or settings.get('repair_surface') or hd_reconstruction or wtivo:
                raise ValueError('These mesh settings are controlled by the selected reconstruction method.')
            if 'mesh_mode' in finishing and finishing['mesh_mode'] not in ('direct', 'remesh'):
                raise ValueError('Choose a valid mesh finishing method.')
            if any(type(finishing[key]) is not bool for key in ('pre_simplify', 'repair_holes') if key in finishing):
                raise ValueError('Choose valid options for pre-simplification and hole repair.')
            settings['generation_options'] = {**options_for_job(settings), **finishing}
        profile = saved.get('profile_snapshot')
        if isinstance(profile, dict):
            settings['profile_snapshot'] = dict(profile, resolution=resolution, triangles=triangles,
                                                texture_size=texture_size)
            if 'multiview_texture_refinement' in changes or 'texture_method' in changes:
                snapshot = settings['profile_snapshot']
                snapshot['texture_method'] = texture_method
                if multiview_texture:
                    snapshot['multiview_texture_refinement'] = True
                else:
                    snapshot.pop('multiview_texture_refinement', None)
            if 'repair_surface' in changes:
                settings['profile_snapshot'].pop('repair_surface', None)
                if settings.get('repair_surface'):
                    settings['profile_snapshot']['repair_surface'] = True
            if 'hd_reconstruction' in changes:
                for key in ('hd_reconstruction', 'adaptive_finishing'):
                    settings['profile_snapshot'].pop(key, None)
                    if settings.get(key):
                        settings['profile_snapshot'][key] = True
            if 'wtivo_reconstruction' in changes:
                settings['profile_snapshot'].pop('wtivo_reconstruction', None)
                if wtivo:
                    settings['profile_snapshot']['wtivo_reconstruction'] = True
            if finishing:
                settings['profile_snapshot']['generation_options'] = settings['generation_options']

        required = set() if refinish and not saved.get('reproject_face') else set(reference_files)
        if 'reference_edits' in saved and not refinish:
            required.update(filename.replace('input', 'prepared', 1) for filename in reference_files)
            if not pixal:
                required.add('conditioning.png')
        files = []
        for filename in (*self.g['REFERENCE_FILES'], *PREPARED_REFERENCES):
            source = folder / filename
            if source.is_file() and not source.is_symlink():
                files.append(source)
            elif filename in required:
                raise HTTPException(409, f'Restore the saved reference {filename} before retrying.')
        return settings, priority, files

    def queue_retry(self, folder, record, settings, priority, files):
        identifier = uuid.uuid4().hex
        target = self.output / identifier
        with TemporaryDirectory(prefix='.queue-retry-', dir=self.output) as staging:
            staged = Path(staging) / identifier
            staged.mkdir()
            for source in files:
                shutil.copy2(source, staged / source.name)
            write(staged / 'settings.json', settings)
            metadata = record['metadata']
            label = metadata.get('display_name') or settings['name']
            suffix = f' · Retry {identifier[:6]}'
            write(staged / 'metadata.json', dict(metadata, display_name=label[:80 - len(suffix)] + suffix,
                                                 review_state='review', favorite=False))
            write(staged / 'status.json', dict(state='queued', stage='Waiting in queue', progress=0))
            staged.rename(target)
            try:
                self.workspace.enqueue(identifier, priority)
            except OSError:
                try:
                    target.rename(staged)
                except OSError:
                    write(target / 'status.json', dict(state='error', stage='Unable to save queue', progress=0,
                                                       error='The retry was not submitted.'))
                raise
        return identifier

    def register(self,app):
        @app.get('/api/workspace')
        def workspace():return self.workspace.data
        @app.post('/api/workspace/folders',status_code=201)
        @app.put('/api/workspace/folders/{identifier}')
        async def folder_save(request:Request,identifier:str=None):
            async with self.g['LOCK']:
                try:return self.workspace.save_folder(await request.json(),identifier)
                except (ValueError,TypeError,KeyError) as e:raise HTTPException(400,str(e))
        @app.delete('/api/workspace/folders/{identifier}')
        async def folder_delete(identifier:str):
            async with self.g['LOCK']:
                try:self.workspace.folder(identifier)
                except ValueError as e:raise HTTPException(404,str(e))
                if any(f['parent_id']==identifier for f in self.workspace.data['folders']) or any(j['metadata'].get('folder_id')==identifier for j in self.g['jobs']()+self.g['trash_list']()):raise HTTPException(409,'Move models and child folders before removing this folder.')
                self.workspace.data['folders']=[f for f in self.workspace.data['folders'] if f['id']!=identifier];self.workspace.data['views']=[v for v in self.workspace.data['views'] if v['folder_id']!=identifier];self.workspace.save();return dict(ok=True)
        @app.post('/api/workspace/views',status_code=201)
        async def view_save(request:Request):
            async with self.g['LOCK']:
                try:return self.workspace.save_view(await request.json())
                except (ValueError,TypeError) as e:raise HTTPException(400,str(e))
        @app.delete('/api/workspace/views/{identifier}')
        async def view_delete(identifier:str):
            self.workspace.data['views']=[v for v in self.workspace.data['views'] if v['id']!=identifier];self.workspace.save();return dict(ok=True)
        @app.post('/api/workspace/assign')
        async def assign(request:Request):
            async with self.g['LOCK']:
                try:data=await request.json();ids=validate_ids(data['ids']);self.workspace.folder(data['folder_id'])
                except (ValueError,KeyError,TypeError) as e:raise HTTPException(400,str(e))
                plan=[]
                for identifier in ids:
                    folder=self.g['job_path'](identifier);path=folder/'metadata.json';plan.append((path,path.read_bytes() if path.exists() else None,{**read(path,{}),'folder_id':data['folder_id'],'updated':time.time()}))
                done=[]
                try:
                    for p,old,new in plan:write(p,new);done.append((p,old))
                except OSError:
                    for p,old in done:
                        if old is None:p.unlink(missing_ok=True)
                        else:p.write_bytes(old)
                    raise HTTPException(409,'The folder assignment failed; previous assignments were restored.')
                return dict(updated=len(ids))

        @app.get('/api/queue')
        def queue():
            items=[]
            for entry in self.workspace.ordered():
                generated=(self.workspace.root/'generated-animations').resolve()/entry['id']
                if generated.is_dir() and generated.resolve()==generated:
                    from generated_animations import record as motion_record
                    item=motion_record(generated)
                    if item:items.append({**entry,**item,'settings':{'source_kind':'generated_animation','name':item['name']}})
                    continue
                if self.g.get('WORKSPACE_CONFIG') and (self.g['animation_operations_root']()/entry['id']).is_dir():
                    operation = self.g['animation_operation'](entry['id'])
                    items.append({**entry, **operation, 'settings': {'source_kind': 'animation_update'}})
                    continue
                preview=self.workspace.root/'face-previews'/entry['id']
                if preview.is_dir() and preview.resolve()==preview:
                    state=read(preview/'status.json', {})
                    settings=read(preview/'settings.json', {})
                    if state.get('state') in ('queued','running'):
                        items.append({**entry, **state, 'name':settings.get('name','Face preview'), 'settings':settings})
                    continue
                folder=self.output/entry['id']
                if not folder.is_dir():continue
                record=self.g['job_record'](folder)
                if record:
                    items.append({**entry,'name':record['metadata'].get('display_name',record['settings']['name']),
                                  'state':record['state'],'stage':record['stage'],'progress':record.get('progress',0),
                                  'settings':record['settings'],'error':record.get('error'),
                                  'retry_finishing': {key: record['generation_options'][key] for key in RETRY_FINISHING_FIELDS}
                                  if record.get('generation_options') else {}})
            return dict(paused=self.workspace.queue['paused'],items=items)
        @app.patch('/api/queue')
        async def pause_queue(request:Request):
            data=await request.json()
            if type(data.get('paused')) is not bool:raise HTTPException(400,'Choose pause or resume.')
            self.workspace.queue['paused']=data['paused'];self.workspace.save_queue();return queue()
        @app.patch('/api/queue/{identifier}')
        async def edit_queue(identifier:str,request:Request):
            async with self.g['LOCK']:
                entry=next((i for i in self.workspace.queue['items'] if i['id']==identifier),None)
                if not entry:raise HTTPException(404)
                data=await request.json()
                if data.get('retry') and self.g.get('WORKSPACE_CONFIG'):
                    raise HTTPException(400, 'Use Retry with corrections to create a new queue item.')
                if 'priority' in data:
                    if type(data['priority']) is not int or not -2<=data['priority']<=2:raise HTTPException(400,'Invalid priority.')
                    entry['priority']=data['priority']
                if data.get('retry'):
                    folder=self.g['job_path'](identifier);state=read(folder/'status.json',{})
                    if read(folder/'settings.json', {}).get('source_kind') == 'face_refinement':
                        raise HTTPException(409, 'Open Refine face on the original model to start again.')
                    if read(folder/'settings.json', {}).get('source_kind') == RIG_REFINEMENT:
                        raise HTTPException(409, 'Open Edit rig on the original model to start again.')
                    if state.get('state') not in ('error','cancelled'):raise HTTPException(409,'Only interrupted, failed or cancelled jobs can be retried.')
                    entry['cancelled']=False;entry['held']=False;write(folder/'status.json',dict(state='queued',stage='Waiting in queue',progress=0))
                self.workspace.save_queue();return queue()
        @app.post('/api/queue/{identifier}/retry', status_code=202)
        async def retry_queue(identifier: str, request: Request):
            try:
                changes = await request.json()
            except ValueError as error:
                raise HTTPException(400, 'Choose valid queue settings.') from error
            async with self.g['LOCK']:
                entry = next((item for item in self.workspace.queue['items'] if item['id'] == identifier), None)
                if not entry:
                    raise HTTPException(404, 'Queue entry not found.')
                folder = self.g['job_path'](identifier)
                record = self.g['job_record'](folder)
                if not record or record['state'] not in RETRY_STATES:
                    raise HTTPException(409, 'Only interrupted, failed or cancelled jobs can be retried.')
                try:
                    settings, priority, files = self.retry_recipe(folder, record['settings'], entry['priority'], changes)
                    new_id = self.queue_retry(folder, record, settings, priority, files)
                except (ValueError, TypeError) as error:
                    raise HTTPException(400, str(error)) from error
                except OSError as error:
                    raise HTTPException(503, 'Unable to save the retry to the generation queue.') from error
                return dict(id=new_id, retry_of=identifier, paused=self.workspace.queue['paused'])
        @app.post('/api/queue/batch',status_code=201)
        async def queue_batch(images:list[UploadFile]=File(...),specifications:str=Form(...)):
            try:
                specs=json.loads(specifications)
                if not isinstance(specs,list) or not 1<=len(specs)<=30 or len(specs)!=len(images):raise ValueError('Choose 1–30 images, with one recipe per image.')
                allowed = {'name', 'profile_id', 'height_m', 'seed', 'priority', 'remove_bg', 'triangles',
                           'texture_size', 'resolution', 'advanced_settings', 'asset_type', 'reference_prompt',
                           'parent_id', 'keep_finishing_source', 'repair_surface', 'hd_reconstruction',
                           'reference_edits', 'engine', 'master_finishing', 'reproject_face',
                           'retexture_after_refinement', 'multiview_texture_refinement', 'texture_method', 'workflow_options'}
                if any(not isinstance(s,dict) or set(s)-allowed for s in specs):raise ValueError('Unknown queue settings.')
                for spec in specs:
                    for key,limit in [('name',80),('profile_id',80),('asset_type',80),('reference_prompt',6000),('parent_id',32)]:
                        if key in spec and (not isinstance(spec[key],str) or len(spec[key])>limit):raise ValueError('Invalid '+key+'.')
                    for key,low,high in [('seed',0,2147483647),('priority',-2,2),('triangles',0,TRIANGLE_MAX),('texture_size',0,4096),('resolution',512,1536)]:
                        if key in spec and (type(spec[key]) is not int or not low<=spec[key]<=high):raise ValueError('Invalid '+key+'.')
                    if 'height_m' in spec and (type(spec['height_m']) not in (int,float) or not math.isfinite(spec['height_m']) or not .01<=spec['height_m']<=100):raise ValueError('Invalid height.')
                    if 'remove_bg' in spec and type(spec['remove_bg']) is not bool:raise ValueError('Invalid background removal setting.')
                    if 'keep_finishing_source' in spec and type(spec['keep_finishing_source']) is not bool:raise ValueError('Invalid finishing cache setting.')
                    if 'repair_surface' in spec and type(spec['repair_surface']) is not bool:raise ValueError('Invalid surface repair setting.')
                    if 'hd_reconstruction' in spec and type(spec['hd_reconstruction']) is not bool:raise ValueError('Invalid HD Reconstruction setting.')
                    if 'reproject_face' in spec and type(spec['reproject_face']) is not bool:raise ValueError('Invalid face reprojection setting.')
                    if 'retexture_after_refinement' in spec and type(spec['retexture_after_refinement']) is not bool:
                        raise ValueError('Invalid post-refinement texturing setting.')
                    if 'multiview_texture_refinement' in spec and type(spec['multiview_texture_refinement']) is not bool:
                        raise ValueError('Invalid multiview texture refinement setting.')
                    if 'texture_method' in spec:
                        resolve_texture_method(spec['texture_method'])
                    if spec.get('engine', 'trellis2') not in ('trellis2', 'pixal3d_single'):raise ValueError('Invalid single-image method.')
                    if spec.get('master_finishing') not in (None, *CREATE_MASTER_FINISHING_METHODS):raise ValueError('Invalid master finishing method.')
                    if 'advanced_settings' in spec and not isinstance(spec['advanced_settings'],dict):raise ValueError('Invalid advanced settings.')
                    if 'reference_edits' in spec and not isinstance(spec['reference_edits'],dict):raise ValueError('Invalid reference corrections.')
                    if 'workflow_options' in spec and not isinstance(spec['workflow_options'], dict):raise ValueError('Invalid workflow settings.')
                    if spec.get('parent_id') and not ID.fullmatch(spec['parent_id']):raise ValueError('Invalid parent model.')
            except (ValueError,TypeError) as e:raise HTTPException(400,str(e))
            created=[]
            try:
                profiles={p['id']:p for p in self.g['PROFILES'].list()}
                if any(spec.get('profile_id','game_d') not in profiles for spec in specs):raise HTTPException(400,'Profile not found.')
                for file,spec in zip(images,specs):
                    profile=profiles.get(spec.get('profile_id','game_d'))
                    if not profile:raise HTTPException(400,'Profile not found.')
                    s = profile['settings']
                    standalone = s['preset'] in STANDALONE_PROFILES
                    base = (dict(seed=None, remove_bg=True, triangles=0, texture_size=0,
                                 resolution=None, advanced_settings={}, texture_method=None) if standalone else
                            dict(seed=42, remove_bg=s['remove_bg'], triangles=s['triangles'],
                                 texture_size=s['texture_size'], resolution=s['resolution'],
                                 advanced_settings=s['advanced'], texture_method=s.get('texture_method')))
                    params = dict(name=spec.get('name', Path(file.filename or 'Model').stem), preset=s['preset'],
                                  height_m=spec.get('height_m', 1), asset_type=spec.get('asset_type', 'object'),
                                  reference_prompt=spec.get('reference_prompt', ''), profile_id=profile['id'],
                                  parent_id=spec.get('parent_id', ''), queue_only=True,
                                  queue_priority=spec.get('priority', 0), queue_hold=True,
                                  keep_finishing_source=spec.get('keep_finishing_source',
                                                                 profile.get('keep_finishing_source', False)))
                    params.update({key: spec.get(key, default) for key, default in base.items()})
                    params['advanced_settings'] = json.dumps(params['advanced_settings'])
                    if 'workflow_options' in spec:
                        params['workflow_options'] = json.dumps(spec['workflow_options'], allow_nan=False)
                    params['repair_surface'] = spec.get('repair_surface', False)
                    params['hd_reconstruction'] = spec.get('hd_reconstruction', False)
                    params['engine'] = spec.get('engine', 'trellis2')
                    params['master_finishing'] = spec.get('master_finishing', s.get('master_finishing'))
                    params['retexture_after_refinement'] = spec.get('retexture_after_refinement',
                        params['master_finishing'] == 'hi3d_1024' and s.get('retexture_after_refinement', False))
                    multiview_texture = spec.get('multiview_texture_refinement')
                    if multiview_texture is None:
                        multiview_texture = (s.get('multiview_texture_refinement', False)
                                             and self.g['multiview_texture_capability']()['available'])
                    params['multiview_texture_refinement'] = multiview_texture
                    if 'multiview_texture_refinement' in spec and 'texture_method' not in spec:
                        params['texture_method'] = None
                    params['reproject_face'] = spec.get('reproject_face', False)
                    if params['engine'] == 'pixal3d_single':
                        params['resolution'] = spec.get('resolution', 1024)
                        params['advanced_settings'] = json.dumps(spec.get('advanced_settings', {}))
                    if spec.get('reference_edits'):
                        params['reference_edits'] = json.dumps(spec['reference_edits'], allow_nan=False)
                    result=await self.g['generate'](image=file,**params);created.append(result['id'])
                async with self.g['LOCK']:
                    for entry in self.workspace.queue['items']:
                        if entry['id'] in created:entry['held']=False
                    self.workspace.save_queue()
            except Exception:
                for identifier in created:
                    entry=next(i for i in self.workspace.queue['items'] if i['id']==identifier);entry['cancelled']=True;write(self.output/identifier/'status.json',dict(state='cancelled',stage='Batch validation failed · nothing scheduled',progress=0))
                self.workspace.save_queue();raise
            finally:
                for file in images:await file.close()
            return dict(ids=created,count=len(created))

        @app.post('/api/jobs/{identifier}/refinish', status_code=202)
        async def refinish(identifier: str, request: Request):
            async with self.g['LOCK']:
                folder, record, source_id = self.finishing_model(identifier, available=True)
                try:
                    settings = record['settings']
                    options = options_for_job({**settings, 'repair_surface': False, 'hd_reconstruction': False})
                    recipe = self.finishing_recipe(await request.json(), record, options,
                                                   cached_source_resolution(self.output / source_id))
                except (ValueError, TypeError) as error:
                    raise HTTPException(400, str(error)) from error
                try:
                    variant_id, = self.queue_finishing_variants(folder, record, source_id, options, [recipe])
                except ValueError as error:
                    raise HTTPException(409, str(error)) from error
                except OSError as error:
                    raise HTTPException(503, 'Unable to queue the finishing variant.') from error
                return dict(id=variant_id, queued=True, paused=self.workspace.queue['paused'])

        @app.get('/api/jobs/{identifier}/finishing-board')
        def finishing_board(identifier: str):
            _, record, source_id = self.finishing_model(identifier)
            source = self.output / source_id
            from normal_bake import parent_normal_capability
            parent_normal_source = parent_normal_capability(record.get('result'))
            normal_bake = bool(self.g['find_blender']())
            if not normal_bake:
                parent_normal_source = dict(available=False, unavailable_reason='Install Blender to bake an HD normal map.')
            normal_sources = ['decoded']
            if parent_normal_source['available']:
                normal_sources.append('parent')
            try:
                cache_bytes = (source/'raw_state.pt').stat().st_size
                selection = read(source/'finishing-choice.json', {})
            except (OSError, ValueError) as error:
                raise HTTPException(409, 'Unable to read the finishing cache or choice.') from error
            source_resolution = cached_source_resolution(source)
            wtivo, wtivo_reason = wtivo_capability(self.root, source_resolution)
            textures = self.g['generation_capabilities']()[1]
            hi3d = hi3d_source_status(source, source_resolution)
            if hi3d['available']:
                hi3d = hi3d_status(self.root)
            hi3d_options = hi3d_refinement_options(options_for_job(record['settings'])) if hi3d['available'] else None
            material_runtime = self.g['detail_texturing_capability']() if hi3d['available'] else hi3d
            retexture = dict(available=material_runtime['available'], reason=material_runtime['reason'],
                             enabled=bool(record['settings'].get('retexture_after_refinement')))
            return dict(source_id=source_id, source_triangles=finishing_source_triangles(source), cache_bytes=cache_bytes,
                        texture_sizes=textures,
                        triangle_limits=dict(min=TRIANGLE_MIN, max=TRIANGLE_MAX),
                        triangle_presets=triangle_presets(record),
                        normal_bake=normal_bake,
                        repair_surface=True,
                        hd_reconstruction=source_resolution >= HD_RECONSTRUCTION_FINISHING['remesh_resolution'],
                        wtivo_reconstruction=wtivo, wtivo_reason=wtivo_reason,
                        master_finishing=master_finishing_capability(source_resolution, textures, wtivo, wtivo_reason,
                                                                     normal_bake, hi3d),
                        hi3d_options=hi3d_options,
                        retexture=retexture,
                        remesh_resolutions=[512, 768, 1024], texture_sampling_modes=['trilinear', 'nearest'],
                        normal_sources=normal_sources,
                        parent_normal_source=parent_normal_source,
                        selected_id=selection.get('id') if isinstance(selection, dict) else None)

        @app.post('/api/jobs/{identifier}/finishing-board', status_code=202)
        async def finish_board_batch(identifier: str, request: Request):
            async with self.g['LOCK']:
                folder, record, source_id = self.finishing_model(identifier)
                try:
                    data = await request.json()
                    if not isinstance(data, dict) or set(data) != {'variants'}:
                        raise ValueError('Provide finishing variants.')
                    variants = data['variants']
                    if not isinstance(variants, list) or not 1 <= len(variants) <= 3:
                        raise ValueError('Choose one to three finishing recipes.')
                    settings = record['settings']
                    options = options_for_job({**settings, 'repair_surface': False, 'hd_reconstruction': False})
                    source_resolution = cached_source_resolution(self.output / source_id)
                    recipes = [self.finishing_recipe(value, record, options, source_resolution) for value in variants]
                    if len(set(recipes)) != len(recipes):
                        raise ValueError('Choose different finishing recipes for each variant.')
                except (ValueError, TypeError) as error:
                    raise HTTPException(400, str(error)) from error
                try:
                    identifiers = self.queue_finishing_variants(folder, record, source_id, options, recipes)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from error
                except OSError as error:
                    raise HTTPException(503, 'Unable to queue the finishing variants.') from error
                return dict(ids=identifiers, source_id=source_id, count=len(identifiers),
                            paused=self.workspace.queue['paused'])

        @app.patch('/api/jobs/{identifier}/finishing-board')
        async def choose_finishing_variant(identifier: str, request: Request):
            try:
                data = await request.json()
            except ValueError as error:
                raise HTTPException(400, 'Choose one completed variant from this board.') from error
            async with self.g['LOCK']:
                _, _, source_id = self.finishing_model(identifier)
                if not isinstance(data, dict) or set(data) != {'selected_id'}:
                    raise HTTPException(400, 'Choose one completed variant from this board.')
                selected_id = data['selected_id']
                if selected_id is not None:
                    if not isinstance(selected_id, str) or not ID.fullmatch(selected_id):
                        raise HTTPException(400, 'Invalid variant identifier.')
                    _, selected, selected_source = self.finishing_model(selected_id)
                    if selected_source != source_id or not selected['media'].get('available'):
                        raise HTTPException(409, 'This model is not a completed variant from this board.')
                write(self.output/source_id/'finishing-choice.json', dict(id=selected_id))
                return dict(selected_id=selected_id)

        @app.post('/api/jobs/{identifier}/prepare/{operation}',status_code=202)
        async def prepare(identifier:str,operation:str,request:Request):
            if operation not in ('lod','game','motion'):raise HTTPException(404)
            raw=await request.json()
            try:
                if operation=='lod':
                    ratios=raw.get('ratios',[.5,.25,.125])
                    if not isinstance(ratios,list) or not 1<=len(ratios)<=4 or any(type(r) not in (int,float) or not .02<=r<1 for r in ratios) or ratios!=sorted(set(ratios),reverse=True):raise ValueError('Choose 1–4 decreasing detail ratios, from 2% to 99%.')
                    options=dict(ratios=ratios)
                elif operation=='game':
                    options=dict(pivot=raw.get('pivot','ground'),collider=raw.get('collider','box'),rotation=raw.get('rotation',[0,0,0]),offset=raw.get('offset',[0,0,0]),scale=raw.get('scale',1))
                    if options['pivot'] not in ('source','ground','center') or options['collider'] not in ('none','box','convex') or type(options['scale']) not in (int,float) or not .001<=options['scale']<=100:raise ValueError('Invalid pivot, collision or scale.')
                    for field,limit in [('rotation',180),('offset',100)]:
                        if not isinstance(options[field],list) or len(options[field])!=3 or any(type(v) not in (int,float) or not math.isfinite(v) or abs(v)>limit for v in options[field]):raise ValueError('Invalid '+field)
                else:
                    options=dict(clip=raw['clip'],start=float(raw.get('start',0)),end=float(raw.get('end',1)),duration=float(raw.get('duration',2.5)),loop=raw.get('loop',False),blend=float(raw.get('blend',.15)),mode=raw.get('mode','in_place'),distance=float(raw.get('distance',0)))
                    if type(options['loop']) is not bool or not 0<=options['start']<options['end']<=1 or not 2<=options['duration']<=5 or not 0<=options['blend']<=.4 or options['mode'] not in ('in_place','root_motion') or not -10<=options['distance']<=10:raise ValueError('Invalid motion settings.')
            except (ValueError,KeyError,TypeError) as e:raise HTTPException(400,str(e))
            async with self.g['LOCK']:
                self.g['require_idle']();folder,record=self.available(identifier)
                if not self.g['find_blender']():raise HTTPException(503,'Blender is required.')
                if operation=='motion':
                    data,binary=read_glb(folder/'model.glb')
                    if options['clip'] not in {c['name'] for c in animation_info(data,binary)}:raise HTTPException(400,'Choose an embedded animation.')
                    target=folder
                else:
                    target=self.output/uuid.uuid4().hex;target.mkdir();shutil.copy2(folder/'model.glb',target/'source.glb')
                    for filename in ('motion-report.json','physics.json','lod-manifest.json'):
                        if (folder/filename).is_file() and not (operation=='lod' and filename=='lod-manifest.json'):shutil.copy2(folder/filename,target/filename)
                    for dirname in ('Collisions',*(('LODs',) if operation=='game' else ())):
                        if (folder/dirname).is_dir():shutil.copytree(folder/dirname,target/dirname)
                    for filename in ('input.png',):
                        if (folder/filename).is_file():shutil.copy2(folder/filename,target/filename)
                    settings={**record['settings'],'created':time.time(),'parent_id':identifier,'source_kind':operation,'asset_type':'imported','preparation':options};write(target/'settings.json',settings)
                    metadata={**record['metadata'],'display_name':(record['metadata'].get('display_name',settings['name'])+(' · LODs' if operation=='lod' else ' · game'))[:80],'review_state':'review'};write(target/'metadata.json',metadata)
                write(target/'work-request.json',dict(operation=operation,options=options,settings=record['settings'],result=record.get('result',{})))
                write(target/'status.json',dict(state='queued',stage='Preparing model',progress=1,operation='animation' if operation=='motion' else operation,result=record.get('result',{})))
                self.g['launch_worker'](target,'asset_work.py');return dict(id=target.name)

        @app.get('/api/jobs/{identifier}/motion-report')
        def motion_report(identifier:str):return read(self.g['job_path'](identifier)/'motion-report.json',{})
        @app.get('/api/jobs/{identifier}/variants/{filename}')
        def variant_file(identifier:str,filename:str):
            if not re.fullmatch(r'LOD[0-4]\.glb',filename):raise HTTPException(404)
            path=self.g['job_path'](identifier)/'LODs'/filename
            if not path.is_file():raise HTTPException(404)
            return FileResponse(path,media_type='model/gltf-binary')
        @app.get('/api/jobs/{identifier}/history')
        def history(identifier:str):
            self.g['job_path'](identifier);jobs={j['id']:j for j in self.g['jobs']()};related={identifier};cursor=identifier
            for _ in range(500):
                parent=jobs.get(cursor,{}).get('settings',{}).get('parent_id')
                if parent not in jobs or parent in related:break
                related.add(parent);cursor=parent
            for _ in range(500):
                extra={j['id'] for j in jobs.values() if j['settings'].get('parent_id') in related}-related
                if not extra:break
                related.update(extra)
            nodes=[dict(id=j['id'],name=j['metadata'].get('display_name',j['settings']['name']),parent_id=j['settings'].get('parent_id',''),operation=j['settings'].get('source_kind','generation'),created=j['settings'].get('created',0),state=j['state'],notes=j['metadata'].get('notes',''),settings=j['settings'],snapshots=revisions(self.output/j['id'])) for j in jobs.values() if j['id'] in related]
            return dict(nodes=sorted(nodes,key=lambda n:n['created']),selected=identifier)
        @app.post('/api/jobs/{identifier}/checkpoints',status_code=201)
        async def save_checkpoint(identifier:str,request:Request):
            async with self.g['LOCK']:
                folder,_=self.available(identifier)
                try:return await asyncio.to_thread(checkpoint,folder,(await request.json()).get('label','Checkpoint'))
                except ValueError as e:raise HTTPException(400,str(e))
        @app.post('/api/jobs/{identifier}/restore-version',status_code=201)
        async def restore_version(identifier:str,request:Request):
            async with self.g['LOCK']:
                folder,record=self.available(identifier);data=await request.json();revision=data.get('revision')
                if not isinstance(revision,str) or not ID.fullmatch(revision):raise HTTPException(400,'Choose a checkpoint.')
                source=folder/'Revisions'/revision
                if not (source/'revision.json').is_file():raise HTTPException(404)
                destination=self.output/uuid.uuid4().hex;destination.mkdir()
                for file in SNAPSHOT_FILES:
                    if (source/file).is_file():shutil.copy2(source/file,destination/file)
                for dirname in SNAPSHOT_DIRS:
                    if (source/dirname).is_dir():shutil.copytree(source/dirname,destination/dirname)
                for file in self.g['REFERENCE_FILES']:
                    if (folder / file).is_file():
                        shutil.copy2(folder / file, destination / file)
                settings=read(destination/'settings.json');settings.update(parent_id=identifier,created=time.time(),restored_revision=revision,source_kind='restored');write(destination/'settings.json',settings)
                metadata=read(destination/'metadata.json',{});metadata['display_name']=(metadata.get('display_name',settings['name'])+' · restored')[:80];write(destination/'metadata.json',metadata);write(destination/'status.json',dict(state='done',stage='Checkpoint restored as new version',progress=100,result=read(destination/'result.json',{})));return dict(id=destination.name)

        @app.post('/api/jobs/{identifier}/presentation')
        async def presentation_save(identifier:str,kind:str=Form(...),recipe:str=Form('{}'),file:UploadFile=File(...)):
            try:
                if kind not in PRESENTATION_FILES and kind != 'library_turntable':
                    raise HTTPException(400, 'Unknown presentation format.')
                limit = LIBRARY_TURNTABLE_LIMIT if kind == 'library_turntable' else 100 * 1024**2
                content = await file.read(limit + 1)
            finally:
                await file.close()
            if not content or len(content) > limit:
                raise HTTPException(400, 'Library preview limit is 6 MiB.' if kind == 'library_turntable'
                                    else 'Capture limit is 100 MB.')
            try:
                if len(recipe) > 10000:
                    raise ValueError('Invalid presentation settings.')
                settings = json.loads(recipe)
                if not isinstance(settings, dict):
                    raise ValueError('Invalid presentation settings.')
                json.dumps(settings, allow_nan=False)
                if kind in ('thumbnail','capture'):
                    import io
                    image=Image.open(io.BytesIO(content));image.verify()
                    if image.format!='PNG' or image.width*image.height>4096**2:raise ValueError('Choose a PNG capture up to 4096² pixels.')
                elif not content.startswith(WEBM_SIGNATURE) or (kind == 'library_turntable' and
                                                               WEBM_DOCTYPE not in content[:256]):
                    raise ValueError('Choose a WebM turntable recording.')
            except (ValueError,OSError) as e:raise HTTPException(400,str(e))
            async with self.g['LOCK']:
                folder, _ = self.available(identifier)
                target = presentation_directory(folder)
                if kind == 'library_turntable':
                    return save_library_turntable(target, content, settings)
                target.mkdir(exist_ok=True)
                filename = PRESENTATION_FILES[kind]
                temp = target / (filename + '.' + uuid.uuid4().hex + '.tmp')
                try:
                    temp.write_bytes(content)
                    temp.replace(target / filename)
                finally:
                    temp.unlink(missing_ok=True)
                manifest = read(target / 'presentation.json', {})
                manifest[kind] = dict(file=filename, revision=time.time_ns(), bytes=len(content), recipe=settings)
                write(target / 'presentation.json', manifest)
                return manifest

        @app.post('/api/jobs/{identifier}/presentation/library-turntable')
        async def reuse_library_turntable(identifier: str):
            async with self.g['LOCK']:
                folder, _ = self.available(identifier)
                target = presentation_directory(folder)
                source = target / PRESENTATION_FILES['turntable']
                if not source.is_file() or source.is_symlink():
                    raise HTTPException(404, 'Record a turntable first.')
                with source.open('rb') as stream:
                    content = stream.read(LIBRARY_TURNTABLE_LIMIT + 1)
                if len(content) > LIBRARY_TURNTABLE_LIMIT:
                    raise HTTPException(400, 'The last recording exceeds 6 MiB. Record a compact library preview instead.')
                if not content.startswith(WEBM_SIGNATURE) or WEBM_DOCTYPE not in content[:256]:
                    raise HTTPException(400, 'The last recording is not a WebM turntable.')
                manifest = read(target / 'presentation.json', {})
                recorded = manifest.get('turntable', {})
                return save_library_turntable(target, content, recorded.get('recipe', {}))

        @app.delete('/api/jobs/{identifier}/presentation/library-turntable')
        async def remove_library_turntable(identifier: str):
            async with self.g['LOCK']:
                folder, _ = self.available(identifier)
                target = presentation_directory(folder)
                manifest_path = target / 'presentation.json'
                manifest = read(manifest_path, {})
                previous = library_turntable_path(target, manifest)
                if 'library_turntable' in manifest:
                    del manifest['library_turntable']
                    write(manifest_path, manifest)
                if previous is not None:
                    try:
                        previous.unlink(missing_ok=True)
                    except PermissionError:
                        pass
                return manifest

        @app.get('/api/jobs/{identifier}/presentation/{filename}')
        def presentation_file(identifier: str, filename: str, v: str | None = None):
            if filename not in (*PRESENTATION_FILES.values(), LIBRARY_TURNTABLE_FILE):
                raise HTTPException(404)
            target = presentation_directory(self.g['job_path'](identifier))
            if filename == LIBRARY_TURNTABLE_FILE:
                manifest = read(target / 'presentation.json', {})
                path = library_turntable_path(target, manifest)
                if path is None or not path.is_file() or (v is not None and v != manifest['library_turntable']['revision']):
                    raise HTTPException(404)
                return FileResponse(path, filename=filename, media_type='video/webm',
                                    content_disposition_type='inline', headers={'Cache-Control': 'private, no-cache'})
            path = target / filename
            if not path.is_file() or path.is_symlink():
                raise HTTPException(404)
            return FileResponse(path, filename=filename, media_type='video/webm' if filename.endswith('webm') else 'image/png')

        @app.post('/api/transfers/inspect',status_code=201)
        async def transfer_inspect(file:UploadFile=File(...)):
            from studio_transfer import inspect,extract
            target=self.workspace.root/'imports'/uuid.uuid4().hex;target.mkdir(parents=True);path=target/'archive.zip';total=0
            try:
                with path.open('wb') as stream:
                    while chunk:=await file.read(4*1024**2):
                        total+=len(chunk)
                        if total>12*1024**3:raise ValueError('Archive exceeds 12 GB.')
                        stream.write(chunk)
                manifest=await asyncio.to_thread(inspect,path);await asyncio.to_thread(extract,path,target/'verified',manifest);write(target/'manifest.json',manifest)
            except (ValueError,OSError,KeyError,TypeError,Exception) as e:raise HTTPException(400,'Collection archive could not be verified: '+str(e))
            finally:await file.close()
            return dict(id=target.name,models=manifest['models'],bytes=total,folders=len(manifest.get('workspace',{}).get('folders',[])),profiles=len(manifest.get('profiles',[])))
        @app.post('/api/transfers/{identifier}/restore',status_code=201)
        async def transfer_restore(identifier:str,request:Request):
            if not ID.fullmatch(identifier):raise HTTPException(404)
            target=self.workspace.root/'imports'/identifier;manifest=read(target/'manifest.json')
            if not manifest:raise HTTPException(404)
            async with self.g['LOCK']:
                if (target/'restored.json').is_file():raise HTTPException(409,'This archive has already been restored.')
                try:label=name((await request.json()).get('name','Restored collection'))
                except ValueError as e:raise HTTPException(400,str(e))
                original=copy.deepcopy(self.workspace.data);profiles_path=self.g['PROFILES'].path;profile_bytes=profiles_path.read_bytes() if profiles_path.is_file() else None;created=[]
                try:
                    root=self.workspace.save_folder(dict(name=label,parent_id=''));folders={};old_folders=manifest.get('workspace',{}).get('folders',[])
                    for f in old_folders:folders[f['id']]=uuid.uuid4().hex
                    for f in old_folders:self.workspace.data['folders'].append(dict(id=folders[f['id']],name=name(f['name']),parent_id=folders.get(f.get('parent_id'),root['id']),created=time.time()))
                    for view in manifest.get('workspace',{}).get('views',[]):self.workspace.save_view(dict(name=view['name'],query=view['query'],filter=view['filter'],folder_id=folders.get(view['folder_id'],root['id'])))
                    profile_ids={};existing=self.g['PROFILES'].list()
                    for p in manifest.get('profiles',[]):
                        same=next((v for v in existing if v['settings']==p['settings'] and v['name']==p['name']),None)
                        if same:profile_ids[p['id']]=same['id'];continue
                        if p.get('builtin'):continue
                        title=p['name'][:46];suffix=1;candidate=title
                        while any(v['name'].casefold()==candidate.casefold() for v in existing):suffix+=1;candidate=title+' (import '+str(suffix)+')'
                        saved=self.g['PROFILES'].save(dict(name=candidate,settings=p['settings']));existing.append(saved);profile_ids[p['id']]=saved['id']
                    mapping={m['id']:uuid.uuid4().hex for m in manifest['models']}
                    for item in manifest['models']:
                        source=target/'verified'/'models'/item['id'];destination=self.output/mapping[item['id']]
                        if destination.resolve().parent!=self.output:raise ValueError('Restore target rejected.')
                        shutil.copytree(source,destination);created.append(destination)
                        for p in [destination/'settings.json',*destination.glob('Revisions/*/settings.json')]:
                            settings=read(p);parent=settings.get('parent_id')
                            settings.pop('finish_source_id', None)
                            settings.pop('keep_finishing_source', None)
                            if parent:
                                if parent in mapping:settings['parent_id']=mapping[parent]
                                else:settings.pop('parent_id',None);settings['external_parent_id']=parent
                            if settings.get('profile',{}).get('id') in profile_ids:settings['profile']['id']=profile_ids[settings['profile']['id']]
                            write(p,settings)
                        for p in [destination/'metadata.json',*destination.glob('Revisions/*/metadata.json')]:
                            metadata=read(p,{});metadata['folder_id']=folders.get(metadata.get('folder_id'),root['id']);write(p,metadata)
                        write(destination/'status.json',dict(state='done',stage='Restored from collection archive',progress=100,result=read(destination/'result.json',{})))
                    self.workspace.save();write(target/'restored.json',dict(ids=list(mapping.values()),created=time.time()));return dict(ids=list(mapping.values()),folder_id=root['id'])
                except Exception as e:
                    # Only newly allocated restore folders belong to this rollback.
                    for p in created:
                        if p.resolve().parent==self.output and ID.fullmatch(p.name):shutil.rmtree(p)
                    self.workspace.data=original;self.workspace.save()
                    if profile_bytes is None:profiles_path.unlink(missing_ok=True)
                    else:profiles_path.write_bytes(profile_bytes)
                    raise HTTPException(400,'The collection could not be restored; no models were replaced: '+str(e))

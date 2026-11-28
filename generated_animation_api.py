"""Personal animation routes over the same workspace queue as other computations."""
import asyncio
import logging
from pathlib import Path
from fastapi import HTTPException
from fastapi.responses import FileResponse
from api_contract import GeneratedAnimationCreate, GeneratedAnimationApply
from generated_animations import SOURCE_FILES, create_entry, discard_entry, library_path, list_records, record
from generated_animation_runtime import public_status
from studio_import import validate_glb
from studio_workspace import ID, read, write

TERMINAL = ('done','error','cancelled')
LOG = logging.getLogger(__name__)


def operation_read(path):
    try:
        return read(path,{})
    except FileNotFoundError:
        # A worker can finish and remove its request while this route checks it.
        return {}


def pending_application(library, outputs, operations, identifier):
    request_name='generated-animation-request.json'
    pending=[(file.parent,False) for file in outputs.glob(f'*/{request_name}')]
    if operations is not None:
        pending.extend((file.parent,True) for file in operations.glob('*/operation.json'))
    for folder,deferred in pending:
        if not ID.fullmatch(folder.name) or folder.resolve()!=folder:
            continue
        if operation_read(folder/'status.json').get('state') in TERMINAL:
            continue
        if deferred:
            operation=operation_read(folder/'operation.json')
            admitted=operation.get('generated_animation_id')
            if admitted is not None:
                if admitted==identifier:
                    return True
                continue
        request=operation_read(folder/request_name)
        if request.get('animation_id')==identifier and request.get('library_root')==str(library):
            return True
        if deferred and not request and operation_read(folder/'server-work.json').get('script')=='generated_animation_worker.py':
            # Older deferred jobs removed the request before publication. The
            # last generated clip in the staged settings is the one being added.
            clips=operation_read(folder/'settings.json').get('generated_animation_clips') or []
            if clips and clips[-1].get('id')==identifier:
                return True
    return False

def install(app,g):
    def root():return (g['STUDIO'].workspace.root/'generated-animations').resolve()
    def path(identifier):
        try:return library_path(root(),identifier)
        except ValueError as error:raise HTTPException(404,'Animation not found.') from error
    def enqueue(folder):
        if g.get('SHUTTING_DOWN'):raise HTTPException(503,'Studio is stopping.')
        if g.get('WORKSPACE_CONFIG'):g['launch_worker'](folder,'generated_animation_worker.py')
        else:g['STUDIO'].workspace.enqueue(folder.name)

    def unimate_status():
        from unimate_runtime import public_status as status
        engine=status(g['ROOT'])
        return dict(ready=bool(engine['ready']),label=engine.get('label','UniMate'),
                    backend=engine.get('backend','CUDA'),experimental=True,
                    message=engine.get('message') or engine.get('reason',''))

    def unimate_source(identifier):
        from unimate_runtime import target_options
        folder, model=g['STUDIO'].available(identifier)
        source=folder/'model.glb'
        result=model.get('result') or {}
        if source.resolve()!=source or not source.is_file():
            raise HTTPException(409,'The selected model is unavailable.')
        return source,result,target_options(source,result)

    @app.get('/api/my-animations')
    def generated_animation_library():
        kimodo=public_status(g['ROOT'])
        return dict(animations=list_records(root()),engine=kimodo,engines=dict(kimodo=kimodo,unimate=unimate_status()),
                    min_duration=2,max_duration=10,step=.5)

    @app.get('/api/my-animations/{identifier}')
    def generated_animation(identifier:str):
        motion=record(path(identifier))
        if motion is None:raise HTTPException(404,'Animation not found.')
        return motion

    @app.delete('/api/my-animations/{identifier}')
    async def delete_generated_animation(identifier:str):
        async with g['LOCK']:
            folder=path(identifier)
            motion=record(folder)
            if motion is None:raise HTTPException(404,'Animation not found.')
            workspace_config=g.get('WORKSPACE_CONFIG',{})
            publication_pending=workspace_config.get('publication_pending')
            process=g.get('PROCESS')
            latest=identifier==g.get('ACTIVE') and process is not None
            if (motion['state'] not in TERMINAL or latest and process.poll() is None
                    or publication_pending and publication_pending(identifier)):
                raise HTTPException(409,'Wait for this animation to finish, or cancel its generation first.')
            operations=g['animation_operations_root']() if workspace_config else None
            library=root()
            if await asyncio.to_thread(pending_application,library,Path(g['OUTPUT']),operations,identifier):
                raise HTTPException(409,'Wait until this animation finishes being added to the model.')
            if latest and g.get('LOG_HANDLE'):
                g['LOG_HANDLE'].close()
                g['LOG_HANDLE']=None
            try:
                await asyncio.to_thread(discard_entry,library,identifier)
            except ValueError as error:
                raise HTTPException(404,'Animation not found.') from error
            except OSError as error:
                raise HTTPException(409,'This animation is in use. Try deleting it again in a moment.') from error
            workspace=g['STUDIO'].workspace
            entries=workspace.queue['items']
            updated=[entry for entry in entries if entry['id']!=identifier]
            if len(updated)!=len(entries):
                workspace.queue['items']=updated
                try:
                    workspace.save_queue()
                except OSError:
                    LOG.warning('Could not save removal of the deleted animation from the completed queue.')
            return dict(ok=True)

    @app.get('/api/jobs/{identifier}/my-animations/options')
    def generated_animation_options(identifier:str):
        engine=unimate_status()
        if not engine['ready']:
            return dict(ready=False,reason=engine['message'],family=None,rig_bound=True)
        _,_,options=unimate_source(identifier)
        return dict(ready=bool(options['ready']),reason=options.get('reason',''),family=options.get('family'),rig_bound=True)

    @app.post('/api/my-animations',status_code=202)
    async def generate_animation(data:GeneratedAnimationCreate):
        async with g['LOCK']:
            if g.get('SHUTTING_DOWN'):raise HTTPException(503,'Studio is stopping.')
            arguments={}
            if data.engine=='unimate':
                engine=unimate_status()
                if not engine['ready']:raise HTTPException(503,engine['message'] or 'UniMate is unavailable.')
                source,result,options=await asyncio.to_thread(unimate_source,data.source_model_id)
                if not options['ready']:raise HTTPException(422,options['reason'])
                arguments=dict(source_path=source,source_result=result,family=options['family'])
            elif not public_status(g['ROOT'])['ready']:
                raise HTTPException(503,'Animation generation is not configured on this installation.')
            try:
                folder=await asyncio.to_thread(create_entry,root(),data.model_dump(),**arguments)
                enqueue(folder)
            except ValueError as error:raise HTTPException(400,str(error)) from error
            except OSError as error:
                if 'folder' in locals():
                    if data.engine=='unimate':
                        from generated_animation_runtime import clear_unimate_snapshot
                        await asyncio.to_thread(clear_unimate_snapshot,folder)
                    write(folder/'status.json',dict(state='error',stage='Unable to queue animation',progress=0))
                raise HTTPException(503,'Unable to queue animation generation.') from error
            return dict(id=folder.name,state='queued',status_url='/api/my-animations/'+folder.name)

    @app.post('/api/my-animations/{identifier}/cancel')
    async def cancel_generated_animation(identifier:str):
        async with g['LOCK']:
            folder=path(identifier)
            if read(folder/'status.json',{}).get('state') in TERMINAL:return dict(ok=True)
            if g['ACTIVE']==identifier and g['PROCESS'] is not None and g['PROCESS'].poll() is None:
                await asyncio.to_thread(g['stop_worker'])
            for item in g['STUDIO'].workspace.queue['items']:
                if item['id']==identifier:item['cancelled']=True
            g['STUDIO'].workspace.save_queue()
            if read(folder/'manifest.json',{}).get('engine')=='unimate':
                from generated_animation_runtime import clear_unimate_snapshot
                await asyncio.to_thread(clear_unimate_snapshot,folder)
            write(folder/'status.json',dict(state='cancelled',stage='Animation generation cancelled',progress=0))
            return dict(ok=True)

    @app.get('/api/my-animations/{identifier}/files/{filename}')
    def generated_animation_file(identifier:str,filename:str):
        folder=path(identifier)
        if filename not in SOURCE_FILES or read(folder/'status.json',{}).get('state')!='done':raise HTTPException(404)
        target=folder/filename
        if target.is_symlink() or target.resolve().parent!=folder or not target.is_file():raise HTTPException(404)
        return FileResponse(target,media_type={'preview.glb':'model/gltf-binary','skeleton.json':'application/json','motion.npz':'application/octet-stream'}[filename],
                            headers={'Cache-Control':'private, max-age=3600'})

    @app.post('/api/jobs/{identifier}/my-animations',status_code=202)
    async def apply_generated_animation(identifier:str,data:GeneratedAnimationApply):
        async with g['LOCK']:
            if g.get('SHUTTING_DOWN'):raise HTTPException(503,'Studio is stopping.')
            if not g.get('WORKSPACE_CONFIG'):g['require_idle']()
            library=path(data.animation_id);motion=record(library)
            if motion['state']!='done':raise HTTPException(409,'Choose a completed generated animation.')
            source,previous=g['STUDIO'].available(identifier)
            model=validate_glb(source/'model.glb')
            if motion['rig_bound']:
                from generated_creature_motion import validate_creature_target
                try:
                    validate_creature_target(model,read(library/'manifest.json'))
                except ValueError as error:
                    raise HTTPException(422,str(error)) from error
            else:
                if previous['settings'].get('creature_phase'):
                    raise HTTPException(422, 'Generated humanoid motions do not fit creature rigs.')
                if not model.get('skins'):raise HTTPException(409,'Add a humanoid rig to the model first.')
            if any(clip.get('name')==motion['clip_name'] for clip in model.get('animations',[])):
                raise HTTPException(409,'This generated animation is already attached to the model.')
            update_blend=(source/'model.blend').is_file()
            if update_blend and not g['find_blender']():raise HTTPException(503,'Blender is required to update this model’s Blender companion.')
            revision=str((source/'model.glb').stat().st_mtime_ns)
            result=previous.get('result') or {}
            recipe=dict(library_root=str(root()),animation_id=data.animation_id,in_place=data.in_place,
                        result=result,settings=previous['settings'],revision=revision,
                        update_model=True,update_blend=update_blend)
            if g.get('WORKSPACE_CONFIG'):
                target=await asyncio.to_thread(g['stage_animation_operation'],source,previous,recipe,revision,True)
            else:
                target=source
                write(source/'generated-animation-request.json',recipe)
                write(source/'status.json',dict(state='queued',stage='Updating animations',progress=5,
                                                operation='animation',result=result))
            try:g['launch_worker'](target,'generated_animation_worker.py')
            except OSError as error:
                if g.get('WORKSPACE_CONFIG'):
                    write(target/'status.json',dict(state='error',stage='Unable to queue animation transfer',progress=0))
                else:
                    (source/'generated-animation-request.json').unlink(missing_ok=True)
                    write(source/'status.json',dict(state='done',stage='Model preserved',progress=100,result=result))
                raise HTTPException(503,'Unable to queue animation transfer.') from error
            response=dict(id=identifier,state='queued',status_url='/api/v1/jobs/'+identifier)
            if g.get('WORKSPACE_CONFIG'):
                response.update(operation_id=target.name,status_url='/api/v1/animation-operations/'+target.name)
            return response

    g.update(generated_animation_library=generated_animation_library,generated_animation=generated_animation,
             generate_animation=generate_animation,cancel_generated_animation=cancel_generated_animation,
             delete_generated_animation=delete_generated_animation,
             generated_animation_file=generated_animation_file,apply_generated_animation=apply_generated_animation,
             generated_animations_root=root,generated_animation_options=generated_animation_options)

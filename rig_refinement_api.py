"""Inspect a finished humanoid and queue a linked rest-pose edit."""

import asyncio
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import uuid

from fastapi import HTTPException, Request

from studio_workspace import read, write


KIND = 'rig_refinement'
SCRIPT = 'rig_refinement_worker.py'
RECIPE = 'rig-refinement-request.json'


def install(app, g):
    route = '/api/jobs/{identifier}/rig-refinement'

    def source_model(identifier):
        folder, record = g['STUDIO'].available(identifier)
        model = g['rig_input_file'](folder, 'model.glb')
        result = record.get('result') or read(folder / 'result.json', {})
        return folder, model, record, result

    @app.get(route)
    async def rig_refinement_options(identifier: str):
        from rig_refinement import inspect_rig

        _, model, record, result = source_model(identifier)
        if record['settings'].get('creature_phase') or result.get('creature_rig'):
            return dict(available=False, reason='Choose a compatible humanoid rig.')
        try:
            return await asyncio.to_thread(inspect_rig, model, result.get('humanoid_mapping'))
        except (ValueError, OSError) as error:
            return dict(available=False, reason=str(error) or 'This rig cannot be edited.')

    @app.post(route, status_code=202)
    async def rig_refinement_save(identifier: str, request: Request):
        from rig_refinement import validate_refinement_against, validate_rig_refinement

        try:
            recipe = validate_rig_refinement(await g['rig_json'](request, 32 * 1024))
        except (TypeError, ValueError) as error:
            raise HTTPException(400, str(error) or 'Provide valid joint positions.') from error

        async with g['LOCK']:
            folder, model, record, result = source_model(identifier)
            if record['settings'].get('creature_phase') or result.get('creature_rig'):
                raise HTTPException(400, 'Choose a compatible humanoid rig.')
            if await asyncio.to_thread(g['rig_digest'], model) != recipe['revision']:
                raise HTTPException(409, 'The source rig changed. Reopen Edit rig before saving.')
            try:
                recipe = await asyncio.to_thread(validate_refinement_against, model, recipe,
                                                 result.get('humanoid_mapping'))
            except (ValueError, OSError) as error:
                raise HTTPException(400, str(error) or 'This rig cannot be edited.') from error
            recipe['joints'].sort(key=lambda joint: int(joint['id']))
            canonical = json.dumps(recipe, sort_keys=True, separators=(',', ':'), allow_nan=False)
            request_digest = hashlib.sha256(canonical.encode()).hexdigest()
            prior = next((entry for entry in reversed(g['STUDIO'].workspace.queue['items'])
                          if entry.get('rig_refinement_request') == request_digest
                          and entry.get('rig_refinement_source') == identifier
                          and not entry.get('cancelled')), None)
            if prior:
                state = read(g['OUTPUT'] / prior['id'] / 'status.json', {}).get('state')
                if state in ('queued', 'running', 'done'):
                    return dict(id=prior['id'], state=state, status_url=f"/api/v1/jobs/{prior['id']}")

            target = g['OUTPUT'] / uuid.uuid4().hex
            settings = dict(record['settings'], source_kind=KIND, asset_type='rigged',
                            parent_id=identifier, created=time.time())
            for key in ('finish_source_id', 'keep_finishing_source', 'workflow_id', 'workflow_input',
                        'profile_snapshot', 'original_file', 'source_filename', 'retry_of'):
                settings.pop(key, None)
            label = record['metadata'].get('display_name') or settings['name']
            suffix = ' · Refined rig'
            metadata = dict(record['metadata'], display_name=label[:80-len(suffix)].rstrip() + suffix,
                            favorite=False, review_state='review')

            from rig_refinement_worker import source_inventory
            try:
                inventory = await asyncio.to_thread(source_inventory, folder)
            except (ValueError, OSError) as error:
                raise HTTPException(409, str(error) or 'The prepared model files are unavailable.') from error
            workspace = g['STUDIO'].workspace
            try:
                with TemporaryDirectory(prefix='.rig-refine-', dir=g['OUTPUT']) as temporary:
                    staged = Path(temporary)
                    write(staged / RECIPE, dict(recipe=recipe, result=result, inventory=inventory))
                    write(staged / 'settings.json', settings)
                    write(staged / 'metadata.json', metadata)
                    write(staged / 'status.json', dict(state='queued', stage='Waiting to save the refined rig',
                                                     progress=0, operation=KIND))
                    staged.rename(target)
                if g['WORKSPACE_CONFIG']:
                    g['launch_worker'](target, SCRIPT, source_id=identifier)
                else:
                    workspace.enqueue(target.name)
                entry = next(item for item in workspace.queue['items'] if item['id'] == target.name)
                entry.update(rig_refinement_request=request_digest, rig_refinement_source=identifier)
                workspace.save_queue()
            except OSError as error:
                if target.is_dir():
                    write(target / 'status.json', dict(state='error', stage='Unable to queue the refined rig',
                                                       progress=0, operation=KIND))
                raise HTTPException(503, 'Unable to queue the refined rig.') from error
        return dict(id=target.name, state='queued', status_url=f'/api/v1/jobs/{target.name}')

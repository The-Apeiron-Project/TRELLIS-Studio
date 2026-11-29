import {icon} from './card-menu.js?v=2.6.1';
import {createPersonalMotionPreviews} from './personal-animation-previews.js?v=creature-centaur';

const familyOf = motion => motion.family || 'humanoid';
const engineNames = {kimodo:'Kimodo',unimate:'UniMate'};
const engineOf = motion => motion.engine || (motion.rig_bound || familyOf(motion)!=='humanoid'?'unimate':'kimodo');

export function createPersonalAnimationLibrary({api,getJob,canAdd,applyMotion,onCount}){
 const $=id=>document.getElementById(id),host=$('personalAnimationCards'),cards=new Map();
 const deleteDialog=$('personalMotionDeleteDialog'),deleteKeep=$('personalMotionDeleteKeep'),deleteConfirm=$('personalMotionDeleteConfirm');
 let previews=null;
 const activeStates=new Set(['queued','running']);
 const deleteStates=new Set(['done','error','cancelled']),deleted=new Set();
 let items=[],engines={},modernApi=false,humanoidEngine='kimodo',loaded=false,loading=false,reloadAgain=false,posting=false,visible=false,pollTimer=0,filter='',track='humanoid',transferId=null,loadError='';
 let targetCheck=null,deleteTarget=null,deleting=false;
 const drafts=new Map(),visitedTracks=new Set();
 const text=(tag,className,value)=>{const el=document.createElement(tag);el.className=className;el.textContent=value;return el;};
 const notice=(message,error=false)=>{$('personalMotionNotice').textContent=message;$('personalMotionNotice').classList.toggle('error',error);};
 const labelState=state=>({queued:'Queued',running:'Generating',done:'Saved',error:'Failed',cancelled:'Cancelled'})[state]||'Pending';
 const hasMotion=(target,motion)=>{
  if(!target)return false;
  if(Array.isArray(target.media?.animation_items))return !!motion.clip_name&&target.media.animation_items.some(clip=>clip.name===motion.clip_name);
  return target.settings?.generated_animation_clips?.some(clip=>clip.id===motion.id)??false;
 };
 const inView=()=>visible&&!$('rigPanel').hidden&&!document.hidden;
 const trackItems=()=>items.filter(motion=>(familyOf(motion)==='humanoid')===(track==='humanoid'));
 const engineKey=()=>track==='creature'?'unimate':humanoidEngine;
 const modelLabel=()=>track==='humanoid'?'rigged humanoid':'rigged creature';
 const familyMatches=family=>Boolean(family)&&((family==='humanoid')===(track==='humanoid'));
 const eligibleSource=()=>{
  const job=getJob();
  return job?.state==='done'&&job.media?.available!==false?job:null;
 };
 const sourceKey=job=>JSON.stringify([job.id,job.result?.revision,job.media?.animation_revision]);
 function currentOptions(job){
  return job&&targetCheck?.key===sourceKey(job)?targetCheck.options:null;
 }
 function readySource(){
  const job=eligibleSource(),options=currentOptions(job);
  return options?.ready&&familyMatches(options.family)?job:null;
 }
 function generationReady(){
  const key=engineKey();
  return !loadError&&engines[key]?.ready&&(key==='kimodo'||Boolean(readySource()));
 }
 function inspectSource(retry=false){
  const job=eligibleSource();
  if(!inView()||!$('personalAnimationComposer').open||loadError||engineKey()!=='unimate'||!engines.unimate?.ready||!job){
   if(targetCheck?.request){targetCheck.request.abort();targetCheck=null;}
   return;
  }
  const key=sourceKey(job);
  if(!retry&&targetCheck?.key===key)return;
  targetCheck?.request?.abort();
  const request=new AbortController(),check={key,request,options:null,error:''};
  targetCheck=check;
  api(`/api/jobs/${encodeURIComponent(job.id)}/my-animations/options`,{cache:'no-store',signal:request.signal})
   .then(options=>{check.options=options;})
   .catch(error=>{if(!request.signal.aborted)check.error=error.message;})
   .finally(()=>{check.request=null;if(targetCheck===check)updateEngine();});
 }
 function updateSubmit(){
  $('personalMotionGenerate').disabled=!generationReady()||posting||!$('personalMotionPrompt').value.trim();
  $('personalMotionGenerate').querySelector('span').textContent=posting?'Submitting…':'Generate animation';
  $('personalMotionEngineSelect').disabled=posting;
  $('personalMotionPromptCount').textContent=`${$('personalMotionPrompt').value.length} / 1000`;
 }
 function updateEngine(){
  const key=engineKey(),name=engineNames[key],engine=engines[key],bound=key==='unimate';
  let label=`Checking ${name}…`,message='',retry=false,unavailable=false;
  if(loadError){label='Library unavailable';message=loadError;retry=unavailable=true;}
  else if(loaded&&!engine?.ready){
   label=`${name} unavailable`;message=engine?.message||'';retry=unavailable=true;
  }else if(engine?.ready){
   label=`${name} ready`;
   if(bound){
    const job=eligibleSource(),options=currentOptions(job);
    if(!job||(options?.ready&&!familyMatches(options.family))){
     label=`Choose a ${modelLabel()}`;
    }else if(targetCheck?.key===sourceKey(job)&&targetCheck.error){
     label='Model check unavailable';message=targetCheck.error;retry=unavailable=true;
    }else if(!options){label='Checking the selected rig…';}
    else if(!readySource()){label='Selected rig unavailable';message=options.reason||`Choose a ${modelLabel()}.`;unavailable=true;}
    else{message=`Uses the rig of ${job.metadata?.display_name||job.settings?.name||'the selected model'}.`;}
   }
  }
  const status=$('personalMotionEngine');status.classList.toggle('unavailable',unavailable);status.classList.toggle('ready',!!generationReady());
  const labelNode=$('personalMotionEngineLabel'),detailNode=$('personalMotionEngineDetail');
  if(labelNode.textContent!==label)labelNode.textContent=label;
  if(detailNode.textContent!==message)detailNode.textContent=message;
  detailNode.hidden=!message;
  $('personalMotionRetry').hidden=!retry;
  $('personalMotionEngineChoice').hidden=track==='creature'||!engines.unimate;
  $('personalMotionEngineSelect').value=humanoidEngine;
  $('personalMotionExamples').hidden=bound;
  $('personalMotionDurationField').hidden=bound;
  $('personalMotionFixedDuration').hidden=!bound;
  $('personalMotionPromptHelp').textContent=bound?'Describe one clear action that fits the selected model.':'Use English. Describe one clear full-body action and how it ends.';
  $('personalMotionPrompt').placeholder=track==='humanoid'?'A person walks forward, slows down and comes to a relaxed stop.'
   :['bird','dragon'].includes(currentOptions(eligibleSource())?.family)?'Flap twice, then hold the wings steady.':'Take two slow steps, then stop.';
  updateSubmit();
 }
 function updateComposer(){
  const composer=$('personalAnimationComposer');
  composer.hidden=!visible||(track==='creature'&&loaded&&!engines.unimate&&!loadError);
  if(!composer.hidden&&loaded&&!visitedTracks.has(track)){composer.open=!trackItems().length;visitedTracks.add(track);}
  inspectSource();updateEngine();
 }
 function switchTrack(workspace){
  if(track===workspace)return;
  const composer=$('personalAnimationComposer');
  const fields=['personalMotionPrompt','personalMotionName','personalMotionSeed'].map($);
  drafts.set(track,[composer.open,...fields.map(field=>field.value)]);
  track=workspace;
  const [open,...values]=drafts.get(track)||[];
  composer.open=Boolean(open);
  fields.forEach((field,index)=>{field.value=values[index]??'';});
 }
 function populate(motion){
  const sourceEngine=engineOf(motion);
  if(track==='humanoid'&&engines[sourceEngine])humanoidEngine=sourceEngine;
  $('personalAnimationComposer').open=true;
  $('personalMotionPrompt').value=motion.prompt||'';$('personalMotionName').value=motion.name||'';
  if(sourceEngine==='kimodo')$('personalMotionDuration').value=motion.duration||5;
  $('personalMotionSeed').value=Number.isInteger(motion.seed)?motion.seed:'';
  updateDuration();updateComposer();$('personalMotionPrompt').focus();$('personalAnimationComposer').scrollIntoView({block:'nearest',behavior:'smooth'});
 }
 function updateDuration(){$('personalMotionDurationValue').value=Number($('personalMotionDuration').value).toLocaleString('en-US')+' s';}
 async function transfer(motion){
  const target=getJob();if(!canAdd(target,motion)||transferId||motion.state!=='done'||hasMotion(target,motion))return;
  transferId=motion.id;updateTarget();notice(`Adding “${motion.name}” to the selected model…`);
  try{
   const result=await applyMotion(target,motion);
   notice(result.ok?'Animation added. Your saved motion stays ready to reuse.':result.error,!result.ok);
  }catch(error){notice(error.message,true);}
  finally{transferId=null;updateTarget();}
 }
 function confirmDelete(entry){
  const motion=entry.motion;
  if(deleteDialog.open||!deleteStates.has(motion.state)||motion.id===transferId)return;
  deleteTarget=motion.id;
  $('personalMotionDeleteName').textContent=motion.name||'Untitled motion';
  $('personalMotionDeleteError').textContent='';
  deleteDialog.showModal();
 }
 deleteKeep.onclick=()=>{if(!deleting)deleteDialog.close();};
 deleteDialog.addEventListener('cancel',event=>{if(deleting)event.preventDefault();});
 deleteDialog.querySelector('form').onsubmit=async event=>{
  event.preventDefault();
  if(deleting||!deleteDialog.open)return;
  const id=deleteTarget,motion=items.find(item=>item.id===id),error=$('personalMotionDeleteError');
  if(!motion||!deleteStates.has(motion.state)||id===transferId){
   error.textContent='This card is unavailable for deletion.';
   return;
  }
  deleting=deleteConfirm.disabled=deleteKeep.disabled=true;
  deleteConfirm.querySelector('span').textContent='Deleting…';
  error.textContent='';
  try{
   await api(`/api/my-animations/${encodeURIComponent(id)}`,{method:'DELETE'});
   const index=[...host.children].indexOf(cards.get(id)?.card);
   deleted.add(id);
   items=items.filter(item=>item.id!==id);
   deleteDialog.close();
   if(inView()){
    render();
    const action='.personal-motion-delete:not([hidden]):not(:disabled)';
    const next=host.children[index]?.querySelector(action)||host.children[index-1]?.querySelector(action)||$('animationSearch');
    next.focus();
   }
   notice('Animation deleted from My animations.');
   void reload();
  }catch(failure){error.textContent=failure.message;}
  finally{
   deleting=deleteConfirm.disabled=deleteKeep.disabled=false;
   deleteConfirm.querySelector('span').textContent='Delete card';
   if(deleteDialog.open)deleteKeep.focus();
  }
 };
 function makeCard(motion){
  const card=text('article','animation-card personal-motion-card','');card.dataset.animationId=motion.id;
  const preview=text('div','motion-preview personal-motion-preview',''),chip=text('span','motion-chip','');
  const remove=text('button','quiet personal-motion-delete','');
  remove.type='button';remove.setAttribute('aria-haspopup','dialog');remove.title='Delete from My animations';remove.append(icon('trash'));
  preview.append(remove,icon('motion'),chip);
  const body=text('div','personal-motion-card-body',''),title=text('h3','',''),prompt=text('p','personal-motion-prompt','');
  const meta=text('div','personal-motion-meta',''),stage=text('p','personal-motion-stage','');stage.setAttribute('role','status');
  const progress=document.createElement('progress');progress.max=100;progress.setAttribute('aria-label','Animation generation progress');
  const actions=text('div','personal-motion-actions',''),add=text('button','primary',''),secondary=text('button','quiet personal-motion-secondary','');
  add.type=secondary.type='button';add.append(icon('plus'),document.createTextNode('Add to model'));actions.append(add,secondary);body.append(title,prompt,meta,stage,progress,actions);card.append(preview,body);
  const entry={card,preview,chip,title,remove,prompt,meta,stage,progress,add,secondary,motion,previewUrl:null,release:null};
  add.onclick=()=>transfer(entry.motion);
  remove.onclick=()=>confirmDelete(entry);
  secondary.onclick=async()=>{
   const current=entry.motion;
   if(!activeStates.has(current.state)){populate(current);return;}
   secondary.disabled=true;
   try{await api(`/api/my-animations/${encodeURIComponent(current.id)}/cancel`,{method:'POST'});await reload();}
   catch(error){notice(error.message,true);}
   finally{secondary.disabled=false;}
  };
  cards.set(motion.id,entry);return entry;
 }
 function render(){
  const library=trackItems(),matching=library.filter(motion=>`${motion.name} ${motion.prompt??''}`.toLocaleLowerCase('en').includes(filter));
  for(const [id,entry] of cards)if(!matching.some(motion=>motion.id===id)){entry.release?.();entry.card.remove();cards.delete(id);}
  host.querySelector('.personal-motion-empty')?.remove();
  for(const [index,motion] of matching.entries()){
   const entry=cards.get(motion.id)||makeCard(motion);entry.motion=motion;
   entry.card.dataset.state=motion.state;entry.title.textContent=motion.name||'Untitled motion';entry.title.title=motion.name||'';entry.prompt.textContent=motion.prompt||'';entry.prompt.title=motion.prompt||'';
   entry.remove.hidden=!deleteStates.has(motion.state);
   entry.remove.setAttribute('aria-label',`Delete ${entry.title.textContent} from My animations`);
   entry.chip.textContent=motion.state==='done'?(motion.preview_url?'GENERATED · 3D':'GENERATED'):labelState(motion.state).toUpperCase();
   const family=familyOf(motion),label=family[0].toUpperCase()+family.slice(1);
   entry.meta.textContent=[engineNames[engineOf(motion)],track==='creature'&&family!=='creature'?label:null,Number.isFinite(motion.duration)?`${motion.duration.toLocaleString('en-US')} s`:null,Number.isFinite(motion.fps)?`${motion.fps} fps`:null].filter(Boolean).join(' · ');
   entry.stage.textContent=motion.error||((activeStates.has(motion.state)||motion.state==='cancelled')?motion.stage||labelState(motion.state):'');entry.stage.hidden=!entry.stage.textContent;
   entry.progress.hidden=!activeStates.has(motion.state);if(Number.isFinite(motion.progress)&&motion.progress>0)entry.progress.value=motion.progress;else entry.progress.removeAttribute('value');
   entry.add.hidden=motion.state!=='done';entry.secondary.textContent=activeStates.has(motion.state)?'Cancel generation':'Use prompt';
   entry.secondary.hidden=!activeStates.has(motion.state)&&(!motion.prompt||!engines[engineOf(motion)]);
   if(motion.state==='done'&&motion.preview_url&&entry.previewUrl!==motion.preview_url){
    entry.release?.();entry.preview.querySelectorAll('canvas,.personal-preview-toggle').forEach(el=>el.remove());entry.previewUrl=motion.preview_url;delete entry.preview.dataset.error;
    previews??=createPersonalMotionPreviews();entry.release=previews.attach(entry.preview,motion);
   }
   if(motion.state==='done'&&!motion.preview_url)entry.preview.dataset.error='Preview unavailable';
   entry.preview.classList.toggle('personal-preview-pending',motion.state!=='done');
   const current=host.children[index];if(current!==entry.card)host.insertBefore(entry.card,current||null);
  }
  if(!matching.length){
   const empty=text('div','personal-motion-empty','');empty.append(icon(loaded?'motion':'rotate'));
   const header=!loaded?'Loading your library…':loadError?'Your library could not be loaded':filter?'No matching animations'
    :track==='creature'?'No saved creature animations yet':'No saved humanoid animations yet';
   const detail=loadError?'Retry the connection to see your saved motions.':filter?'Try another name or movement.':'';
   empty.append(text('h3','',header));if(loaded&&detail)empty.append(text('p','',detail));
   host.append(empty);
  }
  $('animationAvailableCount').textContent=`${matching.length} ${matching.length===1?'motion':'motions'}`;onCount(library.length);updateTarget();
 }
 function updateTarget(){
  const target=getJob();
  for(const entry of cards.values()){
   const compatible=canAdd(target,entry.motion),allowed=compatible&&!transferId;
   const present=hasMotion(target,entry.motion),adding=transferId===entry.motion.id;
   const bound=entry.motion.rig_bound??engineOf(entry.motion)==='unimate';
   entry.remove.disabled=adding;
   entry.add.disabled=!allowed||present;entry.add.title=present?'This animation is already on the selected model'
    :bound?'Requires the source rig or an identical skeleton'
    :!compatible?'Select a compatible rig to add this motion':'Add this animation to the selected model';
   entry.add.replaceChildren(icon(adding?'rotate':present?'check':'plus'),document.createTextNode(adding?'Adding…':present?'Added':'Add to model'));
  }
 }
 function schedule(){clearTimeout(pollTimer);pollTimer=0;if(inView())pollTimer=setTimeout(reload,items.some(motion=>activeStates.has(motion.state))?1800:10000);}
 async function reload(){
  if(loading){reloadAgain=true;return;}loading=true;$('personalMotionRefresh').disabled=true;
  try{
   const data=await api('/api/my-animations',{cache:'no-store'});
   const received=Array.isArray(data.animations)?data.animations:[];
   items=received.filter(motion=>!deleted.has(motion.id));
   deleted.clear();
   modernApi=Boolean(data.engines);
   engines={kimodo:data.engine||{ready:false},...data.engines};
   if(!engines[humanoidEngine])humanoidEngine='kimodo';
   loaded=true;loadError='';
   const slider=$('personalMotionDuration');slider.min=data.min_duration??2;slider.max=data.max_duration??10;slider.step=data.step??.5;
   $('personalMotionMinDuration').textContent=slider.min+' seconds';$('personalMotionMaxDuration').textContent=slider.max+' seconds';updateDuration();
  }catch(error){loaded=true;loadError=error.message;}
  finally{loading=false;$('personalMotionRefresh').disabled=false;updateComposer();if(visible)render();schedule();if(reloadAgain){reloadAgain=false;queueMicrotask(reload);}}
 }
 $('personalMotionForm').onsubmit=async event=>{
  event.preventDefault();if(posting||!generationReady()||!$('personalMotionForm').reportValidity())return;
  const prompt=$('personalMotionPrompt').value.trim();if(!prompt)return;
  const key=engineKey(),bound=key==='unimate',source=readySource(),submittedTrack=track;
  const payload={prompt,duration:bound?2:Number($('personalMotionDuration').value)};
  if(modernApi)payload.engine=key;
  if(bound)payload.source_model_id=source.id;
  const name=$('personalMotionName').value.trim(),seed=$('personalMotionSeed').value;if(name)payload.name=name;if(seed!=='')payload.seed=Number(seed);
  posting=true;updateSubmit();notice('Submitting your movement…');
  try{await api('/api/my-animations',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});if(submittedTrack===track)$('personalAnimationComposer').open=false;notice('Animation queued. You can keep working while it generates.');await reload();}
  catch(error){notice(error.message,true);}
  finally{posting=false;updateSubmit();}
 };
 $('personalAnimationComposer').addEventListener('toggle',()=>{inspectSource();updateEngine();});
 $('personalMotionPrompt').oninput=updateSubmit;$('personalMotionDuration').oninput=updateDuration;
 $('personalMotionEngineSelect').onchange=event=>{humanoidEngine=event.target.value;updateComposer();};
 $('personalMotionRetry').onclick=()=>{
  if(!loadError&&engineKey()==='unimate'&&engines.unimate?.ready){inspectSource(true);updateEngine();}
  else reload();
 };
 $('personalMotionRefresh').onclick=reload;
 for(const button of document.querySelectorAll('[data-motion-example]')){for(const existing of button.querySelectorAll('svg.ui-icon'))existing.remove();button.prepend(icon('motion'));button.onclick=()=>{$('personalMotionPrompt').value=button.dataset.motionExample;updateSubmit();$('personalMotionPrompt').focus();};}
 const onVisibility=()=>{previews?.setActive(inView());updateComposer();if(inView())reload();else{clearTimeout(pollTimer);pollTimer=0;}};
 new MutationObserver(onVisibility).observe($('rigPanel'),{attributes:true,attributeFilter:['hidden']});document.addEventListener('visibilitychange',onVisibility);
 updateSubmit();
 return {
  setVisible(value,query='',workspace=track){
   switchTrack(workspace);
   visible=value;filter=query;previews?.setActive(inView());
   updateComposer();
   if(value){render();if(!loaded)reload();else schedule();}
   else{onCount(trackItems().length);clearTimeout(pollTimer);pollTimer=0;}
  },
  search(query){filter=query;if(visible)render();},findClip(name){return items.find(motion=>motion.clip_name===name);},updateTarget,reload,
 };
}

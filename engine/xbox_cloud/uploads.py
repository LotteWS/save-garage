# Copyright (C) 2026 LotteWS. GNU GPL v3; see LICENSE.
"""Game-independent, version-checked replacement of existing Connected Storage files."""
import copy
import uuid
from pathlib import Path
from . import workspaces
from .backup import backup,verify,select_container
from .common import ToolError,read_json,require_gta6,write_json,safe_file,sha,canonical,now
from .storage import atoms_of,rebuild_manifest,reference_fingerprint


def prepare(workspace,selected,mode,directory):
    if mode not in ('edited','restore'):raise ToolError('Unknown upload mode')
    workspace=Path(workspace).resolve();w,b=workspaces.load(workspace)
    names=list(dict.fromkeys(selected))
    if not names:raise ToolError('Select at least one save container')
    if any(n not in {c['name'] for c in w['containers']} for n in names):raise ToolError('Unknown selected container')
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=False)
    plan={'schema':1,'id':uuid.uuid4().hex,'mode':mode,'workspace':str(workspace),
          'backup_sha256':sha((workspace/'backup.json').read_bytes()),'target':b['target'],'containers':[],'createdAt':now()}
    for name in names:
        original=select_container(b,name)
        files=next(c['files'] for c in w['containers'] if c['name']==name);changes=[]
        for f in files:
            a=next(a for a in original['atoms'] if a['name']==f['name'])
            source=a['path'] if mode=='restore' else f['path']
            raw=safe_file(workspace,source).read_bytes()
            if mode=='edited' and sha(raw)==a['sha256']:continue
            relative=f"payload/{len(plan['containers']):04d}/{len(changes):04d}.bin"
            p=safe_file(directory,relative);p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(raw)
            changes.append({'name':f['name'],'source':source,'path':relative,'size':len(raw),'sha256':sha(raw),'atom':str(uuid.uuid4()).upper()+',binary'})
        if changes:
            if not name.lower().endswith(',savedgame'):raise ToolError('This container does not use the supported savedGame update protocol')
            plan['containers'].append({'name':name,'displayName':original['container'].get('displayName',name),'changes':changes})
    if not plan['containers']:raise ToolError('No local changes to upload')
    write_json(directory/'plan.json',plan,exclusive=True)
    return plan


def validate_plan(directory):
    directory=Path(directory);p=read_json(directory/'plan.json');root=Path(p['workspace'])
    if p.get('schema')!=1 or p.get('mode') not in ('edited','restore'):raise ToolError('Unsupported upload plan')
    w,b=workspaces.load(root)
    if b['target']!=p['target'] or sha((root/'backup.json').read_bytes())!=p['backup_sha256']:raise ToolError('Original backup changed after upload preview')
    seen=set();new_ids=set()
    for container in p['containers']:
        if container['name'] in seen:raise ToolError('Duplicate planned container')
        seen.add(container['name']);c=select_container(b,container['name']);old={a['name']:a for a in c['atoms']}
        changes=container['changes']
        if not changes or len({a['name'] for a in changes})!=len(changes):raise ToolError('Empty or duplicate planned changes')
        files={f['name']:f['path'] for x in w['containers'] if x['name']==container['name'] for f in x['files']}
        for a in changes:
            if a['name'] not in old:raise ToolError('Upload would add an unbacked file')
            expected_source=old[a['name']]['path'] if p['mode']=='restore' else files[a['name']]
            if a['source']!=expected_source:raise ToolError('Unexpected planned source file')
            atoms_of({'atoms':[{'name':a['name'],'atom':a['atom'],'size':a['size']}]})
            ident=a['atom'].split(',')[0].lower()
            if ident in new_ids:raise ToolError('Duplicate new object identifier')
            new_ids.add(ident)
            raw=safe_file(directory,a['path']).read_bytes()
            if len(raw)!=a['size'] or sha(raw)!=a['sha256'] or raw!=safe_file(root,expected_source).read_bytes():
                raise ToolError('Local files changed after preview; prepare the upload again')
    if not seen:raise ToolError('Empty upload plan')
    return p,b


def same_target(a,b):
    return all(str(a.get(k,''))==str(b.get(k,'')) for k in ('xuid','title_id','scid','pfn'))


def execute(storage,directory,after_path,progress=lambda *args,**kwargs:None,after_selected=None):
    directory=Path(directory);plan,source=validate_plan(directory);require_gta6(plan['target']);require_gta6(storage.target)
    if not same_target(plan['target'],storage.target) or storage.identity.xuid!=plan['target']['xuid']:raise ToolError('The connected account or game differs from the upload preview')
    if storage.http.audit.environment!='microsoft-live' and not storage.http.mock:raise ToolError('Unsupported transport environment')
    if source['environment']!=storage.http.audit.environment:raise ToolError('Backup and connection environments differ')
    journal={'schema':1,'target':plan['target'],'plan':str(directory/'plan.json'),'startedAt':now(),'outcome':'in-progress',
             'before':str(directory/'before-upload'),'containers':[],'events':[],'cloud_verified':False}
    locked=False;updated=False;update_attempted=False
    def record(stage,atom=None,**fields):
        journal['events'].append({'time':now(),'stage':stage,**({'atom':atom} if atom else {}),**fields})
        journal['stage']=stage;write_json(directory/'journal.json',journal);progress(stage)
    record('Preflight')
    try:
        storage.acquire_lock();locked=True;record('AcquireLock')
        selected=[c['name'] for c in plan['containers']]
        fresh=backup(storage,directory/'before-upload',selected=selected);record('IndependentBackupVerified')
        preflight={}
        ids={a['atom'].split(',')[0].lower() for c in fresh['containers'] for a in c['atoms']}
        containers,_=storage.list_containers()
        for c in containers:
            if c['fileName'] not in selected:
                manifest,_=storage.manifest(c['fileName'])
                ids.update(a['atom'].split(',')[0].lower() for a in atoms_of(manifest))
        for entry in plan['containers']:
            before=select_container(fresh,entry['name']);old=select_container(source,entry['name'])
            if not before.get('etag'):raise ToolError('The server returned no version; upload refused')
            if {a['name'] for a in before['atoms']}!={a['name'] for a in old['atoms']}:raise ToolError('The cloud file set differs from this backup')
            if plan['mode']=='edited':
                original_manifest=read_json(safe_file(Path(plan['workspace']),old['manifest_path']))
                latest_manifest=read_json(safe_file(directory/'before-upload',before['manifest_path']))
                if not old.get('etag') or before['etag']!=old['etag'] or canonical(original_manifest)!=canonical(latest_manifest):
                    raise ToolError('Cloud save changed since download; download a fresh copy before editing')
            if any(a['atom'].split(',')[0].lower() in ids for a in entry['changes']):raise ToolError('New object identifier conflicts with an existing cloud object')
            preflight[entry['name']]=before
        for entry in plan['containers']:
            name=entry['name'];before=preflight[name]
            current,response=storage.manifest(name);old=read_json(safe_file(directory/'before-upload',before['manifest_path']))
            etag=response.headers.get('etag') or before['etag']
            if canonical(current)!=canonical(old) or etag!=before['etag']:raise ToolError('Concurrent cloud modification; no further save will be written')
            replacements={}
            for a in entry['changes']:
                storage.upload_atom(a['atom'].split(',')[0],safe_file(directory,a['path']).read_bytes(),record)
                replacements[a['name']]={'atom':a['atom'],'size':a['size']}
            intended=rebuild_manifest(current,replacements)
            again,rr=storage.manifest(name)
            if canonical(again)!=canonical(current) or (rr.headers.get('etag') and rr.headers['etag']!=etag):raise ToolError('Cloud changed while preparing files; no index update performed')
            expected={a['name']:{'size':a['size'],'sha256':a['sha256']} for a in before['atoms']}
            expected.update({a['name']:{'size':a['size'],'sha256':a['sha256']} for a in entry['changes']})
            status={'name':name,'state':'index-update-started','intended':intended,'expected':expected}
            journal['containers'].append(status);record('BeforeUpdateSavedGame')
            update_attempted=True
            storage.update(before['container'],intended,etag);updated=True;record('UpdateSavedGame')
            returned,_=storage.manifest(name)
            if reference_fingerprint(returned)!=reference_fingerprint(intended):raise ToolError('Cloud reference verification failed')
            for atom in atoms_of(returned):
                raw=storage.download(atom['atom']);want=expected[atom['name']]
                if len(raw)!=want['size'] or sha(raw)!=want['sha256']:raise ToolError('Cloud readback differs from the local files')
            status['state']='verified';record('CloudReadbackVerified')
        journal['cloud_verified']=True;journal['outcome']='verified'
        try:
            backup(storage,after_path,selected=after_selected or [c['container']['fileName'] for c in source['containers']]);journal['after']=str(after_path)
        except Exception as exc:
            journal['warning']='refresh_failed';journal['refresh_error']=type(exc).__name__
        record('Complete')
        return journal
    except Exception as exc:
        journal['outcome']='partial-or-uncertain' if journal['containers'] else 'not-written'
        record('Failed',error_type=type(exc).__name__,index_update_confirmed=updated)
        raise
    finally:
        if locked:
            try:storage.release_lock(uploaded=updated or update_attempted);record('ReleaseLock')
            except Exception as exc:
                journal['lock_release_failed']=True;record('ReleaseLockFailed',error_type=type(exc).__name__)


def reconcile(storage,directory):
    directory=Path(directory);journal=read_json(directory/'journal.json');plan=read_json(directory/'plan.json')
    if not same_target(journal['target'],storage.target):raise ToolError('Journal belongs to another game or account')
    result=[]
    for entry in journal['containers']:
        actual,_=storage.manifest(entry['name']);matches=reference_fingerprint(actual)==reference_fingerprint(entry['intended'])
        if matches:
            for a in atoms_of(actual):
                raw=storage.download(a['atom']);want=entry['expected'][a['name']]
                if len(raw)!=want['size'] or sha(raw)!=want['sha256']:matches=False;break
        result.append({'name':entry['name'],'verified':matches})
    verified=len(result)==len(plan['containers']) and all(r['verified'] for r in result)
    return {'cloud_verified':verified,'containers':result,'before':journal['before'],'read_only':True}

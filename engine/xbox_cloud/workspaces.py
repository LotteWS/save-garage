# Copyright (C) 2026 LotteWS. GNU GPL v3; see LICENSE.
"""Immutable raw cloud backups with a separate, explicitly editable file tree."""
import re
import os
import shutil
from pathlib import Path
from .backup import verify
from .common import ToolError,read_json,write_json,safe_file,sha,canonical,now


def safe_name(value):
    name=re.sub(r'[<>:"/\\|?*\x00-\x1f]','_',str(value)).strip(' .')[:100]
    if not name or name.upper().split('.')[0] in {'CON','PRN','AUX','NUL',*[f'COM{i}' for i in range(1,10)],*[f'LPT{i}' for i in range(1,10)]}:name='file_'+name
    return name


def create(root):
    root=Path(root).resolve();backup=verify(root)
    entries=[]
    for container in backup['containers']:
        files=[]
        for j,atom in enumerate(container['atoms']):
            relative=f"editable/{safe_name(container['container']['fileName'])}/{j:04d}-{safe_name(atom['name'])}"
            dest=safe_file(root,relative);dest.parent.mkdir(parents=True,exist_ok=True)
            with dest.open('xb') as f:f.write(safe_file(root,atom['path']).read_bytes())
            files.append({'name':atom['name'],'path':relative})
        entries.append({'name':container['container']['fileName'],'files':files})
    workspace={'schema':1,'backup_sha256':sha((root/'backup.json').read_bytes()),'target':backup['target'],'containers':entries}
    write_json(root/'workspace.json',workspace,exclusive=True)
    return workspace


def load(root):
    root=Path(root).resolve();backup=verify(root)
    workspace=read_json(root/'workspace.json')
    if workspace.get('schema')!=1 or workspace.get('target')!=backup['target'] or workspace.get('backup_sha256')!=sha((root/'backup.json').read_bytes()):
        raise ToolError('Workspace does not match its original backup')
    original={c['container']['fileName']:c for c in backup['containers']}
    if len(workspace['containers'])!=len(original) or {c['name'] for c in workspace['containers']}!=set(original):raise ToolError('Workspace container set differs from backup')
    paths=set()
    for container in workspace['containers']:
        atoms={a['name']:a for a in original[container['name']]['atoms']}
        files=container['files']
        if len(files)!=len(atoms) or {f['name'] for f in files}!=set(atoms):raise ToolError('Workspace file set differs from backup')
        for f in files:
            if not f['path'].startswith('editable/') or f['path'] in paths:raise ToolError('Invalid or duplicate editable file path')
            p=safe_file(root,f['path']);paths.add(f['path'])
            if not p.is_file():raise ToolError('An editable file is missing: '+f['name'])
    return workspace,backup


def describe(root):
    workspace,backup=load(root);root=Path(root)
    original={c['container']['fileName']:c for c in backup['containers']}
    result=[]
    for container in workspace['containers']:
        c=original[container['name']];atoms={a['name']:a for a in c['atoms']};files=[]
        for f in container['files']:
            p=safe_file(root,f['path']);raw=p.read_bytes();a=atoms[f['name']]
            files.append({**f,'size':len(raw),'originalSize':a['size'],'changed':sha(raw)!=a['sha256']})
        result.append({'name':container['name'],'displayName':c['container'].get('displayName',container['name']),
                       'savedAt':c['container'].get('clientFileTime'),'files':files,'changed':sum(f['changed'] for f in files)})
    return result


def copy_workspace(root,destination):
    root=Path(root).resolve();destination=Path(destination).resolve();b=verify(root)
    members={'backup.json',*b['files']}
    if (root/'workspace.json').exists():
        w,_=load(root);members.add('workspace.json');members.update(f['path'] for c in w['containers'] for f in c['files'])
    destination.mkdir(parents=True,exist_ok=False)
    for name in members:
        target=safe_file(destination,name);target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(safe_file(root,name),target)
    if not (destination/'workspace.json').exists():create(destination)
    load(destination)
    return destination


def extend(root, incoming):
    root, incoming = Path(root).resolve(), Path(incoming).resolve()
    workspace, original = load(root)
    extra, added = load(incoming)
    if original['target'] != added['target'] or original['environment'] != added['environment']:
        raise ToolError('Download belongs to another account or game')
    names = {c['name'] for c in workspace['containers']}
    if names.intersection(c['name'] for c in extra['containers']):
        raise ToolError('A selected slot has already been downloaded')
    shared = {'title_metadata.json', 'container-index.json'}
    files = set(added['files']) - shared
    files.update(f['path'] for c in extra['containers'] for f in c['files'])
    for name in files:
        if safe_file(root, name).exists():
            raise ToolError('A download file already exists')
    old_backup = (root / 'backup.json').read_bytes()
    old_workspace = (root / 'workspace.json').read_bytes()
    original['containers'].extend(added['containers'])
    original['files'].update({name: added['files'][name] for name in set(added['files']) - shared})
    original['scope'] = {'kind': 'selected', 'containers': [c['container']['fileName'] for c in original['containers']]}
    original['updated_utc'] = now()
    workspace['containers'].extend(extra['containers'])
    moved = []
    try:
        for name in sorted(files):
            source, destination = safe_file(incoming, name), safe_file(root, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)
            moved.append((source, destination))
        write_json(root / 'backup.next.json', original)
        workspace['backup_sha256'] = sha((root / 'backup.next.json').read_bytes())
        write_json(root / 'workspace.next.json', workspace)
        os.replace(root / 'backup.next.json', root / 'backup.json')
        os.replace(root / 'workspace.next.json', root / 'workspace.json')
        load(root)
    except Exception:
        (root / 'backup.json').write_bytes(old_backup)
        (root / 'workspace.json').write_bytes(old_workspace)
        for source, destination in reversed(moved):
            if destination.is_file():
                source.parent.mkdir(parents=True, exist_ok=True)
                os.replace(destination, source)
        raise

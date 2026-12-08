# Copyright (C) 2026 LotteWS. GNU GPL v3; see LICENSE.
"""Retail Xbox cloud branch. Uses the existing local editor and ASAV codec unchanged."""
import atexit
import base64
import copy
import json
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from . import backup, catalog, discovery, errors, uploads, workspaces
from .common import GTA6_TITLE_ID, ToolError, now, read_json, require_gta6, safe_file, sha


def gta_vi(name):
    return re.sub(r'[^a-z0-9]', '', name.casefold()) in {'grandtheftautovi', 'grandtheftauto6', 'gtavi', 'gta6'}


# In an editor's session folder (1.53.0): the save each slot opened with, as the download held it (<slot>), and the sha256 of
# what the editor last wrote into the download for it (<slot>.written), so an Undo puts the opened save back (prepare_edits)
BASE_DIR = 'xbox-base'
STAMP_RE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}_[0-9]{6}')


def cloud_time(value):
    """A container's clientFileTime (ISO 8601) as ISO 8601 in UTC, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def stamp():
    return datetime.now().astimezone().strftime('%Y-%m-%d_%H-%M-%S_%f')


class Controller:
    def __init__(self, app):
        self.app = app
        self.root = app.DATA / 'xbox-cloud'
        self.broker = self.storage = None
        self.identity = None
        self.games = []
        self.target = None
        self.batch = None
        self.saves = []
        self.catalog = []
        self.catalog_versions = {}
        self.catalog_id = None
        self.catalog_at = None
        self.downloaded_at = None
        self.previous = None
        self.previous_active = False
        self.current_workspace = None
        self.round_started = stamp()
        self.editor = None
        self.exported = None
        self.transfer = None
        self.restore_point = None
        self.restored = False
        self.sent = False                       # this download is the cloud read back after a send (adopt)
        self._pending = None                    # pending()'s answer, kept while the editable files stay as they are
        atexit.register(self.close)

    def close(self):
        if self.storage:
            self.storage.http.close()
        elif self.broker:
            self.broker.close()
        self.storage = self.broker = None
        self.catalog = []
        self.catalog_versions = {}
        self.catalog_id = None
        self.catalog_at = None

    def public(self):
        with self.app.LOCK:
            current = self.current_workspace if self.previous_active else {'batch': self.batch, 'saves': self.saves, 'downloaded_at': self.downloaded_at}
            fields = ('container', 'slot', 'title', 'percent', 'savedAt', 'cloudAt', 'replaced')
            return {'supported': os.name == 'nt', 'experimental': True, 'tested': False, 'identity': self.identity,
                    'games': [{'id': g['id'], 'name': g['name']} for g in self.games],
                    'connected': self.storage is not None, 'batch': self.batch.name if self.batch else None,
                    'catalog': copy.deepcopy(self.catalog), 'catalogId': self.catalog_id,
                    'catalogAt': self.catalog_at, 'downloadedAt': self.downloaded_at,
                    'downloaded': [s['container'] for s in current['saves']], 'previous': copy.deepcopy(self.previous),
                    'previousActive': self.previous_active,
                    'currentBatch': current['batch'].name if current['batch'] else None,
                    'currentDownloadedAt': current['downloaded_at'],
                    'currentSaves': [{k: v for k, v in s.items() if k in fields} for s in current['saves']],
                    'folder': str(self.batch) if self.batch else None, 'backupFolder': str(self.exported) if self.exported else None,
                    'hasDownloadDirectory': (self.root / 'downloads').is_dir(),
                    'saves': [{k: v for k, v in s.items() if k in ('container', 'slot', 'title', 'percent', 'savedAt', 'cloudAt', 'replaced')} for s in self.saves],
                    'restored': bool(self.batch and self.restored),
                    'editorActive': bool(self.batch and self.app.STATE.get('xboxCloudSession') == self.batch.name),
                    'keys': self.app.xbox_keys() is not None,
                    'transfer': copy.deepcopy(self.transfer), 'canRestore': self.restore_point is not None,
                    'pending': len(self.pending()), 'sent': bool(self.batch and self.sent)}

    def broker_for(self, target=None):
        from . import native_bridge
        return native_bridge.start(target, data_dir=self.root, scripts_dir=Path(__file__).parent / 'windows', log=self.app.log)

    def sign_in(self):
        # Sign-in never silently selects or confirms the account used for writing.
        self.activate_current()
        self.leave_editor()
        self.close()
        self.identity = self.target = None
        self.games = []
        self.batch = self.editor = self.exported = self.restore_point = self.transfer = None
        self.saves = []
        self.downloaded_at = self.previous = None
        self.restored = self.sent = False
        self.app.stage('xbox_signing_in')
        broker = self.broker_for()
        try:
            games = [g for g in discovery.discover(broker) if g['ready'] and g['id'] == GTA6_TITLE_ID]
            self.identity = {'gamertag': broker.state.get('gamertag', ''), 'xuid': broker.state['xuid']}
            self.games = games
        finally:
            broker.close()
        self.app.stage('xbox_account_ready')

    def confirm(self, title_id):
        from .native_bridge import NativeIdentity
        from .storage import Storage
        from .transport import Transport
        game = next((g for g in self.games if g['id'] == title_id), None)
        if not game or not self.identity:
            raise ToolError('xbox_game_missing')
        require_gta6(game['target'])
        self.close()
        self.app.stage('xbox_connecting')
        broker = self.broker_for(game['target'])
        try:
            identity = NativeIdentity(broker)
            storage = Storage(Transport(broker), identity, game['target'])
            storage.list_containers()           # require actual cloud read permission, not a cached token
        except Exception:
            broker.close()
            raise
        self.broker, self.storage, self.target = broker, storage, game['target']
        self.app.stage('xbox_connected')

    def require_connection(self):
        if not self.storage:
            raise ToolError('xbox_not_connected')
        self.storage.identity.validate()

    def list_slots(self):
        self.require_connection()
        self.activate_current()
        self.leave_editor()
        self.batch = self.editor = self.exported = self.transfer = self.restore_point = None
        self.saves = []
        self.downloaded_at = self.previous = None
        self.restored = self.sent = False
        self._pending = None
        self.round_started = stamp()
        self.catalog, self.catalog_versions, self.catalog_id = [], {}, None
        self.catalog_at = None
        self.app.stage('xbox_listing')
        rows, versions = catalog.scan(self.storage, self.app.xboxsave)
        self.catalog, self.catalog_versions = rows, versions
        self.catalog_id = uuid.uuid4().hex
        self.catalog_at = now()
        self.app.stage('xbox_slots_ready')

    def previous_download(self):
        self.previous = None
        root = self.root / 'downloads'
        if not root.is_dir():
            return
        xuid = self.identity['xuid'] if self.identity else None
        folders = sorted((p for p in root.iterdir() if p.is_dir() and STAMP_RE.fullmatch(p.name) and p.name < self.round_started), reverse=True)
        for folder in folders:
            if not (folder / 'backup.json').is_file():
                continue
            try:
                w, b = workspaces.load(folder)
                if xuid is not None and str(b['target'].get('xuid')) != str(xuid):
                    continue
                saves = self.story_saves(folder, b, w, original_only=True)
                if not saves:
                    raise ToolError('xbox_previous_unavailable')
                fields = ('container', 'slot', 'title', 'percent', 'savedAt', 'cloudAt', 'replaced')
                self.previous = {'batch': folder.name, 'downloadedAt': b.get('updated_utc', b['created_utc']),
                                 'folder': str(folder), 'saves': [{k: v for k, v in s.items() if k in fields} for s in saves]}
                return
            except (OSError, ValueError, KeyError, TypeError, ToolError, self.app.xboxsave.XboxSaveError) as exc:
                raise ToolError('xbox_previous_unavailable') from exc

    def activate_current(self):
        if not self.previous_active:
            return
        self.leave_editor()
        for name, value in self.current_workspace.items():
            setattr(self, name, value)
        self.previous_active = False
        self.current_workspace = None

    def open_previous_editor(self, batch, fetch_keys=False):
        if not self.previous or batch != self.previous['batch']:
            raise ToolError('xbox_previous_unavailable')
        folder = Path(self.previous['folder'])
        workspace, original = workspaces.load(folder)
        if self.identity and str(original['target'].get('xuid')) != str(self.identity['xuid']):
            raise ToolError('xbox_account_changed')
        saves = self.story_saves(folder, original, workspace)
        if not saves:
            raise ToolError('xbox_no_story_saves')
        if self.previous_active and self.batch == folder:
            self.open_editor(fetch_keys)
            return
        self.activate_current()
        self.leave_editor()
        names = ('batch', 'saves', 'editor', 'exported', 'transfer', 'restore_point', 'restored', 'sent', 'downloaded_at', '_pending')
        self.current_workspace = {name: getattr(self, name) for name in names}
        self.previous_active = True
        self.batch, self.saves, self.editor = folder, saves, None
        self.exported = self.transfer = self.restore_point = self._pending = None
        self.restored = True
        self.sent = (folder / 'sent.json').is_file()
        self.downloaded_at = original.get('updated_utc', original['created_utc'])
        try:
            self.open_editor(fetch_keys)
        except Exception:
            self.activate_current()
            raise

    def download_selected(self, selected, catalog_id):
        if not self.catalog_id or catalog_id != self.catalog_id:
            raise ToolError('xbox_slots_refresh')
        if not isinstance(selected, list) or not selected or any(not isinstance(n, str) for n in selected) or len(selected) != len(set(selected)):
            raise ToolError('xbox_slots_select')
        if not set(selected) <= set(self.catalog_versions):
            raise ToolError('xbox_slots_refresh')
        self.activate_current()
        downloaded = {s['container'] for s in self.saves}
        fresh = [name for name in selected if name not in downloaded]
        if not fresh:
            raise ToolError('xbox_slots_select')
        self.download(fresh, self.catalog_versions)

    def download(self, selected=None, versions=None):
        self.require_connection()
        self.leave_editor()
        self.app.stage('xbox_downloading')
        if self.batch and selected is not None:
            incoming = self.root / 'incoming'
            incoming.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='download-', dir=incoming) as temporary:
                part = Path(temporary) / 'batch'
                backup.backup(self.storage, part, selected=selected, versions=versions)
                workspaces.create(part)
                workspaces.extend(self.batch, part)
            folder = self.batch
            w, b = workspaces.load(folder)
        else:
            folder = self.root / 'downloads' / stamp()
            b = backup.backup(self.storage, folder, selected=selected, versions=versions)
            w = workspaces.create(folder)
        self.batch, self.saves, self.editor = folder, self.story_saves(folder, b, w), None
        self.downloaded_at = b.get('updated_utc', b['created_utc'])
        self._pending = None
        self.exported = self.transfer = self.restore_point = None
        self.restored = self.sent = False
        self.app.stage('xbox_downloaded')

    def story_saves(self, folder, b, w, original_only=False):
        """The story saves of a download: one per container holding a "Save Game Data" ASAV the game wrote (version 2,
        checksum, its "Save Game Header" next to it). What a card shows (title, percentage, time) comes from the save
        the next send would write: the editable copy, once a save was put there; replaced says so. savedAt is the
        time the game wrote in the save's header (0x20), cloudAt when the console last stored the container in the
        cloud (the container's clientFileTime), when the service gives it."""
        saves = []
        X = self.app.xboxsave
        for c in b['containers']:
            atoms = {a['name']: a for a in c['atoms']}
            if X.BLOB_DATA not in atoms or X.BLOB_HEADER not in atoms:
                continue
            raw = safe_file(folder, atoms[X.BLOB_DATA]['path']).read_bytes()
            try:
                h = X.parse_header(raw)
                X.check_story_header(h, len(raw))
                if h.version != X.XBOX or not h.checksum_ok:
                    continue
                if safe_file(folder, atoms[X.BLOB_HEADER]['path']).read_bytes() != X.save_game_header(raw):
                    continue
            except X.XboxSaveError:
                continue                    # settings/profile/unknown containers remain in the raw backup
            files = next(x['files'] for x in w['containers'] if x['name'] == c['container']['fileName'])
            save = {'container': c['container']['fileName'], 'slot': h.slot,
                    'original': atoms[X.BLOB_DATA]['path'],
                    'dataPath': next(x['path'] for x in files if x['name'] == X.BLOB_DATA),
                    'headerPath': next(x['path'] for x in files if x['name'] == X.BLOB_HEADER),
                    'cloudAt': cloud_time(c['container'].get('clientFileTime')), 'replaced': None}
            shown = h
            try:
                edited = safe_file(folder, save['dataPath']).read_bytes()
                if not original_only and edited != raw:
                    eh = X.parse_header(edited)
                    X.check_story_header(eh, len(edited))
                    shown = eh
                    save['replaced'] = read_json(folder / 'placed.json').get(save['container']) if (folder / 'placed.json').is_file() else None
            except (OSError, ValueError, X.XboxSaveError, ToolError):
                pass
            self.show(save, shown)
            saves.append(save)
        return saves

    @staticmethod
    def show(save, h):
        save.update(title=h.title, percent=round(h.percent, 2) if math.isfinite(h.percent) else None,
                    savedAt=datetime.fromtimestamp(h.time, timezone.utc).isoformat())

    def restore_last(self, xuid=None):
        """The newest complete download in the data folder (xbox-cloud/downloads/<time>), so coming back to the page
        shows it and Open download directory opens it (1.52.0, Pilliwinx). With xuid, only a download of that account.
        The raw backup is checked again (backup.verify) before it counts; a damaged or unfinished one is passed over."""
        if self.batch is not None:
            return
        root = self.root / 'downloads'
        try:
            folders = sorted((p for p in root.iterdir() if STAMP_RE.fullmatch(p.name) and p.is_dir()), reverse=True)
        except OSError:
            return
        for folder in folders:
            try:
                w, b = workspaces.load(folder)
                if xuid is not None and str(b['target'].get('xuid')) != str(xuid):
                    continue
                saves = self.story_saves(folder, b, w)
            except (OSError, ValueError, KeyError, TypeError, ToolError, self.app.xboxsave.XboxSaveError):
                continue
            self.batch, self.saves, self.editor, self.restored = folder, saves, None, True
            self.exported = self.transfer = self.restore_point = None
            self.sent = (folder / 'sent.json').is_file()
            return

    def leave_editor(self):
        if self.app.STATE.get('xboxCloudSession'):
            self.editor = {k: self.app.STATE.get(k) for k in self.app.SESSION_FIELDS}
            self.app.STATE.update(self.app.LOCAL_PREVIOUS, localEdit=False)
            self.app.STATE.pop('xboxCloudSession', None)
            self.app.LOCAL_PREVIOUS.clear()
            self.app.CACHE.clear()

    def open_editor(self, fetch_keys=False):
        if not self.batch or not self.saves:
            raise ToolError('xbox_no_story_saves')
        if self.app.STATE.get('xboxCloudSession') == self.batch.name:
            return
        if self.app.STATE.get('localEdit'):
            raise ToolError('busy')
        if self.editor:
            self.app.LOCAL_PREVIOUS.update({k: self.app.STATE.get(k) for k in self.app.SESSION_FIELDS})
            self.app.STATE.update(self.editor, localEdit=True, xboxCloudSession=self.batch.name)
            self.app.CACHE.clear()
            return
        keys = self.app.xbox_keys()
        if keys is None and fetch_keys:
            self.app.xbox_fetch_keys()
            keys = self.app.xbox_keys()
        if keys is None:
            raise ToolError('xbox_keys_missing')
        decoded = []
        for save in self.saves:
            raw = safe_file(self.batch, save['dataPath']).read_bytes()
            jsav, _ = self.app.xboxsave.decode(raw, keys)
            self.app.validate_recovery(jsav)
            decoded.append((save, jsav))
        if len({s['slot'] for s, _ in decoded}) != len(decoded):
            raise ToolError('xbox_slot_mismatch')
        first, jsav = decoded[0]
        self.app.open_decrypted(first['slot'], jsav, first['title'], saved_at=first['savedAt'], in_job=True)
        session = Path(self.app.STATE['session'])
        slots = []
        for save, jsav in decoded:
            name = 'sdimg_SAVEDATA' + save['slot']
            folder = session / 'dec' / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / save['slot']).write_bytes(jsav)
            slot = self.app.read_slot(name, folder, standalone=True)
            slot.update(subtitle=save['title'], savedAt=save['savedAt'], percent=save['percent'],
                        xboxContainer=save['container'])
            slots.append(slot)
            base = session / BASE_DIR
            base.mkdir(exist_ok=True)
            (base / save['slot']).write_bytes(safe_file(self.batch, save['dataPath']).read_bytes())
        self.app.STATE.update(slots=slots, fileCount=len(slots), xboxCloudSession=self.batch.name)
        self.editor = {k: self.app.STATE.get(k) for k in self.app.SESSION_FIELDS}
        self.app.stage('xbox_editor_ready')

    def prepare_edits(self):
        """The editor's saved edits written into the download's editable files (each edited save encoded again, its
        Save Game Header made from it), then every changed story pair checked. Returns the changed containers.
        Since 1.53.0 this also runs each time the editor saves or undoes edits (sync), not only on Send to Xbox. Before,
        edits saved in the editor stayed in its session until a send: closing or restarting Save Garage in between
        (an update restart too) lost them, and Send to Xbox then said xbox_no_changes (Discord, 6 Dec 2026). A save
        whose edits were undone gets back the save the editor opened (BASE_DIR), only while the download still holds
        what the editor wrote for it: a prepared file put in the editable folder by hand stays."""
        if not self.batch:
            raise ToolError('xbox_no_download')
        X = self.app.xboxsave
        context = self.app.STATE if self.app.STATE.get('xboxCloudSession') else self.editor
        keys = self.app.xbox_keys()
        if context:
            for slot in context['slots']:
                save = next(s for s in self.saves if s['container'] == slot['xboxContainer'])
                data = safe_file(self.batch, save['dataPath'])
                base = Path(context['session']) / BASE_DIR / slot['inner']
                written = base.with_name(base.name + '.written')
                if slot['modified']:
                    raw = X.encode((Path(context['session']) / 'edited' / slot['inner']).read_bytes(),
                                   safe_file(self.batch, save['original']).read_bytes(), keys, version=X.XBOX)
                elif written.is_file() and base.is_file() and sha(data.read_bytes()) == written.read_text('ascii').strip():
                    raw = base.read_bytes()             # the edits were undone: the save it opened with
                else:
                    continue
                if data.read_bytes() != raw:
                    data.write_bytes(raw)
                    safe_file(self.batch, save['headerPath']).write_bytes(X.save_game_header(raw))
                if base.parent.is_dir():
                    if slot['modified']:
                        written.write_text(sha(raw), 'ascii')
                    else:
                        written.unlink(missing_ok=True)
        # The operations page also allows prepared ASAVs in the editable directory. Validate every changed
        # story pair, and refuse edits to unrecognised containers instead of sending arbitrary game data.
        changed = [c for c in workspaces.describe(self.batch) if c['changed']]
        allowed = {s['container']: s for s in self.saves}
        for c in changed:
            if c['name'] not in allowed or any(f['changed'] and f['name'] not in (X.BLOB_DATA, X.BLOB_HEADER) for f in c['files']):
                raise ToolError('xbox_only_story_saves')
            s = allowed[c['name']]
            raw = safe_file(self.batch, s['dataPath']).read_bytes()
            h = X.parse_header(raw)
            if h.slot != s['slot'] or h.version != X.XBOX:
                raise ToolError('xbox_slot_mismatch')
            if keys is None:
                raise ToolError('xbox_keys_missing')
            decoded, _ = X.decode(raw, keys)     # authenticates the complete ASAV before any network write
            self.app.validate_recovery(decoded)
            safe_file(self.batch, s['headerPath']).write_bytes(X.save_game_header(raw))
        return [c['name'] for c in changed]

    def target_save(self, container):
        if not self.batch:
            raise ToolError('xbox_no_download')
        save = next((s for s in self.saves if s['container'] == container), None)
        if not save:
            raise ToolError('xbox_no_such_slot')
        return save

    def import_prepared(self, container, raw):
        """A prepared ASAV for one of the downloaded slots. Since 1.52.0 one made for another slot or platform (someone
        else's save) is moved into this slot first (platforms.fit_slot), instead of xbox_slot_mismatch."""
        save = self.target_save(container)
        keys = self.app.xbox_keys()
        if keys is None:
            raise ToolError('xbox_keys_missing')
        X = self.app.xboxsave
        h = X.parse_header(raw)
        X.check_story_header(h, len(raw))
        raw = bytes(raw[:h.end])
        if h.slot != save['slot'] or h.version != X.XBOX:
            raw = self.app.platforms.fit_slot(raw, keys, save['slot'])
        self.put(save, raw, {'from': 'file', 'slot': h.slot, 'title': h.title})

    def place(self, upload, number, container):
        """1.52.0: a save opened from this computer (a file, a folder or a zip: /api/platform/inspect keeps it, as the
        PS5 flow's Open a save does) put into one of this account's own cloud slots, in place of the save there. The
        save inside stays byte for byte as it is; only what ties it to a slot changes (platforms.fit_slot). A decrypted
        PS5 save, which comes without a container, is packed under the header of the save it replaces. Nothing is sent
        until Send to Xbox, which downloads a fresh backup first; the download's own backup is never changed."""
        save = self.target_save(container)
        keys = self.app.xbox_keys()
        if keys is None:
            raise ToolError('xbox_keys_missing')
        if not isinstance(number, int) or isinstance(number, bool):
            raise ToolError('xbox_no_such_save')
        X, P = self.app.xboxsave, self.app.platforms
        data, info = self.app.platform_upload(upload)
        got = P.extract(info.get('fileName') or '', data, number, keys)
        jsav = got['jsav']
        if got.get('container') is not None:
            try:
                raw = P.fit_slot(got['container'], keys, save['slot'], expect=jsav)
            except X.XboxSaveError as e:
                if e.code != 'xbox_container_mismatch':
                    raise
                # a decrypted save next to a container that holds another state of it: the save given is packed
                raw = P.make_asav(jsav, keys, save['slot'], X.XBOX, container=got['container'])
        else:
            raw = P.make_asav(jsav, keys, save['slot'], X.XBOX, template=safe_file(self.batch, save['original']).read_bytes())
        back, _ = X.decode(raw, keys)
        if back != jsav:
            raise ToolError('xbox_verify_failed')
        self.put(save, raw, {'from': info.get('fileName') or '', 'slot': got.get('slot'), 'title': got.get('title') or ''})

    def put(self, save, raw, source):
        X = self.app.xboxsave
        jsav, h = X.decode(raw, self.app.xbox_keys())
        if h.slot != save['slot'] or h.version != X.XBOX:
            raise ToolError('xbox_slot_mismatch')
        self.app.validate_recovery(jsav)
        self.prepare_edits()                    # keep edits already saved in the other slots
        self.leave_editor()
        self.editor = None
        safe_file(self.batch, save['dataPath']).write_bytes(raw)
        safe_file(self.batch, save['headerPath']).write_bytes(X.save_game_header(raw))
        placed = read_json(self.batch / 'placed.json') if (self.batch / 'placed.json').is_file() else {}
        placed[save['container']] = save['replaced'] = dict(source, replacing=save['title'])
        (self.batch / 'placed.json').write_text(json.dumps(placed), 'utf-8')
        self.show(save, h)
        self.app.stage('xbox_prepared')

    def upload(self, restore=False):
        self.require_connection()
        operation = uuid.uuid4().hex
        self.transfer = {'id': operation, 'status': 'running', 'restore': restore}
        try:
            if restore:
                if not self.restore_point:
                    raise ToolError('xbox_no_restore')
                root, selected = self.restore_point
                if not (root / 'workspace.json').exists():
                    workspaces.create(root)
            else:
                selected = self.prepare_edits()
                if not selected:
                    # xbox_sent_already: this download is the cloud read back after a send, and nothing changed since
                    raise ToolError('xbox_sent_already' if self.sent else 'xbox_no_changes')
                root = self.batch
            directory = self.root / 'transfers' / operation
            uploads.prepare(root, selected, 'restore' if restore else 'edited', directory)
            journal = uploads.execute(self.storage, directory, directory / 'after-upload',
                                      progress=lambda s: self.app.stage('xbox_uploading'),
                                      after_selected=[c['container']['fileName'] for c in backup.verify(self.batch)['containers']])
            if not journal['cloud_verified']:
                raise ToolError('xbox_readback_failed')
            if not restore:
                self.restore_point = (Path(journal['before']), selected)
            try:
                self.adopt(journal, restore)
            except Exception as e:                  # the send itself is done and checked: only the next one needs a download
                self.app.log('The download could not be updated to the saves just sent (%s). Download saves again before '
                             'you send more edits.' % (getattr(e, 'detail', None) or str(e) or type(e).__name__))
            # Never permit a stale local snapshot to overwrite a newer cloud revision on the next send.
            self.transfer.update(status='verified')
            self.app.stage('xbox_restored' if restore else 'xbox_uploaded')
        except Exception:
            self.transfer.update(status='error')
            if not restore and 'directory' in locals() and (directory / 'journal.json').exists():
                journal = read_json(directory / 'journal.json')
                if journal.get('containers'):
                    before = Path(journal['before'])
                    backup.verify(before)
                    self.restore_point = (before, selected)
            raise

    def adopt(self, journal, restore=False):
        """After a verified send or restore: the cloud as Save Garage read it back then (the journal's 'after' backup)
        becomes the download, copied to downloads/<time> as Download saves would make it, with sent.json saying it
        came from a send. The editor stays open with its edits. Before 1.53.0 the download stayed the one from before
        the send, so the next send (more edits, or the same download again after a restart) was always refused with
        xbox_cloud_changed: the cloud held the send itself (Discord, 6 Dec 2026). Without a read-back (the journal's
        'warning': refresh_failed) the download stays as it was. True when adopted."""
        after = journal.get('after')
        if not after or not self.batch:
            return False
        folder = self.root / 'downloads' / stamp()
        workspaces.copy_workspace(Path(after), folder)
        (folder / 'sent.json').write_text(json.dumps({'restore': bool(restore), 'from': self.batch.name}), 'utf-8')
        w, b = workspaces.load(folder)
        saves = self.story_saves(folder, b, w)
        if {s['container'] for s in saves} != {s['container'] for s in self.saves}:
            raise ToolError('the saves read back are not the ones downloaded')
        old = self.batch.name
        self.batch, self.saves, self.restored, self.sent = folder, saves, False, not restore
        if self.app.STATE.get('xboxCloudSession') == old:
            self.app.STATE['xboxCloudSession'] = folder.name
        return True

    def pending(self):
        """The containers Send to Xbox would write now: those whose story save in the editable files isn't the one
        downloaded, and those with edits the editor saved that aren't written there yet (sync failed, BASE_DIR's
        .written isn't what the file holds). Kept while the files' sizes and times and the edited saves stay the same
        (state.xboxCloud is read every poll)."""
        if not self.batch:
            return []
        context = self.app.STATE if self.app.STATE.get('xboxCloudSession') else self.editor
        edited = {s['xboxContainer']: s['inner'] for s in (context or {}).get('slots') or [] if s.get('modified')}
        try:
            key = (self.batch, context and context.get('session'), tuple(sorted(edited)),
                   tuple((s['container'], st.st_size, st.st_mtime_ns) for s in self.saves
                         for st in [safe_file(self.batch, s['dataPath']).stat()]))
            if not self._pending or self._pending[0] != key:
                out = []
                for s in self.saves:
                    raw = safe_file(self.batch, s['dataPath']).read_bytes()
                    written = Path(context['session']) / BASE_DIR / (edited[s['container']] + '.written') if s['container'] in edited else None
                    if raw != safe_file(self.batch, s['original']).read_bytes() or \
                            (written and not (written.is_file() and written.read_text('ascii').strip() == sha(raw))):
                        out.append(s['container'])
                self._pending = (key, out)
            return list(self._pending[1])
        except (OSError, ToolError):
            return []

    def sync(self):
        """After the editor saved or undid edits (app.xbox_sync): written into the download now (prepare_edits)."""
        if self.batch and self.app.STATE.get('xboxCloudSession') == self.batch.name:
            self.prepare_edits()

    def choose_backup(self):
        if not self.batch:
            raise ToolError('xbox_no_download')
        self.prepare_edits()
        script = ("[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
                  "Add-Type -AssemblyName System.Windows.Forms; $d=New-Object System.Windows.Forms.FolderBrowserDialog; "
                  "$d.Description='Choose a backup directory'; if($d.ShowDialog() -eq 'OK'){[Console]::Write($d.SelectedPath)}")
        from .native_bridge import powershell
        result = subprocess.run([powershell(), '-NoProfile', '-STA', '-Command', script],
                                capture_output=True, text=True, encoding='utf-8', timeout=300, creationflags=self.app.NOWIN)
        if result.returncode:
            raise ToolError('xbox_folder_failed')
        if not result.stdout.strip():
            self.app.stage('xbox_backup_cancelled')
            return
        self.exported = workspaces.copy_workspace(self.batch, Path(result.stdout.strip()) / stamp())
        self.app.stage('xbox_backup_saved')

    def open_folder(self, which):
        p = self.exported if which == 'backup' else self.batch or self.root / 'downloads'
        if not p or not p.is_dir():
            raise ToolError('xbox_no_download')
        os.startfile(str(p))

    def dispatch(self, action, body):
        if os.name != 'nt':
            raise self.app.Fail('xbox_windows_required')
        if action == 'app':
            os.startfile(r'shell:AppsFolder\Microsoft.GamingApp_8wekyb3d8bbwe!Microsoft.Xbox.App')
            return {'opened': True}
        if action == 'folder':
            if body.get('which') == 'current':
                current = self.current_workspace['batch'] if self.previous_active else self.batch
                path = current or self.root / 'downloads'
                if not path.is_dir():
                    raise self.app.Fail('xbox_no_download')
                os.startfile(str(path))
                return {'opened': True}
            if body.get('which') == 'previous':
                if not self.previous:
                    raise self.app.Fail('xbox_no_download')
                path = Path(self.previous['folder'])
                if not path.is_dir():
                    raise self.app.Fail('xbox_no_download')
                os.startfile(str(path))
                return {'opened': True}
            if body.get('which') not in ('download', 'backup'):
                raise self.app.Fail('bad_request')
            self.open_folder(body.get('which'))
            return {'opened': True}
        operations = {'signin': self.sign_in, 'confirm': lambda: self.confirm(str(body.get('titleId', ''))),
                      'previous': self.previous_download,
                      'editprevious': lambda: self.open_previous_editor(str(body.get('batch') or ''), body.get('fetchKeys') is True),
                      'usecurrent': self.activate_current,
                      'backcurrent': self.activate_current,
                      'list': self.list_slots,
                      'download': lambda: self.download_selected(body.get('containers'), body.get('catalogId')),
                      'editor': lambda: self.open_editor(body.get('fetchKeys') is True),
                      'upload': self.upload, 'restore': lambda: self.upload(True), 'backup': self.choose_backup,
                      'prepared': lambda: self.import_prepared(str(body.get('container') or ''), bytes(body.get('data') or b'')),
                      'place': lambda: self.place(str(body.get('upload') or ''), body.get('save'), str(body.get('container') or '')),
                      'leave': self.leave_editor}
        if action not in operations:
            raise self.app.Fail('bad_request')
        # Writing to the cloud save needs the page's own confirmation in the request, never just a POST.
        if action in ('upload', 'restore') and body.get('confirmed') is not True:
            raise self.app.Fail('xbox_confirm_needed')
        if action in ('list', 'download', 'upload', 'restore') and not self.storage:
            raise self.app.Fail('xbox_not_connected')
        def run():
            try:
                if os.name != 'nt':
                    raise ToolError('xbox_windows_required')
                operations[action]()
            except ToolError as e:
                # The broker's and the service's common failures get their own codes and messages (errors.py);
                # anything else is still xbox_cloud_failed, with the reason in the job log's details.
                raise self.app.Fail(*errors.classify(e)) from None
            except self.app.xboxsave.XboxSaveError as e:
                raise self.app.Fail(e.code, e.detail) from None
        return {'job': self.app.start_job('xbox-' + action, run)}

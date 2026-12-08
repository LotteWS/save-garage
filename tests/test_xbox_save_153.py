"""Xbox cloud saves, 1.53.0: edits that didn't get sent (Discord, 6 Dec 2026, Save Garage 1.52.0).

- "FAIL xbox_no_changes": edits saved in the Xbox editor stayed in the editor's session until Send to Xbox, so closing or
  restarting Save Garage in between lost them. They go into the download's editable files as soon as they are saved
  now (Controller.sync), and an Undo puts back the save the editor opened.
- "cloud save changed" each time: after a send the download stayed the one from before it, so the next send was always
  refused (the cloud held the send). The cloud read back after the send becomes the download now (Controller.adopt).
- Outfit editor and Saved outfits edits reach the send like any other edit.
- The page: Save edits' own refusals (the Outfit editor's check, a refused request) show in the bar next to the button,
  and the Xbox steps say plainly when there is nothing to send. Synthetic saves only; nothing contacts Xbox."""
import copy
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_xbox_cloud as TX                              # noqa: E402  (puts engine/ on the path)
import app                                                # noqa: E402
import xboxsave as X                                      # noqa: E402
from xbox_cloud.common import ToolError                   # noqa: E402
from xbox_cloud.controller import Controller, BASE_DIR    # noqa: E402
from test_xboxsave import KEYS, jsav_like, section, SCRIPT, template   # noqa: E402
import test_outfits as T                                  # noqa: E402
import test_outfit_editor as TOE                          # noqa: E402
from test_money_cash import save as cash_save             # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def outfit_jsav(cash=12):
    """A story save with money (money.scan, which every opened save must pass) and the outfits test's PlayerAppearance."""
    ents, secs, _, _, _ = app.money._load(T.save(lucia=T.own_outfit(), lucia_owned=T.OWN, app=None))
    _, cash_secs, _, _, _ = app.money._load(cash_save((cash, 34)))
    secs = list(secs)
    secs[1] = cash_secs[1]                                # the money test's stats section
    return jsav_like([(e[0], t) for e, t in zip(ents, secs)],
                     [(app.money.SEC_LEDGER, section(SCRIPT, app.money.SEC_LEDGER, {'$0x45a134ec': {}}))])


class Storage(TX.MemoryStorage):
    def __init__(self):
        with patch.object(TX, 'story_jsav', outfit_jsav):
            super().__init__()


class Base(unittest.TestCase):
    storage = TX.MemoryStorage                            # test_xbox_cloud's saves: money to edit

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.old_state, self.old_job, self.old_previous = copy.deepcopy(app.STATE), copy.deepcopy(app.JOB), dict(app.LOCAL_PREVIOUS)
        self.patches = [patch.object(app, 'DATA', self.data), patch.object(app, 'xbox_keys', lambda: KEYS)]
        for p in self.patches:
            p.start()
        app.STATE.update(localEdit=False, session=None, slots=[], user=None, xboxCloudSession=None)
        app.JOB.update(status='idle')
        app.LOCAL_PREVIOUS.clear()
        self.c = self.controller()
        self.c.storage = self.storage()
        self.patches.append(patch.object(app, '_XBOX_CLOUD', self.c))   # what app.xbox_sync reaches
        self.patches[-1].start()

    def controller(self):
        return Controller(app)

    def tearDown(self):
        self.c.close()
        app.STATE.clear(); app.STATE.update(self.old_state)
        app.JOB.clear(); app.JOB.update(self.old_job)
        app.LOCAL_PREVIOUS.clear(); app.LOCAL_PREVIOUS.update(self.old_previous)
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def open(self):
        self.c.download()
        self.c.open_editor()
        return app.STATE['slots'][0], self.c.saves[0]

    def cash_edit(self, slot, value):
        item = slot['items'][0]
        return {'money': [{'inv': item['inv'], 'idx': item['idx'], 'value': item['value'], 'newValue': value}]}

    def in_download(self, save):
        jsav, _ = X.decode((self.c.batch / save['dataPath']).read_bytes(), KEYS)
        return jsav

    def restart(self):
        """Save Garage closed and opened again: the editor's session is gone, the last download comes back."""
        app.STATE.update(localEdit=False, session=None, slots=[], xboxCloudSession=None)
        app.LOCAL_PREVIOUS.clear()
        storage = self.c.storage
        self.c = self.controller()
        self.c.storage = storage
        self.patches[-1].stop()
        self.patches[-1] = patch.object(app, '_XBOX_CLOUD', self.c)
        self.patches[-1].start()
        return self.c


class SavedEditsReachTheDownload(Base):
    def test_saved_edits_survive_a_restart_and_are_sent(self):
        slot, save = self.open()
        self.assertEqual(self.c.public()['pending'], 0)
        app.job_patch(slot['file'], self.cash_edit(slot, 777))
        self.assertEqual(app.money.scan(self.in_download(save))['items'][0]['value'], 777)    # in the download at once
        self.assertEqual(self.c.public()['pending'], 1)
        c = self.restart()
        self.assertEqual(c.public()['pending'], 1)
        c.upload()                                       # 1.52.0: xbox_no_changes here
        self.assertEqual(c.transfer['status'], 'verified')
        self.assertEqual(c.storage.writes, [save['container']])
        manifest, _ = c.storage.manifest(save['container'])
        atom = next(a for a in manifest['atoms'] if a['name'] == X.BLOB_DATA)
        sent, _ = X.decode(c.storage.download(atom['atom']), KEYS)
        self.assertEqual(app.money.scan(sent)['items'][0]['value'], 777)

    def test_save_edits_to_all_saves_and_send_to_xbox_s_own_save(self):
        # Save edits to all saves, and the save Send to Xbox makes first (bridge.save): one job, /api/patch-many
        self.open()
        a, b = app.STATE['slots']
        app.job_patch_many([(a['file'], self.cash_edit(a, 41)), (b['file'], self.cash_edit(b, 42))])
        got = [app.money.scan(self.in_download(s))['items'][0]['value'] for s in self.c.saves]
        self.assertEqual(got, [41, 42])
        self.assertEqual(self.c.public()['pending'], 2)
        self.c.upload()
        self.assertEqual(sorted(self.c.storage.writes), sorted(s['container'] for s in self.c.saves))

    def test_undo_puts_back_the_save_it_opened_with(self):
        slot, save = self.open()
        opened = (self.c.batch / save['dataPath']).read_bytes()
        app.job_patch(slot['file'], self.cash_edit(slot, 555))
        self.assertNotEqual((self.c.batch / save['dataPath']).read_bytes(), opened)
        self.undo(slot['file'])
        self.assertEqual((self.c.batch / save['dataPath']).read_bytes(), opened)
        self.assertEqual((self.c.batch / save['headerPath']).read_bytes(), X.save_game_header(opened))
        self.assertEqual(self.c.public()['pending'], 0)
        with self.assertRaisesRegex(ToolError, '^xbox_no_changes$'):
            self.c.upload()
        self.assertEqual(self.c.storage.writes, [])

    def undo(self, file):
        """This save's original back (/api/restore, the Edit step's undo), through the page's own request."""
        srv = ThreadingHTTPServer(('127.0.0.1', 0), app.H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_address[1], timeout=60)
            conn.request('POST', '/api/restore', json.dumps({'selectionId': app.STATE['selectionId'], 'slot': file}),
                         {'Content-Type': 'application/json', 'Host': '127.0.0.1'})
            r = conn.getresponse()
            body = r.read()
            self.assertEqual(r.status, 200, body)
        finally:
            srv.shutdown(); srv.server_close()

    def test_a_prepared_file_put_in_by_hand_stays(self):
        self.c.download()
        self.c.open_editor()
        save = self.c.saves[1]
        prepared = X.encode(outfit_jsav(50), template(X.XBOX, slot=save['slot']), KEYS)
        (self.c.batch / save['dataPath']).write_bytes(prepared)          # Operations: the editable folder, by hand
        self.c.sync()
        self.assertEqual((self.c.batch / save['dataPath']).read_bytes(), prepared)
        self.assertEqual(self.c.public()['pending'], 1)

    def test_a_failed_write_into_the_download_keeps_the_save(self):
        slot, save = self.open()
        with patch.object(Controller, 'prepare_edits', side_effect=ToolError('xbox_keys_missing')):
            app.job_patch(slot['file'], self.cash_edit(slot, 31))
        self.assertTrue(slot['modified'])
        self.assertTrue(any('could not be written into the Xbox download' in x['m'] for x in app.JOB['log']))
        self.assertEqual(self.c.public()['pending'], 1)                  # still counted: the editor holds it
        self.c.upload()
        self.assertEqual(self.c.storage.writes, [save['container']])


class Outfits(Base):
    """shivoshino (Xbox): outfits won't save. Outfit editor and Saved outfits edits get to the cloud like any other."""
    storage = Storage

    def test_outfit_editor_and_saved_outfits_edits_are_sent(self):
        slot, save = self.open()
        empty = '%08x' % TOE.EMPTY_J
        app.job_patch(slot['file'], {'outfitEditor': {'jason': {'slots': {empty: {'kits': [], 'label': 'cbe62f7c'}}}}})
        self.assertFalse(TOE.slot_of(self.in_download(save), 'jason', TOE.EMPTY_J)['empty'])
        lucia = TOE.chars(self.in_download(save))['lucia']
        own = next(s for s in lucia['slots'] if not s['empty'])        # Lucia's own outfit (e251a9c6)
        app.job_patch(slot['file'], {'outfitEditor': {'jason': {'slots': {empty: {'kits': [], 'label': 'cbe62f7c'}}}},
                                     'outfits': {'lucia': {'add': [], 'clear': [own['slot']]}}})
        got = self.in_download(save)
        self.assertFalse(TOE.slot_of(got, 'jason', TOE.EMPTY_J)['empty'])
        self.assertTrue(next(s for s in TOE.chars(got)['lucia']['slots'] if s['slot'] == own['slot'])['empty'])
        self.assertEqual(self.c.prepare_edits(), [save['container']])
        self.c.upload()
        self.assertEqual(self.c.storage.writes, [save['container']])


class AfterASend(Base):
    def test_more_edits_after_a_send_go_without_a_new_download(self):
        slot, save = self.open()
        app.job_patch(slot['file'], self.cash_edit(slot, 100))
        first = self.c.batch
        self.c.upload()
        self.assertNotEqual(self.c.batch, first)                        # the cloud as read back is the download now
        self.assertTrue((self.c.batch / 'sent.json').is_file())
        self.assertEqual(app.STATE['xboxCloudSession'], self.c.batch.name)
        pub = self.c.public()
        self.assertTrue(pub['editorActive'])
        self.assertTrue(pub['sent'])
        self.assertEqual(pub['pending'], 0)
        with self.assertRaisesRegex(ToolError, '^xbox_sent_already$'):
            self.c.upload()                                              # nothing new: said so, not "no changes"
        app.job_patch(slot['file'], self.cash_edit(slot, 200))
        self.c.upload()                                                  # 1.52.0: xbox_cloud_changed, every time
        self.assertEqual(self.c.storage.writes, [save['container']] * 2)
        self.assertEqual(app.money.scan(self.in_download(save))['items'][0]['value'], 200)
        c = self.restart()                                               # coming back: the download after the send
        self.assertEqual(c.batch.name, self.c.batch.name)
        self.assertTrue(c.public()['sent'])
        c.open_editor()
        app.job_patch(app.STATE['slots'][0]['file'], self.cash_edit(app.STATE['slots'][0], 300))
        c.upload()
        self.assertEqual(len(c.storage.writes), 3)

    def test_the_cloud_changing_after_a_send_is_still_refused(self):
        slot, save = self.open()
        app.job_patch(slot['file'], self.cash_edit(slot, 100))
        self.c.upload()
        self.c.storage.versions[save['container']] += 1                 # the console synced a newer save since
        app.job_patch(slot['file'], self.cash_edit(slot, 200))
        with self.assertRaises(ToolError):
            self.c.upload()
        self.assertEqual(self.c.storage.writes, [save['container']])

    def test_restore_after_a_send(self):
        slot, save = self.open()
        opened = (self.c.batch / save['original']).read_bytes()
        app.job_patch(slot['file'], self.cash_edit(slot, 100))
        self.c.upload()
        self.c.upload(restore=True)
        self.assertFalse(self.c.public()['sent'])
        self.assertEqual((self.c.batch / save['original']).read_bytes(), opened)   # the download is the cloud again
        self.assertEqual(self.c.public()['pending'], 1)                  # the editor's edits would go again
        self.c.upload()
        self.assertEqual(self.c.storage.writes, [save['container']] * 3)

    def test_no_read_back_keeps_the_download(self):
        slot, _ = self.open()
        app.job_patch(slot['file'], self.cash_edit(slot, 100))
        first = self.c.batch
        real = TX.uploads.backup

        def no_after(storage, out, **options):
            if Path(out).name == 'after-upload':
                raise OSError('disk full')
            return real(storage, out, **options)
        with patch('xbox_cloud.uploads.backup', no_after):
            self.c.upload()
        self.assertEqual(self.c.transfer['status'], 'verified')
        self.assertEqual(self.c.batch, first)
        self.assertFalse(self.c.public()['sent'])


def cut(js, start, end):
    i = js.index(start)
    return js[i:js.index(end, i)]


class Page(unittest.TestCase):
    JS = (ROOT / 'ui' / 'app.js').read_text('utf-8')
    XB = (ROOT / 'ui' / 'xbox-download.js').read_text('utf-8')
    NEW = ['Nothing to send yet: you haven’t changed anything in this download. Open the editor, make your edits, choose Save edits to this save, then Send to Xbox.',
           'Nothing new to send: your Xbox has these edits already. Start GTA VI on the Xbox to load them, or make more edits first.',
           'Download Xbox saves first (step 3), then edit them.',
           'Save Garage would normally refuse this piece. It’s saved anyway because you turned on an experimental option for this outfit under Advanced options. The game may hide the whole outfit, or drop the piece when the save loads.']

    def test_every_language(self):
        files = sorted((ROOT / 'ui' / 'i18n').glob('*.json'))
        self.assertEqual(len(files), 12)
        for s in self.NEW:
            self.assertIn(s, self.JS + self.XB)
            self.assertNotIn('—', s)
            for f in files:
                d = json.loads(f.read_text('utf-8'))
                self.assertTrue(d.get(s), (f.name, s))
                self.assertNotIn('—', d[s])
        for f in files:                                  # one key a line, as the delta scripts write them
            lines = f.read_text('utf-8').split('\n')
            self.assertEqual((lines[0], lines[-1]), ('{', '}'), f.name)
            self.assertEqual(len(lines) - 2, len(json.loads(f.read_text('utf-8'))), f.name)

    def test_the_codes_have_their_words(self):
        errors = cut(self.XB, '  const errors={', '\n  };')
        self.assertIn("xbox_no_changes:'Nothing to send yet:", errors)
        self.assertIn("xbox_sent_already:'Nothing new to send:", errors)
        self.assertNotIn('No local changes to upload.', self.XB)

    def test_save_edits_refusals_show_next_to_the_button(self):
        # 1.52.0 put these in S.localError for a [data-job] box, which the Edit step doesn't have: Save edits did nothing
        pending = cut(self.JS, '  function renderPending() {', '\n  // the bar leaves when')
        self.assertIn('const localLine = localErrLine(', pending)
        self.assertIn('html + localLine + jobLine', pending)
        self.assertIn('patchError(err, s, false)', cut(self.JS, '  function localErrLine(', '\n  }\n'))   # the problem card (1.53.0, sv3)
        gate = cut(self.JS, '  async function oeGate(file) {', '\n  // the problems of the check')
        self.assertIn('renderPending();', gate)
        act = cut(self.JS, '  async function act(path, body, after) {', '\n  }\n')
        self.assertIn('renderPending();', act)

    @unittest.skipUnless(shutil.which('node'), 'Node is not on this computer')
    def test_the_line_says_what_stopped_the_save(self):
        fn = cut(self.JS, '  function localErrLine(err, s) {', '\n  // the bar, drawn;')
        script = r"""
const ERR = {selection_changed: 'Selection changed words.', internal: 'Something went wrong.'};
const esc = s => String(s).replace(/</g, '&lt;');
const sign = k => '<svg ' + k + '>';
const STAGE = {};
const oeErrHtml = e => e.part === 'outfitEditor' ? 'Jason’s Outfit 2 can’t be saved yet.' : '';
const oeErrFix = e => '<button data-act="oe-goto">Open this outfit in the Outfit editor</button>';
// the bar's problem card (patchError): its words, and the outfit's way to it
const patchError = (e, s) => '<section class="pb-card"><div role="alert">' + (oeErrHtml(e) || ERR[e.code] || ERR.internal) + '</div>' + (oeErrHtml(e) ? oeErrFix(e) : '') + '</section>';
%s
console.log(JSON.stringify([localErrLine(null, {}), localErrLine({code: 'selection_changed', detail: 'x', at: 5}, {}),
  localErrLine({code: 'save_unowned_garment', part: 'outfitEditor', field: 'jason:563e915a'}, {})]));
""" % fn
        none, plain, outfit = json.loads(subprocess.run(['node', '-e', script], capture_output=True, text=True,
                                                        check=True).stdout)
        self.assertEqual(none, '')
        self.assertIn('role="alert"', plain)
        self.assertIn('data-pb-key="local|selection_changed|5"', plain)
        self.assertIn('Selection changed words.', plain)
        self.assertIn('Jason’s Outfit 2 can’t be saved yet.', outfit)
        self.assertIn('data-act="oe-goto"', outfit)

    @unittest.skipUnless(shutil.which('node'), 'Node is not on this computer')
    def test_the_send_back_step_says_why_there_is_nothing_to_send(self):
        script = r"""
const handlers = {};
globalThis.window = {SGPlatformChoice: {getPlatform: () => 'xbox'}, confirm: () => { throw new Error('confirm asked'); }};
globalThis.document = {addEventListener: (k, f) => { handlers[k] = f; }, documentElement: {lang: 'en'}};
%s
const F = window.SGXboxFlow;
let drafts = false;
F.bind({refresh() {}, hasDrafts: () => drafts});
handlers.change({target: {id: '', matches: () => true, checked: true}});      // the acknowledgement tick
const show = (cloud) => { F.update({xboxCloud: cloud, job: {}}); F.go('send');
  const main = {dataset: {}, innerHTML: '', querySelector: () => null}; F.renderInto(main); return main.innerHTML; };
const out = {};
out.none = show({batch: 'b', pending: 0, sent: false});
out.sent = show({batch: 'b', pending: 0, sent: true, transfer: {status: 'verified'}});
out.nodl = show({batch: null});
out.some = show({batch: 'b', pending: 1});
drafts = true;
out.drafts = show({batch: 'b', pending: 0, editorActive: true});
console.log(JSON.stringify(out));
""" % self.XB
        out = json.loads(subprocess.run(['node'], input=script, capture_output=True, text=True, encoding='utf-8', check=True).stdout)
        upload = 'data-xbox-action="upload"'
        self.assertIn('Nothing to send yet: you haven’t changed anything in this download.', out['none'])
        self.assertIn(upload + ' disabled', out['none'])
        self.assertIn('Nothing sent yet.', out['none'])
        self.assertIn('Sent and checked', out['sent'])
        self.assertNotIn(upload, out['sent'])                    # nothing new: the button waits for more edits
        self.assertIn('Download Xbox saves first (step 3), then edit them.', out['nodl'])
        for k in ('some', 'drafts'):                              # a send to make: no hint, the button on
            self.assertNotIn('Nothing to send yet', out[k])
            self.assertIn(upload + ' >', out[k])

    def test_nothing_to_send_is_said_before_the_confirmation(self):
        send = cut(self.XB, '  async function send(restore) {', '\n  }\n')
        self.assertLess(send.index('nothingToSend()'), send.index('window.confirm('))
        page = cut(self.XB, '  function sendPage() {', '\n  }\n')
        self.assertIn('nothingToSend()', page)
        self.assertIn('hasDrafts', (ROOT / 'ui' / 'app.js').read_text('utf-8'))

    def test_scripts_parse(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is not on this computer')
        for f in ('app.js', 'xbox-download.js'):
            subprocess.run([node, '--check', str(ROOT / 'ui' / f)], check=True)


if __name__ == '__main__':
    unittest.main()

// Xbox cloud workflow by LotteWS (pull request #120). GNU GPL v3; see LICENSE.
// EXPERIMENTAL, Windows only. Tested on Xbox by players (LotteWS on an Xbox Series X, NeoK182, jays8043 and others),
// not by the Save Garage maintainer.
(function (window, document) {
  'use strict';
  const steps = [['connect','Connect'],['signin','Sign in'],['download','Download'],['operations','Operations'],['edit','Edit'],['send','Send back']];
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const UPLOAD_WARNING = 'Uploading to Xbox will force Microsoft to close the game currently running on your console and update its save data. Save and close the game first. Otherwise, your current unsaved progress and autosave will be permanently lost.';
  const CONFIRM_EXTRA = 'This is experimental. It replaces your GTA VI cloud saves; Save Garage backs them up first, and Restore backup puts them back.';
  const uploadNotice = () => `<div class="callout danger sgxb-upload-warning">${esc(UPLOAD_WARNING)}</div>`;
  const active = () => window.SGPlatformChoice?.getPlatform() === 'xbox';
  const T = s => window.SGI18N?.tr(s) ?? s;
  const ic = name => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
  let step = 'connect', bridge, state = {}, revision = '', message = '', understood = false;
  let failure = null;   // 1.53.0: what failed, as {code, detail, log}, for the page's problem card (window.SGProblem)
  let requestPending = false, leaving = false;
  let selected = new Set(), catalogId = null;
  let downloadView = 'slots', slotsScroll = 0;
  // Open a save from this computer (1.52.0, Pilliwinx): what /api/platform/inspect said of the file, folder or zip
  // (info), the save of it to use (save), the slot of this account to replace (container), and the read in progress
  let place = {};
  const cloud = () => state.xboxCloud || {};
  const busy = () => requestPending || state.job?.status === 'running';
  function button(action, text, disabled=false) {
    return `<button type="button" class="btn${['next','signin','confirm','download','editor','previous-editor','upload'].includes(action)?' primary':''}" data-xbox-action="${action}" ${disabled?'disabled':''}>${text}</button>`;
  }
  function navMarkup() {
    const i=steps.findIndex(s=>s[0]===step);
    return `<nav class="sgxb-nav" aria-label="Xbox steps"><button class="btn quiet" data-xbox-go="${i?steps[i-1][0]:'platform'}">Previous</button><button class="btn quiet" data-xbox-go="platform">Choose your console</button><button class="btn quiet" data-xbox-go="${steps[Math.min(i+1,5)][0]}" ${i===0&&!understood?'disabled':''}>Next</button></nav>`;
  }
  function go(next) {
    if(next==='platform') {window.SGPlatformChoice.selectPlatform(null);return;}
    if(!steps.some(s=>s[0]===next)) return;
    if(next!=='connect'&&!understood) next='connect';
    step=next; message='';failure=null; bridge?.refresh();
    if(next==='edit'&&cloud().batch&&cloud().keys&&!cloud().editorActive&&(!state.localEdit||state.xboxCloudSession)&&!busy()) perform('editor');
  }
  function renderStatus(el) {
    const c=cloud();
    const text=c.connected?'Xbox cloud connected':c.identity?'Confirm your Xbox account':'Xbox cloud saves';
    const html=`<span class="pill"><span class="dot ${c.connected?'ok':'wait'}"></span>${text}</span>${c.identity?`<span class="pill" data-no-i18n>${esc(c.identity.gamertag)}</span>`:''}`;
    if(el.dataset.html!==html){el.innerHTML=html;el.dataset.html=html;}
  }
  function renderRoute(el) {
    const at=steps.findIndex(s=>s[0]===step);
    const html=steps.map(([id,name],i)=>`<li><button class="step ${step===id?'current':i<at?'done':''}" data-xbox-go="${id}" aria-current="${step===id?'step':'false'}" ${id!=='connect'&&!understood?'disabled':''}><span class="n">${i+1}</span>${name}</button></li>`).join('');
    const ol=el.querySelector('ol');
    if(ol.dataset.html!==html){ol.innerHTML=html;ol.dataset.html=html;ol.style.setProperty('--count',6);}
  }
  const percent = s => s.percent==null ? '' : esc(s.percent)+'%';
  // an ISO 8601 time as "6 Dec 2026, 07:27" in the page's language and this computer's time zone ('' when unknown)
  function when(iso, seconds=false) {
    const d=new Date(typeof iso==='string'?iso:NaN);
    if(isNaN(d))return '';
    try{return new Intl.DateTimeFormat(document.documentElement.lang||undefined,{dateStyle:'medium',timeStyle:seconds?'medium':'short'}).format(d);}
    catch{return d.toISOString().slice(0,16).replace('T',' ');}
  }
  // a labelled line of a save card: the label is translated, the value (a time, a name) is not
  const fact = (label, value) => value ? `<small class="sgxb-fact"><span>${label}</span> <span data-no-i18n>${esc(value)}</span></small>` : '';
  // savedAt: the time the game wrote into the save's own header; cloudAt: when the console last stored it in the cloud
  function saveList(saves=cloud().saves||[]) {
    return `<div class="sgxb-saves" data-xbox-card-list>${saves.map(s=>`<div class="save"><span class="t" data-no-i18n>${esc(s.title||s.slot)}</span><strong data-no-i18n>${percent(s)}</strong><small data-no-i18n>${esc(s.slot)}</small>${fact('Saved in the game:',when(s.savedAt))}${fact('Stored in the Xbox cloud:',when(s.cloudAt))}${s.replaced?`<small class="sgxb-replaced">Put here from this computer. It replaces the old save in this slot when you choose Send to Xbox.</small>${fact('From:',s.replaced.from)}`:''}</div>`).join('')}</div>`;
  }
  const backTop = () => `<div class="sgxb-download-content" data-xbox-backtop hidden>${button('top','Back to top')}</div>`;
  function updateBackTop() {
    const screen=document.querySelector('[data-sgxb-screen="download"]'), footer=screen?.querySelector('[data-xbox-backtop]');
    if(!footer)return;
    footer.hidden=true;
    const list=screen.querySelector('[data-xbox-card-list]');
    footer.hidden=!(list?.children.length&&list.getBoundingClientRect().bottom+window.scrollY>window.innerHeight+1);
  }
  function showDownloads(view) {
    if(downloadView==='slots')slotsScroll=window.scrollY;
    downloadView=view;message='';failure=null;bridge?.refresh();
    window.requestAnimationFrame(()=>window.scrollTo({top:view==='slots'?slotsScroll:0,behavior:'auto'}));
  }
  function downloadedPage() {
    const c=cloud(), previous=downloadView==='previous', data=previous?c.previous:null;
    const saves=previous?data?.saves||[]:c.currentSaves||[];
    const timestamp=previous?data?.downloadedAt:c.currentDownloadedAt;
    return `<section class="title-card st3-head sgxb-download-subpage ${previous?'sgxb-previous-download':''}">
      <div class="row">${button('back-slots','Back to slot list')}${button(previous?'previous-folder':'current-folder','Open download directory',!saves.length)}${previous?button('previous-editor',c.keys?'Edit previous download':'Download format keys and open editor',busy()||!saves.length):''}</div>
      <h1 id="xbox-download-heading" tabindex="-1">${previous?'Previous download':'Downloaded this time'}</h1>
      ${timestamp?`<p class="sgxb-download-time" data-no-i18n>${esc(when(timestamp,true))}</p>`:''}
      </section>${saves.length?saveList(saves):`<p class="sgxb-empty">${previous?'No previous download record.':'No saves downloaded this time.'}</p>`}${backTop()}`;
  }
  function slotPicker() {
    const c=cloud(), off=busy(), rows=c.catalog||[], downloaded=new Set(c.downloaded||[]);
    const job=state.job||{};
    const status=job.status==='running'&&job.kind==='xbox-download'?'Downloading saves…'
      :job.status==='running'&&['xbox-list','xbox-confirm'].includes(job.kind)?'Reading save slots…'
      :!c.catalogId?'Refresh the slot list to load your cloud saves.':'';
    return `<section class="sgxb-picker" aria-labelledby="xbox-slot-heading">
      <div class="sgxb-picker-toolbar">
        <div class="sgxb-picker-summary">
          <div class="sgxb-picker-heading"><h2 id="xbox-slot-heading">Choose saves to download</h2>${button('clear-selection','Clear selection',off||!selected.size)}</div>
          <p>New selections: <span data-no-i18n>${selected.size}</span></p>
          ${status?`<p class="sgxb-download-state" role="status">${status}</p>`:''}
          ${c.catalogAt?fact('List fetched:',when(c.catalogAt)):''}
          ${downloaded.size?`<div>${button('current-download','View downloaded saves')}</div>`:''}
        </div>
        <div class="sgxb-picker-download">${button('download','Download selected saves',off||!selected.size)}</div>
      </div>
      ${!c.catalogId?'':!rows.length?'<p>No story save slots were found.</p>':`<div class="sgxb-saves" data-xbox-card-list>${rows.map(s=>`<label class="save sgxb-slot ${downloaded.has(s.container)?'sgxb-slot--downloaded':selected.has(s.container)?'sgxb-slot--selected':''}">
        <span class="sgxb-slot-heading"><input type="checkbox" data-xbox-slot="${esc(s.container)}" ${selected.has(s.container)||downloaded.has(s.container)?'checked':''} ${off||!s.available||downloaded.has(s.container)?'disabled':''}><span class="t" data-no-i18n>${esc(s.title||s.slot)}</span></span>
        ${downloaded.has(s.container)?'<small class="sgxb-downloaded-mark">Downloaded</small>':''}
        <strong data-no-i18n>${s.percent==null?'—':percent(s)}</strong>
        <small data-no-i18n>${esc(s.slot)}</small>
        ${fact('Saved in the game:',when(s.savedAt))}${fact('Stored in the Xbox cloud:',when(s.cloudAt))}
        ${s.size?fact('File size:',(s.size/1048576).toFixed(2)+' MB'):''}
        ${!s.available?'<small>Preview unavailable. Refresh the slot list.</small>':s.percent==null?'<small>Completion will appear after downloading this save.</small>':''}
      </label>`).join('')}</div>`}
      </section>`;
  }
  function localPanel() {
    return `<div class="callout info">Edits stay on this computer until you choose Send to Xbox.</div>`;
  }
  function editorSend() {
    return `${uploadNotice()}<div class="sgxb-editor-send">${button('send-edits','Send to Xbox',busy())}</div>`;
  }
  // Open a save from this computer: someone else's save (or the player's own from another platform) into one of this
  // account's cloud slots. The engine moves it into the slot (platforms.fit_slot); Send to Xbox sends it.
  function placePanel() {
    const c=cloud(), saves=c.saves||[], off=busy()||place.busy;
    const local=!c.batch;
    if(!place.container||!saves.some(s=>s.container===place.container))place.container=saves[0]?.container;
    const target=saves.find(s=>s.container===place.container);
    const info=place.info, ok=(info?.saves||[]).filter(x=>x.supported);
    if(info&&!ok.some(x=>x.id===place.save))place.save=ok[0]?.id;
    const chosen=local?null:ok.find(x=>x.id===place.save);
    const label=x=>[x.title||x.name||x.slot||x.path||'',x.slot||'',x.percent==null?'':x.percent+'%'].filter(Boolean).join(' · ');
    const found = local ? bridge?.localFiles?.()||'' : place.busy ? `<p class="sgxb-status">${ic('spinner')}Reading the file…</p>`
      : place.error ? problemHtml(place.fail||{code:'xbox_cloud_failed',detail:place.error},3)
      : info ? `${fact('File:',info.fileName)}${ok.length>1?`<label for="xbox-place-save">Save to put on your Xbox</label><select id="xbox-place-save">${ok.map(x=>`<option value="${x.id}" ${x.id===place.save?'selected':''}>${esc(label(x))}</option>`).join('')}</select>`:chosen?fact('Save to put on your Xbox:',label(chosen)):''}` : '';
    return `<div class="panel sgxb-place"><h2>Open a save from this computer</h2>
      <p>Someone else’s save, or your own from another platform: a file, the folder holding Save Game Data and Save Game Header, or a zip.</p>
      <div class="row"><label class="btn file-btn">${ic('upload')}<span>Choose a file</span><input type="file" ${local?'data-local-open':'id="xbox-place-file"'} hidden ${off?'disabled':''}></label><label class="btn file-btn">${ic('upload')}<span>Choose a folder</span><input type="file" ${local?'data-local-folder':'id="xbox-place-folder"'} webkitdirectory hidden ${off?'disabled':''}></label></div>
      ${found}
      ${chosen?`<label for="xbox-place-slot">Slot to replace</label><select id="xbox-place-slot">${saves.map(s=>`<option value="${esc(s.container)}" ${s.container===place.container?'selected':''}>${esc(s.title||s.slot)} · ${esc(s.slot)}${s.percent==null?'':' · '+percent(s)}</option>`).join('')}</select>
      ${target?`<div class="callout sgxb-replace"><p>${fact('This slot will be replaced:',`${target.title||target.slot} · ${target.slot}`)}${c.identity?fact('Xbox account:',c.identity.gamertag):''}</p><p>The save there is replaced when you choose Send to Xbox. Your download stays as it was, and Send to Xbox downloads a fresh backup first, so Restore backup can put the old save back.</p></div>`:''}
      <p>Only the slot’s name and number change, so the game accepts the save in this slot. The game data stays exactly as it is.</p>
      <p class="note">Xbox saves carry no account signature that Save Garage knows of: they are sealed with the game’s own key, which is the same for every player. If the game also checks inside the save who made it, that can’t be changed here. This is experimental and not tested on an Xbox yet.</p>
      <div class="row">${!c.keys?button('keys','Download the key file',busy()):''}${button('place','Put it in this slot',off||!c.keys||!target)}</div>`:''}
    </div>`;
  }
  // Step 1: what this is, before anything happens. Nothing is contacted until "Check Xbox account" on step 2.
  function intro() {
    return `<section class="title-card st3-head"><span class="step-chips st3-xwhere"><span class="st3-here">You are here:</span> <span class="chip">Step 1 of 6</span></span><h1>Xbox cloud saves</h1>
      <p class="sgxb-tags"><span class="risk caution"><svg aria-hidden="true"><use href="#i-sign-caution"/></svg>Experimental, tested by players, Windows only</span></p>
      <p>Sign in to the Xbox app on this Windows PC. Your console does not need to be connected to this computer.</p>
      <p>Close the game on Xbox and wait for cloud synchronisation before downloading or sending saves.</p>
      <details class="other-save adv st3-fold"><summary>${ic('chevron-down')}Who tested this</summary><div class="adv-body"><p class="note">Tested on Xbox by players: LotteWS on an Xbox Series X; NeoK182 on Windows x64, whose money edits and 1010 x Grotti Collab re-offer worked; jays8043, whose 1010 x Grotti Collab event worked through the send-back to Xbox; and other players who report that it works.</p></div></details></section>
      <div class="panel sgxb-about st3-ready">
        <h2 class="st3-ready-h">Before you start</h2>
        <ul>
          <li>Save Garage uses the Xbox app’s own sign-in on this PC to read and replace GTA VI’s cloud saves. Microsoft doesn’t offer this to other apps, so it may stop working at any time.</li>
          <li>Only Microsoft is contacted: Save Garage reads your gamertag, finds GTA VI in your game history, and downloads or replaces GTA VI’s cloud saves. No password, token or other game’s saves are read or kept.</li>
          <li>Sending replaces your GTA VI cloud saves. Save Garage downloads a fresh backup of them first, and Restore backup puts them back.</li>
          <li>Known not to work on Xbox yet: 9,999 sticky bombs, and storing a police vehicle.</li>
        </ul>
        <label class="sgxb-ack"><input type="checkbox" data-xbox-ack ${understood?'checked':''}> I understand this is experimental, and I have a copy of my save</label>
        <div class="row">${button('app','Open Xbox app')}${button('next','Continue',!understood)}</div>
      </div>`;
  }
  // Why Send to Xbox has nothing to send, in plain words, or '' when it has (1.53.0; Discord, 6 Dec 2026: "FAIL
  // xbox_no_changes", and how to fix it). pending: the saves the engine would write; drafts not saved yet go first
  function nothingToSend() {
    const c=cloud();
    if(!c.batch)return 'Download Xbox saves first (step 3), then edit them.';
    if(c.pending||(c.editorActive&&bridge?.hasDrafts?.()))return '';
    return errors[c.sent?'xbox_sent_already':'xbox_no_changes'];
  }
  function sendPage() {
    const c=cloud(), t=c.transfer, job=state.job||{};
    const sending = busy() && (requestPending || /^xbox-(upload|restore)$/.test(job.kind||''));
    const status = sending ? `<p class="sgxb-status">${ic('spinner')}Sending to Xbox…</p>`
      : t?.status==='verified' ? `<p class="sgxb-status sgxb-status--done">${ic('check-circle')}${t.restore?'Restored and checked: the cloud has your saves from before the send.':'Sent and checked: the cloud has your edited saves. Start GTA VI on the Xbox to load them.'}</p>`
      : t?.status==='error' || message ? `${problemHtml()||problemHtml({code:'xbox_cloud_failed'})}${c.canRestore?'<p>If anything was written, Restore backup puts back the saves from before this send.</p>':''}`
      : `<p class="sgxb-status">Nothing sent yet.</p>`;
    // TODO(pb-): use the shared problem card (pb- classes) once it lands; this hint line is the stopgap
    const why = sending||message ? '' : nothingToSend();
    const hint = why ? `<p class="sgxb-status sgxb-hint" role="status">${ic('info')}${esc(why)}</p>` : '';
    return `<section class="title-card st3-head"><span class="step-chips st3-xwhere"><span class="st3-here">You are here:</span> <span class="chip">Step 6 of 6</span></span><h1>Send back to Xbox</h1>
      <p>Save Garage checks that the cloud saves haven’t changed since your download, keeps a fresh backup, replaces only the saves you edited, then reads them back to check them.</p></section>
      ${uploadNotice()}
      <div class="panel sgxb-send">${status}${hint}
        <div class="row">${t?.status==='verified'&&!t.restore&&!c.pending?'':button('upload','Send to Xbox',busy()||!!why)}${c.canRestore?button('restore','Restore backup',busy()):''}<button type="button" class="btn quiet" data-xbox-go="platform">Choose your console</button></div>
      </div>`;
  }
  function pageBody() {
    const c=cloud(), disabled=busy();
    if(['operations','edit'].includes(step)&&!c.batch)return `<section class="title-card st3-head"><span class="step-chips st3-xwhere"><span class="st3-here">You are here:</span> <span class="chip">Step ${step==='operations'?4:5} of 6</span></span><h1>${step==='operations'?'Operations':'Edit'}</h1></section>`;
    if(step==='connect')return intro();
    if(step==='signin')return `<section class="title-card st3-head"><span class="step-chips st3-xwhere"><span class="st3-here">You are here:</span> <span class="chip">Step 2 of 6</span></span><h1>Sign in to Xbox</h1><p>Open the Xbox app to choose or change your account, then check the account here.</p><div class="row">${button('app','Open Xbox app')}${button('signin','Check Xbox account',disabled)}</div>${c.identity?`<div class="panel"><h2>Confirm your Xbox account</h2><p data-no-i18n>${esc(c.identity.gamertag)} · ${esc(c.identity.xuid)}</p><label for="xbox-title">Game</label><select id="xbox-title">${(c.games||[]).map(g=>`<option value="${esc(g.id)}">${esc(g.name)}</option>`).join('')}</select><div class="row">${button('confirm','Use this account',disabled||!c.games?.length)}</div>${!c.games?.length?'<p>No GTA VI cloud storage metadata was found for this account.</p>':''}</div>`:''}</section>`;
    if(step==='download')return downloadView!=='slots'?downloadedPage():`<section class="title-card st3-head"><span class="step-chips st3-xwhere"><span class="st3-here">You are here:</span> <span class="chip">Step 3 of 6</span></span><h1 id="xbox-download-heading" tabindex="-1">Download Xbox saves</h1><p>Preview your slots, then download the saves you choose.<br>If you want to edit a save you already have without downloading from the cloud, choose Next.</p><div class="row">${button('list','Refresh slot list',disabled||!c.connected)}<button type="button" class="btn" data-xbox-action="current-folder" ${c.hasDownloadDirectory||c.batch?'':'disabled'}>${ic('data')}Open download directory</button>${button('previous','Open previous download list',disabled)}</div></section>${slotPicker()}${backTop()}`;
    if(step==='operations')return `<section class="title-card st3-head"><span class="step-chips st3-xwhere"><span class="st3-here">You are here:</span> <span class="chip">Step 4 of 6</span></span><h1>Operations</h1><p>The original download is kept intact. Prepared files belong in its editable folder.</p><div class="row">${button('backup','Save timestamped backup',disabled||!c.batch)}${button('folder','Open download directory',!c.batch)}${button('backup-folder','Open backup directory',!c.backupFolder)}</div><p class="sgxb-path" data-no-i18n>${esc(c.backupFolder||c.folder||'')}</p><div class="row">${button('editor',c.keys?'Open editor':'Download format keys and open editor',disabled||!c.saves?.length)}</div></section>${saveList()}`;
    if(step==='edit')return `<section class="title-card st3-head"><span class="step-chips st3-xwhere"><span class="st3-here">You are here:</span> <span class="chip">Step 5 of 6</span></span><h1>Edit</h1><p>${c.batch?'Open the downloaded story saves in the editor.':'Download Xbox saves first.'}</p><div class="row">${button('editor',c.keys?'Open editor':'Download format keys and open editor',disabled||!c.saves?.length)}</div></section>`;
    return sendPage();
  }
  function update(st) {
    state=st;
    const c=cloud();
    if(catalogId!==c.catalogId){catalogId=c.catalogId;selected=new Set();}
    for(const name of c.downloaded||[])selected.delete(name);
    revision=JSON.stringify([c,st.job?.id,st.job?.status,st.job?.stage,requestPending,message,understood]);
    if(!active()&&st.xboxCloudSession&&st.job?.status!=='running'&&!leaving){
      leaving=true;
      bridge?.request('/api/xbox-cloud/leave',{}).finally(()=>{leaving=false;});
    }
  }
  // under an Xbox error: what the job wrote (its error detail and log), behind a Show details button, so a report can
  // say what went wrong (Discord, 1.51.0: "Where is the error 'show details' here?")
  function errorDetails() {
    const j=state.job;
    if(!j?.kind?.startsWith('xbox-')||j.status!=='error')return '';
    const lines=[j.error?.detail,...(j.log||[]).map(l=>l.m)].filter(Boolean);
    return lines.length?`<details class="log"><summary>Show details</summary><pre tabindex="0" data-no-i18n>${esc(lines.join('\n'))}</pre></details>`:'';
  }
  // 1.53.0: an error is the page's problem card (window.SGProblem, ui/app.js): what went wrong, why, how to fix it, and
  // Show details with Copy details; this flow's own words for a code are its Why
  const fail = e => ({code: e?.code || 'xbox_cloud_failed', detail: e?.detail || (e?.code ? '' : e?.message || ''), log: e?.log || []});
  function problemHtml(err, level=2) {
    const j=state.job, P=window.SGProblem;
    const jobErr = j?.kind?.startsWith('xbox-')&&j.status==='error' ? {code:j.error?.code||'xbox_cloud_failed',detail:j.error?.detail,log:j.log||[]} : null;
    const e = err || failure || jobErr || (message && step==='send' ? {code:'xbox_cloud_failed',detail:message} : null);
    if(!e)return '';
    if(!P)return `<p class="sgxb-status sgxb-status--error" role="alert">${ic('danger')}${esc(errors[e.code]||message||errors.xbox_cloud_failed)}</p>${errorDetails()}`;
    return P.card(e,{level,ctx:{kind:'xbox',errText:c=>errors[c]||bridge?.errText?.(c)||(c==='xbox_cloud_failed'&&message)||errors.xbox_cloud_failed}});
  }
  function errorText() {
    if(message)return message;
    const j=state.job;
    if(j?.kind?.startsWith('xbox-')&&j.status==='error')return errors[j.error?.code]||errors.xbox_cloud_failed;
    return '';
  }
  function renderInto(main) {
    const key=[step,downloadView,revision,understood,requestPending,message,JSON.stringify(place),JSON.stringify([...selected])].join('|');
    if(main.dataset.xboxKey!==key || !main.querySelector('[data-sgxb-screen]')) {
      main.dataset.xboxKey=key;
      const problem = step==='send'||step==='connect' ? '' : problemHtml();
      const note = step==='send'||step==='connect' ? '' : problem || `<p class="sgxb-message" role="status">${esc(errorText()||(busy()?'Working…':''))}</p>`;
      main.innerHTML=`<div class="sgxb-page" data-sgxb-screen="${step}">${navMarkup()}${pageBody()}${step==='operations'||step==='edit'&&!cloud().batch?placePanel():''}${note}</div>`;
      window.requestAnimationFrame(updateBackTop);
    }
  }
  async function perform(action) {
    if(action==='top'){
      document.querySelector('#xbox-download-heading')?.focus({preventScroll:true});
      window.scrollTo({top:0,behavior:window.matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'});
      return;
    }
    if(requestPending)return;
    if(action==='back-slots'){
      if(!cloud().previousActive){showDownloads('slots');return;}
      action='back-current';
    }
    if(action==='clear-selection'){selected.clear();bridge.refresh();return;}
    if(action==='download'&&!selected.size)return;
    if(action==='place'){await placeSave();return;}
    if(action==='next'){if(understood)go('signin');return;}
    if(['upload','send-edits'].includes(action)){await send(false);return;}
    if(action==='restore'){await send(true);return;}
    requestPending=true;message='';failure=null;bridge.refresh();
    try {
      if(action==='keys'){await bridge.request('/api/xbox/keys',{fetch:true});return;}
      let body={};
      if(action==='download')body={containers:[...selected],catalogId:cloud().catalogId};
      if(action==='confirm')body.titleId=document.querySelector('#xbox-title')?.value||cloud().games?.[0]?.id;
      if(action==='editor')body.fetchKeys=true; // the button names the key file download
      if(action==='previous-editor')body={batch:cloud().previous?.batch,fetchKeys:true};
      if(action==='folder')body.which='download';
      if(action==='previous-folder'){action='folder';body.which='previous';}
      if(action==='current-folder'){action='folder';body.which='current';}
      if(action==='backup-folder'){action='folder';body.which='backup';}
      const endpoint={'previous-editor':'editprevious','current-download':'usecurrent','back-current':'backcurrent'}[action]||action;
      const out=await bridge.request('/api/xbox-cloud/'+endpoint,body);
      if(out.job) {
        const origin=step;
        await waitJob(out.job);
        if(action==='confirm'&&step===origin){downloadView='slots';go('download');}
        if(action==='previous'&&step===origin)showDownloads('previous');
        if(action==='download'&&step===origin)showDownloads('current');
        if(action==='current-download'&&step===origin)showDownloads('current');
        if(action==='back-current'&&step===origin)showDownloads('slots');
        if(['editor','previous-editor'].includes(action)&&step===origin)go('edit');
      }
    } catch(e){message=errors[e.code]||e.message||errors.xbox_cloud_failed;failure=fail(e);}
    finally{requestPending=false;bridge.refresh();}
  }
  // a file, or a folder made into one zip as the PS5 flow does (bridge.zipFolder): kept and read by /api/platform/inspect
  async function placeOpen(blob, name) {
    if(busy()||place.busy)return;
    place={container:place.container,busy:true};message='';failure=null;bridge.refresh();
    try {
      if(!blob||!blob.size)throw Object.assign(new Error(''),{code:'platform_no_saves'});
      const info=await bridge.request('/api/platform/inspect?'+new URLSearchParams({name}),blob);
      if(!info.supported)throw Object.assign(new Error(''),{code:info.why||'platform_no_saves'});
      place={container:place.container,info};
    } catch(e){place={container:place.container,error:errText(e),fail:fail(e)};}
    bridge.refresh();
  }
  async function placeFolder(files) {
    if(busy()||place.busy||!files?.length)return;
    place={container:place.container,busy:true};bridge.refresh();
    const got=await bridge.zipFolder([...files]);
    place={container:place.container};
    if(got.error){place.error=errText({code:got.error});place.fail={code:got.error};bridge.refresh();return;}
    placeOpen(got.zip,got.name);
  }
  async function placeSave() {
    const c=cloud(), target=(c.saves||[]).find(s=>s.container===place.container);
    if(!place.info||place.save==null||!target||busy())return;
    if(!window.confirm(T('This slot will be replaced:')+' '+(target.title||target.slot)+' · '+target.slot+'\n\n'+T('The save there is replaced when you choose Send to Xbox. Your download stays as it was, and Send to Xbox downloads a fresh backup first, so Restore backup can put the old save back.')))return;
    requestPending=true;message='';failure=null;bridge.refresh();
    try {
      const out=await bridge.request('/api/xbox-cloud/place',{upload:place.info.id,save:place.save,container:target.container});
      await waitJob(out.job);
      place={container:place.container};message='The save is in the slot. Choose Send to Xbox to put it on your Xbox.';
    } catch(e){message=errText(e);failure=fail(e);}
    finally{requestPending=false;bridge.refresh();}
  }
  // a code's text: the Xbox flow's own, else the page's (bridge.errText: the platform and file errors of Open a save)
  const errText = e => errors[e?.code] || bridge?.errText?.(e?.code) || e?.message || errors.xbox_cloud_failed;
  async function waitJob(id) {
    while(true) {
      await new Promise(r=>setTimeout(r,300));
      const st=await bridge.request('/api/state');update(st);
      if(st.job.id!==id)throw new Error('The operation changed. Check its result before retrying.');
      if(st.job.status==='running')continue;
      if(st.job.status!=='done'){const e=new Error(errors[st.job.error?.code]||errors.xbox_cloud_failed);e.code=st.job.error?.code;e.detail=st.job.error?.detail;e.log=st.job.log;throw e;}
      return;
    }
  }
  async function send(restore) {
    if(busy())return;
    // nothing to send: said on the Send back step, next to the button, before the warning about closing the game
    if(!restore&&nothingToSend()){message='';step='send';bridge.refresh();return;}
    if(!window.confirm(T(UPLOAD_WARNING)+'\n\n'+T(CONFIRM_EXTRA)))return;
    message='';failure=null;step='send';
    requestPending=true;bridge.refresh();
    try {
      if(!restore&&cloud().editorActive)await bridge.save();
      const out=await bridge.request('/api/xbox-cloud/'+(restore?'restore':'upload'),{confirmed:true});
      await waitJob(out.job);
    } catch(e){message=errors[e.code]||e.message;failure=fail(e);}
    finally{requestPending=false;bridge.refresh();}
  }
  const errors={
    xbox_windows_required:'Xbox cloud saves need Windows and the Xbox app.',
    xbox_game_missing:'No GTA VI cloud storage metadata was found for this account.',
    xbox_not_connected:'Confirm your Xbox account first.',
    xbox_no_download:'Download Xbox saves first.',
    xbox_no_story_saves:'No editable GTA VI story saves were found in this download.',
    xbox_keys_missing:'Download the format keys before opening or sending a story save.',
    xbox_only_story_saves:'Only recognised GTA VI story saves can be sent from this editor.',
    xbox_slot_mismatch:'A save in the editable folder belongs to another slot. Use Open a save from this computer instead: it makes the save fit the slot you choose.',
    xbox_no_such_slot:'That slot isn’t in this download any more. Download Xbox saves again.',
    xbox_no_such_save:'Choose a save from the file first.',
    xbox_no_restore:'There is no verified pre-upload backup to restore.',
    xbox_readback_failed:'Cloud readback verification failed.',
    xbox_no_changes:'Nothing to send yet: you haven’t changed anything in this download. Open the editor, make your edits, choose Save edits to this save, then Send to Xbox.',
    xbox_sent_already:'Nothing new to send: your Xbox has these edits already. Start GTA VI on the Xbox to load them, or make more edits first.',
    xbox_confirm_needed:'Confirm the send first.',
    xbox_cloud_failed:'The Xbox cloud step failed. Check that the Xbox app is signed in, close and reopen Save Garage, then try again. If it fails again, restart the PC. Show details says what went wrong.',
    xbox_slots_select:'Choose at least one save slot.',
    xbox_slots_refresh:'Refresh the slot list, then choose the saves to download.',
    xbox_previous_unavailable:'The previous download could not be read. Open the download directory to check its files.',
    xbox_folder_failed:'The backup directory could not be selected.',
    xbox_app_missing:'Save Garage couldn’t start inside the Xbox app. Install or update the Xbox app from the Microsoft Store, open it once, then try again.',
    xbox_gaming_services:'The Xbox app’s sign-in parts are missing or out of date. Update the Xbox app and Gaming Services in the Microsoft Store, restart the PC, then try again.',
    xbox_signed_out:'No account is signed in to the Xbox app. Open the Xbox app, sign in with the account that plays GTA VI, then try again.',
    xbox_account_changed:'The Xbox app is now signed in to a different account. Go back to Sign in and start again.',
    xbox_broker_timeout:'The Xbox app didn’t answer in time. Open the Xbox app, check that you’re signed in, then try again.',
    xbox_broker_failed:'The Xbox app couldn’t sign you in for Save Garage. Open the Xbox app, sign out and back in, then try again.',
    xbox_profile_check_failed:'The Xbox app is signed in, but Xbox Live didn’t accept its sign-in for Save Garage. Open the Xbox app, sign out, sign back in with the account that plays GTA VI, check that Windows sets the time automatically, restart the PC, then try again. If it still fails, Xbox Live may be having problems: wait an hour, then try again.',
    xbox_broker_closed:'The connection to the Xbox app closed. Go back to Sign in, then try again.',
    xbox_signin_expired:'The Xbox app couldn’t sign the request. Open the Xbox app, sign out and back in, then try again.',
    xbox_cloud_denied:'Xbox cloud storage refused this account. Check that it’s the account that owns and plays GTA VI, then sign in again.',
    xbox_cloud_not_found:'Xbox cloud storage has no GTA VI saves for this account. Play GTA VI on the Xbox while online, save once, wait a minute for it to sync, then try again.',
    xbox_cloud_changed:'The cloud save changed after you downloaded it. Download it again, redo your edits, then send.',
    xbox_service_busy:'Xbox cloud storage is busy or down right now. Wait a few minutes, then try again.',
    xbox_network:'Save Garage couldn’t reach Xbox cloud storage. Check your internet connection, VPN or firewall, then try again.',
    xbox_windows_arm:'The Xbox app’s sign-in didn’t start for Save Garage on this Windows on ARM PC. Install the latest Windows updates, update the Xbox app and Gaming Services in the Microsoft Store, restart the PC, then try again. If it still fails, use a PC with an Intel or AMD processor.'
  };
  document.addEventListener('click', e=>{
    if(!active())return;
    const nav=e.target.closest('[data-xbox-go], [data-act="go"]');
    const target=nav&&(nav.dataset.xboxGo||nav.dataset.view);
    if(nav&&!nav.disabled&&(target==='platform'||steps.some(s=>s[0]===target))){e.preventDefault();e.stopImmediatePropagation();go(target);return;}
    const b=e.target.closest('[data-xbox-action]');
    if(b&&!b.disabled){e.preventDefault();e.stopImmediatePropagation();perform(b.dataset.xboxAction);}
  },true);
  document.addEventListener('change',e=>{
    if(!active())return;
    if(e.target.dataset?.xboxSlot!==undefined&&!e.target.disabled){
      if(e.target.checked)selected.add(e.target.dataset.xboxSlot);else selected.delete(e.target.dataset.xboxSlot);
      bridge?.refresh();
    }
    if(e.target.id==='xbox-place-file'){const f=e.target.files?.[0];if(f)placeOpen(f,f.name);}
    if(e.target.id==='xbox-place-folder')placeFolder(e.target.files);
    if(e.target.id==='xbox-place-save'){place.save=Number(e.target.value);bridge?.refresh();}
    if(e.target.id==='xbox-place-slot'){place.container=e.target.value;bridge?.refresh();}
    if(e.target.matches?.('[data-xbox-ack]')){understood=e.target.checked;bridge?.refresh();}
  });
  window.addEventListener?.('resize',updateBackTop);
  document.fonts?.ready.then(updateBackTop);
  window.SGXboxFlow=Object.freeze({steps,errors,bind:b=>{bridge=b;},update,go,getStep:()=>step,renderInto,
    renderStatus,renderRoute,uploadNotice,uploadWarning:UPLOAD_WARNING,editorNav:navMarkup,editorSend,localPanel});
})(window,document);

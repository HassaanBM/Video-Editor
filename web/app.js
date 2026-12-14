/* Softcut UI — vanilla JS, no build step, works offline.
 *
 * The preview is the interesting part: it plays the ORIGINAL file and skips
 * the removed ranges in real time, so approving cuts costs no rendering at
 * all. See the player section below.
 */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const S = {
  state: null,
  project: null,     // full payload from /api/project/{id}
  proposals: [],
  plan: null,
  options: {},
  pendingDecisions: {},
  syncTimer: 0,
  expanded: {},
  showAll: {},
  fixMode: false,
  manual: [],          // your own cuts and protected ranges
  kfSel: null,         // which crop keyframe the nudge slider is editing
  overlays: [],        // what goes on screen
  ovOpen: '',          // the overlay whose editor is expanded
  notifications: [],   // the bell's feed, newest first
  unread: 0,
};

const KIND_LABEL = {
  phrase_repeat: 'Repeated phrases & false starts',
  repeat: 'Repeated words',
  stutter: 'Stutters',
  filler: 'Filler words',
  pause: 'Dead air',
  breath: 'Breaths',
  mumble: 'Mumbled (flagged, not cut)',
};
const KIND_ORDER = ['phrase_repeat', 'repeat', 'stutter', 'filler', 'pause', 'breath', 'mumble'];

/* ───────────────────────────────────────────────────────────── helpers ─── */

async function api(path, opts = {}) {
  const init = { ...opts };
  if (init.body && typeof init.body !== 'string' && !(init.body instanceof FormData)) {
    init.body = JSON.stringify(init.body);
    init.headers = { 'Content-Type': 'application/json', ...(init.headers || {}) };
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    // The bare browser message here is just "Failed to fetch" — true
    // whether the server crashed, is mid-restart, or never started. Naming
    // the request that actually failed turns that into something you can
    // act on instead of a dead end.
    throw new Error(
      `Could not reach ${(init.method || 'GET')} ${path} (${err.message}). `
      + "Softcut's server may be restarting or not running."
    );
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
  if (!res.ok) throw new Error((data && (data.detail || data.error)) || `HTTP ${res.status} (${path})`);
  return data;
}

/* ───────────────────────────────────────────────────────────── alerts ─── */

/* A toast is an acknowledgement, not a report. Anything the user has to act
 * on — a failed job, a missing model — stays on screen until it is fixed or
 * dismissed, with the button that fixes it right there. */

const alerts = new Map();

function alertShow({ id, kind = 'error', title, text, actionLabel, onAction, dismissable = true, jobId }) {
  const already = alerts.has(id);
  alerts.set(id, { kind, title, text, actionLabel, onAction, dismissable });
  renderAlerts();
  // Every error or warning banner also becomes a notification with the full
  // detail text, so it is still there to read later even once the banner
  // itself is dismissed or replaced — not just whatever toast happened to
  // be on screen at the time. Skipped on a plain re-show of the same id
  // (e.g. a reconnect retry) so it doesn't spam one entry per retry.
  if (!already && (kind === 'error' || kind === 'warn')) {
    pushNotification({ jobId, kind: kind === 'warn' ? 'warn' : 'error', title, text });
  }
}

function alertClear(id) {
  if (alerts.delete(id)) renderAlerts();
}

function renderAlerts() {
  const host = $('#alerts');
  host.innerHTML = '';
  alerts.forEach((a, id) => {
    const el = document.createElement('div');
    el.className = `alert ${a.kind}`;
    el.setAttribute('role', a.kind === 'error' ? 'alert' : 'status');
    el.innerHTML = `
      <div class="al-body">
        <div class="al-title"></div>
        <div class="al-text"></div>
      </div>
      <div class="al-actions"></div>`;
    $('.al-title', el).textContent = a.title;
    $('.al-text', el).textContent = a.text || '';
    if (!a.text) $('.al-text', el).remove();

    const actions = $('.al-actions', el);
    if (a.actionLabel && a.onAction) {
      const b = document.createElement('button');
      b.className = 'small primary';
      b.textContent = a.actionLabel;
      b.onclick = () => a.onAction();
      actions.appendChild(b);
    }
    if (a.dismissable) {
      const x = document.createElement('button');
      x.className = 'small ghost';
      x.textContent = 'Dismiss';
      x.onclick = () => alertClear(id);
      actions.appendChild(x);
    }
    host.appendChild(el);
  });
}

/* Setup problems are shown before they can bite, not after a job dies. */
function checkReadiness() {
  const checks = ((S.state || {}).health || {}).checks || [];
  const broken = checks.filter(c => !c.ok);
  if (!broken.length) { alertClear('readiness'); return; }

  const model = broken.find(c => c.fix === 'download_model');
  const ffmpeg = broken.find(c => c.fix === 'download_ffmpeg');
  const first = model || ffmpeg || broken[0];

  alertShow({
    id: 'readiness',
    kind: model ? 'info' : 'warn',
    title: model
      ? 'Getting the speech model'
      : `Setup incomplete — ${first.name}`,
    text: model
      ? 'About 90 MB, downloading once on this computer. You can add a video now — it will start as soon as this finishes. Use the button if it stalls.'
      : `${first.name}: ${first.detail}. Open Setup to fix it.`,
    actionLabel: model ? 'Retry the download'
      : (ffmpeg ? 'Download ffmpeg' : 'Open Setup'),
    dismissable: false,
    onAction: async () => {
      if (model) {
        try { await api('/api/setup/model', { method: 'POST', body: {} }); }
        catch (e) { toast(e.message, true); }
      } else if (ffmpeg) {
        try { await api('/api/setup/ffmpeg', { method: 'POST' }); }
        catch (e) { toast(e.message, true); }
      } else {
        showScreen('setup');
      }
    },
  });
}

let toastTimer = 0;
function toast(msg, bad = false, { notify = true } = {}) {
  const el = $('#toast');
  el.textContent = msg;
  el.classList.toggle('bad', !!bad);
  el.classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('on'), bad ? 7000 : 3200);
  // A toast is gone in seconds either way — an error one also gets a
  // permanent trace in Notifications, so "what was that message that just
  // flashed by" has somewhere to be answered after the fact. notify:false
  // is for call sites that already log this same failure more fully
  // themselves (a job's own alertShow, say) — so it isn't logged twice.
  if (bad && notify) pushNotification({ kind: 'error', title: 'Error', text: msg });
}

function fmt(t) {
  t = Math.max(0, t || 0);
  const m = Math.floor(t / 60), s = Math.floor(t % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

// Tenths matter for an edit you placed yourself: "0:12 to 0:12" is not a
// useful thing to read back to someone who just dragged a 400 ms selection.
function fmtx(t) {
  t = Math.max(0, t || 0);
  const m = Math.floor(t / 60);
  return `${m}:${(t % 60).toFixed(1).padStart(4, '0')}`;
}

function showScreen(name) {
  $$('.screen').forEach(el => el.classList.toggle('on', el.id === `screen-${name}`));
  $$('#nav button').forEach(b => b.classList.toggle('on', b.dataset.screen === name));
  $('#exportWrap').hidden = name !== 'review';
  $('#headMeta').hidden = name !== 'review';
  document.body.classList.toggle('editor-open', name === 'review');
  if (name !== 'review') { $('#video').pause(); P.playing = false; }
  // Brand is a panel inside Settings now, not a screen of its own, so both
  // render together whenever Settings opens — which of its panels is
  // visible is a separate, purely client-side toggle (see showSettingsSection).
  if (name === 'setup') { renderSetup(); loadBrand(); }
}

/* ──────────────────────────────────────────────────── settings side-nav ─── */

function showSettingsSection(sec) {
  $$('#settingsNav button').forEach(b => b.classList.toggle('on', b.dataset.sec === sec));
  $$('#settingsPanels .settingspanel').forEach(
    el => el.classList.toggle('on', el.dataset.panel === sec));
  if (sec === 'notifications') renderNotifFull();
}

$('#settingsNav').onclick = e => {
  const btn = e.target.closest('button[data-sec]');
  if (btn) showSettingsSection(btn.dataset.sec);
};

$('#navSettings').onclick = () => showScreen('setup');

/* ─────────────────────────────────────────────────────── export menu ─── */

$('#exportBtn').onclick = e => {
  e.stopPropagation();
  $('#exportMenu').classList.toggle('on');
};
$('#exportMenu').addEventListener('click', e => {
  if (e.target.closest('button')) $('#exportMenu').classList.remove('on');
});
document.addEventListener('click', () => $('#exportMenu').classList.remove('on'));

/* ───────────────────────────────────────────────── editor panel chrome ─── */

// Tools panel: the tabs are the title bar, and switching one must not also
// toggle the panel collapsed (a dblclick on a tab is the rare edge case
// that does both, which is fine).
$('#toolsTabs').querySelectorAll('button').forEach(btn => {
  btn.onclick = e => {
    e.stopPropagation();
    $('#toolsTabs').querySelectorAll('button').forEach(b => b.classList.toggle('on', b === btn));
    $$('#toolsPanel > .panelbody > .tabpane').forEach(
      p => p.classList.toggle('on', p.dataset.pane === btn.dataset.tab));
    // Centering the selected tab (rather than snapping it flush to an edge)
    // leaves a sliver of its neighbour showing whenever there's more to
    // scroll to, so the tab strip never looks like the whole list fit.
    btn.scrollIntoView({ inline: 'center', block: 'nearest', behavior: 'smooth' });
  };
});

// Collapsing the Tools column is horizontal — it shrinks to a thin strip so
// Preview can grow into the freed space, not just hide its own contents in
// place. Double-click is deliberately the only way in: an everyday action
// has no business living behind a title-bar icon nobody will find, and a
// rare one has no business cluttering the title bar with a button for it.
$('#toolsTitle').addEventListener('dblclick', () => {
  $('#toolsPanel').classList.toggle('collapsed');
});

// Preview has no such toggle — it is the one thing on this screen that
// should never shrink to a strip — but it does get to go full-screen.
const maxScrim = document.createElement('div');
maxScrim.className = 'maxscrim';
document.body.appendChild(maxScrim);
$('#previewMaximize').onclick = () => {
  const on = $('#previewPanel').classList.toggle('maximized');
  maxScrim.classList.toggle('on', on);
  $('#previewMaximize').textContent = on ? '⤡' : '⤢';
  $('#previewMaximize').title = on ? 'Restore' : 'Maximize';
};
maxScrim.onclick = () => {
  $('#previewPanel').classList.remove('maximized');
  maxScrim.classList.remove('on');
  $('#previewMaximize').textContent = '⤢';
  $('#previewMaximize').title = 'Maximize';
};

// The top row's height is a drag, same as resizing any editor's panels.
(function () {
  const resizer = $('#rowResizer');
  const topRow = $('#topRow');
  let dragging = false, startY = 0, startH = 0;
  resizer.addEventListener('mousedown', e => {
    dragging = true; resizer.classList.add('active');
    startY = e.clientY; startH = topRow.getBoundingClientRect().height;
    e.preventDefault();
  });
  document.addEventListener('mousemove', e => {
    if (!dragging) return;
    topRow.style.height = `${Math.max(260, Math.min(900, startH + (e.clientY - startY)))}px`;
  });
  document.addEventListener('mouseup', () => { dragging = false; resizer.classList.remove('active'); });
})();

// Timeline zoom: widens the scrollable inner track so a manual cut can be
// placed precisely instead of fighting for a pixel at full-clip width.
$('#tlZoom').addEventListener('input', function () {
  $('#tlInner').style.width = `${this.value * 100}%`;
});

// The Preview/Tools split is a drag too, the same as the row above it.
(function () {
  const resizer = $('#colResizer');
  const tools = $('#toolsPanel');
  let dragging = false, startX = 0, startW = 0;
  resizer.addEventListener('mousedown', e => {
    if (tools.classList.contains('collapsed')) return;
    dragging = true; resizer.classList.add('active');
    startX = e.clientX; startW = tools.getBoundingClientRect().width;
    e.preventDefault();
  });
  document.addEventListener('mousemove', e => {
    if (!dragging) return;
    // Dragging right shrinks the Tools column (it sits to the right of the
    // handle), so the width moves opposite to the pointer.
    tools.style.flexBasis = `${Math.max(240, Math.min(720, startW - (e.clientX - startX)))}px`;
  });
  document.addEventListener('mouseup', () => { dragging = false; resizer.classList.remove('active'); });
})();

/* ───────────────────────────────────────────────────── notifications ─── */

/* Every finished job — not just render and analyse, every kind now writes a
 * row to the job log (see app/jobs.py) — becomes one of these. The bell is
 * both an inbox (click it, the list is still there) and a toast (a new one
 * pops it open on its own and fades back out), and clicking any entry jumps
 * to Recent jobs and flashes the exact row that produced it, so "what just
 * happened" always has somewhere concrete to point.
 */

const NOTIF_CAP = 200;
const NOTIF_FADE_MS = 5000;
let notifFadeTimer = 0;
let pendingLogHighlight = '';

function relTime(ms) {
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 5) return 'just now';
  if (s < 60) return `${Math.floor(s)}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function renderBellBadge() {
  const badge = $('#bellBadge');
  badge.hidden = S.unread <= 0;
  badge.textContent = S.unread > 9 ? '9+' : String(S.unread);
}

function renderNotifList() {
  const list = $('#bellList');
  list.innerHTML = '';
  if (!S.notifications.length) {
    list.innerHTML = '<p class="hint" id="bellEmpty">Nothing yet — finished '
      + 'jobs and things worth a look will show up here.</p>';
    return;
  }
  S.notifications.forEach(n => {
    const row = buildNotifRow(n);
    row.onclick = () => {
      $('#bellDrop').hidden = true;
      goToNotification(n);
    };
    list.appendChild(row);
  });
}

function buildNotifRow(n) {
  const row = document.createElement('div');
  row.className = `notifrow ${n.kind || ''}` + (n.kind === 'error' ? ' bad' : '');
  row.innerHTML = '<div class="notiftitle"><span class="notifkindtag"></span><span class="notiftitletext"></span></div>'
    + '<div class="notiftext muted small"></div>'
    + '<div class="notiftime muted small"></div>';
  $('.notifkindtag', row).textContent = n.kind || 'info';
  $('.notiftitletext', row).textContent = n.title;
  $('.notiftext', row).textContent = n.text || '';
  $('.notiftime', row).textContent = `${relTime(n.time)} · ${new Date(n.time).toLocaleString()}`;
  return row;
}

// A notification tied to a job (jobId set) jumps to that job's row in
// Recent jobs, same as before. One that is not — a plain fetch/validation
// error, say — has no job row to jump to, so it opens the full
// Notifications page instead, where its own full text is sitting right
// there rather than truncated in the dropdown.
function goToNotification(n) {
  if (n.jobId) { goToLogEntry(n.jobId); return; }
  showScreen('setup');
  showSettingsSection('notifications');
}

function renderNotifFull() {
  const list = $('#notifFullList');
  list.innerHTML = '';
  $('#notifFullEmpty').style.display = S.notifications.length ? 'none' : 'block';
  S.notifications.forEach(n => {
    const row = buildNotifRow(n);
    row.style.cursor = n.jobId ? 'pointer' : 'default';
    if (n.jobId) row.onclick = () => goToLogEntry(n.jobId);
    list.appendChild(row);
  });
}

$('#notifClearAll').onclick = () => {
  S.notifications = [];
  S.unread = 0;
  renderBellBadge();
  renderNotifList();
  renderNotifFull();
};

function pushNotification({ jobId, kind, title, text }) {
  S.notifications.unshift({ jobId, kind, title, text, time: Date.now() });
  S.notifications.length = Math.min(S.notifications.length, NOTIF_CAP);
  S.unread += 1;
  renderBellBadge();
  renderNotifList();
  // Pops the same dropdown the bell's own click opens, rather than a second
  // element — one thing to keep in sync instead of two. It is not marked
  // read by appearing; only looking at it on purpose (clicking the bell, or
  // an entry) clears the badge.
  $('#bellDrop').hidden = false;
  armNotifFade();
}

function armNotifFade() {
  clearTimeout(notifFadeTimer);
  notifFadeTimer = setTimeout(() => { $('#bellDrop').hidden = true; }, NOTIF_FADE_MS);
}

function goToLogEntry(jobId) {
  pendingLogHighlight = jobId;
  showScreen('setup');
  showSettingsSection('jobs');
  // renderSetup() (inside showScreen) kicked off the /api/logs fetch; its
  // own .then() calls flashLogRow once the rows actually exist. If they
  // happen to exist already (a second click on the same notification), do
  // it immediately rather than waiting on a fetch that isn't coming.
  const existing = document.querySelector(`.logrow[data-job-id="${jobId}"]`);
  if (existing) flashLogRow(jobId);
}

function flashLogRow(jobId) {
  pendingLogHighlight = '';
  const row = document.querySelector(`.logrow[data-job-id="${jobId}"]`);
  if (!row) return;        // older than the 25 rows shown, or already pruned
  row.scrollIntoView({ block: 'center', behavior: 'smooth' });
  // A quick snap to the highlight colour, then a slow fade back to nothing —
  // two different speeds, so it is impossible to miss arriving and never
  // jarring about leaving. Done with inline styles rather than a CSS class
  // because the two phases need two different transition durations in
  // sequence, which a single class toggle cannot express.
  row.style.transition = 'none';
  row.style.backgroundColor = 'var(--accent-soft)';
  requestAnimationFrame(() => {
    row.style.transition = 'background-color 2.4s ease';
    requestAnimationFrame(() => { row.style.backgroundColor = 'transparent'; });
  });
}

$('#navBell').onclick = e => {
  e.stopPropagation();
  const open = $('#bellDrop').hidden;
  $('#bellDrop').hidden = !open;
  if (open) {
    clearTimeout(notifFadeTimer);
    S.unread = 0;
    renderBellBadge();
  }
};
document.addEventListener('click', e => {
  if (!$('#bellDrop').hidden && !e.target.closest('.iconwrap')) {
    $('#bellDrop').hidden = true;
  }
});
$('#bellDrop').addEventListener('mouseenter', () => clearTimeout(notifFadeTimer));
$('#bellDrop').addEventListener('mouseleave', armNotifFade);

/* ─────────────────────────────────────────────────────────── bootstrap ─── */

async function loadState() {
  S.state = await api('/api/state');
  // Brand and Design are how the look gets decided, not how it is shown — a
  // build someone else is running still displays whatever brand was shipped
  // with it (favicon, logo, overlay colours all still come from the same
  // place), it just never gets to change it. Hiding the buttons is the whole
  // guard on this side; the server refuses the routes either way.
  $$('.parent-only').forEach(el => el.hidden = !S.state.is_parent);
  const hw = S.state.hardware;
  // Moved off the top bar and into Settings → About: the redesigned header
  // only carries the handful of things worth a click, and machine specs are
  // read once, not something you need in view while you work.
  $('#aboutMachine').textContent =
    `${hw.threads} threads · ${hw.ram_gb} GB RAM${hw.low_resource ? ' · low-resource mode' : ''}`;
  $('#aboutDataDir').textContent = S.state.data_root || '';
  // Set from the server so the picker's filter and what the backend accepts
  // can never drift apart.
  const accept = S.state.accept || {};
  if (accept.media) $('#fileInput').setAttribute('accept', accept.media);
  if (accept.music) $('#musicFile').setAttribute('accept', accept.music);
  renderProjects();
  renderSetup();
  applyBrandMark();
  checkReadiness();
}

function filteredSortedProjects() {
  const all = (S.state && S.state.projects) || [];
  const q = ($('#libSearch').value || '').trim().toLowerCase();
  const filter = $('#libFilter').value;
  const sort = $('#libSort').value;

  let out = all.filter(p => {
    if (q && !(p.title || '').toLowerCase().includes(q)) return false;
    if (filter === 'missing' && !p.missing_source) return false;
    if (filter === 'rendered' && !p.last_output) return false;
    return true;
  });

  const cmp = {
    newest: (a, b) => (b.created_at || '').localeCompare(a.created_at || ''),
    oldest: (a, b) => (a.created_at || '').localeCompare(b.created_at || ''),
    name: (a, b) => (a.title || '').localeCompare(b.title || ''),
    duration: (a, b) => (b.duration || 0) - (a.duration || 0),
    words: (a, b) => (b.words || 0) - (a.words || 0),
  }[sort] || null;
  if (cmp) out = out.slice().sort(cmp);
  return out;
}

function renderProjects() {
  const list = $('#projectList');
  const all = (S.state && S.state.projects) || [];
  const projects = filteredSortedProjects();
  list.innerHTML = '';
  $('#libraryEmpty').style.display = all.length ? 'none' : 'block';
  $('#libraryNoMatch').hidden = !(all.length && !projects.length);
  projects.forEach(p => {
    const el = document.createElement('button');
    el.className = 'pcard';
    const mins = p.duration ? `${(p.duration / 60).toFixed(1)} min` : '';
    el.innerHTML = `
      <div class="noimg"></div>
      <div class="body">
        <div class="t"></div>
        <div class="m">${mins}${p.words ? ` · ${p.words} words` : ''}${p.missing_source ? ' · source missing' : ''}</div>
      </div>`;
    $('.t', el).textContent = p.title;
    const img = document.createElement('img');
    img.alt = '';
    img.src = `/api/project/${p.id}/thumb`;
    img.onload = () => $('.noimg', el).replaceWith(img);
    img.onerror = () => {};
    el.onclick = () => openProject(p.id);
    el.oncontextmenu = e => { e.preventDefault(); openPcardMenu(p, e.clientX, e.clientY); };
    list.appendChild(el);
  });
}

['libSearch', 'libFilter', 'libSort'].forEach(id => {
  const el = $(`#${id}`);
  el.addEventListener(id === 'libSearch' ? 'input' : 'change', renderProjects);
});

/* ───────────────────────────────────────────────── project context menu ─── */

let pcardMenuTarget = null;
function openPcardMenu(project, x, y) {
  pcardMenuTarget = project;
  const menu = $('#pcardMenu');
  menu.hidden = false;
  const w = menu.offsetWidth || 180, h = menu.offsetHeight || 160;
  menu.style.left = `${Math.min(x, window.innerWidth - w - 4)}px`;
  menu.style.top = `${Math.min(y, window.innerHeight - h - 4)}px`;
}
function closePcardMenu() { $('#pcardMenu').hidden = true; pcardMenuTarget = null; }
document.addEventListener('click', e => {
  if (!e.target.closest('#pcardMenu')) closePcardMenu();
});
document.addEventListener('contextmenu', e => {
  if (!e.target.closest('.pcard')) closePcardMenu();
});

$('#pcardMenu').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn || !pcardMenuTarget) return;
  const p = pcardMenuTarget;
  closePcardMenu();

  if (btn.dataset.act === 'open') {
    openProject(p.id);
  } else if (btn.dataset.act === 'opentab') {
    window.open(`${location.origin}${location.pathname}#project=${p.id}`, '_blank');
  } else if (btn.dataset.act === 'rename') {
    const next = prompt('Rename this video:', p.title);
    if (!next || !next.trim() || next.trim() === p.title) return;
    try {
      await api(`/api/project/${p.id}/rename`, { method: 'POST', body: { title: next.trim() } });
      toast('Renamed.');
      loadState();
    } catch (err) { toast(err.message, true); }
  } else if (btn.dataset.act === 'remove') {
    if (!confirm(`Remove "${p.title}"? This deletes the project — not the original video file.`)) return;
    try {
      await api(`/api/project/${p.id}`, { method: 'DELETE' });
      toast('Removed.');
      loadState();
    } catch (err) { toast(err.message, true); }
  }
});

/* ───────────────────────────────────────────────────────────── ingest ─── */

$('#addTabs').onclick = e => {
  const btn = e.target.closest('button[data-add]');
  if (!btn) return;
  $$('#addTabs button').forEach(b => b.classList.toggle('on', b === btn));
  $$('.addpane').forEach(p => p.classList.toggle('on', p.dataset.pane === btn.dataset.add));
};

$('#urlGo').onclick = async () => {
  const url = $('#urlInput').value.trim();
  if (!url) return toast('Paste a link first.', true);
  try {
    alertClear('ingest');
    await api('/api/ingest/url', { method: 'POST', body: { url } });
    $('#urlInput').value = '';
  } catch (e) {
    alertShow({ id: 'ingest', kind: 'error', title: 'Could not add that link', text: e.message });
    toast(e.message, true, { notify: false });
  }
};

$('#pathGo').onclick = async () => {
  const path = $('#pathInput').value.trim();
  if (!path) return toast('Enter a file path first.', true);
  try {
    alertClear('ingest');
    await api('/api/ingest/path', { method: 'POST', body: { path } });
    $('#pathInput').value = '';
  } catch (e) {
    alertShow({ id: 'ingest', kind: 'error', title: 'Could not use that file', text: e.message });
    toast(e.message, true, { notify: false });
  }
};

/* ────────────────────────────────────────────── choosing a file ─── */

let pendingFile = null;

function fmtBytes(n) {
  if (!n) return '';
  const mb = n / 1048576;
  return mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${mb.toFixed(1)} MB`;
}

/* Draw a frame from the chosen file without uploading it. Browsers can't
 * decode every container — HEVC in particular — so failure is expected and
 * the card simply shows the file details instead of a picture. */
function localThumb(file, done) {
  let url;
  try { url = URL.createObjectURL(file); } catch { return done(null, null); }
  const v = document.createElement('video');
  let settled = false;
  const finish = (data, meta) => {
    if (settled) return;
    settled = true;
    try { URL.revokeObjectURL(url); } catch {}
    done(data, meta);
  };
  v.preload = 'metadata';
  v.muted = true;
  v.playsInline = true;
  v.src = url;
  v.onloadeddata = () => {
    // A quarter of the way in, not a second or two. Recordings routinely open
    // with the speaker reaching away from the record button, so the first
    // frames are the least representative ones in the whole file.
    const d = v.duration || 4;
    try { v.currentTime = Math.max(0.3, Math.min(d * 0.25, 30)); }
    catch { finish(null, null); }
  };
  const grab = () => {
    try {
      if (!v.videoWidth) return finish(null, { duration: v.duration });
      const w = 296;
      const c = document.createElement('canvas');
      c.width = w;
      c.height = Math.round(w * (v.videoHeight / v.videoWidth));
      c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);
      finish(c.toDataURL('image/jpeg', 0.72),
        { duration: v.duration, width: v.videoWidth, height: v.videoHeight });
    } catch { finish(null, { duration: v.duration }); }
  };

  v.onseeked = () => {
    // 'seeked' fires before the new frame has necessarily been painted, and
    // drawing then yields a black rectangle. requestVideoFrameCallback waits
    // for an actual presented frame; the timeout covers browsers without it
    // and the case where no new frame is presented at all.
    let drawn = false;
    const once = () => { if (!drawn) { drawn = true; grab(); } };
    if (typeof v.requestVideoFrameCallback === 'function') {
      try { v.requestVideoFrameCallback(once); } catch { /* fall through */ }
    }
    setTimeout(once, 220);
  };
  v.onerror = () => finish(null, null);
  setTimeout(() => finish(null, null), 6000);
}

function showFilePreview(file) {
  pendingFile = file;
  $('#filePreview').hidden = false;
  $('#fileNone').textContent = '';
  $('#fpName').textContent = file.name;
  $('#fpMeta').textContent = fmtBytes(file.size);
  $('#fpBarWrap').hidden = true;
  $('#fpFill').style.width = '0%';
  $('#fpUpload').disabled = false;
  $('#fpUpload').textContent = 'Upload and analyse';
  const thumb = $('#fpThumb');
  thumb.innerHTML = '<span>reading…</span>';

  localThumb(file, (data, meta) => {
    if (pendingFile !== file) return;
    if (data) {
      const img = document.createElement('img');
      img.alt = '';
      img.src = data;
      thumb.innerHTML = '';
      thumb.appendChild(img);
    } else {
      thumb.innerHTML = '<span>no preview<br>for this format</span>';
    }
    const bits = [fmtBytes(file.size)];
    if (meta && meta.duration) bits.push(fmt(meta.duration));
    if (meta && meta.width) bits.push(`${meta.width}×${meta.height}`);
    $('#fpMeta').textContent = bits.join(' · ');
  });
}

function clearFilePreview() {
  pendingFile = null;
  $('#filePreview').hidden = true;
  $('#fileInput').value = '';
  $('#fileNone').textContent = 'No file chosen yet.';
}

$('#fileInput').onchange = e => {
  const file = e.target.files && e.target.files[0];
  if (file) showFilePreview(file);
};

$('#fpCancel').onclick = () => clearFilePreview();

/* XMLHttpRequest rather than fetch: fetch cannot report upload progress, and
 * a silent multi-hundred-megabyte copy is exactly the kind of wait that makes
 * an app feel broken. */
$('#fpUpload').onclick = () => {
  const file = pendingFile;
  if (!file) return;
  const fd = new FormData();
  fd.append('file', file);

  $('#fpUpload').disabled = true;
  $('#fpUpload').textContent = 'Uploading…';
  $('#fpBarWrap').hidden = false;

  const xhr = new XMLHttpRequest();
  xhr.open('POST', '/api/ingest/upload');
  xhr.upload.onprogress = ev => {
    if (!ev.lengthComputable) return;
    const pct = ev.loaded / ev.total;
    $('#fpFill').style.width = `${Math.round(pct * 100)}%`;
    $('#fpMeta').textContent =
      `${fmtBytes(ev.loaded)} of ${fmtBytes(ev.total)} — ${Math.round(pct * 100)}%`;
  };
  xhr.onload = () => {
    if (xhr.status >= 200 && xhr.status < 300) {
      $('#fpMeta').textContent = 'Uploaded — analysing…';
      $('#fpUpload').textContent = 'Uploaded';
      setTimeout(clearFilePreview, 1200);
    } else {
      let detail = `Upload failed (HTTP ${xhr.status})`;
      try { detail = JSON.parse(xhr.responseText).detail || detail; } catch {}
      alertShow({ id: 'upload', kind: 'error', title: 'Upload failed', text: detail });
      toast(detail, true, { notify: false });
      $('#fpUpload').disabled = false;
      $('#fpUpload').textContent = 'Try again';
    }
  };
  xhr.onerror = () => {
    const msg = 'Upload failed — the connection to Softcut dropped.';
    alertShow({ id: 'upload', kind: 'error', title: 'Upload failed', text: msg });
    $('#fpUpload').disabled = false;
    $('#fpUpload').textContent = 'Try again';
  };
  xhr.send(fd);
};

/* ────────────────────────────────────────────────────────────── jobs ─── */

function etaText(job) {
  // Only once there is enough progress for the estimate to mean anything.
  if (job.status !== 'running' || job.progress < 0.04) return '';
  const elapsed = job.elapsed || 0;
  if (elapsed < 2) return '';
  const remaining = elapsed * (1 - job.progress) / job.progress;
  if (!isFinite(remaining) || remaining < 1) return '';
  if (remaining < 60) return `about ${Math.round(remaining)}s left`;
  const mins = Math.round(remaining / 60);
  return `about ${mins} min left`;
}

const jobbar = {
  el: $('#jobbar'),
  current: null,
  show(job) {
    this.current = job;
    this.el.classList.add('on');
    $('#jbTitle').textContent = job.title || job.kind;
    $('#jbMsg').textContent = job.status === 'queued'
      ? 'Queued — waiting for the current job to finish'
      : (job.message || 'Working…');
    $('#jbFill').style.width = `${Math.round(job.progress * 100)}%`;
    $('#jbPct').textContent = `${Math.round(job.progress * 100)}%`;
    $('#jbEta').textContent = etaText(job);
  },
  hide() { this.el.classList.remove('on'); this.current = null; },
};

$('#jbCancel').onclick = async () => {
  if (jobbar.current) {
    await api(`/api/jobs/${jobbar.current.id}/cancel`, { method: 'POST' }).catch(() => {});
  }
};

const JOB_LABEL = {
  analyze: 'Analysis', render: 'Render', suggest: 'Clip search',
  questions: 'Question search', ai_review: 'AI review',
  ai_test: 'Connection test',
  setup_model: 'Model download', setup_ffmpeg: 'ffmpeg download',
  publish_build: 'Build', publish_release: 'Publish',
  drive_connect: 'Google Drive',
};
const jobLabel = job => JOB_LABEL[job.kind] || job.kind;

function handleJob(job) {
  if (job.status === 'running' || job.status === 'queued') {
    alertClear(`job-${job.id}`);
    jobbar.show(job);
    return;
  }
  jobbar.hide();

  if (job.status === 'error') {
    const err = job.error || 'Something failed.';
    const needsModel = /speech model/i.test(err);
    alertShow({
      id: `job-${job.id}`,
      kind: 'error',
      jobId: job.id,
      title: `${jobLabel(job)} failed`,
      text: err,
      actionLabel: needsModel ? 'Download the model' : 'Open Setup',
      onAction: async () => {
        if (needsModel) {
          try {
            await api('/api/setup/model', { method: 'POST', body: {} });
            alertClear(`job-${job.id}`);
          } catch (e) { toast(e.message, true); }
        } else {
          showScreen('setup');
        }
      },
    });
    toast(err, true, { notify: false });
    loadState();
    return;
  }

  if (job.status === 'cancelled') { toast('Cancelled.'); return; }

  // Every kind below writes one line of "what happened" that the toast
  // already said out loud for the moment; the notification is that same
  // line kept around in the bell for later, pointed at the log row that
  // now exists for every job kind, not only render and analyse.
  let note = '';

  if (job.kind === 'analyze' && job.result && job.result.project_id) {
    const scheduled = /\(scheduled:/.test(job.title || '');
    note = `Found ${job.result.proposals} things to look at.`
      + (scheduled ? ' Added to Library.' : '');
    toast(note);
    // A job you started yourself jumps straight to it; one the scheduler
    // found on its own just lands quietly in Library — switching your
    // screen out from under you for a video you did not ask about right
    // now would be worse than making you click it.
    if (scheduled) loadState();
    else loadState().then(() => openProject(job.result.project_id));
  } else if (job.kind === 'suggest' && job.result) {
    note = `${job.result.clips} clips suggested (${job.result.scored_by}).`;
    toast(note);
    if (S.project) selectClipFirst(job.result.project_id);
  } else if (job.kind === 'questions' && job.result) {
    note = `${job.result.questions} questions found (${job.result.found_by}) — `
      + 'cards and tags added.';
    toast(`${note} Edit any of them below.`);
    if (S.project) selectClipFirst(job.result.project_id);
  } else if (job.kind === 'ai_review' && job.result) {
    note = job.result.note || 'AI review done.';
    toast(note);
    if (S.project) selectClipFirst(job.result.project_id);
  } else if (job.kind === 'ai_test') {
    const r = job.result || {};
    renderAiStatus(r);
    note = '';          // seen immediately in the AI panel; not worth a bell entry
  } else if (job.kind === 'drive_connect' && job.result) {
    note = 'Connected to Google Drive.';
    toast(note);
    renderDrive();
  } else if (job.kind === 'publish_build' && job.result) {
    S.publishInstaller = job.result.installer_path;
    note = `Built ${job.result.installer_path.split(/[\\/]/).pop()}.`;
    toast(note);
    renderPublish();
  } else if (job.kind === 'publish_release' && job.result) {
    const r = job.result;
    note = r.dry_run
      ? `Preview OK for ${r.tag} — nothing was actually published.`
      : `Published ${r.tag}.`;
    toast(note);
    showPublishResult(r);
    if (r.dry_run) {
      $('#publishGo').disabled = false;
      $('#publishGo').title = 'Tags, pushes, and creates a public release';
    }
    renderPublish();
  } else if (job.kind === 'render' && job.result && job.result.output) {
    const out = job.result.output;
    const files = job.result.outputs || [];
    const extras = Object.entries(job.result.exports || {})
      .filter(([k]) => !k.endsWith('_error'))
      .map(([k]) => k.toUpperCase());
    const shapes = files.length > 1
      ? ` · ${files.map(f => `${f.label} ${f.frame[0]}×${f.frame[1]}`).join(', ')}`
      : '';
    note = `Rendered${shapes}`
      + `${extras.length ? ` · also wrote ${extras.join(', ')}` : ''}`;
    toast(note);
    showOutputLink(out, 'Open output folder');
    loadState();
  } else {
    note = job.message || 'Finished.';
    toast(note);
    loadState();
  }

  if (note) {
    pushNotification({ jobId: job.id, kind: 'ok', title: jobLabel(job), text: note });
  }
}

/* If this stream is down the interface goes quiet — no progress, no
 * completions, no errors. That failure is invisible by nature, so it gets
 * said out loud rather than left to look like nothing is happening. */
let streamWarnTimer = 0;

function connectEvents() {
  const es = new EventSource('/api/jobs/stream');
  S.events = es;

  es.onopen = () => {
    clearTimeout(streamWarnTimer);
    alertClear('stream');
  };

  es.onmessage = ev => {
    try { handleJob(JSON.parse(ev.data)); } catch {}
  };

  // Softcut was quit from this or any other open tab.
  es.addEventListener('quit', showClosedScreen);

  es.onerror = () => {
    if (S.quitting) return;
    // EventSource reconnects by itself; only complain if it stays down.
    clearTimeout(streamWarnTimer);
    streamWarnTimer = setTimeout(() => {
      if (es.readyState === 1) return;
      alertShow({
        id: 'stream',
        kind: 'warn',
        title: 'Lost contact with Softcut',
        text: 'Progress and errors will not update until it reconnects. If you closed the Softcut terminal window, start it again with run.bat.',
        actionLabel: 'Reload',
        onAction: () => location.reload(),
      });
    }, 5000);
  };
}

function showClosedScreen() {
  S.quitting = true;
  clearTimeout(streamWarnTimer);
  if (S.events) S.events.close();
  document.body.innerHTML = '<main class="closedscreen"><h1>Softcut is closed</h1>'
    + '<p>You can close this tab. To use Softcut again, open it the same way '
    + 'you started it.</p></main>';
}

$('#navQuit').onclick = async () => {
  if (!confirm('Quit Softcut?\n\nAnything still running — a render, a download — '
    + 'will be stopped.')) return;
  S.quitting = true;
  if (S.events) S.events.close();
  try { await api('/api/quit', { method: 'POST' }); } catch {}
  showClosedScreen();
};

/* ─────────────────────────────────────────────────────────── project ─── */

async function openProject(id) {
  try {
    const payload = await api(`/api/project/${id}`);
    applyPayload(payload);
    showScreen('review');
    $('#nav button[data-screen=review]').disabled = false;
  } catch (e) { toast(e.message, true); }
}

function applyPayload(payload) {
  S.project = payload;
  S.proposals = payload.proposals || [];
  S.plan = payload.plan;
  S.options = payload.options || {};
  S.clips = payload.clips || [];
  S.clip = payload.clip || null;
  S.manual = payload.manual_edits || [];
  S.overlays = payload.overlays || [];
  S.pendingDecisions = {};

  $('#revTitle').textContent = payload.project.title;
  const pr = payload.probe || {};
  $('#revMeta').textContent =
    `${fmt(pr.duration)} · ${pr.width}×${pr.height} · ${pr.video_codec || '?'}`
    + (payload.is_proxy ? ' · previewing a lightweight copy' : '');
  $('#aiNote').textContent = payload.llm_note || '';

  syncOptionControls();
  renderClips();
  renderLook();
  renderManual();
  renderOverlays();
  renderMusic();
  setupMusic();
  renderStats();
  renderGroups();
  renderTranscript();
  setupPlayer(payload);
}

/* Click the title to rename it. The rename also renames any clip still
 * carrying the video's own name (see /rename in app/main.py), so a render
 * started right after picks up the new name — not just the heading. */
$('#revTitle').onclick = () => {
  if (!S.project) return;
  const h2 = $('#revTitle');
  const current = h2.textContent;
  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'renametitle';
  input.value = current;
  input.maxLength = 90;
  h2.replaceWith(input);
  input.focus();
  input.select();

  let done = false;
  const commit = async () => {
    if (done) return;
    done = true;
    const val = input.value.trim();
    input.replaceWith(h2);
    if (!val || val === current) { h2.textContent = current; return; }
    try {
      applyPayload(await api(`/api/project/${S.project.project.id}/rename`, {
        method: 'POST', body: { title: val, clip: (S.clip || {}).id || '' },
      }));
      toast('Renamed.');
      loadState();
    } catch (e) { h2.textContent = current; toast(e.message, true); }
  };
  input.addEventListener('blur', commit);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter') input.blur();
    else if (e.key === 'Escape') { input.value = current; input.blur(); }
  });
};

/* ─────────────────────────────────────────────────────────────── clips ─── */

const SOURCE_LABEL = { llm: 'AI pick', local: 'Local pick', manual: 'Yours', full: 'Whole recording' };

function renderClips() {
  const host = $('#clipList');
  host.innerHTML = '';
  const clips = S.clips || [];
  $('#clipsNote').textContent = clips.length > 1
    ? `${clips.length} clips — each renders separately.`
    : 'One clip to start: the whole recording.';

  clips.forEach(c => {
    const el = document.createElement('div');
    el.className = 'clipcard' + (S.clip && c.id === S.clip.id ? ' on' : '');
    el.innerHTML = `
      <div class="ct"></div>
      <div class="cm"></div>
      <div class="cx">
        <span class="badge"></span>
        <span class="flex"></span>
        <button class="small ghost" data-act="del" title="Remove this clip">Remove</button>
      </div>`;
    $('.ct', el).textContent = c.title;
    $('.cm', el).textContent = `${fmt(c.start)}–${fmt(c.end)} · ${fmt(c.duration)} long`;
    $('.badge', el).textContent = SOURCE_LABEL[c.source] || c.source;
    el.onclick = ev => {
      if (ev.target.closest('button')) return;
      selectClip(c.id);
    };
    $('button[data-act=del]', el).onclick = async () => {
      if (clips.length <= 1) return toast('A project keeps at least one clip.', true);
      try {
        await api(`/api/project/${S.project.project.id}/clip/${c.id}`, { method: 'DELETE' });
        selectClip(clips.find(x => x.id !== c.id).id);
      } catch (e) { toast(e.message, true); }
    };
    host.appendChild(el);
  });
}

async function selectClip(clipId) {
  try {
    const payload = await api(`/api/project/${S.project.project.id}?clip=${clipId}`);
    applyPayload(payload);
  } catch (e) { toast(e.message, true); }
}

async function patchClip(patch) {
  if (!S.project || !S.clip) return;
  try {
    const payload = await api(
      `/api/project/${S.project.project.id}/clip/${S.clip.id}`,
      { method: 'POST', body: patch },
    );
    applyPayload(payload);
  } catch (e) { toast(e.message, true); }
}

$('#suggestBtn').onclick = async () => {
  try {
    await api(`/api/project/${S.project.project.id}/clips/suggest`,
      { method: 'POST', body: { use_ai: true } });
  } catch (e) { toast(e.message, true); }
};

$('#addClipBtn').onclick = async () => {
  const v = $('#video');
  const start = Math.max(0, v.currentTime || 0);
  const dur = (S.project.probe || {}).duration || 0;
  const end = Math.min(dur, start + Math.min(120, Math.max(30, dur - start)));
  if (end - start < 1) return toast('Move the playhead earlier first.', true);
  try {
    const payload = await api(`/api/project/${S.project.project.id}/clips`, {
      method: 'POST',
      body: { title: `Clip from ${fmt(start)}`, start, end },
    });
    applyPayload(payload);
    toast('Clip added — drag its ends on the timeline or edit the times.');
  } catch (e) { toast(e.message, true); }
};

$('#aiReviewBtn').onclick = async () => {
  try {
    await api(`/api/project/${S.project.project.id}/ai-review`, { method: 'POST' });
  } catch (e) { toast(e.message, true); }
};

/* ──────────────────────────────────────────────────────────────── look ─── */

function renderLook() {
  const clip = S.clip || {};
  const cap = clip.captions || {};
  const rf = clip.reframe || {};
  const info = (S.project && S.project.reframe) || {};
  const presets = (S.state && S.state.caption_presets) || [];
  const aspects = (S.state && S.state.reframe_options) || [];

  const primary = rf.aspect || 'original';
  const tabs = $('#aspectTabs');
  tabs.innerHTML = '';
  aspects.forEach(a => {
    const b = document.createElement('button');
    b.textContent = a.label;
    b.className = primary === a.aspect ? 'on' : '';
    b.onclick = () => patchClip({ reframe: { aspect: a.aspect, offset: 0 } });
    tabs.appendChild(b);
  });

  // Extra shapes to write in the same render. The one already being made is
  // shown but disabled rather than hidden, so the row does not reshuffle
  // every time you change the main shape.
  const also = info.also || [];
  const alsoBox = $('#alsoTabs');
  alsoBox.innerHTML = '';
  aspects.forEach(a => {
    const b = document.createElement('button');
    b.className = 'alsochip' + (also.includes(a.aspect) ? ' on' : '');
    b.textContent = a.label;
    if (a.aspect === primary) {
      b.disabled = true;
      b.title = 'Already the main shape';
    } else {
      b.onclick = () => {
        const next = also.includes(a.aspect)
          ? also.filter(x => x !== a.aspect)
          : [...also, a.aspect];
        patchClip({ reframe: { ...(S.clip.reframe || {}), also: next } });
      };
    }
    alsoBox.appendChild(b);
  });
  $('#alsoNote').hidden = false;

  const out = info.output || [];
  $('#frameNote').textContent = (out.length ? `exports at ${out[0]}×${out[1]}` : '')
    + (info.animated ? ' · the frame pans' : '');
  $('#nudgeWrap').hidden = !info.nudgeable;
  renderKeyframes();

  $('#capOn').checked = !!cap.enabled;
  $('#capWrap').hidden = !cap.enabled;
  const pbox = $('#capPresets');
  pbox.innerHTML = '';
  presets.forEach(p => {
    const b = document.createElement('button');
    b.textContent = p.label;
    b.className = (cap.preset || 'clean') === p.name ? 'on' : '';
    b.onclick = () => patchClip({ captions: { ...cap, preset: p.name } });
    pbox.appendChild(b);
  });
  const active = presets.find(p => p.name === (cap.preset || 'clean'));
  $('#capNote').textContent = active ? active.note : '';

  const posBox = $('#capPos');
  posBox.innerHTML = '';
  ((S.state && S.state.caption_positions) || []).forEach(pos => {
    const b = document.createElement('button');
    b.textContent = pos.label;
    b.className = (cap.position || 'bottom') === pos.name ? 'on' : '';
    b.onclick = () => patchClip({ captions: { ...cap, position: pos.name } });
    posBox.appendChild(b);
  });
  $('#capSize').value = Math.round((cap.size || 1) * 100);
  $('#capSizeOut').value = `${Math.round((cap.size || 1) * 100)}%`;
  $('#capUpper').checked = !!cap.uppercase;

  drawCropBox();
}

/* A keyframe is a time plus where the frame should sit at that moment. One of
 * them parks the crop there for the whole clip; two or more and it travels
 * between them while the clip plays, which is the point of having them.
 *
 * The times are positions in the ORIGINAL recording, because that is what you
 * scrubbed to. The server maps them onto the rendered timeline before they
 * reach ffmpeg, since the cuts in between shift everything after them earlier.
 */

function cropKeys() {
  return ((S.clip && S.clip.reframe && S.clip.reframe.keys) || []).slice();
}

function offsetAt(t) {
  const k = cropKeys();
  const rf = (S.clip && S.clip.reframe) || {};
  if (!k.length) return rf.offset || 0;
  if (k.length === 1 || t <= k[0].t) return k[0].offset;
  if (t >= k[k.length - 1].t) return k[k.length - 1].offset;
  for (let i = 0; i < k.length - 1; i++) {
    if (t < k[i + 1].t) {
      const a = k[i], b = k[i + 1];
      return a.offset + (b.offset - a.offset) * (t - a.t) / Math.max(0.04, b.t - a.t);
    }
  }
  return k[k.length - 1].offset;
}

function nearestKey(t) {
  const k = cropKeys();
  if (!k.length) return null;
  let best = 0;
  for (let i = 1; i < k.length; i++) {
    if (Math.abs(k[i].t - t) < Math.abs(k[best].t - t)) best = i;
  }
  return best;
}

function pushKeys(list) {
  patchClip({
    reframe: {
      ...((S.clip && S.clip.reframe) || {}),
      keys: list.slice().sort((a, b) => a.t - b.t),
    },
  });
}

function offsetWord(v) {
  const info = (S.project && S.project.reframe) || {};
  const n = Math.round(v * 100);
  if (n === 0) return 'centre';
  const dir = info.axis === 'y' ? (n < 0 ? 'up' : 'down') : (n < 0 ? 'left' : 'right');
  return `${Math.abs(n)}% ${dir}`;
}

function setNudgeLabel(v) {
  $('#nudgeOut').value = offsetWord(v);
}

function renderKeyframes() {
  const k = cropKeys();
  const rf = (S.clip && S.clip.reframe) || {};

  if (k.length && (S.kfSel == null || S.kfSel >= k.length)) {
    S.kfSel = nearestKey($('#video').currentTime || 0);
  }
  if (!k.length) S.kfSel = null;

  const value = k.length ? k[S.kfSel].offset : (rf.offset || 0);
  $('#nudge').value = Math.round(value * 100);
  setNudgeLabel(value);
  $('#nudgeWhat').textContent = k.length
    ? `Frame at keyframe ${S.kfSel + 1} of ${k.length}`
    : 'Nudge the crop';

  $('#kfClear').hidden = !k.length;
  $('#kfNote').textContent = !k.length
    ? 'Set the frame once and it stays put for the whole clip. Add keyframes if '
      + 'you want it to move — or press K while the video plays.'
    : k.length === 1
      ? 'One keyframe holds the frame exactly where you put it. Add another '
        + 'further along and it will travel between the two.'
      : `${k.length} keyframes — the frame pans between them as the clip `
        + 'plays. The slider moves whichever one is highlighted.';

  const host = $('#kfChips');
  host.innerHTML = '';
  k.forEach((key, i) => {
    const el = document.createElement('span');
    el.className = 'kfchip' + (i === S.kfSel ? ' on' : '');
    el.innerHTML = '<span class="t"></span>'
      + '<button class="x" title="Remove this keyframe">×</button>';
    $('.t', el).textContent = `${fmtx(key.t)} · ${offsetWord(key.offset)}`;
    el.onclick = ev => {
      if (ev.target.closest('.x')) return;
      S.kfSel = i;
      $('#video').currentTime = key.t;
      renderKeyframes();
      drawCropBox(key.offset);
      drawCutMarkers();
    };
    $('.x', el).onclick = () => {
      S.kfSel = null;
      pushKeys(k.filter((_, j) => j !== i));
    };
    host.appendChild(el);
  });
}

function drawCropBox(offsetOverride) {
  const box = $('#cropBox');
  const info = (S.project && S.project.reframe) || {};
  const pr = (S.project && S.project.probe) || {};
  if (!info.crop || !pr.width || !pr.height) {
    box.hidden = true;
    resetOverlayLayer();
    return;
  }

  const cw = info.crop[0], ch = info.crop[1];
  let cx = info.crop[2], cy = info.crop[3];
  const off = offsetOverride === undefined
    ? offsetAt($('#video').currentTime || 0)
    : offsetOverride;
  // Recomputed here rather than asked of the server: a pan needs a fresh
  // rectangle on every video frame, and that is not a round trip.
  const sx = (info.slack || [0, 0])[0];
  const sy = (info.slack || [0, 0])[1];
  if (sx > 0) cx = Math.round(sx / 2 * (1 + off));
  else if (sy > 0) cy = Math.round(sy / 2 * (1 + off));

  box.hidden = false;
  const rect = {
    left: `${(cx / pr.width) * 100}%`,
    top: `${(cy / pr.height) * 100}%`,
    width: `${(cw / pr.width) * 100}%`,
    height: `${(ch / pr.height) * 100}%`,
  };
  Object.assign(box.style, rect);
  // Overlays are laid out against the FINISHED frame, so when a crop is on
  // they belong inside the crop rectangle, not stretched over the whole
  // source picture. Without this a 4:5 card is shown squashed into 16:9 and
  // you approve a layout that is not the one that renders.
  Object.assign($('#overlayLayer').style, rect);
}

function resetOverlayLayer() {
  Object.assign($('#overlayLayer').style,
    { left: '0%', top: '0%', width: '100%', height: '100%' });
}

let nudgeTimer = 0;
$('#nudge').oninput = e => {
  const v = Number(e.target.value) / 100;
  setNudgeLabel(v);
  drawCropBox(v);
  clearTimeout(nudgeTimer);
  nudgeTimer = setTimeout(() => {
    const k = cropKeys();
    if (k.length && S.kfSel != null) {
      k[S.kfSel] = { ...k[S.kfSel], offset: v };
      pushKeys(k);
    } else {
      patchClip({ reframe: { ...(S.clip.reframe || {}), offset: v } });
    }
  }, 280);
};

$('#kfAdd').onclick = () => {
  const t = Math.round(($('#video').currentTime || 0) * 1000) / 1000;
  const k = cropKeys().filter(x => Math.abs(x.t - t) >= 0.04);
  k.push({ t, offset: offsetAt(t) });
  k.sort((a, b) => a.t - b.t);
  S.kfSel = k.findIndex(x => x.t === t);
  pushKeys(k);
  toast(k.length === 1
    ? 'Keyframe set. Move the playhead, nudge the frame, add another to pan.'
    : `Keyframe ${S.kfSel + 1} of ${k.length} — nudge the frame to aim it.`);
};

$('#kfClear').onclick = () => { S.kfSel = null; pushKeys([]); };

$('#capOn').onchange = e =>
  patchClip({ captions: { ...(S.clip.captions || {}), enabled: e.target.checked } });
$('#capUpper').onchange = e =>
  patchClip({ captions: { ...(S.clip.captions || {}), uppercase: e.target.checked } });

let capSizeTimer = 0;
$('#capSize').oninput = e => {
  const v = Number(e.target.value);
  $('#capSizeOut').value = `${v}%`;
  clearTimeout(capSizeTimer);
  capSizeTimer = setTimeout(() => patchClip({
    captions: { ...(S.clip.captions || {}), size: v / 100 },
  }), 280);
};

/* ─────────────────────────────────────────────────────── overlays ─── */

/* Labels only — the server decides what a field means and clamps it. This is
 * the one place the two sides duplicate anything, and it is deliberately the
 * harmless half: get a label wrong here and a caption reads oddly; get the
 * layout wrong and the preview lies about the render. Which is why the
 * preview is a picture drawn by the renderer, not CSS written twice.
 */
const OV_FIELDS = {
  card: [
    ['headline', 'The question', 'area'],
    ['index', 'Number', 'num'],
    ['total', 'Out of', 'num'],
    ['brand', 'Show name', 'text'],
    ['tagline', 'Tagline', 'text'],
    ['kicker', 'Kicker, if not the number', 'text'],
  ],
  tag: [['badge', 'Badge', 'text'], ['text', 'The line', 'text']],
  note: [['text', 'The line', 'text']],
  lower_third: [['title', 'Title', 'text'], ['subtitle', 'Underneath', 'text']],
  bullets: [['heading', 'Heading', 'text'], ['items', 'Points', 'items']],
};

const OV_SUMMARY = {
  card: f => f.headline,
  tag: f => `${f.badge ? f.badge + ' · ' : ''}${f.text || ''}`,
  note: f => f.text,
  lower_third: f => `${f.title || ''}${f.subtitle ? ' · ' + f.subtitle : ''}`,
  bullets: f => `${f.heading || ''} (${(f.items || []).length} points)`,
};

function ovKindLabel(kind) {
  const k = ((S.state && S.state.overlay_kinds) || []).find(x => x.kind === kind);
  return k ? k.label : kind;
}

function ovHash(o) {
  // Cheap content hash so a changed overlay gets a fresh preview URL instead
  // of the browser handing back the picture of what it used to say.
  const s = JSON.stringify([o.kind, o.zone, o.fields]);
  let h = 5381;
  for (let i = 0; i < s.length; i++) h = ((h * 33) ^ s.charCodeAt(i)) >>> 0;
  return h.toString(36);
}

function ovPreviewUrl(o, shown) {
  return `/api/project/${S.project.project.id}/overlay/${o.id}.png`
    + `?w=640&shown=${shown === undefined ? 99 : shown}&v=${ovHash(o)}`;
}

async function pushOverlays(list) {
  try {
    applyPayload(await api(`/api/project/${S.project.project.id}/overlays`, {
      method: 'POST',
      body: { overlays: list, clip: S.clip.id },
    }));
  } catch (e) { toast(e.message, true); }
}

function captionSide() {
  const cap = (S.clip && S.clip.captions) || {};
  if (!cap.enabled) return '';
  return cap.position === 'top' ? 'top' : 'bottom';
}

function renderOverlays() {
  const list = S.overlays || [];
  $('#ovNote').textContent = list.length
    ? `${list.length} on screen across the recording`
    : 'Nothing on screen yet.';

  // Captions and a corner overlay cannot share an edge. Say so and offer the
  // fix rather than quietly moving one of them.
  const side = captionSide();
  const clash = side
    ? list.filter(o => o.kind !== 'card' && o.zone.startsWith(side))
    : [];
  const warn = $('#ovWarn');
  warn.innerHTML = '';
  warn.hidden = !clash.length;
  if (clash.length) {
    const other = side === 'bottom' ? 'top' : 'bottom';
    warn.append(`${clash.length} overlay${clash.length === 1 ? '' : 's'} `
      + `sit${clash.length === 1 ? 's' : ''} where the captions do `
      + `(${side} of the frame). They will cover each other.`);
    const b = document.createElement('button');
    b.className = 'small';
    b.textContent = `Move the captions to the ${other}`;
    b.onclick = () => patchClip({
      captions: { ...(S.clip.captions || {}), position: other },
    });
    warn.appendChild(b);
  }

  const host = $('#ovList');
  host.innerHTML = '';
  list.forEach(o => {
    const row = document.createElement('div');
    row.className = 'ovrow' + (S.ovOpen === o.id ? ' on' : '')
      + (o.kind === 'card' ? ' card-kind' : '');
    row.innerHTML = `
      <div class="ovhead">
        <span class="ovkind"></span>
        <span class="ovtime"></span>
        <span class="ovtext"></span>
        <button class="x small ghost" title="Remove this overlay">Remove</button>
      </div>`;
    $('.ovkind', row).textContent = ovKindLabel(o.kind);
    // How long it actually survives once the cuts are applied. An overlay
    // pinned to a stretch that gets removed quietly disappears from the
    // render, and finding that out by watching the export is no way to work.
    const live = virtualTime(o.end) - virtualTime(o.start);
    $('.ovtime', row).textContent = live < 0.2
      ? `${fmtx(o.start)}–${fmtx(o.end)} · cut away`
      : `${fmtx(o.start)}–${fmtx(o.end)}`;
    if (live < 0.2) {
      $('.ovtime', row).style.color = 'var(--warn)';
      $('.ovtime', row).title =
        'Everything this covers was cut, so it will not appear. '
        + 'Move it, or keep that stretch.';
    }
    $('.ovtext', row).textContent = (OV_SUMMARY[o.kind] || (() => ''))(o.fields || '') || '—';
    $('.ovhead', row).onclick = ev => {
      if (ev.target.closest('button')) return;
      S.ovOpen = S.ovOpen === o.id ? '' : o.id;
      seekTo(o.start + 0.05);
      renderOverlays();
    };
    $('.x', row).onclick = () => {
      S.ovOpen = '';
      pushOverlays(S.overlays.filter(x => x.id !== o.id));
    };
    if (S.ovOpen === o.id) row.appendChild(ovEditor(o));
    host.appendChild(row);
  });

  drawOverlayLayer();
}

function ovEditor(o) {
  const body = document.createElement('div');
  body.className = 'ovbody';

  const commit = () => pushOverlays(
    S.overlays.map(x => (x.id === o.id ? { ...o, auto: false } : x)));
  let timer = 0;
  const later = () => { clearTimeout(timer); timer = setTimeout(commit, 450); };

  (OV_FIELDS[o.kind] || []).forEach(([key, label, type]) => {
    const wrap = document.createElement('div');
    wrap.className = 'field';
    const lab = document.createElement('label');
    lab.textContent = label;
    wrap.appendChild(lab);

    if (type === 'items') {
      const box = document.createElement('div');
      box.className = 'ovitems';
      const items = o.fields.items || (o.fields.items = []);
      items.forEach((it, i) => {
        const line = document.createElement('div');
        line.className = 'ovitem';
        line.innerHTML = '<input type="text"><input type="number" step="0.5" min="0">'
          + '<button class="small ghost">Remove</button>';
        const [text, at, del] = [$('input[type=text]', line),
                                 $('input[type=number]', line),
                                 $('button', line)];
        text.value = it.text || '';
        at.value = it.at || 0;
        at.title = 'Seconds after the overlay starts';
        text.oninput = () => { it.text = text.value; later(); };
        at.oninput = () => { it.at = Number(at.value) || 0; later(); };
        del.onclick = () => { items.splice(i, 1); commit(); };
        box.appendChild(line);
      });
      const add = document.createElement('button');
      add.className = 'small';
      add.textContent = 'Add a point';
      add.onclick = () => {
        items.push({ text: '', at: items.length * 2 });
        commit();
      };
      box.appendChild(add);
      wrap.appendChild(box);
    } else {
      const input = document.createElement(type === 'area' ? 'textarea' : 'input');
      if (type === 'num') input.type = 'number';
      else if (type !== 'area') input.type = 'text';
      if (type === 'area') input.rows = 2;
      input.value = o.fields[key] ?? '';
      input.oninput = () => {
        o.fields[key] = type === 'num' ? Number(input.value) || 0 : input.value;
        drawOverlayLayer(o);
        later();
      };
      wrap.appendChild(input);
    }
    body.appendChild(wrap);
  });

  // ---- when and where ----
  const when = document.createElement('div');
  when.className = 'field';
  when.innerHTML = '<label>On screen</label><div class="row"></div>';
  const row = $('.row', when);
  const start = document.createElement('input');
  const end = document.createElement('input');
  [start, end].forEach(i => { i.type = 'number'; i.step = '0.1'; i.min = '0'; });
  start.value = o.start.toFixed(1);
  end.value = o.end.toFixed(1);
  start.oninput = () => { o.start = Number(start.value) || 0; later(); };
  end.oninput = () => { o.end = Number(end.value) || 0; later(); };
  const useSel = document.createElement('button');
  useSel.className = 'small';
  useSel.textContent = 'Use the selection';
  useSel.onclick = () => {
    const r = selRange();
    if (!r) return toast('Drag across the timeline first.', true);
    o.start = r[0]; o.end = r[1];
    commit();
  };
  row.append(start, end, useSel);
  body.appendChild(when);

  if (o.kind !== 'card') {
    const z = document.createElement('div');
    z.className = 'field';
    z.innerHTML = '<label>Corner</label><div class="segmented small"></div>';
    const seg = $('.segmented', z);
    ((S.state && S.state.overlay_zones) || []).forEach(zone => {
      const b = document.createElement('button');
      b.textContent = zone.label;
      b.className = o.zone === zone.zone ? 'on' : '';
      b.onclick = () => { o.zone = zone.zone; commit(); };
      seg.appendChild(b);
    });
    body.appendChild(z);
  }

  return body;
}

/* The preview is the renderer's own picture, fetched as a full transparent
 * frame and stretched over the video. Nothing about the layout is repeated in
 * CSS, so what is on screen here is what comes out of ffmpeg. */
let ovLayerKey = '';

function activeOverlays(t) {
  const out = [];
  (S.overlays || []).forEach(o => {
    if (t < o.start || t > o.end) return;
    let shown = 99;
    if (o.kind === 'bullets') {
      const items = o.fields.items || [];
      shown = items.filter(it => t >= o.start + (Number(it.at) || 0)).length;
    }
    out.push({ o, shown });
  });
  // A full-frame card hides everything underneath it, here as in the render.
  const card = out.find(x => x.o.kind === 'card');
  return card ? [card] : out;
}

function drawOverlayLayer(force) {
  const layer = $('#overlayLayer');
  if (!layer || !S.project) return;
  const t = $('#video').currentTime || 0;
  const active = force
    ? [{ o: force, shown: 99 }]
    : (S.ovOpen ? activeOverlaysForEditing(t) : activeOverlays(t));

  const key = active.map(a => `${a.o.id}:${a.shown}:${ovHash(a.o)}`).join('|');
  if (key === ovLayerKey && !force) return;
  ovLayerKey = key;

  layer.innerHTML = '';
  active.forEach(a => {
    const img = document.createElement('img');
    img.src = ovPreviewUrl(a.o, a.shown);
    img.alt = '';
    layer.appendChild(img);
  });
}

function activeOverlaysForEditing(t) {
  // While an overlay's editor is open, show it whatever the playhead is doing
  // — you are looking at the words, not scrubbing.
  const open = (S.overlays || []).find(o => o.id === S.ovOpen);
  if (!open) return activeOverlays(t);
  const rest = activeOverlays(t).filter(a => a.o.id !== open.id
                                        && open.kind !== 'card'
                                        && a.o.kind !== 'card');
  return [...rest, { o: open, shown: 99 }];
}

/* ── adding and finding ── */

$('#ovAdd').onclick = () => {
  const box = $('#ovKinds');
  box.hidden = !box.hidden;
  if (box.hidden) return;
  box.innerHTML = '';
  ((S.state && S.state.overlay_kinds) || []).forEach(k => {
    const b = document.createElement('button');
    b.className = 'small';
    b.textContent = k.label;
    b.title = k.note;
    b.onclick = () => { box.hidden = true; addOverlay(k.kind); };
    box.appendChild(b);
  });
};

function addOverlay(kind) {
  const sel = selRange();
  const v = $('#video');
  const now = v.currentTime || 0;
  const start = sel ? sel[0] : now;
  const end = sel ? sel[1] : Math.min(P.clipEnd, now + (kind === 'card' ? 2.6 : 8));
  const cards = (S.overlays || []).filter(o => o.kind === 'card').length;
  const brand = (S.state && S.state.brand) || {};
  const fields = {
    card: { headline: '', index: cards + 1, total: cards + 1,
            brand: brand.name || '', tagline: brand.tagline || '' },
    tag: { badge: `Q${cards || 1}`, text: '' },
    note: { text: '' },
    lower_third: { title: brand.name || '', subtitle: brand.tagline || '' },
    bullets: { heading: '', items: [] },
  }[kind] || {};
  const id = Math.random().toString(36).slice(2, 10);
  S.ovOpen = id;
  pushOverlays([...(S.overlays || []),
                { id, kind, start, end, zone: 'bottom-left', fields }]);
}

$('#ovFind').onclick = async () => {
  if (!S.project) return;
  try {
    await api(`/api/project/${S.project.project.id}/overlays/suggest`,
      { method: 'POST', body: { use_ai: true } });
  } catch (e) { toast(e.message, true); }
};

/* ─────────────────────────────────────────────────────────────── music ─── */

function outDuration() {
  return ((S.plan && S.plan.stats && S.plan.stats.output_duration) || 0) || 1;
}

function renderMusic() {
  const m = (S.project && S.project.music) || {};
  const lib = (S.state && S.state.music_library) || [];
  const strengths = (S.state && S.state.duck_strengths) || [];
  const dur = outDuration();

  const pick = $('#musicPick');
  pick.innerHTML = '';
  const none = document.createElement('option');
  none.value = ''; none.textContent = 'No music';
  pick.appendChild(none);
  const known = new Set(lib.map(t => t.path));
  if (m.path && !known.has(m.path)) lib.push({ name: m.name || m.path, path: m.path });
  lib.forEach(t => {
    const o = document.createElement('option');
    o.value = t.path; o.textContent = t.name;
    if (t.path === m.path) o.selected = true;
    pick.appendChild(o);
  });

  $('#musicNote').textContent = m.missing
    ? `Missing: ${m.name}` : (m.active ? m.name : 'None');
  $('#musicNote').className = m.missing ? 'small' : 'muted small';
  if (m.missing) $('#musicNote').style.color = 'var(--danger)';
  else $('#musicNote').style.color = '';
  $('#musicWrap').hidden = !m.path;
  if (!m.path) return;

  $('#musVol').value = Math.round(m.volume_db ?? -20);
  $('#musVolOut').value = `${Math.round(m.volume_db ?? -20)} dB`;

  const duckBox = $('#musDuck');
  duckBox.innerHTML = '';
  strengths.forEach(s => {
    const b = document.createElement('button');
    b.textContent = s.name === 'none' ? 'Off' : s.name[0].toUpperCase() + s.name.slice(1);
    b.className = (m.duck || 'medium') === s.name ? 'on' : '';
    b.onclick = () => patchClip({ music: { duck: s.name } });
    duckBox.appendChild(b);
  });
  const active = strengths.find(s => s.name === (m.duck || 'medium'));
  $('#musDuckNote').textContent = active ? active.label : '';

  $('#musFi').value = Math.round((m.fade_in ?? 1.5) * 10);
  $('#musFo').value = Math.round((m.fade_out ?? 2.0) * 10);
  $('#musFiOut').value = `${(m.fade_in ?? 1.5).toFixed(1)}s`;
  $('#musFoOut').value = `${(m.fade_out ?? 2.0).toFixed(1)}s`;

  drawMusicLane();

  $('#musTrackIn').value = Math.round(m.track_in ?? 0);
  $('#musTrackInOut').value = `${(m.track_in ?? 0).toFixed(1)}s`;

  $$('#musFit button').forEach(b =>
    b.classList.toggle('on', b.dataset.fit === (m.fit || 'loop')));
}

function musicLaneHead() {
  const lane = $('#musLane');
  if (!lane || $('#musicWrap').hidden) return;
  const dur = outDuration();
  const out = Math.max(0, Math.min(dur, virtualTime($('#video').currentTime || 0)));
  $('#musHead').style.left = `${(out / dur) * 100}%`;
}

$('#musicPick').onchange = e => patchClip({ music: { path: e.target.value } });

$('#musicFile').onchange = async e => {
  const file = e.target.files && e.target.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append('file', file);
  toast(`Adding ${file.name}…`);
  try {
    const r = await api('/api/music/upload', { method: 'POST', body: fd });
    if (S.state) S.state.music_library = r.library;
    await patchClip({ music: { path: r.path } });
    toast(`${r.name} added.`);
  } catch (err) { toast(err.message, true); }
  e.target.value = '';
};

$('#musicPathGo').onclick = async () => {
  const raw = $('#musicPath').value.trim();
  if (!raw) return toast('Enter a path to an audio file.', true);
  try {
    const r = await api('/api/music/path', { method: 'POST', body: { path: raw } });
    await patchClip({ music: { path: r.path } });
    $('#musicPath').value = '';
    toast(`Using ${r.name}.`);
  } catch (e) { toast(e.message, true); }
};

$('#musClear').onclick = () => patchClip({ music: { path: '' } });

$$('#musFit button').forEach(b => {
  b.onclick = () => patchClip({ music: { fit: b.dataset.fit } });
});

function musicSlider(id, out, format, build) {
  let timer = 0;
  $(`#${id}`).oninput = e => {
    const v = Number(e.target.value);
    if (out) $(out).value = format(v);
    // Apply it to the live preview immediately. Waiting for the round trip
    // means you hear the change a third of a second after you stop dragging,
    // which is far too late to judge a level by ear.
    if (S.project && S.project.music) Object.assign(S.project.music, build(v));
    clearTimeout(timer);
    timer = setTimeout(() => patchClip({ music: build(v) }), 300);
  };
}

musicSlider('musVol', '#musVolOut', v => `${v} dB`, v => ({ volume_db: v }));
musicSlider('musFi', '#musFiOut', v => `${(v / 10).toFixed(1)}s`, v => ({ fade_in: v / 10 }));
musicSlider('musFo', '#musFoOut', v => `${(v / 10).toFixed(1)}s`, v => ({ fade_out: v / 10 }));
musicSlider('musTrackIn', '#musTrackInOut', v => `${v.toFixed(1)}s`, v => ({ track_in: v }));

/* ─────────────────────────────────── the music lane ─── */

/* Two stacked range sliders are not a thing anyone can aim a piece of music
 * with. This is the block itself: drag the middle to slide it, drag an end to
 * trim it. The numbers stay on the label, so it is still exact.
 *
 * The lane runs on the FINISHED clip's clock, not the recording's. Those are
 * different timelines — the cuts sit between them — which is why this is not
 * drawn underneath the main timeline where it would look like the same axis.
 */

const LANE = { mode: '', x0: 0, start: 0, end: 0, dur: 1 };

function musicWindow() {
  const m = (S.project && S.project.music) || {};
  const dur = outDuration();
  const w = m.window || [0, dur];
  return [Math.max(0, w[0]), Math.min(dur, w[1] > w[0] ? w[1] : dur), dur];
}

function drawMusicLane(startOverride, endOverride) {
  const lane = $('#musLane');
  if (!lane) return;
  const [ws, we, dur] = musicWindow();
  const start = startOverride === undefined ? ws : startOverride;
  const end = endOverride === undefined ? we : endOverride;
  const block = $('#musBlock');
  block.style.left = `${(start / dur) * 100}%`;
  block.style.width = `${Math.max(1.5, ((end - start) / dur) * 100)}%`;
  $('#musBlockName').textContent = ((S.project && S.project.music) || {}).name || 'Music';
  $('#musWinOut').value = `${fmtx(start)} to ${fmtx(end)}`;
  $('#musLaneEnd').textContent = fmt(dur);
}

function laneTime(ev) {
  const r = $('#musLane').getBoundingClientRect();
  const frac = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
  return frac * outDuration();
}

$('#musLane').addEventListener('pointerdown', ev => {
  const grab = ev.target.closest('[data-grab]');
  const inBlock = ev.target.closest('#musBlock');
  if (!inBlock) return;
  const [ws, we, dur] = musicWindow();
  LANE.mode = grab ? grab.dataset.grab : 'move';
  LANE.x0 = ev.clientX;
  LANE.start = ws;
  LANE.end = we;
  LANE.dur = dur;
  try { $('#musLane').setPointerCapture(ev.pointerId); } catch { /* older */ }
  ev.preventDefault();
});

$('#musLane').addEventListener('pointermove', ev => {
  if (!LANE.mode) return;
  const r = $('#musLane').getBoundingClientRect();
  const delta = ((ev.clientX - LANE.x0) / r.width) * LANE.dur;
  let s = LANE.start, e = LANE.end;
  const min = 0.5;                                  // nothing shorter is music
  if (LANE.mode === 'move') {
    const span = e - s;
    s = Math.max(0, Math.min(LANE.dur - span, s + delta));
    e = s + span;
  } else if (LANE.mode === 'l') {
    s = Math.max(0, Math.min(e - min, s + delta));
  } else {
    e = Math.min(LANE.dur, Math.max(s + min, e + delta));
  }
  drawMusicLane(s, e);
  LANE.live = [s, e];
});

function endLaneDrag(ev) {
  if (!LANE.mode) return;
  const mode = LANE.mode;
  LANE.mode = '';
  try { $('#musLane').releasePointerCapture(ev.pointerId); } catch { /* ignore */ }
  if (!LANE.live) return;
  const [s, e] = LANE.live;
  LANE.live = null;
  if (Math.abs(s - LANE.start) < 0.02 && Math.abs(e - LANE.end) < 0.02) return;
  // end_at of 0 means "run to the end of the clip", so a block dragged to the
  // end keeps following the end if the edit later gets longer.
  patchClip({ music: { start_at: s, end_at: e >= LANE.dur - 0.05 ? 0 : e } });
  void mode;
}

$('#musLane').addEventListener('pointerup', endLaneDrag);
$('#musLane').addEventListener('pointercancel', endLaneDrag);

/* ──────────────────────────── hearing it before rendering ─── */

/* The renderer mixes the music with ffmpeg, which the browser cannot do. So
 * the preview plays the track in a second audio element and applies the same
 * decisions by hand: the volume you set, the fades, and a duck that follows
 * your actual words.
 *
 * The duck depth copies music.DUCK_STRENGTHS[...]["preview_db"], which is not
 * calculated — it is measured by rendering the real compressor, and
 * selftest.py re-measures it so the two cannot drift apart. What this cannot
 * copy is the compressor's exact shape, so the preview gets you to the right
 * settings rather than being sample-identical to the export.
 */

const MUS = { el: null, url: '', gain: 1, last: 0, failed: false, timer: 0 };

/* Driven by a timer, not by requestAnimationFrame.
 *
 * rAF stops when the page is not visible, but the audio carries on — so an
 * rAF-driven mix would freeze the ducking at whatever level it happened to be
 * at the moment you switched tabs, and keep playing like that. Chrome does not
 * throttle timers in a tab that is producing sound, which is exactly the case
 * that matters here. Same reasoning as the seam scheduler above.
 */
function startMusicClock() {
  if (MUS.timer) return;
  MUS.timer = setInterval(() => stepMusic($('#video').currentTime || 0), 40);
}

function musicPayload() {
  return (S.project && S.project.music) || {};
}

function setupMusic() {
  const m = musicPayload();
  if (!MUS.el) {
    MUS.el = new Audio();
    MUS.el.preload = 'auto';
    MUS.el.addEventListener('error', () => {
      if (!MUS.url) return;
      MUS.failed = true;
      alertShow({
        id: 'music-preview',
        kind: 'warn',
        title: 'The music could not be played here',
        text: 'The browser cannot decode this file, so the preview is silent. '
            + 'It will still be mixed into the render, where ffmpeg decodes it.',
      });
    });
  }
  const want = m.active ? `/api/project/${S.project.project.id}`
    + `/clip/${S.clip.id}/music?v=${encodeURIComponent(m.path || '')}` : '';
  if (want !== MUS.url) {
    MUS.url = want;
    MUS.failed = false;
    alertClear('music-preview');
    MUS.el.pause();
    MUS.gain = 1;
    if (want) MUS.el.src = want;
    else MUS.el.removeAttribute('src');
  }
  if (!want) MUS.el.pause();
  $('#musHear').checked = musicPreviewOn();
}

const MUSIC_HEAR_KEY = 'softcut.hearMusic';

function musicPreviewOn() {
  try { return localStorage.getItem(MUSIC_HEAR_KEY) !== '0'; } catch { return true; }
}

$('#musHear').onchange = e => {
  try { localStorage.setItem(MUSIC_HEAR_KEY, e.target.checked ? '1' : '0'); }
  catch { /* private mode */ }
  if (!e.target.checked && MUS.el) MUS.el.pause();
};

function speakingAt(t) {
  const words = (S.project && S.project.words) || [];
  if (!words.length) return false;
  let lo = 0, hi = words.length - 1, found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (words[mid].start > t) hi = mid - 1;
    else { found = mid; lo = mid + 1; }
  }
  // A quarter of a second of hold, so the music does not flutter up between
  // two words of the same sentence. The real compressor's release does this.
  return found >= 0 && t <= words[found].end + 0.25;
}

function stepMusic(t) {
  const a = MUS.el;
  const m = musicPayload();
  const now = performance.now();
  const dt = Math.min(0.25, Math.max(0.001, (now - MUS.last) / 1000));
  MUS.last = now;

  const silent = !a || MUS.failed || !m.active || P.original
    || !P.playing || !musicPreviewOn();
  if (silent) {
    if (a && !a.paused) a.pause();
    return;
  }

  const dur = outDuration();
  const [ws, we] = musicWindow();
  const out = virtualTime(t);
  if (out < ws || out >= we) { if (!a.paused) a.pause(); return; }

  // Where in the track this moment is. Looping wraps on the track's own
  // length; "let it end" simply runs out and the element stops.
  const into = (m.track_in || 0) + (out - ws);
  let want = into;
  if (m.fit === 'loop' && a.duration && a.duration > (m.track_in || 0) + 0.5) {
    const usable = a.duration - (m.track_in || 0);
    want = (m.track_in || 0) + ((out - ws) % usable);
  }
  if (Number.isFinite(want) && Math.abs(a.currentTime - want) > 0.3) {
    a.currentTime = Math.max(0, want);
  }
  a.playbackRate = $('#video').playbackRate || 1;

  const span = Math.max(0.1, we - ws);
  const fi = Math.min(m.fade_in || 0, span / 2);
  const fo = Math.min(m.fade_out || 0, span / 2);
  let env = 1;
  if (fi > 0.01) env = Math.min(env, Math.max(0, (out - ws) / fi));
  if (fo > 0.01) env = Math.min(env, Math.max(0, (we - out) / fo));

  const duckTo = speakingAt(t) ? Math.pow(10, -(m.duck_db || 0) / 20) : 1;
  const tau = duckTo < MUS.gain ? (m.duck_attack || 0.1) : (m.duck_release || 0.6);
  MUS.gain += (duckTo - MUS.gain) * (1 - Math.exp(-dt / Math.max(0.02, tau)));

  const level = Math.pow(10, (m.volume_db ?? -20) / 20) * env * MUS.gain;
  a.volume = Math.max(0, Math.min(1, level));
  if (a.paused && a.volume > 0.0005) a.play().catch(() => {});
  void dur;
}

function renderStats() {
  const st = (S.plan && S.plan.stats) || {};
  const el = $('#statStrip');
  el.innerHTML = '';
  // "Original" means this clip's span, not the whole recording — comparing
  // a 15-second clip against a 44-minute source reads as nonsense.
  const span = (st.clip_end || 0) - (st.clip_start || 0);
  const whole = Math.abs(span - (st.source_duration || 0)) < 0.5;
  const edges = st.edge_trimmed || 0;
  const items = [
    [fmt(span), whole ? 'recording' : 'this clip', false],
    [fmt(st.output_duration), 'after cuts', true],
    [`${st.removed_percent ?? 0}%`, `removed (${fmt(st.removed_seconds)})`, false],
    [st.cuts ?? 0, edges > 0.4 ? `cuts · ${edges.toFixed(1)}s off the ends` : 'cuts', false],
  ];
  items.forEach(([big, small, hero]) => {
    const d = document.createElement('div');
    d.className = hero ? 'stat hero' : 'stat';
    d.innerHTML = `<b></b><span></span>`;
    $('b', d).textContent = big;
    $('span', d).textContent = small;
    el.appendChild(d);
  });
}

/* ──────────────────────────────────────────────────────────── options ─── */

function syncOptionControls() {
  $$('#aggroTabs button').forEach(b =>
    b.classList.toggle('on', b.dataset.aggro === (S.options.aggressiveness || 'balanced')));
  $$('#toggles input[data-opt]').forEach(inp => {
    const key = inp.dataset.opt;
    if (key in S.options) inp.checked = !!S.options[key];
  });
  const thresh = S.options.pause_threshold_ms ?? 700;
  const floor = S.options.pause_floor_ms ?? 350;
  $('#pauseThresh').value = thresh;
  $('#pauseFloor').value = floor;
  $('#pauseThreshOut').value = `${(thresh / 1000).toFixed(2)}s`;
  $('#pauseFloorOut').value = `${(floor / 1000).toFixed(2)}s`;
  $('#pauseSub').style.display = S.options.trim_dead_air ? 'block' : 'none';
}

// Only these are the user's to set. The rest of AnalyzeOptions is derived from
// the aggressiveness preset — echoing those back would clobber the preset the
// user just picked.
const USER_OPTS = [
  'aggressiveness', 'cut_repeats', 'cut_phrase_repeats', 'cut_stutters',
  'cut_fillers', 'trim_edges', 'trim_dead_air', 'pause_threshold_ms',
  'pause_floor_ms', 'cut_breaths', 'flag_mumbles',
];

async function pushOptions(patch) {
  if (!S.project) return;
  const body = {};
  USER_OPTS.forEach(k => { if (k in S.options) body[k] = S.options[k]; });
  Object.assign(body, patch);
  try {
    const payload = await api(`/api/project/${S.project.project.id}/options`, {
      method: 'POST', body,
    });
    applyPayload(payload);
  } catch (e) { toast(e.message, true); }
}

$('#aggroTabs').onclick = e => {
  const btn = e.target.closest('button[data-aggro]');
  if (btn) pushOptions({ aggressiveness: btn.dataset.aggro });
};

$('#toggles').onchange = e => {
  const inp = e.target.closest('input[data-opt]');
  if (inp) pushOptions({ [inp.dataset.opt]: inp.checked });
};

let sliderTimer = 0;
['pauseThresh', 'pauseFloor'].forEach(id => {
  $(`#${id}`).oninput = e => {
    const v = Number(e.target.value);
    $(`#${id}Out`).value = `${(v / 1000).toFixed(2)}s`;
    clearTimeout(sliderTimer);
    sliderTimer = setTimeout(() => pushOptions(
      id === 'pauseThresh' ? { pause_threshold_ms: v } : { pause_floor_ms: v }
    ), 320);
  };
});

/* ──────────────────────────────────────────────────────── cut cards ─── */

function renderGroups() {
  const host = $('#groups');
  host.innerHTML = '';
  const byKind = {};
  S.proposals.forEach(p => (byKind[p.kind] = byKind[p.kind] || []).push(p));

  let active = 0;
  S.proposals.forEach(p => { if (p.enabled && p.action !== 'flag') active++; });
  $('#cardCount').textContent = `${active} of ${S.proposals.length} applied`;

  KIND_ORDER.forEach(kind => {
    const items = byKind[kind];
    if (!items || !items.length) return;
    const on = items.filter(p => p.enabled).length;
    const open = S.expanded[kind] ?? (kind === 'phrase_repeat');

    const group = document.createElement('div');
    group.className = 'group';
    group.innerHTML = `
      <div class="ghead">
        <b></b><span class="count"></span>
        <span class="bulk">
          <button class="small ghost" data-bulk="cut">Cut all</button>
          <button class="small ghost" data-bulk="keep">Keep all</button>
        </span>
      </div>
      <div class="glist${open ? ' on' : ''}"></div>`;
    $('b', group).textContent = KIND_LABEL[kind] || kind;
    $('.count', group).textContent = `${on}/${items.length}`;

    if (kind === 'mumble') $('.bulk', group).remove();

    $('.ghead', group).onclick = ev => {
      if (ev.target.closest('button')) return;
      S.expanded[kind] = !open;
      $('.glist', group).classList.toggle('on');
    };
    $$('button[data-bulk]', group).forEach(btn => {
      btn.onclick = () => {
        const want = btn.dataset.bulk === 'cut';
        items.forEach(p => { if (p.action !== 'flag') setDecision(p, want, false); });
        renderGroups(); renderTranscript(); scheduleSync();
      };
    });

    const list = $('.glist', group);
    const limit = S.showAll[kind] ? items.length : 40;
    items.slice(0, limit).forEach(p => list.appendChild(cutCard(p)));
    if (items.length > limit) {
      const more = document.createElement('button');
      more.className = 'small ghost';
      more.textContent = `Show all ${items.length}`;
      more.onclick = () => { S.showAll[kind] = true; renderGroups(); };
      list.appendChild(more);
    }
    host.appendChild(group);
  });

  if (!S.proposals.length) {
    host.innerHTML = '<p class="muted small">Nothing flagged — this take is already clean.</p>';
  }
}

function cutCard(p) {
  const el = document.createElement('div');
  el.className = `cut-card${p.enabled ? '' : ' off'}`;
  const isFlag = p.action === 'flag';
  el.innerHTML = `
    <div class="cc-main">
      <div class="cc-text"></div>
      <div class="cc-ctx"></div>
      <div class="cc-meta">
        <span class="badge"></span>
        <span class="badge risk-${p.risk}">${p.risk === 'low' ? 'clean seam' : p.risk + ' risk'}</span>
        <button class="small ghost" data-act="audition">Audition</button>
      </div>
    </div>
    <div class="cc-side">
      <button class="small${p.enabled && !isFlag ? ' primary' : ''}" data-act="toggle"></button>
    </div>`;

  $('.cc-text', el).textContent = p.text;
  $('.cc-ctx', el).textContent = p.context || '';
  $('.badge', el).textContent = `${fmt(p.start)} · ${p.duration.toFixed(2)}s`;

  const btn = $('button[data-act=toggle]', el);
  btn.textContent = isFlag ? 'Review' : (p.enabled ? 'Cutting' : 'Keeping');
  btn.onclick = () => {
    if (isFlag) { audition(p.start, p.start); return; }
    setDecision(p, !p.enabled, true);
  };
  $('button[data-act=audition]', el).onclick = () =>
    (p.action === 'flag' ? audition(p.start, p.start) : audition(p.start, p.end));
  return el;
}

function setDecision(p, enabled, redraw) {
  p.enabled = enabled;
  S.pendingDecisions[p.id] = enabled;
  if (redraw) { renderGroups(); renderTranscript(); scheduleSync(); }
}

function scheduleSync() {
  clearTimeout(S.syncTimer);
  S.syncTimer = setTimeout(syncDecisions, 300);
}

async function syncDecisions() {
  if (!S.project) return;
  const decisions = S.pendingDecisions;
  if (!Object.keys(decisions).length) return;
  S.pendingDecisions = {};
  try {
    const payload = await api(`/api/project/${S.project.project.id}/decisions`, {
      method: 'POST', body: { decisions },
    });
    // Keep the DOM the user is looking at; refresh only derived numbers.
    S.plan = payload.plan;
    S.proposals = payload.proposals;
    renderStats();
    renderTranscript();
    P.kept = S.plan.kept;
    P.total = P.kept.reduce((a, [s, e]) => a + (e - s), 0);
    drawCutMarkers();
  } catch (e) { toast(e.message, true); }
}

/* ────────────────────────────────────────────────────────── transcript ─── */

function enabledRanges() {
  // The server's snapped plan is authoritative; before it arrives we
  // approximate from the proposals so the strike-through feels instant.
  if (S.plan && S.plan.removals && !Object.keys(S.pendingDecisions).length) {
    return S.plan.removals.map(r => [r.start, r.end]);
  }
  return S.proposals
    .filter(p => p.enabled && p.action !== 'flag')
    .map(p => [p.start, p.end]);
}

let wordSpans = [];

function renderTranscript() {
  const host = $('#transcript');
  const words = (S.project && S.project.words) || [];
  const ranges = enabledRanges();
  const flagged = new Set(
    S.proposals.filter(p => p.kind === 'mumble').map(p => Math.round(p.start * 1000))
  );

  let ri = 0;
  wordSpans = [];
  const frag = document.createDocumentFragment();
  words.forEach((w, wi) => {
    const mid = (w.start + w.end) / 2;
    while (ri < ranges.length && ranges[ri][1] < mid) ri++;
    const cut = ri < ranges.length && ranges[ri][0] <= mid && mid <= ranges[ri][1];
    const span = document.createElement('span');
    span.textContent = w.text + ' ';
    span.dataset.t = w.start;
    span.dataset.i = wi;
    if (cut) span.className = 'cut';
    else if (flagged.has(Math.round(w.start * 1000))) span.className = 'flag';
    wordSpans.push(span);
    frag.appendChild(span);
  });
  host.innerHTML = '';
  host.appendChild(frag);
  highlighted = null;
}

$('#transcript').onclick = e => {
  const span = e.target.closest('span[data-t]');
  if (!span) return;
  if (S.fixMode) { editWord(span); return; }
  const t = Number(span.dataset.t);
  const v = $('#video');
  v.currentTime = Math.max(0, t - 0.15);
  v.play().catch(() => {});
  P.playing = true;
};

/* ───────────────────────────────────── correcting the transcript ─── */

$('#fixToggle').onclick = () => {
  S.fixMode = !S.fixMode;
  $('#fixToggle').classList.toggle('primary', S.fixMode);
  $('#fixToggle').textContent = S.fixMode ? 'Done fixing' : 'Fix text';
  $('#fixPanel').hidden = !S.fixMode;
  $('#transcript').classList.toggle('fixing', S.fixMode);
  $('#transcriptHint').textContent = S.fixMode
    ? 'Click a word to correct it.'
    : 'Click any word to jump there.';
};

function editWord(span) {
  if (span.querySelector('input')) return;
  const index = Number(span.dataset.i);
  const original = (S.project.words[index] || {}).text || '';
  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'wordedit';
  input.value = original;
  input.size = Math.max(4, original.length + 2);
  span.textContent = '';
  span.appendChild(input);
  input.focus();
  input.select();

  let settled = false;
  const finish = async (commit) => {
    if (settled) return;
    settled = true;
    const text = input.value.trim();
    if (!commit || text === original) { renderTranscript(); return; }
    try {
      const payload = await api(`/api/project/${S.project.project.id}/words`, {
        method: 'POST',
        body: { edits: [{ index, text }], clip_id: S.clip && S.clip.id },
      });
      applyPayload(payload);
      toast(text ? `Changed to “${text}”.` : 'Word removed from the transcript.');
    } catch (e) { toast(e.message, true); renderTranscript(); }
  };

  input.onkeydown = ev => {
    if (ev.key === 'Enter') { ev.preventDefault(); finish(true); }
    else if (ev.key === 'Escape') { ev.preventDefault(); finish(false); }
    else if (ev.key === 'Tab') { ev.preventDefault(); finish(true); }
  };
  input.onblur = () => finish(true);
  input.oninput = () => { input.size = Math.max(4, input.value.length + 2); };
}

let findTimer = 0;
$('#findWord').oninput = () => {
  clearTimeout(findTimer);
  findTimer = setTimeout(async () => {
    const find = $('#findWord').value.trim();
    if (!find || !S.project) { $('#replaceHint').textContent =
      'Recognition errors repeat: fixing one spelling here fixes every instance of it.'; return; }
    try {
      const r = await api(`/api/project/${S.project.project.id}/words/replace`, {
        method: 'POST', body: { find, replace: '', preview: true },
      });
      $('#replaceHint').textContent = r.matches
        ? `${r.matches} match${r.matches === 1 ? '' : 'es'} in the transcript.`
        : 'No matches — check the spelling as the recogniser heard it.';
    } catch { /* preview only */ }
  }, 260);
};

$('#replaceGo').onclick = async () => {
  const find = $('#findWord').value.trim();
  const replace = $('#replaceWord').value.trim();
  if (!find) return toast('Enter the word to find.', true);
  try {
    const payload = await api(`/api/project/${S.project.project.id}/words/replace`, {
      method: 'POST',
      body: { find, replace, clip_id: S.clip && S.clip.id },
    });
    const n = payload.changed || 0;
    applyPayload(payload);
    $('#findWord').value = '';
    $('#replaceWord').value = '';
    toast(n ? `Replaced ${n} occurrence${n === 1 ? '' : 's'}.` : 'Nothing matched.');
  } catch (e) { toast(e.message, true); }
};

/* ───────────────────────────────────────────── the virtual preview ─── */

const P = {
  kept: [], total: 0, clipStart: 0, clipEnd: 0,
  playing: false, raf: 0, audition: null, original: false,
  range: null,          // playing a range you selected, cuts and all
};

/* The video carries the browser's own controls, so play, pause, scrub, volume,
 * fullscreen and picture-in-picture are the ones you already know, and
 * clicking the picture does what clicking a picture does. That means playback
 * state can arrive from three places - our button, those controls, and the
 * keyboard - so `playing` is read off the element's own events instead of
 * being set by whoever happened to start it. */

const SPEEDS = [0.25, 0.5, 0.75, 1, 1.25, 1.5, 2, 3, 4];
const SPEED_KEY = 'softcut.speed';

function buildSpeedPicker() {
  const sel = $('#speedPick');
  if (sel.dataset.built) return;
  sel.dataset.built = '1';
  SPEEDS.forEach(r => {
    const o = document.createElement('option');
    o.value = String(r);
    o.textContent = `${r}\u00d7`;
    sel.appendChild(o);
  });
  let saved = 1;
  try { saved = Number(localStorage.getItem(SPEED_KEY)) || 1; } catch { saved = 1; }
  if (!SPEEDS.includes(saved)) saved = 1;
  sel.value = String(saved);
  $('#video').playbackRate = saved;
  sel.onchange = () => {
    const r = Number(sel.value) || 1;
    $('#video').playbackRate = r;
    try { localStorage.setItem(SPEED_KEY, String(r)); } catch { /* private mode */ }
  };
}

function syncSpeedPicker() {
  // The browser's own menu changes the same property we do. Rather than argue
  // with it, show whatever the element actually says - adding its value to the
  // list if it picked one we don't offer.
  const sel = $('#speedPick');
  const r = $('#video').playbackRate || 1;
  if (!$(`#speedPick option[value="${r}"]`)) {
    const o = document.createElement('option');
    o.value = String(r);
    o.textContent = `${r}\u00d7`;
    sel.appendChild(o);
  }
  sel.value = String(r);
}

function setupPlayer(payload) {
  const v = $('#video');
  const url = payload.media_url;
  if (v.dataset.url !== url) {
    v.dataset.url = url;
    v.src = url;
  }
  const pr = payload.probe || {};
  if (pr.width && pr.height) v.style.aspectRatio = `${pr.width} / ${pr.height}`;
  P.kept = (payload.plan && payload.plan.kept) || [];
  P.total = P.kept.reduce((a, [s, e]) => a + (e - s), 0);
  P.clipStart = payload.clip.start || 0;
  P.clipEnd = payload.clip.end || (payload.probe && payload.probe.duration) || 0;
  P.audition = null;
  P.range = null;
  clearSeam();
  clearSelection();
  buildSpeedPicker();
  if (!v.dataset.wired) {
    v.dataset.wired = '1';
    v.addEventListener('timeupdate', onTimeUpdate);
    v.addEventListener('seeked', () => {
      if (!P.audition && !P.range) scheduleSeam();
    });
    v.addEventListener('play', () => {
      P.playing = true;
      if (P.original || P.range) v.volume = 1;
      else if (!P.audition) v.volume = 0.3;   // tick() ramps it at the seams
      setPlayLabel();
      scheduleSeam();
    });
    v.addEventListener('pause', () => {
      P.playing = false;
      clearSeam();
      setPlayLabel();
    });
    v.addEventListener('ratechange', () => { syncSpeedPicker(); scheduleSeam(); });
    v.addEventListener('ended', () => {
      P.playing = false;
      P.range = null;
      v.volume = 1;
      setPlayLabel();
    });
  }
  drawCutMarkers();
  updateUI(v.currentTime || 0);
  startMusicClock();
  if (!P.raf) P.raf = requestAnimationFrame(tick);
}

function drawCutMarkers() {
  const span = Math.max(0.001, P.clipEnd - P.clipStart);
  const at = t => ((t - P.clipStart) / span) * 100;
  const wide = (s, e) => Math.max(0.35, ((e - s) / span) * 100);

  const cuts = $('#tlCuts');
  cuts.innerHTML = '';
  ((S.plan && S.plan.removals) || []).forEach(r => {
    const i = document.createElement('i');
    // Solid rather than hatched when it is yours: the hatch means "something
    // Softcut suggested", and your own cuts are not suggestions.
    if (r.kind === 'manual') i.className = 'mine';
    i.style.left = `${at(r.start)}%`;
    i.style.width = `${wide(r.start, r.end)}%`;
    cuts.appendChild(i);
  });

  const keeps = $('#tlKeeps');
  keeps.innerHTML = '';
  ((S.plan && S.plan.protect) || []).forEach(([s, e]) => {
    const i = document.createElement('i');
    i.style.left = `${at(s)}%`;
    i.style.width = `${wide(s, e)}%`;
    keeps.appendChild(i);
  });

  const marks = $('#tlKeys');
  marks.innerHTML = '';
  cropKeys().forEach((k, idx) => {
    if (k.t < P.clipStart - 0.01 || k.t > P.clipEnd + 0.01) return;
    const i = document.createElement('i');
    if (idx === S.kfSel) i.className = 'on';
    i.style.left = `${at(k.t)}%`;
    marks.appendChild(i);
  });
}

function segmentAt(t) {
  for (let i = 0; i < P.kept.length; i++) {
    if (t < P.kept[i][1] - 0.001) return { i, s: P.kept[i][0], e: P.kept[i][1] };
  }
  return null;
}

/* Seam handling is deliberately NOT driven by requestAnimationFrame.
 *
 * rAF stops firing when the tab is hidden or occluded, but the audio keeps
 * playing — so an rAF-driven skip plays straight through every cut the moment
 * you switch tabs, which is exactly when you'd least notice it was wrong.
 *
 * Instead each seam is scheduled as a timer the instant we enter a segment,
 * with `timeupdate` (which media elements keep firing regardless) as a safety
 * net that catches any overshoot. rAF is left to do only cosmetic work.
 */
let seamTimer = 0;

function clearSeam() {
  if (seamTimer) { clearTimeout(seamTimer); seamTimer = 0; }
}

function scheduleSeam() {
  clearSeam();
  const v = $('#video');
  if (P.original || P.audition || P.range || !P.playing || !P.kept.length) return;
  const t = v.currentTime || 0;
  const seg = segmentAt(t);
  if (!seg) { stopPlayback(); return; }
  if (t < seg.s - 0.02) { v.currentTime = seg.s; return; }   // 'seeked' reschedules
  const rate = v.playbackRate || 1;
  const ms = Math.max(0, ((seg.e - t) / rate) * 1000 - 4);
  seamTimer = setTimeout(() => {
    seamTimer = 0;
    const next = P.kept[seg.i + 1];
    if (next) v.currentTime = next[0];
    else stopPlayback();
  }, ms);
}

function stopPlayback() {
  const v = $('#video');
  clearSeam();
  P.range = null;
  if (MUS.el) MUS.el.pause();
  v.pause();
  P.playing = false;
  v.volume = 1;
  setPlayLabel();
}

function stepAudition(t) {
  const a = P.audition;
  if (!a) return false;
  const v = $('#video');
  if (a.phase === 'pre' && t >= a.start - 0.005) {
    v.currentTime = a.end;
    a.phase = 'post';
  } else if (a.phase === 'post' && t >= a.end + 0.8) {
    P.audition = null;
    stopPlayback();
  }
  return true;
}

function onTimeUpdate() {
  const v = $('#video');
  const t = v.currentTime || 0;
  if (stepAudition(t)) return;
  if (P.range) {
    if (t >= P.range.e - 0.01) stopPlayback();
    return;
  }
  if (P.original || !P.playing || !P.kept.length) return;
  const seg = segmentAt(t);
  if (!seg) { stopPlayback(); return; }
  if (t < seg.s - 0.02) { v.currentTime = seg.s; return; }
  if (!seamTimer) scheduleSeam();
}

function tick() {
  // Cosmetic only: progress bar, clock, transcript highlight, seam gain ramp.
  const v = $('#video');
  const t = v.currentTime || 0;

  if (P.range && P.playing && t >= P.range.e - 0.004) {
    stopPlayback();
    return;
  }

  if (!P.original && !P.audition && !P.range && P.playing && P.kept.length) {
    const seg = segmentAt(t);
    if (seg && t >= seg.s) {
      // Approximates the render's crossfade. The real seams are smoother than
      // this; they never sound worse.
      const fade = 0.05;
      const up = Math.min(1, (t - seg.s) / fade);
      const down = Math.min(1, (seg.e - t) / fade);
      v.volume = Math.max(0.3, Math.min(up, down));
    }
  }

  updateUI(t);
  P.raf = requestAnimationFrame(tick);
}

function updateUI(t) {
  const span = Math.max(0.001, P.clipEnd - P.clipStart);
  const frac = Math.max(0, Math.min(1, (t - P.clipStart) / span));
  $('#tlFill').style.width = `${frac * 100}%`;
  $('#tlHead').style.left = `${frac * 100}%`;
  const shown = P.original ? t : virtualTime(t);
  const total = P.original ? (P.clipEnd - P.clipStart) : P.total;
  $('#timeLabel').textContent = `${fmt(shown)} / ${fmt(total)}`;
  // Only when the frame is actually moving: with a static crop the rectangle
  // is already where it belongs and rewriting it sixty times a second is pure
  // waste on the hardware this has to run on.
  if (cropKeys().length > 1) drawCropBox();
  musicLaneHead();
  drawOverlayLayer();
  highlightWord(t);
}

let highlighted = null;
let lastHighlight = 0;

function highlightWord(t) {
  // Throttled and index-based: a querySelectorAll over 2500 spans sixty times
  // a second is exactly the kind of waste that makes a local app feel slow.
  const now = performance.now();
  if (now - lastHighlight < 120) return;
  lastHighlight = now;

  const words = (S.project && S.project.words) || [];
  if (!words.length || !wordSpans.length) return;

  let lo = 0, hi = words.length - 1, found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (words[mid].start > t) hi = mid - 1;
    else { found = mid; lo = mid + 1; }
  }
  const span = found >= 0 && t <= words[found].end + 0.08 ? wordSpans[found] : null;
  if (span === highlighted) return;
  if (highlighted) highlighted.classList.remove('now');
  if (span) span.classList.add('now');
  highlighted = span;
}

function virtualTime(t) {
  let acc = 0;
  for (const [s, e] of P.kept) {
    if (t < s) return acc;
    if (t < e) return acc + (t - s);
    acc += e - s;
  }
  return acc;
}

function setPlayLabel() {
  $('#playBtn').textContent = P.playing
    ? 'Pause'
    : (P.original ? 'Play original' : 'Play result');
}

$('#playBtn').onclick = () => {
  const v = $('#video');
  if (!v.paused) { stopPlayback(); return; }
  P.audition = null;
  P.range = null;
  if (!P.original) {
    const seg = segmentAt(v.currentTime || 0);
    if (!seg) v.currentTime = P.kept.length ? P.kept[0][0] : 0;
    else if (v.currentTime < seg.s) v.currentTime = seg.s;
  }
  // The element's own 'play' event sets the label, the volume and the seam
  // timer, so starting playback from here looks the same as starting it from
  // the browser's play button.
  v.play().catch(e => toast(String(e), true));
};

$('#showOriginal').onchange = e => {
  P.original = e.target.checked;
  $('#video').volume = 1;
  clearSeam();
  if (!P.original) scheduleSeam();
  setPlayLabel();
};

/* ──────────────────────────────────────── picking a range by hand ─── */

/* One bar, two jobs: a click jumps the playhead, a drag selects a stretch.
 * They are told apart by five pixels of travel, which is less to remember
 * than a modifier key and works the same under a finger. */

const SEL = { a: null, b: null, down: false, dragging: false, x0: 0, t0: 0 };

function selRange() {
  if (SEL.a == null || SEL.b == null) return null;
  const s = Math.max(P.clipStart, Math.min(SEL.a, SEL.b));
  const e = Math.min(P.clipEnd, Math.max(SEL.a, SEL.b));
  return e - s > 0.05 ? [s, e] : null;
}

function renderSelection() {
  const r = selRange();
  const band = $('#tlSel');
  const bar = $('#selBar');
  if (!r) {
    band.hidden = true;
    bar.hidden = true;
    return;
  }
  const span = Math.max(0.001, P.clipEnd - P.clipStart);
  band.hidden = false;
  band.style.left = `${((r[0] - P.clipStart) / span) * 100}%`;
  band.style.width = `${Math.max(0.4, ((r[1] - r[0]) / span) * 100)}%`;
  bar.hidden = false;
  $('#selRange').textContent =
    `${fmtx(r[0])} \u2192 ${fmtx(r[1])}  \u00b7  ${(r[1] - r[0]).toFixed(1)}s`;

  // Position the toolkit right next to the selection itself, in viewport
  // coordinates \u2014 not as a child of the (possibly zoomed/scrolled) track,
  // so it is never clipped by the timeline's own scroll area.
  const bandRect = band.getBoundingClientRect();
  const barRect = bar.getBoundingClientRect();
  let top = bandRect.top - barRect.height - 8;
  if (top < 4) top = bandRect.bottom + 8;
  let left = bandRect.left + bandRect.width / 2 - barRect.width / 2;
  left = Math.max(4, Math.min(window.innerWidth - barRect.width - 4, left));
  bar.style.top = `${top}px`;
  bar.style.left = `${left}px`;
}

function clearSelection() {
  SEL.a = SEL.b = null;
  renderSelection();
}

function seekTo(t) {
  if (!P.original) {
    const seg = segmentAt(t);
    if (seg && t < seg.s) t = seg.s;
  }
  $('#video').currentTime = Math.max(0, t);
}

const timelineEl = $('#timeline');

function timeAtEvent(ev) {
  const rect = timelineEl.getBoundingClientRect();
  const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
  return P.clipStart + frac * (P.clipEnd - P.clipStart);
}

timelineEl.addEventListener('pointerdown', ev => {
  SEL.down = true;
  SEL.dragging = false;
  SEL.x0 = ev.clientX;
  SEL.t0 = timeAtEvent(ev);
  try { timelineEl.setPointerCapture(ev.pointerId); } catch { /* older browser */ }
});

timelineEl.addEventListener('pointermove', ev => {
  if (!SEL.down) return;
  if (!SEL.dragging && Math.abs(ev.clientX - SEL.x0) < 5) return;
  SEL.dragging = true;
  SEL.a = SEL.t0;
  SEL.b = timeAtEvent(ev);
  renderSelection();
});

timelineEl.addEventListener('pointerup', ev => {
  if (!SEL.down) return;
  SEL.down = false;
  try { timelineEl.releasePointerCapture(ev.pointerId); } catch { /* ignore */ }
  if (SEL.dragging) {
    SEL.dragging = false;
    renderSelection();
    return;
  }
  seekTo(timeAtEvent(ev));
});

timelineEl.addEventListener('pointercancel', () => {
  SEL.down = false;
  SEL.dragging = false;
});

function playRange(s, e) {
  const v = $('#video');
  clearSeam();
  P.audition = null;
  P.original = false;
  $('#showOriginal').checked = false;
  P.range = { s, e };
  v.volume = 1;
  v.currentTime = s;
  v.play().catch(() => {});
}

$('#selClear').onclick = clearSelection;

$('#selPlay').onclick = () => {
  const r = selRange();
  if (r) playRange(r[0], r[1]);
};

$('#selCut').onclick = () => applyManual('cut');
$('#selKeep').onclick = () => applyManual('keep');

async function applyManual(mode) {
  const r = selRange();
  if (!r) return toast('Drag across the bar to pick a range first.', true);
  if (!S.project || !S.clip) return;
  try {
    const payload = await api(`/api/project/${S.project.project.id}/manual`, {
      method: 'POST',
      body: { start: r[0], end: r[1], mode, clip: S.clip.id },
    });
    clearSelection();
    applyPayload(payload);
    const len = (r[1] - r[0]).toFixed(1);
    toast(mode === 'cut'
      ? `Cut ${len}s at ${fmtx(r[0])}.`
      : `Keeping ${len}s at ${fmtx(r[0])} \u2014 Softcut will not touch it.`);
  } catch (e) { toast(e.message, true); }
}

function renderManual() {
  const list = S.manual || [];
  $('#mineWrap').hidden = !list.length;
  const host = $('#mineList');
  host.innerHTML = '';
  list.forEach(e => {
    const mode = e.mode === 'keep' ? 'keep' : 'cut';
    const el = document.createElement('span');
    el.className = `minechip ${mode}`;
    el.title = mode === 'cut'
      ? 'A cut you made \u2014 click to select it again'
      : 'Left alone on your instruction \u2014 click to select it again';
    el.innerHTML = '<i class="dot2"></i><span class="t"></span>'
      + '<button class="x" title="Undo this edit">\u00d7</button>';
    $('.t', el).textContent = `${fmtx(e.start)}\u2013${fmtx(e.end)}`;
    el.onclick = ev => {
      if (ev.target.closest('.x')) return;
      SEL.a = e.start;
      SEL.b = e.end;
      renderSelection();
      seekTo(Math.max(0, e.start - 0.4));
    };
    $('.x', el).onclick = () => dropManual(e.id);
    host.appendChild(el);
  });
}

async function dropManual(id) {
  if (!S.project || !S.clip) return;
  try {
    applyPayload(await api(
      `/api/project/${S.project.project.id}/manual/${id}?clip=${S.clip.id}`,
      { method: 'DELETE' },
    ));
    toast('Edit undone.');
  } catch (e) { toast(e.message, true); }
}

$('#mineClear').onclick = async () => {
  if (!S.project || !S.clip) return;
  try {
    applyPayload(await api(`/api/project/${S.project.project.id}/manual/clear`, {
      method: 'POST',
      body: { clip: S.clip.id },
    }));
    toast('Your own edits removed.');
  } catch (e) { toast(e.message, true); }
};

/* Marking in and out while it plays is faster than dragging, and it is how
 * every editor has done it for forty years. Deliberately few shortcuts: these
 * four, and nothing that could fire by accident while you are typing. */
document.addEventListener('keydown', ev => {
  if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
  const el = ev.target;
  if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA'
      || el.tagName === 'SELECT' || el.isContentEditable)) return;
  if (!$('#screen-review').classList.contains('on')) return;
  if ($('#walkthrough').classList.contains('on')) return;

  const t = $('#video').currentTime || 0;
  const key = ev.key.toLowerCase();

  if (key === 'i') {
    SEL.a = t;
    if (SEL.b == null || SEL.b <= t) SEL.b = Math.min(P.clipEnd, t + 1);
    renderSelection();
  } else if (key === 'o') {
    SEL.b = t;
    if (SEL.a == null || SEL.a >= t) SEL.a = Math.max(P.clipStart, t - 1);
    renderSelection();
  } else if (ev.key === 'Escape') {
    clearSelection();
  } else if (key === 'k' && !$('#nudgeWrap').hidden) {
    $('#kfAdd').click();
  } else {
    return;
  }
  ev.preventDefault();
});

function audition(start, end) {
  const v = $('#video');
  P.original = false;
  $('#showOriginal').checked = false;
  clearSeam();
  P.audition = { start, end, phase: 'pre' };
  v.volume = 1;
  v.currentTime = Math.max(0, start - 0.8);
  v.play().then(() => { P.playing = true; setPlayLabel(); }).catch(() => {});
}

/* ─────────────────────────────────────────────────────────── actions ─── */

$('#timelineBtn').onclick = async () => {
  if (!S.project || !S.clip) return;
  await syncDecisions();
  try {
    const r = await api(
      `/api/project/${S.project.project.id}/clip/${S.clip.id}/export`,
      { method: 'POST' },
    );
    const names = Object.entries(r.exports)
      .filter(([k]) => !k.endsWith('_error'))
      .map(([k]) => k.toUpperCase());
    toast(`Wrote ${names.join(', ')} to ${r.folder}`);
    showOutputLink(r.exports.fcpxml || r.folder, 'Open timeline folder');
  } catch (e) { toast(e.message, true); }
};

function showOutputLink(path, label) {
  const hint = $('#renderHint');
  hint.innerHTML = '';
  const btn = document.createElement('button');
  btn.className = 'small';
  btn.textContent = label;
  btn.onclick = () => api('/api/reveal', { method: 'POST', body: { path } })
    .catch(e => toast(e.message, true));
  hint.append(`${path} `, btn);
}

$('#renderBtn').onclick = async () => {
  if (!S.project || !S.clip) return;
  await syncDecisions();
  try {
    await api(`/api/project/${S.project.project.id}/clip/${S.clip.id}/render`,
      { method: 'POST', body: {} });
    toast('Rendering — one pass: cuts, crossfades, framing, captions.');
  } catch (e) { toast(e.message, true); }
};

$('#nav').onclick = e => {
  const btn = e.target.closest('button[data-screen]');
  if (btn && !btn.disabled) showScreen(btn.dataset.screen);
};

async function selectClipFirst(projectId) {
  try {
    applyPayload(await api(`/api/project/${projectId}`));
  } catch (e) { toast(e.message, true); }
}

/* ──────────────────────────────────────────────────────── brand ─── */

/* The look lives in a folder, not in the code. What makes this screen worth
 * having rather than a settings list is the preview: every colour here is one
 * the overlays are drawn in, and the picture beside the controls is rendered
 * by the renderer itself, so changing a value shows you the actual
 * consequence instead of a swatch.
 */

const BRAND_COLOURS = [
  ['accent', 'Accent', 'The rail, the badge, the progress dashes.'],
  ['card_bg', 'Card background', 'Behind a full-frame question card.'],
  ['panel_bg', 'Panel', 'Behind a tag, a note or a lower third.'],
  ['ink', 'Text', 'Headlines and tag lines.'],
  ['muted', 'Quiet text', 'Taglines and second lines.'],
  ['accent_ink', 'Text on the accent', 'The Q1 inside the orange badge.'],
  ['ghost', 'Ghost number', 'The giant number behind a card.'],
  ['dim', 'Unreached dash', 'A progress dash not arrived at yet.'],
];

const BR = { data: null, timer: 0, pending: {} };

async function loadBrand() {
  try {
    BR.data = await api('/api/brand');
    renderBrand();
  } catch (e) { toast(e.message, true); }
}

function brandSampleUrl() {
  return `/api/brand/sample.png?w=760&v=${Date.now()}`;
}

function renderBrand() {
  const d = BR.data;
  if (!d) return;
  const t = d.theme;

  $('#brandFolder').textContent = d.folder;
  $('#brName').value = t.name || '';
  $('#brTagline').value = t.tagline || '';
  $('#brAlpha').value = Math.round((t.panel_alpha ?? 0.9) * 100);
  $('#brAlphaOut').value = `${Math.round((t.panel_alpha ?? 0.9) * 100)}%`;
  $('#brSample').src = brandSampleUrl();
  $('#brFontNote').textContent = d.fonts.heading.custom || d.fonts.body.custom
    ? 'Using your own font' : `Using ${d.bundled_font}`;

  const swatches = $('#brColours');
  swatches.innerHTML = '';
  BRAND_COLOURS.forEach(([key, label, note]) => {
    const el = document.createElement('label');
    el.className = 'swatch';
    el.title = note;
    el.innerHTML = '<input type="color">'
      + '<span class="sw-text"><span class="sw-name"></span>'
      + '<span class="sw-hex"></span></span>';
    const input = $('input', el);
    input.value = t[key] || '#000000';
    $('.sw-name', el).textContent = label;
    $('.sw-hex', el).textContent = (t[key] || '').toUpperCase();
    input.oninput = () => {
      $('.sw-hex', el).textContent = input.value.toUpperCase();
      saveBrand({ [key]: input.value });
    };
    swatches.appendChild(el);
  });

  const assets = $('#brAssets');
  assets.innerHTML = '';
  Object.entries(d.assets).forEach(([name, spec]) => {
    assets.appendChild(assetCard(name, spec));
  });

  const fonts = $('#brFonts');
  fonts.innerHTML = '';
  Object.entries(d.fonts).forEach(([slot, spec]) => {
    fonts.appendChild(fontCard(slot, spec));
  });

  applyBrandMark();
}

function assetCard(name, spec) {
  const el = document.createElement('div');
  el.className = 'assetcard';
  el.innerHTML = `
    <h4></h4>
    <p class="hint"></p>
    <div class="assetshot"></div>
    <div class="assetactions">
      <label class="filebtn">Choose a file<input type="file" accept="image/*" hidden></label>
      <button class="small ghost">Remove</button>
      <span class="badge"></span>
    </div>`;
  $('h4', el).textContent = spec.label;
  $('.hint', el).textContent = spec.note;
  $('.badge', el).textContent = spec.custom ? 'Yours' : 'Drawn for you';

  const shot = $('.assetshot', el);
  if (spec.custom || name !== 'logo') {
    const img = document.createElement('img');
    img.src = `/api/brand/asset/${name}.png?v=${spec.v}&c=${Date.now()}`;
    img.alt = spec.label;
    shot.appendChild(img);
  } else {
    const none = document.createElement('span');
    none.className = 'none';
    none.textContent = 'No logo — the name is shown as text';
    shot.appendChild(none);
  }

  $('input[type=file]', el).onchange = async ev => {
    const file = ev.target.files && ev.target.files[0];
    ev.target.value = '';
    if (!file) return;
    const fd = new FormData();
    fd.append('file', file);
    try {
      BR.data = await api(`/api/brand/asset/${name}`, { method: 'POST', body: fd });
      renderBrand();
      toast(`${spec.label} updated.`);
    } catch (e) { toast(e.message, true); }
  };
  const del = $('button', el);
  del.disabled = !spec.custom;
  del.onclick = async () => {
    try {
      BR.data = await api(`/api/brand/asset/${name}`, { method: 'DELETE' });
      renderBrand();
      toast(`${spec.label} removed.`);
    } catch (e) { toast(e.message, true); }
  };
  return el;
}

function fontCard(slot, spec) {
  const el = document.createElement('div');
  el.className = 'assetcard';
  el.innerHTML = `
    <h4></h4>
    <p class="hint"></p>
    <div class="assetactions">
      <label class="filebtn">Choose a font<input type="file" accept=".ttf,.otf" hidden></label>
      <button class="small ghost">Remove</button>
      <span class="badge"></span>
    </div>`;
  $('h4', el).textContent = spec.label;
  $('.hint', el).textContent = spec.custom
    ? 'Your font is being used here.'
    : `Using ${(BR.data && BR.data.bundled_font) || 'the bundled font'}.`;
  $('.badge', el).textContent = spec.custom ? 'Yours' : 'Bundled';

  $('input[type=file]', el).onchange = async ev => {
    const file = ev.target.files && ev.target.files[0];
    ev.target.value = '';
    if (!file) return;
    const fd = new FormData();
    fd.append('file', file);
    try {
      BR.data = await api(`/api/brand/font/${slot}`, { method: 'POST', body: fd });
      renderBrand();
      toast(`${spec.label}: ${(BR.data.saved || {}).family || file.name}.`);
    } catch (e) { toast(e.message, true); }
  };
  const del = $('button', el);
  del.disabled = !spec.custom;
  del.onclick = async () => {
    try {
      BR.data = await api(`/api/brand/font/${slot}`, { method: 'DELETE' });
      renderBrand();
    } catch (e) { toast(e.message, true); }
  };
  return el;
}

async function saveBrand(patch, immediate) {
  // Changes are collected rather than replaced. One shared timer with a
  // per-call payload looks the same until you type a name and then a tagline
  // within the debounce window, at which point the name is silently thrown
  // away — which is exactly what happened the first time this ran.
  Object.assign(BR.pending, patch);
  if (BR.data) Object.assign(BR.data.theme, patch);
  clearTimeout(BR.timer);
  const send = async () => {
    const body = BR.pending;
    BR.pending = {};
    if (!Object.keys(body).length) return;
    try {
      BR.data = await api('/api/brand', { method: 'POST', body });
      // Only the picture and the header are redrawn. Rebuilding the whole
      // screen would pull the colour picker out from under your cursor.
      $('#brSample').src = brandSampleUrl();
      applyBrandMark();
      if (S.state) S.state.brand = BR.data.theme;
    } catch (e) { toast(e.message, true); }
  };
  if (immediate) return send();
  BR.timer = setTimeout(send, 350);
}

function applyBrandMark() {
  const t = (BR.data && BR.data.theme) || (S.state && S.state.brand) || {};
  // Either source will do: the Brand screen's own reply once it has been
  // opened, or the state the app loads with, so the logo is right on the
  // first paint rather than only after a visit to that screen.
  const hasLogo = BR.data
    ? !!(BR.data.assets && BR.data.assets.logo.custom)
    : !!(S.state && S.state.brand_logo);
  const stamp = BR.data
    ? (BR.data.assets && BR.data.assets.logo.v)
    : (S.state && S.state.brand_v);
  const mark = $('#brandMark');
  if (!mark) return;
  const name = t.name || 'Softcut';
  document.title = name;
  if (hasLogo) {
    mark.innerHTML = '<img alt="">';
    $('img', mark).src = `/api/brand/asset/logo.png?v=${stamp}`;
    $('img', mark).alt = name;
  } else {
    mark.innerHTML = '<span class="dot"></span><strong id="brandName"></strong>';
    $('strong', mark).textContent = name;
  }
}

$('#brName').oninput = e => saveBrand({ name: e.target.value });
$('#brTagline').oninput = e => saveBrand({ tagline: e.target.value });
$('#brAlpha').oninput = e => {
  const v = Number(e.target.value);
  $('#brAlphaOut').value = `${v}%`;
  saveBrand({ panel_alpha: v / 100 });
};

$('#brandReset').onclick = async () => {
  try {
    BR.data = await api('/api/brand/reset', { method: 'POST' });
    renderBrand();
    toast('Back to the built-in look.');
  } catch (e) { toast(e.message, true); }
};

/* ──────────────────────────────────────────────────── AI setup panel ─── */

const AI_STEPS = {
  gemini: [
    ['Open Google AI Studio', 'https://aistudio.google.com/apikey'],
    ['Sign in with any Google account', ''],
    ['Click “Create API key” and copy it', ''],
    ['Paste it below and press Save key', ''],
    ['Press Test connection — it costs one tiny request', ''],
  ],
  claude: [
    ['Open the Anthropic console', 'https://console.anthropic.com/settings/keys'],
    ['Create a key and copy it', ''],
    ['Paste it below and press Save key', ''],
    ['Press Test connection', ''],
  ],
  ollama: [
    ['Install Ollama', 'https://ollama.com/download'],
    ['Pull a small model, e.g. `ollama pull llama3.2`', ''],
    ['Leave it running, then press Test connection', ''],
  ],
};

let aiModels = [];

function renderAi() {
  const ai = (S.state && S.state.ai) || null;
  if (!ai) return;

  const box = $('#aiProviders');
  box.innerHTML = '';
  Object.entries(ai.providers).forEach(([id, p]) => {
    const b = document.createElement('button');
    b.textContent = p.label;
    b.className = ai.provider === id ? 'on' : '';
    b.onclick = async () => {
      try {
        S.state.ai = await api('/api/ai/provider', { method: 'POST', body: { provider: id } });
        aiModels = [];
        renderAi();
      } catch (e) { toast(e.message, true); }
    };
    box.appendChild(b);
  });

  const spec = ai.providers[ai.provider] || {};
  $('#aiHelp').textContent = spec.help || '';

  const needsKey = !!spec.needs_key;
  $('#aiKeyWrap').hidden = !needsKey;
  $('#aiOllamaWrap').hidden = ai.provider !== 'ollama';
  $('#aiModelWrap').hidden = ai.provider === 'offline';
  $('#ollamaUrl').value = (S.state.settings || {}).ollama_url || '';

  const steps = $('#aiSteps');
  steps.innerHTML = '';
  (AI_STEPS[ai.provider] || []).forEach(([text, href]) => {
    const li = document.createElement('li');
    if (href) {
      const a = document.createElement('a');
      a.href = href; a.target = '_blank'; a.rel = 'noopener noreferrer';
      a.textContent = text;
      li.appendChild(a);
    } else {
      li.textContent = text;
    }
    steps.appendChild(li);
  });
  $('#aiKeyLabel').textContent = needsKey
    ? (spec.key_set ? 'API key — saved. Paste a new one to replace it.' : 'API key')
    : 'API key';

  const sel = $('#aiModel');
  const current = ai.model || '';
  const list = aiModels.length ? aiModels : (current ? [current] : []);
  sel.innerHTML = '';
  if (!list.length) {
    const o = document.createElement('option');
    o.value = ''; o.textContent = 'Press Test connection to list models';
    sel.appendChild(o);
  }
  list.forEach(m => {
    const o = document.createElement('option');
    o.value = m; o.textContent = m;
    if (m === current) o.selected = true;
    sel.appendChild(o);
  });
  sel.onchange = async () => {
    try {
      S.state.ai = await api('/api/ai/provider', {
        method: 'POST', body: { provider: ai.provider, model: sel.value },
      });
      renderAi();
    } catch (e) { toast(e.message, true); }
  };

  if (!$('#aiStatus').dataset.touched) {
    $('#aiStatus').textContent = ai.ready
      ? `Ready — ${ai.label} (${ai.model}).`
      : 'Not connected yet. The app works without this.';
  }
}

function renderAiStatus(result) {
  const el = $('#aiStatus');
  el.dataset.touched = '1';
  if (result && result.ok) {
    aiModels = result.models || [];
    el.textContent = `Connected. ${aiModels.length} model(s) available`
      + (result.model ? `, using ${result.model}.` : '.');
    loadState();
  } else {
    el.textContent = `Failed: ${(result && result.error) || 'unknown error'}`;
  }
}

$('#aiKeySave').onclick = async () => {
  const provider = (S.state.ai || {}).provider;
  const key = $('#aiKey').value.trim();
  if (!key) return toast('Paste a key first.', true);
  try {
    S.state.ai = await api('/api/ai/key', { method: 'POST', body: { provider, key } });
    $('#aiKey').value = '';
    toast('Key saved on this PC.');
    renderAi();
  } catch (e) { toast(e.message, true); }
};

$('#ollamaSave').onclick = async () => {
  try {
    await api('/api/settings', { method: 'POST', body: { ollama_url: $('#ollamaUrl').value.trim() } });
    toast('Saved.'); loadState();
  } catch (e) { toast(e.message, true); }
};

$('#aiTest').onclick = async () => {
  $('#aiStatus').dataset.touched = '1';
  $('#aiStatus').textContent = 'Testing…';
  try {
    await api('/api/ai/test', {
      method: 'POST',
      body: { provider: (S.state.ai || {}).provider, model: $('#aiModel').value || '' },
    });
  } catch (e) { renderAiStatus({ ok: false, error: e.message }); }
};

/* ───────────────────────────────────────────────────────────── setup ─── */

/* ──────────────────────────────────────────────────────── update ─── */

/* Never installs or downloads anything itself. All it does is ask GitHub
 * whether a newer release exists and show a link if so — the actual update
 * is always a manual download, same as the very first install. */

function renderUpdate(info) {
  if (!info) return;
  S.update = info;
  $('#aboutVersion').textContent = `v${info.current}`;

  const note = $('#updateNote');
  if (info.available) {
    note.hidden = false;
    note.innerHTML = '<div class="updatenote-head"></div>'
      + '<div class="updatenote-body" hidden></div>';
    const head = $('.updatenote-head', note);
    head.append(`Version ${info.latest} is out — you're on ${info.current}. `);
    const a = document.createElement('a');
    a.href = info.url; a.target = '_blank'; a.rel = 'noopener';
    a.textContent = 'View it on GitHub';
    head.appendChild(a);
    // Whatever the person who published it actually wrote about what
    // changed — straight from the release, not re-typed into the app.
    if (info.notes && info.notes.trim()) {
      const body = $('.updatenote-body', note);
      body.hidden = false;
      body.textContent = info.notes.trim();
    }
  } else {
    note.hidden = true;
  }

  if (info.available) {
    const firstLine = (info.notes || '').trim().split('\n')[0].slice(0, 140);
    alertShow({
      id: 'update-available',
      kind: 'info',
      title: `Softcut ${info.latest} is available`,
      text: (firstLine ? `${firstLine} — ` : `You're running ${info.current}. `)
          + 'Nothing installs automatically — open the release page and '
          + 'download it yourself whenever you like.',
      actionLabel: 'View release',
      onAction: () => window.open(info.url, '_blank', 'noopener'),
    });
  }
}

$('#checkUpdate').onclick = async () => {
  const btn = $('#checkUpdate');
  btn.disabled = true;
  btn.textContent = 'Checking…';
  try {
    const info = await api('/api/update/check', { method: 'POST' });
    renderUpdate(info);
    if (info.error) toast(`Could not check for updates: ${info.error}`, true);
    else if (!info.available) toast(`You're on the latest version (${info.current}).`);
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Check for updates';
  }
};

function renderSetup() {
  if (!S.state) return;
  renderUpdate(S.state.update && { ...S.state.update, current: S.state.version || S.state.update.current });
  renderAi();
  // "Version & Publish" only makes sense where publishing is even possible.
  // A child build still uses this panel to check for updates, so the panel
  // stays — it just needs a name that doesn't promise something it can't do.
  const versionLabel = S.state.is_parent ? 'Version & Publish' : 'Version & Updates';
  $('#versionPanelTitle').textContent = versionLabel;
  $('button[data-sec="version"]').textContent = versionLabel;
  if (S.state.is_parent) renderPublish();
  renderSchedule();
  renderDrive();
  const cs = S.state.settings || {};
  $('#autoUpdateToggle').checked = cs.auto_update_enabled !== false;

  const shortcutNote = $('#shortcutNote');
  const shortcutBtn = $('#makeShortcut');
  if (!S.state.frozen) {
    shortcutNote.textContent = 'Only available in the installed app — running '
      + 'from source, there is no single program file yet to point one at.';
    shortcutBtn.disabled = true;
  } else {
    shortcutNote.textContent = 'Adds an icon to your Desktop that opens '
      + 'Softcut directly.';
    shortcutBtn.disabled = false;
  }
  $('#clipCount').value = cs.clip_count ?? 4;
  $('#clipCountOut').value = cs.clip_count ?? 4;
  $('#clipMin').value = cs.clip_min_s ?? 30;
  $('#clipMax').value = cs.clip_max_s ?? 180;
  $('#clipLenOut').value = `${cs.clip_min_s ?? 30}–${cs.clip_max_s ?? 180}`;
  const h = S.state.health || {};
  const host = $('#healthList');
  host.innerHTML = '';
  (h.checks || []).forEach(c => {
    const row = document.createElement('div');
    row.innerHTML = `<span class="nm"></span><span class="dt"></span>
      <span class="pill ${c.ok ? 'ok' : 'bad'}">${c.ok ? 'ok' : 'missing'}</span>`;
    $('.nm', row).textContent = c.name;
    $('.dt', row).textContent = c.detail;
    if (!c.ok && c.fix === 'download_ffmpeg') {
      const b = document.createElement('button');
      b.className = 'small primary';
      b.textContent = 'Download ffmpeg';
      b.onclick = () => api('/api/setup/ffmpeg', { method: 'POST' }).catch(e => toast(e.message, true));
      row.appendChild(b);
    }
    host.appendChild(row);
  });

  const models = $('#modelList');
  models.innerHTML = '';
  Object.entries(h.models || {}).forEach(([id, m]) => {
    const row = document.createElement('div');
    row.innerHTML = `<span class="nm"></span><span class="dt"></span>
      <span class="pill ${m.installed ? 'ok' : 'bad'}">${m.installed ? 'installed' : 'not installed'}</span>`;
    $('.nm', row).textContent = m.label;
    $('.dt', row).textContent = `~${m.approx_mb} MB · ${m.note}` + (m.sha256 ? ` · sha256 ${m.sha256.slice(0, 16)}…` : '');
    if (!m.installed) {
      const b = document.createElement('button');
      b.className = 'small primary';
      b.textContent = 'Download';
      b.onclick = () => api('/api/setup/model', { method: 'POST', body: { model_id: id } })
        .catch(e => toast(e.message, true));
      row.appendChild(b);
    }
    models.appendChild(row);
  });

  const st = S.state.settings || {};
  $('#outputDir').value = st.output_dir || '';
  $('#retention').value = st.retention || 'weekly';
  $('#writeTimeline').checked = st.write_timeline !== false;
  $('#logSyncDir').value = st.log_sync_dir || '';
  const c = S.state.cache || {};
  $('#cacheInfo').textContent =
    `Cache ${(c.cache_bytes / 1048576).toFixed(0)} MB · temp ${(c.temp_bytes / 1048576).toFixed(0)} MB`
    + ` · cap ${st.cache_cap_gb} GB. Output and models are never cleared.`;

  const logs = $('#logList');
  logs.innerHTML = '';
  api('/api/logs').then(d => {
    (d.jobs || []).slice(0, 25).forEach(j => {
      const row = document.createElement('div');
      row.className = 'logrow';
      row.dataset.jobId = j.id;
      const bits = [
        j.kind, j.title || '', j.status,
        j.output_duration ? `${fmt(j.output_duration)} out` : '',
        j.cuts != null ? `${j.cuts} cuts` : '',
        j.elapsed ? `${j.elapsed}s` : '',
      ].filter(Boolean);
      row.textContent = bits.join(' · ');
      logs.appendChild(row);
    });
    if (!(d.jobs || []).length) logs.innerHTML = '<div class="muted">No jobs yet.</div>';
    // A notification clicked just before this resolved is waiting for its
    // row to exist before it can be scrolled to and flashed.
    if (pendingLogHighlight) flashLogRow(pendingLogHighlight);
  }).catch(() => {});
}

let clipCfgTimer = 0;
function pushClipConfig() {
  clearTimeout(clipCfgTimer);
  const body = {
    clip_count: Number($('#clipCount').value),
    clip_min_s: Number($('#clipMin').value),
    clip_max_s: Number($('#clipMax').value),
  };
  body.clip_target_s = Math.round((body.clip_min_s + body.clip_max_s) / 2);
  clipCfgTimer = setTimeout(async () => {
    try {
      await api('/api/settings', { method: 'POST', body });
      if (S.state) Object.assign(S.state.settings, body);
    } catch (e) { toast(e.message, true); }
  }, 300);
}
$('#clipCount').oninput = e => { $('#clipCountOut').value = e.target.value; pushClipConfig(); };
['clipMin', 'clipMax'].forEach(id => {
  $(`#${id}`).oninput = () => {
    let lo = Number($('#clipMin').value), hi = Number($('#clipMax').value);
    if (lo >= hi) { if (id === 'clipMin') { hi = lo + 10; $('#clipMax').value = hi; }
                    else { lo = hi - 10; $('#clipMin').value = lo; } }
    $('#clipLenOut').value = `${lo}–${hi}`;
    pushClipConfig();
  };
});

$('#refreshHealth').onclick = () => loadState();
$('#saveOutput').onclick = async () => {
  try {
    await api('/api/settings', { method: 'POST', body: { output_dir: $('#outputDir').value.trim() } });
    toast('Saved.'); loadState();
  } catch (e) { toast(e.message, true); }
};
$('#retention').onchange = async e => {
  try {
    await api('/api/settings', { method: 'POST', body: { retention: e.target.value } });
    toast('Retention updated.');
  } catch (err) { toast(err.message, true); }
};
$('#writeTimeline').onchange = async e => {
  try {
    await api('/api/settings', { method: 'POST', body: { write_timeline: e.target.checked } });
    if (S.state) S.state.settings.write_timeline = e.target.checked;
    toast(e.target.checked ? 'Timelines will be written.' : 'Timelines off.');
  } catch (err) { toast(err.message, true); }
};
$('#saveLogSync').onclick = async () => {
  try {
    await api('/api/settings', { method: 'POST', body: { log_sync_dir: $('#logSyncDir').value.trim() } });
    toast('Saved. The log lands there after every render.'); loadState();
  } catch (e) { toast(e.message, true); }
};
$('#clearCache').onclick = async () => {
  try {
    const r = await api('/api/cache/clear', { method: 'POST', body: { force: true } });
    toast(`Freed ${(r.removed_bytes / 1048576).toFixed(0)} MB from ${r.removed_files} files.`);
    loadState();
  } catch (e) { toast(e.message, true); }
};
$('#exportCsv').onclick = async () => {
  try {
    const r = await api('/api/logs/export', { method: 'POST' });
    toast(`Wrote ${r.path}`);
  } catch (e) { toast(e.message, true); }
};

$('#autoUpdateToggle').onchange = async e => {
  try {
    await api('/api/settings', { method: 'POST',
      body: { auto_update_enabled: e.target.checked } });
    if (S.state) S.state.settings.auto_update_enabled = e.target.checked;
  } catch (err) {
    e.target.checked = !e.target.checked;     // the setting did not actually change
    toast(err.message, true);
  }
};

$('#makeShortcut').onclick = async () => {
  const btn = $('#makeShortcut');
  btn.disabled = true;
  try {
    const r = await api('/api/desktop-shortcut', { method: 'POST' });
    toast(`Added to your Desktop: ${r.path}`);
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = !S.state.frozen;
  }
};

/* ───────────────────────────────────────────────────── publish ─── */

/* Parent-only. Building is local and harmless to re-run; publishing writes
 * to the real repository and a public release, so the UI always defaults
 * to "Preview publish" and only reveals "Publish for real" after a preview
 * has actually run clean — same caution the backend's dry_run guard takes. */

function showPublishResult(r) {
  const box = $('#publishResult');
  box.hidden = false;
  const lines = [r.dry_run ? 'Preview only — nothing below actually happened:' : 'Done:'];
  lines.push(`Tag: ${r.tag}`);
  if (r.url) lines.push(`Release: ${r.url}`);
  if (r.asset) lines.push(`Asset: ${r.asset}`);
  box.textContent = lines.join('\n');
  if (!r.dry_run && r.url) {
    const a = document.createElement('a');
    a.href = r.url; a.target = '_blank'; a.rel = 'noopener'; a.textContent = r.url;
    box.append('\n');
    box.appendChild(a);
  }
}

async function renderPublish() {
  let status;
  try {
    status = await api('/api/publish/status');
  } catch (e) {
    $('#publishGitNote').textContent = e.message;
    return;
  }
  S.publishStatus = status;

  const g = status.git;
  $('#publishGitNote').textContent = !g.is_repo
    ? 'This checkout is not a git repository — publishing needs one.'
    : !g.owner_repo
    ? 'No GitHub remote named "origin" was found.'
    : `${g.owner_repo} on ${g.branch}`
      + (g.dirty ? ` — ${g.dirty_files} file(s) with uncommitted changes` : ' — clean');
  $('#publishDirtyHelp').hidden = !(g.is_repo && g.dirty);

  $('#publishTokenWrap').hidden = false;
  $('#publishTokenLabel').textContent = status.has_token
    ? 'GitHub token — saved ✓' : 'GitHub token';

  if (!$('#publishVersion').value) {
    $('#publishVersion').value = status.suggested_version;
  }

  const installerPath = S.publishInstaller || status.latest_installer;
  $('#publishInstallerNote').textContent = installerPath
    ? `Latest built: ${installerPath.split(/[\\/]/).pop()}`
    : 'No installer built yet.';
}

$('#publishTokenSave').onclick = async () => {
  const token = $('#publishToken').value.trim();
  if (!token) return;
  const btn = $('#publishTokenSave');
  btn.disabled = true;
  try {
    const r = await api('/api/publish/token', { method: 'POST', body: { token } });
    if (r.ok) {
      toast(`Saved — authenticated as ${r.login}.`);
      $('#publishToken').value = '';
      renderPublish();
    } else {
      toast(r.error || 'That token did not work.', true);
    }
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
};

$('#publishBuild').onclick = async () => {
  try {
    await api('/api/publish/build', { method: 'POST',
      body: { version: $('#publishVersion').value.trim() } });
  } catch (e) { toast(e.message, true); }
};

function doPublish(dryRun) {
  return async () => {
    const installerPath = S.publishInstaller || (S.publishStatus || {}).latest_installer;
    if (!installerPath) { toast('Build an installer first.', true); return; }
    try {
      await api('/api/publish/release', { method: 'POST', body: {
        version: $('#publishVersion').value.trim(),
        notes: $('#publishNotes').value,
        installer_path: installerPath,
        dry_run: dryRun,
      } });
    } catch (e) { toast(e.message, true); }
  };
}
$('#publishDirtyCopy').onclick = async () => {
  try {
    // One command per line, ending in a newline: pasted into either
    // Command Prompt or PowerShell, each line runs in turn. (A `;` or `&&`
    // joining them only works in one of the two.)
    await navigator.clipboard.writeText($('#publishDirtyCmd').textContent.trim() + '\n');
    toast('Copied — paste it in a terminal in this project\'s folder.');
  } catch (e) { toast('Could not copy — select the text by hand instead.', true); }
};

$('#publishPreview').onclick = doPublish(true);
$('#publishGo').onclick = async () => {
  if (!confirm('This tags the current commit, pushes it, and creates a '
    + 'public GitHub release with the installer attached. Continue?')) return;
  await doPublish(false)();
};

/* ──────────────────────────────────────────────────── schedule ─── */

/* Watch folders only for now. A found file goes through the exact same
 * "analyze" job a manual add does — see _on_scheduled_found in app/main.py —
 * so everything about reviewing it afterward is identical to adding it by
 * hand; only how it got into Library differs. */

function relTimeOrNever(ts) {
  return ts ? relTime(ts * 1000) : 'never';
}

const SCHED_KIND_LABEL = {
  watch_folder: 'Folder', channel_link: 'Channel/playlist', drive_folder: 'Drive folder',
};
const SCHED_KIND_PLACEHOLDER = {
  watch_folder: 'Folder to watch, e.g. C:\\Recordings',
  channel_link: 'Channel or playlist URL',
  drive_folder: 'Drive folder link or ID',
};
let schedKind = 'watch_folder';

$$('#schedKind button').forEach(b => {
  b.onclick = () => {
    schedKind = b.dataset.kind;
    $$('#schedKind button').forEach(x => x.classList.toggle('on', x === b));
    $('#schedPath').placeholder = SCHED_KIND_PLACEHOLDER[schedKind];
    $('#schedKindNote').hidden = schedKind !== 'channel_link';
  };
});
$('#schedKindNote').hidden = true;

async function renderDrive() {
  let d;
  try {
    d = await api('/api/drive/status');
  } catch (e) {
    return;
  }
  $('#driveStatus').textContent = d.connected ? 'Connected \u2713'
    : d.has_client ? 'Not connected yet — sign in with your Google account.'
    : "This build doesn't have Google Drive set up yet.";
  $('#driveConnect').hidden = d.connected || !d.has_client;
  $('#driveDisconnect').hidden = !d.connected;
}

$('#driveConnect').onclick = async () => {
  try {
    await api('/api/drive/connect', { method: 'POST' });
    toast('Opening Google sign-in in your browser\u2026');
  } catch (e) { toast(e.message, true); }
};

$('#driveDisconnect').onclick = async () => {
  try {
    await api('/api/drive/disconnect', { method: 'POST' });
    toast('Disconnected.');
    renderDrive();
  } catch (e) { toast(e.message, true); }
};

async function renderSchedule() {
  let data;
  try {
    data = await api('/api/schedule');
  } catch (e) {
    return;
  }
  const host = $('#schedList');
  host.innerHTML = '';
  if (!data.sources.length) {
    host.innerHTML = '<div class="muted">No watched folders yet.</div>';
    return;
  }
  data.sources.forEach(s => {
    const row = document.createElement('div');
    row.innerHTML = `
      <span class="nm"></span><span class="dt"></span>
      <label class="check"><input type="checkbox"> on</label>
      <button class="small">Check now</button>
      <button class="small danger">Remove</button>`;
    $('.nm', row).textContent = s.label;
    $('.dt', row).textContent = `${SCHED_KIND_LABEL[s.kind] || s.kind}: ${s.path}`
      + ` · every ${Math.round(s.interval_s / 60)} min`
      + ` · last checked ${relTimeOrNever(s.last_checked_at)}`
      + (s.last_found ? ` · found ${s.last_found} last time` : '')
      + (s.last_error ? ` · ${s.last_error}` : '');
    const toggle = $('input[type=checkbox]', row);
    toggle.checked = s.enabled;
    toggle.onchange = async () => {
      try {
        await api(`/api/schedule/${s.id}`, { method: 'POST',
          body: { enabled: toggle.checked } });
      } catch (e) { toast(e.message, true); toggle.checked = !toggle.checked; }
    };
    const [checkBtn, delBtn] = $$('button', row);
    checkBtn.onclick = async () => {
      checkBtn.disabled = true;
      checkBtn.textContent = 'Checking…';
      try {
        await api(`/api/schedule/${s.id}/check`, { method: 'POST' });
        toast('Checked.');
        renderSchedule();
      } catch (e) { toast(e.message, true); }
      finally { checkBtn.disabled = false; checkBtn.textContent = 'Check now'; }
    };
    delBtn.onclick = async () => {
      try {
        await api(`/api/schedule/${s.id}/delete`, { method: 'POST' });
        renderSchedule();
      } catch (e) { toast(e.message, true); }
    };
    host.appendChild(row);
  });
}

$('#schedAdd').onclick = async () => {
  const path = $('#schedPath').value.trim();
  if (!path) {
    toast(schedKind === 'watch_folder' ? 'Enter a folder path.' : 'Enter a URL.', true);
    return;
  }
  try {
    await api('/api/schedule', { method: 'POST', body: {
      kind: schedKind,
      path,
      label: $('#schedLabel').value.trim(),
      interval_s: Number($('#schedInterval').value),
    } });
    $('#schedPath').value = '';
    $('#schedLabel').value = '';
    toast('Watching.');
    renderSchedule();
  } catch (e) { toast(e.message, true); }
};

/* ───────────────────────────────────────────────────── walkthrough ─── */

const WT = [
  ['Clean up messy speech', 'Softcut listens to your recording, finds repeats, false starts, stutters and filler, and proposes cuts. Nothing is changed until you say so.'],
  ['Add a video', 'Paste a link, upload a file, or point at a file already on this PC. Local files are read in place — never copied or modified.'],
  ['Approve the cuts', 'Every suggestion is a card you can keep or cut. “Audition” plays just across the join so you hear the seam before committing.'],
  ['Preview costs nothing', 'The preview plays your original file and skips the cuts live. No rendering, no temp video, no waiting.'],
  ['Render once', 'When you’re happy, one ffmpeg pass does the whole edit: cuts, crossfades and loudness. Your original is never touched.'],
  ['How should it look?', 'Softcut opens light. If you’d rather it followed whatever this computer is set to, or stayed dark all the time, pick that here — you can change it any time from Settings → Appearance.', 'theme'],
];
let wtStep = 0;

function showWalkthrough() {
  wtStep = 0;
  $('#walkthrough').classList.add('on');
  paintWalkthrough();
}
function paintWalkthrough() {
  const [title, body, kind] = WT[wtStep];
  $('#wtTitle').textContent = title;
  $('#wtBody').textContent = body;
  $('#wtDots').innerHTML = WT.map((_, i) => `<i class="${i === wtStep ? 'on' : ''}"></i>`).join('');
  $('#wtNext').textContent = wtStep === WT.length - 1 ? 'Get started' : 'Next';

  const extra = $('#wtExtra');
  extra.innerHTML = '';
  if (kind === 'theme') {
    const box = document.createElement('div');
    box.className = 'segmented';
    box.style.marginTop = 'var(--s-3)';
    [['light', 'Keep it light'], ['system', 'Follow my computer'], ['dark', 'Always dark']]
      .forEach(([pref, label]) => {
        const b = document.createElement('button');
        b.textContent = label;
        b.className = themePref() === pref ? 'on' : '';
        b.onclick = () => {
          setTheme(pref, false);
          $$('#wtExtra button').forEach(x => x.classList.toggle('on', x === b));
        };
        box.appendChild(b);
      });
    extra.appendChild(box);
  }
}
$('#wtNext').onclick = () => {
  if (wtStep < WT.length - 1) { wtStep++; paintWalkthrough(); }
  else closeWalkthrough();
};
$('#wtSkip').onclick = () => closeWalkthrough();
function closeWalkthrough() {
  $('#walkthrough').classList.remove('on');
  try { localStorage.setItem('softcut.seen', '1'); } catch {}
}

/* ─────────────────────────────────────────────────────── appearance ─── */

/* Light is the default. "System" is resolved here to a concrete theme and
 * written to data-theme, so the stylesheet carries one dark palette instead
 * of a second copy inside a media query that quietly drifts out of step. */

const THEME_KEY = 'softcut.theme';
const prefersDark = window.matchMedia
  ? window.matchMedia('(prefers-color-scheme: dark)') : null;

function themePref() {
  try {
    const v = localStorage.getItem(THEME_KEY);
    if (v === 'light' || v === 'dark' || v === 'system') return v;
  } catch {}
  return 'light';
}

function applyTheme(pref) {
  const resolved = pref === 'system'
    ? (prefersDark && prefersDark.matches ? 'dark' : 'light')
    : pref;
  document.documentElement.dataset.theme = resolved;
  $$('#themePick button').forEach(b =>
    b.classList.toggle('on', b.dataset.pref === pref));
}

function setTheme(pref, announce) {
  try { localStorage.setItem(THEME_KEY, pref); } catch {}
  applyTheme(pref);
  if (announce) {
    toast(pref === 'system'
      ? 'Following this computer’s light or dark setting.'
      : `Always ${pref}.`);
  }
}

if (prefersDark && prefersDark.addEventListener) {
  prefersDark.addEventListener('change', () => {
    if (themePref() === 'system') applyTheme('system');
  });
}

applyTheme(themePref());

document.getElementById('themePick').onclick = e => {
  const btn = e.target.closest('button[data-pref]');
  if (btn) setTheme(btn.dataset.pref, true);
};

/* ───────────────────────────────────────────── layout housekeeping ─── */

// There is no fixed footer any more — Export moved to the header, and the
// render-progress jobbar/toasts just sit at a fixed inset (--actionbar-h
// defaults to 0px in their CSS) with nothing left to clear.

/* ─────────────────────────────────────────────────────────── start ─── */

(async function start() {
  showScreen('library');
  try { await loadState(); } catch (e) { toast(`Could not reach the app: ${e.message}`, true); }
  connectEvents();
  // "Open in new tab" from the Library context menu lands here — a plain
  // hash so the link is just this same page, no server route needed for it.
  const m = /#project=([\w-]+)/.exec(location.hash);
  if (m) {
    openProject(m[1]);
  } else {
    let seen = null;
    try { seen = localStorage.getItem('softcut.seen'); } catch {}
    if (!seen) showWalkthrough();
  }
  setPlayLabel();
})();

// App shell: navigation, home screen, theme, settings, page-wide drag and drop.
import { TOOLS, giveFiles, toast, askPassword, store, icon, escapeHtml } from './ui.js';
import { service, checkService, base, call } from './api.js';

const $ = (id) => document.getElementById(id);
const VIEWS = { home: 'Home', arw: 'ARW to JPG', cutout: 'Background Remover', pdf: 'PDF to PNG', cmyk: 'RGB to CMYK', settings: 'Settings', help: 'Help' };
const ROUTES = { background: 'cutout' };
let current = 'home';

// ---------- Navigation (#arw and #pdf links from earlier versions keep working) ----------
function show() {
  const hash = location.hash.slice(1);
  const id = ROUTES[hash] || (hash in VIEWS ? hash : 'home');
  current = id;
  for (const v of Object.keys(VIEWS)) $('view-' + v).hidden = v !== id;
  for (const a of document.querySelectorAll('[data-nav]')) {
    if (a.dataset.nav === id) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
  document.title = id === 'home' ? 'File Converter' : `${VIEWS[id]} · File Converter`;
  $('mobileTitle').textContent = id === 'home' ? 'File Converter' : VIEWS[id];
  closeMenu();
  scrollTo(0, 0);
  if ((id === 'cmyk' || id === 'cutout' || id === 'settings') && service.state !== 'ready') checkService();
}
addEventListener('hashchange', show);

const openTool = (id) => { location.hash = TOOLS[id].route; };

// ---------- Sidebar ----------
$('collapse').addEventListener('click', () => {
  if (matchMedia('(max-width: 860px)').matches) return closeMenu();
  const root = document.documentElement;
  const closed = root.dataset.sidebar !== 'closed';
  if (closed) root.dataset.sidebar = 'closed'; else delete root.dataset.sidebar;
  try { localStorage.setItem('fc.sidebar', closed ? 'closed' : 'open'); } catch { /* not critical */ }
  labelCollapse();
});
function labelCollapse() {
  const text = document.documentElement.dataset.sidebar === 'closed' ? 'Expand sidebar' : 'Collapse sidebar';
  $('collapse').setAttribute('aria-label', text);
  $('collapse').title = text;
}
function closeMenu() { document.body.classList.remove('menu-open'); }
$('openMenu').addEventListener('click', () => { document.body.classList.add('menu-open'); $('side').querySelector('.nav').focus(); });
$('scrim').addEventListener('click', closeMenu);
addEventListener('keydown', (e) => { if (e.key === 'Escape') closeMenu(); });

// ---------- Drag and drop ----------
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes('Files');
let depth = 0;
addEventListener('dragenter', (e) => { if (hasFiles(e)) { depth++; document.body.classList.add('dragging'); } });
addEventListener('dragleave', (e) => { if (hasFiles(e) && --depth <= 0) endDrag(); });
addEventListener('dragover', (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  for (const app of document.querySelectorAll('.app')) app.classList.toggle('over', app.contains(e.target));
});
addEventListener('drop', (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  e.stopPropagation();
  endDrag();
  const files = [...e.dataTransfer.files];
  if (!files.length) return;
  const app = e.target.closest?.('[data-drop-tool]');
  if (app) {
    if (giveFiles(app.dataset.dropTool, files)) openTool(app.dataset.dropTool);
  } else if (TOOLS[current]) {
    giveFiles(current, files);
  } else {
    // Dropped on the home screen itself: open the tool only when there is no doubt which one.
    const fits = Object.keys(TOOLS).filter((id) => files.some((f) => TOOLS[id].accept.test(f.name)));
    if (fits.length === 1) { if (giveFiles(fits[0], files)) openTool(fits[0]); }
    else toast(fits.length ? `Drop it on ${fits.map((f) => TOOLS[f].name).join(' or ')} to choose what to do.` : 'No tool here opens this type of file.', fits.length ? 'info' : 'error');
  }
}, true);
function endDrag() {
  depth = 0;
  document.body.classList.remove('dragging');
  for (const el of document.querySelectorAll('.over')) el.classList.remove('over');
}

// ---------- Recent activity ----------
function ago(t) {
  const m = Math.round((Date.now() - t) / 60000);
  if (m < 1) return 'Just now';
  const f = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });
  return m < 60 ? f.format(-m, 'minute') : m < 1440 ? f.format(-Math.round(m / 60), 'hour') : f.format(-Math.round(m / 1440), 'day');
}
function drawRecent() {
  const list = store.get('recent', []).filter((r) => TOOLS[r.tool]);
  $('recentList').innerHTML = list.slice(0, 6).map((r) => `<li><a href="#${TOOLS[r.tool].route}">${icon(r.tool)}<span class="recent-name">${escapeHtml(r.name)}</span><span class="muted">${TOOLS[r.tool].name}</span><time>${ago(r.time)}</time></a></li>`).join('');
  $('recentEmpty').hidden = !!list.length;
  $('clearRecent').hidden = !list.length;
}
addEventListener('fc:recent', drawRecent);
addEventListener('hashchange', drawRecent);
for (const id of ['clearRecent', 'clearRecent2']) $(id).addEventListener('click', () => { store.set('recent', []); drawRecent(); toast('Recent activity cleared.', 'success'); });

// ---------- Theme ----------
function drawTheme() {
  const now = document.documentElement.dataset.theme || 'system';
  for (const b of $('themeSeg').children) b.setAttribute('aria-pressed', b.dataset.themeSet === now);
}
$('themeSeg').addEventListener('click', (e) => {
  const t = e.target.dataset.themeSet;
  if (!t) return;
  if (t === 'system') delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t;
  try { localStorage.setItem('fc.theme', t); } catch { /* not critical */ }
  drawTheme();
});

// ---------- Processing service ----------
addEventListener('fc:service', () => {
  const { state, info, message } = service;
  $('svcState').dataset.state = state;
  $('svcState').textContent = { ready: 'Connected', starting: 'Starting up…', checking: 'Checking…', locked: 'Access code needed', offline: 'Not connected' }[state] +
    (state === 'ready' && !info.ghostscript ? '. Ghostscript was not found, so CMYK previews are unavailable.' : '');
  if (info) $('svcKeep').textContent = info.limits.keep_minutes;
  for (const el of document.querySelectorAll('[data-offline]')) {
    el.hidden = state === 'ready' || state === 'checking';
    el.querySelector('[data-offline-title]').textContent = { starting: 'Starting the processing service', locked: 'This tool is protected' }[state] || 'This tool needs the processing service';
    el.querySelector('[data-retry]').textContent = state === 'locked' ? 'Enter access code' : 'Check again';
    el.querySelector('[data-offline-text]').textContent = state === 'locked' ? 'Enter the access code of this site to use it. This browser will remember it for 30 days.' : state === 'starting'
      ? 'This takes a few seconds, or a few minutes the very first time.'
      : message || (base() ? 'Nothing answered at the address in Settings.' : 'It runs in a Python service, which did not answer on this website. Start the app on your computer with “node server.js”, or enter a service address in Settings.');
  }
});
for (const b of document.querySelectorAll('[data-retry]')) b.addEventListener('click', async () => {
  if (service.state !== 'locked') return checkService();
  const code = await askPassword('Enter the access code of this site.', 'Access code', 'Continue');
  if (!code) return;
  try {
    await call('/api/access', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code }) });
    checkService();
  } catch (err) { toast(err.message, 'error'); }
});
$('svcUrl').value = base();
$('svcForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  store.set('api', $('svcUrl').value.trim());
  toast(await checkService() ? 'Processing service connected.' : 'No processing service answered at that address.', service.state === 'ready' ? 'success' : 'error');
});

labelCollapse();
drawTheme();
drawRecent();
show();
checkService();

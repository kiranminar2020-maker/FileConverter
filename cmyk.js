// RGB to CMYK workspace. The conversion itself happens in service/cmyk.
import { registerTool, wireDrop, toast, addRecent, fmtBytes, icon, escapeHtml, store } from './ui.js';
import { call, postJson, upload, url, service, ApiError } from './api.js';
import { Viewer } from './viewer.js';

const $ = (id) => document.getElementById(id);
const form = $('cpanel-settings');
const STEPS = ['Uploading', 'Inspecting PDF', 'Reading colour spaces', 'Applying ICC conversion', 'Preserving PDF objects', 'Validating the result', 'Preparing download'];

let job = null;        // { id, name, file size, info, report }
let sending = null;    // running upload
let run = 0;           // increases whenever earlier async work becomes irrelevant
let page = 1;
let profiles = [];
let previewWidth = 1400;

const viewer = new Viewer('cmykViewer', { labels: ['Original', 'CMYK'], onPage: (d) => showPage(page + d), onScale: sharpen });
$('cmykViewer').addEventListener('dragstart', (e) => e.preventDefault());

registerTool('cmyk', { accept: /\.pdf$/i, formats: 'PDF', multiple: false, open: (files) => openPdf(files[0]) });
wireDrop($('cmykDrop'), $('cmykFile'), 'cmyk');
$('cmykReplace').addEventListener('click', () => $('cmykFile').click());
$('cmykRemove').addEventListener('click', reset);

// ---------- Inspector tabs ----------
const TABS = ['settings', 'document', 'report'];
function selectTab(name) {
  for (const t of TABS) {
    const on = t === name;
    $('ctab-' + t).setAttribute('aria-selected', on);
    $('ctab-' + t).tabIndex = on ? 0 : -1;
    $('cpanel-' + t).hidden = !on;
  }
}
for (const t of TABS) $('ctab-' + t).addEventListener('click', () => selectTab(t));
$('ctab-settings').parentElement.addEventListener('keydown', (e) => {
  const dir = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
  if (!dir) return;
  const open = TABS.filter((t) => !$('ctab-' + t).disabled);
  const now = open.findIndex((t) => $('ctab-' + t).getAttribute('aria-selected') === 'true');
  const next = open[(now + dir + open.length) % open.length];
  selectTab(next);
  $('ctab-' + next).focus();
});

// ---------- Profiles ----------
async function loadProfiles(select) {
  profiles = await call('/api/cmyk/profiles');
  const have = profiles.filter((p) => p.available), missing = profiles.filter((p) => !p.available);
  const wanted = select || $('cmykProfile').value || store.get('profile', 'fogra39');
  $('cmykProfile').innerHTML =
    (have.length ? '' : '<option value="">No CMYK profile found</option>') +
    have.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('') +
    (missing.length ? `<optgroup label="Not installed">${missing.map((p) => `<option disabled>${escapeHtml(p.name)}</option>`).join('')}</optgroup>` : '');
  if (have.some((p) => p.id === wanted)) $('cmykProfile').value = wanted;
  noteProfile();
}
function noteProfile() {
  const p = profiles.find((x) => x.id === $('cmykProfile').value);
  $('cmykProfileNote').textContent = p ? p.note + '.' : 'Add your printer’s ICC profile to continue.';
  refreshButtons();
}
$('cmykProfile').addEventListener('change', () => { store.set('profile', $('cmykProfile').value); noteProfile(); });
$('cmykIcc').addEventListener('click', () => $('cmykIccFile').click());
$('cmykIccFile').addEventListener('change', async () => {
  const file = $('cmykIccFile').files[0];
  $('cmykIccFile').value = '';
  if (!file) return;
  try {
    const p = await upload('/api/cmyk/profiles', file);
    await loadProfiles(p.id);
    staleResult();
    toast(`${p.name} is ready to use.`, 'success');
  } catch (err) { toast(err.message, 'error'); }
});
addEventListener('fc:service', () => {
  if (service.state !== 'ready') return refreshButtons();
  $('cmykLimit').textContent = `Up to ${service.info.limits.pdf_mb} MB. Files are deleted when you remove them.`;
  loadProfiles().catch((err) => toast(err.message, 'error'));
});

// ---------- File ----------
async function reset() {
  run++;
  sending?.abort();
  if (job?.id) call(`/api/cmyk/${job.id}`, { method: 'DELETE' }).catch(() => {});
  job = sending = null;
  page = 1;
  $('cmykWork').hidden = true;
  $('cmykDrop').hidden = false;
  $('cmykOut').value = '';
  viewer.setImage('a', null);
  viewer.setImage('b', null);
  viewer.setPages(1, 1);
  for (const t of ['document', 'report']) { $('ctab-' + t).disabled = true; $('cpanel-' + t).innerHTML = ''; }
  selectTab('settings');
  steps(null);
  fail('');
  refreshButtons();
}

async function openPdf(file) {
  if (service.state !== 'ready') return toast('The processing service is not connected.', 'error');
  if (file.size > service.info.limits.pdf_mb * 1048576) return toast(`${file.name} is larger than the ${service.info.limits.pdf_mb} MB limit.`, 'error');
  await reset();
  const me = ++run;
  job = { name: file.name, size: file.size, busy: true };
  $('cmykDrop').hidden = true;
  $('cmykWork').hidden = false;
  $('cmykName').textContent = file.name;
  $('cmykInfo').textContent = fmtBytes(file.size);
  $('cmykOut').value = file.name.replace(/\.pdf$/i, '') + '-CMYK';
  steps('Uploading');
  refreshButtons();
  try {
    sending = upload('/api/cmyk', file, (done, total) => run === me && steps('Uploading', `${fmtBytes(done)} of ${fmtBytes(total)}`));
    const created = await sending;
    sending = null;
    if (run !== me) return void call(`/api/cmyk/${created.id}`, { method: 'DELETE' }).catch(() => {});
    job.id = created.id;
    const s = await follow(me, (x) => x.state === 'inspected' || x.state === 'failed');
    if (!s) return;
    job.busy = false;
    if (s.state === 'failed') throw new ApiError(s.error);
    job.info = s.result;
    steps(null);
    showDocument();
    await showPage(1);
  } catch (err) {
    if (run !== me) return;
    job.busy = false;
    steps(null);
    fail(err.message);
  }
  refreshButtons();
}

/** Poll until `done` says so. Returns null when the user has moved on. */
async function follow(me, done) {
  for (;;) {
    const s = await call(`/api/cmyk/${job.id}`);
    if (run !== me) return null;
    if (done(s)) return s;
    if (s.stage) steps(s.stage.stage, s.stage.total ? `page ${Math.max(1, s.stage.done)} of ${s.stage.total}` : '');
    await new Promise((r) => setTimeout(r, 350));
    if (run !== me) return null;
  }
}

// ---------- Conversion ----------
$('cmykConvert').addEventListener('click', async () => {
  const me = ++run;
  const options = Object.fromEntries(new FormData(form));
  options.bpc = form.elements.bpc.checked;
  job.busy = true;
  job.report = null;
  fail('');
  steps('Reading colour spaces');
  refreshButtons();
  viewer.setImage('b', null, 'Converting…');
  try {
    await postJson(`/api/cmyk/${job.id}/convert`, options);
    const s = await follow(me, (x) => x.state === 'done' || (x.state === 'inspected' && x.error));
    if (!s) return;
    if (s.error) throw new ApiError(s.error);
    steps('Preparing download');
    job.report = s.report;
    job.busy = false;
    showReport();
    selectTab('report');
    await showPage(page, true);
    steps(null);
    addRecent('cmyk', outName() + '.pdf');
    toast(s.report.ok ? 'Converted. The checks are in the report.' : 'Converted, but some checks need your attention.', s.report.ok ? 'success' : 'error');
  } catch (err) {
    if (run !== me) return;
    job.busy = false;
    steps(null);
    viewer.setImage('b', null);
    fail(err.message);
  }
  refreshButtons();
});

/** Changed settings make the current result out of date, so the button returns to Convert. */
function staleResult() {
  if (job?.report) job.stale = true;
  refreshButtons();
}
form.addEventListener('change', (e) => { if (e.target.id !== 'cmykOut') staleResult(); });
form.addEventListener('submit', (e) => e.preventDefault());

const outName = () => $('cmykOut').value.trim().replace(/\.pdf$/i, '') || (job?.name || 'document').replace(/\.pdf$/i, '') + '-CMYK';
function refreshButtons() {
  const ready = !!job?.report && !job.busy;
  if (job?.busy) job.stale = false;
  $('cmykConvert').disabled = !job?.info || job.busy || !$('cmykProfile').value || service.state !== 'ready';
  $('cmykConvert').textContent = job?.busy && job.info ? 'Converting…' : ready ? 'Convert again' : 'Convert to CMYK';
  const showConvert = !ready || job.stale;
  $('cmykConvert').hidden = !showConvert;
  $('cmykConvert').className = 'btn primary wide';
  $('cmykDownload').hidden = !ready || job.stale;
  if (ready) $('cmykDownload').href = url(`/api/cmyk/${job.id}/download?name=${encodeURIComponent(outName())}`);
  for (const el of form.elements) if (el.id !== 'cmykOut') el.disabled = !!job?.busy;
}
$('cmykOut').addEventListener('input', refreshButtons);

// ---------- Progress and errors ----------
function steps(current, detail = '') {
  const el = $('cmykSteps');
  el.hidden = !current;
  if (!current) return;
  const shown = job?.info ? STEPS.slice(2) : STEPS.slice(0, 3);
  const at = shown.indexOf(current);
  el.innerHTML = shown.map((s, i) => `<li class="${i < at ? 'done' : i === at ? 'now' : ''}"${i === at ? ' aria-current="step"' : ''}>${i < at ? icon('check') : '<i></i>'}<span>${s}${i === at && detail ? ` <small>${detail}</small>` : ''}</span></li>`).join('');
}
function fail(text) {
  $('cmykError').hidden = !text;
  $('cmykError').innerHTML = text ? `${icon('alert')}<span>${escapeHtml(text)}</span>` : '';
}

// ---------- Preview ----------
const previewUrl = (which, n, stamp = '') => url(`/api/cmyk/${job.id}/preview/${which}/${n}?width=${previewWidth}${stamp && '&v=' + stamp}`);

async function showPage(n, force) {
  if (!job?.info) return;
  n = Math.min(job.info.pages, Math.max(1, n));
  const moved = n !== page;
  page = n;
  viewer.setPages(page, job.info.pages);
  if (!service.info?.ghostscript) {
    viewer.setImage('a', null, 'Previews need Ghostscript. Conversion works without it.');
    if (job.report) viewer.setImage('b', null, 'Preview unavailable');
    return;
  }
  if (moved) { previewWidth = 1400; viewer.panes.a.querySelector('img').removeAttribute('src'); viewer.panes.b.querySelector('img').removeAttribute('src'); }
  const size = job.info.sizes.length === 1 ? job.info.sizes[0] : null;
  const a = viewer.setImage('a', previewUrl('before', n));
  const b = job.report ? viewer.setImage('b', previewUrl('after', n, job.report.stamp ??= Date.now())) : null;
  a.then(() => {
    const img = viewer.panes.a.querySelector('img');
    if (n !== page || !img.naturalWidth) return;
    // Show pages at print scale: 100% is 96 CSS pixels per inch.
    const w = size ? (size.width * 96) / 72 : null;
    const width = w || 800;
    viewer.setSize(Math.round(width), Math.round((width * img.naturalHeight) / img.naturalWidth));
  });
  await Promise.all([a, b]);
}
$('cmykViewerPage').addEventListener('change', (e) => { const n = parseInt(e.target.value, 10); if (n) showPage(n); else e.target.value = page; });

let sharpenTimer;
function sharpen(scale) {
  clearTimeout(sharpenTimer);
  if (!job?.info || previewWidth === 2400) return;
  const need = Math.max(viewer.size.w, viewer.size.h) * scale * devicePixelRatio;
  if (need > 1700) sharpenTimer = setTimeout(() => { previewWidth = 2400; showPage(page); }, 300);
}

// ---------- Document and report panels ----------
const mm = (pt) => (pt * 25.4 / 72).toFixed(pt * 25.4 / 72 % 1 < 0.05 || pt * 25.4 / 72 % 1 > 0.95 ? 0 : 1);
const sizeText = (s) => `${mm(s.width)} × ${mm(s.height)} mm`;
const rows = (list) => `<dl class="facts">${list.filter(Boolean).map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
const plural = (n, one, many = one + 's') => `${n.toLocaleString('en')} ${n === 1 ? one : many}`;

function colourTable(info) {
  const order = ['RGB', 'Lab', 'CMYK', 'Spot colour', 'Grayscale', 'Pattern', 'Unknown'];
  const kinds = ['Text', 'Vector graphics', 'Images', 'Gradients'];
  const cols = order.filter((c) => info.colours[c]);
  if (!cols.length) return '<p class="hint">No coloured objects were found.</p>';
  const cell = (k, c) => info.painted.find((p) => p.object === k && p.colour === c)?.count;
  return `<div class="table-wrap"><table><thead><tr><th scope="col">Objects</th>${cols.map((c) => `<th scope="col">${c === 'Spot colour' ? 'Spot' : c === 'Grayscale' ? 'Grey' : c}</th>`).join('')}</tr></thead><tbody>${kinds.map((k) => `<tr><th scope="row">${k === 'Vector graphics' ? 'Vectors' : k}</th>${cols.map((c) => `<td>${cell(k, c)?.toLocaleString('en') ?? '<span class="nil">0</span>'}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}

function showDocument() {
  const i = job.info;
  const loose = i.fonts.filter((f) => !f.embedded);
  const rgb = (i.colours.RGB || 0) + (i.colours.Lab || 0);
  $('cmykInfo').textContent = [fmtBytes(job.size), plural(i.pages, 'page'), i.sizes.length > 1 ? `${i.sizes.length} page sizes` : sizeText(i.sizes[0])].join(' · ');
  $('cpanel-document').innerHTML = `
    <h2>Colour</h2>
    ${colourTable(i)}
    <p class="hint">${rgb ? `${plural(rgb, 'object')} will be converted.` : 'No RGB content was found. Converting will still set the output profile.'} Repeated artwork is counted once.</p>
    ${rows([
      ['Embedded profiles', i.profiles.length ? i.profiles.map(escapeHtml).join('<br>') : 'None. Your “untagged RGB” setting is used.'],
      ['Output intent', i.output_intent ? escapeHtml(i.output_intent) : 'None'],
      ['Spot inks', i.spots.length ? i.spots.map(escapeHtml).join(', ') : 'None'],
      ['Transparency', i.transparency.length ? escapeHtml(i.transparency.join(', ')) : 'None'],
      ['Overprint', i.overprint ? 'Used' : 'Not used'],
    ])}
    <h2>Structure</h2>
    ${rows([
      ['Page size', i.sizes.slice(0, 4).map((s) => sizeText(s) + (i.sizes.length > 1 ? ` (${plural(s.pages, 'page')})` : '')).join('<br>') + (i.sizes.length > 4 ? `<br>and ${i.sizes.length - 4} more` : '')],
      ['Fonts', i.fonts.length ? `${i.fonts.length}, ${loose.length ? `${loose.length} not embedded` : 'all embedded'}` : 'None'],
      ['Images', i.images ? `${i.images}${i.lowest_ppi ? `, lowest ${i.lowest_ppi} ppi` : ''}` : 'None'],
      i.layers && ['Layers', 'Yes'], i.tagged && ['Accessibility tags', 'Yes'], i.forms && ['Form fields', i.forms], i.signed && ['Digital signature', 'Signed'],
      ['PDF version', i.version],
    ])}`;
  $('ctab-document').disabled = false;
  selectTab('document');
}

function showReport() {
  const r = job.report;
  const v = r.after.visual;
  const word = { pass: 'Passed', fail: 'Failed', warn: 'Check' };
  $('cpanel-report').innerHTML = `
    <h2>${r.ok ? 'All integrity checks passed' : 'Some checks failed'}</h2>
    <ul class="checks">${r.checks.map((c) => `<li class="${c.status}">${icon({ pass: 'check', fail: 'fail', warn: 'alert' }[c.status])}<div><strong>${c.name}</strong><span class="sr"> ${word[c.status]}.</span><small>${escapeHtml(c.detail)}</small></div></li>`).join('')}</ul>
    ${r.warnings.length ? `<h2>Worth checking</h2><ul class="notes warn">${r.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join('')}</ul>` : ''}
    <h2>Result</h2>
    ${colourTable(r.after)}
    ${rows([
      ['Output profile', escapeHtml(r.profile)],
      v && ['Colour shift', `Average ΔE ${v.mean_delta_e} over ${plural(v.pages, 'page')}`],
      v && ['Peak ink', `${v.max_ink}%`],
    ])}
    ${v ? '<p class="hint">Some shift is normal: screen colours outside the ink range move to the nearest printable colour.</p>' : ''}
    ${r.notes.length ? `<h2>What else changed</h2><ul class="notes">${r.notes.map((n) => `<li>${escapeHtml(n)}</li>`).join('')}</ul>` : ''}`;
  $('ctab-report').disabled = false;
}

selectTab('settings');
refreshButtons();

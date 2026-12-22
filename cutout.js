// Background Remover workspace. The segmentation model runs in service/cutout.
import { registerTool, wireDrop, toast, addRecent, fmtBytes, icon, escapeHtml, store } from './ui.js';
import { call, run, getFile, maxBytes, service } from './api.js';
import { Viewer } from './viewer.js';
import { makeZip, saveBlob } from './zip.js';

const $ = (id) => document.getElementById(id);
const PREVIEW = 1600;

const items = [];      // { file, state, stage, w, h, thumb, result, png, out, error }
let current = null;
let sending = false;
let method = store.get('cutMethod', 'quality');

const viewer = new Viewer('cutViewer', { labels: ['Original', 'Cut-out'], onPage: (d) => step(d), onScale: sharpen });

registerTool('cutout', { accept: /\.(png|jpe?g|webp)$/i, formats: 'PNG, JPG and WebP', multiple: true, open: addFiles });
wireDrop($('cutDrop'), $('cutFile'), 'cutout');
$('cutAdd').addEventListener('click', () => $('cutFile').click());

const options = () => ({ model: method, refine_edges: $('cutRefine').checked, clean_edges: $('cutClean').checked });

// ---------- Adding files ----------
function addFiles(files) {
  if (service.state !== 'ready') return toast('The processing service is not connected.', 'error');
  const limit = Math.floor(maxBytes('image_mb') / 1048576);
  for (const file of files) {
    if (file.size > limit * 1048576) { toast(`${file.name} is larger than the ${limit} MB limit.`, 'error'); continue; }
    const item = { file, state: 'waiting', options: options() };
    items.push(item);
    makeThumb(item);
    if (!current) select(item);
  }
  $('cutDrop').hidden = items.length > 0;
  $('cutWork').hidden = !items.length;
  drawStrip();
  sendNext();
}

/** One small decoded copy per photo; the full-size original stays on disk until it is zoomed. */
async function makeThumb(item) {
  try {
    const bmp = await createImageBitmap(item.file);
    item.w = bmp.width; item.h = bmp.height;
    const k = Math.min(1, PREVIEW / Math.max(bmp.width, bmp.height));
    const c = document.createElement('canvas');
    c.width = Math.max(1, Math.round(bmp.width * k)); c.height = Math.max(1, Math.round(bmp.height * k));
    const ctx = c.getContext('2d');
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(bmp, 0, 0, c.width, c.height);
    bmp.close();
    const blob = await new Promise((r) => c.toBlob(r, /png|webp/i.test(item.file.type) ? 'image/png' : 'image/jpeg', 0.92));
    if (item.gone) return;
    item.thumb = URL.createObjectURL(blob);
  } catch {
    item.thumb = null;
    if (!item.error) { item.state = 'failed'; item.error = 'This file is not a readable image.'; }
  }
  drawStrip();
  if (item === current) show();
}

/** One photo at a time: upload, process, fetch the PNG, then let the server delete its copy. */
async function sendNext() {
  if (sending) return;
  sending = true;
  let item;
  while ((item = items.find((i) => i.state === 'waiting'))) {
    const i = item;
    i.state = 'uploading';
    i.task = {};
    draw(i);
    let id = null;
    try {
      const s = await run(`/api/cutout?${new URLSearchParams(i.options)}`, {
        file: i.file, task: i.task,
        onUpload: (d, t) => { i.stage = `Uploading, ${fmtBytes(d)} of ${fmtBytes(t)}`; draw(i); },
        onStatus: (x) => {
          id = x.id;
          const t = x.stage;
          i.stage = t ? t.stage + (t.total ? `, ${fmtBytes(t.done)} of ${fmtBytes(t.total)}` : '') : null;
          if (x.state === 'queued' || x.state === 'working') i.state = x.state;
          draw(i);
        },
      });
      id = s.id;
      if (s.state === 'failed') throw new Error(s.error);
      i.stage = 'Fetching the result';
      draw(i);
      const blob = await getFile(`/api/cutout/${id}/download`);
      if (!i.gone) {
        if (i.out) URL.revokeObjectURL(i.out);
        Object.assign(i, { state: 'done', stage: null, result: s.result, png: blob, out: URL.createObjectURL(blob) });
        addRecent('cutout', outName(i));
        if (s.result.warning) toast(`${i.file.name}: ${s.result.warning}`, 'error');
      }
    } catch (err) {
      if (!i.gone) Object.assign(i, { state: 'failed', stage: null, error: err.message });
    }
    if (id) call(`/api/cutout/${id}`, { method: 'DELETE' }).catch(() => {});
    if (!i.gone) draw(i);
  }
  sending = false;
}

// ---------- Current photo ----------
const outName = (item) => item.file.name.replace(/\.[^.]+$/, '') + '-no-background.png';
const shortState = (i) => ({ waiting: 'Waiting', uploading: 'Uploading', queued: 'In queue', working: 'Working', done: 'Done', failed: 'Failed' }[i.state]);

function select(item) {
  current = item;
  viewer.shownA = undefined;
  viewer.panes.a.querySelector('img').removeAttribute('src');
  viewer.panes.b.querySelector('img').removeAttribute('src');
  show();
  drawStrip();
}
function step(d) {
  const next = items[items.indexOf(current) + d];
  if (next) select(next);
}

function show() {
  const i = current;
  if (!i) return;
  $('cutName').textContent = i.file.name;
  const w = i.result?.width || i.w, h = i.result?.height || i.h;
  const bits = [w && `${w} × ${h} px`, fmtBytes(i.file.size)];
  $('cutInfo').textContent = i.state === 'failed' ? i.error : [...bits, i.state === 'done' ? `PNG ${fmtBytes(i.result.bytes)}` : i.stage || shortState(i)].filter(Boolean).join(' · ');
  $('cutInfo').classList.toggle('err', i.state === 'failed');
  if (w) viewer.setSize(w, h);
  const original = i.full ? (i.fullUrl ??= URL.createObjectURL(i.file)) : i.thumb;
  if (original !== viewer.shownA) { viewer.shownA = original; viewer.setImage('a', original, original === null ? 'No preview' : ''); }
  if (i.state === 'done') {
    const src = i.out;
    if (viewer.panes.b.dataset.src !== src || !viewer.panes.b.querySelector('img').src) { viewer.panes.b.dataset.src = src; viewer.setImage('b', src); }
  } else {
    viewer.panes.b.dataset.src = '';
    viewer.setImage('b', null, i.state === 'failed' ? 'No result' : (i.stage || shortState(i)).replace(/,.*/, '') + '…');
  }
  const a = $('cutDownload'), ready = i.state === 'done';
  a.classList.toggle('disabled', !ready);
  a.setAttribute('aria-disabled', !ready);
  if (ready) { a.href = i.out; a.download = outName(i); } else a.removeAttribute('href');
  $('cutRerun').disabled = !(i.thumb && (ready || i.state === 'failed'));
}

/** Past the preview's own resolution, switch to the full-size files. */
let timer;
function sharpen(scale) {
  clearTimeout(timer);
  const i = current;
  if (!i || i.full || i.state !== 'done' || Math.max(i.result.width, i.result.height) <= PREVIEW) return;
  if (viewer.size.w * scale * devicePixelRatio > PREVIEW * (viewer.size.w / Math.max(viewer.size.w, viewer.size.h)) * 1.15) {
    timer = setTimeout(() => { if (current === i && !i.full) { i.full = true; show(); } }, 250);
  }
}

// ---------- Strip ----------
function draw(item) {
  drawStrip();
  if (item === current) show();
}
function drawStrip() {
  const strip = $('cutStrip');
  items.forEach((i, n) => {
    if (!i.el) {
      i.el = document.createElement('div');
      i.el.className = 'cell';
      i.el.innerHTML = `<button role="option"><span class="cell-img"></span><span class="cell-state"></span></button><button class="btn icon cell-x">${icon('close')}</button>`;
      i.el.querySelector('[role=option]').onclick = () => select(i);
      const x = i.el.querySelector('.cell-x');
      x.setAttribute('aria-label', `Remove ${i.file.name}`);
      x.onclick = () => remove(i);
      strip.append(i.el);
    }
    const b = i.el.querySelector('[role=option]');
    b.title = i.file.name;
    b.setAttribute('aria-label', `${i.file.name}, ${shortState(i)}`);
    b.setAttribute('aria-selected', i === current);
    i.el.dataset.state = i.state;
    i.el.querySelector('.cell-state').textContent = shortState(i);
    if (i.thumb && !i.el.dataset.thumb) { i.el.dataset.thumb = 1; i.el.querySelector('.cell-img').style.backgroundImage = `url("${i.thumb}")`; }
    i.el.style.order = n;
  });
  const done = items.filter((i) => i.state === 'done').length;
  $('cutZip').hidden = items.length < 2;
  $('cutZip').disabled = !done || zipping;
  if (!zipping) $('cutZip').textContent = `Download all ${done} (.zip)`;
}

function remove(item) {
  item.gone = true;
  item.task?.abort?.();
  if (item.out) URL.revokeObjectURL(item.out);
  if (item.thumb) URL.revokeObjectURL(item.thumb);
  if (item.fullUrl) URL.revokeObjectURL(item.fullUrl);
  item.el.remove();
  const n = items.indexOf(item);
  items.splice(n, 1);
  if (item === current) {
    current = null;
    if (items.length) select(items[Math.min(n, items.length - 1)]);
  }
  if (!items.length) {
    $('cutDrop').hidden = false;
    $('cutWork').hidden = true;
    $('cutRerun').disabled = true;
    $('cutDownload').classList.add('disabled');
    $('cutDownload').setAttribute('aria-disabled', true);
    $('cutDownload').removeAttribute('href');
    viewer.setImage('a', null);
    viewer.setImage('b', null);
  }
  drawStrip();
}

// ---------- Inspector ----------
$('cutRerun').addEventListener('click', () => {
  Object.assign(current, { state: 'waiting', stage: null, error: null, options: options() });
  draw(current);
  sendNext();
});

function drawModels() {
  const list = service.info?.models || [];
  if (list.length && !list.some((m) => m.id === method)) method = list[0].id;
  $('cutFewer').hidden = !list.length || list.some((m) => m.id === 'quality');
  $('cutModels').innerHTML = list.map((m) => `<label class="choice"><input type="radio" name="cutModel" value="${m.id}"${m.id === method ? ' checked' : ''}><span><strong>${escapeHtml(m.name)}</strong><small>${escapeHtml(m.note)}${m.installed ? '' : ` Downloads ${m.size_mb} MB on first use.`}</small></span></label>`).join('');
}
$('cutModels').addEventListener('change', (e) => { method = e.target.value; store.set('cutMethod', method); });
addEventListener('fc:service', () => {
  if (service.state !== 'ready') return;
  const { image_mp } = service.info.limits;
  const image_mb = Math.floor(maxBytes('image_mb') / 1048576);
  $('cutLimit').textContent = `PNG, JPG and WebP, up to ${image_mb} MB or ${image_mp} megapixels each.`;
  drawModels();
});

function setBackground(value, chosen) {
  $('cutViewer').style.setProperty('--behind', value || '');
  $('cutViewer').classList.toggle('checkered', !value);
  for (const s of $('cutBg').querySelectorAll('[role=radio]')) s.setAttribute('aria-checked', s === chosen);
  $('cutColour').parentElement.classList.toggle('on', chosen === $('cutColour'));
}
$('cutBg').addEventListener('click', (e) => { const s = e.target.closest('[role=radio]'); if (s) setBackground(s.dataset.bg, s); });
for (const t of ['input', 'click']) $('cutColour').addEventListener(t, () => setBackground($('cutColour').value, $('cutColour')));
setBackground('', $('cutBg').querySelector('[data-bg=""]'));

let zipping = false;
$('cutZip').addEventListener('click', async () => {
  const ready = items.filter((i) => i.state === 'done');
  zipping = true;
  $('cutZip').disabled = true;
  try {
    $('cutZip').textContent = 'Building the zip…';
    const files = ready.map((i) => ({ name: outName(i), blob: i.png }));
    saveBlob(await makeZip(files), 'no-background.zip');
  } catch (err) { toast(err.message, 'error'); }
  zipping = false;
  drawStrip();
});

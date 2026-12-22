import * as pdfjsLib from './lib/pdfjs/pdf.min.mjs';
import { makeZip, saveBlob } from './zip.js';
import { registerTool, askPassword, addRecent, fmtBytes } from './ui.js';

const BASE = new URL('./lib/pdfjs/', import.meta.url).href;
pdfjsLib.GlobalWorkerOptions.workerSrc = BASE + 'pdf.worker.min.mjs';

const MAX_SIDE = 16000;          // browsers refuse canvases much larger than this
const MAX_AREA = 120_000_000;    // ~120 MP keeps memory sane on phones/Safari
const THUMB_WIDTH = 280;

const $ = (id) => document.getElementById(id);
const els = {
  drop: $('pdfDrop'), file: $('pdfFile'), status: $('pdfStatus'), controls: $('pdfControls'),
  name: $('pdfName'), info: $('pdfInfo'), close: $('pdfClose'), dpi: $('pdfDpi'), pages: $('pdfPages'),
  selAll: $('pdfSelAll'), selNone: $('pdfSelNone'), progress: $('pdfProgress'),
  dlSel: $('pdfDlSel'), dlAll: $('pdfDlAll'), grid: $('pdfGrid'), tpl: $('pageTpl'),
};

let doc = null;          // PDFDocumentProxy
let baseName = '';
let cards = [];          // index = pageNumber - 1
let selected = new Set();
let busy = false;
let thumbObserver = null;
let thumbQueue = Promise.resolve();

// ---------- File input ----------
els.drop.addEventListener('click', () => els.file.click());
els.drop.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); els.file.click(); } });
els.file.addEventListener('change', () => { if (els.file.files[0]) openPdf(els.file.files[0]); els.file.value = ''; });
['dragenter', 'dragover'].forEach((t) => els.drop.addEventListener(t, (e) => { e.preventDefault(); els.drop.classList.add('over'); }));
['dragleave', 'drop'].forEach((t) => els.drop.addEventListener(t, (e) => { e.preventDefault(); els.drop.classList.remove('over'); }));
// Dropped files arrive through the page-wide handler in shell.js.
registerTool('pdf', { accept: /\.pdf$/i, formats: 'PDF', multiple: false, open: (files) => openPdf(files[0]) });
els.close.addEventListener('click', reset);

function setStatus(text, isErr = false) {
  els.status.hidden = !text;
  els.status.textContent = text || '';
  els.status.className = 'status' + (isErr ? ' err' : '');
}

async function reset() {
  thumbObserver?.disconnect();
  if (doc) { const d = doc; doc = null; await d.destroy().catch(() => {}); }
  cards = []; selected = new Set();
  els.grid.innerHTML = '';
  els.pages.value = ''; els.pages.classList.remove('bad');
  els.controls.hidden = true;
  els.drop.hidden = false;
  els.progress.textContent = '';
  setStatus('');
}

async function openPdf(file) {
  if (!/\.pdf$/i.test(file.name) && file.type !== 'application/pdf') {
    setStatus(`"${file.name}" is not a PDF file.`, true);
    return;
  }
  await reset();
  setStatus(`Opening ${file.name}…`);
  try {
    const data = new Uint8Array(await file.arrayBuffer());
    const task = pdfjsLib.getDocument({
      data,
      cMapUrl: BASE + 'cmaps/', cMapPacked: true,
      standardFontDataUrl: BASE + 'standard_fonts/',
      wasmUrl: BASE + 'wasm/',
      iccUrl: BASE + 'iccs/',
    });
    task.onPassword = async (update, reason) => {
      const msg = reason === pdfjsLib.PasswordResponses.INCORRECT_PASSWORD
        ? 'That password did not work. Try again.'
        : `${file.name} is password protected.`;
      const pw = await askPassword(msg);
      if (pw === null) task.destroy(); else update(pw);
    };
    doc = await task.promise;
  } catch (err) {
    console.error(err);
    const msg = err?.name === 'PasswordException' ? 'Password required — PDF not opened.'
      : err?.name === 'InvalidPDFException' ? 'This file is damaged or not a valid PDF.'
      : 'Could not open PDF: ' + (err?.message || err);
    setStatus(msg, true);
    return;
  }

  baseName = file.name.replace(/\.pdf$/i, '');
  const n = doc.numPages;
  els.name.textContent = file.name;
  els.info.textContent = `${n} page${n === 1 ? '' : 's'} · ${fmtBytes(file.size)}`;
  els.dlAll.textContent = `Download all pages (${n})`;
  els.drop.hidden = true;
  els.controls.hidden = false;
  setStatus('');
  buildGrid(n);
  updateSelectionUI();
}

// ---------- Page grid + lazy thumbnails ----------
function buildGrid(n) {
  thumbObserver = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      thumbObserver.unobserve(e.target);
      const num = +e.target.dataset.page;
      thumbQueue = thumbQueue.then(() => renderThumb(num)).catch(() => {});
    }
  }, { rootMargin: '400px' });

  const frag = document.createDocumentFragment();
  for (let i = 1; i <= n; i++) {
    const card = els.tpl.content.firstElementChild.cloneNode(true);
    card.dataset.page = i;
    card.querySelector('.page-label').textContent = i;
    const check = card.querySelector('.page-check');
    check.setAttribute('aria-label', `Select page ${i}`);
    check.addEventListener('change', () => {
      check.checked ? selected.add(i) : selected.delete(i);
      updateSelectionUI(true);
    });
    const dl = card.querySelector('.page-dl');
    dl.title = `Download page ${i} as ${i}.png`;
    dl.addEventListener('click', () => downloadPages([i]));
    cards.push(card);
    frag.appendChild(card);
    thumbObserver.observe(card);
  }
  els.grid.appendChild(frag);
}

async function renderThumb(num) {
  if (!doc) return;
  const myDoc = doc;
  const page = await myDoc.getPage(num);
  const vp1 = page.getViewport({ scale: 1 });
  const viewport = page.getViewport({ scale: THUMB_WIDTH / vp1.width });
  const canvas = cards[num - 1]?.querySelector('canvas');
  if (!canvas || myDoc !== doc) return;
  canvas.width = Math.ceil(viewport.width);
  canvas.height = Math.ceil(viewport.height);
  await page.render({ canvas, canvasContext: canvas.getContext('2d'), viewport }).promise;
  page.cleanup();
}

// ---------- Selection (checkboxes <-> "1, 3, 5-8" text) ----------
els.pages.addEventListener('input', () => {
  const parsed = parseRanges(els.pages.value, doc?.numPages || 0);
  els.pages.classList.toggle('bad', parsed === null);
  if (parsed === null) return;
  selected = parsed;
  updateSelectionUI(false);
});
els.pages.addEventListener('blur', () => { if (!els.pages.classList.contains('bad')) els.pages.value = formatRanges(selected); });
els.selAll.addEventListener('click', (e) => {
  e.preventDefault();
  if (!doc) return;
  selected = new Set(Array.from({ length: doc.numPages }, (_, i) => i + 1));
  updateSelectionUI(true);
});
els.selNone.addEventListener('click', (e) => { e.preventDefault(); selected = new Set(); updateSelectionUI(true); });

function updateSelectionUI(syncText) {
  cards.forEach((card, idx) => {
    const on = selected.has(idx + 1);
    card.classList.toggle('sel', on);
    card.querySelector('.page-check').checked = on;
  });
  if (syncText) { els.pages.value = formatRanges(selected); els.pages.classList.remove('bad'); }
  const c = selected.size;
  els.dlSel.textContent = c ? `Download selected (${c})` : 'Download selected';
  els.dlSel.disabled = busy || c === 0;
  els.dlAll.disabled = busy;
}

/** "1, 3, 5-8" -> Set{1,3,5,6,7,8}; null if invalid. */
function parseRanges(text, max) {
  const out = new Set();
  const t = text.trim();
  if (!t) return out;
  for (const part of t.split(/[,;\s]+/).filter(Boolean)) {
    const m = part.match(/^(\d+)(?:-(\d+))?$/);
    if (!m) return null;
    let a = +m[1], b = m[2] ? +m[2] : a;
    if (a > b) [a, b] = [b, a];
    if (a < 1 || b > max) return null;
    for (let i = a; i <= b; i++) out.add(i);
  }
  return out;
}

function formatRanges(set) {
  const nums = [...set].sort((a, b) => a - b);
  const parts = [];
  for (let i = 0; i < nums.length; i++) {
    let j = i;
    while (j + 1 < nums.length && nums[j + 1] === nums[j] + 1) j++;
    parts.push(j > i ? `${nums[i]}-${nums[j]}` : `${nums[i]}`);
    i = j;
  }
  return parts.join(', ');
}

// ---------- Download ----------
els.dlSel.addEventListener('click', () => downloadPages([...selected].sort((a, b) => a - b)));
els.dlAll.addEventListener('click', () => doc && downloadPages(Array.from({ length: doc.numPages }, (_, i) => i + 1)));

async function renderPagePng(num) {
  const page = await doc.getPage(num);
  let scale = +els.dpi.value / 72;
  const vp1 = page.getViewport({ scale: 1 });
  const fit = Math.min(MAX_SIDE / (vp1.width * scale), MAX_SIDE / (vp1.height * scale),
                       Math.sqrt(MAX_AREA / (vp1.width * vp1.height * scale * scale)), 1);
  scale *= fit;
  const viewport = page.getViewport({ scale });
  const canvas = document.createElement('canvas');
  canvas.width = Math.floor(viewport.width);
  canvas.height = Math.floor(viewport.height);
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#fff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  await page.render({ canvas, canvasContext: ctx, viewport }).promise;
  page.cleanup();
  const blob = await new Promise((res, rej) => canvas.toBlob((b) => (b ? res(b) : rej(new Error('PNG encoding failed'))), 'image/png'));
  canvas.width = canvas.height = 0; // free memory early
  return blob;
}

async function downloadPages(nums) {
  if (!doc || busy || !nums.length) return;
  busy = true;
  updateSelectionUI(false);
  try {
    if (nums.length === 1) {
      els.progress.textContent = `Rendering page ${nums[0]}…`;
      saveBlob(await renderPagePng(nums[0]), `${nums[0]}.png`);
    } else {
      const files = [];
      for (let k = 0; k < nums.length; k++) {
        els.progress.textContent = `Rendering page ${nums[k]} (${k + 1} of ${nums.length})…`;
        files.push({ name: `${nums[k]}.png`, blob: await renderPagePng(nums[k]) });
      }
      els.progress.textContent = 'Building zip…';
      const all = nums.length === doc.numPages;
      saveBlob(await makeZip(files), `${baseName}-${all ? 'all-pages' : 'pages'}.zip`);
    }
    els.progress.textContent = nums.length === 1 ? `Saved ${nums[0]}.png` : `Saved ${nums.length} pages as a zip`;
    addRecent('pdf', `${baseName}.pdf`);
  } catch (err) {
    console.error(err);
    els.progress.textContent = 'Failed: ' + (err?.message || err);
  } finally {
    busy = false;
    updateSelectionUI(false);
  }
}

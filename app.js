import LibRaw from './lib/index.js';
import { makeZip, saveBlob } from './zip.js';

const $ = (id) => document.getElementById(id);
const els = {
  mode: $('mode'), modeHint: $('modeHint'), quality: $('quality'), qualityOut: $('qualityOut'),
  maxSize: $('maxSize'), wb: $('wb'), bright: $('bright'), brightOut: $('brightOut'), half: $('half'),
  drop: $('drop'), file: $('file'), list: $('list'), toolbar: $('toolbar'), summary: $('summary'),
  zip: $('zip'), clear: $('clear'), tpl: $('itemTpl'),
};

const HINTS = {
  full: 'Develops the sensor data with LibRaw: full resolution, camera white balance.',
  preview: 'Extracts the JPEG the camera stored inside the ARW. Very fast; size depends on the camera model.',
};

const jobs = [];      // { file, el, status, blob, outName }
let running = false;

// ---------- UI wiring ----------
function syncMode() {
  document.body.classList.toggle('mode-preview', els.mode.value === 'preview');
  els.modeHint.textContent = HINTS[els.mode.value];
}
els.mode.addEventListener('change', syncMode);
els.quality.addEventListener('input', () => (els.qualityOut.textContent = els.quality.value));
els.bright.addEventListener('input', () => (els.brightOut.textContent = (+els.bright.value).toFixed(1)));
syncMode();

els.drop.addEventListener('click', () => els.file.click());
els.drop.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); els.file.click(); } });
els.file.addEventListener('change', () => { addFiles(els.file.files); els.file.value = ''; });
['dragenter', 'dragover'].forEach((t) => els.drop.addEventListener(t, (e) => { e.preventDefault(); els.drop.classList.add('over'); }));
['dragleave', 'drop'].forEach((t) => els.drop.addEventListener(t, (e) => { e.preventDefault(); els.drop.classList.remove('over'); }));
els.drop.addEventListener('drop', (e) => addFiles(e.dataTransfer.files));
// Allow dropping anywhere on the page
window.addEventListener('dragover', (e) => e.preventDefault());
window.addEventListener('drop', (e) => { e.preventDefault(); if (e.target !== els.drop && !els.drop.contains(e.target)) addFiles(e.dataTransfer.files); });

els.clear.addEventListener('click', () => {
  for (let i = jobs.length - 1; i >= 0; i--) {
    if (jobs[i].status === 'working') continue;
    if (jobs[i].url) URL.revokeObjectURL(jobs[i].url);
    jobs[i].el.remove();
    jobs.splice(i, 1);
  }
  updateSummary();
});
els.zip.addEventListener('click', downloadZip);

function addFiles(fileList) {
  const files = [...fileList].filter((f) => /\.(arw|srf|sr2)$/i.test(f.name));
  const skipped = fileList.length - files.length;
  if (skipped) alert(`${skipped} file(s) skipped — only Sony .ARW / .SRF / .SR2 files are supported.`);
  for (const file of files) {
    const el = els.tpl.content.firstElementChild.cloneNode(true);
    el.classList.add('queued');
    el.querySelector('.name').textContent = file.name;
    el.querySelector('.info').textContent = `${fmtBytes(file.size)} · queued`;
    els.list.appendChild(el);
    jobs.push({ file, el, status: 'queued' });
  }
  updateSummary();
  runQueue();
}

function updateSummary() {
  els.toolbar.hidden = jobs.length === 0;
  const done = jobs.filter((j) => j.status === 'done').length;
  const failed = jobs.filter((j) => j.status === 'failed').length;
  els.summary.textContent = `${done} of ${jobs.length} converted` + (failed ? ` · ${failed} failed` : '');
  els.zip.disabled = done === 0 || running;
}

function setInfo(job, text, cls = '') {
  const info = job.el.querySelector('.info');
  info.textContent = text;
  info.className = 'info ' + cls;
}
function setProgress(job, pct) { job.el.querySelector('.bar div').style.width = pct + '%'; }

// ---------- Queue ----------
async function runQueue() {
  if (running) return;
  running = true;
  updateSummary();
  let job;
  while ((job = jobs.find((j) => j.status === 'queued'))) {
    job.status = 'working';
    job.el.classList.remove('queued');
    const t0 = performance.now();
    try {
      const opts = readOptions();
      const result = await convert(job, opts);
      job.blob = result.blob;
      job.outName = job.file.name.replace(/\.[^.]+$/, '') + '.jpg';
      job.url = URL.createObjectURL(result.blob);
      job.status = 'done';
      job.el.classList.add('done');
      const secs = ((performance.now() - t0) / 1000).toFixed(1);
      setInfo(job, `${result.width}×${result.height} · ${fmtBytes(result.blob.size)} · ${secs}s` + (result.note ? ` · ${result.note}` : ''), result.note ? '' : 'ok');
      job.el.querySelector('.thumb').innerHTML = `<img alt="" src="${job.url}">`;
      const a = job.el.querySelector('.dl');
      a.href = job.url; a.download = job.outName; a.hidden = false;
    } catch (err) {
      console.error(err);
      job.status = 'failed';
      job.el.classList.add('failed');
      job.el.querySelector('.thumb').textContent = '✕';
      setInfo(job, 'Failed: ' + (err?.message || err), 'err');
    }
    updateSummary();
  }
  running = false;
  updateSummary();
}

function readOptions() {
  return {
    mode: els.mode.value,
    quality: +els.quality.value / 100,
    maxSize: +els.maxSize.value,
    wb: els.wb.value,
    bright: +els.bright.value,
    half: els.half.checked,
  };
}

// ---------- Conversion ----------
async function convert(job, opts) {
  setInfo(job, 'Reading file…'); setProgress(job, 10);
  const buf = await job.file.arrayBuffer();

  if (opts.mode === 'full') {
    try {
      return await convertFull(job, buf, opts);
    } catch (err) {
      console.warn('LibRaw decode failed, falling back to embedded preview', err);
      const r = await convertPreview(job, buf, opts);
      r.note = 'RAW decode failed — used embedded preview';
      return r;
    }
  }
  return convertPreview(job, buf, opts);
}

async function convertFull(job, buf, opts) {
  setInfo(job, 'Decoding RAW data (this can take a while)…'); setProgress(job, 30);
  const raw = new LibRaw();
  try {
    await raw.open(new Uint8Array(buf), {
      useCameraWb: opts.wb === 'camera',
      useAutoWb: opts.wb === 'auto',
      bright: opts.bright,
      halfSize: opts.half,
      outputBps: 8,
      outputColor: 1, // sRGB
      userQual: 3,    // AHD demosaic
    });
    setProgress(job, 60);
    const img = await raw.imageData();
    if (!img || !img.data) throw new Error('No image data returned');
    setInfo(job, 'Encoding JPEG…'); setProgress(job, 80);

    const { width, height, colors } = img;
    const src = img.data;
    const rgba = new Uint8ClampedArray(width * height * 4);
    if (colors === 3) {
      for (let i = 0, j = 0, n = width * height; i < n; i++, j += 3) {
        const k = i * 4;
        rgba[k] = src[j]; rgba[k + 1] = src[j + 1]; rgba[k + 2] = src[j + 2]; rgba[k + 3] = 255;
      }
    } else if (colors === 1) {
      for (let i = 0, n = width * height; i < n; i++) {
        const k = i * 4, v = src[i];
        rgba[k] = rgba[k + 1] = rgba[k + 2] = v; rgba[k + 3] = 255;
      }
    } else {
      throw new Error(`Unsupported channel count: ${colors}`);
    }
    const full = new OffscreenCanvas(width, height);
    full.getContext('2d').putImageData(new ImageData(rgba, width, height), 0, 0);
    return encode(full, width, height, 1, opts);
  } finally {
    raw.dispose();
  }
}

async function convertPreview(job, buf, opts) {
  setInfo(job, 'Extracting embedded JPEG…'); setProgress(job, 40);
  const { jpeg, orientation } = extractEmbeddedJpeg(buf);
  const bmp = await createImageBitmap(new Blob([jpeg], { type: 'image/jpeg' }), { imageOrientation: 'none' });
  setInfo(job, 'Encoding JPEG…'); setProgress(job, 80);
  try {
    return await encode(bmp, bmp.width, bmp.height, orientation, opts);
  } finally {
    bmp.close();
  }
}

/** Draws source (with EXIF-style orientation + optional downscale) and encodes JPEG. */
async function encode(source, sw, sh, orientation, opts) {
  const swap = orientation >= 5 && orientation <= 8;
  let ow = swap ? sh : sw, oh = swap ? sw : sh;
  if (opts.maxSize && Math.max(ow, oh) > opts.maxSize) {
    const s = opts.maxSize / Math.max(ow, oh);
    ow = Math.round(ow * s); oh = Math.round(oh * s);
  }
  const dw = swap ? oh : ow, dh = swap ? ow : oh; // drawn size before rotation
  const canvas = new OffscreenCanvas(ow, oh);
  const ctx = canvas.getContext('2d');
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  switch (orientation) {
    case 2: ctx.setTransform(-1, 0, 0, 1, ow, 0); break;
    case 3: ctx.setTransform(-1, 0, 0, -1, ow, oh); break;
    case 4: ctx.setTransform(1, 0, 0, -1, 0, oh); break;
    case 5: ctx.setTransform(0, 1, 1, 0, 0, 0); break;
    case 6: ctx.setTransform(0, 1, -1, 0, ow, 0); break;
    case 7: ctx.setTransform(0, -1, -1, 0, ow, oh); break;
    case 8: ctx.setTransform(0, -1, 1, 0, 0, oh); break;
  }
  ctx.drawImage(source, 0, 0, dw, dh);
  const blob = await canvas.convertToBlob({ type: 'image/jpeg', quality: opts.quality });
  return { blob, width: ow, height: oh };
}

// ---------- ARW (TIFF) parsing: find the largest embedded JPEG ----------
function extractEmbeddedJpeg(buf) {
  const dv = new DataView(buf);
  const bo = dv.getUint16(0);
  if (bo !== 0x4949 && bo !== 0x4d4d) throw new Error('Not a TIFF-based RAW file');
  const le = bo === 0x4949;
  const u16 = (o) => dv.getUint16(o, le);
  const u32 = (o) => dv.getUint32(o, le);
  if (u16(2) !== 42) throw new Error('Invalid TIFF header');

  const candidates = [];
  const seen = new Set();
  let orientation = 1;

  const readValues = (entry) => {
    const type = u16(entry + 2), count = u32(entry + 4);
    const size = { 3: 2, 4: 4, 13: 4 }[type] || 0;
    if (!size) return [];
    const off = count * size <= 4 ? entry + 8 : u32(entry + 8);
    const out = [];
    for (let i = 0; i < count && off + i * size + size <= buf.byteLength; i++) {
      out.push(size === 2 ? u16(off + i * 2) : u32(off + i * 4));
    }
    return out;
  };

  const walk = (ifd, depth, isRoot) => {
    while (ifd && ifd + 2 <= buf.byteLength && !seen.has(ifd) && depth < 8) {
      seen.add(ifd);
      const n = u16(ifd);
      if (ifd + 2 + n * 12 + 4 > buf.byteLength) return;
      let jOff = 0, jLen = 0, comp = 0, stripOff = 0, stripLen = 0;
      const subs = [];
      for (let i = 0; i < n; i++) {
        const e = ifd + 2 + i * 12;
        const tag = u16(e);
        if (tag === 0x0201) jOff = readValues(e)[0];
        else if (tag === 0x0202) jLen = readValues(e)[0];
        else if (tag === 0x0103) comp = readValues(e)[0];
        else if (tag === 0x0111) stripOff = readValues(e)[0];
        else if (tag === 0x0117) stripLen = readValues(e)[0];
        else if (tag === 0x0112 && isRoot) orientation = readValues(e)[0] || 1;
        else if (tag === 0x014a || tag === 0x8769) subs.push(...readValues(e));
      }
      if (jOff && jLen) candidates.push([jOff, jLen]);
      if ((comp === 6 || comp === 7) && stripOff && stripLen) candidates.push([stripOff, stripLen]);
      subs.forEach((s) => walk(s, depth + 1, false));
      ifd = u32(ifd + 2 + n * 12);
      isRoot = false;
    }
  };
  walk(u32(4), 0, true);

  const valid = candidates
    .filter(([o, l]) => o + l <= buf.byteLength && dv.getUint16(o) === 0xffd8)
    .sort((a, b) => b[1] - a[1]);
  if (!valid.length) throw new Error('No embedded JPEG preview found');
  const [off, len] = valid[0];
  return { jpeg: new Uint8Array(buf, off, len), orientation: orientation >= 1 && orientation <= 8 ? orientation : 1 };
}

// ---------- ZIP download ----------
async function downloadZip() {
  const done = jobs.filter((j) => j.status === 'done');
  if (!done.length) return;
  els.zip.disabled = true;
  const prevLabel = els.zip.textContent;
  els.zip.textContent = 'Building zip…';
  try {
    const zip = await makeZip(done.map((j) => ({ name: j.outName, blob: j.blob })));
    saveBlob(zip, 'converted-jpgs.zip');
  } finally {
    els.zip.textContent = prevLabel;
    updateSummary();
  }
}

function fmtBytes(b) {
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(0) + ' KB';
  return (b / 1048576).toFixed(1) + ' MB';
}

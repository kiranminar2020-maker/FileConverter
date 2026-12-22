// Before/after image viewer with shared pan and zoom. Used by RGB to CMYK and Background Remover.
import { icon } from './ui.js';

const MODES = [['split', 'Side by side'], ['slider', 'Slider'], ['a', 'Original'], ['b', 'Result']];
const MIN = 0.02, MAX = 16;

export class Viewer {
  /** labels: names for the two images. onPage(±1): Page Up/Down and pager buttons. */
  constructor(id, { labels, onPage, onScale } = {}) {
    this.el = document.getElementById(id);
    this.bar = document.getElementById(id + 'Bar');
    this.labels = labels;
    this.onScale = onScale;
    this.size = { w: 1, h: 1 };
    this.x = this.y = 0;
    this.scale = 1;
    this.fitted = true;
    this.mode = 'split';
    this.hasB = false;
    this.cut = 0.5;

    this.el.innerHTML = ['a', 'b'].map((k, i) => `<figure class="pane" data-pane="${k}"><div class="sheet"><img alt="${labels[i]}" draggable="false"></div><figcaption>${labels[i]}</figcaption><div class="pane-msg"></div></figure>`).join('') +
      `<div class="wipe" role="slider" tabindex="0" aria-label="Comparison position" aria-valuemin="0" aria-valuemax="100" hidden><span>${icon('left')}${icon('right')}</span></div>`;
    this.panes = { a: this.el.querySelector('[data-pane=a]'), b: this.el.querySelector('[data-pane=b]') };
    this.wipe = this.el.querySelector('.wipe');

    const seg = this.bar.querySelector('.seg');
    seg.innerHTML = MODES.map(([m, t]) => `<button type="button" data-mode="${m}">${m === 'a' ? labels[0] : m === 'b' ? labels[1] : t}</button>`).join('');
    seg.addEventListener('click', (e) => { const m = e.target.dataset?.mode; if (m) this.setMode(m); });
    this.bar.querySelector('.zoom').addEventListener('click', (e) => {
      const z = e.target.closest('[data-zoom]')?.dataset.zoom;
      if (z === 'fit') this.fit(); else if (z) this.zoomBy(z === 'in' ? 1.25 : 0.8);
    });
    this.bar.querySelector('[data-prev]')?.addEventListener('click', () => onPage?.(-1));
    this.bar.querySelector('[data-next]')?.addEventListener('click', () => onPage?.(1));

    this.el.addEventListener('wheel', (e) => {
      e.preventDefault();
      if (e.ctrlKey || !e.shiftKey) this.zoomBy(Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0015)), this.point(e));
      else this.move(-e.deltaY, 0);
    }, { passive: false });
    this.pointers = new Map();
    this.el.addEventListener('pointerdown', (e) => this.down(e));
    this.el.addEventListener('pointermove', (e) => this.drag(e));
    for (const t of ['pointerup', 'pointercancel']) this.el.addEventListener(t, (e) => { this.pointers.delete(e.pointerId); this.wiping = false; this.el.classList.toggle('grabbing', false); });
    this.el.addEventListener('dblclick', () => (this.fitted ? this.actual() : this.fit()));
    this.el.addEventListener('keydown', (e) => this.key(e, onPage));
    new ResizeObserver(() => { if (this.fitted) this.fit(); else this.draw(); }).observe(this.el);
    this.setMode('split');
  }

  /** Pane-relative point, so both panes in split view zoom around the same spot. */
  point(e) {
    const pane = this.mode === 'split' && this.hasB ? (e.target.closest?.('.pane') || this.panes.a) : this.el;
    const r = pane.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  }

  down(e) {
    if (e.button) return;
    this.wiping = !!e.target.closest('.wipe');
    this.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    this.el.setPointerCapture(e.pointerId);
    this.el.classList.add('grabbing');
  }

  drag(e) {
    const was = this.pointers.get(e.pointerId);
    if (!was) return;
    if (this.wiping) {
      const r = this.el.getBoundingClientRect();
      this.setCut((e.clientX - r.left) / r.width);
      return;
    }
    if (this.pointers.size === 2) {
      const other = [...this.pointers].find(([id]) => id !== e.pointerId)[1];
      const d0 = Math.hypot(was.x - other.x, was.y - other.y), d1 = Math.hypot(e.clientX - other.x, e.clientY - other.y);
      if (d0 > 0) this.zoomBy(d1 / d0, this.point({ clientX: (e.clientX + other.x) / 2, clientY: (e.clientY + other.y) / 2, target: e.target }));
    } else this.move(e.clientX - was.x, e.clientY - was.y);
    this.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
  }

  key(e, onPage) {
    if (e.target === this.wipe && ['ArrowLeft', 'ArrowRight'].includes(e.key)) {
      this.setCut(this.cut + (e.key === 'ArrowLeft' ? -0.02 : 0.02));
      e.preventDefault();
      return;
    }
    const act = {
      '+': () => this.zoomBy(1.25), '=': () => this.zoomBy(1.25), '-': () => this.zoomBy(0.8), 0: () => this.fit(),
      ArrowLeft: () => this.move(60, 0), ArrowRight: () => this.move(-60, 0), ArrowUp: () => this.move(0, 60), ArrowDown: () => this.move(0, -60),
      PageUp: () => onPage?.(-1), PageDown: () => onPage?.(1),
    }[e.key];
    if (act && !e.ctrlKey && !e.metaKey) { e.preventDefault(); act(); }
  }

  setCut(v) { this.cut = Math.min(1, Math.max(0, v)); this.draw(); }

  setMode(mode) {
    this.mode = mode;
    this.layout();
    if (this.fitted) this.fit(); else this.draw();
  }

  layout() {
    const mode = this.hasB ? this.mode : 'a';
    this.el.dataset.mode = mode;
    this.wipe.hidden = mode !== 'slider';
    for (const b of this.bar.querySelectorAll('[data-mode]')) {
      b.setAttribute('aria-pressed', b.dataset.mode === mode);
      b.disabled = !this.hasB && b.dataset.mode !== 'a';
    }
  }

  /** size is in display units: 100% shows one unit per CSS pixel. */
  setSize(w, h) {
    const changed = w !== this.size.w || h !== this.size.h;
    this.size = { w, h };
    for (const p of Object.values(this.panes)) Object.assign(p.querySelector('.sheet').style, { width: w + 'px', height: h + 'px' });
    if (changed) this.fit();
  }

  /** Swap an image without flashing; src null empties the pane and shows a message instead. */
  setImage(which, src, message = '') {
    const pane = this.panes[which];
    const img = pane.querySelector('img');
    const msg = pane.querySelector('.pane-msg');
    if (which === 'b') { this.hasB = !!src || !!message; this.layout(); if (this.fitted) this.fit(); }
    const token = (pane.token = {});
    msg.textContent = message;
    if (!src) { img.removeAttribute('src'); pane.classList.remove('loading'); return Promise.resolve(false); }
    if (!img.src) pane.classList.add('loading');
    const next = new Image();
    next.src = src;
    return next.decode().then(() => {
      if (pane.token !== token) return false;
      img.src = src;
      pane.classList.remove('loading');
      return true;
    }).catch(() => {
      if (pane.token !== token) return false;
      pane.classList.remove('loading');
      img.removeAttribute('src');
      msg.textContent = 'This preview could not be shown.';
      return false;
    });
  }

  area() {
    const r = this.panes[this.el.dataset.mode === 'b' ? 'b' : 'a'].getBoundingClientRect();
    return { w: r.width, h: r.height };
  }

  fit() {
    const { w, h } = this.area();
    if (!w || !h) { this.fitted = true; return; }
    this.scale = Math.max(MIN, Math.min((w - 32) / this.size.w, (h - 64) / this.size.h, 4));
    this.x = (w - this.size.w * this.scale) / 2;
    this.y = (h - this.size.h * this.scale) / 2;
    this.fitted = true;
    this.draw();
  }

  actual() { this.zoomBy(1 / this.scale); }

  zoomBy(f, at) {
    const { w, h } = this.area();
    const p = at || { x: w / 2, y: h / 2 };
    const next = Math.min(MAX, Math.max(MIN, this.scale * f));
    this.x = p.x - (p.x - this.x) * (next / this.scale);
    this.y = p.y - (p.y - this.y) * (next / this.scale);
    this.scale = next;
    this.fitted = false;
    this.draw();
  }

  move(dx, dy) { this.x += dx; this.y += dy; this.fitted = false; this.draw(); }

  draw() {
    const { w, h } = this.area();
    const sw = this.size.w * this.scale, sh = this.size.h * this.scale;
    if (w && h) { // keep part of the image in view
      this.x = Math.min(w - 48, Math.max(48 - sw, this.x));
      this.y = Math.min(h - 48, Math.max(48 - sh, this.y));
    }
    for (const p of Object.values(this.panes)) p.querySelector('.sheet').style.transform = `translate(${this.x}px, ${this.y}px) scale(${this.scale})`;
    this.el.style.setProperty('--cut', this.cut * 100 + '%');
    this.wipe.setAttribute('aria-valuenow', Math.round(this.cut * 100));
    this.bar.querySelector('[data-level]').textContent = Math.round(this.scale * 100) + '%';
    this.onScale?.(this.scale);
  }

  setPages(page, pages) {
    const box = this.bar.querySelector('.pager');
    box.hidden = pages < 2;
    box.querySelector('[data-page]').value = page;
    box.querySelector('[data-pages]').textContent = `of ${pages}`;
    box.querySelector('[data-prev]').disabled = page <= 1;
    box.querySelector('[data-next]').disabled = page >= pages;
  }
}

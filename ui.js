// Shared interface pieces: tool registry, toasts, dialogs, drop zones, recent activity.

export const TOOLS = {
  arw: { name: 'ARW to JPG', route: 'arw' },
  cutout: { name: 'Background Remover', route: 'background' },
  pdf: { name: 'PDF to PNG', route: 'pdf' },
  cmyk: { name: 'RGB to CMYK', route: 'cmyk' },
};

export const icon = (name) => `<svg class="ic" aria-hidden="true"><use href="#i-${name}"/></svg>`;
export const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

export function fmtBytes(b) {
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(0) + ' KB';
  return (b / 1048576).toFixed(1) + ' MB';
}

/** Each tool registers how it takes files, so shortcuts and page-wide drops can hand them over. */
export function registerTool(id, spec) {
  Object.assign(TOOLS[id], spec);
}

/** Sends files to a tool after checking them. Returns false when nothing was usable. */
export function giveFiles(id, fileList) {
  const tool = TOOLS[id];
  const files = [...fileList];
  const good = files.filter((f) => tool.accept.test(f.name));
  if (!good.length) {
    toast(`${tool.name} opens ${tool.formats} files.`, 'error');
    return false;
  }
  if (good.length < files.length) toast(`${files.length - good.length} unsupported file${files.length - good.length > 1 ? 's' : ''} skipped.`, 'error');
  if (!tool.multiple && good.length > 1) toast(`${tool.name} opens one file at a time. Using ${good[0].name}.`);
  tool.open(tool.multiple ? good : good.slice(0, 1));
  return true;
}

/** Click, keyboard and drag-and-drop for a drop zone. */
export function wireDrop(zone, input, id) {
  zone.addEventListener('click', () => input.click());
  zone.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); }
  });
  input.addEventListener('click', (e) => e.stopPropagation());
  input.addEventListener('change', () => { if (input.files.length) giveFiles(id, input.files); input.value = ''; });
  for (const t of ['dragenter', 'dragover']) zone.addEventListener(t, (e) => { e.preventDefault(); zone.classList.add('over'); });
  zone.addEventListener('dragleave', (e) => { if (!zone.contains(e.relatedTarget)) zone.classList.remove('over'); });
  zone.addEventListener('drop', () => zone.classList.remove('over')); // the page-level handler takes the files
}

export function toast(text, kind = 'info') {
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.innerHTML = `${icon({ error: 'alert', success: 'check' }[kind] || 'info')}<span></span><button class="btn icon" aria-label="Dismiss">${icon('close')}</button>`;
  el.querySelector('span').textContent = text;
  el.querySelector('button').onclick = () => el.remove();
  const box = document.getElementById('toasts');
  box.append(el);
  while (box.children.length > 3) box.firstChild.remove();
  setTimeout(() => el.remove(), kind === 'error' ? 8000 : 4500);
}

export function askPassword(text, title = 'Password needed', button = 'Open') {
  const dialog = document.getElementById('passwordDialog');
  const input = document.getElementById('passwordInput');
  document.getElementById('passwordText').textContent = text;
  dialog.querySelector('h2').textContent = title;
  dialog.querySelector('.btn.primary').textContent = button;
  input.value = '';
  dialog.returnValue = 'cancel';
  dialog.showModal();
  input.focus();
  // Enter submits with the first button, so treat it as "Open" explicitly.
  input.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); dialog.close('ok'); } };
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => {
      const value = dialog.returnValue === 'ok' ? input.value : null;
      input.value = '';
      resolve(value);
    }, { once: true });
  });
}

// ---------- Local storage (may be blocked in private windows) ----------
export const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem('fc.' + key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { try { localStorage.setItem('fc.' + key, JSON.stringify(value)); } catch { /* not critical */ } },
};

export function addRecent(tool, name) {
  const list = store.get('recent', []).filter((r) => !(r.tool === tool && r.name === name));
  store.set('recent', [{ tool, name, time: Date.now() }, ...list].slice(0, 12));
  dispatchEvent(new Event('fc:recent'));
}

// Client for the Python processing service.
import { store } from './ui.js';

export const base = () => (store.get('api', '') || '').replace(/\/+$/, '');
export const url = (path) => base() + path;

export class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

const messageFrom = (data, status) =>
  typeof data?.detail === 'string' ? data.detail : status === 413 ? 'This file is too large.' : 'Something went wrong. Please try again.';

export async function call(path, options = {}) {
  let res;
  try {
    res = await fetch(url(path), options);
  } catch {
    throw new ApiError('The processing service cannot be reached.', 0);
  }
  if (res.status === 204) return null;
  const data = await res.json().catch(() => null);
  if (!res.ok || !data) throw new ApiError(messageFrom(data, res.status), res.status);
  return data;
}

/** One request with real upload progress (fetch cannot report it). */
function send(path, body, { onUpload, onLine, headers = {}, task }) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url(path));
    for (const [k, v] of Object.entries(headers)) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => onUpload?.(e.loaded, e.total);
    let read = 0, last = null;
    const lines = () => {
      if (xhr.status !== 200 || !onLine) return;
      for (let end; (end = xhr.responseText.indexOf('\n', read)) >= 0; read = end + 1) {
        last = JSON.parse(xhr.responseText.slice(read, end));
        onLine(last);
      }
    };
    xhr.onprogress = lines;
    xhr.onload = () => {
      let data = null;
      try { lines(); data = onLine && xhr.status === 200 ? last : JSON.parse(xhr.responseText || 'null'); } catch { /* handled below */ }
      if (xhr.status >= 200 && xhr.status < 300 && (data || xhr.status === 204)) resolve(data);
      else reject(new ApiError(messageFrom(data, xhr.status), xhr.status));
    };
    xhr.onerror = () => reject(new ApiError('The connection was interrupted. Please try again.', 0));
    xhr.onabort = () => reject(new ApiError('cancelled', -1));
    task.abort = () => { task.aborted = true; xhr.abort(); };
    if (task.aborted) return reject(new ApiError('cancelled', -1));
    xhr.send(body);
  });
}

/**
 * Start a job and follow it to the end. The service answers with one status per line while it works.
 * Give either a file or json. `task` receives an abort() function.
 * Files over the host's request limit go up in pieces first.
 */
export async function run(path, { file, json, onUpload, onStatus, task = {} }) {
  const done = (s) => {
    if (s.state === 'queued' || s.state === 'working') throw new ApiError('The connection was interrupted. Please try again.', 0);
    return s;
  };
  const headers = { Accept: 'application/x-ndjson' };
  if (json) return done(await send(path, JSON.stringify(json), { onLine: onStatus, task, headers: { ...headers, 'Content-Type': 'application/json' } }));

  const limit = (service.info.limits.request_mb || 0) * 1048576;
  if (limit && file.size > limit) {
    const id = [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, '0')).join('');
    const count = Math.ceil(file.size / limit);
    for (let n = 0; n < count; n++) {
      await send(`/api/parts/${id}/${n}`, file.slice(n * limit, (n + 1) * limit), {
        task, headers: { 'Content-Type': 'application/octet-stream' },
        onUpload: (d) => onUpload?.(Math.min(file.size, n * limit + d), file.size),
      });
    }
    const q = new URLSearchParams({ parts: `${id}:${count}`, name: file.name });
    return done(await send(path + (path.includes('?') ? '&' : '?') + q, null, { onLine: onStatus, task, headers }));
  }
  const form = new FormData();
  form.append('file', file);
  return done(await send(path, form, { onUpload: (d) => onUpload?.(Math.min(d, file.size), file.size), onLine: onStatus, task, headers }));
}

export async function getFile(path) {
  let res;
  try { res = await fetch(url(path)); } catch { throw new ApiError('The processing service cannot be reached.', 0); }
  if (!res.ok) throw new ApiError(messageFrom(await res.json().catch(() => null), res.status), res.status);
  return res.blob();
}

/** Largest file this service accepts, in bytes. Without piecewise upload the host's request limit counts. */
export function maxBytes(kind) {
  const { limits, parts } = service.info;
  const mb = limits[kind];
  return (limits.request_mb && !parts ? Math.min(mb, limits.request_mb) : mb) * 1048576;
}

// ---------- Service state, shared by every view ----------
export const service = { state: 'checking', info: null, message: '' };
let timer = null;

export async function checkService() {
  clearTimeout(timer);
  try {
    service.info = await call('/api/health');
    service.state = 'ready';
    service.message = '';
  } catch (err) {
    service.info = null;
    const starting = err.status === 503 && /starting/.test(err.message);
    service.state = starting ? 'starting' : err.status === 401 ? 'locked' : 'offline';
    service.message = err.status === 503 ? err.message : '';
    if (starting) timer = setTimeout(checkService, 1500);
  }
  dispatchEvent(new Event('fc:service'));
  return service.state === 'ready';
}

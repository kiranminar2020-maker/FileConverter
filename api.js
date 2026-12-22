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

export const postJson = (path, body) =>
  call(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

/** Upload with real progress (fetch cannot report it). */
export function upload(path, file, onProgress = () => {}) {
  const xhr = new XMLHttpRequest();
  const promise = new Promise((resolve, reject) => {
    xhr.open('POST', url(path));
    xhr.responseType = 'json';
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded, e.total);
    xhr.onload = () => (xhr.status < 300 && xhr.response ? resolve(xhr.response) : reject(new ApiError(messageFrom(xhr.response, xhr.status), xhr.status)));
    xhr.onerror = () => reject(new ApiError('The upload was interrupted.', 0));
    xhr.onabort = () => reject(new ApiError('cancelled', -1));
    const form = new FormData();
    form.append('file', file);
    xhr.send(form);
  });
  promise.abort = () => xhr.abort();
  return promise;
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
    service.state = starting ? 'starting' : 'offline';
    service.message = err.status === 503 ? err.message : '';
    if (starting) timer = setTimeout(checkService, 1500);
  }
  dispatchEvent(new Event('fc:service'));
  return service.state === 'ready';
}

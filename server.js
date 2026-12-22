// Local server: node server.js  →  http://localhost:8080
// Serves the web app and forwards /api to the Python processing service, which it starts itself.
// The browser-only tools (ARW → JPG, PDF → PNG) keep working when Python is unavailable.
const http = require('http');
const fs = require('fs');
const net = require('net');
const path = require('path');
const { spawn } = require('child_process');

const root = __dirname;
const port = Number(process.env.PORT) || 8080;
const host = process.env.HOST || '127.0.0.1'; // this computer only, unless HOST is set on purpose
const types = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css',
  '.wasm': 'application/wasm', '.json': 'application/json', '.png': 'image/png', '.svg': 'image/svg+xml',
  '.woff2': 'font/woff2', '.ttf': 'font/ttf', '.bcmap': 'application/octet-stream', '.pfb': 'application/octet-stream',
};
const PRIVATE = /(^|[\\/])(\.|service([\\/]|$)|node_modules)/; // .git, .claude, Python sources, models

// ---------- Python processing service ----------
const service = { port: null, state: 'starting', child: null, fails: 0, message: '' };

function freePort() {
  return new Promise((resolve) => {
    const s = net.createServer().listen(0, '127.0.0.1', () => {
      const p = s.address().port;
      s.close(() => resolve(p));
    });
  });
}

function ping() {
  return new Promise((resolve) => {
    http.get({ host: '127.0.0.1', port: service.port, path: '/api/health', timeout: 3000 }, (r) => { r.resume(); resolve(r.statusCode === 200 || r.statusCode === 401); })
      .on('error', () => resolve(false)).on('timeout', function () { this.destroy(); });
  });
}

async function startService() {
  service.port = await freePort();
  service.state = 'starting';
  const dir = path.join(root, 'service');
  const venv = path.join(dir, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
  const args = ['main.py', String(service.port), '--parent', String(process.pid)];
  const [cmd, argv] = fs.existsSync(venv) ? [venv, args] : ['uv', ['run', '--no-dev', 'python', ...args]];
  if (cmd === 'uv') console.log('First start: installing the Python processing service. This can take a few minutes.');

  const child = spawn(cmd, argv, { cwd: dir, stdio: ['ignore', 'inherit', 'inherit'], windowsHide: true });
  service.child = child;
  let missing = false;
  child.on('error', () => {
    missing = true;
    service.state = 'missing';
    service.message = 'Python support is not installed. Install uv from https://docs.astral.sh/uv, then restart.';
    console.log(service.message);
  });
  child.on('exit', (code) => {
    if (missing) return;
    service.state = 'stopped';
    service.message = 'The processing service stopped.';
    if (++service.fails <= 3) setTimeout(startService, 1000 * service.fails);
    else console.log(`Processing service keeps stopping (code ${code}). See the messages above.`);
  });
  while (service.child === child && child.exitCode === null && !missing) {
    if (await ping()) {
      service.state = 'ready';
      console.log('Processing service ready (RGB to CMYK, Background Remover)');
      return;
    }
    await new Promise((r) => setTimeout(r, 400));
  }
}

function proxy(req, res) {
  if (service.state !== 'ready') {
    req.resume();
    res.writeHead(503, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
    return res.end(JSON.stringify({ detail: service.message || 'The processing service is still starting.', state: service.state }));
  }
  const up = http.request({ host: '127.0.0.1', port: service.port, method: req.method, path: req.url, headers: req.headers }, (r) => {
    res.writeHead(r.statusCode, r.headers);
    r.pipe(res);
  });
  up.on('error', () => {
    if (!res.headersSent) res.writeHead(502, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ detail: 'The processing service did not respond.' }));
  });
  res.on('close', () => up.destroy());
  req.pipe(up);
}

// ---------- Static files ----------
http.createServer((req, res) => {
  let p;
  try { p = decodeURIComponent(req.url.split('?')[0]); } catch { res.writeHead(400); return res.end(); }
  if (p.startsWith('/api/')) return proxy(req, res);
  if (p === '/') p = '/index.html';
  const file = path.normalize(path.join(root, p));
  const rel = path.relative(root, file);
  if (rel.startsWith('..') || path.isAbsolute(rel) || PRIVATE.test(rel)) { res.writeHead(404); return res.end('Not found'); }
  fs.readFile(file, (err, data) => {
    if (err) { res.writeHead(404); return res.end('Not found'); }
    res.writeHead(200, { 'Content-Type': types[path.extname(file)] || 'application/octet-stream', 'Cache-Control': 'no-cache' });
    res.end(data);
  });
}).listen(port, host, () => {
  console.log(`File Converter running at http://localhost:${port}`);
  if (process.env.FC_SERVICE !== 'off') startService();
  else { service.state = 'missing'; service.message = 'The processing service is switched off.'; }
});

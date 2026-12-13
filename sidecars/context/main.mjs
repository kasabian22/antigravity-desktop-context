// Sidecar backend for the Context Usage panel.
//
// Serves the panel and a /api/report endpoint that runs context_report.py (the
// same parser as the /context skill) on the open conversation's database via a
// persistent Python worker. The model's context window and display name come
// from the app's live model catalog (GetAvailableModels), like the agy CLI.

import { execFile, spawn } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';

const HERE = dirname(fileURLToPath(import.meta.url));
const SCRIPT = join(HERE, 'context_report.py');
const GEMINI_DIR = process.env.ANTIGRAVITY_GEMINI_DIR || join(homedir(), '.gemini');
const CONVERSATIONS = join(GEMINI_DIR, 'antigravity', 'conversations');
const DATA_DIR = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || join(HERE, '.data');
const CATALOG_PATH = join(DATA_DIR, 'model-catalog.json');
const CATALOG_TTL_MS = 10 * 60 * 1000;
const CATALOG_RETRY_MS = 60 * 1000;
const MAX_CACHE_ENTRIES = 25;
const WORKER_TIMEOUT_MS = 20_000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

const app = new SidecarApp();

// --- python -------------------------------------------------------------------

const PYTHON_CANDIDATES = process.platform === 'win32'
  ? [['python', []], ['py', ['-3']], ['python3', []]]
  : [['python3', []], ['python', []]];
let python = null;

function run(cmd, args, timeout = 20000) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, {
      timeout,
      maxBuffer: 16 * 1024 * 1024,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
      windowsHide: true,
    }, (err, stdout, stderr) => (err ? reject(new Error((stderr || err.message).trim())) : resolve(stdout)));
  });
}

async function findPython() {
  if (python) return python;
  for (const [cmd, pre] of PYTHON_CANDIDATES) {
    try {
      const out = await run(cmd, [...pre, '--version'], 5000);
      if (/^Python 3\./.test(out.trim())) {
        python = { cmd, pre };
        return python;
      }
    } catch { /* try the next candidate */ }
  }
  throw new Error('Python 3 not found. Install it from python.org and restart Antigravity.');
}

class PythonWorker {
  constructor() {
    this.proc = null;
    this.rl = null;
    this.queue = [];
    this.active = null;
    this.stderrTail = '';
  }

  async ensureStarted() {
    if (this.proc && !this.proc.killed && this.proc.exitCode === null) return;
    const { cmd, pre } = await findPython();
    const proc = spawn(cmd, [...pre, SCRIPT, '--worker'], {
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const rl = createInterface({ input: proc.stdout, crlfDelay: Infinity });
    this.proc = proc;
    this.rl = rl;
    this.stderrTail = '';

    proc.stderr.on('data', (chunk) => {
      this.stderrTail = (this.stderrTail + chunk.toString('utf8')).slice(-2000);
    });

    rl.on('line', (line) => {
      if (!this.active) return;
      const cur = this.active;
      this.active = null;
      clearTimeout(cur.timer);
      try {
        cur.resolve(JSON.parse(line));
      } catch (err) {
        cur.reject(new Error(`invalid worker JSON: ${err.message}`));
      }
      this.pump();
    });

    const handleClose = (reason) => {
      if (this.proc !== proc) return;
      this.proc = null;
      this.rl = null;
      try { rl.close(); } catch { /* ignore */ }
      if (this.active) {
        const cur = this.active;
        this.active = null;
        clearTimeout(cur.timer);
        const detail = this.stderrTail.trim() || reason;
        const err = new Error(`worker exited (${detail})`);
        err.workerExited = true;
        cur.reject(err);
      }
      this.pump();
    };

    proc.on('error', (err) => handleClose(err.message));
    proc.on('exit', (code, signal) => handleClose(signal || `code ${code}`));
  }

  destroy(reason = 'reset') {
    const proc = this.proc;
    this.proc = null;
    if (this.rl) {
      try { this.rl.close(); } catch { /* ignore */ }
      this.rl = null;
    }
    if (proc) {
      try { proc.kill(); } catch { /* ignore */ }
    }
    if (this.active) {
      const cur = this.active;
      this.active = null;
      clearTimeout(cur.timer);
      const err = new Error(reason);
      err.workerExited = true;
      cur.reject(err);
    }
  }

  request(payload) {
    return new Promise((resolve, reject) => {
      this.queue.push({ payload, resolve, reject });
      this.pump();
    });
  }

  async pump() {
    if (this.active || !this.queue.length) return;
    const item = this.queue.shift();
    try {
      await this.ensureStarted();
      const timer = setTimeout(() => {
        this.destroy('worker timeout');
        this.pump();
      }, WORKER_TIMEOUT_MS);
      this.active = { ...item, timer };
      this.proc.stdin.write(`${JSON.stringify(item.payload)}\n`);
    } catch (err) {
      this.destroy(err.message);
      item.reject(err);
      this.pump();
    }
  }
}

const worker = new PythonWorker();

async function runWorkerRequest(payload) {
  try {
    return await worker.request(payload);
  } catch (err) {
    if (err.workerExited) {
      return await worker.request(payload);
    }
    throw err;
  }
}

for (const sig of ['exit', 'SIGINT', 'SIGTERM']) {
  process.on(sig, () => worker.destroy(`process ${sig}`));
}

// --- live model catalog -------------------------------------------------------

let catalogNextTryAt = 0;
let catalogInFlight = null;

function isLoopbackHost(hostname) {
  return LOOPBACK_HOSTS.has((hostname || '').toLowerCase());
}

function lsRequest(method, body) {
  const addr = (process.env.ANTIGRAVITY_LS_ADDRESS || '').trim();
  const csrf = (process.env.ANTIGRAVITY_CSRF_TOKEN || '').trim();
  if (!addr || !csrf) return Promise.reject(new Error('no language server address'));
  const base = new URL(addr.startsWith('http') ? addr : `http://${addr}`);
  if (!isLoopbackHost(base.hostname)) {
    return Promise.reject(new Error('refusing non-loopback language server address'));
  }
  const data = JSON.stringify(body);
  const transport = base.protocol === 'https:' ? https : http;
  return new Promise((resolve, reject) => {
    const req = transport.request({
      hostname: base.hostname,
      port: base.port,
      path: `/exa.language_server_pb.LanguageServerService/${method}`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Connect-Protocol-Version': '1',
        'x-codeium-csrf-token': csrf,
        'Content-Length': Buffer.byteLength(data),
      },
      timeout: 5000,
      rejectUnauthorized: false,
    }, (res) => {
      let text = '';
      res.on('data', (chunk) => { text += chunk; });
      res.on('end', () => {
        if (res.statusCode < 200 || res.statusCode >= 300) {
          reject(new Error(`${method}: HTTP ${res.statusCode}`));
          return;
        }
        try { resolve(JSON.parse(text)); } catch (e) { reject(e); }
      });
    });
    req.on('timeout', () => req.destroy(new Error(`${method}: timeout`)));
    req.on('error', reject);
    req.end(data);
  });
}

async function refreshCatalog() {
  if (Date.now() < catalogNextTryAt) return;
  if (catalogInFlight) return catalogInFlight;
  catalogInFlight = (async () => {
    try {
      const resp = await lsRequest('GetAvailableModels', { metadata: { ideName: 'antigravity', extensionName: 'antigravity' } });
      const models = resp?.response?.models || resp?.models || {};
      const catalog = {};
      for (const [id, m] of Object.entries(models)) {
        const maxTokens = Number(m?.maxTokens) || 0;
        if (maxTokens > 0) catalog[id] = { maxTokens, displayName: m.displayName || '' };
      }
      if (Object.keys(catalog).length) {
        mkdirSync(DATA_DIR, { recursive: true });
        const tmpPath = `${CATALOG_PATH}.${process.pid}.tmp`;
        writeFileSync(tmpPath, JSON.stringify(catalog));
        renameSync(tmpPath, CATALOG_PATH);
      }
      catalogNextTryAt = Date.now() + CATALOG_TTL_MS;
    } catch (err) {
      catalogNextTryAt = Date.now() + CATALOG_RETRY_MS;
      console.error('[context] model catalog unavailable, using built-in limits:', err.message);
    } finally {
      catalogInFlight = null;
    }
  })();
  return catalogInFlight;
}

// --- report -------------------------------------------------------------------

const cache = new Map(); // conversationId -> { key, report } (LRU-ordered)
const inFlight = new Map(); // `${conversationId}|${key}` -> Promise<object>

function setCached(conversationId, entry) {
  if (cache.has(conversationId)) {
    cache.delete(conversationId);
  } else if (cache.size >= MAX_CACHE_ENTRIES) {
    cache.delete(cache.keys().next().value);
  }
  cache.set(conversationId, entry);
}

function workspacePath(uri) {
  if (!uri || !uri.startsWith('file:')) return '';
  try {
    let p = decodeURIComponent(uri.replace(/^file:\/\//, ''));
    if (/^\/[A-Za-z]:/.test(p)) p = p.slice(1);
    return p;
  } catch {
    return '';
  }
}

function fileStamp(path) {
  try {
    const s = statSync(path);
    return `${s.mtimeMs}:${s.size}`;
  } catch {
    return '-';
  }
}

async function report(conversationId, workspaceUri) {
  if (!UUID.test(conversationId || '')) {
    return { error: 'no-conversation' };
  }
  const db = join(CONVERSATIONS, `${conversationId}.db`);
  if (!existsSync(db)) {
    return { error: 'no-database' };
  }
  await refreshCatalog();
  const workspace = workspacePath(workspaceUri);
  const key = [fileStamp(db), fileStamp(`${db}-wal`), workspace, fileStamp(CATALOG_PATH)].join('|');
  const cached = cache.get(conversationId);
  if (cached && cached.key === key) {
    setCached(conversationId, cached);
    return cached.report;
  }

  const flightKey = `${conversationId}|${key}`;
  if (inFlight.has(flightKey)) {
    return inFlight.get(flightKey);
  }

  const promise = (async () => {
    const payload = {
      db,
      workspace: workspace || null,
      model_catalog: existsSync(CATALOG_PATH) ? CATALOG_PATH : null,
    };
    const parsed = await runWorkerRequest(payload);
    if (parsed && parsed.error) return parsed;
    const result = { ...parsed, updatedAt: new Date().toISOString() };
    setCached(conversationId, { key, report: result });
    return result;
  })();

  inFlight.set(flightKey, promise);
  try {
    return await promise;
  } finally {
    inFlight.delete(flightKey);
  }
}

app.page('/', () => new Response(readFileSync(join(HERE, 'index.html'), 'utf8'), { contentType: 'text/html' }));

app.api('/api/report', async (data) => {
  try {
    return await report(data.conversationId, data.workspace);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.run();
refreshCatalog();

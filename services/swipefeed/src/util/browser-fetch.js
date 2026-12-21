/**
 * browser-fetch.js — 最后手段：用本机 headless Chrome 渲染一次页面，拿渲染后的 DOM。
 *
 * 有些站点（porndoe / empflix / tube8 / txxx …）的分类索引是前端 JS 渲染出来的，
 * 服务端静态 HTML 里只有语言切换链接，所以链接抽取一无所获。这里在两轮静态尝试
 * 都失败后，调用本机 Chrome 执行一次 JS 再抓 DOM，把分类链接交给同一套抽取逻辑。
 *
 * 约束：
 *   · 只在分类动态解析里当兜底，默认最多 6 次/站，单次 20s 超时；
 *   · 默认不启动无头浏览器（SWIPEFEED_BROWSER_FETCH=1 打开，或本机检测到 Chrome 时也打开）；
 *   · 渲染结果按 URL 缓存 10 分钟。
 */
import fs from 'fs';
import os from 'os';
import path from 'path';
import { spawn } from 'child_process';

const CACHE_TTL_MS = 10 * 60 * 1000;
const cache = new Map();
const TIMEOUT_MS = 22000;

const CHROME_CANDIDATES = [
  process.env.CHROME_BIN,
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
  'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
  'C:\\Users\\' + (os.userInfo().username || '') + '\\AppData\\Local\\Google\\Chrome\\Application\\chrome.exe',
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/usr/bin/chromium',
  '/usr/bin/google-chrome',
].filter(Boolean);

let chromePath = null; // 未探测
let chromeDisabled = null;

function browserArgs() {
  const raw = process.env.PROXY_URL || process.env.HTTPS_PROXY || process.env.HTTP_PROXY;
  if (!raw) return [];
  try {
    const url = new URL(raw);
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) {
      return [`--proxy-server=${url.origin}`];
    }
  } catch { /* No credential or unparsed input in command lines. */ }
  return [];
}

// Chromium refuses to start as root. Keep its sandbox and isolate the
// browser from the service environment, supplementary groups and home.
const dropRoot = process.platform === 'linux' && process.getuid() === 0;

function tempProfile() {
  // Service managers often set TMPDIR to a private 0700 directory owned
  // by root. The unprivileged browser cannot traverse that parent.
  const parent = dropRoot ? '/tmp' : os.tmpdir();
  const dir = fs.mkdtempSync(path.join(parent, 'swipefeed-browser-'));
  if (dropRoot) {
    try {
      fs.chownSync(dir, 65534, 65534);
    } catch (err) {
      removeProfile(dir);
      throw err;
    }
  }
  return dir;
}

function launch(bin, args, profile, stdio) {
  if (!dropRoot) return spawn(bin, args, { stdio });
  return spawn('/usr/bin/setpriv', [
    '--clear-groups', '--reuid=65534', '--regid=65534', '--no-new-privs', bin, ...args,
  ], { stdio, cwd: profile, env: { HOME: profile, PATH: '/usr/bin:/bin', LANG: 'C.UTF-8' } });
}

function removeProfile(folder) {
  fs.rm(folder, { recursive: true, force: true, maxRetries: 3 }, () => {});
}

function chromeBin() {
  if (chromeDisabled || ['0', 'false'].includes(process.env.SWIPEFEED_BROWSER_FETCH)) return null;
  if (chromePath !== null) return chromePath;
  for (const p of CHROME_CANDIDATES) {
    try {
      if (p && fs.existsSync(p)) {
        chromePath = p;
        return p;
      }
    } catch { /* ignore */ }
  }
  chromePath = '';
  return null;
}

/**
 * 浏览器兜底是否可用：显式开关优先，否则「本机有 Chrome 且没被显式关掉」。
 * SWIPEFEED_BROWSER_FETCH=0 → 关闭；=1 → 强制尝试。
 */
export function browserFetchEnabled() {
  const flag = String(process.env.SWIPEFEED_BROWSER_FETCH ?? '').trim();
  if (flag === '0' || flag === 'false') { chromeDisabled = true; return false; }
  if (flag === '1' || flag === 'true') return true;
  return !!chromeBin();
}

export function browserInfo() {
  const bin = browserFetchEnabled() ? chromeBin() : null;
  return {
    enabled: browserFetchEnabled(),
    path: bin || null,
    engine: bin ? path.basename(bin) : null,
    cachedUrls: cache.size,
  };
}

/** 渲染一个 URL，返回 HTML（失败返回 null）。 */
export async function renderHtml(url, { timeoutMs = TIMEOUT_MS, selector } = {}) {
  if (selector) {
    const page = await capturePage(url, { selector, timeoutMs, waitMs: timeoutMs });
    return page?.html || null;
  }
  const hit = cache.get(url);
  if (hit && Date.now() < hit.at + CACHE_TTL_MS) return hit.html;
  if (!chromeBin()) return null;
  // 走全局并发闸：每次渲染都是一个独立 Chrome 进程
  await acquireSlot();
  try {
    return await new Promise((resolve) => {
      const bin = chromeBin();
      if (!bin) return resolve(null);
      const again = cache.get(url);
      if (again && Date.now() < again.at + CACHE_TTL_MS) return resolve(again.html);

      const profile = tempProfile();
      const args = [
        ...browserArgs(), '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
        '--disable-extensions', '--disable-background-networking', '--mute-audio',
        `--user-data-dir=${profile}`,
        `--virtual-time-budget=${Math.min(timeoutMs - 2000, 15000)}`,
        '--dump-dom', url,
      ];
      let child;
      let done = false;
      let timer;
      const finish = (html) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        try { child?.kill(); } catch { /* ignore */ }
        if (html) {
          cache.set(url, { html, at: Date.now() });
          if (cache.size > 60) cache.delete(cache.keys().next().value);
        }
        resolve(html);
      };
      try {
        child = launch(bin, args, profile, ['ignore', 'pipe', 'ignore']);
        child.once('close', () => removeProfile(profile));
      } catch {
        removeProfile(profile);
        return resolve(null);
      }
    // Decode once at the end: a per-chunk toString() splits multi-byte (CJK) characters
    // that straddle pipe chunks. Cap the DOM so a runaway page cannot exhaust memory.
    const chunks = [];
    let size = 0;
    const output = () => {
      const html = Buffer.concat(chunks).toString('utf8');
      return html.length > 500 ? html : null;
    };
    child.stdout.on('data', (d) => {
      if (done) return;
      size += d.length;
      if (size > MAX_DOM_BYTES) { finish(null); return; }
      chunks.push(d);
    });
    child.on('error', () => finish(null));
    child.on('close', () => finish(output()));
    timer = setTimeout(() => finish(output()), timeoutMs);
    });
  } finally {
    releaseSlot();
  }
}

export function clearBrowserCache() {
  cache.clear();
  captureCache.clear();
}

// ——— CDP 抓媒体：渲染 + 记录页面实际请求到的视频地址 ———
//
// 有些站（txxx、beeg）播放器用 MSE，DOM 里只有 blob: URL，静态 HTML 里更没有直链。
// 这里起一个带 remote-debugging 的 headless Chrome，用 CDP 监听 Network 事件，
// 把页面真正请求的 .mp4/.m3u8 记下来 —— 拿到的就是播放器自己认可的地址。

const MEDIA_RE = /\.(?:mp4|m3u8|m4v)(?:\?|$)/i;
const MAX_DOM_BYTES = 16 * 1024 * 1024;

// ——— 全局并发闸：每跑一次都是独立 Chrome 进程，同时开太多会把机器拖死 ———
const MAX_CHROME_JOBS = 2;
let activeJobs = 0;
const jobQueue = [];

function acquireSlot() {
  if (activeJobs < MAX_CHROME_JOBS) {
    activeJobs += 1;
    return Promise.resolve();
  }
  return new Promise((resolve) => jobQueue.push(resolve));
}

function releaseSlot() {
  activeJobs = Math.max(0, activeJobs - 1);
  const next = jobQueue.shift();
  if (next) {
    activeJobs += 1;
    next();
  }
}

export function browserQueueInfo() {
  return { active: activeJobs, queued: jobQueue.length, max: MAX_CHROME_JOBS };
}

async function waitJsonList(profile, deadline) {
  while (Date.now() < deadline) {
    try {
      const file = await fs.promises.open(path.join(profile, 'DevToolsActivePort'),
        fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
      let port;
      try {
        if (!(await file.stat()).isFile()) return null;
        const { buffer } = await file.read(Buffer.alloc(16));
        port = Number(buffer.toString().split('\n')[0]);
      } finally {
        await file.close();
      }
      if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('DevTools not ready');
      const address = `127.0.0.1:${port}`;
      const r = await fetch(`http://${address}/json/list`, { signal: AbortSignal.timeout(1000), redirect: 'error' });
      const list = await r.json();
      const page = list.find((t) => t.type === 'page');
      if (page?.webSocketDebuggerUrl?.startsWith(`ws://${address}/devtools/page/`)) return page;
    } catch { /* not up yet */ }
    await new Promise((r) => setTimeout(r, 200));
  }
  return null;
}

/**
 * 打开一个页面并抓它请求过的媒体地址。
 * @returns {Promise<{media: string[], playing: string[], html: string, finalUrl: string} | null>}
 */
export async function capturePage(url, { timeoutMs = 30000, waitMs = 9000, selector } = {}) {
  await acquireSlot();
  try {
    return await capturePageInner(url, { timeoutMs, waitMs, selector });
  } finally {
    releaseSlot();
  }
}

async function capturePageInner(url, { timeoutMs, waitMs, selector }) {
  const bin = chromeBin();
  if (!bin) return null;
  const cacheKey = JSON.stringify([url, selector || null]);
  const hit = captureCache.get(cacheKey);
  if (hit && Date.now() < hit.at + CACHE_TTL_MS) return hit.value;

  const profile = tempProfile();
  let child;
  try {
    child = launch(bin, [
      ...browserArgs(), '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
      '--disable-extensions', '--mute-audio', '--autoplay-policy=no-user-gesture-required',
      '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank',
    ], profile, 'ignore');
    child.once('close', () => removeProfile(profile));
    child.on('error', () => {});
  } catch {
    removeProfile(profile);
    return null;
  }

  const cleanup = () => { try { child.kill(); } catch { /* ignore */ } };
  try {
    const finish = Date.now() + timeoutMs;
    const page = await waitJsonList(profile, Math.min(finish, Date.now() + 8000));
    if (!page) return null;
    const ws = new WebSocket(page.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error('cdp ws timeout')), 5000);
      ws.addEventListener('open', () => { clearTimeout(t); resolve(); }, { once: true });
      ws.addEventListener('error', () => { clearTimeout(t); reject(new Error('cdp ws error')); }, { once: true });
    });

    let msgId = 0;
    const pending = new Map();
    ws.addEventListener('close', () => {
      for (const done of pending.values()) done(null);
      pending.clear();
    });
    const media = new Set();

    ws.addEventListener('message', (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch { return; }
      if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); return; }
      if (m.method === 'Network.requestWillBeSent') {
        const u = m.params?.request?.url || '';
        if (MEDIA_RE.test(u) && /^https?:/i.test(u)) media.add(u);
      }
      if (m.method === 'Network.responseReceived') {
        const u = m.params?.response?.url || '';
        const ct = (m.params?.response?.headers?.['content-type'] || '').toLowerCase();
        if (/^https?:/i.test(u) && (MEDIA_RE.test(u) || /mpegurl|video\//.test(ct))) media.add(u);
      }
    });
    const send = (method, params = {}) => new Promise((resolve) => {
      const id = ++msgId;
      if (ws.readyState !== WebSocket.OPEN) return resolve(null);
      const timer = setTimeout(() => { pending.delete(id); resolve(null); }, 2500);
      pending.set(id, message => { clearTimeout(timer); resolve(message); });
      try { ws.send(JSON.stringify({ id, method, params })); } catch { resolve(null); }
    });

    await send('Page.enable');
    await send('Network.enable');
    await send('Runtime.enable');
    await send('Page.navigate', { url });

    const deadline = Math.min(Date.now() + waitMs, finish);
    let ready = false;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 400));
      if (selector) {
        // One matching navigation link often precedes the actual result grid.
        const count = await send('Runtime.evaluate', {
          expression: `document.querySelectorAll(${JSON.stringify(selector)}).length`,
          returnByValue: true,
        });
        if (count?.result?.result?.value >= 6) { ready = true; break; }
        continue;
      }
      if ([...media].some(u => /\.m3u8(\?|$)/i.test(u) && !/preview|trailer/i.test(u))) break; // 够用了，不必等满
    }
    let html = '';
    const evalRes = await send('Runtime.evaluate', {
      expression: 'document.documentElement.outerHTML',
      returnByValue: true,
    });
    html = evalRes?.result?.result?.value || '';
    const finalUrl = !selector && (await send('Page.getNavigationHistory'))?.result?.currentIndex >= 0
      ? (await send('Runtime.evaluate', { expression: 'location.href', returnByValue: true }))?.result?.result?.value || url
      : url;
    const selected = !selector && await send('Runtime.evaluate', {
      expression: 'Array.from(document.querySelectorAll("video:not([loop])"), v => v.currentSrc)',
      returnByValue: true,
    });
    const playing = selected?.result?.result?.value;
    try { ws.close(); } catch { /* ignore */ }

    const value = {
      media: [...media], html, finalUrl,
      playing: Array.isArray(playing) ? playing.filter(u => media.has(u)) : [],
    };
    if (!selector || ready) captureCache.set(cacheKey, { value, at: Date.now() });
    if (captureCache.size > 40) captureCache.delete(captureCache.keys().next().value);
    return value;
  } catch {
    return null;
  } finally {
    cleanup();
  }
}

const captureCache = new Map();


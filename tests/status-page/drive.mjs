// A small headless-Chromium driver over the DevTools protocol, used by page_drive.mjs. One browser per `launch`, each with its own profile folder.
// The browser is found through the CHROME environment variable, else under the playwright cache.
import { spawn } from 'node:child_process';
import { mkdirSync, readdirSync, existsSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { homedir } from 'node:os';

export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export function findChrome() {
  if (process.env.CHROME) return process.env.CHROME;
  for (const root of [join(homedir(), '.cache/x-chrome/ms-playwright'), join(homedir(), '.cache/ms-playwright')]) {
    if (!existsSync(root)) continue;
    for (const d of readdirSync(root).filter((x) => x.startsWith('chromium')).sort().reverse()) {
      const p = join(root, d, 'chrome-linux64/chrome');
      if (existsSync(p)) return p;
    }
  }
  throw new Error('no Chromium found: set CHROME');
}

async function connect(wsUrl) {
  const ws = new WebSocket(wsUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws error')); });
  let id = 0;
  const pending = new Map();
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.id && pending.has(d.id)) { pending.get(d.id)(d); pending.delete(d.id); }
  };
  const send = (method, params = {}) => new Promise((res, rej) => {
    const i = ++id;
    pending.set(i, (d) => (d.error ? rej(new Error(`${method}: ${d.error.message}`)) : res(d.result)));
    ws.send(JSON.stringify({ id: i, method, params }));
  });
  await send('Runtime.enable');
  await send('Page.enable');
  const ev = async (expression) => {
    const r = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error('page error: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  };
  return { send, ev, close: () => ws.close() };
}

export async function launch(profileDir, port) {
  mkdirSync(profileDir, { recursive: true });
  const proc = spawn(findChrome(), ['--headless=new', '--no-sandbox', '--disable-gpu', `--remote-debugging-port=${port}`, `--user-data-dir=${profileDir}`, 'about:blank'], { stdio: 'ignore' });
  let page = null;
  for (let i = 0; i < 80 && !page; i++) {
    try {
      const t = (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).find((x) => x.type === 'page');
      if (t) page = await connect(t.webSocketDebuggerUrl);
    } catch { /* the browser is still starting */ }
    if (!page) await sleep(250);
  }
  if (!page) { proc.kill('SIGKILL'); throw new Error('Chromium did not start'); }
  return {
    page,
    resize: (width, height) => page.send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: width < 768 }),
    // `before` runs in every new document before the page's own script.
    before: (source) => page.send('Page.addScriptToEvaluateOnNewDocument', { source }),
    // A page that runs inside another page's frame (the page service) is its own target: attach to the one whose address holds `part`.
    frame: async (part) => {
      const t = (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).find((x) => x.type === 'iframe' && x.url.includes(part));
      return t ? connect(t.webSocketDebuggerUrl) : null;
    },
    goto: async (url) => { await page.send('Page.navigate', { url }); await sleep(600); },
    shot: async (file) => { const r = await page.send('Page.captureScreenshot', { format: 'png' }); writeFileSync(file, Buffer.from(r.data, 'base64')); },
    close: () => { page.close(); proc.kill('SIGKILL'); },
  };
}

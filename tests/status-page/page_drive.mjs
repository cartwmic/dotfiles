// Drives the status page in two headless browsers that share one storage, and checks what a person sees.
// Run: node tests/status-page/page_drive.mjs     (set CHROME to a Chromium binary if it is not found; SHOTS=dir keeps screenshots)
import { createServer } from 'node:http';
import { createServer as netServer } from 'node:net';
import { readFileSync, mkdtempSync, rmSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { launch, sleep } from './drive.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const PAGE = readFileSync(join(here, '../../dot_local/share/agent-harness/canonical/skills/status-page/page/status.html'), 'utf8');

// The same stand-in for the page service's storage that the page sees: one shared key space, values are strings.
const store = new Map();
let delayList = 0; // makes the marks list arrive late, so it can be stale when it lands
const server = createServer((req, res) => {
  if (req.method === 'GET') { res.setHeader('content-type', 'text/html'); res.end(PAGE); return; }
  let body = '';
  req.on('data', (c) => { body += c; });
  req.on('end', () => {
    const q = JSON.parse(body);
    let out;
    if (q.shared !== true) out = { error: 'not shared' };
    else if (q.op === 'get') out = store.has(q.key) ? store.get(q.key) : null;
    else if (q.op === 'set') { store.set(q.key, q.value); out = { ok: true }; }
    else if (q.op === 'delete') out = { deleted: store.delete(q.key) };
    else if (q.op === 'list') out = { keys: [...store.keys()].filter((k) => k.startsWith(q.prefix || '')), prefix: q.prefix, shared: true };
    res.setHeader('content-type', 'application/json');
    const send = () => res.end(JSON.stringify(out));
    if (q.op === 'list' && delayList) setTimeout(send, delayList); else send();
  });
});
const STUB = `window.storage = (function(){
  function call(op, key, value, shared, prefix){ return fetch('/storage', {method:'POST', body: JSON.stringify({op: op, key: key, value: value, shared: shared === true, prefix: prefix})}).then(function(r){ return r.json(); }); }
  return {
    get: function(k, s){ return call('get', k, undefined, s); },
    set: function(k, v, s){ return call('set', k, v, s); },
    delete: function(k, s){ return call('delete', k, undefined, s); },
    list: function(p, s){ return call('list', undefined, undefined, s, p); }
  };
})();`;

const LONG = 'A long work area name that goes on and on and on';
function fixture(revs = {}) {
  const line = (key, kind, title, extra = {}) => ({ key, kind, ws: 'setup', time: '09:15', title, detail: 'One sentence of detail for ' + key + '.', tag: 'reported', source: 'Reported by an agent', rev: revs[key] || 'r1', ...extra });
  return {
    v: 1, as_at: new Date().toISOString(), rev: JSON.stringify(revs),
    lines: [
      line('ask:1', 'need', 'Should the page show the date for older lines?', { tag: 'seen', source: 'Open ask 1', time: '8 Nov 09:15', ws: LONG, link_label: 'Answer', link_url: 'https://example.invalid/a/1' }),
      line('ask:2', 'need', 'A second question that is rather long so that it has to wrap onto more than one line at the narrow width of a phone', { tag: 'seen', source: 'Open ask 2' }),
      line('ol:10', 'done', 'Merged the feed script', { tag: 'seen', source: 'Pull request merged', link_label: 'Open the pull request', link_url: 'https://example.invalid/pr/10' }),
      line('ol:11', 'done', 'Wrote the plan page', { check: 'failed', source: 'Reference contradicts it' }),
      line('ol:12', 'corrected', 'A figure was wrong and is now right', { ws: LONG }),
      line('ol:13', 'know', 'The pod has no timer'),
      line('ol:14', 'decided', 'Chose the stopgap loop'),
      line('ol:15', 'running', 'Building the status page'),
      line('ol:16', 'waiting', 'Waiting on a review'),
    ],
  };
}
const put = (revs) => store.set('lines', JSON.stringify(fixture(revs)));

const results = [];
function check(name, ok, detail = '') { results.push({ name, ok }); console.log((ok ? 'ok   ' : 'FAIL ') + name + (ok ? '' : ' ' + detail)); }
async function until(fn, ms = 6000) { const end = Date.now() + ms; while (Date.now() < end) { if (await fn()) return true; await sleep(100); } return false; }
const free = () => new Promise((res) => { const s = netServer(); s.listen(0, () => { const p = s.address().port; s.close(() => res(p)); }); });

async function main() {
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const url = `http://127.0.0.1:${server.address().port}/`;
  const root = mkdtempSync(join(tmpdir(), 'status-page-drive-'));
  const shots = process.env.SHOTS; if (shots) mkdirSync(shots, { recursive: true });
  put();
  const A = await launch(join(root, 'a'), await free());
  const B = await launch(join(root, 'b'), await free());
  try {
    for (const b of [A, B]) { await b.resize(1000, 800); await b.before(STUB); await b.goto(url); }
    const count = (b, sel) => b.page.ev(`document.querySelectorAll(${JSON.stringify(sel)}).length`);
    const poke = (b) => b.page.ev(`document.dispatchEvent(new Event('visibilitychange'))`);

    check('A shows the two needs', await until(async () => (await count(A, '#band .need')) === 2));
    check('A shows seven lines as new', (await count(A, '#new .row')) === 7);
    check('the band says the count', (await A.page.ev(`document.getElementById('say').textContent`)).startsWith('2 need you'));

    // 2: tick a line in A; B shows it archived.
    await A.page.ev(`document.querySelector('#new .row[data-key="ol:10"] .mark').click()`);
    check('A moves the ticked line to the archive', await until(async () => (await count(A, '#archive .row[data-key="ol:10"]')) === 1));
    check('the mark is stored shared, one key per line', await until(async () => store.has('m:ol:10')));
    const acts = () => [...store].filter(([k]) => k.startsWith('a:')).map(([, v]) => JSON.parse(v));
    check('a tick leaves one action record', await until(async () => acts().filter((r) => r.a === 'seen' && r.n === 1).length === 1));
    await poke(B);
    check('B shows the same line archived', await until(async () => (await count(B, '#archive .row[data-key="ol:10"]')) === 1));
    check('B no longer lists it as new', (await count(B, '#new .row[data-key="ol:10"]')) === 0);

    // 3: the line's reference changes; it comes back flagged in B.
    put({ 'ol:10': 'r2' });
    await poke(B);
    check('B brings the changed line back', await until(async () => (await count(B, '#new .row[data-key="ol:10"]')) === 1));
    check('the changed line says so', (await B.page.ev(`(document.querySelector('#new .row[data-key="ol:10"] .flag')||{}).textContent||''`)).includes('Changed since you saw it'));
    check('the changed line sits in Back again', (await B.page.ev(`(document.querySelector('#new .row[data-key="ol:10"]').closest('.group')||{}).dataset.group`)) === 'back');

    // Ticking it again in B stores the new revision; A shows it archived once more; A brings it back and the mark goes.
    await B.page.ev(`document.querySelector('#new .row[data-key="ol:10"] .mark').click()`);
    check('B archives it again at the new revision', await until(async () => JSON.parse(store.get('m:ol:10') || '{}').r === 'r2'));
    await poke(A);
    check('A shows it archived again', await until(async () => (await count(A, '#archive .row[data-key="ol:10"]')) === 1));
    // A click made while the page is still taking in an update is ignored, as for a person; try again until it takes.
    check('bring back deletes the shared mark', await until(async () => {
      if (!store.has('m:ol:10')) return true;
      await A.page.ev(`(document.querySelector('#archive .row[data-key="ol:10"] .back')||{click(){}}).click()`);
      await sleep(400);
      return !store.has('m:ol:10');
    }, 10000));
    await poke(B);
    check('a bring back leaves an action record', await until(async () => acts().some((r) => r.a === 'bring_back')));
    check('B shows it as new after bring back', await until(async () => (await count(B, '#new .row[data-key="ol:10"]')) === 1));

    // A tick made while a poll's marks list is on its way is not undone when that stale list lands.
    delayList = 900;
    await poke(A);
    await sleep(150);
    await A.page.ev(`document.querySelector('#new .row[data-key="ol:12"] .mark').click()`);
    await sleep(1800);
    delayList = 0;
    check('a tick during a poll stays archived when the stale list lands', (await count(A, '#archive .row[data-key="ol:12"]')) === 1 && (await count(A, '#new .row[data-key="ol:12"]')) === 0);

    // 4: an ask leaves when it is no longer open.
    const f = JSON.parse(store.get('lines')); f.lines = f.lines.filter((l) => l.key !== 'ask:2'); f.rev = 'without-ask-2'; store.set('lines', JSON.stringify(f));
    await poke(A);
    check('a closed ask leaves the band', await until(async () => (await count(A, '#band .need')) === 1));

    // A feed that has stopped is plain on the page.
    const old = JSON.parse(store.get('lines')); old.as_at = new Date(Date.now() - 20 * 60000).toISOString(); store.set('lines', JSON.stringify(old));
    await poke(A);
    check('an old as-at time shows its age', await until(async () => (await A.page.ev(`document.querySelector('.asat1').textContent`)).includes('min ago')));
    put({ 'ol:10': 'r2' });
    await poke(A);

    // 1: nothing scrolls sideways, in either view.
    for (const [w, h] of [[390, 844], [441, 328], [1000, 800], [1440, 900]]) {
      await A.resize(w, h); await sleep(300);
      for (const view of ['new', 'archive']) {
        await A.page.ev(`document.querySelector('.seg button[data-view="${view}"]').click()`); await sleep(250);
        const over = await A.page.ev(`Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - window.innerWidth`);
        check(`no sideways scroll at ${w}x${h} (${view})`, over <= 0, `by ${over}px`);
        if (shots) await A.shot(join(shots, `${w}x${h}-${view}.png`));
      }
      await A.page.ev(`document.querySelector('.seg button[data-view="new"]').click()`);
    }

    // The page asks storage only for shared keys: the stand-in answers an unshared call with an error, which would show as no lines.
    check('every call was shared', (await count(A, '#new .row')) > 0);
  } finally {
    A.close(); B.close(); server.close();
    rmSync(root, { recursive: true, force: true });
  }
  const bad = results.filter((r) => !r.ok).length;
  console.log(bad ? `${bad} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exit(bad ? 1 : 0);
}
main().catch((e) => { console.error(e); process.exit(1); });

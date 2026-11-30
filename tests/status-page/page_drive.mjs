// Drives the status page in two headless browsers that share one storage, and checks what a person sees.
// Run: node tests/status-page/page_drive.mjs     (set CHROME to a Chromium binary if it is not found; SHOTS=dir keeps screenshots)
// The main page is served at /, a view page (made by scripts/publish-views.py --render) at /view; each has its own storage, as on the page service.
import { createServer } from 'node:http';
import { createServer as netServer } from 'node:net';
import { execFileSync } from 'node:child_process';
import { readFileSync, writeFileSync, mkdtempSync, rmSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { launch, sleep } from './drive.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const SKILL = join(here, '../../dot_local/share/agent-harness/canonical/skills/status-page');
const PAGE = readFileSync(join(SKILL, 'page/status.html'), 'utf8');
// A views file as the feed's views.json would be; the view page is made from it by the real generator.
const VIEWS_FILE = join(mkdtempSync(join(tmpdir(), 'status-views-')), 'views.json');
writeFileSync(VIEWS_FILE, JSON.stringify({ views: [
  { id: 'ledger', title: 'Ledger', argv: ['ledger', 'view', '--json'], back: 'status-views off ledger' },
  { id: 'workflows', title: 'Workflows', argv: ['workflows', 'view', '--json'], back: 'status-views off workflows', pending: true },
] }));
const VIEW_PAGE = execFileSync('python3', ['-I', join(SKILL, 'scripts/publish-views.py'), '--render', 'ledger', '--views', VIEWS_FILE], { encoding: 'utf8' });

// The same stand-in for the page service's storage that the page sees: one shared key space per page, values are strings.
const store = new Map();
const vstore = new Map(); // the view page's own storage
let delayList = 0; // makes the marks list arrive late, so it can be stale when it lands
const server = createServer((req, res) => {
  if (req.method === 'GET') { res.setHeader('content-type', 'text/html'); res.end(req.url.startsWith('/view') ? VIEW_PAGE : PAGE); return; }
  const store = req.url.includes('p=view') ? vstore : storeMain;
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
const storeMain = store;
const STUB = `window.storage = (function(){
  function call(op, key, value, shared, prefix){ return fetch('/storage?p=' + (location.pathname.indexOf('/view') === 0 ? 'view' : 'main'), {method:'POST', body: JSON.stringify({op: op, key: key, value: value, shared: shared === true, prefix: prefix})}).then(function(r){ return r.json(); }); }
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

// The page as the views feed writes it: keys carry their view, the views key lists each view.
const ago = (min) => new Date(Date.now() - min * 60000).toISOString();
function viewsFixture() {
  const line = (key, kind, title, extra = {}) => ({ key, kind, ws: 'setup', time: '09:15', title, detail: 'Detail for ' + key + '.', tag: 'seen', source: 'Ledger', rev: 'v1', ...extra });
  return {
    v: 1, as_at: ago(0), rev: 'views-1',
    lines: [
      line('ledger:ask:21', 'need', 'A question from the ledger view', { link_label: 'Answer', link_url: 'https://example.invalid/a/21' }),
      line('view:board', 'need', 'The board view cannot be read: timed out after 8000 ms', { tag: 'reported', source: 'Status feed' }),
      line('ledger:ol:13', 'done', 'Ticked before the keys changed', { rev: 'same' }),
      line('ledger:ol:14', 'know', 'Ticked before, then its source changed', { rev: 'newer' }),
      line('ledger:ws:5', 'running', 'A lead at work'),
      line('workflows:run-7', 'running', 'A workflow run'),
      line('host:load', 'know', 'A built-in line with no view of its own'),
    ],
  };
}
function viewsKey() {
  return { v: 1, as_at: ago(0), views: [
    { id: 'ledger', title: 'Ledger', read_at: ago(1), ok: true, lines: 4, address: 'https://example.invalid/a/ledger-page', back: 'status-views off ledger' },
    { id: 'workflows', title: 'Workflows', read_at: ago(9), ok: true, lines: 1, address: null, back: 'status-views off workflows' },
    { id: 'board', title: 'Board', read_at: ago(0), ok: false, error: 'timed out after 8000 ms', lines: 0, address: null, back: 'status-views off board' },
  ] };
}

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

    // An old feed writes no views key: the section says so, and the lines are as before.
    await A.resize(1000, 800); await A.goto(url);
    check('old feed: the views section says the feed has not written them', await until(async () => (await A.page.ev(`document.getElementById('vs-list').textContent`)).includes('Views: the feed has not written them yet')));
    check('old feed: the lines still show', (await count(A, '#band .need')) === 2 && (await count(A, '#new .row')) > 0);
    check('old feed: no view badges', (await count(A, '.vb:not(.vb-legend .vb)')) === 0);

    // The views feed: keys carry their view; marks written under the old ledger keys still count while the revision is the same.
    storeMain.clear();
    storeMain.set('lines', JSON.stringify(viewsFixture()));
    storeMain.set('views', JSON.stringify(viewsKey()));
    storeMain.set('m:ol:13', JSON.stringify({ r: 'same', n: 1 }));
    storeMain.set('m:ol:14', JSON.stringify({ r: 'older', n: 2 }));
    await A.goto(url);
    const vs = (sel) => A.page.ev(`Array.from(document.querySelectorAll('#vs-list .vs-item')).map(function(e){ return e.getAttribute('data-view-id') + '=' + e.getAttribute('data-state') + '|' + e.querySelector(${JSON.stringify(sel)}).textContent; }).join(';')`);
    check('the views section lists the three views in order', await until(async () => (await count(A, '#vs-list .vs-item')) === 3));
    const states = await vs('.vs-st');
    check('a fresh view is current, an old one stale, a failed one unreadable', states === 'ledger=ok|current;workflows=stale|stale, older than 3 minutes;board=bad|unreadable: timed out after 8000 ms', states);
    const meta = await vs('.vs-meta');
    check('each view says its age, its count and its way back', /ledger=ok\|as at 1 min ago4 linesWay back status-views off ledgerCopy/.test(meta) && meta.includes('as at 9 min ago') && meta.includes('0 lines'), meta);
    check('a view with a page links to it, opening on its own', (await A.page.ev(`(function(a){ return a ? a.getAttribute('href') + ' ' + a.target : ''; })(document.querySelector('#vs-list a.vs-t'))`)) === 'https://example.invalid/a/ledger-page _blank');
    check('the section says what the page is and its own as-at', /Each view reads one part of the system; this page is the sum of them\. Page as at \d\d:\d\d UTC \(under a minute ago\)\./.test(await A.page.ev(`document.getElementById('vs-lede').textContent`)));
    check('the folded line counts the trouble', (await A.page.ev(`document.getElementById('vs-short').textContent`)).startsWith('3 views · 1 unreadable · 1 stale'));
    check('the section is open on a wide window', await A.page.ev(`document.getElementById('vsum').open`));
    const badge = (key) => A.page.ev(`(function(r){ var b = r && r.querySelector('.vb'); return b ? b.textContent : '-'; })(document.querySelector('[data-key="${key}"]'))`);
    check('lines carry the title of their view', (await badge('ledger:ws:5')) === 'Ledger' && (await badge('workflows:run-7')) === 'Workflows' && (await badge('ledger:ask:21')) === 'Ledger');
    check('lines of no listed view carry no badge', (await badge('host:load')) === '-' && (await badge('view:board')) === '-');
    check('an old-key mark with the same revision keeps the line archived', (await count(A, '#archive .row[data-key="ledger:ol:13"]')) === 1);
    check('an old-key mark with another revision does not', (await count(A, '#new .row[data-key="ledger:ol:14"]')) === 1 && (await count(A, '#new .row[data-key="ledger:ol:14"] .flag')) === 0);
    check('bring back on a line archived by its old key clears both marks', await until(async () => {
      if (!storeMain.has('m:ol:13') && !storeMain.has('m:ledger:ol:13')) return true;
      await A.page.ev(`(document.querySelector('#archive .row[data-key="ledger:ol:13"] .back')||{click(){}}).click()`);
      await sleep(400);
      return !storeMain.has('m:ol:13') && !storeMain.has('m:ledger:ol:13');
    }, 10000));
    check('it is new again', await until(async () => (await count(A, '#new .row[data-key="ledger:ol:13"]')) === 1));
    await A.page.ev(`document.querySelector('#new .row[data-key="ledger:ws:5"] .mark').click()`);
    check('a tick writes the mark under the new key', await until(async () => JSON.parse(storeMain.get('m:ledger:ws:5') || '{}').r === 'v1'));
    // Copy: a way back copied and a copy that fell back to selecting the text each leave an action record for the feed.
    const actKeys = () => [...storeMain.keys()].filter((k) => k.startsWith('a:')).map((k) => JSON.parse(storeMain.get(k)).a);
    await A.page.ev(`navigator.clipboard.writeText = function(){ return Promise.resolve(); }; document.querySelector('[data-act="copy"]').click()`);
    check('a copy writes a copy record', await until(async () => actKeys().includes('copy')));
    await A.page.ev(`navigator.clipboard.writeText = function(){ return Promise.reject(new Error('refused')); }; document.querySelector('[data-act="copy"]').click()`);
    check('a refused copy writes a copy_failed record', await until(async () => actKeys().includes('copy_failed')));
    check('a view going stale shows without a new read', await (async () => {
      const k = viewsKey(); k.views[0].read_at = ago(3.5); storeMain.set('views', JSON.stringify(k)); await poke(A);
      return until(async () => (await vs('.vs-st')).startsWith('ledger=stale'));
    })());
    storeMain.set('views', JSON.stringify(viewsKey()));

    // Folded on the phone sizes, open from two panes up; nothing scrolls sideways.
    for (const [w, h, open] of [[390, 844, false], [673, 841, false], [441, 328, false], [1100, 800, true], [1440, 900, true]]) {
      await A.resize(w, h); await A.goto(url); await sleep(300);
      check(`views section ${open ? 'open' : 'folded'} at ${w}x${h}`, (await A.page.ev(`document.getElementById('vsum').open`)) === open);
      if (!open) { await A.page.ev(`document.querySelector('#vsum summary').click()`); await sleep(150); }
      const over = await A.page.ev(`Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - window.innerWidth`);
      check(`no sideways scroll with views at ${w}x${h}`, over <= 0, `by ${over}px`);
      if (shots) await A.shot(join(shots, `views-${w}x${h}.png`));
    }

    // A view page: one view's lines, read-only.
    vstore.set('lines', JSON.stringify(viewsFixture()));
    vstore.set('views', JSON.stringify({ v: 1, as_at: ago(0), views: [viewsKey().views[0]] }));
    const vurl = url + 'view';
    await B.resize(1100, 800); await B.goto(vurl);
    check('the view page shows only its view', await until(async () => (await count(B, '.row, .need')) === 4));
    check('it keeps its own lines and no other view', (await count(B, '[data-key="workflows:run-7"], [data-key="host:load"], [data-key="view:board"]')) === 0);
    check('the view page has its own title', (await B.page.ev(`document.title`)).endsWith('Ledger · Status') && (await B.page.ev(`document.getElementById('say').textContent`)).startsWith('Ledger · 1 needs you · 4 lines'));
    check('its section lists only its view', (await count(B, '#vs-list .vs-item')) === 1 && (await B.page.ev(`document.querySelector('.vs-lede').textContent`)).includes('This page shows one view'));
    check('no ticks, no bring back, no switch, no archive', (await count(B, '.mark, .back, [data-act="markall"]')) === 0
      && (await B.page.ev(`getComputedStyle(document.querySelector('.views')).display`)) === 'none' && (await B.page.ev(`getComputedStyle(document.getElementById('archive')).display`)) === 'none');
    await B.page.ev(`(function(){ var r = document.querySelector('#new .row'); r.focus(); ['e','x','a','u','j','e'].forEach(function(k){ document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: k, bubbles: true})); }); })()`);
    await B.page.ev(`document.querySelector('[data-act="copy"]').click()`);
    await poke(B); await sleep(800);
    check('the view page wrote nothing to storage', [...vstore.keys()].sort().join(',') === 'lines,views', [...vstore.keys()].join(','));
    for (const [w, h, open] of [[390, 844, false], [673, 841, false], [441, 328, false], [1100, 800, true], [1440, 900, true]]) {
      await B.resize(w, h); await B.goto(vurl); await sleep(300);
      check(`view page: section ${open ? 'open' : 'folded'} at ${w}x${h}`, (await B.page.ev(`document.getElementById('vsum').open`)) === open);
      const over = await B.page.ev(`Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - window.innerWidth`);
      check(`view page: no sideways scroll at ${w}x${h}`, over <= 0, `by ${over}px`);
      if (shots) await B.shot(join(shots, `view-${w}x${h}.png`));
    }
    check('the view page still wrote nothing', [...vstore.keys()].sort().join(',') === 'lines,views');
    // Its headline shows its own view's read time, not the feed's run: the view was read five minutes ago, the lines a moment ago.
    const own = { v: 1, as_at: ago(0), views: [{ ...viewsKey().views[0], read_at: ago(5) }] };
    vstore.set('views', JSON.stringify(own));
    await B.resize(1100, 800); await B.goto(vurl);
    check('the view page headline shows the view read time', await until(async () => /\(5 min ago\)/.test(await B.page.ev(`document.querySelector('.asat1').textContent`))), await B.page.ev(`document.querySelector('.asat1').textContent`));
  } finally {
    A.close(); B.close(); server.close();
    rmSync(root, { recursive: true, force: true });
    rmSync(dirname(VIEWS_FILE), { recursive: true, force: true });
  }
  const bad = results.filter((r) => !r.ok).length;
  console.log(bad ? `${bad} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exit(bad ? 1 : 0);
}
main().catch((e) => { console.error(e); process.exit(1); });

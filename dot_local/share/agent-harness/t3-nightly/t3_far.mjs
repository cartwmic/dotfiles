// The nightly update of a machine that runs T3 as a desktop app (docs/t3-nightly.md, "A desktop app far away"). t3_nightly.py starts it; it prints one JSON line.
// It goes over the internet address of the link that this computer's T3 has to the machine, with a login that lies in 1Password: a key and a token that works only with it.
//
//   node t3_far.mjs look ITEM              the version that answers
//   node t3_far.mjs update ITEM VERSION    has the app download the build and install it
//   node t3_far.mjs pair ITEM LINK FILE    once, by hand: turns the pairing code in FILE into the login
import { execFileSync } from 'node:child_process';
import { createHash, createPrivateKey, createPublicKey, generateKeyPairSync, randomUUID, sign } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';

const RIGHT = 'environment:maintain'; // the smallest that can update T3
const MINUTE = Number(process.env.T3_FAR_MINUTE_MS ?? 60_000);
const OP_MS = Number(process.env.T3_FAR_OP_MS ?? (process.argv[2] === 'pair' ? 60_000 : 20_000)); // the job gives a look a minute in all, and 1Password's own reason has to come through
const PING_MS = Number(process.env.T3_FAR_PING_MS ?? 20_000); // a download is quiet for minutes, and Cloudflare ends a quiet link
const NAME = { 'User-Agent': 't3-nightly' }; // and turns away a client without a name
const TOKEN = 'urn:ietf:params:oauth:token-type:access_token';

class Refused extends Error {} // T3 took the request and said no

function op(args, input = '') {
  try {
    return execFileSync(join(homedir(), '.local/share/op-shim/op'), ['item', ...args, '--vault', 'developer'], { input, encoding: 'utf8', timeout: OP_MS, stdio: 'pipe' });
  } catch (error) {
    throw new Error(`1Password: ${String(error.stderr ?? '').trim().split('\n').at(-1).slice(0, 200) || 'no answer'}`);
  }
}

function login(item) {
  const { id, fields } = JSON.parse(op(['get', item, '--reveal', '--format', 'json']));
  return { id, ...Object.fromEntries(fields.map((field) => [field.label, field.value])) };
}

/** One of the links of this computer's T3, by T3's id of the machine or by its name. */
function link(column, value) {
  const database = new DatabaseSync(join(process.env.T3CODE_HOME ?? join(homedir(), '.t3'), 'userdata/statev2.sqlite'), { readOnly: true });
  const rows = database.prepare(`SELECT environment_id AS environment, urls_json AS urls FROM peer_environment_links WHERE ${column} = ?`).all(value);
  database.close();
  if (rows.length !== 1) throw new Error(`T3 here has ${rows.length} links to that machine, and one is needed`);
  const urls = JSON.parse(rows[0].urls).filter((url) => url.startsWith('https://'));
  if (!urls.length) throw new Error('the link here has no internet address; make the link again');
  return { environment: rows[0].environment, urls: urls.map((url) => url.replace(/\/$/, '')) };
}

async function web(url, headers = {}, form) {
  const answer = await fetch(url, { method: url.endsWith('/environment') ? 'GET' : 'POST', headers: { ...NAME, ...headers }, body: form && new URLSearchParams(form), redirect: 'error', signal: AbortSignal.timeout(15_000) });
  if (!answer.ok) throw new Error(`T3 gave no login (${answer.status})`);
  return answer.json();
}

/** The machine's address and version, when the one that answers there is really this one. */
async function find({ environment, urls }) {
  for (const url of urls) {
    const known = await web(`${url}/.well-known/t3/environment`).catch(() => null);
    if (known?.environmentId === environment) return { url, version: known.serverVersion };
  }
  return null;
}

/** That the holder of the key makes this request (DPoP, RFC 9449). T3 takes each proof once. */
function proof(key, method, url, token) {
  const secret = createPrivateKey({ key: Buffer.from(key, 'base64'), format: 'der', type: 'pkcs8' });
  const part = (value) => Buffer.from(JSON.stringify(value)).toString('base64url');
  const bound = token && { ath: createHash('sha256').update(token).digest('base64url') };
  const text = `${part({ typ: 'dpop+jwt', alg: 'ES256', jwk: createPublicKey(secret).export({ format: 'jwk' }) })}.${part({ htm: method, htu: url, jti: randomUUID(), iat: Math.floor(Date.now() / 1000), ...bound })}`;
  return `${text}.${sign('sha256', Buffer.from(text), { key: secret, dsaEncoding: 'ieee-p1363' }).toString('base64url')}`;
}

/** A token for an hour, for a pairing code or for the stored token. Each use lets the login live 30 more days. */
const exchange = (url, key, type, token, more = {}) =>
  web(`${url}/oauth/token`, { DPoP: proof(key, 'POST', `${url}/oauth/token`) }, { grant_type: 'urn:ietf:params:oauth:grant-type:token-exchange', subject_token: token, subject_token_type: type, requested_token_type: TOKEN, ...more });

/** T3's answer to one request, sent once. Refused: T3 said no. Any other error has `sent`: whether the request had gone out. */
async function ask(url, { key, token }, tag, payload, minutes) {
  const { access_token: hour } = await exchange(url, key, TOKEN, token);
  const { ticket } = await web(`${url}/api/auth/websocket-ticket`, { Authorization: `DPoP ${hour}`, DPoP: proof(key, 'POST', `${url}/api/auth/websocket-ticket`, hour) });
  const query = new URLSearchParams({ orchestrationProtocol: '2', wsTicket: ticket, dpop: proof(key, 'GET', `${url}/ws`, ticket) });
  const socket = new WebSocket(`${url.replace('https', 'wss')}/ws?${query}`, { headers: NAME });
  const { promise, resolve, reject } = Promise.withResolvers();
  let sent = false;
  const lost = (why) => () => reject(Object.assign(new Error(why), { sent }));
  const timers = [setInterval(() => sent && socket.send('{"_tag":"Ping"}'), PING_MS), setTimeout(lost('no answer'), minutes * MINUTE)];
  socket.onopen = () => {
    sent = true;
    socket.send(JSON.stringify({ _tag: 'Request', id: '1', tag, payload, headers: [] }));
  };
  socket.onclose = lost('the link ended');
  socket.onmessage = ({ data }) => {
    for (const message of [JSON.parse(data)].flat()) {
      if (message._tag === 'Ping') socket.send('{"_tag":"Pong"}');
      if (message._tag !== 'Exit' && message._tag !== 'Defect') continue;
      const done = message.exit ?? message;
      if (done._tag === 'Success') resolve(done.value);
      else reject(new Refused(/"reason":"([^"]*)/.exec(JSON.stringify(done))?.[1] ?? JSON.stringify(done).slice(0, 300)));
    }
  };
  return promise.finally(() => {
    timers.forEach(clearTimeout);
    socket.close();
  });
}

async function look(item) {
  return { answers: (await find(link('environment_id', login(item).environment)))?.version ?? null };
}

/** Only the second request installs. When it works the app stops at once, so a good answer to it never comes. */
async function update(item, targetVersion) {
  let installing = false;
  try {
    const mine = login(item);
    const { url } = (await find(link('environment_id', mine.environment))) ?? {};
    if (!url) return { lost: 'it does not answer' };
    const { desktopUpdateToken: requestId } = await ask(url, mine, 'server.updateServer', { targetVersion }, 21); // T3 itself gives up after 20 minutes
    if (!requestId) return { lost: 'T3 offered nothing to install' };
    installing = true;
    await ask(url, mine, 'server.commitDesktopUpdate', { requestId }, 1.5); // after 2 minutes T3 says that the app did not report in time, which is no refusal
  } catch (error) {
    if (error instanceof Refused) return { refused: error.message };
    if (!installing || !error.sent) return { lost: error.message };
  }
  return {};
}

/** The code works once. 1Password is asked first, so that the code is not used up for nothing; a login from an earlier pairing goes last. */
async function pair(item, name, file) {
  const machine = link('label', name);
  const found = await find(machine);
  if (!found) throw new Error('the machine does not answer; the code was not used');
  let old;
  try {
    old = login(item).id;
  } catch (error) {
    if (!error.message.includes("isn't an item")) throw error;
  }
  const key = generateKeyPairSync('ec', { namedCurve: 'P-256' }).privateKey.export({ format: 'der', type: 'pkcs8' }).toString('base64');
  const code = readFileSync(file, 'utf8').trim();
  const given = await exchange(found.url, key, 'urn:t3:params:oauth:token-type:environment-bootstrap', code, { scope: RIGHT, client_label: 't3-nightly', client_device_type: 'bot' });
  if (given.scope !== RIGHT || given.token_type !== 'DPoP') throw new Error('T3 gave another login than asked for, and it was not stored. Revoke it there');
  const field = (label, type, value) => ({ id: label, label, type, value });
  const fields = [field('environment', 'STRING', machine.environment), field('key', 'CONCEALED', key), field('token', 'CONCEALED', given.access_token)];
  op(['create', '-', '--format', 'json'], JSON.stringify({ title: item, category: 'SECURE_NOTE', fields }));
  try {
    if (old) op(['delete', old]);
  } catch (error) {
    throw new Error(`The new login is stored, but the old item ${old} is still there. Delete it by hand, or the job cannot tell the two apart. ${error.message}`);
  }
  return 'stored';
}

const [what, ...rest] = process.argv.slice(2);
try {
  console.log(JSON.stringify(await { look, update, pair }[what](...rest)));
} catch (error) {
  console.log(JSON.stringify({ failed: error.message }));
  process.exitCode = 1;
}
process.exit();

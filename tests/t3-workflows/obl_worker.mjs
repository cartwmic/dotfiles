// Test-harness helper for obligation store calls. It is started as
//   node --experimental-strip-types obl_worker.mjs <manifest-json>
// and reads one request per line on stdin. Each request runs the exported storeCall operation of the pinned
// cli.ts, once, with that request's own argv, stdin, env, home and cwd. It keeps no request, store, log or
// verdict between calls. Before each call it checks that the request's launcher and kernel directories resolve
// to the request's own home, and that the staged files match the digests pinned in the manifest. A mismatch is
// refused before anything runs, so the caller can still make a real launch. Production never uses this file.
//
// A reply carries stage: "done" (the call ran), "pre" (refused before dispatch) or "post" (the call threw
// after it began; the caller must not replay it). The request id is echoed in every reply.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';

const MAX_LINE = 1 << 20;
const manifest = JSON.parse(process.argv[2]);
const cli = await import(pathToFileURL(manifest.cli).href);

function reply(o) {
  process.stdout.write(JSON.stringify(o) + '\n');
}

function digest(file) {
  return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

// The directories the launcher and the kernel run from. Each must resolve, through any symlink, to the same place under the request's own home.
const STAGED_DIRS = ['.local/bin', '.local/share/agent-harness/obligation_kernel'];

// Returns null when the request's home is staged exactly as the manifest pins it, else the name of the first mismatch.
function checkStaged(req) {
  let home;
  try { home = fs.realpathSync(req.home); } catch { return 'no-home'; }
  if (req.bin !== path.join(req.home, '.local', 'bin', 'obl')) return 'bin-path';
  try { if (fs.realpathSync(req.bin) !== path.join(home, '.local', 'bin', 'obl')) return 'bin-canonical'; } catch { return 'bin-missing'; }
  for (const dir of STAGED_DIRS) {
    let real;
    try { real = fs.realpathSync(path.join(req.home, dir)); } catch { return 'dir-missing:' + dir; }
    if (real !== path.join(home, dir)) return 'dir-canonical:' + dir;
  }
  for (const f of manifest.files) {
    const file = path.join(req.home, f.home);
    let st;
    try { st = fs.lstatSync(file); } catch { return 'missing:' + f.home; }
    if (!st.isFile()) return 'not-regular:' + f.home;
    if (f.mode !== undefined && (st.mode & 0o777) !== f.mode) return 'mode:' + f.home;
    if (digest(file) !== f.sha256) return 'digest:' + f.home;
  }
  return null;
}

function isStr(v) { return typeof v === 'string'; }

function handle(line) {
  if (line.length > MAX_LINE) return reply({ id: null, stage: 'pre', error: 'too-long' });
  let req;
  try { req = JSON.parse(line); } catch { return reply({ id: null, stage: 'pre', error: 'bad-request' }); }
  const id = req && isStr(req.id) ? req.id : null;
  if (id === null) return reply({ id: null, stage: 'pre', error: 'no-id' });
  if (!Array.isArray(req.argv) || !req.argv.every(isStr) || req.argv.length === 0) return reply({ id, stage: 'pre', error: 'bad-argv' });
  if (!isStr(req.home) || !path.isAbsolute(req.home) || !isStr(req.cwd) || !path.isAbsolute(req.cwd)) return reply({ id, stage: 'pre', error: 'bad-paths' });
  if (!isStr(req.bin) || !path.isAbsolute(req.bin)) return reply({ id, stage: 'pre', error: 'bad-bin' });
  if (!req.env || typeof req.env !== 'object' || !Object.values(req.env).every(isStr)) return reply({ id, stage: 'pre', error: 'bad-env' });
  if (!isStr(req.stdin)) return reply({ id, stage: 'pre', error: 'bad-stdin' });
  const why = checkStaged(req);
  if (why !== null) return reply({ id, stage: 'pre', error: why });
  let out;
  try {
    out = cli.storeCall({ argv: req.argv, stdin: Buffer.from(req.stdin, 'base64'), env: req.env, home: req.home, cwd: req.cwd });
  } catch (e) {
    return reply({ id, stage: 'post', error: 'store-call-threw' });
  }
  return reply({ id, stage: 'done', code: out.code, stdout: out.stdout, stderr: out.stderr, lock: out.lock });
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', handle);
rl.on('close', () => process.exit(0));

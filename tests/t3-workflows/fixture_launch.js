// Linux forks the entire Node worker for each execFile. Delegate only ordinary
// Git, readonly sqlite3, preflight, evidence and verification to a small parent.
// Only callers using runCommand's single stdin.end and callback qualify.
// First calls, concurrent requests and fault cases retain native execFile.
const { Writable } = require('node:stream');
const { spawn } = require('node:child_process');
const path = require('node:path');
const readline = require('node:readline');

let helper;
let pending;
const started = new Set();

function open() {
  const child = spawn('python3', ['-IB', path.join(__dirname, 'fixture_launch.py')], {
    cwd: __dirname, env: { PATH: process.env.PATH }, stdio: ['pipe', 'pipe', 'inherit'],
  });
  readline.createInterface({ input: child.stdout }).on('line', line => {
    const done = pending;
    pending = null;
    child.stdin.unref();
    child.stdout.unref();
    done(...JSON.parse(line));
  });
  child.unref();
  child.once('close', () => {
    if (helper !== child) return;
    const done = pending;
    helper = pending = null;
    if (done) {
      process.exitCode = 1;
      done(null, '', 'fixture launcher exited before responding');
    }
  });
  return child;
}

function launch(bin, args, opts, cb) {
  if (process.platform !== 'linux' || process.env.T3_WF_NODE_ISOLATED === '1' || process.env.CI_OLD_SUITE === '1') return;
  if (pending || !Array.isArray(args) || typeof cb !== 'function') return;
  if (!opts || Object.keys(opts).some(k => !['cwd', 'env', 'timeout', 'encoding', 'maxBuffer'].includes(k))) return;
  const binary = opts.encoding === 'buffer' && opts.maxBuffer === Infinity && opts.timeout === undefined;
  if (!binary && (opts.encoding !== 'utf8' || !(opts.timeout >= 10000) || !opts.maxBuffer)) return;
  const evidence = binary && bin === 'python3' && args[0] === '-IB' &&
    args[1] === path.join(process.env.HOME, '.local/share/agent-harness/workflow_clients/land-evidence.py');
  const git = bin === 'git' && (binary || args[0] === '-C');
  if (binary && !evidence && !git) return;
  const read = path.basename(bin) === 'sqlite3' && args.length === 3 && args[0] === '-readonly' && args[1] === '-json';
  const tier0 = bin === 'python3' && args.length === 4 && args[0] === '-IB' &&
    args[1] === path.join(process.env.HOME, '.local/share/agent-harness/workflow_clients/tier0-preflight.py') &&
    args[2] === '--base' && /^[a-f0-9]{40}$/.test(args[3]);
  const verify = bin === path.resolve(__dirname, '../../dot_local/bin/executable_vouch') &&
    args.length === 3 && args[0] === 'verify' && args[1] === '--json';
  if (!git && !read && !tier0 && !verify && !evidence) return;
  const key = evidence ? 'land-evidence' : bin;
  if (!started.has(key)) { started.add(key); return; } // First call always via native execFile.
  helper ??= open();
  helper.stdout.ref();
  helper.stdin.ref();
  pending = (code, out, err) => {
    if (binary) {
      out = Buffer.from(out, 'base64');
      err = Buffer.from(err, 'base64');
    }
    const limit = opts.maxBuffer;
    const over = [out, err].some(s => Buffer.byteLength(s) > limit);
    const error = over || code !== 0 ? Object.assign(new Error(err.toString() || 'fixture command failed'), {
      code: over ? 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER' : code, killed: false,
    }) : null;
    cb(error, out, err);
  };
  const request = { argv: [bin, ...args], cwd: opts.cwd ?? process.cwd(), env: { ...(opts.env ?? process.env) }, timeout: opts.timeout ?? null, binary };
  let input = '';
  return { stdin: new Writable({
    write(chunk, encoding, done) { input += chunk.toString(); done(); },
    final(done) { helper.stdin.write(JSON.stringify({ ...request, input }) + '\n', done); },
  }) };
}

module.exports = { launch };

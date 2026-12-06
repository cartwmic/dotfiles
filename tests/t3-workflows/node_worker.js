// One long-lived node process that runs many test scenarios, one after another, so the suite pays for Node's start and for stripping the workflow
// files' types once, not once per scenario (see node_worker.py, which starts it and sends the scenarios).
//
//   node node_worker.js REQUEST_FD RESPONSE_FD
//
// Requests arrive as JSON lines on REQUEST_FD: { src, argv, env }, `env` being the whole environment. `src` is a script written to run as `node -e src ...argv`; it runs here as the body of an
// async function. The answer is one JSON line on RESPONSE_FD: { rc, stdout, stderr }, what `node -e` would have returned. The two fds are pipes of their own:
// a scenario's child processes inherit stdout and stderr, never these.
//
// Every request sets the whole environment and argv afresh. After every scenario the rest is put back the way it was: exit code, console, process.exit,
// `exit` listeners (run once, then dropped, as at the end of a process) and any new global. A scenario that leaves something behind would give the next one a different
// answer than a fresh node would, and node_worker.py's contract test holds that line.
const fs = require('node:fs');
const util = require('node:util');
const readline = require('node:readline');

const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const [requestFd, responseFd] = process.argv.slice(2).map(Number);
const realOn = process.on;
const realExit = process.exit;

class ExitSignal extends Error {
  constructor(code) { super(`process.exit(${code})`); this.code = code; }
}

// A rejection or a thrown error nobody caught would end a fresh node with a non-zero exit; here it is charged to the scenario that was running.
let late = null;
realOn.call(process, 'unhandledRejection', (e) => { late = late || e; });
realOn.call(process, 'uncaughtException', (e) => { late = late || e; });

async function runOne(req) {
  const globals = new Set(Object.getOwnPropertyNames(globalThis));
  const out = [];
  const err = [];
  const consoleOwn = {};
  const exits = [];
  for (const k of ['log', 'info', 'debug']) { consoleOwn[k] = console[k]; console[k] = (...a) => out.push(util.format(...a)); }
  for (const k of ['error', 'warn']) { consoleOwn[k] = console[k]; console[k] = (...a) => err.push(util.format(...a)); }
  process.on = function (ev, fn) { if (ev === 'exit') { exits.push(fn); return this; } return realOn.call(this, ev, fn); };
  process.exit = (code) => { throw new ExitSignal(code === undefined ? 0 : code); };
  process.argv = [process.execPath, ...req.argv];
  for (const k of Object.keys(process.env)) delete process.env[k];
  Object.assign(process.env, req.env);   // the caller's whole environment, as a fresh node would start with
  late = null;
  let rc = 0;
  try {
    await new AsyncFunction('require', req.src)(require);
    if (globalThis.__scenarioDone) await globalThis.__scenarioDone;
    await new Promise((resolve) => setImmediate(resolve));
    if (late) throw late;
  } catch (e) {
    if (e instanceof ExitSignal) rc = e.code;
    else { err.push(String((e && e.stack) || e)); rc = 1; }
  }
  if (rc === 0 && process.exitCode) rc = Number(process.exitCode);   // a scenario that set process.exitCode ends a fresh node with it
  for (const fn of exits) { try { fn(rc); } catch (e) { err.push(String((e && e.stack) || e)); } }
  for (const k of Object.keys(consoleOwn)) console[k] = consoleOwn[k];
  process.on = realOn;
  process.exit = realExit;
  process.exitCode = undefined;
  for (const k of Object.getOwnPropertyNames(globalThis)) if (!globals.has(k)) delete globalThis[k];
  return { rc, stdout: out.join('\n') + (out.length ? '\n' : ''), stderr: err.join('\n') + (err.length ? '\n' : '') };
}

(async () => {
  const lines = readline.createInterface({ input: fs.createReadStream(null, { fd: requestFd }), crlfDelay: Infinity });
  for await (const line of lines) {
    if (!line.trim()) continue;
    let answer;
    try { answer = await runOne(JSON.parse(line)); } catch (e) { answer = { rc: 1, stdout: '', stderr: `worker: ${(e && e.stack) || e}\n` }; }
    fs.writeSync(responseFd, JSON.stringify(answer) + '\n');
  }
  realExit(0);
})();

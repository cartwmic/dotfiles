#!/usr/bin/env python3
"""Tests for the native `vouch` workflow (dot_t3/workflows/vouch.ts, F1.1, dotfiles#1324).

The workflow runs against a strict T3 mock, but the commands it shells out to are the real ones: the standalone `vouch` command
(dot_local/bin/executable_vouch) and the auditing skill's `check_verdict.py`. Only the reader and repair agents are scripted: a scenario says what
each reader writes to its verdict file. What the tests hold fixed: the workflow passes a file only when `vouch verify` exits 0, never on a reader's reply
text; a diff-only round still records all three checks; a reader never has the writer's name.

    python3 tests/t3-workflows/test_vouch_workflow.py

The reader and repair models come from a copy of the live seat model file (tests/seat-models/fixtures/seat-models.json) (the builder_small and builder seats), read by the repo's real loader.
"""
import atexit
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
import old_suite  # noqa: E402
from old_suite import pruned  # noqa: E402
import node_worker  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
WF = REPO / "dot_t3/workflows/vouch.ts"
VOUCH = REPO / "dot_local/bin/executable_vouch"
VERDICT = REPO / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts/check_verdict.py"
VOUCH_HELPER = Path(__file__).resolve().parent / "vouch_helper.py"
MODELS = REPO / "tests/seat-models/fixtures/seat-models.json"
SEATS_POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"  # t3_adapters: the fast reader's effort per harness (AGENT-41 run 3)
TS_LOADER = Path(__file__).resolve().parent / "ts_loader.js"
SEATS = json.loads(MODELS.read_text(encoding="utf-8"))
CHECKS_MD = REPO / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/references/checks.md"
GOLDEN = json.loads((Path(__file__).resolve().parent / "vouch_main_briefs.json").read_text(encoding="utf-8"))  # the briefs main wrote before `fast` existed
# Test-edit: vouch.ts now judges churn from round 2 through its own VOUCH_CHURN_BIN (change reads CHANGE_CHURN_BIN). These tests predate the judge and
# expect the rounds they always had, so the fake judge answers "progress", which never stops a run. Without it the real judge errors and ends runs early.
_CHURN_DIR = tempfile.mkdtemp(prefix="vouch-churn-")
atexit.register(shutil.rmtree, _CHURN_DIR, True)
_CHURN_BIN = Path(_CHURN_DIR) / "agent-check"
_CHURN_BIN.write_text('#!/bin/sh\ncat >/dev/null\necho \'{"verdict":"progress","summary":"fake judge: progress","source":"model"}\'\n', encoding="utf-8")
_CHURN_BIN.chmod(0o755)
os.environ["VOUCH_CHURN_BIN"] = str(_CHURN_BIN)

_HELPER_STATE = {"proc": None, "dir": None, "req": None, "resp": None, "contract_ran": False}


def _stop_helper():
    proc = _HELPER_STATE["proc"]
    if proc is not None:
        try:
            fd = os.open(_HELPER_STATE["req"], os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(fd, b"__QUIT__\n")
            finally:
                os.close(fd)
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        _HELPER_STATE["proc"] = None
    if _HELPER_STATE["dir"] is not None:
        shutil.rmtree(_HELPER_STATE["dir"], ignore_errors=True)
        _HELPER_STATE["dir"] = None


atexit.register(_stop_helper)


def _ensure_helper():
    if _HELPER_STATE["proc"] is not None and _HELPER_STATE["proc"].poll() is None:
        return _HELPER_STATE["req"], _HELPER_STATE["resp"]
    _stop_helper()
    td = tempfile.mkdtemp(prefix="vouch-helper-")
    req = os.path.join(td, "req.fifo")
    resp = os.path.join(td, "resp.fifo")
    os.mkfifo(req)
    os.mkfifo(resp)
    proc = subprocess.Popen([_sys.executable, str(VOUCH_HELPER), req, resp], stdin=subprocess.DEVNULL)
    _HELPER_STATE.update(proc=proc, dir=td, req=req, resp=resp)
    return req, resp

HARNESS = r"""
const os = require('node:os'); const fs = require('node:fs'); const path = require('node:path');
const crypto = require('node:crypto');
const [wfPath, scenarioJson, tsLoaderPath] = process.argv.slice(1);
const { loadTs } = require(tsLoaderPath);
const sc = JSON.parse(scenarioJson);
const root = sc.sharedRoot || fs.mkdtempSync(path.join(os.tmpdir(), 'vouch-wf-'));
if (!sc.sharedRoot) process.on('exit', () => { try { fs.rmSync(root, { recursive: true, force: true }); } catch {} });
fs.mkdirSync(root, { recursive: true });
// The node worker is one process for the whole suite: a clock offset or a probe list from one scenario must not reach the next, so each scenario starts from the real Date.now.
if (!globalThis.__realNow) globalThis.__realNow = Date.now.bind(Date);
Date.now = globalThis.__realNow; globalThis.__off = 0; globalThis.__probes = [];
if (sc.clock) { const realNow = globalThis.__realNow; Date.now = () => realNow() + globalThis.__off; }
process.env.XDG_STATE_HOME = path.join(root, 'state'); process.env.HOME = path.join(root, 'home');
process.env.VOUCH_LOG = path.join(root, 'state', 'vouch.jsonl'); process.env.VOUCH_BIN = sc.vouchBin;
process.env.SEAT_MODELS_PATH = sc.seatModels;
process.env.SEATS_POLICY_PATH = sc.seatsPolicy;
fs.mkdirSync(process.env.HOME, { recursive: true });
// `t3 thread send <id> -` as the run-end notice calls it: a recorder (ASK_OWNER_T3_BIN), so no run ever messages a real thread. It appends { args, stdin } to t3-sends.jsonl and exits 0 (or 1 when sc.sendFails).
const t3SendLog = path.join(root, 't3-sends.jsonl');
const sendsBefore = fs.existsSync(t3SendLog) ? fs.readFileSync(t3SendLog, 'utf8').trim().split('\n').filter(Boolean).length : 0;
fs.mkdirSync(path.join(root, 't3-bin'), { recursive: true });
fs.writeFileSync(path.join(root, 't3-bin', 't3'), `#!${process.execPath}
const fs = require('fs'); let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => { fs.appendFileSync(${JSON.stringify(t3SendLog)}, JSON.stringify({ args: process.argv.slice(2), stdin: inp }) + '\\n'); process.exit(${sc.sendFails ? 1 : 0}); });
`, { mode: 0o755 });
// sc.liveNotice (only the opt-in live test sets it): the recorder also forwards the message to the REAL t3 with the real environment, and the notice goes to the real Coordinator thread id.
if (sc.liveNotice) {
  fs.writeFileSync(path.join(root, 't3-bin', 't3'), `#!${process.execPath}
const fs = require('fs'); let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  const r = require('node:child_process').spawnSync(${JSON.stringify(sc.liveNotice.t3)}, process.argv.slice(2), { input: inp, encoding: 'utf8', env: ${JSON.stringify(sc.liveNotice.env)} });
  fs.appendFileSync(${JSON.stringify(t3SendLog)}, JSON.stringify({ args: process.argv.slice(2), stdin: inp, realExit: r.status, realStdout: r.stdout, realStderr: r.stderr }) + '\\n'); process.exit(r.status === null ? 1 : r.status);
});
`, { mode: 0o755 });
}
process.env.ASK_OWNER_T3_BIN = path.join(root, 't3-bin', 't3');
if (sc.noThread) delete process.env.AGENT_COORDINATOR_THREAD_ID; else process.env.AGENT_COORDINATOR_THREAD_ID = sc.liveNotice ? sc.liveNotice.threadId : 'coord-thread';

const mkYieldable = (thunk) => ({ _kind: 'yieldable', [Symbol.iterator]: function* () { return yield thunk; } });
const allCalls = []; const agentCalls = []; const stepNames = []; const diffs = {}; const secondReads = {};
const Effect = {
  fn: (genFn) => (...args) => ({ _kind: 'effect', genFn, args }),
  // a real Effect can be yielded from another generator (`yield* readEffect(r)`); so can this one
  gen: (genFn) => { const eff = { _kind: 'effect', genFn, args: [], [Symbol.iterator]: function* () { return yield () => run(eff); } }; return eff; },
  all: (effects, opts) => { allCalls.push({ n: effects.length, concurrency: opts && opts.concurrency }); return mkYieldable(() => effects.map((e) => run(e))); },
  // a promise-returning thunk is a yielded step the driver awaits (the run-end notice runs `t3 thread send` this way)
  promise: (thunk) => Object.assign(mkYieldable(() => thunk()), { _eff: async () => ({ ok: await thunk() }) }),
  // The encode middleware of the payload's `project` (vouch-project-check block) runs on these: an effect is { _eff: async () => ({ ok }) or ({ err }) }.
  succeed: (v) => ({ _eff: async () => ({ ok: v }) }),
  flatMap: (e, f) => ({ _eff: async () => { const r = await e._eff(); return r.err ? r : f(r.ok)._eff(); } }),
  mapError: (e, f) => ({ _eff: async () => { const r = await e._eff(); return r.err ? { err: f(r.err) } : r; } }),
};
if (sc.noAll) delete Effect.all;
// `Schema.String` is a String object ('string' once printed) so `.check(filter)` exists, as in Effect; `check` and `makeFilter` keep the filter, and encoding with it fails with { issue: { message } }.
const SchemaString = Object.assign(new String('string'), { check: (filter) => ({ _filter: filter }) });
const Schema = {
  Struct: (x) => x, String: SchemaString, Boolean: 'boolean', Number: 'number', Literals: (x) => x, NullOr: (x) => x, optionalKey: (x) => x,
  makeFilter: (fn) => fn,
  encodeUnknownEffect: (schema) => (value) => ({ _eff: async () => ({ err: { issue: { message: schema._filter(value) } } }) }),
  // curried and encode-only, as in Effect: the encode of the wrapped schema runs the function against an effect that holds Some(value)
  middlewareEncoding: (fn) => (base) => ({ _mw: true, base, encode: (v) => fn({ _eff: async () => ({ ok: Option.some(v) }) })._eff() }),
};
const Option = { some: (value) => ({ _tag: 'Some', value }), none: () => ({ _tag: 'None' }), isSome: (o) => o._tag === 'Some' };
// Synchronous until a yielded value is a promise; then it returns a promise that carries on from there, as T3's event loop does for an awaited command.
function drive(it, first) {
  let next = first();
  while (!next.done) {
    const y = next.value; const value = typeof y === 'function' ? y() : y;
    if (value && typeof value.then === 'function') return value.then((v) => drive(it, () => it.next(v)));
    next = it.next(value);
  }
  return next.value;
}
function run(eff) {
  if (!eff || eff._kind !== 'effect') throw new Error(`Expected Effect object, got ${typeof eff}`);
  const it = eff.genFn(...eff.args);
  return drive(it, () => it.next());
}
const registered = [];
const sha = (f) => crypto.createHash('sha256').update(fs.readFileSync(f)).digest('hex');

function behave(name, opts) {
  const brief = String(opts.brief);
  if (name.startsWith('read-')) {
    if (sc.lowerDuringRead && !globalThis.__lowered) { globalThis.__lowered = true; vouchCmd('lower', /File to check: (\S+)/.exec(brief)[1], 'read-only', '--by', 'sneaky', '--reason', 'lowered while the readers read'); }
    const round = Number(/^read-r(\d+)-/.exec(name)[1]);
    const dm = /(\S+CHANGE\.diff)/.exec(brief); if (dm && fs.existsSync(dm[1])) diffs[name] = fs.readFileSync(dm[1], 'utf8'); // the diff as the reader sees it
    const reader = /Your reader name is: (\S+)/.exec(brief)[1];
    const file = /File to check: (\S+)/.exec(brief)[1];
    for (const m of brief.matchAll(/Verdict file for (\w+): (\S+)/g)) {
      const check = m[1]; const out = m[2];
      const what = (sc.verdicts[`${round}:${check}`] || sc.verdicts[`*:${check}`] || sc.verdicts['*'] || 'PASS');
      if (what === 'MISSING') continue;
      const hash = what === 'WRONG-SHA' ? '0'.repeat(64) : sha(file);
      const who = what === 'WRITER-NAME' ? sc.payload.writer : reader;
      // a FAIL check lists one untagged repair; a PASS check lists none (the severity gate fails a PASS that lists an untagged item)
      // On the scoped default a failed check always has a report that cites line 1 (a check with no report is `unscoped` and gets no repairer); `reports[key] = null` opts one check out.
      const scopedDefault = sc.payload.gate !== 'all' && sc.payload.repair !== 'agent' && !sc.noDefaultReports;
      const custom = sc.reports && sc.reports[`${round}:${check}`];
      if (sc.writeReports || sc.driftReport || custom !== undefined || (scopedDefault && what !== 'PASS')) {
        const rm = new RegExp(`Report: (\\S+${check}-r${round}\\.md)`).exec(brief);
        if (rm && custom === null) { /* no report for this check */ }
        else if (rm && custom !== undefined) fs.writeFileSync(rm[1], custom);
        else if (rm) fs.writeFileSync(rm[1], `${what === 'PASS' ? 'Repairs: none\n' : scopedDefault ? 'Repairs\n1. Line 1: fix it\n' : 'Repairs\n1. fix it\n'}${sc.driftReport ? '\n## Drift (not repairs)\n- moved later\n' : ''}`);
      }
      fs.writeFileSync(out, `check: ${check}\nfile-sha256: ${hash}\nreader: ${who}\nverdict: ${what === 'FAIL' ? 'FAIL' : 'PASS'}\n\nreason\n`);
    }
  } else if (name.startsWith('second-read-')) {
    // the second reader: CONFIRMED for every key of its lines file unless the scenario says otherwise. sc.secondRead = { <round>: { withdraw: [keys], omit: [keys], noFile: true, tamper: [targets], rows: [raw rows] } }
    const round = Number(/^second-read-r(\d+)/.exec(name)[1]);
    const k = (sc.secondRead || {})[round] || {};
    const linesPath = /\): (\S+SECOND-READ-LINES\.md)/.exec(brief)[1];
    const verdictPath = /Write exactly one file: (\S+SECOND-READ\.md)\./.exec(brief)[1];
    const file = /Repaired file \(the candidate[^)]*\): (\S+)/.exec(brief)[1];
    const readCopy = /as the round's readers read it: (\S+)/.exec(brief)[1];
    const diffPath = /The diff from that copy to the repaired file: (\S+)/.exec(brief)[1];
    const keys = fs.readFileSync(linesPath, 'utf8').split('\n').filter(Boolean);
    secondReads[name] = { keys, brief };
    if (!k.noFile) fs.writeFileSync(verdictPath, [...keys.filter((x) => !(k.omit || []).includes(x)).map((x) => `${x}: ${(k.withdraw || []).includes(x) ? 'WITHDRAW the new words do not stand' : 'CONFIRMED'}`), ...(k.rows || [])].join('\n') + '\n');
    const dir = path.dirname(readCopy);
    for (const t of k.tamper || []) {
      if (t === 'owner') fs.appendFileSync(file, 'SNEAKED INTO THE OWNER FILE\n');
      else if (t === 'asread') fs.writeFileSync(readCopy, 'TAMPERED AS-READ LINE\n' + fs.readFileSync(readCopy, 'utf8'));
      else if (t === 'plan') fs.writeFileSync(path.join(dir, 'REPAIR-PLAN.json'), JSON.stringify({ agent_items: [], checked: [], allowed_lines: [1] }));
      else if (t === 'brief') fs.writeFileSync(path.join(dir, 'REPAIR-BRIEF.md'), 'TAMPERED BRIEF\n');
      else if (t === 'lines') fs.writeFileSync(linesPath, 'Line 1\n');
      else if (t === 'diff') fs.writeFileSync(diffPath, 'TAMPERED DIFF\n');
      else if (t === 'snap') fs.appendFileSync(path.join(dir, 'second-read-snap', fs.readdirSync(path.join(dir, 'second-read-snap')).find((n) => n.startsWith('candidate-'))), 'TAMPERED SNAPSHOT\n');
    }
  } else if (name.startsWith('repair-')) {
    const round = Number(/^repair-r(\d+)/.exec(name)[1]);
    const lines = (sc.repairLines || {})[round] ?? 1;
    const file = /File: (\S+)/.exec(brief)[1];
    if (sc.breakBaseInRound === round) fs.rmSync(path.join(path.dirname(file), 'vouch-out', 'r1', 'report.md'), { force: true }); // `diff` then exits 2
    if (sc.writeBinaryInRound === round) {
      fs.writeFileSync(file, Buffer.from([0x00, 0x01, 0x02, 0xff, 0xfe, round]));
    } else if (sc.repairEdits && sc.repairEdits[round]) {
      // scripted edits of the scoped tests: [{ replace: [n, text] }, { insertAfter: [n, text] }, { append: text }, { delete: n }], line numbers of the file as the repairer opened it
      const rows = fs.readFileSync(file, 'utf8').split('\n');
      const out = rows.map((r) => [r]);
      for (const e of sc.repairEdits[round]) {
        if (e.replace) out[e.replace[0] - 1] = [e.replace[1]];
        else if (e.delete) out[e.delete - 1] = [];
        else if (e.insertAfter) out[e.insertAfter[0] - 1].push(e.insertAfter[1]);
        else if (e.append !== undefined) out.splice(out.length - (rows[rows.length - 1] === '' ? 1 : 0), 0, [e.append]);
      }
      fs.writeFileSync(file, out.flat().join('\n'));
    } else if (sc.payload.repair !== 'agent' && sc.payload.gate !== 'all') {
      // scoped default: the repairer edits next to the line the default report cites (line 1), so its work survives the scope check
      const rows = fs.readFileSync(file, 'utf8').split('\n');
      const add = Array.from({ length: lines }, (_, i) => `repair r${round} line ${i}`);
      rows.splice(1, 0, ...add);
      if (lines) fs.writeFileSync(file, rows.join('\n'));
    } else {
      for (let i = 0; i < lines; i++) fs.appendFileSync(file, `repair r${round} line ${i}\n`);
    }
  }
}
const T3 = {
  workflow: (name, opts, body) => { if (typeof body !== 'function') throw new Error('body must be Effect.fn'); registered.push({ name, opts, body }); },
  step: (name, _o, eff) => {
    if (typeof eff === 'function') throw new Error(`step(${name}) received a function instead of an Effect`);
    if (!eff || eff._kind !== 'effect') throw new Error(`step(${name}) did not receive an Effect`);
    if (stepNames.includes(name)) throw new Error(`step name used twice (the journal is keyed by name): ${name}`);
    return mkYieldable(() => { stepNames.push(name); return run(eff); });
  },
  agent: (name, opts) => {
    if (agentCalls.some((c) => c.name === name)) throw new Error(`agent name used twice: ${name}`);
    if (!opts || typeof opts.model !== 'object' || !opts.model.instanceId || !opts.model.model) throw new Error(`agent(${name}) model must be { instanceId, model }`);
    if (opts.model.options !== undefined) {
      if (!Array.isArray(opts.model.options)) throw new Error(`agent(${name}) model.options must be an array of { id, value }`);
      for (const e of opts.model.options) if (!(e && typeof e.id === 'string' && e.id && (typeof e.value === 'boolean' || (typeof e.value === 'string' && e.value)))) throw new Error(`agent(${name}) bad option ${JSON.stringify(e)}`);
    }
    agentCalls.push({ name, opts });
    if (sc.throwAt === name) return mkYieldable(() => { throw new Error('agent step threw: ' + name); });
    if (sc.clock) globalThis.__off += (sc.clock.agentMs || 0);
    return mkYieldable(() => { behave(name, opts); if (sc.probeLock) { const lp = globalThis.__lockFor(); (globalThis.__probes = globalThis.__probes || []).push({ name, ageMs: fs.existsSync(lp) ? Date.now() - JSON.parse(fs.readFileSync(lp, 'utf8')).heartbeat : null }); } if (sc.stealLockAt === name) globalThis.__writeLock('other-run', 0); if (sc.foreignEditAt === name) fs.appendFileSync(/File to check: (\S+)/.exec(String(opts.brief))[1], 'OWNER EDIT\n'); if (sc.ownLockAt && sc.ownLockAt.at === name) { if (sc.ownLockAt.ageMs === null) fs.rmSync(globalThis.__lockFor(), { force: true }); else globalThis.__writeLock(sc.runId, sc.ownLockAt.ageMs); } return { value: 'VERDICT: PASS', thread: { id: 't-' + name } }; });
  },
};
const cp = require('node:child_process');
const realExecFileSync = cp.execFileSync;
const realSpawnSync = cp.spawnSync;
let reqFd = null, respFd = null;
const scriptWarm = require(tsLoaderPath).inprocState.vouchScripts;   // per worker, not per scenario: node_worker keeps this module cached, so the first call of each script is the only real launch in the worker
function callVouchHelper(args, extra) {
  if (reqFd === null) {
    reqFd = fs.openSync(sc.vouchReqFifo, fs.constants.O_RDWR);
    respFd = fs.openSync(sc.vouchRespFifo, fs.constants.O_RDWR);
  }
  fs.writeSync(reqFd, JSON.stringify({ argv: args, env: { ...process.env }, ...(extra || {}) }) + '\n');
  const chunks = [];
  const buf = Buffer.alloc(65536);
  while (true) {
    const n = fs.readSync(respFd, buf, 0, buf.length, null);
    if (n <= 0) break;
    const slice = Buffer.from(buf.subarray(0, n));
    chunks.push(slice);
    if (slice.includes(10)) break;
  }
  return JSON.parse(Buffer.concat(chunks).toString('utf8').trim());
}
if (sc.vouchReqFifo && sc.vouchRespFifo) {
  cp.execFileSync = function (cmd, args, opts) {
    if (cmd === sc.vouchBin) {
      const ans = callVouchHelper(args || []);
      if (ans.status !== 0) {
        const err = new Error(`Command failed: ${cmd}`);
        err.status = ans.status; err.stdout = ans.stdout; err.stderr = ans.stderr;
        throw err;
      }
      return ans.stdout;
    }
    // check_verdict.py and repair_scope.py (python3 -I <script> ...), synchronous, with a utf8 result and no input, cwd or env of its own: the first call per
    // worker launches for real; later calls run in vouch_helper.py under the caller's env and cwd. Anything else stays a real launch.
    const scriptName = cmd === 'python3' && Array.isArray(args) && args[0] === '-I' && typeof args[1] === 'string' ? require('node:path').basename(args[1]) : '';
    if (['check_verdict.py', 'repair_scope.py'].includes(scriptName) && opts && opts.encoding === 'utf8' && opts.input === undefined && opts.cwd === undefined &&
        opts.env === undefined && (opts.timeout === undefined || opts.timeout >= 1000)) {
      if (scriptWarm.has(scriptName)) {
        const ans = callVouchHelper(args.slice(2), { script: args[1], cwd: process.cwd() });
        if (!ans.fallback) {
          if (ans.status !== 0) {
            const err = new Error(`Command failed: ${cmd} ${args.join(' ')}\n${ans.stderr}`);
            err.status = ans.status; err.stdout = ans.stdout; err.stderr = ans.stderr;
            throw err;
          }
          return ans.stdout;
        }
      }
      scriptWarm.add(scriptName);
    }
    return realExecFileSync.apply(this, arguments);
  };
  cp.spawnSync = function (cmd, args, opts) {
    if (cmd === sc.vouchBin) {
      const ans = callVouchHelper(args || []);
      return { status: ans.status, stdout: ans.stdout, stderr: ans.stderr };
    }
    return realSpawnSync.apply(this, arguments);
  };
  process.on('exit', () => {
    cp.execFileSync = realExecFileSync;
    cp.spawnSync = realSpawnSync;
    if (reqFd !== null) { try { fs.closeSync(reqFd); } catch {} reqFd = null; }
    if (respFd !== null) { try { fs.closeSync(respFd); } catch {} respFd = null; }
  });
}
// Async verification runs the real CLI in a fresh child, like the other
// workflow checks. Leave the native first scenario and isolated runs alone.
const { launch } = require(path.join(path.dirname(tsLoaderPath), 'fixture_launch.js'));
const commands = { ...cp, execFile(bin, args, opts, cb) {
  if (sc.vouchReqFifo && bin === sc.vouchBin) {
    const child = launch(bin, args, opts, cb);
    if (child) return child;
  }
  return cp.execFile(bin, args, opts, cb);
} };
loadTs(wfPath, { T3, Effect, Schema, Option, require: id => id === 'node:child_process' ? commands : require(id) });
const wf = registered.find((w) => w.name === 'vouch');

// `projectChecks`: run the payload's `project` encode (the launch-time check) for each value with sc.projectEnv, and print what it said and what it logged. No run is made.
if (sc.projectChecks) {
  Object.assign(process.env, sc.projectEnv || {});
  const results = [];
  for (const v of sc.projectChecks) {
    const r = await wf.opts.payload.project.encode(v);
    results.push(r.err ? { accepted: false, message: r.err.message } : { accepted: true });
  }
  const logFile = path.join(root, 'state', 'agent-ops', 'workflows.jsonl');
  const rows = fs.existsSync(logFile) ? fs.readFileSync(logFile, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : [];
  console.log(JSON.stringify({ wired: wf.opts.payload.project._mw === true, base: String(wf.opts.payload.project.base), results, rows }));
  process.exit(0);
}

const dir = path.join(root, 'work'); fs.mkdirSync(dir, { recursive: true });
const file = path.join(dir, sc.fileName || 'report.md'); if (!(sc.sharedRoot && fs.existsSync(file))) fs.writeFileSync(file, sc.fileText !== undefined ? sc.fileText : sc.fileLines ? Array.from({ length: sc.fileLines }, (_, i) => `line ${i}\n`).join('') : 'the report\n');
for (const [rel, body] of Object.entries(sc.ctxFiles || {})) { const f = path.join(root, rel); fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, typeof body === 'string' ? body : 'x'.repeat(body.repeat)); }
const vouchCmd = (...a) => cp.spawnSync(sc.vouchBin, a, { encoding: 'utf8' });
// bytes already on record at a lighter level, as a caller who vouched an earlier answer would leave them
if (sc.seed === 'answer') vouchCmd('add', file, '--by', 'seed', '--level', 'answer');
if (sc.seed === 'lowered') { vouchCmd('add', file, '--by', 'seed', '--level', 'sign-off'); vouchCmd('lower', file, 'read-only', '--by', 'seed', '--reason', 'seeded'); }
if (sc.seedStaleVerdicts) {
  const staleDir = path.join(sc.seedStaleDir ? sc.seedStaleDir.split('{ROOT}').join(root) : path.join(dir, 'vouch-out'), 'r1');
  fs.mkdirSync(path.join(staleDir, 'checks'), { recursive: true });
  for (const c of ['recall', 'precision', 'facts']) {
    fs.writeFileSync(path.join(staleDir, `VERDICT-${c}-report.md.md`), `check: ${c}\nfile-sha256: ${sha(file)}\nreader: stale-prior-reader-${c}\nverdict: PASS\n\nstale\n`);
    fs.writeFileSync(path.join(staleDir, 'checks', `${c}-r1.md`), 'stale report\n');
  }
}
const payload = { name: sc.name, file, project: '/p', bar: 'shared', verdictScript: sc.verdictScript, ...sc.payload };
if (payload.contextPaths) payload.contextPaths = payload.contextPaths.split('{ROOT}').join(root);
if (payload.outDir) payload.outDir = payload.outDir.split('{ROOT}').join(root);
const stateAgentOps = path.join(root, 'state', 'agent-ops');
const lockFor = (f) => path.join(stateAgentOps, 'vouch-locks', crypto.createHash('sha256').update(fs.realpathSync(f)).digest('hex').slice(0, 16) + '.json');
const nowMs = () => Date.now();
const writeLock = (holder, ageMs, outDir) => { const lp = lockFor(file); fs.mkdirSync(path.dirname(lp), { recursive: true }); fs.writeFileSync(lp, JSON.stringify({ holder, run: holder, file: fs.realpathSync(file), outDir: outDir || '', started: nowMs() - ageMs, heartbeat: nowMs() - ageMs })); };
globalThis.__writeLock = writeLock; globalThis.__lockFor = () => lockFor(file);
if (sc.seedLock) writeLock(sc.seedLock.holder, sc.seedLock.ageMs || 0, sc.seedLock.outDir);
if (sc.seedFolderLock) { fs.mkdirSync(sc.seedFolderLock.dir.split('{ROOT}').join(root), { recursive: true }); fs.writeFileSync(path.join(sc.seedFolderLock.dir.split('{ROOT}').join(root), '.vouch-run.lock'), JSON.stringify({ holder: sc.seedFolderLock.holder, run: sc.seedFolderLock.holder, file: '/other', outDir: sc.seedFolderLock.dir, started: nowMs(), heartbeat: nowMs() })); }
if (sc.onEndOnly) {
  let threw = null; try { await run(wf.opts.onEnd(payload, { id: sc.onEndOnly.id, outcome: sc.onEndOnly.outcome })); } catch (e) { threw = String(e && e.message); }
  const lp = lockFor(file);
  console.log(JSON.stringify({ threw, lockExists: fs.existsSync(lp), lock: fs.existsSync(lp) ? JSON.parse(fs.readFileSync(lp, 'utf8')) : null }));
  process.exit(0);
}
let result = null; let threw = null;
try { result = await run(sc.runId ? wf.body(payload, { id: sc.runId }) : wf.body(payload)); } catch (e) { threw = String(e && e.message); }
const sends = (fs.existsSync(t3SendLog) ? fs.readFileSync(t3SendLog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []).slice(sendsBefore);
const rows = fs.readFileSync(path.join(root, 'state', 'agent-ops', 'workflows.jsonl'), 'utf8').trim().split('\n').map((l) => JSON.parse(l)).filter((r) => !sc.sharedRoot || r.run === sc.name);
const lineagePath = path.join(stateAgentOps, 'vouch-lineage.jsonl');
const lineage = fs.existsSync(lineagePath) ? fs.readFileSync(lineagePath, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : [];
const lockPath = lockFor(file);
const lockNow = fs.existsSync(lockPath) ? JSON.parse(fs.readFileSync(lockPath, 'utf8')) : null;
const folders = fs.readdirSync(dir).filter((n) => n.startsWith('vouch-out'));
const recPath = path.join(dir, '.vouch', 'records.jsonl');
const records = fs.existsSync(recPath) ? fs.readFileSync(recPath, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : [];
const verify = require('node:child_process').spawnSync(sc.vouchBin, ['verify', file], { encoding: 'utf8' });
const ctxDir = path.join(dir, (result && result.outDir ? path.basename(result.outDir) : 'vouch-out'), 'context');
const context = fs.existsSync(ctxDir) ? Object.fromEntries(fs.readdirSync(ctxDir).map((n) => [n, fs.readFileSync(path.join(ctxDir, n), 'utf8').split(root).join('<ROOT>')])) : {};
const repairFiles = {};
if (result && result.outDir && fs.existsSync(result.outDir)) for (const r of fs.readdirSync(result.outDir).filter((n) => /^r\d+$/.test(n))) for (const n of fs.readdirSync(path.join(result.outDir, r)).filter((n) => /^(REPAIR-|SECOND-READ)/.test(n) && fs.statSync(path.join(result.outDir, r, n)).isFile())) repairFiles[`${r}/${n}`] = fs.readFileSync(path.join(result.outDir, r, n), 'utf8');
const archives = {};
if (result && result.outDir && fs.existsSync(result.outDir)) for (const r of fs.readdirSync(result.outDir).filter((n) => /^r\d+$/.test(n))) { const f = path.join(result.outDir, r, path.basename(file)); if (fs.existsSync(f)) archives[`${r}/${path.basename(file)}`] = fs.readFileSync(f, 'utf8'); }
console.log(JSON.stringify({ archives, finalText: fs.readFileSync(file, 'utf8'), repairFiles, probes: globalThis.__probes || [], threw, lineage, lockNow, folders, workDir: dir, onEndWired: typeof wf.opts.onEnd, payloadSchema: wf.opts.payload, diffs, secondReads, context, result, rows, records, allCalls, agentCalls: agentCalls.map((c) => ({ name: c.name, brief: c.opts.brief, model: c.opts.model, timeout: c.opts.timeout })), stepNames, sends, finalVerify: verify.status, finalSha: sha(file) }));
"""


def scenario(name, payload=None, verdicts=None, repair_lines=None, no_all=False, seat_models=None, default_folder=False, repair=None, verdict_script=None, **more):
    """Most scenarios pass an explicit outDir ({ROOT}/work/vouch-out) so their assertions name one folder; `default_folder=True` leaves outDir out (the new per-launch folder)."""
    return {
        **{('lowerDuringRead' if k == 'lower_during_read' else k): v for k, v in more.items()},
        "name": name, "payload": {"writer": "writer-w", **({} if default_folder else {"outDir": "{ROOT}/work/vouch-out"}), **({"repair": repair} if repair else {}), **(payload or {})}, "verdicts": verdicts or {}, "repairLines": repair_lines or {},
        "noAll": no_all, "vouchBin": str(VOUCH), "verdictScript": verdict_script or str(VERDICT), "seatModels": seat_models or str(MODELS), "seatsPolicy": str(SEATS_POLICY),
    }


# The vouch stage limits (workflow_clients/stage-limits.ts), written a second time and literally: a limit cannot change without this table saying so.
STAGE_LIMITS = [(re.compile(r"read-r\d+-"), 20), (re.compile(r"repair-r\d+$"), 20), (re.compile(r"second-read-r\d+$"), 20)]
LIMIT_LINE = "Time limit: {m} minutes for this stage, with no extension. All {m} were left when the stage started. No run-wide deadline shortens it."


def check_stage_limits(out):
    """Every recorded agent call: its timeout is the table's, and its brief has exactly one Time limit line, third (after Seat and Bar), with the same minutes."""
    for c in out.get("agentCalls", []):  # a scenario that ends before the harness prints its calls has none
        hit = next((m for rx, m in STAGE_LIMITS if rx.match(c["name"])), None)
        if hit is None:
            raise AssertionError(f"an agent call the stage limit table does not know: {c['name']}")
        if c["timeout"] != f"{hit} minutes":
            raise AssertionError(f"{c['name']} timeout is {c['timeout']!r}, the table says {hit} minutes")
        lines = c["brief"].split("\n")
        limit_lines = [l for l in lines if l.startswith("Time limit:")]
        if limit_lines != [LIMIT_LINE.format(m=hit)] or not lines[0].startswith("Seat:") or not lines[1].startswith("Bar:") or lines[2] != limit_lines[0]:
            raise AssertionError(f"{c['name']} brief does not carry the Time limit line third: {lines[:4]!r}")


def run_scenario(sc, wf=None):
    use_helper = (not old_suite.OLD) and _HELPER_STATE["contract_ran"]
    _HELPER_STATE["contract_ran"] = True
    if use_helper:
        req, resp = _ensure_helper()
        sc = {**sc, "vouchReqFifo": req, "vouchRespFifo": resp}
    r = node_worker.run_node(HARNESS, [str(wf or WF), json.dumps(sc), str(TS_LOADER)], 240)
    if r.returncode != 0:
        raise AssertionError(f"harness failed:\nSTDOUT: {r.stdout}\nSTDERR: {r.stderr}")
    out = json.loads(r.stdout.strip().splitlines()[-1])
    if wf is None:  # an old workflow (a `git show` of main) has no time limit line
        check_stage_limits(out)
    return out


def fast_reader_seat(effort):
    """builder_small as a fast reader is briefed and run: the `effort` option and the label's effort word replaced, nothing else."""
    seat = SEATS["builder_small"]
    current = next(o["value"] for o in seat["options"] if o["id"] == "effort")
    return {
        **seat,
        "label": re.sub(r"\b%s\b" % re.escape(current), effort, seat["label"], count=1),
        "options": [{**o, "value": effort} if o["id"] == "effort" else o for o in seat["options"]],
    }


def checks_for_final_bytes(out):
    return [x for x in out["records"] if x["t"] == "check" and x["fp"] == out["finalSha"]]


class VouchWorkflow(unittest.TestCase):
    @pruned
    def test_three_readers_run_in_parallel_and_the_pass_is_vouch_verify_exit_zero(self):
        out = run_scenario(scenario("s1"))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["rounds"], res["verifyExit"]), ("passed", True, 1, 0))
        self.assertEqual(out["finalVerify"], 0)  # the real command, run again from outside, agrees
        self.assertEqual([c["name"] for c in out["agentCalls"]], ["read-r1-recall", "read-r1-precision", "read-r1-facts"])
        self.assertEqual(out["allCalls"], [{"n": 3, "concurrency": "unbounded"}])
        reader_seat = fast_reader_seat("high")  # fast is the default: readers run on builder_small (so verdict writes are permitted) at the fast effort
        self.assertEqual({json.dumps(c["model"], sort_keys=True) for c in out["agentCalls"]}, {json.dumps({k: reader_seat[k] for k in ("instanceId", "model", "options")}, sort_keys=True)})
        self.assertTrue(all(c["brief"].startswith(f"Seat: Builder (small) — {reader_seat['label']}\n") for c in out["agentCalls"]))
        self.assertIn("Haiku 5.5 high (via Claude Code)", reader_seat["label"])
        names = [x["by"] for x in checks_for_final_bytes(out)]
        self.assertEqual(sorted(names), sorted(f"vouch-reader-s1-r1-{c}" for c in ("recall", "precision", "facts")))
        self.assertNotIn("writer-w", names)
        round_row = next(r for r in out["rows"] if r["stage"] == "round")
        self.assertEqual((round_row["path"], round_row["parallel"], round_row["readers"], round_row["verify_exit"]), ("full", True, 3, 0))
        self.assertIn("summed_reader_ms", round_row)
        self.assertIn("duration_ms", round_row)
        self.assertEqual(sum(1 for r in out["rows"] if r["stage"] == "reader"), 3)  # per-reader time is logged
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual((end["outcome"], end["passed"], end["rounds"]), ("passed", True, 1))

    def test_the_repairer_runs_on_the_builder_seat_model(self):  # (the repairer keeps the seat's own model and label whatever `fast` and `readerEffort` say)
        out = run_scenario(scenario("s2m", verdicts={"1:recall": "FAIL"}))
        repair = next(c for c in out["agentCalls"] if c["name"] == "repair-r1")
        builder = SEATS["builder"]
        self.assertEqual(repair["model"], {k: builder[k] for k in ("instanceId", "model", "options")})
        self.assertTrue(repair["brief"].startswith(f"Seat: Builder — {builder['label']}\n"))

    @pruned
    def test_a_missing_or_invalid_seat_file_refuses_the_run_before_anything_is_recorded_or_any_agent_runs(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "models.json"
            bad.write_text(json.dumps({**SEATS, "scout": {**SEATS["scout"], "options": {"effort": "xhigh"}}}), encoding="utf-8")
            for what, where in (("missing", "/nonexistent/models.json"), ("options not an array", str(bad))):
                out = run_scenario(scenario("s16", seat_models=where))
                self.assertEqual((out["result"]["outcome"], out["result"]["passed"], out["agentCalls"], out["records"]), ("refused-no-seat-models", False, [], []), what)
                end = next(r for r in out["rows"] if r["stage"] == "end")
                self.assertEqual((end["outcome"], end["passed"]), ("refused-no-seat-models", False), what)

    def test_an_unknown_instance_is_refused_with_fast_off_and_with_fast_on(self):
        """AGENT-41 run 3: builder_small on an instance no t3_adapters rule maps (mystery-1). AGENT-41 run 4 (amended.md:104, 110): such an invalid
        table is refused with fast: false and with fast: true, before anything is recorded or any agent runs, and the reason names the instance."""
        with tempfile.TemporaryDirectory() as td:
            unknown = Path(td) / "models.json"
            unknown.write_text(json.dumps({**SEATS, "builder_small": {**SEATS["builder_small"], "instanceId": "mystery-1"}}), encoding="utf-8")
            out = run_scenario(scenario("s16u", {"fast": False}, seat_models=str(unknown)))
            self.assertEqual((out["result"]["outcome"], out["agentCalls"], out["records"]), ("refused-no-seat-models", [], []))
            self.assertIn("which is not a known instance", json.dumps(out))
            out = run_scenario(scenario("s16f", {"fast": True}, seat_models=str(unknown)))
            self.assertEqual((out["result"]["outcome"], out["agentCalls"], out["records"]), ("refused-no-seat-models", [], []))
            self.assertIn("which is not a known instance", json.dumps(out))

    @pruned
    def test_parallel_false_runs_the_readers_one_after_another_with_the_same_result(self):
        out = run_scenario(scenario("s8", {"parallel": False}))
        self.assertEqual((out["result"]["passed"], out["allCalls"]), (True, []))
        self.assertEqual(len(out["agentCalls"]), 3)
        round_row = next(r for r in out["rows"] if r["stage"] == "round")
        self.assertFalse(round_row["parallel"])
        # without the parallel primitive in the runtime it falls back the same way
        out = run_scenario(scenario("s8b", no_all=True))
        self.assertEqual((out["result"]["passed"], out["allCalls"]), (True, []))

    @pruned
    def test_a_failed_check_goes_to_a_repair_agent_that_is_not_the_writer_or_a_reader_and_fresh_readers_check_again(self):
        out = run_scenario(scenario("s2", {"fast": False}, verdicts={"1:recall": "FAIL"}))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["rounds"]), ("passed", True, 2))
        names = [c["name"] for c in out["agentCalls"]]
        self.assertEqual(names, ["read-r1-recall", "read-r1-precision", "read-r1-facts", "repair-r1", "read-r2-recall", "read-r2-precision", "read-r2-facts"])
        content = [x for x in out["records"] if x["t"] == "content"]
        self.assertEqual([x["by"] for x in content], ["writer-w", "vouch-repair-s2-r1"])  # the new bytes are recorded in code, by the repairer
        self.assertEqual(out["finalVerify"], 0)
        repair = next(c for c in out["agentCalls"] if c["name"] == "repair-r1")
        self.assertIn("not its writer and not a reader", repair["brief"])
        self.assertIn("Do not write verdict files or run vouch", repair["brief"])
        self.assertIn("/vouch-out/r2/report.md", next(c for c in out["agentCalls"] if c["name"] == "read-r2-recall")["brief"])

    def test_readers_who_wrote_no_verdict_file_never_pass_whatever_their_reply_says(self):
        out = run_scenario(scenario("s3", verdicts={"*": "MISSING"}))  # every reader replies "VERDICT: PASS" in text
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["verifyExit"]), ("no-verdicts", False, -1))
        self.assertEqual([x["t"] for x in out["records"]], ["content"])
        self.assertNotEqual(out["finalVerify"], 0)

    def test_a_reader_with_the_writers_name_or_the_wrong_bytes_does_not_pass(self):
        for tag, what in (("s4", "WRITER-NAME"), ("s4b", "WRONG-SHA")):
            out = run_scenario(scenario(tag, {"maxRounds": 1}, verdicts={"*:facts": what}))
            res = out["result"]
            self.assertEqual((res["outcome"], res["passed"], res["verifyExit"]), ("max-rounds", False, 1), what)
            facts = [x for x in checks_for_final_bytes(out) if x["check"] == "facts"]
            self.assertEqual([(x["passed"], x["exit"]) for x in facts], [(False, 1)], what)
            self.assertNotEqual(out["finalVerify"], 0)

    def test_a_small_change_in_round_three_is_read_by_one_reader_who_makes_all_three_checks_and_all_three_are_recorded(self):
        out = run_scenario(scenario("s5", {"fast": False}, verdicts={"1:facts": "FAIL", "2:precision": "FAIL"}, repair_lines={1: 2, 2: 2}))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["rounds"]), ("passed", True, 3))
        r3 = [c["name"] for c in out["agentCalls"] if c["name"].startswith("read-r3")]
        self.assertEqual(r3, ["read-r3-all"])
        brief = next(c for c in out["agentCalls"] if c["name"] == "read-r3-all")["brief"]
        self.assertIn("CHANGE.diff", brief)
        self.assertIn("Read only the change", brief)
        for check in ("recall", "precision", "facts"):
            self.assertIn(f"Verdict file for {check}:", brief)
        # round 3 changed 2 lines (the repair of round 2): the one reader's three checks are all recorded against the final bytes
        final = checks_for_final_bytes(out)
        self.assertEqual(sorted((x["check"], x["passed"], x["by"]) for x in final), sorted((c, True, "vouch-reader-s5-r3-all") for c in ("recall", "precision", "facts")))
        paths = [r["path"] for r in out["rows"] if r["stage"] == "round"]
        self.assertEqual(paths, ["full", "full", "diff-one"])
        self.assertEqual(next(r for r in out["rows"] if r["stage"] == "round" and r["round"] == 3)["changed_lines"], 2)

    def test_a_bigger_change_in_round_three_is_read_by_three_readers_and_the_threshold_is_a_payload_setting(self):
        out = run_scenario(scenario("s5b", {"fast": False}, verdicts={"1:facts": "FAIL", "2:precision": "FAIL"}, repair_lines={1: 1, 2: 12}))
        self.assertEqual([c["name"] for c in out["agentCalls"] if c["name"].startswith("read-r3")], ["read-r3-recall", "read-r3-precision", "read-r3-facts"])
        self.assertEqual([r["path"] for r in out["rows"] if r["stage"] == "round"], ["full", "full", "diff-three"])
        self.assertTrue(out["result"]["passed"])
        # a caller may tighten the "handful of lines" threshold but never loosen it past about 10 (references/checks.md)
        out = run_scenario(scenario("s5c", {"oneReaderMaxLines": 20, "fast": False}, verdicts={"1:facts": "FAIL", "2:precision": "FAIL"}, repair_lines={1: 1, 2: 12}))
        self.assertEqual([r["path"] for r in out["rows"] if r["stage"] == "round"], ["full", "full", "diff-three"])
        out = run_scenario(scenario("s5d", {"oneReaderMaxLines": 1, "fast": False}, verdicts={"1:facts": "FAIL", "2:precision": "FAIL"}, repair_lines={1: 1, 2: 2}))
        self.assertEqual([r["path"] for r in out["rows"] if r["stage"] == "round"], ["full", "full", "diff-three"])

    @pruned
    def test_the_run_stops_at_max_rounds_and_when_a_repair_changes_nothing(self):
        out = run_scenario(scenario("s6", {"maxRounds": 2}, verdicts={"*:precision": "FAIL"}))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["rounds"]), ("max-rounds", False, 2))
        self.assertNotEqual(out["finalVerify"], 0)
        out = run_scenario(scenario("s10", verdicts={"*:precision": "FAIL"}, repair_lines={1: 0}))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["rounds"]), ("repair-failed", False, 1))

    @pruned
    def test_answer_level_asks_one_precision_reader_not_three(self):
        out = run_scenario(scenario("s7", {"level": "answer"}))
        self.assertEqual([c["name"] for c in out["agentCalls"]], ["read-r1-precision"])
        self.assertEqual((out["result"]["passed"], out["finalVerify"]), (True, 0))
        self.assertEqual(out["allCalls"], [])  # one reader: nothing to fan out

    def test_a_writer_named_like_a_reader_is_refused_before_any_agent_runs(self):
        for writer in ("vouch-reader-s9-r1-recall", "Vouch-Repair-x"):
            out = run_scenario(scenario("s9", {"writer": writer}))
            self.assertEqual((out["result"]["outcome"], out["result"]["passed"]), ("refused-writer-is-reader", False))
            self.assertEqual(out["agentCalls"], [])
        out = run_scenario(scenario("s9b", {"level": "read-only"}))
        self.assertEqual((out["result"]["outcome"], out["agentCalls"]), ("refused-level", []))

    @pruned
    def test_bytes_already_recorded_at_a_lighter_level_cannot_pass_as_a_sign_off(self):
        # `vouch add` keeps the first level of the same bytes, so `answer` + one passing precision reader would verify at exit 0
        for seed in ("answer", "lowered"):
            out = run_scenario(scenario(f"s12-{seed}", verdicts={"*:recall": "FAIL"}, seed=seed))
            res = out["result"]
            self.assertEqual((res["outcome"], res["passed"], res["rounds"]), ("refused-level-mismatch", False, 0), seed)
            self.assertEqual(out["agentCalls"], [])  # no reader is paid for a sign-off that cannot happen
            end = next(r for r in out["rows"] if r["stage"] == "end")
            self.assertEqual((end["outcome"], end["passed"]), ("refused-level-mismatch", False))

    @pruned
    def test_a_file_lowered_while_the_readers_read_is_not_a_sign_off_even_though_verify_exits_zero(self):
        out = run_scenario(scenario("s13", lower_during_read=True))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["verifyExit"]), ("verify-wrong-level", False, 0))
        self.assertEqual(out["finalVerify"], 0)  # the command itself exits 0 at the lowered level, which is why exit 0 alone is not the test
        round_row = next(r for r in out["rows"] if r["stage"] == "round")
        self.assertEqual((round_row["verify_exit"], round_row["at_level"], round_row["outcome"]), (0, False, "not-passed"))

    @pruned
    def test_step_and_agent_names_carry_the_round_so_a_replay_cannot_confuse_rounds(self):
        out = run_scenario(scenario("s11", {"fast": False}, verdicts={"1:facts": "FAIL"}))  # the mock refuses a name used twice
        for name in out["stepNames"]:
            if "-r" in name:
                continue
            self.assertIn(name, ("mark-run-start", "resolve-thread", "vouch-start", "notify-run-end"), name)
        self.assertIn("record-r1", out["stepNames"])
        self.assertIn("record-r2", out["stepNames"])
        self.assertIn("mark-r2-recall-start", out["stepNames"])

    def test_an_explicit_out_dir_holding_stale_verdicts_is_refused_and_a_default_folder_is_new(self):
        # A prior run left passing VERDICT-*.md for the exact same bytes in the folder the caller names: refused, so no reader can ever meet them (the old code deleted them instead).
        out = run_scenario(scenario("s14-stale", verdicts={"*": "MISSING"}, seedStaleVerdicts=True))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"]), ("refused-outdir-used", False))
        self.assertEqual(out["agentCalls"], [])
        self.assertIsNone(out["lockNow"])  # a refused launch leaves no lock behind
        # no outDir: the folder is new for the launch (vouch-out-<run name>-<UTC stamp>), so nothing stale can be in it
        out = run_scenario(scenario("s14-new", {}, verdicts={"*": "MISSING"}, default_folder=True))
        self.assertEqual(out["result"]["outcome"], "no-verdicts")
        self.assertRegex(out["folders"][0], r"^vouch-out-s14-new-\d{8}T\d{6}Z$")

    @pruned
    def test_round_three_falls_back_to_full_read_on_binary_diff(self):
        # Round 3 diff -u emits "Binary files ... differ" (0 +/- lines); must NOT select diff-one, must fall back to full.
        out = run_scenario(scenario("s15-bin", {"fast": False}, verdicts={"1:facts": "FAIL", "2:precision": "FAIL"}, writeBinaryInRound=2))
        self.assertEqual([r["path"] for r in out["rows"] if r["stage"] == "round"], ["full", "full", "full"])
        self.assertEqual([c["name"] for c in out["agentCalls"] if c["name"].startswith("read-r3")], ["read-r3-recall", "read-r3-precision", "read-r3-facts"])
        self.assertTrue(out["result"]["passed"])


def paths(out):
    return [r["path"] for r in out["rows"] if r["stage"] == "round"]


def agent_names(out, prefix):
    return [c["name"] for c in out["agentCalls"] if c["name"].startswith(prefix)]


def brief_of(out, name):
    return next(c for c in out["agentCalls"] if c["name"] == name)["brief"]


def normalise(text):
    """The temp root, the checkout path and the seat labels (a models.json change must not break the byte-for-byte test) are replaced by placeholders."""
    text = re.sub(r"/\S*?vouch-wf-\w+", "<ROOT>", text)
    # `vouch verify` says how to run the failed check again, with the checkout's path to check_verdict.py; the workflow cuts that detail at 400 characters,
    # so where it ends depends on where the checkout is. The line is not part of what the test compares.
    text = re.sub(r"(?m)^Next: .*$", "Next: <the vouch run command, which holds the checkout path>", text)
    text = re.sub(r"(?m)^Time limit: .*\n", "", text)  # the stage limit line is new; test_vouch_briefs_show_the_stage_limit checks it on its own
    for seat in ("builder_small", "builder"):
        text = text.replace(SEATS[seat]["label"], "<%s label>" % seat)
    return text


FAIL_R1_R2 = {"1:facts": "FAIL", "2:precision": "FAIL"}
EXTRA = {"contextPaths": "/ctx/a.md\n/ctx/b.md", "instructions": "Check the numbers."}


class VouchFast(unittest.TestCase):
    """`fast` (payload, default true): the slow-model-call fixes of Phase 4 step 1.1a. `fast: false` is the way back."""

    def test_fast_false_writes_the_briefs_main_wrote_before_fast_existed(self):
        out = run_scenario(scenario("golden", {**EXTRA, "fast": False, "gate": "all"}, verdicts=FAIL_R1_R2, repair_lines={1: 2, 2: 2}))
        for name in ("read-r1-recall", "repair-r1", "read-r2-facts", "read-r3-all"):
            self.assertEqual(normalise(brief_of(out, name)), normalise(GOLDEN[name]), name)
        out = run_scenario(scenario("golden3", {**EXTRA, "fast": False, "gate": "all"}, verdicts=FAIL_R1_R2, repair_lines={1: 1, 2: 12}))
        self.assertEqual(normalise(brief_of(out, "read-r3-recall")), normalise(GOLDEN["3:read-r3-recall"]))
        self.assertNotIn("build-context-r1", out["stepNames"])
        self.assertEqual(out["context"], {})
        self.assertEqual(paths(out), ["full", "full", "diff-three"])

    def test_round_two_is_one_reader_for_a_small_repair_and_all_three_checks_are_recorded_against_the_final_bytes(self):
        out = run_scenario(scenario("f1", verdicts={"1:recall": "FAIL"}, repair_lines={1: 2}))
        self.assertEqual((out["result"]["outcome"], out["result"]["rounds"]), ("passed", 2))
        self.assertEqual([c["name"] for c in out["agentCalls"]], ["read-r1-recall", "read-r1-precision", "read-r1-facts", "repair-r1", "read-r2-all"])  # the second read is off by default, so nothing sits between the repairer and the record
        self.assertEqual(paths(out), ["full", "diff-one"])
        final = checks_for_final_bytes(out)
        self.assertEqual(sorted((x["check"], x["passed"], x["by"]) for x in final), sorted((c, True, "vouch-reader-f1-r2-all") for c in ("recall", "precision", "facts")))
        self.assertEqual(out["finalVerify"], 0)
        for check in ("recall", "precision", "facts"):
            self.assertIn(f"Verdict file for {check}:", brief_of(out, "read-r2-all"))
        self.assertIn("Read only the change", brief_of(out, "read-r2-all"))

    def test_a_bigger_repair_in_round_two_is_three_readers_and_the_one_reader_threshold_cannot_be_loosened(self):
        out = run_scenario(scenario("f2", verdicts={"1:recall": "FAIL"}, repair_lines={1: 12}))
        self.assertEqual(agent_names(out, "read-r2"), ["read-r2-recall", "read-r2-precision", "read-r2-facts"])
        self.assertEqual(paths(out), ["full", "diff-three"])
        out = run_scenario(scenario("f2b", {"oneReaderMaxLines": 20}, verdicts={"1:recall": "FAIL"}, repair_lines={1: 12}))
        self.assertEqual(paths(out), ["full", "diff-three"])
        out = run_scenario(scenario("f2c", {"oneReaderMaxLines": 1}, verdicts={"1:recall": "FAIL"}, repair_lines={1: 2}))
        self.assertEqual(paths(out), ["full", "diff-three"])

    def test_a_diff_that_cannot_be_made_or_is_too_big_falls_back_to_a_full_read(self):
        out = run_scenario(scenario("f3-bin", verdicts={"1:recall": "FAIL"}, writeBinaryInRound=1, repair="agent"))  # repair="agent": a repairer that rewrites the whole file as binary is the old free-editing path (scope would put it back)
        self.assertEqual(paths(out), ["full", "full"])
        out = run_scenario(scenario("f3-err", verdicts={"1:recall": "FAIL"}, breakBaseInRound=1))  # `diff` exits 2: there is no base to diff against (secondRead false: the second read needs the as-read copy this scenario deletes, and ends the run not passed)
        self.assertEqual(paths(out), ["full", "full"])
        out = run_scenario(scenario("f3-big", verdicts={"1:recall": "FAIL"}, repair_lines={1: 61}))  # over 60 changed lines
        self.assertEqual(paths(out), ["full", "full"])
        out = run_scenario(scenario("f3-half", verdicts={"1:recall": "FAIL"}, repair_lines={1: 20}, fileLines=30))  # 20 changed of a base of 30 lines
        self.assertEqual(paths(out), ["full", "full"])
        out = run_scenario(scenario("f3-small", verdicts={"1:recall": "FAIL"}, repair_lines={1: 5}, fileLines=30))  # 5 of 30 stays a diff
        self.assertEqual(paths(out), ["full", "diff-one"])

    def test_a_full_fallback_moves_the_diff_base_to_that_rounds_copy_and_a_diff_base_stays_the_last_full_read(self):
        out = run_scenario(scenario("f4-move", verdicts=FAIL_R1_R2, breakBaseInRound=1, repair_lines={1: 2, 2: 2}))
        self.assertEqual(paths(out), ["full", "full", "diff-one"])
        self.assertIn("/vouch-out/r2/report.md", brief_of(out, "read-r3-all"))  # the base is round 2's copy
        self.assertEqual(out["diffs"]["read-r3-all"].count("+repair r2 line"), 2)
        self.assertNotIn("+repair r1 line", out["diffs"]["read-r3-all"])  # only context lines, not changes

    def test_the_diff_is_cumulative_so_round_three_sees_both_repairs(self):
        out = run_scenario(scenario("f5", verdicts=FAIL_R1_R2, repair_lines={1: 2, 2: 2}))
        self.assertEqual(paths(out), ["full", "diff-one", "diff-one"])
        self.assertIn("repair r1 line 0", out["diffs"]["read-r2-all"])
        self.assertNotIn("repair r2 line", out["diffs"]["read-r2-all"])
        self.assertIn("/vouch-out/r1/report.md", brief_of(out, "read-r3-all"))
        self.assertIn("repair r1 line 0", out["diffs"]["read-r3-all"])
        self.assertIn("repair r2 line 0", out["diffs"]["read-r3-all"])

    def test_a_diff_round_audits_the_diff_and_the_failed_repair_list_and_a_full_round_keeps_the_original_meaning(self):
        out = run_scenario(scenario("f6", {**EXTRA, "gate": "all"}, verdicts={"1:recall": "FAIL"}, repair_lines={1: 12}, writeReports=True))
        full = brief_of(out, "read-r1-precision")
        self.assertIn("Take a sample you did not choose", brief_of(out, "read-r1-recall"))
        self.assertNotIn("Do not re-sample", full)
        recall = brief_of(out, "read-r2-recall")
        self.assertIn("Do not re-sample the rest of the file", recall)
        self.assertIn("Was every item of the previous round's repair list", recall)
        self.assertNotIn("Take a sample you did not choose", recall)
        self.assertIn("open the evidence for every statement the diff adds or changes", brief_of(out, "read-r2-precision"))
        facts = brief_of(out, "read-r2-facts")
        self.assertIn("Recount over the whole file any total, count or numbered list the change touches", facts)
        self.assertIn("Recheck line citations into this same file below a changed line", facts)
        # only the failed check's report is named, never a passed check's
        self.assertIn("/vouch-out/r1/checks/recall-r1.md", recall)
        self.assertNotIn("checks/precision-r1.md", recall)
        self.assertNotIn("checks/facts-r1.md", recall)

    def test_round_one_is_exhaustive_and_live_state_that_moved_after_the_snapshot_is_drift_in_every_fast_brief(self):
        out = run_scenario(scenario("f7", verdicts={"1:recall": "FAIL"}, repair_lines={1: 2}))
        for name in ("read-r1-recall", "read-r2-all"):
            brief = brief_of(out, name)
            self.assertIn("List every repair in one pass, most serious first", brief)
            self.assertIn("Batch your commands", brief)
            self.assertIn("`Live state read at:`", brief)
            self.assertIn("Drift (not repairs)", brief)
            self.assertIn("never makes a check fail", brief)
            self.assertIn("(facts) a live-state claim was already wrong at the snapshot time", brief)
            self.assertIn("(precision) the file states a live-state claim with no snapshot time", brief)
            self.assertIn("(recall or precision) the file misstates the snapshot itself", brief)
        self.assertIn("This is the only full read of this file.", brief_of(out, "read-r1-recall"))
        self.assertNotIn("This is the only full read", brief_of(out, "read-r2-all"))
        for name in ("read-r1-recall", "read-r1-precision", "read-r1-facts", "read-r2-all"):  # the regexes the mock and the workflow rely on stay
            self.assertRegex(brief_of(out, name), r"Your reader name is: \S+")
            self.assertRegex(brief_of(out, name), r"File to check: \S+")

    def test_drift_a_reader_reports_is_counted_in_the_round_row_so_it_is_not_silently_dropped(self):
        out = run_scenario(scenario("f8", driftReport=True))
        round_row = next(r for r in out["rows"] if r["stage"] == "round")
        self.assertEqual(round_row["drift_noted"], 3)
        out = run_scenario(scenario("f8b"))
        self.assertEqual(next(r for r in out["rows"] if r["stage"] == "round")["drift_noted"], 0)

    def test_the_context_is_copied_once_with_a_manifest_and_secrets_and_oversize_files_are_handled(self):
        files = {"ctx/ok.md": "evidence\n", "ctx/big.md": {"repeat": 50000}, "ctx/.env": "KEY=1\n", "ctx/k.pem": "x", "ctx/.git/config": "x", "ctx/my-token.txt": "x"}
        paths_in = "\n".join("{ROOT}/" + p for p in [*files, "ctx/absent.md"])
        out = run_scenario(scenario("f9", {"contextPaths": paths_in}, ctxFiles=files))
        self.assertEqual(out["stepNames"].count("build-context-r1"), 1)
        manifest = out["context"]["MANIFEST.md"]
        self.assertIn("-> <ROOT>/work/vouch-out/context/01-ok.md", manifest)
        self.assertIn("TRUNCATED at 40000 of 50000 bytes", manifest)
        self.assertTrue(out["context"]["02-big.md"].endswith("[TRUNCATED]\n"))
        for refused in (".env", "k.pem", ".git/config", "my-token.txt"):
            self.assertRegex(manifest, re.escape(refused) + r": NOT COPIED")
        for refused in (".env", "k.pem", ".git/config"):
            self.assertRegex(manifest, re.escape(refused) + r": NOT COPIED \([^)]*\); do not open it")
        self.assertRegex(manifest, r"my-token\.txt: NOT COPIED \([^)]*\); it may be real evidence")
        self.assertEqual(sorted(k for k in out["context"] if k != "MANIFEST.md"), ["01-ok.md", "02-big.md"])
        self.assertIn("ctx/absent.md: NOT FOUND", manifest)
        self.assertTrue(out["result"]["passed"])  # a missing path never aborts the run
        for c in out["agentCalls"]:
            self.assertIn("vouch-out/context/MANIFEST.md", c["brief"])
            self.assertIn("report.md.numbered", c["brief"])

    def test_the_repairer_is_told_only_the_failed_and_the_lacking_checks_and_still_runs_on_the_builder_seat(self):
        out = run_scenario(scenario("f10", {"gate": "all"}, verdicts={"1:recall": "FAIL"}, writeReports=True))
        brief = brief_of(out, "repair-r1")
        self.assertIn("/vouch-out/r1/checks/recall-r1.md", brief)
        self.assertNotIn("precision-r1.md", brief)
        self.assertNotIn("facts-r1.md", brief)
        self.assertIn("Do not write verdict files or run vouch", brief)
        self.assertIn("not its writer and not a reader", brief)
        builder = SEATS["builder"]
        self.assertEqual(next(c for c in out["agentCalls"] if c["name"] == "repair-r1")["model"], {k: builder[k] for k in ("instanceId", "model", "options")})
        # a check whose reader wrote no verdict is lacking (and not run), and one that failed the verdict script's rules is failed
        out = run_scenario(scenario("f10b", {"maxRounds": 1}, verdicts={"1:recall": "WRONG-SHA", "1:facts": "MISSING"}, writeReports=True))
        self.assertEqual(out["result"]["outcome"], "max-rounds")
        out = run_scenario(scenario("f10c", {"gate": "all"}, verdicts={"1:recall": "WRONG-SHA", "1:facts": "MISSING"}, writeReports=True))
        brief = brief_of(out, "repair-r1")
        self.assertIn("- recall failed: apply", brief)
        self.assertIn("- facts has no verdict and no report: nothing to apply for it", brief)
        self.assertNotIn("precision-r1.md", brief)
        first_fp = next(x for x in out["records"] if x["t"] == "content")["fp"]
        self.assertEqual([x["check"] for x in out["records"] if x["t"] == "check" and x["fp"] == first_fp and x["check"] == "facts"], [])  # never run, never recorded

    def test_a_failure_parsed_from_the_run_words_not_its_exit_code_is_what_names_a_failed_check(self):
        # `vouch run` exits 0 for a FAIL verdict: the repair brief must still call the check failed
        out = run_scenario(scenario("f11", {"gate": "all"}, verdicts={"1:precision": "FAIL"}, writeReports=True))
        failed = [x for x in out["records"] if x["t"] == "check" and x["check"] == "precision" and not x["passed"]]
        self.assertEqual([x["exit"] for x in failed], [1])  # the check is recorded as failed
        self.assertIn("- precision failed: apply", brief_of(out, "repair-r1"))

    def test_exact_bytes_survive_fast_all_three_checks_fail_then_a_diff_round_passes_them_all_against_the_final_sha(self):
        out = run_scenario(scenario("f12", verdicts={"1:recall": "FAIL", "1:precision": "FAIL", "1:facts": "FAIL"}, repair_lines={1: 3}))
        self.assertEqual((out["result"]["passed"], out["result"]["rounds"], paths(out)), (True, 2, ["full", "diff-one"]))
        final = checks_for_final_bytes(out)
        self.assertEqual(len(final), 3)
        self.assertTrue(all(x["passed"] for x in final))
        first = next(x for x in out["records"] if x["t"] == "content")["fp"]
        self.assertNotEqual(first, out["finalSha"])
        self.assertEqual(sum(1 for x in out["records"] if x["t"] == "check" and x["fp"] == first), 3)  # round 1's records stay against the old bytes
        self.assertEqual(out["finalVerify"], 0)
        # a facts FAIL in the diff round never passes, and a missing verdict never passes either
        out = run_scenario(scenario("f12b", {"maxRounds": 2}, verdicts={"1:recall": "FAIL", "2:facts": "FAIL"}))
        self.assertEqual((out["result"]["outcome"], out["result"]["passed"]), ("max-rounds", False))
        self.assertNotEqual(out["finalVerify"], 0)
        out = run_scenario(scenario("f12c", verdicts={"1:recall": "FAIL", "2:recall": "MISSING", "2:precision": "MISSING", "2:facts": "MISSING"}))
        self.assertEqual((out["result"]["outcome"], out["result"]["passed"]), ("no-verdicts", False))

    def test_the_repair_brief_ends_with_the_surgical_rule_only_when_fast_is_on(self):
        out = run_scenario(scenario("f20", {**EXTRA, "gate": "all"}, verdicts={"1:recall": "FAIL"}, writeReports=True))
        brief = brief_of(out, "repair-r1")
        self.assertIn("Surgical repair (this run is fast): change only the words each repair names.", brief)
        self.assertIn("Add no new claim, number, name, PR, time or live-state fact", brief)
        self.assertLess(brief.index("Do not write verdict files or run vouch"), brief.index("Surgical repair"))
        self.assertLess(brief.index("Surgical repair"), brief.index("Context and evidence to open yourself"))
        out = run_scenario(scenario("f20b", {**EXTRA, "fast": False}, verdicts={"1:recall": "FAIL"}))
        self.assertNotIn("Surgical repair", brief_of(out, "repair-r1"))

    def test_the_fast_readers_run_at_a_lower_effort_that_the_payload_can_change_and_the_label_and_the_log_say_so(self):
        out = run_scenario(scenario("f21", {"readerEffort": "medium"}, verdicts={"1:recall": "FAIL"}, repair_lines={1: 1}))
        medium = fast_reader_seat("medium")
        self.assertIn("Haiku 5.5 medium (via Claude Code)", medium["label"])
        readers = [c for c in out["agentCalls"] if c["name"].startswith("read-")]
        self.assertTrue(readers)
        for c in readers:
            self.assertEqual(c["model"], {k: medium[k] for k in ("instanceId", "model", "options")}, c["name"])
            self.assertTrue(c["brief"].startswith(f"Seat: Builder (small) — {medium['label']}\n"), c["name"])  # the prefix is_reader_session keys on, and the model that runs
        builder = SEATS["builder"]  # the repairer is untouched
        repair = next(c for c in out["agentCalls"] if c["name"] == "repair-r1")
        self.assertEqual(repair["model"], {k: builder[k] for k in ("instanceId", "model", "options")})
        self.assertTrue(repair["brief"].startswith(f"Seat: Builder — {builder['label']}\n"))
        # the default is the constant, and the log says what ran on every row: start, round, end
        out = run_scenario(scenario("f21b"))
        for c in (c for c in out["agentCalls"] if c["name"].startswith("read-")):
            self.assertEqual([o["value"] for o in c["model"]["options"] if o["id"] == "effort"], ["high"])
        for stage in ("start", "round", "end"):
            self.assertTrue(all(r["reader_effort"] == "high" for r in out["rows"] if r["stage"] == stage), stage)
        out = run_scenario(scenario("f21c", {"readerEffort": "low"}, verdicts={"1:recall": "FAIL"}, repair_lines={1: 1}))
        for stage in ("start", "round", "end"):
            self.assertTrue(all(r["reader_effort"] == "low" for r in out["rows"] if r["stage"] == stage), stage)

    def test_fast_false_ignores_reader_effort_and_logs_the_seats_own_effort(self):
        out = run_scenario(scenario("f22", {"fast": False, "readerEffort": "low"}))
        own = SEATS["builder_small"]
        for c in (c for c in out["agentCalls"] if c["name"].startswith("read-")):
            self.assertEqual(c["model"], {k: own[k] for k in ("instanceId", "model", "options")})
            self.assertTrue(c["brief"].startswith(f"Seat: Builder (small) — {own['label']}\n"))
        seat_effort = next(o["value"] for o in own["options"] if o["id"] == "effort")
        for stage in ("start", "round", "end"):
            self.assertTrue(all(r["reader_effort"] == seat_effort for r in out["rows"] if r["stage"] == stage), stage)

    def test_a_reader_effort_outside_the_four_seat_efforts_is_not_in_the_payload_schema(self):
        out = run_scenario(scenario("f23"))
        allowed = out["payloadSchema"]["readerEffort"]
        self.assertEqual(allowed, ["low", "medium", "high", "xhigh"])
        self.assertNotIn("max", allowed)

    def test_the_early_exit_rows_log_the_reader_effort_too(self):
        out = run_scenario(scenario("f24", {"writer": "", "readerEffort": "medium"}))
        rows = [r for r in out["rows"] if r["stage"] in ("start", "end")]
        self.assertEqual([r["stage"] for r in rows], ["start", "end"])
        self.assertTrue(all(r["reader_effort"] == "medium" for r in rows))
        own = next(o["value"] for o in SEATS["builder_small"]["options"] if o["id"] == "effort")
        out = run_scenario(scenario("f24b", {"writer": "", "fast": False}))  # the seat was read: its own effort is what would have run
        self.assertTrue(all(r["reader_effort"] == own for r in out["rows"] if r["stage"] in ("start", "end")))
        out = run_scenario(scenario("f24c", {"fast": False}, seat_models="/nonexistent/models.json"))  # no seat file: nothing to name
        self.assertTrue(all(r["reader_effort"] is None for r in out["rows"] if r["stage"] in ("start", "end")))

    def test_the_label_rewrite_fails_closed_on_a_label_without_its_effort_word_or_a_seat_without_the_option(self):
        cases = {
            "label has no effort word": lambda seat: {**seat, "label": "Haiku 5.5 (via Claude Code)"},
            "effort word is only part of another word": lambda seat: {**seat, "label": "Haiku 5.5 xhigh (via Claude Code)", "options": [{"id": "effort", "value": "high"}]},
            "seat has no effort option": lambda seat: {**seat, "options": []},
        }
        for what, change in cases.items():
            with tempfile.TemporaryDirectory() as td:
                bad = Path(td) / "models.json"
                bad.write_text(json.dumps({**SEATS, "builder_small": change(SEATS["builder_small"])}), encoding="utf-8")
                out = run_scenario(scenario("f25", seat_models=str(bad)))
                self.assertEqual((out["result"]["outcome"], out["result"]["passed"], out["agentCalls"], out["records"]), ("refused-no-seat-models", False, [], []), what)
                end = next(r for r in out["rows"] if r["stage"] == "end")
                self.assertEqual(end["outcome"], "refused-no-seat-models", what)
                out = run_scenario(scenario("f25b", {"fast": False}, seat_models=str(bad))) if what != "seat has no effort option" else None
                if out:  # fast: false never rewrites the label, so it is not refused for it
                    self.assertTrue(out["result"]["passed"], what)

    def test_the_log_rows_carry_fast_and_the_end_row_carries_the_fingerprint_that_joins_vouch_jsonl(self):
        out = run_scenario(scenario("f13", verdicts={"1:recall": "FAIL"}, repair_lines={1: 2}))
        for stage in ("start", "round", "end"):
            self.assertTrue(all(r["fast"] is True for r in out["rows"] if r["stage"] == stage), stage)
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual(end["fp"], out["finalSha"][:12])
        out = run_scenario(scenario("f13b", {"maxRounds": 1, "fast": False}, verdicts={"1:recall": "FAIL"}))
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual((end["outcome"], end["fast"], end["fp"]), ("max-rounds", False, out["finalSha"][:12]))
        self.assertTrue(all(r["fast"] is False for r in out["rows"] if r["stage"] in ("start", "round")))
        out = run_scenario(scenario("f13c", {"writer": ""}))  # an early refusal records no bytes, so no fp
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual(end["outcome"], "refused-no-writer")
        self.assertNotIn("fp", end)
        self.assertIs(end["fast"], True)

    def test_a_check_that_wrote_no_verdict_in_round_one_reads_the_whole_file_in_round_two_not_a_diff_against_a_base_nobody_read_for_it(self):
        out = run_scenario(scenario("f14", verdicts={"1:recall": "FAIL", "1:facts": "MISSING"}, repair_lines={1: 2}, writeReports=True))
        self.assertEqual((out["result"]["outcome"], out["result"]["rounds"], paths(out)), ("passed", 2, ["full", "diff-one"]))
        self.assertEqual(agent_names(out, "read-r2"), ["read-r2-recall", "read-r2-precision", "read-r2-facts"])  # not one reader for the three: facts reads on its own
        facts, recall = brief_of(out, "read-r2-facts"), brief_of(out, "read-r2-recall")
        self.assertIn("Read the whole file.", facts)
        self.assertNotIn("Read only the change", facts)
        self.assertIn("Check every number, name, time, line citation, count and quoted word against its source", facts)  # the full-read meaning, not the diff one
        self.assertNotIn("Recount over the whole file any total", facts)
        self.assertIn("Read only the change", recall)  # the checks that were read stay diff-scoped
        self.assertIn("Do not re-sample the rest of the file", recall)
        round2 = next(r for r in out["rows"] if r["stage"] == "round" and r["round"] == 2)
        self.assertEqual(round2["full_read_checks"], ["facts"])
        self.assertEqual(next(r for r in out["rows"] if r["stage"] == "round" and r["round"] == 1)["full_read_checks"], [])
        # all three are still recorded against the final bytes
        self.assertEqual(sorted((x["check"], x["passed"]) for x in checks_for_final_bytes(out)), [("facts", True), ("precision", True), ("recall", True)])
        self.assertEqual(out["finalVerify"], 0)
        # a check that lacks a verdict again in a full-read round is read whole again, and a round with every check read goes back to one reader
        out = run_scenario(scenario("f14b", verdicts={"1:recall": "FAIL", "1:facts": "MISSING", "2:facts": "MISSING", "2:precision": "FAIL"}, repair_lines={1: 2, 2: 2}, writeReports=True))
        self.assertEqual(paths(out), ["full", "diff-one", "diff-one"])
        self.assertEqual(agent_names(out, "read-r3"), ["read-r3-recall", "read-r3-precision", "read-r3-facts"])
        self.assertIn("Read the whole file.", brief_of(out, "read-r3-facts"))
        self.assertIn("Read only the change", brief_of(out, "read-r3-recall"))
        out = run_scenario(scenario("f14c", verdicts={"1:recall": "FAIL", "1:facts": "MISSING", "2:precision": "FAIL"}, repair_lines={1: 2, 2: 2}))
        self.assertEqual(agent_names(out, "read-r3"), ["read-r3-all"])  # facts was read whole in round 2: nothing lacked, so one reader for the diff again

    def test_fast_false_never_reads_a_lacking_check_differently(self):
        out = run_scenario(scenario("f14d", {"fast": False}, verdicts={"1:facts": "MISSING", "1:recall": "FAIL", "2:precision": "FAIL"}, repair_lines={1: 2, 2: 2}))
        self.assertEqual(paths(out), ["full", "full", "diff-one"])  # the schedule of checks.md, unchanged
        self.assertTrue(all("full_read_checks" in r and r["full_read_checks"] == [] for r in out["rows"] if r["stage"] == "round"))

    def test_a_context_path_starting_with_a_tilde_is_the_home_folder(self):
        out = run_scenario(scenario("f15", {"contextPaths": "~/evidence.md"}, ctxFiles={"home/evidence.md": "proof\n"}))
        self.assertEqual(out["context"]["01-evidence.md"], "proof\n")
        self.assertNotIn("NOT FOUND", out["context"]["MANIFEST.md"])

    def test_the_end_of_a_run_is_told_to_the_coordinator_thread_once_and_a_lost_notice_changes_nothing(self):
        out = run_scenario(scenario("n1"))
        end = [x for x in out["sends"] if x["stdin"].startswith("[vouch · n1] ended: passed")]
        self.assertEqual(len(end), 1)
        self.assertEqual(end[0]["args"], ["thread", "send", "coord-thread", "-"])  # message on stdin, never in argv
        self.assertEqual(out["result"]["outcome"], "passed")
        # the rows keep the schema every reader of workflows.jsonl depends on
        for r in out["rows"]:
            self.assertTrue(r["utc"] and r["stage"] and r["outcome"], r)
        self.assertIn("run-end-notified", [r["outcome"] for r in out["rows"] if r["stage"] == "ask-owner"])
        # a refusal ends the run too, and is told
        refused = run_scenario(scenario("n2", {"writer": "vouch-reader-x"}))
        self.assertEqual(refused["result"]["outcome"], "refused-writer-is-reader")
        self.assertEqual(len([x for x in refused["sends"] if "ended: refused-writer-is-reader" in x["stdin"]]), 1)
        # a send that fails is logged as notify-failed and the outcome stays as the run earned it
        lost = run_scenario(scenario("n3", sendFails=True))
        self.assertEqual((lost["result"]["outcome"], lost["result"]["passed"]), ("passed", True))
        self.assertIn("notify-failed", [r["outcome"] for r in lost["rows"] if r["stage"] == "ask-owner"])
        # no thread id: the run still goes on, the notice is logged as skipped and nothing is sent
        none = run_scenario(scenario("n4", noThread=True))
        self.assertEqual((none["result"]["outcome"], none["sends"]), ("passed", []))
        self.assertIn("notify-skipped", [r["outcome"] for r in none["rows"] if r["stage"] == "ask-owner"])
        # the payload's own thread id wins over the environment
        own = run_scenario(scenario("n5", {"notifyThreadId": "payload-thread"}))
        self.assertEqual(own["sends"][0]["args"][2], "payload-thread")

    def test_the_departure_from_checks_md_is_written_down_and_checks_md_itself_is_untouched(self):
        self.assertIn("DEVIATION from references/checks.md", WF.read_text(encoding="utf-8"))
        self.assertIn("the three read the whole repaired report again", CHECKS_MD.read_text(encoding="utf-8"))


FAKE_T3 = r"""#!/bin/sh
# a stand-in `t3`: records its folder and argv (one per line), then answers as FAKE_MODE says
{ pwd; printf '%s\n' "$@"; echo ---; } >> "$FAKE_LOG"
case "$FAKE_MODE" in
  good) echo '[{"threadId":"t1"}]'; exit 0;;
  nomatch) echo "No T3 Code project matches '$1'. Pass a project id or a path inside a project." >&2; exit 1;;
  nonjson) echo "Usage: t3 thread list [options]"; exit 0;;
  sleep) exec sleep 5;;
  big) head -c 5000000 /dev/zero | tr '\0' a; exit 0;;
  exit7) echo boom >&2; exit 7;;
esac
"""


class VouchProjectCheck(unittest.TestCase):
    """The payload's `project` is checked at launch (the encode of its schema): a bad one is refused before any run exists. dot_t3/workflows/vouch.ts, vouch-project-check block."""

    def check(self, values, mode="good", timeout_ms=None, skip=False, bin_path=None, state_home=None):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "t3"
            fake.write_text(FAKE_T3, encoding="utf-8")
            fake.chmod(0o755)
            log = Path(td) / "calls.log"
            env = {"VOUCH_T3_BIN": bin_path or str(fake), "FAKE_LOG": str(log), "FAKE_MODE": mode}
            if timeout_ms:
                env["VOUCH_PROJECT_CHECK_TIMEOUT_MS"] = str(timeout_ms)
            if skip:
                env["VOUCH_SKIP_PROJECT_CHECK"] = "1"
            if state_home:
                env["XDG_STATE_HOME"] = state_home
            out = run_scenario(scenario("pc", projectChecks=values, projectEnv=env))
            out["calls"] = log.read_text(encoding="utf-8") if log.exists() else ""
            out["checks"] = [r for r in out["rows"] if r["stage"] == "project-check"]
            return out

    def test_the_project_field_is_wired_to_the_launch_check_not_a_bare_string(self):
        out = self.check(["730d83a2-1058-4a12-a481-611a938243bc"])
        self.assertTrue(out["wired"])
        self.assertEqual(out["base"], "string")

    def test_a_good_id_is_accepted_and_asked_as_one_project_equals_token_from_the_root_folder(self):
        for good in ("730d83a2-1058-4a12-a481-611a938243bc", "mcp:abc_1.2-3"):
            out = self.check([good])
            self.assertEqual(out["results"], [{"accepted": True}], good)
            self.assertEqual([(r["outcome"], r["reason"], r["project"]) for r in out["checks"]], [("ok", "found", good)], good)
            self.assertEqual(out["calls"].split("\n")[:5], ["/", "thread", "list", f"--project={good}", "--json"], good)  # cwd "/", the value is one token

    def test_a_bad_id_is_refused_with_a_message_that_names_it_and_says_what_to_pass_and_how_to_list_ids(self):
        out = self.check(["chezmoi"], mode="nomatch")
        (res,) = out["results"]
        self.assertFalse(res["accepted"])
        msg = res["message"]
        self.assertIn('project "chezmoi"', msg)
        self.assertIn("T3 project id", msg)
        self.assertIn("not a title or a path", msg)
        self.assertIn("t3_project_list", msg)
        self.assertEqual([(r["outcome"], r["reason"], r["project"]) for r in out["checks"]], [("refused", "no-match", "chezmoi")])

    def test_a_path_a_flag_a_dot_or_an_odd_character_is_refused_without_asking_t3(self):
        values = ["dotfiles/chezmoi", "/tmp", "--help", "-h", "--version", ".", "..", "", "a;b", "it's", "x" * 201]
        out = self.check(values)
        self.assertEqual([r["accepted"] for r in out["results"]], [False] * len(values))
        self.assertEqual([r["reason"] for r in out["checks"]], ["shape"] * len(values))
        self.assertTrue(all(r["outcome"] == "refused" for r in out["checks"]))
        self.assertEqual(out["calls"], "")  # t3 was never run
        self.assertIn('project "dotfiles/chezmoi"', out["results"][0]["message"])

    def test_it_fails_open_when_t3_cannot_run_or_times_out_or_answers_oddly_and_says_why(self):
        cases = [
            ("missing binary", dict(bin_path="/nonexistent/t3"), "spawn-error"),
            ("timeout", dict(mode="sleep", timeout_ms=200), "timeout"),
            ("output over 4 MiB", dict(mode="big"), "maxBuffer"),
            ("odd exit code", dict(mode="exit7"), "exit-7"),
            ("exit 0 but not JSON", dict(mode="nonjson"), "non-json-output"),
        ]
        for what, kw, reason in cases:
            out = self.check(["good-id-1"], **kw)
            self.assertEqual(out["results"], [{"accepted": True}], what)
            self.assertEqual([(r["outcome"], r["reason"], r["project"]) for r in out["checks"]], [("fail-open", reason, "good-id-1")], what)

    def test_a_log_that_cannot_be_written_never_changes_the_verdict(self):
        out = self.check(["good-id-1", "bad/id"], state_home="/dev/null/nope")
        self.assertEqual([r["accepted"] for r in out["results"]], [True, False])
        self.assertEqual(out["checks"], [])  # nothing could be written, and nothing threw

    def test_skip_env_turns_the_check_off_and_logs_it(self):
        out = self.check(["chezmoi", "dotfiles/chezmoi"], mode="nomatch", skip=True)
        self.assertEqual([r["accepted"] for r in out["results"]], [True, True])
        self.assertEqual([(r["outcome"], r["reason"]) for r in out["checks"]], [("skipped", "env")] * 2)
        self.assertEqual(out["calls"], "")

    def test_every_call_writes_exactly_one_row(self):
        out = self.check(["good-id-1", "bad/id", "-h"], mode="good")
        self.assertEqual([r["outcome"] for r in out["checks"]], ["ok", "refused", "refused"])
        for r in out["checks"]:
            self.assertEqual((r["workflow"], r["stage"]), ("vouch", "project-check"))
            self.assertIsInstance(r["duration_ms"], int)
            self.assertNotIn("run", r)  # no run exists at launch


def tearDownModule():
    _stop_helper()
    node_worker.close()


TAGGED_MATERIAL = 'Repairs\n1. [MATERIAL] Line 1: Change "the report" to "the fixed report"\n2. [TRIVIAL] Line 5: wording only\n'
TRIVIAL_ONLY = "Repairs\n1. [TRIVIAL] Line 9: tense\n"
NO_REPAIRS = "Repairs: none\n"
ALWAYS_MATERIAL = {f"{r}:{c}": "Repairs\n1. [MATERIAL] Line 1: fix it\n" for r in (1, 2) for c in ("recall", "precision", "facts")}


def check_records(out, check):
    return [x for x in out["records"] if x.get("t") == "check" and x.get("check") == check]


class VouchConverges(unittest.TestCase):
    """Step 1 of the vouch convergence fix: severity gate, code-built repair brief, lineage across launches, a lock per file, a folder per launch."""

    def shared_root(self):
        root = tempfile.mkdtemp(prefix="vouch-shared-")
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def launch(self, root, name, payload=None, **kw):
        kw.setdefault("verdicts", {"*": "FAIL"})
        kw.setdefault("reports", ALWAYS_MATERIAL)
        # the repairer edits line 1, the line every ALWAYS_MATERIAL item cites, so each launch's repair stays in scope and the run stays on the default path
        kw.setdefault("repairEdits", {r: [{"replace": [1, f"{name} edit r{r}"]}] for r in (1, 2)})
        return run_scenario(scenario(name, {"maxRounds": 2, **(payload or {})}, default_folder=True, sharedRoot=root, **kw))

    # ---- proof a: tags parsed, MATERIAL fails, trivial-only passes with residuals on the record, untagged fails
    def test_a_material_item_fails_a_trivial_only_round_passes_and_the_residuals_reach_the_record(self):
        reports = {"1:recall": TAGGED_MATERIAL, "2:recall": TRIVIAL_ONLY}
        # Test-edit: --items drops line numbers past the checked file's end, so the file must reach the lines the reports cite (5 and 9); the one-line default file did not.
        out = run_scenario(scenario("va1", verdicts={"1:recall": "FAIL", "2:recall": "FAIL"}, writeReports=True, reports=reports, repair_lines={1: 1}, fileText="the report\n" + "line\n" * 9))
        res = out["result"]
        self.assertEqual((res["outcome"], res["passed"], res["rounds"]), ("passed", True, 2), out["rows"])
        brief = brief_of(out, "repair-r1")
        self.assertIn("recall item 1", brief)
        self.assertIn("the fixed report", brief)
        self.assertNotIn("wording only", brief)  # the trivial item is not in the repairer's brief
        self.assertIn("REPAIR-BRIEF.md", brief_of(out, "read-r2-all"))  # a diff reader confirms only what the repairer was told to apply
        self.assertIn("/vouch-out/r1/REPAIR-BRIEF.md", brief)  # written in a journaled step; its path is what the repairer is told
        self.assertIn("prepare-repair-r1", out["stepNames"])
        rec = check_records(out, "recall")[-1]
        self.assertTrue(rec["passed"])
        self.assertIn("residual: L9", rec["out"])
        self.assertIn("prior r1 recall L5", rec["out"])  # the round-1 trivial item reaches the passing round's record
        rounds = [r for r in out["rows"] if r["stage"] == "round"]
        self.assertEqual((rounds[0]["material"], rounds[0]["trivial"], rounds[0]["gate"]), (1, 1, "severity"))
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual(len(end["residuals"]), 2)
        self.assertEqual(end["lineage_rounds"], 2)
        self.assertTrue(any("trivial finding(s) left unfixed" in x["stdin"] for x in out["sends"]))
        self.assertEqual([r["conflicts"] for r in rounds], [0, 0])  # the conflict count is on the round row, so a count stuck at zero is visible

    def test_the_recorded_ci_speed_and_pr_triage_reports_through_the_workflow(self):
        # Proof a on the real recorded reports (kept outside the repo, which is public): one report from each set goes through the real vouch entry point.
        # In public fixture mode (VOUCH_FIXTURE_PUBLIC=1) the same two relative paths come from the checked-in fixture root, and no home path is read.
        if FIXTURE_PUBLIC:
            work = public_recorded_root(self)
        else:
            home = Path(os.path.expanduser("~" + (os.environ.get("USER") or "")))  # HOME is a scratch folder in the suites: ~user is the real home
            work = home / ".local/share/coordinator-workspace"
        picks = []
        for rel in ("ci-speed-investigation/vouch-out/r1/checks", "dotfiles-gardening/vouch-out-pr/r2/checks"):
            for report in sorted((work / rel).glob("*-r*.md")):
                items = json.loads(subprocess.run(["python3", str(VERDICT), "--items", str(report)], capture_output=True, text=True).stdout)["checks"].get(report.name.split("-")[0], {}).get("items", [])
                if items:
                    picks.append((report, items))
                    break
        if not picks:
            if FIXTURE_PUBLIC:
                self.fail(f"no usable public fixture report under {work}: the change path never skips these")
            self.skipTest("the recorded vouch reports are not on this machine")
        self.assertEqual(len(picks), 2, "both the recorded ci-speed and the PR-triage reports must be found, not one")
        for report, items in picks:
            check = report.name.split("-")[0]
            text = report.read_text(errors="replace")
            by_text = {i["text"].split("\n")[0]: i for i in items}

            def tagged(tag_of):
                out = []
                for line in text.splitlines():
                    m = re.match(r"^(\s{0,3}\d+[.)]\s)(.*)$", line)
                    if m and m.group(2).strip() in by_text:
                        tag = tag_of(by_text[m.group(2).strip()])
                        line = f"{m.group(1)}{tag} {m.group(2)}" if tag else line
                    out.append(line)
                return "\n".join(out) + "\n"

            def go(name, body):
                return run_scenario(scenario(name, {"maxRounds": 1}, verdicts={f"1:{check}": "FAIL"}, reports={f"1:{check}": body}))

            with self.subTest(report=str(report)):
                untagged = go(f"vr-u-{report.parent.parent.parent.name[:6]}", text)
                self.assertEqual(untagged["result"]["outcome"], "max-rounds")  # untagged items fail the check
                trivial = go(f"vr-t-{report.parent.parent.parent.name[:6]}", tagged(lambda i: "[TRIVIAL]"))
                self.assertEqual((trivial["result"]["outcome"], trivial["result"]["passed"]), ("passed", True), trivial["rows"])
                end = next(r for r in trivial["rows"] if r["stage"] == "end")
                self.assertEqual(len(end["residuals"]), len(items))  # a trivial-only round passes with every item on the record
                self.assertIn("residual:", check_records(trivial, check)[-1]["out"])
                material = go(f"vr-m-{report.parent.parent.parent.name[:6]}", tagged(lambda i: "[MATERIAL]" if i["index"] == 1 else "[TRIVIAL]"))
                self.assertEqual(material["result"]["outcome"], "max-rounds")  # one material item fails it

    def test_a_full_read_round_drops_the_residuals_carried_from_earlier_rounds(self):
        # repair_lines 61 is over the 60-line limit: round 2 reads the whole file, which lists every item again, so no PRIOR-RESIDUALS file is written for it.
        reports = {"1:recall": TAGGED_MATERIAL, "2:recall": TRIVIAL_ONLY}
        out = run_scenario(scenario("va1-full", verdicts={"1:recall": "FAIL", "2:recall": "FAIL"}, writeReports=True, reports=reports, repair_lines={1: 61}))
        res = out["result"]
        self.assertEqual((res["outcome"], res["rounds"]), ("passed", 2), out["rows"])
        self.assertIn("mark-r2-recall-start", out["stepNames"])  # a full read has a reader per check, not the one diff reader
        rec = check_records(out, "recall")[-1]
        self.assertIn("residual: L9", rec["out"])
        self.assertNotIn("prior r1 recall", rec["out"])  # the diff round above (va1) does carry it
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual(len(end["residuals"]), 1)

    def test_an_untagged_item_fails_and_gate_all_is_the_way_back(self):
        out = run_scenario(scenario("va2", {"maxRounds": 1}, verdicts={"1:recall": "FAIL"}, reports={"1:recall": "Repairs\n1. fix it\n"}))
        self.assertEqual(out["result"]["outcome"], "max-rounds")
        self.assertFalse(check_records(out, "recall")[-1]["passed"])
        out = run_scenario(scenario("va3", {"maxRounds": 1, "gate": "all"}, verdicts={"1:recall": "FAIL"}, reports={"1:recall": TRIVIAL_ONLY}))
        self.assertEqual(out["result"]["outcome"], "max-rounds")  # gate all: any FAIL fails, whatever the tags say
        out = run_scenario(scenario("va4", {"maxRounds": 1}, verdicts={"1:recall": "FAIL"}, reports={"1:recall": TRIVIAL_ONLY}))
        self.assertEqual(out["result"]["outcome"], "passed")  # the default is the severity gate

    def test_a_conflict_between_two_checks_is_named_with_the_smaller_change_and_a_trivial_on_a_material_line_is_applied(self):
        reports = {
            "1:recall": 'Repairs\n1. [MATERIAL] Line 4: Change "total is 5" to "total is 6"\n2. [TRIVIAL] Line 4: tense\n',
            "1:facts": 'Repairs\n1. [MATERIAL] Line 4: Change "total is 5" to "total is 5 (of 6 rows)"\n',
        }
        # repair="agent": this test pins the OLD repairer brief's prose; the scoped equivalents are in VouchScopedRepair (conflict loser listed, trivial item applied)
        # Test-edit: --items drops line numbers past the checked file's end, so the file must reach line 4 and hold the quoted "total is 5"; the one-line default file did not.
        out = run_scenario(scenario("va5", {"maxRounds": 2}, verdicts={"1:recall": "FAIL", "1:facts": "FAIL"}, reports=reports, repair="agent", fileText="a\nb\nc\ntotal is 5\n"))
        brief = brief_of(out, "repair-r1")
        self.assertIn("give different text; apply recall item 1 (the smaller change) only", brief)
        self.assertIn("[apply: shares a line with a MATERIAL item]", brief)
        self.assertEqual(next(r for r in out["rows"] if r["stage"] == "round")["conflicts"], 1)

    def test_fallback_lines_for_a_failed_check_with_no_report_or_no_parseable_item(self):
        # repair="agent": the old fallback prose; the scoped equivalent (an unscoped check is listed and sent to nobody) is in VouchScopedRepair
        out = run_scenario(scenario("va6", {"maxRounds": 2}, verdicts={"1:recall": "FAIL", "1:precision": "FAIL"}, reports={"1:precision": "the reader wrote prose only\n"}, repair="agent"))
        brief = brief_of(out, "repair-r1")
        self.assertIn("- recall failed and its reader left no report: read", brief)
        self.assertIn("- precision failed but its report has no parseable Repairs items", brief)

    def test_the_reader_brief_asks_for_tags_and_the_change_form_and_gate_all_keeps_the_old_words(self):
        out = run_scenario(scenario("va7"))
        b = brief_of(out, "read-r1-recall")
        self.assertIn("[MATERIAL] or [TRIVIAL]", b)
        self.assertIn('Change "old" to "new"', b.replace('\\"', '"'))
        self.assertIn("An item with no tag counts as MATERIAL", b)
        old = run_scenario(scenario("va8", {"gate": "all"}))
        self.assertIn("PASS means the file can go to the owner", brief_of(old, "read-r1-recall"))
        self.assertIn("gate", out["payloadSchema"])
        self.assertIn("resetLineage", out["payloadSchema"])

    # ---- proof b: the lineage, a non-converging stop that tells the coordinator, a refused next launch, resetLineage
    def test_the_same_file_relaunched_past_twice_max_rounds_stops_non_converging_and_is_refused_until_reset(self):
        root = self.shared_root()
        one = self.launch(root, "vb1")
        self.assertEqual((one["result"]["outcome"], one["result"]["rounds"]), ("max-rounds", 2))
        two = self.launch(root, "vb2")
        self.assertEqual(two["result"]["outcome"], "non-converging")
        self.assertEqual(next(r for r in two["rows"] if r["stage"] == "end")["lineage_rounds"], 4)
        notice = [x["stdin"] for x in two["sends"]]
        self.assertTrue(any("non-converging after 4 rounds over 2 launches; a person must decide; relaunch needs resetLineage with a reason" in n for n in notice), notice)
        self.assertTrue(any("L1 (4)" in n for n in notice))  # the cell raised in every round
        rows = [r for r in two["lineage"] if r["t"] == "round"]
        self.assertEqual(rows[0]["repeated_cells"], [])  # one round so far: nothing repeats yet
        self.assertEqual(rows[-1]["repeated_cells"], [1])  # the lineage row itself names the cell raised in 2 or more rounds
        self.assertEqual(two["sends"][0]["args"][:3], ["thread", "send", "coord-thread"])
        self.assertTrue(two["result"]["summary"].startswith("non-converging"))  # action first: the 300-char slice never cuts it
        before = len(two["lineage"])
        three = self.launch(root, "vb3", {"maxRounds": 8})  # a higher maxRounds cannot raise the limit
        self.assertEqual(three["result"]["outcome"], "refused-non-converging")
        self.assertEqual(three["agentCalls"], [])
        self.assertEqual(len(three["lineage"]), before)  # a refused launch writes no row, no folder, no lock
        self.assertEqual(len(three["folders"]), 2)
        self.assertIsNone(three["lockNow"])
        self.assertTrue(any("non-converging" in x["stdin"] for x in three["sends"]))  # the refusal is told to the coordinator too
        blank = self.launch(root, "vb4", {"resetLineage": "   "})
        self.assertEqual(blank["result"]["outcome"], "refused-non-converging")
        four = self.launch(root, "vb5", {"resetLineage": "Michael read the file and wants one more go"})
        self.assertEqual(four["result"]["outcome"], "max-rounds")  # it ran again, from zero
        self.assertEqual([r["t"] for r in four["lineage"] if r["t"] == "reset"], ["reset"])
        self.assertEqual(len(four["folders"]), 3)

    def test_the_limit_is_fixed_by_the_first_launch_so_a_later_higher_maxrounds_stop_still_blocks_the_next_launch(self):
        root = self.shared_root()
        a = self.launch(root, "vl1", {"maxRounds": 2})
        self.assertEqual((a["result"]["outcome"], a["result"]["rounds"]), ("max-rounds", 2))
        b = self.launch(root, "vl2", {"maxRounds": 4})  # stops at lineage 4 = 2 x the first launch's 2
        self.assertEqual(b["result"]["outcome"], "non-converging")
        c = self.launch(root, "vl3", {"maxRounds": 4})  # its own rows say 4, but the limit stays 4: refused
        self.assertEqual(c["result"]["outcome"], "refused-non-converging")
        self.assertEqual(c["agentCalls"], [])

    @unittest.skipUnless(os.environ.get("VOUCH_LIVE_NOTICE"), "opt-in: sends ONE real notice to the real Coordinator thread (VOUCH_LIVE_NOTICE=1)")
    def test_live_a_non_converging_stop_sends_a_real_notice_to_the_coordinator_thread(self):
        """Proof b's last link, run by hand before merge: the same two-launch scenario, but `t3 thread send` goes to the real t3 and the real Coordinator thread id."""
        thread = Path(os.path.expanduser("~/.local/state/agent-ops/coordinator-thread-id")).read_text().strip()
        live = {"t3": os.path.expanduser("~/.local/bin/t3"), "threadId": thread, "env": dict(os.environ)}
        root = self.shared_root()
        self.launch(root, "vb-live1", liveNotice=live)
        two = self.launch(root, "vb-live2", liveNotice=live)
        self.assertEqual(two["result"]["outcome"], "non-converging")
        sent = [x for x in two["sends"] if "non-converging" in x["stdin"]]
        self.assertTrue(sent, two["sends"])
        self.assertEqual(sent[0]["args"][:3], ["thread", "send", thread])
        self.assertEqual(sent[0]["realExit"], 0, sent[0])
        print("LIVE NOTICE SENT:", json.dumps(sent[0]))

    def test_a_pass_ends_the_lineage_and_a_round_with_no_verdict_adds_none(self):
        root = self.shared_root()
        self.launch(root, "vb6", {"maxRounds": 1})
        none = self.launch(root, "vb7", {"maxRounds": 1}, verdicts={"*": "MISSING"})
        self.assertEqual(none["result"]["outcome"], "no-verdicts")
        self.assertEqual(len([r for r in none["lineage"] if r["t"] == "round"]), 1)  # the no-verdicts round wrote no row
        ok = self.launch(root, "vb8", {"maxRounds": 1}, verdicts={"*": "PASS"}, reports={})
        self.assertEqual(ok["result"]["outcome"], "passed")
        self.assertEqual([r["outcome"] for r in ok["lineage"] if r["t"] == "round"], ["not-passed", "pass"])

    # ---- proof c: two launches on one file, through the real entry point
    def test_a_second_launch_on_a_file_a_live_run_holds_is_refused_even_under_another_name(self):
        root = self.shared_root()
        one = self.launch(root, "vc1", throwAt="repair-r1")  # the run dies mid-round: its lock, written by a real launch, is still there
        self.assertIn("agent step threw", one["threw"])
        self.assertIsNotNone(one["lockNow"])
        folders = one["folders"]
        for name in ("vc1", "vc2"):  # the same name and another
            two = self.launch(root, name)
            self.assertEqual(two["result"]["outcome"], "refused-file-held", name)
            self.assertEqual(two["agentCalls"], [])
            self.assertEqual(two["folders"], folders)  # no new folder
            self.assertIn("remove it if that run is dead", two["result"]["summary"])
        self.assertEqual(one["lineage"][0]["t"], "round")  # the crashed run's round 1 is on the lineage

    def test_a_lock_older_than_the_ttl_is_taken_over_and_the_dead_run_is_logged_abandoned(self):
        root = self.shared_root()
        out = self.launch(root, "vc3", {"maxRounds": 1}, seedLock={"holder": "dead-run", "ageMs": 46 * 60_000})
        self.assertEqual(out["result"]["outcome"], "max-rounds")
        self.assertEqual([r["outcome"] for r in out["lineage"] if r["t"] == "end" and r["holder"] == "dead-run"], ["abandoned"])
        fresh = self.launch(root, "vc4", {"maxRounds": 1}, seedLock={"holder": "live-run", "ageMs": 5 * 60_000})
        self.assertEqual(fresh["result"]["outcome"], "refused-file-held")

    def test_a_finished_run_releases_its_lock_so_the_next_launch_goes_ahead_into_a_new_folder(self):
        root = self.shared_root()
        one = self.launch(root, "vc5", {"maxRounds": 1}, verdicts={"*": "PASS"}, reports={})
        self.assertEqual(one["result"]["outcome"], "passed")
        self.assertIsNone(one["lockNow"])
        two = self.launch(root, "vc6", {"maxRounds": 1}, verdicts={"*": "PASS"}, reports={})
        self.assertEqual(two["result"]["outcome"], "passed")
        self.assertEqual(len(two["folders"]), 2)
        self.assertNotEqual(one["result"]["outDir"], two["result"]["outDir"])

    def test_an_explicit_folder_held_by_a_live_run_on_another_file_is_refused(self):
        root = self.shared_root()
        out = self.launch(root, "vc7", {"outDir": "{ROOT}/shared-out"}, seedFolderLock={"dir": "{ROOT}/shared-out", "holder": "other"})
        self.assertEqual(out["result"]["outcome"], "refused-outdir-held")
        self.assertEqual(out["agentCalls"], [])

    def test_a_run_that_lost_its_lock_stops_before_the_repair_agent_and_leaves_the_file_alone(self):
        root = self.shared_root()
        out = self.launch(root, "vc8", stealLockAt="read-r1-facts")
        self.assertEqual(out["result"]["outcome"], "lock-lost")
        self.assertNotIn("repair-r1", [c["name"] for c in out["agentCalls"]])
        self.assertEqual(out["lockNow"]["holder"], "other-run")  # a refresh never takes another run's lock
        self.assertEqual(Path(out["workDir"], "report.md").read_text(), "the report\n")
        self.assertTrue(any("lock" in x["stdin"] for x in out["sends"]))

    def test_a_lock_lost_before_a_round_starts_counts_only_the_rounds_that_ran(self):
        root = self.shared_root()
        out = self.launch(root, "vc8b", stealLockAt="repair-r1")  # the lock goes after round 1's repair: the check at the top of round 2 stops the run
        self.assertEqual(out["result"]["outcome"], "lock-lost")
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual((end["rounds"], end["lineage_rounds"]), (1, 1))  # round 2 never ran
        late = self.launch(self.shared_root(), "vc8c", stealLockAt="read-r1-facts")  # lost after round 1's readers: round 1 did run
        self.assertEqual(next(r for r in late["rows"] if r["stage"] == "end")["rounds"], 1)

    def test_serial_readers_refresh_the_lock_after_every_agent_step_so_three_slow_readers_stay_inside_the_ttl(self):
        root = self.shared_root()
        # each agent step takes 20 minutes on the clock: three serial readers are 60 minutes, past the 45-minute TTL unless the heartbeat moves after every reader
        out = self.launch(root, "vc13", {"parallel": False, "maxRounds": 1}, runId="run-13", clock={"agentMs": 20 * 60_000}, probeLock=True, verdicts={"*": "PASS"}, reports={})
        self.assertEqual(out["result"]["outcome"], "passed")
        reads = [p for p in out["probes"] if p["name"].startswith("read-r1")]
        self.assertEqual(len(reads), 3)
        self.assertTrue(all(p["ageMs"] is not None and p["ageMs"] < 45 * 60_000 for p in reads), reads)
        self.assertLess(reads[-1]["ageMs"], 25 * 60_000)  # the third reader starts about one step after the last refresh

    def test_a_resumed_run_takes_its_own_missing_or_stale_lock_back_and_goes_on(self):
        root = self.shared_root()
        for i, age in enumerate((None, 50 * 60_000)):  # the lock file is gone, or aged out while the run was paused; same holder id
            out = self.launch(self.shared_root(), f"vc14-{i}", runId="run-14", ownLockAt={"at": "read-r1-facts", "ageMs": age})
            self.assertNotEqual(out["result"]["outcome"], "lock-lost", age)
            self.assertIn("repair-r1", [c["name"] for c in out["agentCalls"]])  # it reached the repair step: the lock was held again
            self.assertIn("edit r1", Path(out["workDir"], "report.md").read_text())  # the repair ran and wrote
        # a lock another holder took in the meantime is still not ours
        other = self.launch(self.shared_root(), "vc14-x", runId="run-14", stealLockAt="read-r1-facts")
        self.assertEqual(other["result"]["outcome"], "lock-lost")

    def test_a_cancel_releases_the_lock_of_its_own_run_only(self):
        root = self.shared_root()
        gone = run_scenario(scenario("vc10", {}, default_folder=True, sharedRoot=root, seedLock={"holder": "run-9", "ageMs": 60_000}, onEndOnly={"id": "run-9", "outcome": "cancelled"}))
        self.assertFalse(gone["lockExists"])
        other = run_scenario(scenario("vc11", {}, default_folder=True, sharedRoot=root, seedLock={"holder": "run-x", "ageMs": 60_000}, onEndOnly={"id": "run-9", "outcome": "cancelled"}))
        self.assertTrue(other["lockExists"])  # another run's lock is not ours to release
        done = run_scenario(scenario("vc12", {}, default_folder=True, sharedRoot=root, seedLock={"holder": "run-9", "ageMs": 60_000}, onEndOnly={"id": "run-9", "outcome": "completed"}))
        self.assertTrue(done["lockExists"])  # only a cancel releases
        self.assertIsNone(done["threw"])

    def test_bench_runs_are_tagged_and_other_writers_are_not(self):
        out = run_scenario(scenario("vb9", {"writer": "bench-writer", "maxRounds": 1}, verdicts={"*": "FAIL"}))
        self.assertTrue(all(r.get("bench") is True for r in out["rows"] if r["stage"] in ("start", "round", "end")))
        self.assertTrue(all(r.get("bench") is True for r in out["lineage"]))
        out = run_scenario(scenario("vb10", {"maxRounds": 1}, verdicts={"*": "FAIL"}))
        self.assertTrue(all("bench" not in r for r in out["rows"]))

    def test_no_pid_is_read_anywhere(self):
        for f in (WF, REPO / "dot_local/share/agent-harness/workflow_clients/vouch-lineage.ts"):
            text = f.read_text()
            self.assertNotIn("process.pid", text)
            self.assertNotIn("kill(", text)


DOC = "# Rows\nThe table has 5 rows.\nname: alpha\nthe page lists A and B.\nlast line\n"
SECTIONED = "# Rows\nThe table has 5 rows.\n\n## Waits list\n\nrow one\nrow two\n\n## End\n\nlast line\n"
OLD_WORKFLOW_COMMIT = "7ae58aba"  # PR #1502 as merged: the behaviour `repair: "agent"` must keep


def evidence(out, proof, before):
    """With VOUCH_EVIDENCE_DIR set, the proof's outside evidence is written under <dir>/<proof>/: the file diff, the repair row, REPAIR-BRIEF.md, REPAIR-RESULT.md and the repairer's brief."""
    root = os.environ.get("VOUCH_EVIDENCE_DIR")
    if not root:
        return
    import difflib
    dest = Path(root) / (f"public-fixture-{proof}" if FIXTURE_PUBLIC else proof)  # public-mode evidence is labelled, never filed as historical
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "file.diff").write_text("".join(difflib.unified_diff(before.splitlines(True), out["finalText"].splitlines(True), "before", "after")))
    (dest / "repair-row.json").write_text(json.dumps([r for r in out["rows"] if r["stage"] == "repair"], indent=1))
    for name, body in out["repairFiles"].items():
        (dest / name.replace("/", "-")).write_text(body)
    for c in out["agentCalls"]:
        if c["name"].startswith("repair-"):
            (dest / f"{c['name']}-brief.txt").write_text(c["brief"])


def scoped_run(name, report, check="precision", edits=None, doc=DOC, payload=None, reports=None, **kw):
    """One failed check with the reader's report; round 2 passes. The file is `doc`; the scripted repairer makes `edits` (see the harness)."""
    return run_scenario(scenario(name, {"maxRounds": 2, **(payload or {})}, verdicts={f"1:{check}": "FAIL"}, reports=reports or {f"1:{check}": report}, fileText=doc, repairEdits={1: edits} if edits else {}, **kw))


def repair_row(out):
    return next(r for r in out["rows"] if r["stage"] == "repair")


def diff_lines(before, after):
    b, a = before.split("\n"), after.split("\n")
    return [i + 1 for i in range(max(len(a), len(b))) if (a[i] if i < len(a) else None) != (b[i] if i < len(b) else None)]


class VouchScopedRepair(unittest.TestCase):
    """The repairer edits only what a reader flagged: code applies exact changes, the repairer gets the rest, and out-of-scope edits are put back.
    Real entry point (the workflow), real check_verdict.py, repair_scope.py and `vouch`; only the agents are scripted."""

    # ---- proof a
    def test_a_precision_item_with_an_exact_change_is_applied_by_code_on_its_line_and_no_repairer_starts(self):
        out = scoped_run("sa", 'Repairs\n1. [MATERIAL] Line 2: Change "5 rows" to "6 rows" (the table has 6).\n')
        evidence(out, "a", DOC)
        self.assertNotIn("repair-r1", [c["name"] for c in out["agentCalls"]])
        self.assertEqual(out["finalText"], DOC.replace("5 rows", "6 rows"))
        self.assertEqual(diff_lines(DOC, out["finalText"]), [2])  # the bytes change on that line only
        self.assertEqual([x["by"] for x in out["records"] if x["t"] == "content"], ["writer-w", "vouch-apply-sa-r1"])  # code made the change: no repairer is credited
        row = repair_row(out)
        self.assertEqual((row["outcome"], row["mechanical_applied"], row["agent_items"], row["unapplied"], row["out_of_scope_reverted"], row["repair_mode"]), ("recorded", 1, 0, 0, 0, "scoped"))
        self.assertEqual((out["result"]["outcome"], out["result"]["rounds"]), ("passed", 2))
        self.assertIn("Applied by code", out["repairFiles"]["r1/REPAIR-BRIEF.md"])
        r2 = next(r for r in out["rows"] if r["stage"] == "round" and r["round"] == 2)
        self.assertEqual(r2["prev_repair_unapplied"], 0)
        self.assertTrue(r2["prev_repair_result"].endswith("r1/REPAIR-RESULT.md"))

    # ---- proof b
    def test_b_a_recall_item_reaches_the_repairer_with_its_words_and_cited_source_and_code_does_not_apply_it(self):
        words = '[MATERIAL] Line 4: add the missing owner. Evidence: src/owner.py:12. Change "name: alpha" to "name: alpha (owner: kit)"'
        doc = "Live state read at: 2026-12-07 09:00 PST (the snapshot)\n" + DOC
        out = scoped_run("sb", f"Repairs\n1. {words}\n", check="recall", doc=doc, edits=[{"replace": [4, "name: alpha (owner: kit)"]}])
        evidence(out, "b", doc)
        brief = brief_of(out, "repair-r1")
        self.assertIn(words, brief)  # the reader's exact words
        self.assertIn("src/owner.py:12", brief)  # the source it cited
        self.assertIn("Live state read at: 2026-12-07 09:00 PST", brief)
        self.assertNotIn("(the snapshot)", brief)
        pre = out["repairFiles"]["r1/REPAIR-PRE-report.md"]
        self.assertEqual(pre, doc)  # code left the file as it was, even though the item carries a clean Change
        row = repair_row(out)
        self.assertEqual((row["mechanical_applied"], row["agent_items"], row["unapplied"], row["out_of_scope_reverted"]), (0, 1, 0, 0))
        self.assertIn("name: alpha (owner: kit)", out["finalText"])
        self.assertEqual([x["by"] for x in out["records"] if x["t"] == "content"], ["writer-w", "vouch-repair-sb-r1"])

    def test_b_a_recall_item_with_no_line_and_no_heading_is_listed_not_applied_no_anchor_and_counted(self):
        out = scoped_run("sb2", "Repairs\n1. [MATERIAL] Add the missing row F-24.\n", check="recall")
        self.assertNotIn("repair-r1", [c["name"] for c in out["agentCalls"]])
        row = repair_row(out)
        self.assertEqual((row["outcome"], row["not_applied_no_anchor"], row["agent_items"]), ("no-change", 1, 0))
        self.assertIn("not applied: no anchor", out["repairFiles"]["r1/REPAIR-BRIEF.md"])
        self.assertEqual(out["result"]["outcome"], "repair-failed")
        self.assertIn("no anchor 1", out["result"]["summary"])

    def test_b_a_recall_item_that_names_a_heading_is_sent_and_an_insert_after_its_section_survives_but_one_elsewhere_does_not(self):
        report = "Repairs\n1. [MATERIAL] Under Waits list: add the missing row. Evidence: src/rows.py:3\n"
        out = scoped_run("sb3", report, check="recall", doc=SECTIONED, edits=[{"insertAfter": [7, "row three"]}, {"insertAfter": [10, "elsewhere"]}])
        self.assertIn("src/rows.py:3", brief_of(out, "repair-r1"))
        self.assertIn("row three", out["finalText"])
        self.assertNotIn("elsewhere", out["finalText"])
        self.assertEqual(repair_row(out)["out_of_scope_reverted"], 1)

    # ---- proof c
    def test_c_a_repairer_that_edits_an_uncited_line_has_it_put_back_and_the_count_is_logged(self):
        report = 'Repairs\n1. Line 2: Change "5 rows" to "6 rows"\n2. Line 4: tidy the page row\n'
        edits = [{"replace": [4, "the page lists A, B and C."]}, {"replace": [3, "name: BETA"]}, {"replace": [2, "The table has 7 rows."]}, {"append": "an appended claim"}]
        out = scoped_run("sc", report, edits=edits)
        evidence(out, "c", DOC)
        self.assertEqual(out["finalText"], "# Rows\nThe table has 6 rows.\nname: alpha\nthe page lists A, B and C.\nlast line\n")
        row = repair_row(out)
        self.assertEqual((row["out_of_scope_reverted"], row["mechanical_applied"], row["agent_items"]), (3, 1, 1))  # line 3, the line code changed (line 2), and the appended line
        self.assertIn("insert at line 5", out["repairFiles"]["r1/REPAIR-RESULT.md"])

    def test_c_an_insert_next_to_a_cited_line_is_kept_and_an_insert_only_edit_elsewhere_is_put_back_and_counted(self):
        out = scoped_run("sc2", "Repairs\n1. Line 4: tidy the page row\n", edits=[{"replace": [4, "the page lists A and B (checked)."]}, {"insertAfter": [4, "an added row"]}, {"insertAfter": [2, "a stray row"]}])
        self.assertIn("an added row", out["finalText"])
        self.assertIn("(checked)", out["finalText"])
        self.assertNotIn("a stray row", out["finalText"])
        row = repair_row(out)
        self.assertEqual(row["out_of_scope_reverted"], 1)
        self.assertIn("insert at line 2", out["repairFiles"]["r1/REPAIR-RESULT.md"])  # the anchor and the count are in the result

    # ---- proof d
    def old_workflow(self):
        got = subprocess.run(["git", "show", f"{OLD_WORKFLOW_COMMIT}:dot_t3/workflows/vouch.ts"], cwd=REPO, capture_output=True, text=True)
        if got.returncode != 0:
            return None
        td = tempfile.mkdtemp(prefix="vouch-old-")
        self.addCleanup(shutil.rmtree, td, True)
        path = Path(td) / "vouch.ts"
        path.write_text(got.stdout)
        return path

    def test_d_repair_agent_and_gate_all_take_the_old_path_and_the_old_workflow_writes_the_same_briefs_and_rows(self):
        report = 'Repairs\n1. [MATERIAL] Line 2: Change "5 rows" to "6 rows"\n2. [TRIVIAL] Line 2: tense\n'
        old = self.old_workflow()
        for tag, payload in (("agent", {"repair": "agent"}), ("all", {"gate": "all"})):
            out = scoped_run(f"sd-{tag}", report, payload=payload)
            evidence(out, f"d-{tag}", DOC)
            brief = brief_of(out, "repair-r1")
            self.assertIn("Apply the repairs of every check that failed or is lacking", brief)
            self.assertNotIn("Scoped repair", brief)
            self.assertEqual(out["repairFiles"].get("r1/REPAIR-PLAN.json"), None)  # no plan, no scope
            self.assertEqual(out["finalText"], DOC + "repair r1 line 0\n")  # the free-editing repairer: its append stays
            row = repair_row(out)
            self.assertTrue(set(row) <= {"utc", "workflow", "run", "stage", "outcome", "duration_ms", "round", "record_ms", "limit_ms"}, row)
            self.assertNotIn("repair_mode", next(r for r in out["rows"] if r["stage"] == "start"))
            if old is None:
                continue
            was = run_scenario(scenario(f"sd-{tag}", {"maxRounds": 2, **payload}, verdicts={"1:precision": "FAIL"}, reports={"1:precision": report}, fileText=DOC), wf=old)
            self.assertEqual(normalise(brief_of(was, "repair-r1")), normalise(brief), tag)
            # Test-edit: round rows now carry `dropped` (the phantom items check_verdict dropped); the key comparison leaves that one field out.
            self.assertEqual([(r["stage"], r["outcome"], sorted(set(r) - {"duration_ms", "record_ms", "limit_ms", "dropped"})) for r in out["rows"]], [(r["stage"], r["outcome"], sorted(set(r) - {"duration_ms", "record_ms", "limit_ms", "dropped"})) for r in was["rows"]], tag)
            self.assertEqual(out["finalText"], was["finalText"])

    # ---- rules
    def test_two_items_on_one_line_apply_in_order_and_a_later_item_whose_old_is_gone_goes_to_the_repairer(self):
        report = 'Repairs\n1. Line 2: Change "5 rows" to "6 rows"\n2. Line 2: Change "5 rows" to "7 rows"\n'
        out = scoped_run("sr1", report, edits=[{"replace": [2, "The table has 7 rows."]}])
        brief = brief_of(out, "repair-r1")
        self.assertIn('Reader\'s words: Line 2: Change "5 rows" to "7 rows"', brief)
        self.assertNotIn("Reader's words: Line 2: Change \"5 rows\" to \"6 rows\"", brief)
        self.assertEqual(repair_row(out)["mechanical_applied"], 1)
        self.assertEqual(out["finalText"].splitlines()[1], "The table has 7 rows.")  # the repairer may re-edit a line only because an agent item cites it

    def test_an_ambiguous_old_a_non_clean_change_and_a_multi_clause_item_with_one_bad_clause_all_go_to_the_repairer_unapplied(self):
        report = 'Repairs\n1. Line 4: Change "a" to "b"\n2. Line 3: Change `x` to `y`, `z`.\n3. Line 2: Change "5 rows" to "6 rows" and change "nowhere" to "x".\n'
        out = scoped_run("sr2", report)
        row = repair_row(out)
        self.assertEqual((row["mechanical_applied"], row["agent_items"]), (0, 3))
        self.assertEqual(out["repairFiles"]["r1/REPAIR-PRE-report.md"], DOC)

    def test_a_trivial_item_is_applied_only_when_it_shares_a_line_with_a_material_item(self):
        report = 'Repairs\n1. [MATERIAL] Line 2: Change "5 rows" to "6 rows"\n2. [TRIVIAL] Line 2: Change "table" to "page table"\n3. [TRIVIAL] Line 4: Change "A" to "C"\n'
        out = scoped_run("sr3", report)
        self.assertEqual(repair_row(out)["mechanical_applied"], 2)
        self.assertEqual(out["finalText"].splitlines()[1:4], ["The page table has 6 rows.", "name: alpha", "the page lists A and B."])

    def test_the_smaller_conflicting_change_wins_and_the_loser_is_listed_and_reaches_nobody(self):
        reports = {"1:precision": 'Repairs\n1. Line 2: Change "The table has 5 rows." to "The table has 6 rows."\n', "1:facts": 'Repairs\n1. Line 2: Change "The table has 5 rows." to "The table lists 5 rows, of which 6 are open."\n'}
        out = run_scenario(scenario("sr4", {"maxRounds": 2}, verdicts={"1:precision": "FAIL", "1:facts": "FAIL"}, reports=reports, fileText=DOC))
        self.assertEqual(out["finalText"].splitlines()[1], "The table has 6 rows.")
        row = repair_row(out)
        self.assertEqual((row["mechanical_applied"], row["conflict_skipped"], row["agent_items"]), (1, 1, 0))
        self.assertIn("facts item 1", out["repairFiles"]["r1/REPAIR-BRIEF.md"].split("## Skipped, conflict")[1].split("##")[0])
        self.assertEqual(next(r for r in out["rows"] if r["stage"] == "round")["conflicts"], 1)

    def test_a_cite_less_item_uses_the_one_line_that_holds_its_old_and_an_item_with_no_line_at_all_is_counted_not_sent(self):
        report = 'Repairs\n1. Change "5 rows" to "6 rows"\n2. fix the tone\n3. Evidence line 4: Change "nowhere" to "x"\n'
        out = scoped_run("sr5", report)
        row = repair_row(out)
        self.assertEqual((row["mechanical_applied"], row["uncited"], row["agent_items"]), (1, 2, 0))
        self.assertEqual(out["finalText"], DOC.replace("5 rows", "6 rows"))

    def test_the_items_of_a_passing_check_are_not_applied_and_mark_no_line_hot(self):
        reports = {"1:precision": 'Repairs\n1. [MATERIAL] Line 2: Change "5 rows" to "6 rows"\n', "1:facts": 'Repairs\n1. [TRIVIAL] Line 2: Change "table" to "page table"\n'}
        out = run_scenario(scenario("sr6", {"maxRounds": 2}, verdicts={"1:precision": "FAIL", "1:facts": "PASS"}, reports=reports, fileText=DOC))
        self.assertEqual(out["finalText"].splitlines()[1], "The table has 6 rows.")  # facts passed: its trivial item shares the line but is not applied
        self.assertEqual(repair_row(out)["mechanical_applied"], 1)

    def test_an_agent_that_ignores_an_item_gives_unapplied_one_and_the_next_round_notes_it(self):
        out = scoped_run("sr7", 'Repairs\n1. Line 4: Change "A and B" to "A and C"\n', check="recall", edits=[{"replace": [3, "name: BETA"]}, {"insertAfter": [4, "an extra row"]}])
        row = repair_row(out)
        self.assertEqual((row["unapplied"], row["out_of_scope_reverted"]), (1, 1))
        r2 = next(r for r in out["rows"] if r["stage"] == "round" and r["round"] == 2)
        self.assertEqual(r2["prev_repair_unapplied"], 1)
        self.assertIn("recall item 1", out["repairFiles"]["r1/REPAIR-RESULT.md"])
        self.assertIn("REPAIR-RESULT.md", brief_of(out, "read-r2-all"))  # a diff reader is pointed at it

    def test_a_full_read_round_two_shows_no_repair_path_to_the_readers_but_the_round_row_has_it(self):
        out = scoped_run("sr8", 'Repairs\n1. Line 2: Change "5 rows" to "6 rows"\n', payload={"fast": False})
        self.assertNotIn("REPAIR-", brief_of(out, "read-r2-recall"))
        self.assertTrue(next(r for r in out["rows"] if r["stage"] == "round" and r["round"] == 2)["prev_repair_result"].endswith("r1/REPAIR-RESULT.md"))

    def test_a_failed_check_with_no_report_is_unscoped_nobody_is_sent_and_the_run_says_which_check(self):
        out = run_scenario(scenario("sr9", {"maxRounds": 2}, verdicts={"1:precision": "FAIL"}, reports={"1:precision": None}, fileText=DOC))
        self.assertNotIn("repair-r1", [c["name"] for c in out["agentCalls"]])
        row = repair_row(out)
        self.assertEqual((row["outcome"], row["unscoped_checks"]), ("no-change", 1))
        self.assertEqual(out["result"]["outcome"], "repair-failed")
        self.assertIn("no scope for precision", out["result"]["summary"])
        self.assertIn("## Not applied", out["repairFiles"]["r1/REPAIR-BRIEF.md"])

    def broken_scripts(self, mode):
        td = tempfile.mkdtemp(prefix="vouch-scripts-")
        self.addCleanup(shutil.rmtree, td, True)
        shutil.copytree(VERDICT.parent, td, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        real = VERDICT.parent / "repair_scope.py"
        body = {
            "plan-exit": "import sys\nsys.exit(3)\n",
            "plan-garbage": "print('not json')\n",
            "plan-edits-then-garbage": f"import subprocess, sys\nif sys.argv[1] == 'plan':\n    subprocess.call([sys.executable, '-I', {str(real)!r}, *sys.argv[1:]], stdout=subprocess.DEVNULL)\n    print('not json')\n    sys.exit(0)\nsys.exit(subprocess.call([sys.executable, '-I', {str(real)!r}, *sys.argv[1:]]))\n",
            "scope-exit": f"import subprocess, sys\nif sys.argv[1] == 'scope':\n    sys.exit(3)\nsys.exit(subprocess.call([sys.executable, '-I', {str(real)!r}, *sys.argv[1:]]))\n",
        }[mode]
        (Path(td) / "repair_scope.py").write_text(body)
        return str(Path(td) / "check_verdict.py")

    def test_a_plan_or_scope_that_fails_for_any_reason_leaves_a_repair_row_restores_the_file_and_ends_repair_failed(self):
        report = 'Repairs\n1. Line 4: tidy the page row\n'
        for mode, stage in (("plan-exit", "plan-failed"), ("plan-garbage", "plan-failed"), ("scope-exit", "scope-failed")):
            out = scoped_run(f"sf-{mode}", report, edits=[{"replace": [4, "the page lists A and B (edited)."]}], verdict_script=self.broken_scripts(mode))
            self.assertEqual(out["result"]["outcome"], "repair-failed", mode)
            row = repair_row(out)
            self.assertEqual(row["outcome"], stage, mode)
            self.assertIn("reason", row)
            self.assertEqual(out["finalText"], DOC, mode)  # the file is as it stood before the repairer
            self.assertIn("precision", out["result"]["summary"], mode)

    def test_a_failed_plan_or_scope_after_code_changed_the_file_puts_back_the_bytes_the_readers_read(self):
        report = 'Repairs\n1. Line 2: Change "5 rows" to "6 rows".\n'
        for mode, stage in (("plan-edits-then-garbage", "plan-failed"), ("scope-exit", "scope-failed")):
            out = scoped_run(f"sg-{mode}", report, verdict_script=self.broken_scripts(mode))
            self.assertEqual(out["result"]["outcome"], "repair-failed", mode)
            self.assertEqual(repair_row(out)["outcome"], stage, mode)
            self.assertEqual(out["finalText"], DOC, mode)  # code's own edit is undone too: nothing unrecorded stays in the file

    def test_a_failed_plan_leaves_someone_elses_edit_to_the_file_alone(self):
        report = 'Repairs\n1. Line 2: Change "5 rows" to "6 rows".\n'
        out = scoped_run("sh-foreign", report, foreignEditAt="read-r1-facts")  # someone adds a line after the readers read the file: `plan` refuses, and the line is not ours to undo
        self.assertEqual(out["result"]["outcome"], "repair-failed")
        self.assertEqual(repair_row(out)["outcome"], "plan-failed")
        self.assertEqual(out["finalText"], DOC + "OWNER EDIT\n")  # the owner's line is still there and code's edit was not applied on top of it
        self.assertIn("changed since", repair_row(out)["reason"])

    def test_a_lock_lost_before_scope_runs_no_scope_and_leaves_the_file_to_the_new_holder(self):
        out = scoped_run("sl", 'Repairs\n1. Line 4: tidy the page row\n', edits=[{"replace": [3, "name: BETA"]}], stealLockAt="repair-r1")
        self.assertEqual(out["result"]["outcome"], "lock-lost")
        self.assertNotIn("r1/REPAIR-RESULT.md", out["repairFiles"])
        self.assertEqual(repair_row(out)["outcome"], "lock-lost")
        self.assertIn("name: BETA", out["finalText"])  # scope never rewrote the file


# Public fixture mode (set by scripts/ci-par.py on the change path, decision #5996): the recorded inputs come only from the checked-in fixture root.
FIXTURE_PUBLIC = os.environ.get("VOUCH_FIXTURE_PUBLIC") == "1"
FIXTURE_ROOT = (Path(__file__).resolve().parent / "fixtures" / "vouch-public").resolve()


def public_recorded_root(test):
    """The checked-in fixture root, from VOUCH_RECORDED_ROOT, and nothing else. Missing, empty, not a folder or outside the fixture root fails the test (never skips, never a home fallback)."""
    raw = os.environ.get("VOUCH_RECORDED_ROOT") or ""
    if not raw:
        test.fail("VOUCH_FIXTURE_PUBLIC=1 needs VOUCH_RECORDED_ROOT set to the public fixture root")
    root = Path(raw).resolve()
    if not root.is_dir() or (root != FIXTURE_ROOT and FIXTURE_ROOT not in root.parents):
        test.fail(f"VOUCH_RECORDED_ROOT {root} is not an existing folder inside {FIXTURE_ROOT}")
    return root


RECORDED_ROOT = None if FIXTURE_PUBLIC else Path(os.environ.get("VOUCH_RECORDED_ROOT") or os.path.expanduser("~" + (os.environ.get("USER") or "")) + "/.local/share/coordinator-workspace")


class VouchRecordedRepair(unittest.TestCase):
    """Proofs a, b and c on real recorded vouch rounds (kept outside the repo, which is public): the readers' reports and the file bytes as recorded, through the real entry point.
    With VOUCH_RECORDED_REQUIRED=1 a missing round fails instead of skipping (kgate runs it that way with the two rounds copied there)."""

    PR = ("dotfiles-gardening/vouch-out-pr/r5", "pr-triage.md", "5")
    REQ = ("steward-architecture/vouch-out-req2/r2", "REQUIREMENTS.md", "2")

    def recorded(self, which, checks, payload=None, edits=None, name="rec"):
        rel, fname, rd = which
        base = (public_recorded_root(self) if FIXTURE_PUBLIC else RECORDED_ROOT) / rel
        if not (base / fname).is_file():
            if FIXTURE_PUBLIC:
                self.fail(f"the public fixture round {base} is missing {fname}: the change path never skips these")
            if os.environ.get("VOUCH_RECORDED_REQUIRED") == "1":
                self.fail(f"the recorded round {base} is required and is not here")
            self.skipTest("the recorded vouch round is not on this machine")
        doc = (base / fname).read_text(encoding="utf-8")
        reports = {f"1:{c}": (base / "checks" / f"{c}-r{rd}.md").read_text(encoding="utf-8") for c in checks}
        out = run_scenario(scenario(name, {"maxRounds": 2, **(payload or {})}, verdicts={f"1:{c}": "FAIL" for c in checks}, reports=reports, fileText=doc, fileName=fname, repairEdits={1: edits} if edits else {}))
        return doc, out

    def counts(self, out):
        row = repair_row(out)
        return {k: row[k] for k in ("mechanical_applied", "agent_items", "unapplied", "out_of_scope_reverted", "uncited", "conflict_skipped", "not_applied_no_anchor", "already_applied", "unscoped_checks")}

    def test_a_the_recorded_pr_triage_precision_report_is_applied_by_code_on_line_59_and_no_repairer_starts(self):
        doc, out = self.recorded(self.PR, ["precision"], {"level": "answer"}, name="rec-a")
        evidence(out, "a-recorded", doc)
        self.assertNotIn("repair-r1", [c["name"] for c in out["agentCalls"]])
        self.assertEqual(diff_lines(doc, out["finalText"]), [59])
        self.assertEqual(self.counts(out), {"mechanical_applied": 2, "agent_items": 0, "unapplied": 0, "out_of_scope_reverted": 0, "uncited": 0, "conflict_skipped": 0, "not_applied_no_anchor": 0, "already_applied": 0, "unscoped_checks": 0})
        self.assertEqual([x["by"] for x in out["records"] if x["t"] == "content"], ["writer-w", "vouch-apply-rec-a-r1"])
        line = out["finalText"].split("\n")[58]
        self.assertIn("#1224", line)  # precision 1's change (B-6 gains #1224)
        self.assertIn("open PRs", line)  # precision 2's change

    def test_a_the_recorded_pr_triage_precision_and_facts_reports_apply_three_send_facts_two_and_skip_the_conflict_loser(self):
        doc, out = self.recorded(self.PR, ["precision", "facts"], name="rec-a2")
        evidence(out, "a2-recorded", doc)
        self.assertEqual({k: v for k, v in self.counts(out).items() if k != "out_of_scope_reverted"}, {"mechanical_applied": 3, "agent_items": 1, "unapplied": 0, "uncited": 0, "conflict_skipped": 1, "not_applied_no_anchor": 0, "already_applied": 0, "unscoped_checks": 0})
        brief = out["repairFiles"]["r1/REPAIR-BRIEF.md"]
        sent = brief.split("## Sent to the repairer")[1].split("## Skipped")[0]
        self.assertIn("facts item 2", sent)
        self.assertNotIn("precision item 1", sent)
        self.assertIn("precision item 1", brief.split("## Skipped, conflict")[1].split("##")[0])

    def test_b_the_recorded_pr_triage_recall_report_reaches_the_repairer_with_its_words_and_code_applies_nothing(self):
        doc, out = self.recorded(self.PR, ["recall"], name="rec-b")
        evidence(out, "b-recorded", doc)
        counts = self.counts(out)
        self.assertEqual((counts["mechanical_applied"], counts["agent_items"], counts["conflict_skipped"], counts["not_applied_no_anchor"]), (0, 3, 0, 0))
        self.assertEqual(out["repairFiles"]["r1/REPAIR-PRE-pr-triage.md"], doc)  # recall 1 carries a clean Change and code still left it alone
        brief = brief_of(out, "repair-r1")
        for n in (1, 2, 3):
            self.assertIn(f"recall item {n}", brief)
        self.assertIn("B-6 on #1237, #1128, #1449;", brief)  # the reader's own words, whole

    def test_the_recorded_requirements_round_applies_nine_by_code_sends_seven_and_lists_five_recall_items_with_no_anchor(self):
        doc, out = self.recorded(self.REQ, ["precision", "facts", "recall"], name="rec-r2")
        self.assertEqual({k: v for k, v in self.counts(out).items() if k not in ("out_of_scope_reverted", "unapplied")}, {"mechanical_applied": 9, "agent_items": 7, "uncited": 0, "conflict_skipped": 0, "not_applied_no_anchor": 5, "already_applied": 0, "unscoped_checks": 0})
        self.assertEqual(diff_lines(doc, out["finalText"]), [13, 56, 256, 261, 276, 280, 283, 288, 291, 292])
        brief = out["repairFiles"]["r1/REPAIR-BRIEF.md"]
        self.assertEqual(brief.count("not applied: no anchor"), 5)

    def test_c_the_recorded_requirements_round_puts_back_an_edit_on_an_uncited_line(self):
        doc, out = self.recorded(self.REQ, ["precision", "facts", "recall"], edits=[{"replace": [100, "TAMPERED"]}], name="rec-c")
        evidence(out, "c-recorded", doc)
        self.assertEqual(out["finalText"].split("\n")[99], doc.split("\n")[99])
        self.assertNotIn("TAMPERED", out["finalText"])
        self.assertEqual(repair_row(out)["out_of_scope_reverted"], 1)


TWO_ITEMS = ("Repairs\n1. [MATERIAL] Line 3: the owner is missing. Evidence: src/owner.py:12. Change `name: alpha` to `name: alpha (owner: kit)`\n"
             "2. [MATERIAL] Line 4: the page lists C too. Evidence: src/pages.py:3. Change `A and B` to `A, B and C`\n")
TWO_EDITS = [{"replace": [3, "name: alpha (owner: kit)"]}, {"replace": [4, "the page lists A, B and C."]}]
LIST_2 = "- Line {n}: a reader said something is missing here. The addition did not pass a second read. Not checked."


def second_run(name, second=None, payload=None, doc=DOC, edits=None, reports=None, check="recall", **kw):
    """The scoped repair with two recall items on lines 3 and 4; the scripted second reader does what `second` says for round 1."""
    return scoped_run(name, TWO_ITEMS, check=check, edits=TWO_EDITS if edits is None else edits, doc=doc, payload={"secondRead": True, **(payload or {})}, reports=reports, secondRead={1: second or {}}, **kw)


class VouchSecondRead(unittest.TestCase):
    """The second read: before the repaired bytes are recorded one fresh reader confirms each changed line, and only confirmed lines are recorded.
    Real entry point, real vouch, check_verdict.py and repair_scope.py; only the agents are scripted."""

    def test_every_vouch_agent_shows_its_stage_limit_and_the_rows_carry_it_as_limit_ms(self):
        # run_scenario has already checked each recorded call (check_stage_limits): its timeout, and one Time limit line, third, with the same minutes.
        out = second_run("sr-limit", {})
        names = [c["name"] for c in out["agentCalls"]]
        self.assertTrue(any(n.startswith("read-r1-") for n in names) and "repair-r1" in names and "second-read-r1" in names, names)  # all three vouch stages ran
        self.assertEqual({c["timeout"] for c in out["agentCalls"]}, {"20 minutes"})
        for c in out["agentCalls"]:
            self.assertEqual(c["brief"].split("\n")[2], LIMIT_LINE.format(m=20), c["name"])
        want = 20 * 60_000
        readers = [r for r in out["rows"] if r["stage"] == "reader"]
        self.assertTrue(readers and all(r["limit_ms"] == want for r in readers), readers)
        recorded = [r for r in out["rows"] if r["stage"] == "repair" and r["outcome"] == "recorded"]
        self.assertTrue(recorded and all(r["limit_ms"] == want for r in recorded), recorded)

    # ---- P2a
    def test_the_second_reader_withdraws_one_of_two_changed_lines_the_record_holds_one_change_and_the_list_and_round_two_passes(self):
        out = second_run("sr-a", {"withdraw": ["Line 4"]})
        want = DOC.replace("name: alpha", "name: alpha (owner: kit)") + "\n" + LIST_2.format(n=4) + "\n"
        self.assertEqual(out["finalText"], want)
        self.assertEqual((out["result"]["outcome"], out["result"]["passed"], out["result"]["rounds"], out["finalVerify"]), ("passed", True, 2, 0))
        row = repair_row(out)
        self.assertEqual((row["outcome"], row["changed_lines_judged"], row["confirmed"], row["withdrawn"], row["withdrawn_lines"], row["second_read_no_verdict"], row["second_read"]), ("recorded", 2, 1, 1, [4], 0, True))
        self.assertIsInstance(row["second_read_ms"], int)
        self.assertEqual(row["unapplied"], 0)
        end = next(r for r in out["rows"] if r["stage"] == "end")
        self.assertEqual(end["withdrawn"], 1)
        self.assertIn("1 line not checked", out["result"]["summary"])
        r2 = next(r for r in out["rows"] if r["stage"] == "round" and r["round"] == 2)
        self.assertEqual(r2["path"], "diff-one")
        self.assertLessEqual(r2["changed_lines"], 10)
        # the recorded bytes are the confirmed ones: the content record of the repair is those bytes
        self.assertEqual([x["by"] for x in out["records"] if x["t"] == "content"][-1], "vouch-repair-sr-a-r1")
        # the second reader is a reader row of its own, not a round
        sr = [r for r in out["rows"] if r["stage"] == "reader" and r.get("path") == "second-read"]
        self.assertEqual([(r["reader"], r["round"], r["checks"]) for r in sr], [("vouch-reader-sr-a-r1-second", 1, ["recall", "precision", "facts"])])
        self.assertEqual(len([r for r in out["rows"] if r["stage"] == "round"]), 2)
        # the brief that round 2 reads: the item of the withdrawn line moved, the other stayed (the TS-built brief through the real `confirm`)
        brief = out["repairFiles"]["r1/REPAIR-BRIEF.md"]
        sent, rest = brief.split("## Skipped, conflict")
        self.assertIn("- recall item 1", sent)
        self.assertNotIn("recall item 2", sent)
        section = rest.split("## Withdrawn at the second read: not to be applied\n")[1].split("\n## ")[0]
        self.assertIn("- recall item 2 (L4)", section)
        self.assertIn("final file", section)
        self.assertIn("Withdrawn at the second read: recall item 2", out["repairFiles"]["r1/REPAIR-RESULT.md"])
        self.assertIn("r1/REPAIR-BRIEF.md", brief_of(out, "read-r2-all"))  # round 2 is pointed at the brief that holds the section
        self.assertEqual(out["repairFiles"]["r1/SECOND-READ.md"].count("CONFIRMED"), 1)
        self.assertEqual(out["stepNames"].count("mark-r1-second-read-start"), 1)  # the start time is journaled
        self.assertIn("log-r1-second-read", out["stepNames"])

    def test_a_key_the_second_reader_gave_no_row_is_withdrawn_and_counted_as_no_verdict(self):
        out = second_run("sr-omit", {"omit": ["Line 4"]})
        self.assertEqual(out["finalText"], DOC.replace("name: alpha", "name: alpha (owner: kit)") + "\n" + LIST_2.format(n=4) + "\n")
        row = repair_row(out)
        self.assertEqual((row["withdrawn"], row["second_read_no_verdict"], row["confirmed"]), (1, 1, 1))

    def test_a_row_with_any_word_but_confirmed_is_withdrawn(self):
        out = second_run("sr-word", {"omit": ["Line 4"], "rows": ["Line 4: maybe"]})
        self.assertEqual(repair_row(out)["withdrawn"], 1)
        self.assertIn(LIST_2.format(n=4), out["finalText"])

    def test_a_code_applied_change_the_second_reader_withdraws_goes_back_and_leaves_none_under_applied_by_code(self):
        report = 'Repairs\n1. [MATERIAL] Line 2: Change "5 rows" to "6 rows" (the table has 6).\n'
        out = scoped_run("sr-code", report, check="precision", doc=DOC, payload={"secondRead": True}, secondRead={1: {"withdraw": ["Line 2"]}})
        self.assertEqual(out["finalText"], DOC + "\n- Line 2: a reader said part of this line does not stand. The correction did not pass a second read. Not checked.\n")
        brief = out["repairFiles"]["r1/REPAIR-BRIEF.md"]
        self.assertTrue(brief.startswith("## Applied by code (confirm each is in the file)\n- none\n"))
        self.assertIn("- precision item 1 (L2)", brief.split("## Withdrawn at the second read")[1])
        self.assertNotIn("repair-r1", [c["name"] for c in out["agentCalls"]])  # no repairer: only code changed the file, and the second read still judged it
        self.assertEqual(repair_row(out)["withdrawn"], 1)
        self.assertEqual(out["result"]["outcome"], "passed")

    # ---- P2b
    def test_the_second_reader_writes_no_file_the_run_ends_not_passed_and_the_file_holds_the_as_read_bytes(self):
        out = second_run("sr-nofile", {"noFile": True})
        self.assertEqual((out["result"]["passed"], out["result"]["outcome"]), (False, "repair-failed"))
        self.assertEqual(out["finalText"], DOC)
        row = repair_row(out)
        self.assertEqual((row["outcome"], row["reason"], row["second_read_no_verdict"], row["changed_lines_judged"], row["withdrawn"]), ("second-read-failed", "no verdict file", 2, 2, 0))
        self.assertEqual([x["by"] for x in out["records"] if x["t"] == "content"], ["writer-w"])  # nothing of the repair was recorded
        self.assertEqual(len([r for r in out["rows"] if r["stage"] == "round"]), 1)

    # ---- P2c
    def test_second_read_false_gives_the_old_loop_with_the_same_bytes_and_the_old_rows_plus_second_read_false(self):
        on = second_run("sr-on", {})  # every line confirmed
        off = second_run("sr-off", payload={"secondRead": False})
        self.assertEqual(off["finalText"], on["finalText"])
        self.assertEqual(off["finalText"], DOC.replace("name: alpha", "name: alpha (owner: kit)").replace("A and B", "A, B and C"))
        self.assertEqual([c["name"] for c in off["agentCalls"]], ["read-r1-recall", "read-r1-precision", "read-r1-facts", "repair-r1", "read-r2-all"])
        self.assertTrue(all(n not in off["stepNames"] for n in ("scope-r1", "mark-r1-second-read-start", "log-r1-second-read")))
        self.assertEqual(off["secondReads"], {})
        key_sets = lambda out, stage: sorted({tuple(sorted(r)) for r in out["rows"] if r["stage"] == stage})
        repair_off = {"workflow", "run", "stage", "outcome", "duration_ms", "round", "record_ms", "mechanical_applied", "agent_items", "unapplied", "out_of_scope_reverted", "uncited", "conflict_skipped",
                      "not_applied_no_anchor", "already_applied", "unscoped_checks", "repair_mode", "second_read", "utc", "limit_ms"}
        self.assertEqual(key_sets(off, "repair"), [tuple(sorted(repair_off))])
        self.assertEqual([r["second_read"] for r in off["rows"] if r["stage"] in ("start", "repair")], [False, False])
        end_off = next(r for r in off["rows"] if r["stage"] == "end")
        self.assertNotIn("withdrawn", end_off)
        self.assertNotIn("not checked", off["result"]["summary"])
        row_on = repair_row(on)
        self.assertEqual({k for k in row_on} - {k for k in repair_row(off)}, {"changed_lines_judged", "confirmed", "withdrawn", "withdrawn_lines", "second_read_no_verdict", "second_read_ms"})
        self.assertEqual([r["second_read"] for r in on["rows"] if r["stage"] in ("start", "repair")], [True, True])
        self.assertEqual(next(r for r in on["rows"] if r["stage"] == "end")["withdrawn"], 0)

    def test_the_old_paths_never_start_a_second_reader_and_write_no_second_read_field(self):
        # once with no `secondRead` and once with `secondRead: true`: the flag changes nothing on a path that is not scoped or not fast
        for flag in ({}, {"secondRead": True}):
            for name, payload in (("sr-agent", {"repair": "agent"}), ("sr-all", {"gate": "all"}), ("sr-slow", {"fast": False, "gate": "all"}), ("sr-slow-sev", {"fast": False})):
                out = run_scenario(scenario(name, {**payload, **flag}, verdicts={"1:recall": "FAIL"}))
                self.assertFalse([c for c in out["agentCalls"] if c["name"].startswith("second-read")], (name, flag))
                for r in out["rows"]:
                    self.assertNotIn("second_read", r, (name, flag))
                    self.assertNotIn("withdrawn", r, (name, flag))

    # ---- P1: off by default
    def test_a_run_that_does_not_name_the_second_read_runs_none_and_writes_none_of_its_keys(self):
        out = scoped_run("sr-default", TWO_ITEMS, check="recall", edits=TWO_EDITS, doc=DOC)
        self.assertEqual((out["result"]["outcome"], out["result"]["rounds"]), ("passed", 2))  # a run that failed early could not show the absence
        self.assertEqual(repair_row(out)["repair_mode"], "scoped")  # the scoped repair ran
        self.assertIn("repair-r1", [c["name"] for c in out["agentCalls"]])
        self.assertFalse([c for c in out["agentCalls"] if c["name"].startswith("second-read")])
        self.assertFalse([n for n in out["stepNames"] if "second-read" in n])
        self.assertEqual(out["secondReads"], {})
        self.assertFalse([k for k in out["repairFiles"] if "SECOND-READ" in k])
        self.assertFalse([r for r in out["rows"] if r["stage"] == "reader" and r.get("path") == "second-read"])
        for r in out["rows"]:
            for key in ("second_read", "withdrawn", "changed_lines_judged", "second_read_no_verdict"):
                self.assertNotIn(key, r, (r["stage"], key))
        self.assertNotIn("not checked", out["result"]["summary"])

    def test_a_repair_that_changes_nothing_starts_no_second_reader(self):
        out = scoped_run("sr-none", TWO_ITEMS, check="recall", doc=DOC, edits=[], payload={"secondRead": True}, secondRead={1: {}})
        self.assertIn("scope-r1", out["stepNames"])  # the second read was on: only the empty repair kept it from starting a reader
        self.assertIs(repair_row(out)["second_read"], True)
        self.assertFalse([c for c in out["agentCalls"] if c["name"].startswith("second-read")])
        self.assertNotIn("log-r1-second-read", out["stepNames"])
        self.assertEqual((out["result"]["outcome"], repair_row(out)["outcome"]), ("repair-failed", "no-change"))

    # ---- the second reader's brief
    def test_the_second_reader_is_a_fresh_reader_seat_agent_with_the_evidence_wording_the_snapshot_rule_and_none_of_the_repair_list_wording(self):
        out = second_run("sr-brief", {})
        call = next(c for c in out["agentCalls"] if c["name"] == "second-read-r1")
        reader_seat = fast_reader_seat("high")
        self.assertEqual(call["model"], {k: reader_seat[k] for k in ("instanceId", "model", "options")})
        b = call["brief"]
        self.assertTrue(b.startswith("Seat: Builder (small)"))
        self.assertEqual(b.split("\n")[1].split(" = ")[0].split(":")[0], "Bar")
        self.assertIn("Your reader name is: vouch-reader-sr-brief-r1-second\n", b)
        names = [c["name"] for c in out["agentCalls"]]
        self.assertNotIn("vouch-reader-sr-brief-r1-second", " ".join(c["brief"] for c in out["agentCalls"] if c["name"] != "second-read-r1"))
        for words in ("Snapshot rule.", "SECOND-READ.diff", "SECOND-READ-LINES.md", "report.md.numbered", "vouch-out/r1/report.md", "MANIFEST.md", "Batch your commands (several greps or `gh` calls in one shell call)."):
            self.assertIn(words, b)
        self.assertIn("open the evidence for every statement the diff adds or changes", b)
        self.assertIn("does the change drop, add or move something the owner acts on? Do not re-sample the rest of the file: it was read whole.", b)
        for words in ("repair list", "left unapplied", "List every repair in one pass", "write the report tersely", "Do not stop at the first few"):
            self.assertNotIn(words, b)
        self.assertNotIn("WITHDRAW the changed line that causes it", b)  # no withdraw-on-stale: staleness goes in the reason of the row, the line is judged on its own evidence
        self.assertIn("still judge each line on its own evidence", b)
        self.assertIn("Write no Repairs list and no replacement text", b)
        self.assertEqual(names.index("second-read-r1"), names.index("repair-r1") + 1)

    def test_round_two_keeps_its_wording_byte_for_byte(self):
        out = second_run("sr-r2", {})
        b = brief_of(out, "read-r2-all")
        self.assertIn("- recall: does the change drop, add or move something the owner acts on? Was every item of the previous round's repair list for this check applied? An item left unapplied is a FAIL. Do not re-sample the rest of the file: it was read whole.\n", b)
        self.assertIn("- precision: open the evidence for every statement the diff adds or changes, and for every statement that rests on a number the diff changed. A claim fails if it was done, tracked, decided, not yet due, a description and not a promise, or overstated. "
                      "FAIL if one does not stand. Confirm each item of the previous round's repair list for this check was applied; an item left unapplied is a FAIL.\n", b)
        self.assertIn("- facts: check every particular in the changed lines against its source (number, name, time, line citation, count, quoted word). Recount over the whole file any total, count or numbered list the change touches. "
                      "Recheck line citations into this same file below a changed line: an insert or a delete shifts them. FAIL if any particular is wrong. Confirm each item of the previous round's repair list for this check was applied; an item left unapplied is a FAIL.\n", b)
        self.assertIn("List every repair in one pass, most serious first. Do not stop at the first few: a finding you leave out here is not looked for again. Batch your commands (several greps or `gh` calls in one shell call) and write the report tersely.", b)

    # ---- the second reader can write: nothing it touches reaches the record
    def tampered(self, name, targets, withdraw=("Line 4",)):
        clean = second_run(f"{name}-clean", {"withdraw": list(withdraw)})
        out = second_run(name, {"withdraw": list(withdraw), "tamper": targets})
        return clean, out

    def test_an_edit_to_the_owner_file_the_plan_the_brief_the_lines_or_the_diff_never_reaches_the_record(self):
        for target in ("owner", "plan", "brief", "lines", "diff"):
            clean, out = self.tampered(f"sr-t-{target}", [target])
            self.assertEqual(out["finalText"], clean["finalText"], target)
            self.assertNotIn("SNEAKED", out["finalText"], target)
            for f in ("REPAIR-BRIEF.md", "REPAIR-RESULT.md", "REPAIR-PLAN.json"):
                norm = lambda o: re.sub(r"[^\s\"')]*wf-\w+(?=/)", "WORK", o["repairFiles"]["r1/" + f])
                self.assertEqual(norm(out), norm(clean), f"{target} {f}")
            self.assertEqual((out["result"]["outcome"], repair_row(out)["withdrawn"]), ("passed", 1), target)

    def test_an_edit_to_the_as_read_copy_is_put_back_from_the_journaled_bytes_and_the_record_holds_the_real_as_read_line(self):
        clean, out = self.tampered("sr-t-asread", ["asread"])
        self.assertEqual(out["finalText"], clean["finalText"])
        self.assertIn("the page lists A and B.\n", out["finalText"])  # the withdrawn line is the real as-read line
        self.assertNotIn("TAMPERED", out["finalText"])
        self.assertEqual(out["archives"]["r1/report.md"], DOC)  # the archive holds the bytes the readers read again
        self.assertIs(repair_row(out)["as_read_restored"], True)
        self.assertEqual(out["result"]["outcome"], "passed")

    def test_an_edit_to_a_snapshot_ends_the_run_not_passed_with_the_as_read_bytes_and_says_tampered(self):
        out = second_run("sr-t-snap", {"tamper": ["snap"]})
        self.assertEqual((out["result"]["passed"], out["result"]["outcome"]), (False, "repair-failed"))
        self.assertEqual(out["finalText"], DOC)
        row = repair_row(out)
        self.assertEqual((row["outcome"], row["reason"], row["tampered"]), ("second-read-failed", "tampered", [f"candidate-report.md"]))

    # ---- the way a run can stop
    def test_the_lock_lost_while_the_second_reader_read_stops_the_run_before_confirm_changes_anything(self):
        out = second_run("sr-lock", {}, stealLockAt="second-read-r1")
        self.assertEqual(out["result"]["outcome"], "lock-lost")
        self.assertEqual([r["outcome"] for r in out["rows"] if r["stage"] == "repair"], ["lock-lost"])
        self.assertEqual([x["by"] for x in out["records"] if x["t"] == "content"], ["writer-w"])

    def test_a_second_repair_adds_a_second_block_to_the_list_already_in_the_file(self):
        reports = {"1:recall": TWO_ITEMS, "2:recall": "Repairs\n1. [MATERIAL] Line 1: fix the title\n"}
        out = run_scenario(scenario("sr-two", {"maxRounds": 3, "secondRead": True}, verdicts={"1:recall": "FAIL", "2:recall": "FAIL"}, reports=reports, fileText=DOC,
                                    repairEdits={1: TWO_EDITS, 2: [{"replace": [1, "# Rows (title fixed)"]}]}, secondRead={1: {"withdraw": ["Line 4"]}, 2: {"withdraw": ["Line 1"]}}))
        want = DOC.replace("name: alpha", "name: alpha (owner: kit)") + "\n" + LIST_2.format(n=4) + "\n\n" + LIST_2.format(n=1) + "\n"
        self.assertEqual(out["finalText"], want)
        self.assertEqual((out["result"]["outcome"], out["result"]["rounds"]), ("passed", 3))
        self.assertEqual(next(r for r in out["rows"] if r["stage"] == "end")["withdrawn"], 2)
        self.assertIn("2 lines not checked", out["result"]["summary"])


# AGENT-41 run 3: builder_small on each harness, fast on and off. Each case names the harness's own effort option and a seat value it allows.
# Cursor has no instance id yet (its t3_adapters prefix is null), so its builder_small instance maps to no harness and carries no effort option.
MATRIX = [
    ("claude", "seat-builder", "effort", "xhigh", "Haiku 5.5 xhigh (via Claude Code)"),
    ("antigravity", "antigravity", "thought_level", "medium", "Gemini 4 medium (via Antigravity)"),
    ("pi", "pi", "thinking", "low", "DeepSeek low (via Pi)"),
    ("codex", "codex", "reasoningEffort", "medium", "GPT medium (via Codex)"),
    ("cursor", "cursor-seat-builder", None, None, "Cursor (via Cursor)"),
]


# AGENT-41 run 4 (amended.md:104): the codex instance must carry a model its driver lists (seats.json t3_adapters.codex.hidden_models). A Claude model is refused.
CODEX_MODEL = "gpt-6.1-sol"


def _models_for(td, instance_id, option, value, label):
    options = [{"id": option, "value": value}] if option else []
    model = CODEX_MODEL if instance_id == "codex" else SEATS["builder_small"]["model"]
    path = Path(td) / "models.json"
    path.write_text(json.dumps({**SEATS, "builder_small": {**SEATS["builder_small"], "instanceId": instance_id, "model": model, "options": options, "label": label}}), encoding="utf-8")
    return str(path)


def _policy_effort(harness):
    return json.loads(SEATS_POLICY.read_text(encoding="utf-8"))["t3_adapters"][harness]["fast_reader_effort"]


class VouchHarnessMatrixTest(unittest.TestCase):
    def test_fast_off_starts_every_known_harness_at_its_own_effort_and_refuses_an_unknown_instance(self):
        for harness, instance_id, option, value, label in MATRIX:
            with tempfile.TemporaryDirectory() as td:
                out = run_scenario(scenario("m-off-" + harness, {"fast": False}, seat_models=_models_for(td, instance_id, option, value, label)))
            if option is None:
                # AGENT-41 run 4 (amended.md:104, 110): an instance no rule maps is an invalid table, so cursor is refused even with fast: false,
                # before anything is recorded or any agent runs.
                self.assertEqual((out["result"]["outcome"], out["agentCalls"], out["records"]), ("refused-no-seat-models", [], []), harness)
                self.assertIn("which is not a known instance", json.dumps(out), harness)
                continue
            self.assertNotEqual(out["result"]["outcome"], "refused-no-seat-models", harness)
            start = next(r for r in out["rows"] if r["stage"] == "start")
            self.assertEqual(start["reader_effort"], value, harness)

    def test_fast_on_starts_at_the_harness_fast_reader_effort_and_cursor_refuses(self):
        for harness, instance_id, option, value, label in MATRIX:
            with tempfile.TemporaryDirectory() as td:
                out = run_scenario(scenario("m-on-" + harness, {"fast": True}, seat_models=_models_for(td, instance_id, option, value, label)))
            if option is None:
                self.assertEqual((out["result"]["outcome"], out["agentCalls"], out["records"]), ("refused-no-seat-models", [], []), harness)
                self.assertIn("which is not a known instance", json.dumps(out), harness)
            else:
                self.assertNotEqual(out["result"]["outcome"], "refused-no-seat-models", harness)
                start = next(r for r in out["rows"] if r["stage"] == "start")
                self.assertEqual(start["reader_effort"], _policy_effort(harness), harness)

    def test_a_reader_effort_the_harness_does_not_allow_refuses_before_anything_runs(self):
        # Pi's effort values are low and high (seats.json t3_adapters.pi), so medium is refused by withEffort
        with tempfile.TemporaryDirectory() as td:
            out = run_scenario(scenario("m-pi-medium", {"fast": True, "readerEffort": "medium"}, seat_models=_models_for(td, "pi", "thinking", "low", "DeepSeek low (via Pi)")))
        self.assertEqual((out["result"]["outcome"], out["agentCalls"], out["records"]), ("refused-no-seat-models", [], []))

    def test_a_missing_policy_file_refuses_the_table_with_fast_off_and_with_fast_on(self):
        for fast in (False, True):
            sc = scenario("m-nopolicy-%s" % fast, {"fast": fast})
            sc["seatsPolicy"] = "/nonexistent/seats.json"  # AGENT-41 run 4 (amended.md:104): with no policy no Claude seat name is known, so the table is refused
            out = run_scenario(sc)
            if fast:
                self.assertEqual((out["result"]["outcome"], out["agentCalls"], out["records"]), ("refused-no-seat-models", [], []))
                self.assertIn("which is not a known instance", json.dumps(out))
            else:
                self.assertEqual((out["result"]["outcome"], out["agentCalls"], out["records"]), ("refused-no-seat-models", [], []))
                self.assertIn("which is not a known instance", json.dumps(out))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Black-box and runtime-contract tests for native ~/.t3/workflows/ (M3, M4, M6)."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WF_DIR = REPO / "dot_t3/workflows"
APPROVALS = REPO / "dot_config/private_agent-harness/schedule-approvals.yaml"

EXPECTED_FILES = (
    "merge-gate.ts",
    "stewards.ts",
    "workstream-catchup.ts",
    "change.ts",
    "vouch.ts",
)

EXPECTED_SCHEDULED = (
    "steward-budget",
    "steward-email",
    "steward-homelab",
    "steward-backups",
    "steward-security",
    "steward-dotfiles-hygiene",
    "watchdog-hourly",
)

# Node harness that loads each TypeScript workflow against a strict T3 API contract mock:
# - step() rejects function arguments (requires an Effect from Effect.gen, not Effect.fn)
# - agent() requires model to be { instanceId, model } and returns { value, thread }
# - ask() and pullRequests.wait() return Option.some(...) / Option.none()
# - pullRequests.read() and pullRequests.act() fail if called outside step()
NODE_CONTRACT_HARNESS = r"""
const os = require('node:os');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');

const wfDir = process.argv[1];
const approvalsPath = process.argv[2];

// Isolate XDG config & state so steward/change workflow executions never touch real ~/.local/state
// and always see an enabled schedule-approvals.yaml.
const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 't3-wf-contract-'));
const tmpCfg = path.join(tmpRoot, 'cfg');
const tmpState = path.join(tmpRoot, 'state');
fs.mkdirSync(path.join(tmpCfg, 'agent-harness'), { recursive: true });
fs.mkdirSync(tmpState, { recursive: true });
fs.copyFileSync(approvalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
process.env.XDG_CONFIG_HOME = tmpCfg;
process.env.XDG_STATE_HOME = tmpState;
process.on('exit', () => { try { fs.rmSync(tmpRoot, { recursive: true, force: true }); } catch {} });

const Option = {
  some: (value) => ({ _tag: 'Some', value }),
  none: () => ({ _tag: 'None' }),
  isSome: (o) => o && o._tag === 'Some',
  isNone: (o) => !o || o._tag === 'None',
};

function mkYieldable(thunk) {
  return {
    _kind: 'yieldable',
    [Symbol.iterator]: function* () {
      return yield thunk;
    },
  };
}

const Effect = {
  fn: (genFn) => (...args) => ({ _kind: 'effect', genFn, args }),
  gen: (genFn) => ({ _kind: 'effect', genFn, args: [] }),
};

const Schema = {
  Struct: (x) => x,
  String: 'string',
  Boolean: 'boolean',
  Number: 'number',
  Literals: (x) => x,
  optionalKey: (x) => x,
};

let inStep = false;
const registered = [];

function runEffectSync(eff) {
  if (!eff || eff._kind !== 'effect') {
    throw new Error(`Expected Effect object, got ${typeof eff}`);
  }
  const it = eff.genFn(...eff.args);
  let next = it.next();
  while (!next.done) {
    const yielded = next.value;
    const res = typeof yielded === 'function' ? yielded() : yielded;
    next = it.next(res);
  }
  return next.value;
}

const agentCalls = [];
const stepNames = [];
const T3 = {
  workflow: (name, opts, body) => {
    if (typeof body !== 'function') throw new Error(`${name}: workflow body must be Effect.fn`);
    registered.push({ name, opts, body });
  },
  step: (name, _opts, eff) => {
    if (typeof eff === 'function') {
      throw new Error(`step(${name}) received a function (Effect.fn) instead of an Effect (Effect.gen)`);
    }
    if (!eff || eff._kind !== 'effect') {
      throw new Error(`step(${name}) did not receive an Effect`);
    }
    return mkYieldable(() => {
      stepNames.push(name);
      inStep = true;
      try {
        return runEffectSync(eff);
      } finally {
        inStep = false;
      }
    });
  },
  agent: (name, opts) => {
    if (!opts || typeof opts.model !== 'object' || !opts.model.instanceId || !opts.model.model) {
      throw new Error(`agent(${name}) model must be { instanceId, model }, got ${JSON.stringify(opts?.model)}`);
    }
    if (opts.model.options !== undefined) {
      if (!Array.isArray(opts.model.options)) {
        throw new Error(`agent(${name}) model.options must be an array of { id, value }, got ${JSON.stringify(opts.model.options)}`);
      }
      for (const entry of opts.model.options) {
        const validId = entry && typeof entry === 'object' && typeof entry.id === 'string' && entry.id.trim().length > 0;
        const validVal = validId && (typeof entry.value === 'boolean' || (typeof entry.value === 'string' && entry.value.trim().length > 0));
        if (!validVal) {
          throw new Error(`agent(${name}) model.options entry must be { id: non-empty string, value: non-empty string|boolean }, got ${JSON.stringify(entry)}`);
        }
      }
    }
    if (opts.workspace !== undefined) {
      const ws = opts.workspace;
      if (!ws || typeof ws !== 'object' || ws.type !== 'existing_worktree' || typeof ws.worktreePath !== 'string' || !ws.worktreePath.trim()) {
        throw new Error(`agent(${name}) workspace must be { type: 'existing_worktree', worktreePath, branch? }, got ${JSON.stringify(ws)}`);
      }
    }
    agentCalls.push({ name, opts });
    return mkYieldable(() => ({ value: 'VERDICT: PASS', thread: { id: 't-1' } }));
  },
  ask: (_name, _opts) => mkYieldable(() => Option.some({ choice: 'approve' })),
  daily: (t, o) => ({ kind: 'daily', t, o }),
  every: (i) => ({ kind: 'every', i }),
  pullRequests: {
    wait: () => mkYieldable(() => Option.some({ checks: 'passed' })),
    read: () => mkYieldable(() => {
      if (!inStep) throw new Error('pullRequests.read called outside step()');
      return { title: 'Test PR' };
    }),
    act: () => mkYieldable(() => {
      if (!inStep) throw new Error('pullRequests.act called outside step()');
      return { ok: true };
    }),
  },
};

function loadTs(filePath) {
  const src = fs.readFileSync(filePath, 'utf8');
  const js = stripTypeScriptTypes(src)
    .replace(/^import \* as (\w+) from "([^"]+)";$/gm, 'const $1 = require("$2");')
    .replace(/^import \{([^}]+)\} from "([^"]+)";$/gm, 'const {$1} = require("$2");')
    .replace(/^export function (\w+)/gm, 'const $1 = exports.$1 = function $1');
  const mod = { exports: {} };
  const sandbox = { require, module: mod, exports: mod.exports, process, console, Buffer, Date, RegExp, JSON, Array, Object, String, Number, Boolean, T3, Effect, Schema, Option };
  vm.runInNewContext(js, sandbox, { filename: filePath });
  return mod.exports;
}

const stewardsMod = loadTs(path.join(wfDir, 'stewards.ts'));
const mergeGateMod = loadTs(path.join(wfDir, 'merge-gate.ts'));
const catchupMod = loadTs(path.join(wfDir, 'workstream-catchup.ts'));
loadTs(path.join(wfDir, 'change.ts'));
loadTs(path.join(wfDir, 'vouch.ts'));

// 1. Verify JS isScheduleEnabledInText works for EVERY scheduled workflow including last entry (watchdog-hourly)
// Active schedules in F1.0: steward-budget, steward-homelab, watchdog-hourly.
// Disabled unasked-for stewards in F1.0: steward-email, steward-backups, steward-security, steward-dotfiles-hygiene.
const approvalsRaw = fs.readFileSync(approvalsPath, 'utf8');
const enabledExpected = ['steward-budget', 'steward-homelab', 'watchdog-hourly'];
const disabledExpected = ['steward-email', 'steward-backups', 'steward-security', 'steward-dotfiles-hygiene'];
for (const name of enabledExpected) {
  if (!stewardsMod.isScheduleEnabledInText(approvalsRaw, name)) {
    throw new Error(`isScheduleEnabledInText returned false for enabled entry: ${name}`);
  }
  const disabled = approvalsRaw.replace(
    new RegExp(`(  ${name}:\\n[\\s\\S]*?enabled:\\s*)true`),
    '$1false'
  );
  if (stewardsMod.isScheduleEnabledInText(disabled, name)) {
    throw new Error(`isScheduleEnabledInText returned true for disabled entry: ${name}`);
  }
}
for (const name of disabledExpected) {
  if (stewardsMod.isScheduleEnabledInText(approvalsRaw, name)) {
    throw new Error(`isScheduleEnabledInText returned true for F1.0-disabled entry: ${name}`);
  }
  const reenabled = approvalsRaw.replace(
    new RegExp(`(  ${name}:\\n[\\s\\S]*?enabled:\\s*)false`),
    '$1true'
  );
  if (!stewardsMod.isScheduleEnabledInText(reenabled, name)) {
    throw new Error(`isScheduleEnabledInText returned false for re-enabled entry: ${name}`);
  }
}

// 2. Verify escapeHtml escapes quotes
if (catchupMod.escapeHtml('"a&<b>"') !== '&quot;a&amp;&lt;b&gt;&quot;') {
  throw new Error('escapeHtml failed to escape quotes/entities');
}

// 3. Execute steward, change, and merge-gate workflow bodies against the strict T3 mock to prove step/agent/Option/pullRequests contracts
const stewardWf = registered.find((w) => w.name === 'steward-budget');
if (!stewardWf) {
  throw new Error('steward-budget workflow not registered');
}
const stewardRes = runEffectSync(stewardWf.body({}));
if (stewardRes.outcome !== 'healthy' && stewardRes.outcome !== 'flagged') {
  throw new Error(`steward-budget workflow failed under strict mock: ${JSON.stringify(stewardRes)}`);
}

const changeWf = registered.find((w) => w.name === 'change');
const { execFileSync } = require('node:child_process');
const tmpRepo = path.join(tmpRoot, 'repo');
fs.mkdirSync(tmpRepo, { recursive: true });
execFileSync('git', ['-C', tmpRepo, 'init', '-b', 'main'], { stdio: 'ignore' });
execFileSync('git', ['-C', tmpRepo, 'config', 'user.email', 't@example.com'], { stdio: 'ignore' });
execFileSync('git', ['-C', tmpRepo, 'config', 'user.name', 'Test'], { stdio: 'ignore' });
fs.writeFileSync(path.join(tmpRepo, 'README.md'), 'hi\n', 'utf8');
execFileSync('git', ['-C', tmpRepo, 'add', 'README.md'], { stdio: 'ignore' });
execFileSync('git', ['-C', tmpRepo, 'commit', '-m', 'init'], { stdio: 'ignore' });

const sentinelIntent = 'OWNER-INTENT-VERBATIM-SENTINEL-F1-0';
const customBranch = 'feat/f1-test-branch';
const changeRes = runEffectSync(changeWf.body({
  name: 'f1-test',
  project: '/registered/mac/path',
  projectPath: tmpRepo,
  bar: 'shared',
  goal: 'test goal',
  branch: customBranch,
  ownerIntent: sentinelIntent,
}));
if (changeRes.outcome !== 'completed') {
  throw new Error(`change workflow failed under strict mock: ${JSON.stringify(changeRes)}`);
}
if (!changeRes.worktreePath || !changeRes.worktreePath.includes('t3-change-f1-test-')) {
  throw new Error(`change workflow did not create isolated worktree: ${JSON.stringify(changeRes)}`);
}
if (changeRes.branch !== customBranch) {
  throw new Error(`change workflow ignored custom branch: got ${changeRes.branch}`);
}
execFileSync('git', ['-C', tmpRepo, 'worktree', 'remove', '--force', changeRes.worktreePath], { stdio: 'ignore' });
for (const stage of ['explore-and-intent', 'intent-check-opus', 'intent-check-neon', 'implement', 'diff-review-opus', 'diff-review-neon']) {
  const call = agentCalls.find((c) => c.name === stage);
  if (!call || !String(call.opts.brief || '').includes(sentinelIntent)) {
    throw new Error(`change stage ${stage} did not receive ownerIntent verbatim`);
  }
}
const implCall = agentCalls.find((c) => c.name === 'implement');
if (!implCall.opts.workspace || implCall.opts.workspace.type !== 'existing_worktree'
    || implCall.opts.workspace.worktreePath !== changeRes.worktreePath
    || implCall.opts.workspace.branch !== customBranch) {
  throw new Error(`implement did not receive matching existing_worktree workspace: ${JSON.stringify(implCall.opts.workspace)}`);
}
for (const mark of ['mark-explore-start', 'mark-intent-check-start', 'mark-approval-start', 'mark-implement-start', 'mark-review-start']) {
  if (!stepNames.includes(mark)) {
    throw new Error(`missing journaled start-timestamp step: ${mark}`);
  }
}
const logLines = fs.readFileSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), 'utf8').trim().split('\n').map((l) => JSON.parse(l));
for (const st of ['explore-and-intent', 'intent-check', 'intent-approval', 'prepare-worktree', 'implement', 'verify', 'diff-review']) {
  const row = logLines.find((r) => r.workflow === 'change' && r.run === 'f1-test' && r.stage === st && typeof r.duration_ms === 'number');
  if (!row) {
    throw new Error(`change workflow did not log duration_ms for stage ${st}`);
  }
}

// Fail-closed test: existing branch ('main' or customBranch) MUST NOT invoke implement or edit main
const callsBeforeFail = agentCalls.length;
const existingBranchRes = runEffectSync(changeWf.body({
  name: 'f1-fail-closed',
  project: '/registered/mac/path',
  projectPath: tmpRepo,
  bar: 'personal',
  goal: 'must fail closed on existing branch',
  branch: customBranch,
}));
if (existingBranchRes.outcome !== 'worktree-failed') {
  throw new Error(`expected worktree-failed on existing branch, got ${JSON.stringify(existingBranchRes)}`);
}
const implAfterFail = agentCalls.slice(callsBeforeFail).find((c) => c.name === 'implement');
if (implAfterFail) {
  throw new Error('change workflow invoked implement after prepare-worktree failed (fail-open onto main)!');
}

// Execute merge-gate with Option.none() timeout -> must NOT merge
T3.pullRequests.wait = () => mkYieldable(() => Option.none());
const mgWf = registered.find((w) => w.name === 'merge-gate');
const mgTimeout = runEffectSync(mgWf.body({ project: '/tmp', prUrl: 'https://github.com/o/r/pull/1', bar: 'personal' }));
if (mgTimeout.merged !== false) {
  throw new Error('merge-gate merged on pullRequests.wait Option.none() timeout!');
}

// Execute merge-gate with failing standing -> must NOT merge
T3.pullRequests.wait = () => mkYieldable(() => Option.some({ state: 'open', checks: 'failing' }));
const mgFail = runEffectSync(mgWf.body({ project: '/tmp', prUrl: 'https://github.com/o/r/pull/1', bar: 'personal' }));
if (mgFail.merged !== false) {
  throw new Error('merge-gate merged when pullRequests.wait reported checks=failing!');
}

// Verify checksAreClean fails closed on StatusContext FAILURE/PENDING and CheckRun empty conclusion
if (mergeGateMod.checksAreClean([{ state: 'FAILURE' }]).ok !== false) {
  throw new Error('checksAreClean failed open on StatusContext FAILURE!');
}
if (mergeGateMod.checksAreClean([{ state: 'PENDING' }]).ok !== false) {
  throw new Error('checksAreClean failed open on StatusContext PENDING!');
}
if (mergeGateMod.checksAreClean([{ status: 'COMPLETED', conclusion: '' }]).ok !== false) {
  throw new Error('checksAreClean failed open on empty CheckRun conclusion!');
}
if (mergeGateMod.checksAreClean([{ state: 'SUCCESS' }, { status: 'COMPLETED', conclusion: 'SUCCESS' }]).ok !== true) {
  throw new Error('checksAreClean rejected clean checks!');
}

console.log(JSON.stringify({ ok: true, workflows: registered.map((w) => w.name) }));
"""


class T3WorkflowsTests(unittest.TestCase):
    def test_workflows_satisfy_t3_runtime_contract_and_js_schedule_parser(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for name in EXPECTED_FILES:
            self.assertTrue((WF_DIR / name).is_file(), f"missing workflow file: {name}")
        with tempfile.TemporaryDirectory() as td:
            env = {**dict(subprocess.os.environ), "XDG_STATE_HOME": td}
            r = subprocess.run(
                [node, "-e", NODE_CONTRACT_HARNESS, str(WF_DIR), str(APPROVALS)],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            self.assertEqual(r.returncode, 0, f"contract harness failed:\nSTDOUT: {r.stdout}\nSTDERR: {r.stderr}")
            data = json.loads(r.stdout.strip().splitlines()[-1])
            for name in (*EXPECTED_SCHEDULED, "merge-gate", "workstream-catchup", "change"):
                self.assertIn(name, data["workflows"])
            self.assertIn("vouch", data["workflows"])

    def test_work_profile_excludes_workflows_and_schedule_approvals(self):
        if not shutil.which("chezmoi"):
            self.skipTest("chezmoi not installed")
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")

            work = subprocess.run(
                [
                    "chezmoi", "--source", str(REPO), "--config", str(cfg),
                    "--override-data", json.dumps({"profile": "axon-work-computer"}),
                    "managed",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            leaked = [
                p for p in work
                if ".t3/workflows" in p or "schedule-approvals.yaml" in p
            ]
            self.assertEqual(leaked, [], f"leaked to work profile: {leaked}")

            personal = subprocess.run(
                [
                    "chezmoi", "--source", str(REPO), "--config", str(cfg),
                    "--override-data", json.dumps({"profile": "personal"}),
                    "managed",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            for name in EXPECTED_FILES:
                self.assertIn(f".t3/workflows/{name}", personal)
            self.assertIn(".config/agent-harness/schedule-approvals.yaml", personal)


if __name__ == "__main__":
    unittest.main()

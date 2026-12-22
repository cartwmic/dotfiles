#!/usr/bin/env python3
"""workflow_clients/schedule-approval.ts: every row of tests/support/schedule_approval_cases.json, the env kill switch read from the process env and watchdog.env,
and the workflows themselves: one with no approved row starts nothing.

The helper is loaded through ts_loader.js (the same loader the workflows' tests use), in one node process, so the rows are checked against the TypeScript the workflows import.

    python3 tests/t3-workflows/test_schedule_approval.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TS_LOADER = REPO / "tests/t3-workflows/ts_loader.js"
HELPER = REPO / "dot_local/share/agent-harness/workflow_clients/schedule-approval.ts"
CASES = REPO / "tests/support/schedule_approval_cases.json"
MODELS = REPO / "tests/seat-models/fixtures/seat-models.json"

# Loads the helper and prints one JSON line per case: the reason it gives for the row's yaml, name and host.
RUN_CASES = r"""
const { loadTs } = require(process.argv[1]);
const mod = loadTs(process.argv[2]);
const cases = JSON.parse(require('node:fs').readFileSync(process.argv[3], 'utf8')).cases;
const out = cases.map((c) => {
  const r = mod.scheduleApproval(c.yaml.join('\n') + '\n', c.name, c.host);
  return { id: c.id, ok: r.ok, reason: r.reason };
});
process.stdout.write(JSON.stringify(out));
"""

# Loads the helper and prints whether the kill switch is on, for the env it is run with.
RUN_SWITCH = r"""
const { loadTs } = require(process.argv[1]);
const mod = loadTs(process.argv[2]);
process.stdout.write(JSON.stringify({ off: mod.isEnvSwitchOff('STEWARD_COORDINATOR_CLEAR') }));
"""


def node() -> str:
    found = shutil.which("node")
    if not found:
        raise unittest.SkipTest("node not installed")
    return found


def run_js(src: str, args: list[str], env: dict[str, str]) -> str:
    full_env = {k: v for k, v in os.environ.items() if k not in ("XDG_CONFIG_HOME", "STEWARD_HOSTNAME", "STEWARD_COORDINATOR_CLEAR")}
    full_env.update(env)
    out = subprocess.run([node(), "-e", src, str(TS_LOADER), str(HELPER), *args], capture_output=True, text=True, env=full_env, timeout=60)
    if out.returncode != 0:
        raise AssertionError(f"node failed: {out.stderr}")
    return out.stdout


class ScheduleApprovalCases(unittest.TestCase):
    def test_every_shared_case_gives_its_reason(self):
        table = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
        self.assertGreaterEqual(len(table), 30, "the shared table has 30 or more rows")
        with tempfile.TemporaryDirectory() as td:
            got = json.loads(run_js(RUN_CASES, [str(CASES)], {"XDG_CONFIG_HOME": td}))
        mismatches = [(g, c["id"]) for g, c in zip(got, table) if (g["ok"], g["reason"]) != (c["ok"], c["reason"])]
        self.assertEqual(mismatches, [], "helper answers that differ from the shared table")
        self.assertEqual([g["id"] for g in got], [c["id"] for c in table])


# Runs every workflow that has a schedule, first with no approved row for any, then with a row for each, and prints which ones started something: an agent,
# a card, a command or a request. It loads only the files that name a trigger, with the smallest stand-in for T3 that reaches those points, so a change to
# another workflow, or to the stand-in the other tests share (harness_lib.py), cannot fail it.
RUN_SCHEDULED = r"""
import cp from 'node:child_process';
import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
const [dir, approvals] = process.argv.slice(1);
let started = [];
const starts = (what) => () => { started.push(what); throw new Error('started ' + what); };
for (const name of ['spawn', 'spawnSync', 'exec', 'execSync', 'execFile', 'execFileSync', 'fork']) cp[name] = starts(name);
syncBuiltinESMExports();
globalThis.fetch = starts('fetch');
const others = (known) => new Proxy(known, { get: (o, k) => (k in o ? o[k] : (x) => x) });
const gen = (g) => ({ *[Symbol.iterator]() { return yield* g(); } });
const promise = (f) => gen(function* () { return yield (typeof f === 'function' ? f : f.try)(); });
const registered = [];
globalThis.Effect = others({ gen, fn: (g) => (...a) => gen(() => g(...a)), promise, tryPromise: promise });
globalThis.Schema = others({});
globalThis.Option = others({});
globalThis.T3 = others({
  workflow: (name, opts, body) => registered.push({ name, opts, body }),
  step: (_name, _opts, effect) => effect,
  agent: Object.assign(starts('agent'), { try: starts('agent') }),
  ask: starts('ask'),
});
for (const f of fs.readdirSync(dir)) if (f.endsWith('.ts') && /\btriggers\s*:/.test(fs.readFileSync(path.join(dir, f), 'utf8'))) await import(pathToFileURL(path.join(dir, f)));
const scheduled = registered.filter((w) => w.opts.triggers?.length);
async function run(names) {
  fs.writeFileSync(approvals, 'version: 1\nschedules:\n' + names.map((n) => `  ${n}:\n    kind: t3-workflow\n    enabled: true\n    approved_by: someone\n    approved_at: "2026-01-02"\n`).join(''));
  const out = {};
  for (const w of scheduled) {
    started = [];
    try {
      const it = w.body({}, { id: 'run-1' })[Symbol.iterator]();
      for (let next = it.next(); !next.done;) next = it.next(await next.value);
    } catch (e) { if (!started.length) throw e; }
    if (started.length) out[w.name] = started;
  }
  return out;
}
console.log(JSON.stringify({ scheduled: scheduled.map((w) => w.name), without: await run([]), with: await run(scheduled.map((w) => w.name)) }));
process.exit(0);
"""


class NoApprovedRow(unittest.TestCase):
    def test_no_scheduled_workflow_starts_anything_without_its_row(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            shutil.copytree(REPO / "dot_t3/workflows", home / ".t3/workflows")  # where they are installed, so their imports resolve
            shutil.copytree(REPO / "dot_local/share/agent-harness", home / ".local/share/agent-harness", symlinks=True)
            config = home / "config/agent-harness"
            config.mkdir(parents=True)
            env = {"PATH": os.environ["PATH"], "HOME": td, "XDG_CONFIG_HOME": str(config.parent), "XDG_STATE_HOME": str(home / "state"),
                   "SEAT_MODELS_PATH": str(MODELS), "STEWARD_LINK_RENEW_BIN": str(MODELS), "AGENT_COORDINATOR_THREAD_ID": "a-thread",
                   "COORDINATOR_CLEAR_RETRY_MS": "0", "COORDINATOR_CLEAR_VERIFY_POLL_MS": "0"}
            done = subprocess.run([node(), "--no-warnings", "--input-type=module", "-e", RUN_SCHEDULED, str(home / ".t3/workflows"), str(config / "schedule-approvals.yaml")],
                                  capture_output=True, text=True, env=env, cwd=td, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        got = json.loads(done.stdout.splitlines()[-1])
        self.assertEqual(got["without"], {}, "these ran with no approved row")
        self.assertTrue(got["with"], "nothing started with its row approved either, so this test shows nothing")


class KillSwitch(unittest.TestCase):
    def switch_off(self, env: dict[str, str], watchdog_env: str | None) -> bool:
        with tempfile.TemporaryDirectory() as td:
            if watchdog_env is not None:
                Path(td, "agent-harness").mkdir()
                Path(td, "agent-harness", "watchdog.env").write_text(watchdog_env, encoding="utf-8")
            base = {"XDG_CONFIG_HOME": td}
            base.update(env)
            return json.loads(run_js(RUN_SWITCH, [], base))["off"]

    def test_off_only_when_exactly_zero(self):
        self.assertFalse(self.switch_off({}, None), "unset is on")
        self.assertTrue(self.switch_off({"STEWARD_COORDINATOR_CLEAR": "0"}, None), "process env 0 is off")
        self.assertFalse(self.switch_off({"STEWARD_COORDINATOR_CLEAR": "1"}, None), "process env 1 is on")

    def test_watchdog_env_file_switches_it_off(self):
        self.assertTrue(self.switch_off({}, "STEWARD_COORDINATOR_CLEAR=0\n"))
        self.assertTrue(self.switch_off({}, "export STEWARD_COORDINATOR_CLEAR=0  # the way back\n"))
        self.assertFalse(self.switch_off({}, "STEWARD_COORDINATOR_CLEAR=00\n"))


if __name__ == "__main__":
    unittest.main()

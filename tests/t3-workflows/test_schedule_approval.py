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

from harness_lib import run_harness

REPO = Path(__file__).resolve().parents[2]
TS_LOADER = REPO / "tests/t3-workflows/ts_loader.js"
HELPER = REPO / "dot_local/share/agent-harness/workflow_clients/schedule-approval.ts"
CASES = REPO / "tests/support/schedule_approval_cases.json"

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


# Every workflow with a schedule, run with no row for any of them. What a run starts: an agent, a message, a card, the triage model, the link renewal.
NO_ROW = r"""
runScenario(async () => {
  const renewed = path.join(tmpRoot, 'renewed');
  process.env.STEWARD_LINK_RENEW_BIN = fakeBin('link-renew', `echo x >> '${renewed}'\necho '{}'`);
  fs.writeFileSync(t3ListFile, 'f0e1d2c3b4a5  failed  change  change x\n');   // a failed run, so the watchdog has something to report
  const file = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
  const rows = (names) => fs.writeFileSync(file, 'version: 1\nschedules:\n' + names.map((n) => `  ${n}:\n    kind: t3-workflow\n    enabled: true\n    approved_by: someone\n    approved_at: "2026-01-02"\n`).join(''));
  const size = (f) => (fs.existsSync(f) ? fs.statSync(f).size : 0);
  const started = async (name) => {
    const before = [sends().length, asks.length, size(triageCalls), size(renewed)];
    const run = await runAsync(name, {});
    const after = [sends().length, asks.length, size(triageCalls), size(renewed)];
    return run.calls.length > 0 || JSON.stringify(before) !== JSON.stringify(after);
  };
  const scheduled = registered.filter((w) => (w.opts.triggers || []).length).map((w) => w.name);
  rows([]);
  for (const name of scheduled) if (await started(name)) fail(`${name} has no approved row and ran`);
  rows(scheduled);
  const stewards = scheduled.filter((n) => n.startsWith('steward-'));
  let one = false;
  for (const name of stewards) one = one || (await started(name));
  if (!one) fail(`no steward started with its row approved, so this test shows nothing: ${stewards}`);
  console.log(JSON.stringify({ scheduled }));
});
"""


class NoApprovedRow(unittest.TestCase):
    def test_no_scheduled_workflow_starts_anything_without_its_row(self):
        self.assertTrue(run_harness("no-approved-row", NO_ROW)["scheduled"])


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

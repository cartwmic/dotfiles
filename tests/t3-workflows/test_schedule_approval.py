#!/usr/bin/env python3
"""workflow_clients/schedule-approval.ts: every row of tests/support/schedule_approval_cases.json, and the env kill switch read from the process env and watchdog.env.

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

    def test_heading_comment_stays_recognised_by_entry_names_and_watchdog_periods(self):
        yaml_text = "\n".join([
            "version: 1",
            "schedules:",
            "  unapproved:",
            "    kind: t3-workflow",
            "    schedule: \"daily 07:00\"",
            "    enabled: true",
            "    hosts: [omarchy]",
            "  approved: # trailing comment",
            "    kind: t3-workflow",
            "    schedule: \"every 30 minutes\"",
            "    enabled: true",
            "    hosts: [omarchy]",
            "    approved_by: michael",
            "    approved_at: \"2026-12-02\"",
        ]) + "\n"
        watchdog = REPO / "dot_local/share/agent-harness/workflow_clients/watchdog-scan.ts"
        script = r"""
const { loadTs } = require(process.argv[1]);
const sa = loadTs(process.argv[2]);
const wd = loadTs(process.argv[3]);
const raw = process.argv[4];
process.stdout.write(JSON.stringify({
  names: sa.scheduleEntryNames(raw),
  unapproved: sa.scheduleApproval(raw, 'unapproved', 'omarchy'),
  approved: sa.scheduleApproval(raw, 'approved', 'omarchy'),
  periods: Object.fromEntries(wd.wakePeriods(raw)),
}));
"""
        with tempfile.TemporaryDirectory() as td:
            got = json.loads(run_js(script, [str(watchdog), yaml_text], {"XDG_CONFIG_HOME": td}))
        self.assertEqual(got["names"], ["unapproved", "approved"])
        self.assertEqual(got["unapproved"], {"ok": False, "reason": "approval-incomplete"})
        self.assertEqual(got["approved"], {"ok": True, "reason": "ok"})
        self.assertEqual(got["periods"]["approved"]["everyMs"], 30 * 60_000)
        self.assertEqual(got["periods"]["unapproved"]["dailyAt"], "07:00")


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

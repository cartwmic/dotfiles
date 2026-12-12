#!/usr/bin/env python3
"""Gate tracking (gate mover run B, step B1): trackGates in dot_local/share/agent-harness/workflow_clients/stalled-items.ts.

Each scenario is a short run of scans on a fake clock. `open-items --json` and `t3 thread show` are stand-ins, and the items file is real, in a
temp folder. The module is loaded through tests/t3-workflows/ts_loader.js by a Node driver that is written to a temp folder, not the repo.
Nothing is sent to a thread, and no live gate is touched.

    python3 tests/t3-workflows/test_gate_tracking.py -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOADER = REPO / "tests/t3-workflows/ts_loader.js"
STALLED_ITEMS = REPO / "dot_local/share/agent-harness/workflow_clients/stalled-items.ts"

DRIVER = r"""
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { loadTs } = require(process.env.TS_LOADER);
const lib = loadTs(process.env.STALLED_ITEMS_TS);
const scenarios = JSON.parse(fs.readFileSync(process.env.SCENARIOS, 'utf8'));
const out = {};

(async () => {
  for (const [name, s] of Object.entries(scenarios)) {
    const dir = fs.mkdtempSync(path.join(process.env.WORK, name + '-'));
    const itemsPath = path.join(dir, 'open-items.json');
    fs.writeFileSync(itemsPath, JSON.stringify({ version: 1, updatedAt: 'start', items: s.items || {} }));
    const rows = [];
    const calls = [];
    let list = null;
    let thread = null;
    let show = null;
    const runCmd = async (bin, args, opts) => {
      calls.push({ bin: path.basename(bin), args, timeout: opts && opts.timeout });
      if (path.basename(bin) === 'open-items') return list;
      if (args[0] === 'thread') return thread || { code: 0, stdout: JSON.stringify({ thread: { title: 'Lead' } }), stderr: '', timedOut: false };
      // `t3 workflow show <runId> --json`: the run's resolve-thread step names the owner (default thread-1, as the gate's question thread is in the stubs).
      if (args[0] === 'workflow') return show || { code: 0, stdout: JSON.stringify({ steps: [{ name: 'resolve-thread', status: 'completed', result: { threadId: 'thread-1' } }] }), stderr: '', timedOut: false };
      return { code: 0, stdout: '', stderr: '', timedOut: false };
    };
    if (s.lockHeld) fs.writeFileSync(path.join(dir, 'open-items.lock'), JSON.stringify({ utc: new Date(s.lockHeld).toISOString() }));
    const scans = [];
    for (const scan of s.scans || []) {
      list = scan.list;
      thread = scan.thread || null;
      show = scan.show || null;
      rows.length = 0;
      calls.length = 0;
      const result = await lib.trackGates(scan.now, {
        runCmd, t3Bin: 't3', openItemsBin: 'open-items', appendWorkflowRow: (r) => rows.push(r),
        openItemsPath: itemsPath, coordinatorThreadId: 'coord-1',
      });
      const items = JSON.parse(fs.readFileSync(itemsPath, 'utf8')).items;
      scans.push({ result, items, rows: rows.slice(), calls: calls.slice() });
    }
    let tick = null;
    if (s.tick) {
      const pausedFile = path.join(dir, 'paused.json');
      fs.writeFileSync(pausedFile, '[]');
      list = { code: 0, stdout: '[]', stderr: '', timedOut: false };
      const res = await lib.processOpenItems(s.tickNow, {
        runCmd, sendToThread: async () => ({ ok: true, detail: '' }), readThreadId: () => ({ threadId: 'coord-1', source: 'test' }),
        appendWorkflowRow: () => {}, logPath: path.join(dir, 'log.jsonl'), openItemsPath: itemsPath, t3Bin: 't3',
        t3PausedListFile: pausedFile, t3QuestionsFile: '', pendingAsks: () => new Map(), openDisabled: false,
      });
      tick = { ok: res.ok, items: JSON.parse(fs.readFileSync(itemsPath, 'utf8')).items };
    }
    out[name] = { scans, tick };
  }
  process.stdout.write(JSON.stringify(out));
})().catch((err) => { process.stderr.write(String(err && err.stack || err)); process.exit(1); });
"""

T0 = 1_800_000_000_000  # a fixed clock; ms
HOUR = 3_600_000


def gate(run_id, name, mover="owner", thread="thread-1", folded=None, complete=False):
    return {"kind": "gate", "key": "%s:%s" % (run_id, name), "runId": run_id, "name": name, "mover": mover,
            "thread": thread, "item": "%s:%s" % (run_id, name), "folded_cards": folded or [], "complete": complete}


# Mirrors isWorkflowFailureOutcome (dot_t3/workflows/stewards.ts:1211): a row whose outcome this matches counts as a watchdog failure.
def trips_watchdog(outcome):
    return outcome.endswith("-failed") or outcome.startswith("publish-failed") or outcome.startswith("refused-") or outcome == "threads-file-corrupt"


def ok(stdout):
    return {"code": 0, "stdout": json.dumps(stdout), "stderr": "", "timedOut": False}


def paused_item(key):
    return {"kind": "paused-run", "key": key, "runId": "run-p", "workflow": "wf", "detail": "d", "firstSeen": "2026-12-10T00:00:00.000Z",
            "lastStep": "seen", "lastStepAt": "2026-12-10T00:00:00.000Z", "toldPauseCount": 1, "owner": "thread-9", "carded": False}


SCENARIOS = {
    # open-items exit 2 (mover table missing) still prints the list: the gate is tracked with mover unknown, one gates-table-missing row, no gates-untracked.
    "table_missing": {"scans": [{"now": T0, "list": {"code": 2, "stdout": json.dumps([gate("r1", "ask", mover="unknown")]), "stderr": "Gate table missing: x", "timedOut": False}}]},
    # any other exit: nothing is written and the row is gates-untracked (its action and outcome are the same, and neither ends in -failed).
    "exit_other": {"scans": [{"now": T0, "list": {"code": 1, "stdout": "", "stderr": "boom", "timedOut": False}}]},
    "bad_json": {"scans": [{"now": T0, "list": {"code": 0, "stdout": "not json", "stderr": "", "timedOut": False}}]},
    "timed_out": {"scans": [{"now": T0, "list": {"code": None, "stdout": "", "stderr": "", "timedOut": True}}]},
    # a gate keeps its firstSeen across scans; when it leaves the list it is deleted with open-cleared and its age; a paused-run item is never touched.
    "keeps_first_seen_then_clears": {
        "items": {"run-p:seen": paused_item("run-p:seen")},
        "scans": [
            {"now": T0, "list": ok([gate("r1", "ask")])},
            {"now": T0 + HOUR, "list": ok([gate("r1", "ask")])},
            {"now": T0 + 2 * HOUR, "list": ok([])},
        ],
    },
    # a new gate whose thread lookup fails keeps the raw thread id and logs owner-lookup-error (not -failed).
    "owner_lookup_error": {"scans": [{"now": T0, "list": ok([gate("r1", "ask", thread="thread-7")]),
                                      "show": ok({"steps": [{"name": "resolve-thread", "status": "completed", "result": {"threadId": "thread-7"}}]}),
                                      "thread": {"code": 1, "stdout": "", "stderr": "boom", "timedOut": False}}]},
    # the owner comes from the run's resolve-thread step (t3 workflow show), not from the question's thread: here they differ, and the run's wins.
    "owner_from_run_resolve": {"scans": [{"now": T0, "list": ok([gate("r1", "ask", thread="thread-7")]),
                                          "show": ok({"steps": [{"name": "resolve-thread", "status": "completed", "result": {"threadId": "thread-9"}}]})}]},
    # a failed t3 workflow show: the question's thread is kept as the raw id, and owner-lookup-error says why.
    "show_fails": {"scans": [{"now": T0, "list": ok([gate("r1", "ask", thread="thread-7")]),
                              "show": {"code": 1, "stdout": "", "stderr": "boom", "timedOut": False}}]},
    # a lock held by another scan: nothing is tracked and the row says why.
    "lock_held": {"lockHeld": T0, "scans": [{"now": T0, "list": ok([gate("r1", "ask")])}]},
    # a tick after tracking: processOpenItems keeps the gate item as it is, with the same firstSeen.
    "tick_keeps_gate": {"scans": [{"now": T0, "list": ok([gate("r1", "ask")])}], "tick": True, "tickNow": T0 + HOUR},
    # a gate listed complete (a card can be opened on it): the first scan sets carded and logs open-carded; the second scan logs nothing more.
    "carded_on_complete": {"scans": [
        {"now": T0, "list": ok([gate("r1", "ask", complete=True)])},
        {"now": T0 + HOUR, "list": ok([gate("r1", "ask", complete=True)])},
    ]},
}


def run_driver():
    work = tempfile.mkdtemp(prefix="gate-tracking-")
    try:
        driver = Path(work) / "driver.js"
        driver.write_text(DRIVER, encoding="utf8")
        scenarios = Path(work) / "scenarios.json"
        scenarios.write_text(json.dumps(SCENARIOS), encoding="utf8")
        run_dir = Path(work) / "runs"
        run_dir.mkdir()
        env = dict(os.environ, TS_LOADER=str(LOADER), STALLED_ITEMS_TS=str(STALLED_ITEMS), SCENARIOS=str(scenarios), WORK=str(run_dir))
        proc = subprocess.run(["node", str(driver)], env=env, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise AssertionError("driver failed: %s" % proc.stderr)
        return json.loads(proc.stdout)
    finally:
        shutil.rmtree(work, ignore_errors=True)


class GateTracking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = run_driver()

    def actions(self, scan):
        return [r["action"] for r in scan["rows"]]

    def test_table_missing_tracks_the_gate_as_unknown_and_logs_once(self):
        scan = self.out["table_missing"]["scans"][0]
        self.assertTrue(scan["result"]["ran"])
        self.assertTrue(scan["result"]["ok"])
        self.assertEqual(scan["items"]["r1:ask"]["mover"], "unknown")
        self.assertEqual(self.actions(scan).count("gates-table-missing"), 1)
        self.assertNotIn("gates-untracked", self.actions(scan))

    def test_any_other_exit_writes_nothing_and_logs_gates_untracked(self):
        scan = self.out["exit_other"]["scans"][0]
        self.assertFalse(scan["result"]["ok"])
        self.assertEqual(scan["items"], {})
        self.assertEqual(self.actions(scan), ["gates-untracked"])
        self.assertFalse(self.actions(scan)[0].endswith("-failed"))

    def test_bad_json_and_a_timeout_are_gates_untracked(self):
        for name in ("bad_json", "timed_out"):
            scan = self.out[name]["scans"][0]
            self.assertFalse(scan["result"]["ok"], name)
            self.assertEqual(self.actions(scan), ["gates-untracked"], name)

    def test_the_list_call_has_a_60_second_timeout(self):
        calls = self.out["timed_out"]["scans"][0]["calls"]
        self.assertEqual(calls[0]["timeout"], 60000)

    def test_first_seen_is_kept_across_scans_and_a_gone_gate_is_cleared_with_its_age(self):
        scans = self.out["keeps_first_seen_then_clears"]["scans"]
        first = scans[0]["items"]["r1:ask"]["firstSeen"]
        self.assertEqual(scans[1]["items"]["r1:ask"]["firstSeen"], first)
        self.assertNotIn("r1:ask", scans[2]["items"])
        cleared = [r for r in scans[2]["rows"] if r["action"] == "open-cleared"]
        self.assertEqual(len(cleared), 1)
        self.assertEqual(cleared[0]["ageMs"], 2 * HOUR)
        self.assertEqual(cleared[0]["kind"], "gate")
        # the paused-run item is not touched by tracking
        self.assertIn("run-p:seen", scans[2]["items"])

    def test_a_failed_owner_lookup_keeps_the_raw_thread_and_logs_owner_lookup_error(self):
        scan = self.out["owner_lookup_error"]["scans"][0]
        self.assertEqual(scan["items"]["r1:ask"]["ownerThread"], "thread-7")
        self.assertIn("owner-lookup-error", self.actions(scan))

    def test_the_owner_comes_from_the_run_resolve_thread_step_not_the_question_thread(self):
        scan = self.out["owner_from_run_resolve"]["scans"][0]
        self.assertEqual((scan["items"]["r1:ask"]["ownerThread"], scan["items"]["r1:ask"]["resolveThreadId"]), ("thread-9", "thread-9"))
        self.assertNotIn("owner-lookup-error", self.actions(scan))

    def test_a_failed_run_show_keeps_the_question_thread_and_logs_owner_lookup_error(self):
        scan = self.out["show_fails"]["scans"][0]
        self.assertEqual(scan["items"]["r1:ask"]["ownerThread"], "thread-7")
        self.assertIn("owner-lookup-error", self.actions(scan))

    def test_a_held_lock_tracks_nothing(self):
        scan = self.out["lock_held"]["scans"][0]
        self.assertFalse(scan["result"]["ok"])
        self.assertEqual(scan["items"], {})
        self.assertEqual(self.actions(scan), ["gates-untracked"])

    def test_a_complete_gate_is_carded_once_and_open_carded_is_logged_once(self):
        scans = self.out["carded_on_complete"]["scans"]
        self.assertTrue(scans[0]["items"]["r1:ask"]["carded"])
        self.assertEqual(self.actions(scans[0]).count("open-carded"), 1)
        self.assertEqual(self.actions(scans[1]).count("open-carded"), 0)
        self.assertTrue(scans[1]["items"]["r1:ask"]["carded"])
        carded_row = [r for r in scans[0]["rows"] if r["action"] == "open-carded"][0]
        self.assertEqual((carded_row["kind"], carded_row["source"], carded_row["key"]), ("gate", "open-items", "r1:ask"))

    def test_every_tracking_row_has_an_id_a_duration_and_an_outcome_equal_to_its_action(self):
        rows = [r for name in self.out for scan in self.out[name]["scans"] for r in scan["rows"]]
        self.assertTrue(rows)
        for r in rows:
            self.assertEqual(len(r["id"]), 32, r)
            self.assertIsInstance(r["duration_ms"], int)
            self.assertEqual(r["outcome"], r["action"])

    def test_no_tracking_row_trips_the_watchdog_failure_test(self):
        rows = [r for name in self.out for scan in self.out[name]["scans"] for r in scan["rows"]]
        actions = [r["action"] for r in rows]
        self.assertIn("owner-lookup-error", actions)
        self.assertIn("gates-untracked", actions)
        self.assertIn("gates-table-missing", actions)
        self.assertEqual([r["outcome"] for r in rows if trips_watchdog(r["outcome"])], [])

    def test_a_processopenitems_tick_after_tracking_keeps_the_gate_item_with_the_same_first_seen(self):
        scan = self.out["tick_keeps_gate"]["scans"][0]
        tick = self.out["tick_keeps_gate"]["tick"]
        self.assertIn("r1:ask", tick["items"])
        self.assertEqual(tick["items"]["r1:ask"]["firstSeen"], scan["items"]["r1:ask"]["firstSeen"])
        self.assertEqual(tick["items"]["r1:ask"]["kind"], "gate")


SWITCH_DRIVER = r"""
'use strict';
const { loadTs } = require(process.env.TS_LOADER);
const lib = loadTs(process.env.STALLED_ITEMS_TS);
// [process env value, watchdog.env value] -> gateSendsOn
const cases = [[undefined, undefined], ['', ''], ['0', undefined], [undefined, '0'], [' 0 ', undefined], ['1', undefined], [undefined, '1'], ['0', '1']];
process.stdout.write(JSON.stringify(cases.map(([a, b]) => lib.gateSendsOn(a, b))));
"""


class GateSendsSwitch(unittest.TestCase):
    """STEWARD_WATCHDOG_GATES (gateSendsOn in stalled-items.ts): on when unset or empty, off only when the process env or watchdog.env says
    exactly 0, the same rule as STEWARD_WATCHDOG_OPEN. stewards.ts passes it to processOpenItems as gatesOn; B3 sends read it."""

    def test_unset_or_empty_is_on_and_only_an_exact_0_is_off_in_either_place(self):
        work = tempfile.mkdtemp(prefix="gates-switch-")
        try:
            driver = Path(work) / "driver.js"
            driver.write_text(SWITCH_DRIVER)
            env = dict(os.environ, TS_LOADER=str(LOADER), STALLED_ITEMS_TS=str(STALLED_ITEMS))
            proc = subprocess.run(["node", str(driver)], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # unset, unset | empty, empty | env 0 | file 0 | env " 0 " | env 1 | file 1 | env 0 with file 1
            self.assertEqual(json.loads(proc.stdout), [True, True, False, False, False, True, True, False])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

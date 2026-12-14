#!/usr/bin/env python3
"""Tests for scripts/strip-agent-check-row.py: it removes exactly one synthetic row from agent-check.jsonl and records the removal elsewhere."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402  (the script in this process after one real start)
SCRIPT = REPO / "scripts/strip-agent-check-row.py"


def load():
    spec = importlib.util.spec_from_file_location("strip_agent_check_row", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def row(action_id, **extra):
    return json.dumps({"action_id": action_id, "utc": "2026-12-03T05:15:08+00:00", "action": "triage", **extra}, separators=(",", ":")) + "\n"


class StripRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.log = self.state / "agent-check.jsonl"
        self.rows = [row("aaa"), row("f19fbb6e6112", note="x"), '{"not":"an action row"}\n', row("bbb", n=1)]
        self.log.write_text("".join(self.rows))
        self.env = {**os.environ, "AGENT_OPS_STATE_DIR": str(self.state)}
        self.env.pop("AGENT_OPS_LOG", None)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return inproc.run(SCRIPT, *args, env=self.env, timeout=30)   # the first run in the process is a real `python3 -I` start, later ones are calls here

    def adapter_rows(self):
        p = self.state / "agent-check-adapter.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def test_removes_exactly_one_row_and_keeps_the_others_byte_for_byte(self):
        r = self.run_cli("--id", "f19fbb6e6112")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.log.read_text(), self.rows[0] + self.rows[2] + self.rows[3])
        self.assertEqual(len(self.log.read_text().splitlines()), len(self.rows) - 1)
        backups = list(self.state.glob("agent-check.jsonl.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "".join(self.rows))

    def test_the_default_log_follows_agent_ops_log_when_set(self):
        other = self.root / "other.jsonl"
        other.write_text("".join(self.rows))
        r = inproc.run(SCRIPT, "--id", "aaa", env={**self.env, "AGENT_OPS_LOG": str(other)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('"aaa"', other.read_text())
        self.assertEqual(self.log.read_text(), "".join(self.rows), "the state-dir log was not the target")

    def test_the_record_goes_to_the_adapter_log_and_never_to_the_action_log(self):
        self.run_cli("--id", "f19fbb6e6112", "--reason", "synthetic test row from the triage test")
        (rec,) = self.adapter_rows()
        self.assertEqual(rec["adapter"], "strip-agent-check-row")
        self.assertEqual((rec["action"], rec["outcome"], rec["removed_action_id"]), ("log-strip", "stripped", "f19fbb6e6112"))
        self.assertEqual((rec["rows_before"], rec["rows_after"]), (4, 3))
        self.assertIn("synthetic", rec["reason"])
        self.assertTrue(rec["ts"])
        self.assertNotIn("log-strip", self.log.read_text(), "the action log gained a line: the live wc -l proof would not be exactly -1")

    def test_refuses_on_zero_and_on_two_matches_and_changes_nothing_but_the_record(self):
        before = self.log.read_text()
        r0 = self.run_cli("--id", "nope")
        self.assertEqual(r0.returncode, 1)
        self.assertIn("0 rows", r0.stderr)
        self.log.write_text(before + row("f19fbb6e6112"))
        dup = self.log.read_text()
        r2 = self.run_cli("--id", "f19fbb6e6112")
        self.assertEqual(r2.returncode, 1)
        self.assertIn("2 rows", r2.stderr)
        self.assertEqual(self.log.read_text(), dup)
        self.assertEqual(list(self.state.glob("agent-check.jsonl.bak-*")), [], "a refusal makes no backup")
        self.assertEqual([x["outcome"] for x in self.adapter_rows()], ["refused", "refused"])

    def test_dry_run_changes_nothing_and_writes_no_record(self):
        r = self.run_cli("--id", "f19fbb6e6112", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing written", r.stdout)
        self.assertEqual(self.log.read_text(), "".join(self.rows))
        self.assertEqual(list(self.state.glob("agent-check.jsonl.bak-*")), [])
        self.assertEqual(self.adapter_rows(), [])
        refused = self.run_cli("--id", "nope", "--dry-run")
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(self.adapter_rows(), [])

    def test_a_missing_log_is_a_usage_error(self):
        r = self.run_cli("--id", "x", "--log", str(self.root / "absent.jsonl"))
        self.assertEqual(r.returncode, 2)

    def test_a_row_appended_between_the_read_and_the_rename_survives(self):
        mod = load()
        late = row("late", n=9)

        def append():
            with self.log.open("a") as fh:
                fh.write(late)

        out = mod.strip(self.log, "f19fbb6e6112", after_read=append)
        self.assertEqual(self.log.read_text(), self.rows[0] + self.rows[2] + self.rows[3] + late)
        self.assertEqual((out["rows_before"], out["rows_after"]), (4, 4))

    def test_a_log_that_shrinks_meanwhile_is_left_alone(self):
        mod = load()
        with self.assertRaises(mod.Refused):
            mod.strip(self.log, "f19fbb6e6112", after_read=lambda: self.log.write_text(""))
        self.assertEqual(self.log.read_text(), "")
        self.assertEqual(list(self.state.glob(".agent-check.jsonl.*.tmp")), [], "temp file left behind")

    def test_the_mode_of_the_log_is_kept(self):
        self.log.chmod(0o600)
        self.run_cli("--id", "f19fbb6e6112")
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

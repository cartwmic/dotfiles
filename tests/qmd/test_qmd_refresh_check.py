"""qmd_refresh_check.py: the approval gate (`enabled`, the unit's ExecCondition) and the collection-count check (`collections`).

Run as a real process against scratch approval files and a fake qmd.
"""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_qmd import REPO
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402

CHECK = REPO / "dot_local/user_scripts/executable_qmd_refresh_check.py"
SHIPPED = REPO / "dot_config/private_agent-harness/schedule-approvals.yaml"
QMD_LIST = "Collections (%d):\n\n%s"


def block(name, files):
    return "%s (qmd://%s/)\n  Pattern:  */*.md\n  Files:    %d\n  Updated:  0s ago\n\n" % (name, name, files)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs = self.root / "logs"

    def run_check(self, *args, **env):
        e = dict(os.environ, HOME=str(self.root), QMD_REFRESH_LOG_DIR=str(self.logs), **env)
        if "STEWARD_HOSTNAME" not in env:
            e.pop("STEWARD_HOSTNAME", None)
        if os.environ.get("CI_OLD_SUITE") == "1":
            return subprocess.run([sys.executable, "-I", str(CHECK), *args], capture_output=True, text=True, timeout=60, env=e)
        return inproc.run(CHECK, *args, env=e, timeout=60)

    def lines(self, name):
        f = self.logs / name
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []


class EnabledTest(Base):
    def approvals(self, enabled="true", hosts="[omarchy]"):
        p = self.root / "approvals.yaml"
        p.write_text("version: 1\nschedules:\n  other:\n    enabled: false\n    hosts: [elsewhere]\n"
                     "  qmd-refresh:\n    kind: systemd-user-timer\n    enabled: %s\n    hosts: %s\n    approved_by: michael\n    approved_at: \"2026-12-03\"\n" % (enabled, hosts))
        return str(p)

    def check(self, path, host="omarchy"):
        return self.run_check("enabled", SCHEDULE_APPROVALS_FILE=path, STEWARD_HOSTNAME=host)

    def outcome(self):
        rows = self.lines("qmd-refresh-check.jsonl")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["action"], "approval-gate")
        return rows[0]["outcome"]

    def test_enabled_and_listed_host_runs(self):
        self.assertEqual(self.check(self.approvals()).returncode, 0)
        self.assertEqual(self.outcome(), "enabled")

    def test_disabled_skips(self):
        self.assertEqual(self.check(self.approvals(enabled="false")).returncode, 1)
        self.assertEqual(self.outcome(), "disabled")

    def test_a_host_not_in_the_list_skips(self):
        r = self.check(self.approvals(), host="laptop")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.outcome(), "host-not-listed")

    def test_each_listed_host_runs_and_an_unlisted_one_does_not(self):
        path = self.approvals(hosts="[agent-host, omarchy]")
        self.assertEqual(self.check(path, host="agent-host").returncode, 0)
        self.assertEqual(self.check(path, host="omarchy").returncode, 0)
        self.assertEqual(self.check(path, host="nope").returncode, 1)

    def test_no_hosts_key_never_runs(self):
        p = self.root / "a.yaml"
        p.write_text("schedules:\n  qmd-refresh:\n    enabled: true\n")
        self.assertEqual(self.check(str(p)).returncode, 1)
        self.assertEqual(self.outcome(), "host-not-listed")

    def test_a_missing_row_skips(self):
        p = self.root / "a.yaml"
        p.write_text("schedules:\n  steward-alert:\n    enabled: true\n    hosts: [omarchy]\n")
        self.assertEqual(self.check(str(p)).returncode, 1)
        self.assertEqual(self.outcome(), "row-missing")

    def test_a_missing_file_skips(self):
        self.assertEqual(self.check(str(self.root / "none.yaml")).returncode, 1)
        self.assertEqual(self.outcome(), "unreadable")

    def test_another_rows_enabled_true_does_not_count(self):
        p = self.root / "a.yaml"
        p.write_text("schedules:\n  qmd-refresh:\n    enabled: false\n    hosts: [omarchy]\n  steward-x:\n    enabled: true\n    hosts: [omarchy]\n")
        self.assertEqual(self.check(str(p)).returncode, 1)
        self.assertEqual(self.outcome(), "disabled")

    def test_the_default_hostname_is_the_machines_short_name(self):
        short = socket.gethostname().split(".")[0]
        path = self.approvals(hosts="[%s]" % short)
        r = self.run_check("enabled", SCHEDULE_APPROVALS_FILE=path)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_shipped_row_is_enabled_on_omarchy_only(self):
        # turned back on as keyword-only (ask #1452, QMD Slim part A); it was paused on Michael's word from 2026-12-07
        self.assertEqual(self.check(str(SHIPPED), host="omarchy").returncode, 0)
        self.assertEqual(self.outcome(), "enabled")
        (self.logs / "qmd-refresh-check.jsonl").unlink()
        self.assertEqual(self.check(str(SHIPPED), host="somewhere-else").returncode, 1)
        self.assertEqual(self.outcome(), "host-not-listed")


def load_check():
    spec = importlib.util.spec_from_file_location("qmd_refresh_check", CHECK)
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(mod)
    return mod


CASES = json.loads((REPO / "tests/support/schedule_approval_cases.json").read_text())["cases"]
# this reader's outcome words for the reasons every reader shares (tests/support/schedule_approval_cases.json)
OUTCOME = {"ok": "enabled", "not-found": "row-missing", "disabled": "disabled", "host-mismatch": "host-not-listed", "approval-incomplete": "approval-incomplete"}


class SharedApprovalCasesTest(Base):
    def test_every_row_of_the_shared_table_gets_the_same_answer_as_the_steward_reader(self):
        mod = load_check()
        self.assertGreaterEqual(len(CASES), 30)
        for c in CASES:
            with self.subTest(case=c["id"]):
                self.assertEqual(mod.approval_outcome("\n".join(c["yaml"]) + "\n", c["name"], c["host"]), OUTCOME[c["reason"]])

    def test_an_enabled_listed_row_without_an_approver_or_date_skips_and_says_why(self):
        for extra in ("", "    approved_by: michael\n", '    approved_at: "2026-12-03"\n', "    approved_by: ~\n    approved_at: 2026-12-03\n", "    approved_by: michael\n    approved_at: yesterday\n"):
            with self.subTest(extra=extra):
                p = self.root / "a.yaml"
                p.write_text("schedules:\n  qmd-refresh:\n    enabled: true\n    hosts: [omarchy]\n" + extra)
                if self.logs.exists():
                    for f in self.logs.iterdir():
                        f.unlink()
                r = self.run_check("enabled", SCHEDULE_APPROVALS_FILE=str(p), STEWARD_HOSTNAME="omarchy")
                self.assertEqual(r.returncode, 1)
                self.assertIn("approval-incomplete", r.stdout)
                self.assertEqual([x["outcome"] for x in self.lines("qmd-refresh-check.jsonl")], ["approval-incomplete"])


class CollectionsTest(Base):
    def fake_qmd(self, out, rc=0):
        p = self.root / "qmd"
        p.write_text("#!/bin/sh\ncat <<'EOF'\n%s\nEOF\nexit %d\n" % (out, rc))
        p.chmod(0o755)
        return str(p)

    def check(self, out, rc=0, **env):
        return self.run_check("collections", QMD_BIN=self.fake_qmd(out, rc), **env)

    def one_line(self):
        rows = self.lines("collection-counts.jsonl")
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def test_twelve_non_empty_collections_pass(self):
        r = self.check(QMD_LIST % (12, "".join(block("c%d" % i, i + 1) for i in range(12))))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len([l for l in r.stdout.splitlines() if l.startswith("collection=")]), 12)
        self.assertIn("collection=c0 files=1", r.stdout)
        row = self.one_line()
        self.assertEqual((row["outcome"], row["total"], row["empty"], row["action"]), ("pass", 12, [], "collections-check"))
        self.assertEqual(row["counts"]["c11"], 12)
        self.assertIn("duration_ms", row)

    def test_one_empty_collection_fails(self):
        r = self.check(QMD_LIST % (3, block("a", 4) + block("notes", 0) + block("b", 2)))
        self.assertEqual(r.returncode, 1)
        self.assertIn("notes", r.stderr)
        row = self.one_line()
        self.assertEqual((row["outcome"], row["empty"], row["total"]), ("empty", ["notes"], 3))

    def test_an_allowed_empty_collection_passes(self):
        r = self.check(QMD_LIST % (2, block("a", 4) + block("notes", 0)), QMD_COLLECTIONS_ALLOW_EMPTY="notes, other")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.one_line()["outcome"], "pass")

    def test_excluded_collections_are_counted_not_lost(self):
        # Real `qmd collection list` output (qmd 2.8.3, scratch index, captured 2026-12-08): includeByDefault: false makes qmd print " [excluded]"
        # after the collection, and a regex that stopped at the closing parenthesis dropped those three, so the check said "unparseable".
        real = (
            "Collections (4):\n\n"
            "notes (qmd://notes/)\n  Pattern:  */*.md\n  Files:    40\n  Updated:  16d ago\n\n"
            "sessions (qmd://sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    900\n  Updated:  0s ago\n\n"
            "claude-sessions (qmd://claude-sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    2400\n  Updated:  0s ago\n\n"
            "recaps (qmd://recaps/)\n  Pattern:  **/*.md\n  Files:    12\n  Updated:  1h ago\n"
        )
        r = self.check(real)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("collection=sessions files=900", r.stdout)
        self.assertIn("collection=claude-sessions files=2400", r.stdout)
        row = self.one_line()
        self.assertEqual((row["outcome"], row["total"], row["empty"]), ("pass", 4, []))
        self.assertEqual(row["counts"], {"notes": 40, "sessions": 900, "claude-sessions": 2400, "recaps": 12})

    def test_an_excluded_empty_collection_still_fails(self):
        r = self.check(QMD_LIST % (2, block("a", 4) + "sessions (qmd://sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    0\n  Updated:  0s ago\n\n"))
        self.assertEqual(r.returncode, 1)
        row = self.one_line()
        self.assertEqual((row["outcome"], row["empty"], row["total"]), ("empty", ["sessions"], 2))

    def test_optional_cursor_and_antigravity_pass_when_absent_and_fail_when_sources_exist(self):
        listing = QMD_LIST % (
            3,
            block("sessions", 10)
            + "cursor-sessions (qmd://cursor-sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    0\n  Updated:  0s ago\n\n"
            + "antigravity-sessions (qmd://antigravity-sessions/) [excluded]\n  Pattern:  **/*.md\n  Files:    0\n  Updated:  0s ago\n\n",
        )
        # Neither program has a local source folder: passes with no hourly error.
        r0 = self.check(listing)
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertEqual(self.one_line()["outcome"], "pass")

        # Once ~/.cursor/projects exists, an empty cursor-sessions collection fails the check.
        (self.root / ".cursor/projects").mkdir(parents=True)
        (self.logs / "collection-counts.jsonl").unlink()
        r1 = self.check(listing)
        self.assertEqual(r1.returncode, 1)
        self.assertEqual(self.one_line()["empty"], ["cursor-sessions"])

        # Once an Antigravity source folder exists (CLI brain or T3 provider root), empty antigravity-sessions fails too.
        (self.root / ".t3/userdata/providers/antigravity").mkdir(parents=True)
        (self.logs / "collection-counts.jsonl").unlink()
        r2 = self.check(listing)
        self.assertEqual(r2.returncode, 1)
        self.assertEqual(self.one_line()["empty"], ["antigravity-sessions", "cursor-sessions"])

    def test_unparseable_output_fails(self):
        r = self.check("something else entirely")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.one_line()["outcome"], "unparseable")

    def test_a_failing_qmd_fails(self):
        r = self.check("boom", rc=3)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.one_line()["outcome"], "error")

    def test_a_missing_qmd_fails(self):
        r = self.run_check("collections", QMD_BIN=str(self.root / "no-such-qmd"))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.one_line()["outcome"], "error")

    def test_bad_arguments(self):
        self.assertEqual(self.run_check().returncode, 2)
        self.assertEqual(self.run_check("nope").returncode, 2)


if __name__ == "__main__":
    unittest.main()

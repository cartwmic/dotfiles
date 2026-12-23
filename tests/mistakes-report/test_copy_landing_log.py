"""copy_landing_log.py: what may leave the desktop (pure), and the whole command against a stand-in for kubectl.sh that runs the pod's side in a scratch folder.

All data is invented. Run: python3 tests/mistakes-report/test_copy_landing_log.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "dot_local/share/mistakes-report/copy_landing_log.py"
sys.path.insert(0, str(SCRIPT.parent))
sys.dont_write_bytecode = True
import copy_landing_log as cll  # noqa: E402

PROSE = "Invented Person said the plan is wrong"
RUN, CHANGE, SHA = "0123456789abcdef" * 2, "01234567-89ab-cdef-0123-456789abcdef", "ab" * 20
BASE = {"ts": "2026-12-20T10:00:00.123Z", "run": RUN, "change_id": CHANGE, "repo": "owner/name", "duration_ms": 5}


def land(stage, outcome, **more):
    return {**BASE, "action": "land", "stage": stage, "outcome": outcome, "prs": [7, 8], **more}


def review(stage, outcome, **more):
    return {**BASE, "action": "review", "stage": stage, "outcome": outcome, "pr": 7, **more}


MERGED = land("result", "merged", merge_sha=SHA)
REFUSED = land("result", "refused", failed_stage="compose")
WRITTEN = land("review", "written", pr=7)
OVERRIDE = {**MERGED, "action": "owner-override", "outcome": "approved", "card": RUN, "reason": "given"}
ROUND = review("review", "recorded", round=2)
HINT = review("hint", "checked", cost_usd=0.25, positive=True)
FLAG = land("flag", "checked", cost_usd=0.5)
RULING = {**BASE, "action": "flag-ruling", "stage": "review", "outcome": "confirmed-new", "prs": [7], "pr": 7, "id": "F1"}
ROWS = [MERGED, REFUSED, WRITTEN, OVERRIDE, ROUND, HINT, FLAG, RULING]          # each is its own copy: nothing in them has to go


def copy(*rows):
    kept, dropped = cll.build([json.dumps(r) for r in rows])
    return kept, dropped


class WhatLeaves(unittest.TestCase):
    def test_a_row_with_only_wanted_fields_is_copied_whole(self):
        self.assertEqual(copy(*ROWS), (ROWS, 0))

    def test_an_unknown_field_is_left_out(self):
        for name in ("note", "findings", "reviewer", "model", "hunks", "head", "fitsReason", "ruling"):
            self.assertEqual(copy(*({**r, name: PROSE} for r in ROWS)), (ROWS, 0), name)

    def test_a_field_is_kept_only_on_its_own_rows(self):
        self.assertEqual(copy({**REFUSED, "reason": PROSE, "merge_sha": SHA, "card": RUN, "cost_usd": 1, "round": 1, "pr": 7}), ([REFUSED], 0))
        self.assertEqual(copy({**ROUND, "failed_stage": "load", "cost_usd": 1, "positive": True}), ([ROUND], 0))

    def test_a_sentence_in_any_field_is_not_copied(self):
        for row in ROWS:
            for name in row:
                for value in (PROSE, [PROSE], {"a": PROSE}, row[name] + "\n" + PROSE if isinstance(row[name], str) else [7, PROSE]):
                    kept, dropped = copy({**row, name: value})
                    self.assertNotIn("Invented", json.dumps(kept), name)
                    self.assertEqual(len(kept) + dropped, 0 if name == "action" and isinstance(value, str) else 1, name)

    def test_what_the_page_needs_drops_the_row_and_the_rest_only_the_field(self):
        for name in ("ts", "run", "repo", "duration_ms", "prs", "merge_sha"):
            self.assertEqual(copy({**MERGED, name: PROSE}), ([], 1), name)
        self.assertEqual(copy({**HINT, "change_id": PROSE, "cost_usd": PROSE}), ([{k: v for k, v in HINT.items() if k not in ("change_id", "cost_usd")}], 0))

    @unittest.skipUnless((SCRIPT.parent / "process_week.py").exists(), "the page's own part is not here yet")
    def test_the_copy_keeps_the_rows_the_page_reads(self):
        """All but the newest ones, which it may leave out: the page then says that it has no such rows."""
        import process_week
        newest = {"land/issue", process_week.REPAIR}
        self.assertEqual({**cll.KEEP, **{kind: process_week.LANDED[kind] for kind in newest}}, process_week.LANDED)

    def test_another_action_is_not_copied_and_not_counted(self):
        self.assertEqual(copy({**MERGED, "action": "vouch"}, {**MERGED, "action": PROSE}, {"kind": "tick"}), ([], 0))

    def test_an_unknown_stage_or_outcome_is_dropped_and_counted(self):
        self.assertEqual(copy({**MERGED, "stage": "new"}, {**MERGED, "outcome": "new"}, {**MERGED, "outcome": "reviewed"}, {**MERGED, "stage": None}), ([], 4))

    def test_failed_stage(self):
        for value in (PROSE, "new", [PROSE], 3):
            self.assertEqual(copy({**REFUSED, "failed_stage": value})[0][0]["failed_stage"], "other")
        self.assertNotIn("failed_stage", copy({**REFUSED, "failed_stage": ""})[0][0])          # the page says "the log does not say where"

    def test_an_override_says_that_there_is_a_reason_and_not_which(self):
        self.assertEqual(copy({**OVERRIDE, "reason": PROSE}), ([OVERRIDE], 0))
        for none in ("", "  ", None, 4):
            self.assertNotIn("reason", copy({**OVERRIDE, "reason": none})[0][0])

    def test_numbers_have_the_right_kind(self):
        for row in (ROUND, HINT, WRITTEN):
            for bad in ("7", [7], 7.5, True, -7):
                self.assertEqual(copy({**row, "pr": bad}), ([], 1), bad)
        self.assertEqual(copy({**MERGED, "prs": [7, 7.5]}, {**HINT, "positive": 1}), ([], 2))
        self.assertNotIn("cost_usd", cll.build([json.dumps({**HINT, "cost_usd": float("nan")})])[0][0])

    def test_a_line_that_does_not_parse_is_dropped_and_counted(self):
        self.assertEqual(cll.build([b"{cut", b"\xff\xfe", b"[1]", b"\n", json.dumps(MERGED).encode()]), ([MERGED], 4))


KUBECTL = """echo "$*" | head -1 >>"$FAKE/calls"
[ "$MODE" = unreachable ] && { echo "no host answered" >&2; exit 69; }
while [ "$1" != -- ]; do shift; done
shift
export HOME="$FAKE/pod"
case "$MODE" in
  cut) head -c 300 | "$@" ;;
  changed) sed 's/merged/MERGED/' | "$@" ;;
  *) "$@" ;;
esac
"""
OLD = '{"old": "copy"}\n'


class TheCommand(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.log, self.pod = self.home / ".local/state/coordinator/actions.jsonl", self.home / "pod/omarchy-state/coordinator/actions.jsonl"
        for path, text in ((self.log, "".join(json.dumps({**r, "note": PROSE}) + "\n" for r in ROWS)), (self.pod, OLD), (self.home / "kubectl.sh", KUBECTL)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def run_it(self, *args, mode="ok"):
        """-> (exit code, stdout, the run's line in the run log)"""
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_SESSION_COPY_")}
        done = subprocess.run([sys.executable, "-B", str(SCRIPT), *args], capture_output=True, text=True, timeout=60,
                              env={**env, "HOME": str(self.home), "FAKE": str(self.home), "MODE": mode, "AGENT_SESSION_COPY_KUBECTL": str(self.home / "kubectl.sh")})
        runs = (self.home / ".local/state/agent-ops/landing-log-copy.jsonl").read_text()
        self.assertNotIn("Invented", done.stdout + done.stderr + runs)
        self.assertEqual(runs.count("\n"), 1)
        return done.returncode, done.stdout, json.loads(runs)

    def assert_old_copy_stays(self, code, outcome, **kw):
        got, _, run = self.run_it(**kw)
        self.assertEqual((got, run["outcome"], bool(run["error"])), (code, outcome, True))
        self.assertEqual(self.pod.read_text(), OLD)
        self.assertEqual([p.name for p in self.pod.parent.iterdir()], ["actions.jsonl"])          # no half copy left behind

    def test_the_copy_arrives(self):
        code, _, run = self.run_it()
        self.assertEqual(code, 0)
        self.assertEqual([json.loads(line) for line in self.pod.read_text().splitlines()], ROWS)
        self.assertEqual({k: run[k] for k in ("outcome", "dry_run", "rows", "dropped", "bytes", "error")},
                         {"outcome": "ok", "dry_run": False, "rows": 8, "dropped": 0, "bytes": self.pod.stat().st_size, "error": ""})
        self.assertTrue((self.home / "calls").read_text().startswith("-n agent-host exec -i deploy/agent-host -c t3 -- "))

    def test_the_first_copy_makes_the_folder(self):
        self.pod.unlink()
        self.pod.parent.rmdir()
        self.assertEqual(self.run_it()[0], 0)
        self.assertTrue(self.pod.is_file())

    def test_a_stream_cut_off_halfway_leaves_the_old_copy(self):
        self.assert_old_copy_stays(1, "failed", mode="cut")

    def test_a_wrong_checksum_leaves_the_old_copy(self):
        self.assert_old_copy_stays(1, "failed", mode="changed")

    def test_pod_unreachable(self):
        self.assert_old_copy_stays(69, "unreachable", mode="unreachable")

    def test_no_log(self):
        self.log.unlink()
        self.assert_old_copy_stays(1, "failed")
        self.assertFalse((self.home / "calls").exists())

    def test_no_row_to_send(self):
        self.log.write_text(json.dumps({**MERGED, "action": "tick"}) + "\n")
        self.assert_old_copy_stays(1, "failed")
        self.assertFalse((self.home / "calls").exists())

    def test_a_dry_run_contacts_nothing_and_prints_no_value(self):
        code, out, run = self.run_it("--dry-run")
        self.assertEqual((code, run["outcome"], run["dry_run"], run["rows"]), (0, "ok", True, 8))
        self.assertFalse((self.home / "calls").exists())
        self.assertEqual(self.pod.read_text(), OLD)
        self.assertIn("land: 4 rows kept", out)
        self.assertIn("merge_sha", out)
        for value in (RUN, CHANGE, SHA, "owner/name", "2026-12-20", "0.25", "compose", "given"):
            self.assertNotIn(value, out)


if __name__ == "__main__":
    unittest.main()

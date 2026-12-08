#!/usr/bin/env python3
"""Tests for scripts/vouch-bench.py (the vouch speed profile and exit-gate bench, dotfiles#1324).

The script's pure parts are tested on fixture logs and transcripts; `t3` is a stub script. What these hold fixed: a pass counts toward the gate only when a
vouch.jsonl `verify` row of the same file name and fingerprint lies inside that run's own start to end window; the median runtime counts failed runs too;
fewer than 10 runs is "unproven", never a pass.

    python3 tests/vouch/test_vouch_bench.py
"""
import contextlib
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("vouch_bench", REPO / "scripts/vouch-bench.py")
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


_LOG_DIR = tempfile.TemporaryDirectory()


def setUpModule():
    os.environ["VOUCH_BENCH_LOG"] = os.path.join(_LOG_DIR.name, "vouch-bench.jsonl")  # a test run never writes the real log


def tearDownModule():
    del os.environ["VOUCH_BENCH_LOG"]
    _LOG_DIR.cleanup()


def bench_rows():
    path = Path(os.environ["VOUCH_BENCH_LOG"])
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def iso(seconds):
    return "2026-12-04T12:%02d:%06.3fZ" % (int(seconds // 60), seconds % 60)


def end_row(run, at, duration_s, passed=True, rounds=1, fp="aaaaaaaaaaaa", file="doc.md"):
    return {"utc": iso(at), "workflow": "vouch", "run": run, "stage": "end", "outcome": "passed" if passed else "max-rounds",
            "duration_ms": int(duration_s * 1000), "rounds": rounds, "passed": passed, "file": file, "fp": fp, "fast": True}


def verify_row(at, fp="aaaaaaaaaaaa", name="doc.md", outcome="pass", exit_code=0):
    return {"utc": iso(at), "action": "verify", "outcome": outcome, "exit": exit_code, "name": name, "fp": fp, "level": "sign-off"}


def write_jsonl(path, rows):
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def call(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = bench.main(argv)
    return code, out.getvalue()


class Profile(unittest.TestCase):
    def test_first_token_skips_cd_env_and_pipes(self):
        self.assertEqual(bench.first_token("cd /x && grep -n a b"), "grep")
        self.assertEqual(bench.first_token("FOO=1 BAR=2 sha256sum f"), "sha256sum")
        self.assertEqual(bench.first_token("gh pr view 1 | head -3"), "gh")
        self.assertEqual(bench.first_token("/usr/bin/git -C d log"), "git")
        self.assertEqual(bench.first_token(""), "")

    def test_a_session_splits_into_tool_wait_and_model_gap_and_counts_commands(self):
        rows = [
            {"type": "user", "timestamp": iso(0), "message": {"role": "user", "content": "Seat: Builder (small) — x\nYou are a fresh vouch reader."}},
            {"type": "assistant", "timestamp": iso(10), "message": {"content": [{"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "cd d && grep x y"}}]}},
            {"type": "user", "timestamp": iso(14), "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "ok"}]}},
            {"type": "assistant", "timestamp": iso(30), "message": {"content": [{"type": "tool_use", "id": "b", "name": "Read", "input": {}}]}},
            {"type": "user", "timestamp": iso(31), "message": {"content": [{"type": "tool_result", "tool_use_id": "b", "content": "ok"}]}},
            {"type": "assistant", "timestamp": iso(100), "message": {"content": [{"type": "text", "text": "done"}]}},
        ]
        got = bench.analyze_session(rows)
        self.assertEqual((got["wall_s"], got["tool_wait_s"], got["model_gap_s"], got["tool_calls"]), (100, 5, 95, 2))
        self.assertEqual(got["commands"], {"grep": 1})
        self.assertIsNone(bench.analyze_session(rows[:1]))
        self.assertTrue(bench.is_reader_session(rows))
        self.assertFalse(bench.is_reader_session([{"type": "user", "message": {"content": "Seat: Builder — x\nYou are a fresh vouch reader."}}]))
        self.assertFalse(bench.is_reader_session([{"type": "user", "message": {"content": "Seat: Builder (small) — x\nother work"}}]))

    def test_the_profile_command_reads_only_reader_sessions_and_buckets_round_two_repairs(self):
        with tempfile.TemporaryDirectory() as td:
            reader = [
                {"type": "user", "timestamp": iso(0), "message": {"content": "Seat: Builder (small) — x\nYou are a fresh vouch reader"}},
                {"type": "assistant", "timestamp": iso(20), "message": {"content": [{"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "sha256sum f"}}]}},
                {"type": "user", "timestamp": iso(30), "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "ok"}]}},
                {"type": "assistant", "timestamp": iso(60), "message": {"content": "done"}},
            ]
            write_jsonl(Path(td) / "reader.jsonl", reader)
            write_jsonl(Path(td) / "other.jsonl", [{"type": "user", "timestamp": iso(0), "message": {"content": "hello"}}])
            checks = Path(td) / "run" / "r2" / "checks"
            checks.mkdir(parents=True)
            (checks / "facts-r2.md").write_text("did things\n\nRepairs\n1. Step 0 does not exist in the plan\n2. The PR is now open, a drift after the snapshot\n3. Fix the typo in the heading\n4. Count is 5 not 6\n", encoding="utf-8")
            r1 = Path(td) / "run" / "r1" / "checks"
            r1.mkdir(parents=True)
            (r1 / "facts-r1.md").write_text("Repairs\n1. Round one item\n", encoding="utf-8")
            code, out = call(["profile", td, "--outs", td])
        got = json.loads(out)
        self.assertEqual((code, got["reader_sessions"], got["median_wall_s"], got["median_tool_wait_s"], got["commands"]), (0, 1, 60, 10, {"sha256sum": 1}))
        self.assertEqual(got["tool_wait_share"], 10 / 60)
        self.assertEqual(got["round2_plus_repair_buckets"], {"pre-existing": 1, "drift": 1, "nit": 1, "unclassified": 1})  # round 1 items are not counted

    def test_bucket_and_repair_items(self):
        self.assertEqual(bench.bucket("the report has no step 0"), "pre-existing")
        self.assertEqual(bench.bucket("Change 5 to 6"), "unclassified")
        self.assertEqual(bench.repair_items("no list here"), [])
        self.assertEqual(bench.repair_items("## Repairs\n1) a\n2. b\n"), ["1) a", "2. b"])
        self.assertEqual(bench.repair_items("## Repairs\n\n1. **Big** title\n   - sub line\n2. next\n\n## Notes (not repairs)\n3. not an item\n"), ["1. **Big** title\n   - sub line", "2. next"])
        self.assertEqual(bench.bucket("1. **Header**\n   - Line 4: the snapshot is 06:55Z"), "drift")  # the words of the whole item count, not its first line


class Gate(unittest.TestCase):
    def test_a_pass_counts_only_when_a_verify_row_of_the_same_fp_lies_inside_the_runs_own_window(self):
        end = bench.run_rows([end_row("vouch-bench-b-01", 600, 300)], r"vouch-bench-b-\d+")[0]  # ran from 300s to 600s
        self.assertTrue(bench.joined_pass(end, [verify_row(590)]))
        self.assertFalse(bench.joined_pass(end, [verify_row(100)]), "an older pass of the same bytes must not count")
        self.assertFalse(bench.joined_pass(end, [verify_row(590, fp="bbbbbbbbbbbb")]), "another fp does not join")
        self.assertFalse(bench.joined_pass(end, [verify_row(590, name="other.md")]))
        self.assertFalse(bench.joined_pass(end, [verify_row(590, outcome="not-passed", exit_code=1)]))
        self.assertFalse(bench.joined_pass({**end, "fp": None}, [verify_row(590)]))
        self.assertFalse(bench.joined_pass({**end, "passed": False, "outcome": "max-rounds"}, [verify_row(590)]))

    def test_the_gate_needs_90_percent_within_two_rounds_and_a_median_under_15_minutes_over_every_run(self):
        runs, verifies = [], []
        for i in range(10):
            fp = "%012x" % i
            end = 1000 + i * 10
            runs.append(end_row("vouch-bench-g-%02d" % i, end, 600, passed=True, rounds=2 if i == 9 else 1, fp=fp))
            verifies.append(verify_row(end - 1, fp=fp))
        rows = bench.run_rows(runs, r"vouch-bench-g-\d+")
        self.assertEqual(bench.gate(rows, verifies)["gate"], "pass")
        self.assertEqual(bench.gate(rows[:9], verifies)["gate"], "unproven")  # fewer than 10 runs
        # one run needs 3 rounds: 9 of 10 still passes; two do not
        three = [{**r, "rounds": 3} if i < 2 else r for i, r in enumerate(rows)]
        got = bench.gate(three, verifies)
        self.assertEqual((got["passed_within_2_rounds"], got["gate"]), (8, "fail"))
        # a failed run with no join counts against the rate, and the median is over all runs, failures included
        slow = [{**r, "duration_ms": 1_000_000} if i < 6 else r for i, r in enumerate(rows)]
        got = bench.gate(slow, verifies)
        self.assertEqual((got["median_ms"], got["gate"]), (1_000_000, "fail"))
        self.assertEqual(bench.gate(rows, [])["gate"], "fail")  # no verify row joins: nothing passes

    def test_report_prints_the_gate_and_the_escape_rate_from_the_shadow_runs(self):
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td) / "w.jsonl", Path(td) / "v.jsonl"
            wf, vj = [], []
            for i in range(1, 11):
                fp = "%012x" % i
                wf.append(end_row("vouch-bench-z-%02d" % i, 1000 + i * 10, 300, fp=fp))
                vj.append(verify_row(1000 + i * 10 - 1, fp=fp))
            for i in range(1, 6):  # shadow: 3 of the 5 documents also pass the full read
                fp = "%012x" % (100 + i)
                wf.append(end_row("vouch-bench-z-s%02d" % i, 2000 + i * 10, 200, passed=i <= 3, fp=fp))
                vj.append(verify_row(2000 + i * 10 - 1, fp=fp))
            write_jsonl(logs[0], wf)
            write_jsonl(logs[1], vj)
            os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"] = str(logs[0]), str(logs[1])
            try:
                code, out = call(["report", "z"])
                self.assertEqual((code, json.loads(out)["gate"], json.loads(out)["runs"]), (0, "pass", 10))
                code, out = call(["report", "z", "--shadow", "--root", "/r"])
            finally:
                del os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"]
        got = json.loads(out)
        self.assertEqual(got["shadow_reports_to_read"], ["/r/z-shadow/%02d/vouch-out/r1/checks" % n for n in (4, 5)])
        self.assertEqual((got["shadow_runs"], got["shadow_not_passed_rate"], got["shadow_not_passed_over_20_percent"]), (5, 0.7, True))  # 10 fast passes, only runs 1-3 passed the full read


class Stage(unittest.TestCase):
    def test_each_document_is_copied_into_its_own_fresh_directory_and_a_missing_source_is_dropped_and_said(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            (src / "a.md").write_text("A", encoding="utf-8")
            (src / "b.md").write_text("B", encoding="utf-8")
            corpus = [{"name": "a", "source": str(src / "a.md"), "project": "/p"}, {"name": "gone", "source": str(src / "gone.md"), "project": "/p"}, {"name": "b", "source": str(src / "b.md"), "project": "/p"}]
            (Path(td) / "corpus.json").write_text(json.dumps(corpus), encoding="utf-8")
            code, out = call(["stage", str(Path(td) / "corpus.json"), "--root", str(Path(td) / "root"), "--batch", "t1"])
            said = json.loads(out)
            manifest = json.loads((Path(td) / "root" / "t1" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual((code, said["staged"], said["dropped_no_source"]), (0, 2, [str(src / "gone.md")]))
            self.assertEqual([m["run"] for m in manifest], ["vouch-bench-t1-01", "vouch-bench-t1-02"])
            self.assertEqual([Path(m["file"]).read_text(encoding="utf-8") for m in manifest], ["A", "B"])
            self.assertNotEqual(Path(manifest[0]["file"]).parent, Path(manifest[1]["file"]).parent)
            # shadow-stage copies the FINAL bytes (the staged file the repairer edited in place) of the passed documents only
            Path(manifest[0]["file"]).write_text("A repaired", encoding="utf-8")
            logs = Path(td) / "w.jsonl", Path(td) / "v.jsonl"
            write_jsonl(logs[0], [end_row("vouch-bench-t1-01", 1000, 100, fp="c" * 12, file="a.md"), end_row("vouch-bench-t1-02", 1000, 100, passed=False, file="b.md")])
            write_jsonl(logs[1], [verify_row(999, fp="c" * 12, name="a.md")])
            os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"] = str(logs[0]), str(logs[1])
            try:
                code, out = call(["shadow-stage", "t1", "--root", str(Path(td) / "root")])
            finally:
                del os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"]
            shadow = json.loads((Path(td) / "root" / "t1-shadow" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual((code, json.loads(out)["staged"], [s["run"] for s in shadow]), (0, 1, ["vouch-bench-t1-s01"]))
            self.assertEqual(Path(shadow[0]["file"]).read_text(encoding="utf-8"), "A repaired")

    def test_the_start_payload_stops_at_two_rounds_and_a_shadow_run_is_one_full_read(self):
        doc = {"run": "vouch-bench-t-01", "file": "/s/01/doc.md", "project": "/p", "contextPaths": "/c", "instructions": "i"}
        fast = bench.start_payload(doc, True, 2)
        self.assertEqual((fast["maxRounds"], fast["fast"], fast["level"], fast["bar"], fast["outDir"]), (2, True, "sign-off", "shared", "/s/01/vouch-out"))
        shadow = bench.start_payload(doc, False, 1)
        self.assertEqual((shadow["maxRounds"], shadow["fast"]), (1, False))
        self.assertEqual(bench.extract_run_id({"data": {"runId": "r-9"}}), "r-9")
        self.assertIsNone(bench.extract_run_id({"x": 1}))
        self.assertEqual(bench.run_status({"run": {"status": "Completed"}}), "completed")
        self.assertNotIn("readerEffort", fast)  # no effort asked for: the workflow's own default applies
        self.assertEqual(bench.start_payload(doc, True, 2, "medium")["readerEffort"], "medium")


class Run(unittest.TestCase):
    def test_run_starts_each_staged_document_with_t3_and_waits_for_the_end_row(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root" / "r1"
            root.mkdir(parents=True)
            docs = [{"run": "vouch-bench-r1-0%d" % n, "file": "/s/0%d/doc.md" % n, "project": "/p", "n": n, "base": "doc.md"} for n in (1, 2)]
            (root / "manifest.json").write_text(json.dumps(docs), encoding="utf-8")
            wlog = Path(td) / "w.jsonl"
            write_jsonl(wlog, [end_row("vouch-bench-r1-01", 1000, 10)])  # the first has ended; the second is reported by `show`
            record = Path(td) / "calls.txt"
            stub = Path(td) / "t3"
            stub.write_text('#!/bin/sh\necho "$@" >> %s\nif [ "$2" = start ]; then echo \'{"runId":"run-\'"$5"\'"}\'; else echo \'{"status":"completed"}\'; fi\n' % record, encoding="utf-8")
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
            os.environ["T3_BIN"], os.environ["WORKFLOWS_LOG"] = str(stub), str(wlog)
            try:
                code, out = call(["run", "r1", "--root", str(Path(td) / "root"), "--poll", "0.01", "--timeout", "30"])
            finally:
                del os.environ["T3_BIN"], os.environ["WORKFLOWS_LOG"]
            calls = record.read_text(encoding="utf-8").splitlines()
        starts = [c for c in calls if c.startswith("workflow start vouch --key vouch-bench-r1-0")]
        self.assertEqual((code, len(starts)), (0, 2))
        self.assertIn('"maxRounds": 2', starts[0])
        self.assertIn('"fast": true', starts[0])
        self.assertEqual(sorted(json.loads(out)), ["vouch-bench-r1-01", "vouch-bench-r1-02"])
        self.assertTrue(any(c.startswith("workflow show --json run-") for c in calls))


PAUSED_BY_TIMEOUT = json.dumps({"run": {"status": "paused"}, "steps": [{"name": "read-r1-facts", "status": "failed", "detail": "the agent's turn was stopped: it was not done after 20m"}]}).replace("'", "")
PAUSED_BY_SETUP = json.dumps({"run": {"status": "paused"}, "steps": [{"name": "read-r1-recall", "status": "failed", "detail": "Project dotfiles was not found."}]})


def stub_t3(td, status_for, record=None):
    """A `t3` stub: `workflow start` prints a run id, `workflow show` prints the status chosen by `status_for` (a shell snippet using $3 = the run id)."""
    stub = Path(td) / "t3"
    log = 'echo "$@" >> %s\n' % record if record else ""
    stub.write_text('#!/bin/sh\n%sif [ "$2" = start ]; then echo \'{"runId":"run-\'"$5"\'"}\'; elif [ "$2" = show ]; then %s; fi\n' % (log, status_for), encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return stub


class ReaderEffort(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = self._td.name
        self.addCleanup(self._td.cleanup)
        self.root = Path(self.td) / "root"
        (self.root / "e1").mkdir(parents=True)
        docs = [{"run": "vouch-bench-e1-01", "file": "/s/01/doc.md", "project": "/p", "n": 1, "base": "doc.md"}]
        (self.root / "e1" / "manifest.json").write_text(json.dumps(docs), encoding="utf-8")
        self.record = Path(self.td) / "calls.txt"
        self.wlog = Path(self.td) / "w.jsonl"
        write_jsonl(self.wlog, [end_row("vouch-bench-e1-01", 1000, 10)])

    def run_bench(self, extra):
        stub = stub_t3(self.td, "echo '{\"status\":\"completed\"}'", self.record)
        os.environ["T3_BIN"], os.environ["WORKFLOWS_LOG"] = str(stub), str(self.wlog)
        try:
            return call(["run", "e1", "--root", str(self.root), "--poll", "0.01", "--timeout", "30", *extra])
        finally:
            del os.environ["T3_BIN"], os.environ["WORKFLOWS_LOG"]

    def test_reader_effort_flows_into_the_start_payload_and_the_bench_log_row(self):
        before = len(bench_rows())
        code, _ = self.run_bench(["--reader-effort", "medium"])
        start = next(c for c in self.record.read_text(encoding="utf-8").splitlines() if c.startswith("workflow start vouch"))
        self.assertEqual(code, 0)
        self.assertIn('"readerEffort": "medium"', start)
        row = bench_rows()[before:][-1]
        self.assertEqual((row["cmd"], row["reader_effort"]), ("run", "medium"))

    def test_without_reader_effort_the_payload_leaves_it_to_the_workflow_and_the_log_says_so(self):
        before = len(bench_rows())
        self.run_bench([])
        start = next(c for c in self.record.read_text(encoding="utf-8").splitlines() if c.startswith("workflow start vouch"))
        self.assertNotIn("readerEffort", start)
        self.assertIsNone(bench_rows()[before:][-1]["reader_effort"])

    def test_a_bad_effort_is_refused_and_so_is_an_effort_with_shadow(self):
        for argv in (["run", "e1", "--root", str(self.root), "--reader-effort", "max"], ["run", "e1", "--root", str(self.root), "--shadow", "--reader-effort", "high"]):
            with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
                call(argv)
            self.assertEqual(raised.exception.code, 2, argv)
        self.assertFalse(self.record.exists())  # nothing was started

    def test_second_read_flows_into_the_start_payload_and_the_bench_log_row(self):
        before = len(bench_rows())
        code, _ = self.run_bench(["--second-read"])
        start = next(c for c in self.record.read_text(encoding="utf-8").splitlines() if c.startswith("workflow start vouch"))
        self.assertEqual(code, 0)
        self.assertIn('"secondRead": true', start)
        row = bench_rows()[before:][-1]
        self.assertEqual((row["cmd"], row["second_read"]), ("run", True))

    def test_without_the_flag_the_payload_does_not_name_the_second_read_and_the_log_says_it_was_off(self):
        before = len(bench_rows())
        self.run_bench([])
        start = next(c for c in self.record.read_text(encoding="utf-8").splitlines() if c.startswith("workflow start vouch"))
        self.assertNotIn("secondRead", start)
        self.assertIs(bench_rows()[before:][-1]["second_read"], False)

    def test_second_read_is_refused_with_shadow(self):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
            call(["run", "e1", "--root", str(self.root), "--shadow", "--second-read"])
        self.assertEqual(raised.exception.code, 2)
        self.assertFalse(self.record.exists())  # nothing was started

    def test_the_old_no_second_read_flag_is_refused(self):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
            call(["run", "e1", "--root", str(self.root), "--no-second-read"])
        self.assertEqual(raised.exception.code, 2)
        self.assertFalse(self.record.exists())  # nothing was started


class Paused(unittest.TestCase):
    def test_a_paused_shadow_run_is_counted_in_the_shadow_report_as_not_passed(self):
        with tempfile.TemporaryDirectory() as td:
            wlog, vlog, plog = Path(td) / "w.jsonl", Path(td) / "v.jsonl", Path(td) / "paused.jsonl"
            write_jsonl(wlog, [end_row("vouch-bench-h1-01", 500, 100, fp="%012d" % 1, file="d1.md")])
            write_jsonl(vlog, [verify_row(500, fp="%012d" % 1, name="d1.md")])
            write_jsonl(plog, [{"utc": iso(5), "batch": "h1", "run": "vouch-bench-h1-s01", "elapsed_ms": 1_200_000}])
            os.environ.update({"WORKFLOWS_LOG": str(wlog), "VOUCH_LOG": str(vlog), "VOUCH_BENCH_PAUSED": str(plog)})
            try:
                _, out = call(["report", "h1", "--shadow"])
            finally:
                for k in ("WORKFLOWS_LOG", "VOUCH_LOG", "VOUCH_BENCH_PAUSED"):
                    del os.environ[k]
        summary = json.loads(out)
        self.assertEqual((summary["shadow_runs"], summary["shadow_not_passed_rate"]), (1, 1.0))

    def test_a_shadow_run_that_pauses_in_run_is_counted_by_report_shadow(self):
        """`run h2-shadow --shadow` records the pause under the batch name "h2-shadow"; `report h2 --shadow` must still find it."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root"
            (root / "h2-shadow").mkdir(parents=True)
            docs = [{"run": "vouch-bench-h2-s01", "file": "/s/01/doc.md", "project": "/p", "n": 1, "base": "doc.md"}]
            (root / "h2-shadow" / "manifest.json").write_text(json.dumps(docs), encoding="utf-8")
            wlog, vlog, plog, record = Path(td) / "w.jsonl", Path(td) / "v.jsonl", Path(td) / "paused.jsonl", Path(td) / "calls.txt"
            write_jsonl(wlog, [end_row("vouch-bench-h2-01", 500, 100, fp="%012d" % 1, file="d1.md")])
            write_jsonl(vlog, [verify_row(500, fp="%012d" % 1, name="d1.md")])
            stub = stub_t3(td, "echo '%s'" % PAUSED_BY_TIMEOUT, record)
            os.environ.update({"T3_BIN": str(stub), "WORKFLOWS_LOG": str(wlog), "VOUCH_LOG": str(vlog), "VOUCH_BENCH_PAUSED": str(plog)})
            try:
                code, _ = call(["run", "h2-shadow", "--shadow", "--root", str(root), "--poll", "0.01", "--timeout", "30"])
                _, out = call(["report", "h2", "--shadow"])
            finally:
                for k in ("T3_BIN", "WORKFLOWS_LOG", "VOUCH_LOG", "VOUCH_BENCH_PAUSED"):
                    del os.environ[k]
        summary = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((summary["shadow_runs"], summary["shadow_not_passed_rate"]), (1, 1.0))

    """A run T3 reports `paused` (an agent hit its 20-minute limit) is finished and not passed: it frees its slot and `report` counts it."""

    def test_paused_is_a_finished_state_not_a_terminal_one_and_never_a_timeout(self):
        self.assertIn("paused", bench.FINISHED_NO_END)
        self.assertNotIn("paused", bench.TERMINAL)

    def test_a_paused_run_frees_its_slot_is_cancelled_and_counts_as_not_passed_with_its_elapsed_time(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root"
            (root / "p1").mkdir(parents=True)
            docs = [{"run": "vouch-bench-p1-0%d" % n, "file": "/s/0%d/doc.md" % n, "project": "/p", "n": n, "base": "doc.md"} for n in (1, 2, 3, 4)]
            (root / "p1" / "manifest.json").write_text(json.dumps(docs), encoding="utf-8")
            wlog, vlog, plog, record = Path(td) / "w.jsonl", Path(td) / "v.jsonl", Path(td) / "paused.jsonl", Path(td) / "calls.txt"
            write_jsonl(wlog, [])
            write_jsonl(vlog, [])
            # runs 01-03 are paused; the fourth can only start once a slot is free, and it completes
            stub = stub_t3(td, 'case "$4" in run-vouch-bench-p1-04) echo \'{"status":"completed"}\';; *) echo \'%s\';; esac' % PAUSED_BY_TIMEOUT, record)
            os.environ.update({"T3_BIN": str(stub), "WORKFLOWS_LOG": str(wlog), "VOUCH_LOG": str(vlog), "VOUCH_BENCH_PAUSED": str(plog)})
            try:
                code, out = call(["run", "p1", "--root", str(root), "--poll", "0.01", "--timeout", "30"])
                results = json.loads(out)
                calls = record.read_text(encoding="utf-8").splitlines()
                rep_code, rep_out = call(["report", "p1", "--root", str(root)])
            finally:
                for k in ("T3_BIN", "WORKFLOWS_LOG", "VOUCH_LOG", "VOUCH_BENCH_PAUSED"):
                    del os.environ[k]
            paused_rows = [json.loads(line) for line in plog.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(code, 0)  # paused is a finished run, a valid result: not a timeout
        self.assertEqual(results, {"vouch-bench-p1-01": "paused", "vouch-bench-p1-02": "paused", "vouch-bench-p1-03": "paused", "vouch-bench-p1-04": "completed"})
        self.assertEqual(sorted(r["run"] for r in paused_rows), ["vouch-bench-p1-01", "vouch-bench-p1-02", "vouch-bench-p1-03"])
        self.assertTrue(all(r["batch"] == "p1" and r["elapsed_ms"] >= 0 for r in paused_rows))
        self.assertEqual(sum(1 for c in calls if c.startswith("workflow cancel run-")), 3)  # the paused runs are cancelled, not left open in T3

    def test_report_counts_a_paused_run_as_a_failure_with_its_elapsed_time_in_the_median(self):
        with tempfile.TemporaryDirectory() as td:
            wlog, vlog, plog = Path(td) / "w.jsonl", Path(td) / "v.jsonl", Path(td) / "paused.jsonl"
            ends, verifies = [], []
            for n in range(1, 10):  # nine fast passes of 5 minutes
                ends.append(end_row("vouch-bench-g1-%02d" % n, 400 + n * 20, 300, fp="%012d" % n, file="d%d.md" % n))
                verifies.append(verify_row(400 + n * 20, fp="%012d" % n, name="d%d.md" % n))
            write_jsonl(wlog, ends)
            write_jsonl(vlog, verifies)
            write_jsonl(plog, [{"utc": iso(5), "batch": "g1", "run": "vouch-bench-g1-10", "elapsed_ms": 1_200_000}, {"utc": iso(5), "batch": "other", "run": "vouch-bench-other-01", "elapsed_ms": 1}])
            os.environ.update({"WORKFLOWS_LOG": str(wlog), "VOUCH_LOG": str(vlog), "VOUCH_BENCH_PAUSED": str(plog)})
            try:
                code, out = call(["report", "g1"])
                write_jsonl(wlog, ends + [end_row("vouch-bench-g1-10", 700, 100, fp="%012d" % 10, file="d10.md")])  # it ended after all: the end row wins
                write_jsonl(vlog, verifies + [verify_row(700, fp="%012d" % 10, name="d10.md")])
                _, out_ended = call(["report", "g1"])
            finally:
                for k in ("WORKFLOWS_LOG", "VOUCH_LOG", "VOUCH_BENCH_PAUSED"):
                    del os.environ[k]
        summary = json.loads(out)
        self.assertEqual((summary["runs"], summary["passed_within_2_rounds"], summary["pass_rate"], summary["median_ms"]), (10, 9, 0.9, 300000))
        self.assertEqual((code, summary["gate"]), (0, "pass"))
        self.assertEqual(json.loads(out_ended)["runs"], 10)  # not counted twice
        self.assertEqual(json.loads(out_ended)["passed_within_2_rounds"], 10)

    def test_a_paused_run_pulls_the_pass_rate_below_the_gate(self):
        with tempfile.TemporaryDirectory() as td:
            wlog, vlog, plog = Path(td) / "w.jsonl", Path(td) / "v.jsonl", Path(td) / "paused.jsonl"
            ends = [end_row("vouch-bench-g2-%02d" % n, 400 + n * 20, 300, fp="%012d" % n, file="d%d.md" % n) for n in range(1, 9)]
            write_jsonl(wlog, ends)
            write_jsonl(vlog, [verify_row(400 + n * 20, fp="%012d" % n, name="d%d.md" % n) for n in range(1, 9)])
            write_jsonl(plog, [{"utc": iso(5), "batch": "g2", "run": "vouch-bench-g2-%02d" % n, "elapsed_ms": 1_200_000} for n in (9, 10)])
            os.environ.update({"WORKFLOWS_LOG": str(wlog), "VOUCH_LOG": str(vlog), "VOUCH_BENCH_PAUSED": str(plog)})
            try:
                code, out = call(["report", "g2"])
            finally:
                for k in ("WORKFLOWS_LOG", "VOUCH_LOG", "VOUCH_BENCH_PAUSED"):
                    del os.environ[k]
        summary = json.loads(out)
        self.assertEqual((code, summary["runs"], summary["passed_within_2_rounds"], summary["gate"]), (1, 10, 8, "fail"))


class Waiting(unittest.TestCase):
    def one_doc_root(self, td, batch):
        root = Path(td) / "root"
        (root / batch).mkdir(parents=True)
        (root / batch / "manifest.json").write_text(json.dumps([{"run": "vouch-bench-%s-01" % batch, "file": "/s/01/doc.md", "project": "/p"}]), encoding="utf-8")
        return root

    def run_with(self, td, batch, show, extra):
        wlog, plog = Path(td) / "w.jsonl", Path(td) / "paused.jsonl"
        write_jsonl(wlog, [])
        stub = stub_t3(td, show)
        os.environ.update({"T3_BIN": str(stub), "WORKFLOWS_LOG": str(wlog), "VOUCH_BENCH_PAUSED": str(plog)})
        try:
            return call(["run", batch, "--root", str(self.one_doc_root(td, batch)), "--poll", "0.01", *extra])
        finally:
            for k in ("T3_BIN", "WORKFLOWS_LOG", "VOUCH_BENCH_PAUSED"):
                del os.environ[k]

    def test_a_run_paused_by_a_setup_fault_is_not_a_failed_run_and_not_a_result(self):
        with tempfile.TemporaryDirectory() as td:
            code, out = self.run_with(td, "w3", "echo '%s'" % PAUSED_BY_SETUP, ["--timeout", "30"])
            results = json.loads(out)
            self.assertEqual(code, 1)  # the batch is not a result: fix the setup and run it again
            self.assertEqual(list(results), ["vouch-bench-w3-01"])
            self.assertTrue(results["vouch-bench-w3-01"].startswith("paused-setup: Project dotfiles was not found."), results)
            self.assertFalse((Path(td) / "paused.jsonl").exists())  # report never counts it
        self.assertEqual(bench.failed_step_details({"steps": [{"status": "completed", "detail": "x"}, {"status": "failed", "detail": "y"}]}), ["y"])
        self.assertTrue(bench.is_agent_timeout(["the agent's turn was stopped: it was not done after 20m"]))
        self.assertFalse(bench.is_agent_timeout(["Project dotfiles was not found."]))
        self.assertFalse(bench.is_agent_timeout(["the agent's turn was stopped: it was not done after 20m", "Project x was not found."]))
        self.assertFalse(bench.is_agent_timeout([]))  # a pause that names no reason is not assumed to be a slow run

    def test_a_show_that_prints_no_json_is_skipped_until_it_does(self):
        with tempfile.TemporaryDirectory() as td:
            flag = Path(td) / "seen"
            code, out = self.run_with(td, "w4", 'if [ -e %s ]; then echo \'{"status":"completed"}\'; else touch %s; echo "not json"; fi' % (flag, flag), ["--timeout", "30"])
        self.assertEqual((code, json.loads(out)), (0, {"vouch-bench-w4-01": "completed"}))

    def test_a_run_still_going_stays_active_until_it_finishes_and_a_run_that_never_does_is_a_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            flag = Path(td) / "seen"
            code, out = self.run_with(td, "w1", 'if [ -e %s ]; then echo \'{"status":"completed"}\'; else touch %s; echo \'{"status":"running"}\'; fi' % (flag, flag), ["--timeout", "30"])
            self.assertEqual((code, json.loads(out)), (0, {"vouch-bench-w1-01": "completed"}))
        with tempfile.TemporaryDirectory() as td:
            code, out = self.run_with(td, "w2", 'echo \'{"status":"running"}\'', ["--timeout", "0.3"])
            self.assertEqual((code, json.loads(out)), (1, {"vouch-bench-w2-01": "timeout"}))  # a timeout is not a result: the batch is not valid


class Edges(unittest.TestCase):
    def test_a_stage_or_shadow_stage_with_nothing_to_copy_writes_an_empty_manifest_and_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            corpus = Path(td) / "corpus.json"
            corpus.write_text(json.dumps([{"name": "gone", "source": str(Path(td) / "gone.md"), "project": "/p"}]), encoding="utf-8")
            code, out = call(["stage", str(corpus), "--root", str(Path(td) / "root"), "--batch", "e1"])
            self.assertEqual((code, json.loads(out)["staged"], json.loads((Path(td) / "root" / "e1" / "manifest.json").read_text(encoding="utf-8"))), (0, 0, []))
            logs = Path(td) / "w.jsonl", Path(td) / "v.jsonl"
            write_jsonl(logs[0], [end_row("vouch-bench-e1-01", 1000, 100, passed=False)])  # nothing passed
            write_jsonl(logs[1], [])
            os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"] = str(logs[0]), str(logs[1])
            try:
                (Path(td) / "root" / "e1" / "manifest.json").write_text(json.dumps([{"run": "vouch-bench-e1-01", "n": 1, "file": "x", "base": "x"}]), encoding="utf-8")
                code, out = call(["shadow-stage", "e1", "--root", str(Path(td) / "root")])
            finally:
                del os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"]
            self.assertEqual((code, json.loads(out)["staged"], json.loads((Path(td) / "root" / "e1-shadow" / "manifest.json").read_text(encoding="utf-8"))), (0, 0, []))

    def test_a_run_that_t3_reports_stopped_ends_the_wait(self):
        self.assertIn("stopped", bench.TERMINAL)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "root" / "s1").mkdir(parents=True)
            (Path(td) / "root" / "s1" / "manifest.json").write_text(json.dumps([{"run": "vouch-bench-s1-01", "file": "/s/01/doc.md", "project": "/p"}]), encoding="utf-8")
            wlog = Path(td) / "w.jsonl"
            write_jsonl(wlog, [])  # no end row: only the status can end the wait
            stub = Path(td) / "t3"
            stub.write_text('#!/bin/sh\nif [ "$2" = start ]; then echo \'{"runId":"r-1"}\'; else echo \'{"status":"stopped"}\'; fi\n', encoding="utf-8")
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
            os.environ["T3_BIN"], os.environ["WORKFLOWS_LOG"] = str(stub), str(wlog)
            try:
                code, out = call(["run", "s1", "--root", str(Path(td) / "root"), "--poll", "0.01", "--timeout", "30"])
            finally:
                del os.environ["T3_BIN"], os.environ["WORKFLOWS_LOG"]
        self.assertEqual((code, json.loads(out)), (0, {"vouch-bench-s1-01": "stopped"}))

    def test_profile_looks_only_at_the_top_of_each_transcript(self):
        reader_head = {"type": "user", "timestamp": iso(0), "message": {"content": "Seat: Builder (small) — x\nYou are a fresh vouch reader"}}
        tail = {"type": "assistant", "timestamp": iso(50), "message": {"content": "done"}}
        with tempfile.TemporaryDirectory() as td:
            write_jsonl(Path(td) / "reader.jsonl", [reader_head, tail])
            # a long transcript that is not a reader and only names the phrase far below its first message is skipped without being parsed whole
            other = [{"type": "user", "timestamp": iso(0), "message": {"content": "hello"}}] + [{"type": "assistant", "message": {"content": "You are a fresh vouch reader"}}] * 500
            write_jsonl(Path(td) / "other.jsonl", other)
            (Path(td) / "junk.jsonl").write_text("not json\n" * 300, encoding="utf-8")
            self.assertEqual(bench.first_user_row(str(Path(td) / "junk.jsonl")), None)
            self.assertEqual(bench.first_user_row(str(Path(td) / "reader.jsonl"))["type"], "user")
            code, out = call(["profile", td])
        self.assertEqual((code, json.loads(out)["reader_sessions"]), (0, 1))

    def test_a_timestamp_with_or_without_fractional_seconds_parses(self):
        self.assertEqual(bench.parse_utc("2026-12-04T12:00:01Z") + 0.5, bench.parse_utc("2026-12-04T12:00:01.500Z"))

    def test_every_invocation_leaves_one_json_line_even_a_usage_error_and_an_unwritable_log_is_not_fatal(self):
        before = len(bench_rows())
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td) / "w.jsonl", Path(td) / "v.jsonl"
            write_jsonl(logs[0], [])
            write_jsonl(logs[1], [])
            os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"] = str(logs[0]), str(logs[1])
            try:
                code, _ = call(["report", "lg"])
            finally:
                del os.environ["WORKFLOWS_LOG"], os.environ["VOUCH_LOG"]
            self.assertEqual(code, 1)  # no runs: unproven, not a pass
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                bench.main(["bogus"])
            with self.assertRaises(FileNotFoundError), contextlib.redirect_stdout(io.StringIO()):
                bench.main(["shadow-stage", "nope", "--root", str(Path(td) / "none")])
        rows = bench_rows()[before:]
        self.assertEqual([(r["cmd"], r["outcome"], r["exit"]) for r in rows], [("report", "failed", 1), ("bogus", "usage", 2), ("shadow-stage", "error", 1)])
        self.assertEqual((rows[0]["batch"], rows[0]["gate"], rows[0]["runs"]), ("lg", "unproven", 0))
        self.assertTrue(all("utc" in r and "duration_ms" in r for r in rows))
        self.assertIn("FileNotFoundError", rows[2]["reason"])
        os.environ["VOUCH_BENCH_LOG"] = "/proc/nope/never/vouch-bench.jsonl"
        try:
            with tempfile.TemporaryDirectory() as td:
                self.assertEqual(call(["profile", td])[0], 0)  # an unwritable log never changes the result
        finally:
            os.environ["VOUCH_BENCH_LOG"] = os.path.join(_LOG_DIR.name, "vouch-bench.jsonl")

    def test_stage_and_run_log_their_counts(self):
        before = len(bench_rows())
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "a.md"
            src.write_text("A", encoding="utf-8")
            corpus = Path(td) / "corpus.json"
            corpus.write_text(json.dumps([{"name": "a", "source": str(src), "project": "/p"}]), encoding="utf-8")
            call(["stage", str(corpus), "--root", str(Path(td) / "root"), "--batch", "lc"])
        row = bench_rows()[before:][0]
        self.assertEqual((row["cmd"], row["batch"], row["staged"], row["outcome"]), ("stage", "lc", 1, "ok"))


if __name__ == "__main__":
    unittest.main()

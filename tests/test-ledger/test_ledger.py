"""test-ledger judge: the no-skip rule, row-file checks, list validation, and the CLI on scratch state.

Unit cases call dot_local/share/test-ledger/ledger.py. The CLI cases run dot_local/bin/executable_test-ledger as a
subprocess against a scratch XDG_STATE_HOME that holds fake kgate job output. These are not proof that the gate works
on a cluster: they cover the rules only.

    python3 -m unittest discover -s tests/test-ledger -v
"""

import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/test-ledger"))
import ledger  # noqa: E402

CLI = ROOT / "dot_local/bin/executable_test-ledger"
TODAY = datetime.date(2026, 12, 10)
PR = 1715


def rows_text(rows):
    """A row file as the hook writes it: one JSON line per row, then the totals line."""
    lines = [json.dumps(r) for r in rows]
    lines.append(json.dumps({"kind": "totals", "rows": len(rows)}))
    return "\n".join(lines) + "\n"


def row(test_id, result, reason=""):
    return {"test_id": test_id, "result": result, "reason": reason, "real_path": False}


def run_doc(jobs, pr=PR):
    return {"commit": "228d982f", "pr": pr, "suites": "all", "jobs": jobs}


def entry(slug="macos-only", tests=None, decision=None, ends="2027-03-31", skip_reason=None):
    e = {
        "slug": slug,
        "reason": "macOS only",
        "tests": tests or ["tests/mac/test_x.py::*"],
        "decision": decision or f"merge-gate:dotfiles#{PR}/{slug}",
        "ends": ends,
    }
    if skip_reason is not None:
        e["skip_reason"] = skip_reason
    return e


class ReadRows(unittest.TestCase):
    def test_totals_line_matches(self):
        rows = ledger.read_rows(rows_text([row("a::t", "passed")]), "f")
        self.assertEqual(len(rows), 1)

    def test_no_totals_line_is_refused(self):
        text = json.dumps(row("a::t", "passed")) + "\n"
        with self.assertRaisesRegex(ledger.Refused, "no totals line"):
            ledger.read_rows(text, "f")

    def test_count_mismatch_is_refused(self):
        text = json.dumps(row("a::t", "passed")) + "\n" + json.dumps({"kind": "totals", "rows": 2}) + "\n"
        with self.assertRaisesRegex(ledger.Refused, "1 row lines, totals line says 2"):
            ledger.read_rows(text, "f")

    def test_unknown_result_is_refused(self):
        text = rows_text([row("a::t", "maybe")])
        with self.assertRaisesRegex(ledger.Refused, "not a result row"):
            ledger.read_rows(text, "f")


class JudgeRule(unittest.TestCase):
    def judge(self, node_rows, entries=()):
        return ledger.judge(run_doc([]), node_rows, list(entries), TODAY)

    def test_skipped_on_one_node_passed_on_another_is_fine(self):
        out = self.judge({
            "n1": [row("a::t", "skipped", "no browser")],
            "n2": [row("a::t", "passed")],
        })
        self.assertTrue(out["pass"])
        self.assertEqual(out["not_run"], [])

    def test_skipped_on_every_node_and_unlisted_is_not_run(self):
        out = self.judge({
            "n1": [row("a::browser", "skipped", "no browser")],
            "n2": [row("a::browser", "skipped", "no browser")],
        })
        self.assertFalse(out["pass"])
        self.assertEqual([x["test_id"] for x in out["not_run"]], ["a::browser"])
        self.assertEqual(out["not_run"][0]["nodes"], ["n1", "n2"])
        self.assertEqual(out["not_run"][0]["reason"], "no browser")

    def test_test_with_no_row_is_never_judged(self):
        out = self.judge({"n1": [row("a::ran", "passed")]})
        self.assertTrue(out["pass"])
        self.assertEqual(out["counts"]["ran"], 1)

    def test_failed_only_fails_the_gate(self):
        out = self.judge({"n1": [row("a::broken", "failed", "boom")]})
        self.assertFalse(out["pass"])
        self.assertEqual(out["failed_tests"], ["a::broken"])
        self.assertEqual(out["not_run"], [])

    def test_failed_on_one_node_and_skipped_on_another_fails_the_gate(self):
        out = self.judge({
            "n1": [row("a::t", "failed", "boom")],
            "n2": [row("a::t", "skipped", "no browser")],
        })
        self.assertFalse(out["pass"])
        self.assertEqual(out["failed_tests"], ["a::t"])

    def test_list_entry_does_not_cover_a_failed_test(self):
        out = self.judge({"n1": [row("a::broken", "failed", "boom")]}, [entry(tests=["a::*"])])
        self.assertFalse(out["pass"])
        self.assertEqual(out["skipped_approved"], [])
        self.assertEqual(out["failed_tests"], ["a::broken"])

    def test_unrecorded_rows_count_as_not_run(self):
        out = self.judge({"n1": [row("a/t.js::(no junit output)", "unrecorded", "runner wrote no results")]})
        self.assertFalse(out["pass"])
        self.assertEqual(out["not_run"][0]["reason"], "runner wrote no results")

    def test_no_finished_node_with_rows_is_refused(self):
        with self.assertRaises(ledger.Refused):
            self.judge({"n1": [], "n2": []})


class ListEntries(unittest.TestCase):
    def test_valid_entry_covers_a_skipped_test_by_glob(self):
        out = ledger.judge(run_doc([]), {"n1": [row("tests/mac/test_x.py::T.m", "skipped", "macOS only")]},
                           [entry()], TODAY)
        self.assertTrue(out["pass"])
        self.assertEqual(out["skipped_approved"], [{"test_id": "tests/mac/test_x.py::T.m", "slug": "macos-only"}])

    def test_skip_reason_regex_must_match_the_skip(self):
        e = entry(skip_reason="macOS only")
        out = ledger.judge(run_doc([]), {"n1": [row("tests/mac/test_x.py::T.m", "skipped", "no browser")]},
                           [e], TODAY)
        self.assertFalse(out["pass"])
        self.assertEqual(len(out["not_run"]), 1)

    def test_decision_must_name_this_pr_and_this_slug(self):
        cases = {
            "other PR": entry(decision="merge-gate:dotfiles#9999/macos-only"),
            "other slug": entry(decision=f"merge-gate:dotfiles#{PR}/other"),
            "malformed": entry(decision="merge-question:x"),
            "missing": {k: v for k, v in entry().items() if k != "decision"},
        }
        for name, e in cases.items():
            with self.subTest(name):
                valid, invalid = ledger.check_entries([e], PR, TODAY)
                self.assertEqual(valid, [])
                self.assertEqual(len(invalid), 1)

    def test_expired_entry_is_refused_and_its_tests_are_not_run(self):
        e = entry(ends="2026-12-09")
        valid, invalid = ledger.check_entries([e], PR, TODAY)
        self.assertEqual(valid, [])
        self.assertIn("expired", invalid[0]["why"])
        out = ledger.judge(run_doc([]), {"n1": [row("tests/mac/test_x.py::T.m", "skipped", "macOS only")]},
                           [e], TODAY)
        self.assertFalse(out["pass"])
        self.assertEqual(len(out["not_run"]), 1)

    def test_entry_ending_today_is_still_valid(self):
        valid, invalid = ledger.check_entries([entry(ends="2026-12-10")], PR, TODAY)
        self.assertEqual(len(valid), 1)
        self.assertEqual(invalid, [])

    def test_bad_end_date_and_bad_regex_are_refused(self):
        valid, invalid = ledger.check_entries([entry(ends="2026-13-45")], PR, TODAY)
        self.assertEqual(valid, [])
        valid, invalid = ledger.check_entries([entry(skip_reason="(")], PR, TODAY)
        self.assertEqual(valid, [])
        self.assertIn("regex", invalid[0]["why"])


class DuplicateSlugs(unittest.TestCase):
    def test_a_later_copy_of_a_valid_slug_is_invalid(self):
        first = entry(tests=["tests/mac/a.py::*"])
        second = entry(tests=["tests/mac/b.py::*"])
        valid, invalid = ledger.check_entries([first, second], PR, TODAY)
        self.assertEqual([v["raw"] for v in valid], [first])
        self.assertEqual(len(invalid), 1)
        self.assertIn("duplicate slug", invalid[0]["why"])

    def test_a_valid_copy_after_an_invalid_copy_is_still_refused(self):
        expired = entry(ends="2026-12-10")
        valid_copy = entry()
        valid, invalid = ledger.check_entries([expired, valid_copy], PR, TODAY)
        self.assertEqual(valid, [])
        self.assertEqual(len(invalid), 2)
        self.assertIn("duplicate slug", invalid[1]["why"])

    def test_confirm_asks_about_the_entry_it_keeps_in_either_order(self):
        # A main entry and a diff entry share a slug. The duplicate is refused, so the other one must be the only ask.
        main = entry(tests=["tests/mac/a.py::*"])
        added = entry(tests=["tests/mac/b.py::*"])
        mains = {("macos-only", ledger.entry_hash(main))}
        cases = (([main, added], "reconfirm", main["tests"]),
                 ([added, main], "list-entry", added["tests"]))
        for order, kind, tests in cases:
            with self.subTest(first_tests=order[0]["tests"]):
                kept, asks, _unconfirmed = ledger.confirm_entries(
                    order, [], PR, "228d982f", "run-1", mains, TODAY, lambda sha: False)
                self.assertEqual(kept, [])
                self.assertEqual([(a["kind"], a["tests"]) for a in asks], [(kind, tests)])


class Commit(unittest.TestCase):
    def test_commit_line_counts_each_class(self):
        out = ledger.judge(run_doc([]), {
            "n1": [row("a::passes", "passed"), row("a::browser", "skipped", "no browser"),
                   row("a::broken", "failed", "boom")],
            "n2": [row("a::browser", "skipped", "no browser")],
        }, [], TODAY)
        self.assertEqual(out["commit_line"],
                         "test-ledger: run_id=unknown commit=228d982f suites=all nodes=2 nodes_missing=0 ran=3 failed=1 "
                         "skipped=1 skipped_approved=0 not_run_anywhere=1 silent_suites=unchecked list_size=0 "
                         "job_exit= wall_s=unknown ended_early=0")

    def test_commit_line_names_each_jobs_exit_and_timeouts(self):
        out = ledger.judge({"commit": "228d982f", "pr": PR, "suites": "all", "jobs": [
            {"node": "n1", "job_id": "j1", "state": "done", "exit": 1},
            {"node": "n2", "job_id": "j2", "state": "timeout", "exit": None},
        ]}, {"n1": [row("a::ok", "passed")]}, [], TODAY)
        self.assertTrue(out["commit_line"].endswith("job_exit=n1:1,n2:timeout wall_s=unknown ended_early=0"), out["commit_line"])

    def test_commit_line_names_silent_suites_and_wall_time_when_given(self):
        doc = run_doc([])
        doc["wall_s"] = 412
        out = ledger.judge(doc, {"n1": [row("a::ok", "passed")]}, [], TODAY, silent=["tests/b"])
        self.assertIn("silent_suites=1 ", out["commit_line"])
        self.assertTrue(out["commit_line"].endswith("wall_s=412 ended_early=0"), out["commit_line"])


class Cli(unittest.TestCase):
    """The CLI against scratch kgate output (XDG_STATE_HOME points at a temp folder)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.state))

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, job_id, text):
        folder = self.state / "kgate" / f"{job_id}.out" / "test-results"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "py-1.jsonl").write_text(text, encoding="utf-8")

    def write(self, name, doc_or_text):
        path = Path(self.tmp.name) / name
        path.write_text(doc_or_text if isinstance(doc_or_text, str) else json.dumps(doc_or_text), encoding="utf-8")
        return str(path)

    def judge(self, run_path, list_path=None, today="2026-12-10"):
        args = [sys.executable, str(CLI), "judge", "--run", run_path, "--today", today]
        if list_path:
            args += ["--list", list_path]
        proc = subprocess.run(args, capture_output=True, text=True, env=self.env, timeout=60)
        return proc.returncode, json.loads(proc.stdout)

    def test_full_run_passes_and_prints_commit_line(self):
        self.job("j1", rows_text([row("a::ok", "passed")]))
        self.job("j2", rows_text([row("a::ok", "skipped", "x")]))
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"},
                                              {"node": "n2", "job_id": "j2", "state": "done"}]))
        code, out = self.judge(run)
        self.assertEqual(code, 0)
        self.assertTrue(out["pass"])
        self.assertIn("nodes=2", out["commit_line"])

    def test_skipped_everywhere_fails_and_names_the_test(self):
        self.job("j1", rows_text([row("a::browser", "skipped", "no browser")]))
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"}]))
        code, out = self.judge(run)
        self.assertEqual(code, 1)
        self.assertEqual([x["test_id"] for x in out["not_run"]], ["a::browser"])

    def test_timed_out_node_is_dropped_whole_and_not_refused(self):
        self.job("j1", rows_text([row("a::ok", "passed")]))
        self.job("j2", "not a valid file\n")  # partial output from a killed job: must not be read
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"},
                                              {"node": "n2", "job_id": "j2", "state": "timeout"}]))
        code, out = self.judge(run)
        self.assertEqual(code, 0)
        self.assertEqual(out["nodes_missing"], ["n2"])

    def test_finished_node_with_short_file_is_refused(self):
        self.job("j1", json.dumps(row("a::ok", "passed")) + "\n" + json.dumps({"kind": "totals", "rows": 3}) + "\n")
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"}]))
        code, out = self.judge(run)
        self.assertEqual(code, 3)
        self.assertIn("refused", out)

    def test_no_finished_node_is_refused(self):
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "timeout"}]))
        code, out = self.judge(run)
        self.assertEqual(code, 3)

    def test_list_entry_with_wrong_pr_is_named_and_fails(self):
        self.job("j1", rows_text([row("tests/mac/test_x.py::T.m", "skipped", "macOS only")]))
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"}]))
        toml = self.write("list.toml", '[[entry]]\nslug = "macos-only"\nreason = "macOS only"\n'
                          'tests = ["tests/mac/*"]\ndecision = "merge-gate:dotfiles#9999/macos-only"\n'
                          'ends = "2027-03-31"\n')
        code, out = self.judge(run, toml)
        self.assertEqual(code, 1)
        self.assertIn("decision names PR 9999", out["invalid_entries"][0]["why"])
        self.assertEqual(len(out["not_run"]), 1)

    def test_valid_list_entry_covers_the_skip(self):
        self.job("j1", rows_text([row("tests/mac/test_x.py::T.m", "skipped", "macOS only")]))
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"}]))
        toml = self.write("list.toml", '[[entry]]\nslug = "macos-only"\nreason = "macOS only"\n'
                          'tests = ["tests/mac/*"]\ndecision = "merge-gate:dotfiles#1715/macos-only"\n'
                          'ends = "2027-03-31"\n')
        code, out = self.judge(run, toml)
        self.assertEqual(code, 0)
        self.assertEqual(out["counts"]["skipped_approved"], 1)

    def test_shipped_empty_list_parses(self):
        self.job("j1", rows_text([row("a::ok", "passed")]))
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"}]))
        code, out = self.judge(run, str(ROOT / "tests/no-skip-approved.toml"))
        self.assertEqual(code, 0)
        self.assertEqual(out["counts"]["list_size"], 0)

    def test_list_file_that_does_not_parse_is_refused(self):
        self.job("j1", rows_text([row("a::ok", "passed")]))
        run = self.write("run.json", run_doc([{"node": "n1", "job_id": "j1", "state": "done"}]))
        toml = self.write("list.toml", "[[entry\nslug =")
        code, out = self.judge(run, toml)
        self.assertEqual(code, 3)
        self.assertIn("cannot be read", out["refused"])


class ScratchCli(unittest.TestCase):
    """Scratch kgate output for the gate and explain subcommands (same layout as Cli)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.state))

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, job_id, text):
        folder = self.state / "kgate" / f"{job_id}.out" / "test-results"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "py-1.jsonl").write_text(text, encoding="utf-8")

    def write(self, name, doc_or_text):
        path = Path(self.tmp.name) / name
        path.write_text(doc_or_text if isinstance(doc_or_text, str) else json.dumps(doc_or_text), encoding="utf-8")
        return str(path)

    def cli(self, *args):
        proc = subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True,
                              env=self.env, timeout=60)
        return proc.returncode, json.loads(proc.stdout)

    def run_file(self, suites, jobs):
        return self.write("run.json", {"commit": "228d982f", "pr": PR, "suites": suites, "jobs": jobs})


class Gate(ScratchCli):
    def test_selective_run_that_passes_is_certified_only_as_a_judgement(self):
        self.job("j1", rows_text([row("tests/a/test_x.py::T.ok", "passed")]))
        run = self.run_file(["tests/a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.cli("gate", "--run", run, "--today", "2026-12-10")
        self.assertEqual(code, 0)
        self.assertEqual(out["gate"], "selective run: no status is posted")

    def test_selective_run_with_an_unapproved_skip_exits_1(self):
        self.job("j1", rows_text([row("tests/a/test_x.py::T.browser", "skipped", "no browser")]))
        run = self.run_file(["tests/a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.cli("gate", "--run", run, "--today", "2026-12-10")
        self.assertEqual(code, 1)
        self.assertEqual(out["gate"], "blocked")
        self.assertEqual([x["test_id"] for x in out["not_run"]], ["tests/a/test_x.py::T.browser"])

    def test_full_run_is_refused_even_when_the_judgement_passes(self):
        # Nothing may certify a full run yet: suite-scope is not built, and this run file has no run_list, so the
        # silent-suite check cannot run either. The status post is built (post_status) and is not in this list.
        self.job("j1", rows_text([row("a::ok", "passed")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.cli("gate", "--run", run, "--today", "2026-12-10")
        self.assertEqual(code, 3)
        self.assertIn("full run", out["refused"])
        self.assertEqual(len(out["missing"]), 3)
        self.assertIn("suite-scope check", " ".join(out["missing"]))
        self.assertNotIn("no-skip/passed", " ".join(out["missing"]))
        self.assertIn("real-path check: the run file has no merge_base", " ".join(out["missing"]))

    def test_full_run_with_an_unapproved_skip_exits_1(self):
        self.job("j1", rows_text([row("a::browser", "skipped", "no browser")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.cli("gate", "--run", run, "--today", "2026-12-10")
        self.assertEqual(code, 1)

    def test_missing_suites_field_is_treated_as_a_full_run(self):
        self.job("j1", rows_text([row("a::ok", "passed")]))
        run = self.write("run.json", {"commit": "228d982f", "pr": PR,
                                      "jobs": [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}]})
        code, out = self.cli("gate", "--run", run, "--today", "2026-12-10")
        self.assertEqual(code, 3)

    def test_selective_run_with_a_failed_test_exits_1_and_says_what_to_do(self):
        self.job("j1", rows_text([row("tests/a/test_x.py::T.broken", "failed", "boom")]))
        run = self.run_file(["tests/a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.cli("gate", "--run", run, "--today", "2026-12-10")
        self.assertEqual(code, 1)
        self.assertEqual(out["failed_tests"], ["tests/a/test_x.py::T.broken"])
        self.assertIn("failed on a cluster node", out["guidance"])

    def test_list_entry_with_no_decision_refuses_a_passing_run(self):
        self.job("j1", rows_text([row("tests/a/test_x.py::T.ok", "passed")]))
        run = self.run_file(["tests/a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        toml = self.write("list.toml", '[[entry]]\nslug = "macos-only"\nreason = "macOS only"\n'
                          'tests = ["tests/mac/*"]\nends = "2027-03-31"\n')
        code, out = self.cli("gate", "--run", run, "--list", toml, "--today", "2026-12-10")
        self.assertEqual(code, 1)
        self.assertEqual(out["gate"], "blocked")
        self.assertEqual(out["invalid_entries"][0]["slug"], "macos-only")
        self.assertIn("decision", out["invalid_entries"][0]["why"])

    def test_expired_list_entry_refuses_a_passing_run(self):
        self.job("j1", rows_text([row("tests/a/test_x.py::T.ok", "passed")]))
        run = self.run_file(["tests/a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        toml = self.write("list.toml", '[[entry]]\nslug = "macos-only"\nreason = "macOS only"\n'
                          'tests = ["tests/mac/*"]\ndecision = "merge-gate:dotfiles#1715/macos-only"\n'
                          'ends = "2026-12-09"\n')
        code, out = self.cli("gate", "--run", run, "--list", toml, "--today", "2026-12-10")
        self.assertEqual(code, 1)
        self.assertIn("expired 2026-12-09", out["invalid_entries"][0]["why"])

    def test_gate_refuses_proposed_as_covering(self):
        self.job("j1", rows_text([row("a::ok", "passed")]))
        run = self.run_file(["a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        proc = subprocess.run([sys.executable, str(CLI), "gate", "--run", run, "--proposed-as-covering"],
                              capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(proc.returncode, 2, proc.stdout)


class JudgeLabel(ScratchCli):
    """judge takes --proposed-as-covering as a label only; the result is the same with or without it."""

    def test_flag_labels_the_output_and_changes_no_result(self):
        self.job("j1", rows_text([row("a::browser", "skipped", "no browser")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code_plain, plain = self.cli("judge", "--run", run, "--today", "2026-12-10")
        code_flag, flagged = self.cli("judge", "--run", run, "--proposed-as-covering", "--today", "2026-12-10")
        self.assertEqual((code_plain, code_flag), (1, 1))
        self.assertFalse(plain["proposed_as_covering"])
        self.assertTrue(flagged["proposed_as_covering"])
        self.assertEqual(flagged["not_run"], plain["not_run"])
        self.assertEqual(flagged["commit_line"], plain["commit_line"])


class Explain(ScratchCli):
    def test_rows_per_node_and_the_verdict(self):
        self.job("j1", rows_text([row("a::browser", "skipped", "no browser")]))
        self.job("j2", rows_text([row("a::browser", "passed")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0},
                                    {"node": "n2", "job_id": "j2", "state": "done", "exit": 0}])
        code, out = self.cli("explain", "--run", run, "a::browser", "--today", "2026-12-10")
        self.assertEqual(code, 0)
        self.assertEqual(out["rows"], [{"node": "n1", "result": "skipped", "reason": "no browser"},
                                       {"node": "n2", "result": "passed", "reason": ""}])
        self.assertIn("passed on some node", out["verdict"])

    def test_skipped_everywhere_and_no_entry_covers_it(self):
        self.job("j1", rows_text([row("a::browser", "skipped", "no browser")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        _code, out = self.cli("explain", "--run", run, "a::browser", "--today", "2026-12-10")
        self.assertIn("not run", out["verdict"])

    def test_entry_that_covers_is_named_as_covering(self):
        self.job("j1", rows_text([row("tests/mac/test_x.py::T.m", "skipped", "macOS only")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        toml = self.write("list.toml", '[[entry]]\nslug = "macos-only"\nreason = "macOS only"\n'
                          'tests = ["tests/mac/*"]\ndecision = "merge-gate:dotfiles#1715/macos-only"\n'
                          'ends = "2027-03-31"\n')
        _code, out = self.cli("explain", "--run", run, "tests/mac/test_x.py::T.m", "--list", toml,
                              "--today", "2026-12-10")
        self.assertIn("covered by macos-only", out["verdict"])
        self.assertEqual(out["entries"], [{"slug": "macos-only", "covers": True, "why": "covers"}])

    def test_entry_whose_glob_misses_and_invalid_entry_are_both_named(self):
        self.job("j1", rows_text([row("tests/mac/test_x.py::T.m", "skipped", "macOS only")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        toml = self.write("list.toml", '[[entry]]\nslug = "linux-only"\nreason = "x"\n'
                          'tests = ["tests/linux/*"]\ndecision = "merge-gate:dotfiles#1715/linux-only"\n'
                          'ends = "2027-03-31"\n'
                          '[[entry]]\nslug = "macos-only"\nreason = "x"\ntests = ["tests/mac/*"]\n'
                          'decision = "merge-gate:dotfiles#9999/macos-only"\nends = "2027-03-31"\n')
        _code, out = self.cli("explain", "--run", run, "tests/mac/test_x.py::T.m", "--list", toml,
                              "--today", "2026-12-10")
        self.assertIn({"slug": "linux-only", "covers": False, "why": "no tests glob matches this id"}, out["entries"])
        self.assertIn("decision names PR 9999", " ".join(e["why"] for e in out["entries"]))

    def test_test_with_no_rows_is_not_judged(self):
        self.job("j1", rows_text([row("a::ok", "passed")]))
        run = self.run_file("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        _code, out = self.cli("explain", "--run", run, "a::never_collected", "--today", "2026-12-10")
        self.assertEqual(out["verdict"], "no rows: not judged")


class EndedEarly(unittest.TestCase):
    """A row file that starts with a start line and has no totals line: the process ended part-way (os._exit, SIGKILL).
    It is read, its started-but-unrecorded test gets an unrecorded row, and the judge fails the run whatever else says."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def write(self, objs, name="py-1-1.jsonl"):
        (self.folder / name).write_text("".join(json.dumps(o) + "\n" for o in objs), encoding="utf-8")

    def test_start_line_and_no_totals_is_ended_early_not_refused(self):
        self.write([{"kind": "start", "pid": 1}, {"kind": "started", "test_id": "a::t"}, row("a::t", "passed")])
        rows = ledger.read_job_rows(str(self.folder))
        self.assertEqual([r["test_id"] for r in rows], ["a::t"])
        self.assertEqual(rows.ended_early, [{"file": "py-1-1.jsonl", "pid": 1, "last_test": "between tests"}])

    def test_a_started_test_with_no_row_gets_an_unrecorded_row(self):
        self.write([{"kind": "start", "pid": 1}, {"kind": "started", "test_id": "a::t"}, row("a::t", "passed"),
                    {"kind": "started", "test_id": "a::u"}])
        rows = ledger.read_job_rows(str(self.folder))
        self.assertEqual([(r["test_id"], r["result"]) for r in rows], [("a::t", "passed"), ("a::u", "unrecorded")])
        self.assertEqual(rows.ended_early[0]["last_test"], "a::u")

    def test_a_start_line_with_a_count_mismatch_is_still_refused(self):
        self.write([{"kind": "start", "pid": 1}, row("a::t", "passed"), {"kind": "totals", "rows": 2}])
        with self.assertRaisesRegex(ledger.Refused, "1 row lines, totals line says 2"):
            ledger.read_job_rows(str(self.folder))

    def test_no_start_line_and_no_totals_is_still_refused(self):
        self.write([row("a::t", "passed")])
        with self.assertRaisesRegex(ledger.Refused, "no totals line"):
            ledger.read_job_rows(str(self.folder))

    def test_ended_early_fails_even_when_another_node_passed_the_test(self):
        ended = Path(self.tmp.name, "n1")
        ended.mkdir()
        (ended / "py-1-1.jsonl").write_text("".join(json.dumps(o) + "\n" for o in [
            {"kind": "start", "pid": 1}, {"kind": "started", "test_id": "a::t"}]), encoding="utf-8")
        out = ledger.judge(run_doc([]), {"n1": ledger.read_job_rows(str(ended)),
                                         "n2": [row("a::t", "passed")]}, [], TODAY)
        self.assertFalse(out["pass"])
        self.assertEqual(out["ended_early"], [{"node": "n1", "file": "py-1-1.jsonl", "pid": 1, "last_test": "a::t"}])

    def test_ended_early_fails_even_when_a_list_entry_covers_the_test(self):
        ended = Path(self.tmp.name, "n1")
        ended.mkdir()
        (ended / "py-1-1.jsonl").write_text("".join(json.dumps(o) + "\n" for o in [
            {"kind": "start", "pid": 1}, {"kind": "started", "test_id": "tests/mac/test_x.py::T.m"}]), encoding="utf-8")
        out = ledger.judge(run_doc([]), {"n1": ledger.read_job_rows(str(ended))}, [entry()], TODAY)
        self.assertFalse(out["pass"])
        self.assertEqual(len(out["ended_early"]), 1)


class EndedEarlyCli(ScratchCli):
    """The judge subcommand on a run whose row file ended early: one JSON object on stdout, the ended_early field, and the plain-words
    line in guidance (the JSON field, not stdout text)."""

    def test_judge_names_the_ended_early_file_in_json_only(self):
        self.job("j1", json.dumps({"kind": "start", "pid": 7}) + "\n" + json.dumps({"kind": "started", "test_id": "tests/a/test_x.py::T.ok"}) + "\n")
        run = self.run_file(["tests/a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.cli("judge", "--run", run, "--today", "2026-12-10")
        self.assertEqual(code, 1)
        self.assertFalse(out["pass"])
        self.assertEqual(out["ended_early"], [{"node": "n1", "file": "py-1.jsonl", "pid": 7, "last_test": "tests/a/test_x.py::T.ok"}])
        self.assertIn("ended early: py-1.jsonl pid 7 last test tests/a/test_x.py::T.ok", out["guidance"])


if __name__ == "__main__":
    unittest.main()

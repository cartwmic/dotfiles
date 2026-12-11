"""test-ledger approval records and the silent-suite check: unit cases on ledger.py, and gate on scratch state.

Approval records are the only way an approved-list entry counts (design 6). The records are written by merge-gate, not
here; these cases use records built by hand, so they prove the rule, not the live ruling.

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
HEAD = "228d982f"
RUN = "run-abc"


def entry(slug="macos-only", pr=PR, ends="2027-01-31", tests=("tests/a/test_x.py::*",), reason="macOS only"):
    return {"slug": slug, "reason": reason, "tests": list(tests), "ends": ends,
            "decision": f"merge-gate:dotfiles#{pr}/{slug}"}


def record(**fields):
    return fields


def digest(raw):
    return ledger.entry_hash(raw)


def load_cli():
    """The CLI has no .py suffix, so load it as a module to reach merged_on_main."""
    import importlib.machinery
    loader = importlib.machinery.SourceFileLoader("test_ledger_cli", str(CLI))
    return loader.load_module()


class MergedOnMain(unittest.TestCase):
    """The CLI's git check for list-merged commits: a real scratch repository, no mocks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.git("init", "-q")
        self.first = self.commit("first")
        self.second = self.commit("second")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        out = subprocess.run(["git", "-C", self.repo, "-c", "user.name=scratch", "-c", "user.email=scratch@example.invalid",
                              *args], capture_output=True, text=True, check=True)
        return out.stdout.strip()

    def commit(self, message):
        path = os.path.join(self.repo, "f.txt")
        with open(path, "a", encoding="utf-8") as f:
            f.write(message + "\n")
        self.git("add", "f.txt")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def test_ancestor_of_the_merge_base_is_on_main(self):
        cli = load_cli()
        check = cli.merged_on_main({"merge_base": self.second}, self.repo)
        self.assertTrue(check(self.first))
        self.assertTrue(check(self.second))

    def test_a_commit_after_the_merge_base_is_not_on_main(self):
        cli = load_cli()
        third = self.commit("third")
        check = cli.merged_on_main({"merge_base": self.second}, self.repo)
        self.assertFalse(check(third))

    def test_no_merge_base_fails_closed(self):
        cli = load_cli()
        self.assertFalse(cli.merged_on_main({}, self.repo)(self.first))

    def test_malformed_or_unknown_shas_fail_closed(self):
        cli = load_cli()
        check = cli.merged_on_main({"merge_base": self.second}, self.repo)
        self.assertFalse(check("--all"))
        self.assertFalse(check("0" * 40))


class EntryHash(unittest.TestCase):
    def test_hash_changes_when_a_judged_field_changes(self):
        self.assertNotEqual(digest(entry()), digest(entry(tests=("tests/b/*",))))
        self.assertEqual(digest(entry()), digest(entry()))

    def test_hash_ignores_the_decision_and_slug(self):
        self.assertEqual(digest(entry(slug="a")), digest(dict(entry(slug="b"), decision=entry()["decision"])))


def never_asked(sha):
    raise AssertionError(f"merged_on_main was asked about {sha}, but no list-merged record is involved")


def on_main(sha):
    return True


class InDiffEntries(unittest.TestCase):
    def confirm(self, raw_entries, approvals, mains=frozenset(), pr=PR, run_id=RUN, head=HEAD):
        return ledger.confirm_entries(raw_entries, approvals, pr, head, run_id, mains, TODAY, never_asked)

    def list_entry(self, raw, **over):
        fields = dict(kind="list-entry", pr=PR, head=HEAD, run=RUN, slug=raw["slug"], entry_hash=digest(raw),
                      choice="approve", ts="2026-12-10T00:00:00Z")
        fields.update(over)
        return record(**fields)

    def test_entry_in_the_diff_with_no_record_does_not_count_and_is_asked(self):
        raw = entry()
        kept, asks, unconfirmed = self.confirm([raw], [])
        self.assertEqual(kept, [])
        self.assertEqual([a["kind"] for a in asks], ["list-entry"])
        self.assertEqual([u["slug"] for u in unconfirmed], ["macos-only"])

    def test_entry_in_the_diff_with_its_record_counts_and_is_still_asked(self):
        raw = entry()
        kept, asks, unconfirmed = self.confirm([raw], [self.list_entry(raw)])
        self.assertEqual(kept, [raw])
        self.assertEqual(len(asks), 1)
        self.assertEqual(unconfirmed, [])

    def test_record_from_an_earlier_run_does_not_count(self):
        raw = entry()
        kept, _asks, _u = self.confirm([raw], [self.list_entry(raw, run="run-old")])
        self.assertEqual(kept, [])

    def test_record_for_another_pr_does_not_count(self):
        raw = entry()
        kept, _asks, _u = self.confirm([raw], [self.list_entry(raw, pr=1700)])
        self.assertEqual(kept, [])

    def test_record_with_a_different_hash_does_not_count(self):
        raw = entry()
        kept, _asks, _u = self.confirm([raw], [self.list_entry(raw, entry_hash="0" * 64)])
        self.assertEqual(kept, [])

    def test_record_for_another_head_does_not_count(self):
        # Design 6a: the record must name this run's head, so a later push of the same PR needs a new answer.
        raw = entry()
        kept, asks, _u = self.confirm([raw], [self.list_entry(raw, head="cccc3333")])
        self.assertEqual(kept, [])
        self.assertEqual([a["kind"] for a in asks], ["list-entry"])

    def test_run_without_a_head_never_matches(self):
        raw = entry()
        kept, _asks, _u = self.confirm([raw], [self.list_entry(raw)], head=None)
        self.assertEqual(kept, [])

    def test_missing_run_id_never_matches(self):
        raw = entry()
        kept, _asks, _u = self.confirm([raw], [self.list_entry(raw)], run_id=None)
        self.assertEqual(kept, [])

    def test_entry_whose_decision_names_another_pr_is_invalid_and_not_asked(self):
        raw = entry(pr=1700)
        kept, asks, unconfirmed = self.confirm([raw], [self.list_entry(raw)])
        self.assertEqual(kept, [])
        self.assertEqual(asks, [])
        self.assertEqual(unconfirmed, [])


class MainEntries(unittest.TestCase):
    """An entry unchanged from the merge-base list. Its decision names the PR that first added it."""

    def setUp(self):
        self.raw = entry(pr=1600, slug="old-group")
        self.mains = {("old-group", digest(self.raw))}
        self.earlier = {"kind": "list-entry", "pr": 1600, "head": "aaaa1111", "run": "run-x", "slug": "old-group",
                        "entry_hash": digest(self.raw), "choice": "approve", "ts": "t"}
        self.merged = {"kind": "list-merged", "pr": 1600, "head": "aaaa1111", "merge_commit": "bbbb2222", "ts": "t"}

    def confirm(self, approvals, merged_on_main=on_main):
        return ledger.confirm_entries([self.raw], approvals, PR, HEAD, RUN, self.mains, TODAY, merged_on_main)

    def test_list_merged_commit_not_on_main_does_not_count(self):
        # The merge_commit must be an ancestor of the run's merge base; if git says no, the entry stays unconfirmed.
        kept, asks, unconfirmed = self.confirm([self.earlier, self.merged], merged_on_main=lambda sha: False)
        self.assertEqual(kept, [])
        self.assertEqual([a["kind"] for a in asks], ["reconfirm"])
        self.assertIn("approval record missing", unconfirmed[0]["why"])

    def test_on_main_check_is_asked_about_the_merge_commit(self):
        asked = []

        def record_ask(sha):
            asked.append(sha)
            return True
        self.confirm([self.earlier, self.merged], merged_on_main=record_ask)
        self.assertEqual(asked, ["bbbb2222"])

    def test_list_entry_plus_list_merged_counts_without_an_ask(self):
        kept, asks, unconfirmed = self.confirm([self.earlier, self.merged])
        self.assertEqual(kept, [self.raw])
        self.assertEqual(asks, [])
        self.assertEqual(unconfirmed, [])

    def test_squash_merged_entry_is_valid_though_its_head_is_not_on_main(self):
        # The approved head aaaa1111 is not named as an ancestor of anything here; only the records are read.
        kept, _asks, _u = self.confirm([self.earlier, self.merged])
        self.assertEqual(len(kept), 1)

    def test_list_entry_without_list_merged_is_unconfirmed_and_asked_as_reconfirm(self):
        kept, asks, unconfirmed = self.confirm([self.earlier])
        self.assertEqual(kept, [])
        self.assertEqual([a["kind"] for a in asks], ["reconfirm"])
        self.assertIn("approval record missing", unconfirmed[0]["why"])

    def test_list_merged_for_another_head_does_not_count(self):
        kept, _asks, _u = self.confirm([self.earlier, dict(self.merged, head="cccc3333")])
        self.assertEqual(kept, [])

    def test_reconfirm_record_counts_on_a_later_run(self):
        reconfirm = {"kind": "reconfirm", "slug": "old-group", "entry_hash": digest(self.raw), "pr": 1800,
                     "head": "dddd4444", "run": "run-later", "choice": "approve", "ts": "t"}
        kept, asks, unconfirmed = self.confirm([reconfirm])
        self.assertEqual(kept, [self.raw])
        self.assertEqual(asks, [])
        self.assertEqual(unconfirmed, [])

    def test_reconfirm_with_a_different_hash_does_not_count(self):
        reconfirm = {"kind": "reconfirm", "slug": "old-group", "entry_hash": "0" * 64, "choice": "approve"}
        kept, _asks, _u = self.confirm([reconfirm])
        self.assertEqual(kept, [])

    def test_expired_main_entry_with_a_reconfirm_is_still_refused(self):
        expired = entry(pr=1600, slug="old-group", ends="2026-12-01")
        mains = {("old-group", digest(expired))}
        reconfirm = {"kind": "reconfirm", "slug": "old-group", "entry_hash": digest(expired), "choice": "approve"}
        kept, asks, _u = ledger.confirm_entries([expired], [reconfirm], PR, HEAD, RUN, mains, TODAY, on_main)
        self.assertEqual(kept, [])
        self.assertEqual(asks, [])

    def test_main_keys_marks_only_entries_unchanged_from_the_base(self):
        changed = entry(pr=1600, slug="old-group", tests=("tests/z/*",))
        self.assertEqual(ledger.main_keys([changed], [self.raw]), set())
        self.assertEqual(ledger.main_keys([self.raw], [self.raw]), self.mains)


class ApprovalsFile(unittest.TestCase):
    def test_a_line_that_is_not_json_is_refused(self):
        with self.assertRaises(ledger.Refused):
            ledger.read_approvals('{"kind": "list-entry"}\nnot json\n', "f")

    def test_a_line_without_a_kind_is_refused(self):
        with self.assertRaises(ledger.Refused):
            ledger.read_approvals('{"pr": 1}\n', "f")

    def test_blank_lines_are_skipped(self):
        self.assertEqual(len(ledger.read_approvals('\n{"kind": "reconfirm"}\n\n', "f")), 1)


class SilentSuites(unittest.TestCase):
    def rows(self, *paths):
        return {"n1": [{"test_id": f"{p}::T.x", "result": "passed", "reason": ""} for p in paths]}

    def test_suite_with_rows_is_not_silent(self):
        self.assertEqual(ledger.silent_suites(["tests/kgate"], self.rows("tests/kgate/test_k.py")), [])

    def test_suite_with_no_rows_is_silent(self):
        self.assertEqual(ledger.silent_suites(["tests/kgate"], self.rows("tests/other/test_o.py")), ["tests/kgate"])

    def test_a_run_list_pair_is_judged_and_a_silent_pair_names_its_folder(self):
        self.assertEqual(ledger.silent_suites([["tests/quiet", "test*.py"], ["tests/kgate", "test*.py"]],
                                              self.rows("tests/kgate/test_k.py")), ["tests/quiet"])

    def test_a_job_is_missing_for_any_state_but_done(self):
        for state in ("timeout", "not_scheduled", "unavailable"):
            self.assertTrue(ledger.is_missing({"state": state}), state)
        self.assertFalse(ledger.is_missing({"state": "done"}))
        self.assertFalse(ledger.is_missing({}))

    def test_a_folder_named_as_a_prefix_does_not_cover_a_suite(self):
        self.assertEqual(ledger.silent_suites(["tests/kgate"], self.rows("tests/kgate2/test_k.py")), ["tests/kgate"])

    def test_trailing_slash_on_the_run_list_is_the_same_suite(self):
        self.assertEqual(ledger.silent_suites(["tests/kgate/"], self.rows("tests/kgate/test_k.py")), [])


class GateCli(unittest.TestCase):
    """gate on scratch state: a real approvals file and a real run file, through the CLI."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.state))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def job(self, job_id, rows):
        folder = self.state / "kgate" / f"{job_id}.out" / "test-results"
        folder.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"test_id": t, "result": r, "reason": "", "real_path": False}) for t, r in rows]
        lines.append(json.dumps({"kind": "totals", "rows": len(rows)}))
        (folder / "py-1.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def gate(self, run_doc, list_text=None, approvals_text=""):
        run = self.write("run.json", json.dumps(run_doc))
        args = [sys.executable, str(CLI), "gate", "--run", run, "--today", "2026-12-10",
                "--approvals", self.write("approvals.jsonl", approvals_text)]
        if list_text is not None:
            args += ["--list", self.write("list.toml", list_text)]
        proc = subprocess.run(args, capture_output=True, text=True, env=self.env, timeout=60)
        return proc.returncode, json.loads(proc.stdout)

    def run_doc(self, suites, jobs, run_list=None):
        doc = {"commit": HEAD, "pr": PR, "run_id": RUN, "suites": suites, "jobs": jobs}
        if run_list is not None:
            doc["run_list"] = run_list
        return doc

    LIST = (
        '[[entry]]\nslug = "macos-only"\nreason = "macOS only"\ntests = ["tests/a/test_x.py::*"]\n'
        'decision = "merge-gate:dotfiles#1715/macos-only"\nends = "2027-01-31"\n'
    )

    def test_skip_covered_by_an_in_diff_entry_without_a_record_exits_1(self):
        self.job("j1", [("tests/a/test_x.py::T.x", "skipped")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.gate(doc, list_text=self.LIST, approvals_text="")
        self.assertEqual(code, 1)
        self.assertEqual([x["test_id"] for x in out["not_run"]], ["tests/a/test_x.py::T.x"])
        self.assertEqual([a["kind"] for a in out["asks"]], ["list-entry"])

    def test_skip_covered_by_an_in_diff_entry_with_its_record_passes_selective_run(self):
        self.job("j1", [("tests/a/test_x.py::T.x", "skipped")])
        doc = self.run_doc(["tests/a"], [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        approval = {"kind": "list-entry", "pr": PR, "head": HEAD, "run": RUN, "slug": "macos-only",
                    "entry_hash": digest(entry(tests=("tests/a/test_x.py::*",), reason="macOS only")),
                    "choice": "approve", "ts": "t"}
        code, out = self.gate(doc, list_text=self.LIST, approvals_text=json.dumps(approval) + "\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["not_run"], [])

    def test_full_run_with_a_silent_suite_exits_1_and_names_it(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "passed")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}],
                           run_list=["tests/kgate", "tests/quiet"])
        code, out = self.gate(doc)
        self.assertEqual(code, 1)
        self.assertEqual(out["silent_suites"], ["tests/quiet"])

    def test_full_run_with_every_suite_recording_still_exits_3_for_the_unbuilt_checks(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "passed")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}],
                           run_list=["tests/kgate"])
        code, out = self.gate(doc)
        self.assertEqual(code, 3)
        self.assertEqual(len(out["missing"]), 2)
        self.assertNotIn("no-skip/passed", " ".join(out["missing"]))
        self.assertIn("suite-scope check", " ".join(out["missing"]))
        self.assertIn("real-path check: the run file has no merge_base", " ".join(out["missing"]))
        self.assertNotIn("silent", " ".join(out["missing"]))

    def test_each_decision_appends_one_workflows_row_with_the_run_id(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "passed")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}], run_list=["tests/kgate"])
        doc["pr"] = None
        doc["wall_s"] = 12.5
        code, _out = self.gate(doc)
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in (self.state / "agent-ops" / "workflows.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["action"], "no-skip-gate")
        self.assertEqual(row["run_id"], RUN)
        self.assertEqual(row["caller"], "cli")
        self.assertEqual(row["head"], HEAD)
        self.assertEqual(row["outcome"], "pass")
        self.assertEqual(row["run_wall_s"], 12.5)
        self.assertEqual(row["not_run"], 0)
        self.assertEqual(row["tests"], [])
        self.assertEqual(row["nodes_done"], 1)
        self.assertEqual(row["nodes_missing"], [])
        self.assertIn("run_id=" + RUN, row["commit_line"])
        self.assertIsInstance(row["duration_ms"], int)
        self.assertIn("ts", row)
        self.assertIn("list_size", row)

    def test_the_commit_line_is_written_into_the_run_file_on_disk_after_gate(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "passed")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}], run_list=["tests/kgate"])
        doc["pr"] = None
        code, out = self.gate(doc)
        self.assertEqual(code, 0)
        on_disk = json.loads((Path(self.tmp.name) / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["commit_line"], out["commit_line"])
        self.assertIn("run_id=" + RUN, on_disk["commit_line"])

    def test_full_run_with_no_pr_that_passes_posts_nothing_and_exits_0(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "passed")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}], run_list=["tests/kgate"])
        doc["pr"] = None
        gh_log = Path(self.tmp.name) / "gh.log"
        fake = Path(self.tmp.name) / "gh"
        fake.write_text('#!/bin/sh\necho "$*" >> "%s"\n' % gh_log, encoding="utf-8")
        fake.chmod(0o755)
        self.env = dict(self.env, NOSKIP_GH=str(fake))
        code, out = self.gate(doc)
        self.assertEqual(code, 0)
        self.assertEqual(out["no_skip_status"], "not posted (run has no PR)")
        self.assertIn("run_id=" + RUN, out["commit_line"])
        self.assertFalse(gh_log.exists(), "a pr:null pass must make no gh call")

    def test_failing_full_run_with_no_pr_prints_the_line_exits_1_and_calls_no_gh(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "skipped")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}], run_list=["tests/kgate"])
        doc["pr"] = None
        gh_log = Path(self.tmp.name) / "gh.log"
        fake = Path(self.tmp.name) / "gh"
        fake.write_text('#!/bin/sh\necho "$*" >> "%s"\n' % gh_log, encoding="utf-8")
        fake.chmod(0o755)
        self.env = dict(self.env, NOSKIP_GH=str(fake))
        run = self.write("run.json", json.dumps(doc))
        proc = subprocess.run([sys.executable, str(CLI), "gate", "--run", run, "--today", "2026-12-10",
                               "--approvals", self.write("approvals.jsonl", "")],
                              capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no-skip-status: not posted (run has no PR)", proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["gate"], "blocked")
        self.assertFalse(gh_log.exists())

    def test_full_run_with_no_pr_and_a_silent_suite_still_exits_1(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "passed")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}], run_list=["tests/kgate", "tests/quiet"])
        doc["pr"] = None
        code, out = self.gate(doc)
        self.assertEqual(code, 1)
        self.assertEqual(out["silent_suites"], ["tests/quiet"])

    def test_full_run_without_run_list_is_refused_and_says_so(self):
        self.job("j1", [("tests/kgate/test_k.py::T.x", "passed")])
        doc = self.run_doc("all", [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}])
        code, out = self.gate(doc)
        self.assertEqual(code, 3)
        self.assertIn("run_list", " ".join(out["missing"]))


class PostStatus(unittest.TestCase):
    """post_status with a fake gh on PATH-free NOSKIP_GH: the calls it makes are logged and checked, no network."""

    def setUp(self):
        import contextlib
        import io
        self.contextlib, self.io = contextlib, io
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.log = self.dir / "gh.log"
        self.fake = self.dir / "gh"
        self.fake.write_text(
            "#!/bin/sh\n"
            "echo \"$*\" >> \"$FAKE_GH_LOG\"\n"
            "case \"$*\" in\n"
            "  *pulls*) echo \"$FAKE_GH_HEAD\" ;;\n"
            "  *statuses*) echo 4242 ;;\n"
            "esac\n", encoding="utf-8")
        self.fake.chmod(0o755)
        self.cli = load_cli()
        self.saved = {k: os.environ.get(k) for k in ("NOSKIP_GH", "FAKE_GH_LOG", "FAKE_GH_HEAD")}
        os.environ.update(NOSKIP_GH=str(self.fake), FAKE_GH_LOG=str(self.log), FAKE_GH_HEAD=HEAD)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def post(self, head_now=HEAD, entries=(), approved=()):
        os.environ["FAKE_GH_HEAD"] = head_now
        args = type("A", (), {"cmd": "gate", "caller": "cli"})()
        run = {"commit": HEAD, "pr": PR, "run_id": RUN}
        result = {"skipped_approved": [{"test_id": "t", "slug": s} for s in approved], "commit_line": ""}
        with self.contextlib.redirect_stdout(self.io.StringIO()) as out, \
                self.contextlib.redirect_stderr(self.io.StringIO()) as err:
            code = self.cli.post_status(args, run, result, list(entries))
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return code, out.getvalue(), err.getvalue(), calls

    def test_passing_full_run_posts_no_skip_passed_with_the_earliest_relied_on_end(self):
        entries = [{"slug": "a", "ends": "2027-03-01"}, {"slug": "b", "ends": "2027-01-31"}, {"slug": "c", "ends": "2027-02-01"}]
        code, _out, err, calls = self.post(entries=entries, approved=("a", "b"))
        self.assertEqual(code, 0)
        post = [c for c in calls if "statuses" in c]
        self.assertEqual(len(post), 1)
        self.assertIn("context=no-skip/passed", post[0])
        self.assertIn("description=ends=2027-01-31", post[0])
        self.assertIn("run_id=" + RUN, err)
        self.assertIn("status_id=4242", err)

    def test_no_relied_on_entry_says_ends_none(self):
        code, _out, _err, calls = self.post()
        self.assertEqual(code, 0)
        self.assertTrue(any("description=ends=none" in c for c in calls))

    def test_moved_pr_head_is_refused_and_nothing_is_posted(self):
        code, out, _err, calls = self.post(head_now="0000000000000000000000000000000000000000")
        self.assertEqual(code, 3)
        self.assertIn("head moved", out)
        self.assertFalse(any("statuses" in c for c in calls))


if __name__ == "__main__":
    unittest.main()

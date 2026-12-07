"""A red dotfiles main that an open pull request already handles lets an unrelated pull request merge (dotfiles issue 1129), through `ci-main-status --merge-gate dotfiles --pr N`.

The promise under test: a red that nobody handles still stops every merge; a handled red stops only a change that could touch the failure; and the merge commit
the unrelated pull request leaves, red for the same cause, is cleared with the red it merged over, so nothing red is left unhandled once the fix lands.
Same fake `gh` and real git as test_ci_main_status.py.
"""
import importlib.machinery
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_ci_main_status as base
from test_ci_main_status import SCRIPT, git, commit, run, names, backing
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

FAIL_PROFILES = ("tests\tLinux checks\t2026-11-11T10:00:00Z FAIL tests/profiles (exit 1, 3.0s)\n"
                 "tests\tLinux checks\t2026-11-11T10:00:00Z FAILED (failures=1)")   # ci-par prints the suite's own output under its FAIL line
# what an older scripts/ci-linux.sh put in the step log for a test run outside ci-par that failed: its unittest log, with no FAIL line of ci-par's format
LAZY_LOG = "\n".join("tests\tLinux checks\t2026-11-11T10:00:00Z " + line for line in [
    "test_second_stop_still_reaches_a_helper_reparented_by_the_first (test_lazy.Stop.test_second_stop_still_reaches_a_helper_reparented_by_the_first) ... FAIL",
    "FAIL: test_second_stop_still_reaches_a_helper_reparented_by_the_first (test_lazy.Stop.test_second_stop_still_reaches_a_helper_reparented_by_the_first)",
    "FAILED (failures=1)"])
LAZY_FAIL_LINE = "tests\tLinux checks\t2026-11-11T10:00:00Z FAIL tests/pi-mcp-lazy [part 7 of 16] (exit 1, 4.0s)"   # what ci-par prints for a failed part of a split suite
PASS_JOBS = [{"databaseId": 1, "name": "tests", "conclusion": "success", "steps": []}]
FAIL_JOBS = [{"databaseId": 1, "name": "tests", "conclusion": "failure", "steps": [{"name": "Linux checks: scripts/ci-linux.sh", "conclusion": "failure"}]}]
OVER_LINE = "Merged-over: "
MISE_FAILED = {"databaseId": 2, "name": "mise-tests", "conclusion": "failure", "steps": [{"name": "Mise task tests", "conclusion": "failure"}]}
MISE_LOG = "mise-tests\tMise task tests\t2026-11-11T10:00:00Z not ok 3 - apply fails"
CI_PAR = Path(__file__).resolve().parents[2] / "scripts" / "ci-par.py"


def fail_line_pattern():
    """ci-main-status's FAIL_LINE, the pattern the gate reads a failed suite's name with."""
    loader = importlib.machinery.SourceFileLoader("ci_main_status_for_the_shard_test", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module.FAIL_LINE


class UnrelatedMerge(base.Fixture):
    """main: c1, c2, M, c3 (the red R, run 2, one failing suite tests/profiles). PR 8 is the open fix (`Handles: R`, issue 50 on record for R).
    PR 7 is the waiting pull request: head on branch `other`, its own run 5 green, it changes only `docs/notes.md`."""
    WF = "cartwmic/dotfiles|ci.yml"

    def setUp(self):
        super().setUp()
        self.env["CI_MAIN_STATUS_SINCE"] = self.c2
        self.red = self.c3
        git(self.src, "switch", "-q", "-c", "other", self.c2)
        self.head = commit(self.src, "docs only")
        git(self.src, "switch", "-q", "main")
        self.logs = {"2": FAIL_PROFILES}
        self.commit_files = {self.red: ["scripts/the-thing.py", "tests/profiles/test_x.py"]}
        self.runs = {self.WF: [run(2, self.red, "failure", age=5), run(1, self.c2, "success", age=1),
                                run(5, self.head, "success", event="pull_request", age=6, branch="other")]}
        self.jobs = {"2": FAIL_JOBS, "5": PASS_JOBS}
        self.prs = {"7": {"headRefOid": self.head, "headRefName": "other", "files": [{"path": "docs/notes.md"}], "changedFiles": 1,
                          **self.carrying(self.red)}}
        self.open_prs = {"cartwmic/dotfiles": [{"number": 8, **names(self.red)}]}

    def write_fixture(self):
        super().write_fixture()
        path = Path(self.env["FAKE_GH_FIXTURE"])
        fixture = json.loads(path.read_text())
        fixture.update(logs=self.logs, open_prs=self.open_prs, commit_files=self.commit_files)
        path.write_text(json.dumps(fixture))

    def carrying(self, *shas):
        """A waiting PR's commit text: the Merged-over line for each red."""
        return {"commits": [{"messageHeadline": "docs", "messageBody": "\n".join(OVER_LINE + sha for sha in shas)}], "body": "a description"}

    def gate(self, *extra):
        self.write_fixture()
        r = base.run_gate(SCRIPT, ["--merge-gate", "dotfiles", *extra], self.env)   # in this process, as test_ci_main_status.py runs it (KitRealStart there checks the real starts)
        return r.returncode, r.stdout, r.stderr

    def hidden_log(self):
        return [json.loads(line) for line in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()]

    # -- the two cases the issue asks for
    def test_main_red_with_an_open_fix_lets_an_unrelated_green_pull_request_merge(self):
        rc0, out0, _ = self.gate()
        self.assertEqual(rc0, 1, out0)
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 0, out + err)
        line = [l for l in out.splitlines() if "merge-gate:" in l]
        self.assertEqual(len(line), 1, out)
        for text in ("PR #7 may merge into this red main", "run 5", "handled by PR #8", "tests/profiles", "Allowed"):
            self.assertIn(text, line[0])
        self.assertEqual(self.hidden_log()[-1]["passed_by"], ["unrelated-over-handled-red"])

    def test_the_same_with_no_fix_pull_request_is_refused_and_the_refusal_names_the_route(self):
        self.open_prs = {}
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("no open pull request handles", err)
        self.assertIn("Unrelated pull request: it may merge while an open pull request carries `Handles:", out)   # the red's own output names the route
        self.assertEqual(self.hidden_log()[-1]["refused"][-1]["rule"], "unrelated")

    # -- the full suite runs as shards (scripts/check-shards.py): a failing suite in ONE shard must still be named, and only the `tests` job is red
    def sharded_world(self, shard_log, tests_conclusion="failure", failed_shard=None):
        """The run's jobs and the log of its failed steps when shard 2 of 4 ended green (it always does) and the `tests` job replayed its log."""
        shards = [{"databaseId": 10 + k, "name": f"tests-shard ({k})", "conclusion": "failure" if k == failed_shard else "success", "steps": []} for k in range(1, 5)]
        tests = {"databaseId": 9, "name": "tests", "conclusion": tests_conclusion,
                 "steps": [{"name": "Linux checks: every shard passed and ran its share, every suite exactly once (scripts/check-shards.py)", "conclusion": "failure"},
                           {"name": "Print the full-suite wall time", "conclusion": "success"}]}
        self.jobs = {"2": shards + [tests], "5": PASS_JOBS}
        self.logs = {"2": "\n".join("tests\tLinux checks: every shard passed\t2026-12-07T10:00:00Z " + line for line in shard_log.splitlines())}

    def replayed(self, shard_log):
        """What scripts/check-shards.py prints for a run where shard 2 failed with `shard_log`, as the log of the failed `tests` step."""
        spec = importlib.util.spec_from_file_location("check_shards_for_the_gate", Path(__file__).resolve().parents[2] / "scripts" / "check-shards.py")
        cs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cs)
        units = [{"key": k, "kind": "suite", "parent": k, "spec": k, "part": 0, "parts": 0} for k in ("tests/profiles", "tests/other")]
        ok = ({"assigned": ["tests/other"], "ran": ["tests/other"], "extras": True, "wall": 4.0}, 0, "TIMING-WAITS 1\n", "node-and-bun-tests: ran, exit 0\nlint-timing-waits: ran, exit 0\nkgate-timing-tail: ran, exit 0\n")
        bad = ({"assigned": ["tests/profiles"], "ran": ["tests/profiles"], "extras": False, "wall": 9.0}, 1, shard_log, "extras: not on this shard\n")
        problems, lines = cs.check(units, {1: bad, 2: ok}, 2)
        self.assertTrue(problems)
        return "\n".join(lines + ["check-shards: " + p for p in problems])

    def test_a_failing_suite_in_one_shard_is_still_named_and_the_red_may_be_called_unrelated(self):
        out = self.replayed("FAIL tests/profiles (exit 1, 3.0s)\nFAILED (failures=1)\n")
        self.sharded_world(out)
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 0, out + err)
        line = [l for l in out.splitlines() if "merge-gate:" in l]
        self.assertEqual(len(line), 1, out)
        self.assertIn("tests/profiles", line[0])

    def test_the_replay_has_as_many_fail_lines_as_failed_summaries_so_the_gate_trusts_it(self):
        out = self.replayed("FAIL tests/profiles (exit 1, 3.0s)\nFAILED (failures=1)\nFAIL tests/profiles [part 2 of 3] (exit 1, 1.0s)\nFAILED (errors=1)\n")
        fail_line = fail_line_pattern()
        self.assertEqual(len(fail_line.findall(out)), 2, out)
        self.assertEqual(len(re.findall(r"FAILED \(", out)), 2, out)

    def test_a_shard_job_that_itself_failed_is_not_named_so_the_red_is_not_called_unrelated(self):
        out = self.replayed("FAIL tests/profiles (exit 1, 3.0s)\nFAILED (failures=1)\n")
        self.sharded_world(out, failed_shard=2)   # the shard's own setup broke: two red jobs, and the gate cannot name the whole failure
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)

    # -- the route's other facts
    def test_a_handles_line_with_no_backing_issue_does_not_count_as_handled(self):
        self.open_prs = {"cartwmic/dotfiles": [{"number": 8, **names(self.red, issue=None)}]}
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("no open pull request handles", err)

    def test_a_pull_request_that_is_itself_the_only_handler_does_not_vouch_for_itself(self):
        self.open_prs = {"cartwmic/dotfiles": [{"number": 7, **names(self.red)}]}
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("no open pull request handles", err)

    def test_a_change_to_a_file_of_the_failing_suite_is_refused(self):
        self.prs["7"]["files"] = [{"path": "tests/profiles/test_other.py"}]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("it changes tests/profiles/test_other.py", err)

    def test_a_change_to_a_file_the_red_commit_changed_is_refused(self):
        self.prs["7"]["files"] = [{"path": "scripts/the-thing.py"}]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("it changes scripts/the-thing.py", err)

    def test_a_change_to_the_ci_machinery_is_refused(self):
        for path in (".github/workflows/ci.yml", "scripts/ci-linux.sh"):
            with self.subTest(path=path):
                self.prs["7"]["files"] = [{"path": path}]
                rc, out, err = self.gate("--pr", "7")
                self.assertEqual(rc, 1, out)
                self.assertIn(f"it changes {path}", err)

    def test_a_red_whose_failing_suites_the_log_does_not_name_is_refused(self):
        self.logs = {"2": "tests\tLinux checks\t2026-11-11T10:00:00Z node --test failed"}
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot be read from its job log", err)

    def test_a_per_test_id_in_the_log_is_not_a_suite_folder_and_is_refused(self):
        self.logs = {"2": "tests\tLinux checks\t2026-11-11T10:00:00Z FAIL test_heavy.Case.test_a (exit 1, 3.0s)"}
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot be read from its job log", err)

    # -- what counts as a file of the failing suite: its folder and the script it is named for
    def test_a_change_to_the_script_a_failing_suite_is_named_for_is_refused(self):
        for path in ("dot_local/bin/executable_profiles", "scripts/profiles.py", "dot_local/bin/executable_profiles-helper", "dot_config/profiles/x.toml"):
            with self.subTest(path=path):
                self.prs["7"]["files"] = [{"path": path}]
                rc, out, err = self.gate("--pr", "7")
                self.assertEqual(rc, 1, out)
                self.assertIn(f"it changes {path}", err)

    def test_a_file_whose_name_only_contains_the_suite_name_is_not_taken_for_its_code(self):
        for path in ("docs/myprofiles.md", "dot_local/bin/executable_profilesque"):
            with self.subTest(path=path):
                self.prs["7"]["files"] = [{"path": path}]
                rc, out, err = self.gate("--pr", "7")
                self.assertEqual(rc, 0, out + err)

    # -- a failure the log's FAIL lines do not cover: the red is not fully named, so nothing can be called unrelated to it
    def test_a_red_that_also_failed_another_job_is_refused(self):
        self.logs["2"] = FAIL_PROFILES + "\n" + MISE_LOG
        self.jobs["2"] = FAIL_JOBS + [MISE_FAILED]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot be read from its job log", err)

    def test_a_red_that_also_failed_another_step_of_the_tests_job_is_refused(self):
        self.jobs["2"] = [{"databaseId": 1, "name": "tests", "conclusion": "failure", "steps": [
            {"name": "Linux checks: scripts/ci-linux.sh", "conclusion": "failure"}, {"name": "Untested hunks", "conclusion": "failure"}]}]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot be read from its job log", err)

    def test_a_red_whose_only_failure_is_another_step_is_refused_even_when_the_log_holds_a_fail_line(self):
        self.jobs["2"] = [{"databaseId": 1, "name": "tests", "conclusion": "failure", "steps": [{"name": "Refusal baseline", "conclusion": "failure"}]}]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot be read from its job log", err)

    def test_a_merge_commit_that_also_failed_another_job_stays_red_after_the_fix(self):
        self.land_unrelated()
        self.logs["6"] = FAIL_PROFILES + "\n" + MISE_LOG
        self.jobs["6"] = FAIL_JOBS + [MISE_FAILED]
        self.land_fix()
        rc, out, err = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"failed on {self.merged[:7]}", out)

    # -- the FAIL line is the one scripts/ci-par.py prints
    def test_the_fail_line_matches_what_ci_par_prints_for_each_kind_of_suite(self):
        loader = importlib.machinery.SourceFileLoader("ci_main_status_under_test", str(SCRIPT))
        script = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(script)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder, files in {"tests/a": ["test_a.py"], "tests/b": ["test_b.py"], "tests/c": ["test_c.py", "test_other.py"]}.items():
                (root / folder).mkdir(parents=True)
                for f in files:
                    (root / folder / f).write_text("import unittest\n\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.fail('no')\n")
            r = subprocess.run([sys.executable, str(CI_PAR), "--shards", "2", "tests/b", "tests/a", "tests/c:test_c.py"], cwd=root, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        found = {name.partition(":")[0] for name in script.FAIL_LINE.findall(r.stdout)}
        self.assertEqual(found, {"tests/a", "tests/b", "tests/c"}, r.stdout)

    # -- a failed part of a split suite (pi-mcp-lazy), or a test run outside ci-par (kgate's timing-bound tests): its failure must be named, or the red is not fully named
    def test_a_red_with_a_failed_run_that_no_fail_line_names_is_refused_even_for_a_change_to_that_suite(self):
        self.logs["2"] = FAIL_PROFILES + "\n" + LAZY_LOG
        self.prs["7"]["files"] = [{"path": "tests/pi-mcp-lazy/test_lazy.py"}]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot be read from its job log", err)

    def test_a_red_whose_failed_run_outside_ci_par_prints_its_fail_line_is_judged_by_it(self):
        self.logs["2"] = FAIL_PROFILES + "\n" + LAZY_FAIL_LINE + "\n" + LAZY_LOG
        self.prs["7"]["files"] = [{"path": "tests/pi-mcp-lazy/test_lazy.py"}]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("it changes tests/pi-mcp-lazy/test_lazy.py", err)
        self.prs["7"]["files"] = [{"path": "docs/notes.md"}]
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("tests/pi-mcp-lazy", out)

    def test_a_merge_commit_that_also_failed_a_run_no_fail_line_names_stays_red_after_the_fix(self):
        self.land_unrelated()
        self.logs["6"] = FAIL_PROFILES + "\n" + LAZY_LOG
        self.land_fix()
        rc, out, err = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"failed on {self.merged[:7]}", out)

    def test_a_merge_commit_that_also_failed_a_run_outside_ci_par_stays_red_when_the_red_did_not_fail_it(self):
        self.land_unrelated()
        self.logs["6"] = FAIL_PROFILES + "\n" + LAZY_FAIL_LINE + "\n" + LAZY_LOG
        self.land_fix()
        rc, out, err = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"failed on {self.merged[:7]}", out)

    def test_a_pull_request_whose_own_run_failed_is_refused(self):
        self.runs[self.WF][-1] = run(5, self.head, "failure", event="pull_request", age=6, branch="other")
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("its own run 5 is failure, not success", err)

    def test_a_pull_request_whose_own_green_run_was_started_by_hand_may_merge(self):   # no pull_request run exists any more: ci.yml runs by hand only
        self.runs[self.WF][-1] = run(5, self.head, "success", event="workflow_dispatch", age=6, branch="other")
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("PR #7 may merge into this red main", out)
        self.assertIn("run 5", out)

    def kgate_log(self, *cmds, exit=0):
        log = Path(self.tmp.name) / "kgate-unrelated.jsonl"
        log.write_text("".join(json.dumps({"id": f"kgate-{i}", "repo": "dotfiles", "head": self.head, "tree": git(self.src, "rev-parse", self.head + "^{tree}"),
                                           "cmd": c, "ran": True, "exit": exit}) + "\n" for i, c in enumerate(cmds, 1)))
        self.env["CI_MAIN_STATUS_KGATE_LOG"] = str(log)

    def test_a_pull_request_with_no_run_but_a_green_kgate_receipt_on_its_head_may_merge(self):
        self.runs[self.WF].pop()
        self.kgate_log("python3 tests/docs/test_notes.py", "python3 tests/profiles/test_y.py")
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 0, out + err)
        for text in ("kgate ran", "python3 tests/docs/test_notes.py", "kgate-2", "each exiting 0"):
            self.assertIn(text, out)

    def test_a_failed_kgate_command_on_the_head_is_refused_and_the_refusal_names_what_to_do(self):
        self.runs[self.WF].pop()
        self.kgate_log("python3 tests/docs/test_notes.py", exit=1)
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("no pull_request run of", err)
        self.assertIn("gh workflow run ci.yml --ref <branch>", err)

    def test_a_pull_request_with_no_run_of_its_own_is_refused(self):
        self.runs[self.WF].pop()
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("no pull_request run of", err)

    def test_a_pull_request_whose_squash_text_lacks_the_merged_over_line_is_refused_and_told_the_line(self):
        self.prs["7"].update(self.carrying())
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"`{OVER_LINE}{self.red}`", err)

    def test_a_short_sha_in_the_merged_over_line_does_not_count(self):
        self.prs["7"].update(self.carrying(self.red[:12]))
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"`{OVER_LINE}{self.red}`", err)

    def test_a_green_main_has_no_route_line_and_a_pull_request_needs_none(self):
        self.runs = {self.WF: [run(2, self.red, "success", age=5)]}
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Unrelated pull request", out)

    # -- the red the merge itself leaves
    def land_unrelated(self):
        """PR 7 squash-merges into the red main: its commit carries the Merged-over line and its main run fails in the same suite."""
        self.merged = commit(self.src, f"docs only (#7)\n\n{OVER_LINE}{self.red}")
        self.runs[self.WF].insert(0, run(6, self.merged, "failure", age=7))
        self.logs["6"] = FAIL_PROFILES
        self.jobs["6"] = FAIL_JOBS

    def land_fix(self, run_conclusion="success"):
        """PR 8, the fix, squash-merges on top: `Handles: R`, its run green."""
        self.fix = commit(self.src, f"fix (#8)\n\nHandles: {self.red}\nCloses #50")
        self.runs[self.WF].insert(0, run(8, self.fix, run_conclusion, age=9))

    def test_after_the_fix_lands_the_unrelated_merge_commit_is_not_left_as_a_red(self):
        self.land_unrelated()
        self.land_fix()
        rc, out, err = self.gate()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("unhandled red", out)

    def test_the_unrelated_merge_commit_stays_red_when_it_failed_somewhere_the_red_did_not(self):
        self.land_unrelated()
        self.logs["6"] = FAIL_PROFILES + "\ntests\tLinux checks\t2026-11-11T10:00:00Z FAIL tests/qmd (exit 1, 1.0s)"
        self.land_fix()
        rc, out, err = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"failed on {self.merged[:7]}", out)

    def test_without_the_merged_over_line_the_merge_commit_stays_a_hidden_red_after_the_fix(self):
        self.merged = commit(self.src, "docs only (#7)")
        self.runs[self.WF].insert(0, run(6, self.merged, "failure", age=7))
        self.logs["6"] = FAIL_PROFILES
        self.land_fix()
        rc, out, err = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"failed on {self.merged[:7]}", out)

    def test_with_the_merge_commit_red_on_top_a_second_unrelated_pull_request_still_passes_while_the_fix_is_open(self):
        self.land_unrelated()
        self.prs["7"] = {**self.prs["7"], **self.carrying(self.red, self.merged)}
        rc, out, err = self.gate("--pr", "7")
        self.assertEqual(rc, 0, out + err)
        self.assertIn(f"{self.merged[:7]} merged over a handled red", out)

    def test_the_fix_itself_passes_the_gate_with_the_unrelated_merge_commit_red_on_top(self):
        self.land_unrelated()
        fix_head = self.head
        self.prs["8"] = {"headRefOid": fix_head, "headRefName": "other", **names(self.red)}
        self.runs[self.WF].append(run(9, fix_head, "success", event="pull_request", age=8, branch="other"))
        self.jobs["9"] = [{"databaseId": 1, "name": "tests", "conclusion": "success",
                           "steps": [{"name": "Linux checks: scripts/ci-linux.sh", "conclusion": "success"}]}]
        rc, out, err = self.gate("--pr", "8")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("passed as a red-main fix", out)


if __name__ == "__main__":
    unittest.main()

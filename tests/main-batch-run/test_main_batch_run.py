"""main-batch-run: one manual run on main, started on demand only, and a line of its result on EVERY outcome.

A fake `gh` on PATH answers from a state file; every call is logged. The promise under test: it starts the workflow on main, finds the run that dispatch made,
waits for it, and writes a result line for a green run, a red run, a refused dispatch, no run, a timeout, an unreadable result and a crash, and the
measures folder is made when it is missing; a "started" line goes down first.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(os.environ.get("MAIN_BATCH_SCRIPT") or Path(__file__).resolve().parents[2] / "dot_local/bin/executable_main-batch-run")
HEAD = "a" * 40
OLD = {"databaseId": 8, "headSha": "b" * 40, "url": "https://example.test/run/8"}
FAKE_GH = '''#!/usr/bin/env python3
import json, os, signal, sys
sp = os.environ["FAKE_GH_STATE"]
state = json.load(open(sp))
open(os.environ["FAKE_GH_CALLS"], "a").write(" ".join(sys.argv[1:]) + "\\n")
a = sys.argv[1:]
def save(): json.dump(state, open(sp, "w"))
if a[:2] == ["workflow", "run"]:
    if state.get("refuse"):
        print("HTTP 422: Workflow does not have workflow_dispatch trigger", file=sys.stderr); sys.exit(1)
    if not state.get("no_run"):
        state["runs"].append({"databaseId": 9, "headSha": state["head"], "url": "https://example.test/run/9"})
    state["runs"].extend(state.get("also", [])); save()   # `also`: runs another starter's dispatch made in the same window
elif a[0] == "api":
    print(state.get("main_head") or state["head"])
elif a[:2] == ["run", "list"]:
    if state.get("garbage"):
        print("not json")
    else:
        print(json.dumps(state["runs"]))
elif a[:2] == ["run", "watch"]:
    if state.get("hang"): signal.alarm(30); signal.pause()
    sys.exit(0 if state["conclusion"] == "success" else 1)
elif a[:2] == ["run", "view"]:
    if state.get("view_fails"):
        print("boom", file=sys.stderr); sys.exit(1)
    print(json.dumps({"conclusion": state["conclusion"], "url": "https://example.test/run/9"}))
'''


class MainBatchRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        (d / "bin").mkdir()
        (d / "bin/gh").write_text(FAKE_GH)
        (d / "bin/gh").chmod(0o755)
        self.measures = d / "no-such-folder" / "measures.jsonl"   # the folder does not exist: the command makes it
        self.calls, self.state = d / "calls", d / "state.json"
        self.set()

    def set(self, **fields):
        self.state.write_text(json.dumps({"head": HEAD, "conclusion": "success", "runs": [OLD], **fields}))

    def go(self, *args, timeout="30"):
        env = {**os.environ, "PATH": "%s:%s" % (Path(self.tmp.name) / "bin", os.environ["PATH"]), "FAKE_GH_STATE": str(self.state),
               "FAKE_GH_CALLS": str(self.calls), "MAIN_BATCH_MEASURES": str(self.measures)}
        return subprocess.run([sys.executable, str(SCRIPT), *args, "--find-tries", "2", "--find-wait", "0", "--timeout", timeout], env=env, capture_output=True, text=True, timeout=60)

    def rows(self):
        return [json.loads(l) for l in self.measures.read_text().splitlines()] if self.measures.exists() else []

    def results(self):
        return [r for r in self.rows() if r["what"] == "batched main run"]

    OLD_MEASURES = ".local/share/coordinator/workstreams/setup-design-sweep/fast-tests/m30/measures.jsonl"
    NEW_MEASURES = ".local/state/main-batch-run/measures.jsonl"

    def go_without_a_named_file(self, profile_file=None, **extra):
        """A run with MAIN_BATCH_MEASURES unset, in a scratch HOME, and no AGENT_HARNESS_PROFILE: the profile is the file there, or none."""
        home = Path(self.tmp.name) / "home"
        if profile_file is not None:
            (home / ".local/share/agent-harness/hooks").mkdir(parents=True, exist_ok=True)
            (home / ".local/share/agent-harness/hooks/profile").write_text(profile_file)
        env = {k: v for k, v in os.environ.items() if k not in ("MAIN_BATCH_MEASURES", "AGENT_HARNESS_PROFILE", "XDG_STATE_HOME")}
        env.update(HOME=str(home), PATH="%s:%s" % (Path(self.tmp.name) / "bin", os.environ["PATH"]), FAKE_GH_STATE=str(self.state), FAKE_GH_CALLS=str(self.calls), **extra)
        done = subprocess.run([sys.executable, str(SCRIPT), "dotfiles", "--find-tries", "2", "--find-wait", "0"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return home

    def test_the_personal_profile_writes_under_the_state_folder_not_the_coordinators_workstream(self):
        home = self.go_without_a_named_file("personal\n")
        self.assertEqual([json.loads(l)["result"] for l in (home / self.NEW_MEASURES).read_text().splitlines()], ["started", "success"])
        self.assertFalse((home / self.OLD_MEASURES).exists())

    def test_with_no_profile_file_or_the_work_profile_the_old_file_is_the_default(self):
        for profile_file in (None, "axon-work-computer\n"):
            with self.subTest(profile_file=profile_file):
                shutil.rmtree(Path(self.tmp.name) / "home", ignore_errors=True)
                self.set()  # the stand-in gh keeps the run it started in its state file
                home = self.go_without_a_named_file(profile_file)
                self.assertTrue((home / self.OLD_MEASURES).exists())
                self.assertFalse((home / self.NEW_MEASURES).exists())

    def test_an_empty_measures_name_falls_back_to_the_default_and_the_xdg_state_folder_is_honoured(self):
        home = self.go_without_a_named_file("personal\n", MAIN_BATCH_MEASURES="", XDG_STATE_HOME=str(Path(self.tmp.name) / "xdg"))
        self.assertTrue((Path(self.tmp.name) / "xdg/main-batch-run/measures.jsonl").exists())
        self.assertFalse((home / self.NEW_MEASURES).exists())

    def test_a_green_batched_run_starts_on_main_and_leaves_a_started_line_and_one_result_line(self):
        r = self.go("dotfiles", "--prs", "1249,1252")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("workflow run ci.yml -R cartwmic/dotfiles --ref main", self.calls.read_text())
        self.assertEqual([x["result"] for x in self.rows()], ["started", "success"])
        (row,) = self.results()
        self.assertEqual((row["repo"], row["head"], row["run"], row["prs"]), ("dotfiles", HEAD, "https://example.test/run/9", [1249, 1252]))

    def test_the_run_it_waits_for_is_the_new_one_not_an_older_run_of_another_head(self):
        self.go("dotfiles")
        self.assertIn("run watch 9", self.calls.read_text())
        self.assertNotIn("run watch 8", self.calls.read_text())

    def test_with_another_starters_runs_in_the_window_it_waits_for_the_oldest_run_of_main_s_head(self):
        other = "c" * 40
        self.set(also=[{"databaseId": 11, "headSha": HEAD, "url": "https://example.test/run/11"}, {"databaseId": 10, "headSha": other, "url": "https://example.test/run/10"}])
        r = self.go("dotfiles")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("run watch 9", self.calls.read_text())   # its own: not the newest id (11), and never a run of another head (10)
        self.assertNotIn("run watch 11", self.calls.read_text())
        self.assertNotIn("run watch 10", self.calls.read_text())
        (row,) = self.results()
        self.assertEqual((row["run"], row["candidates"]), ("https://example.test/run/9", 2))   # the line says another run of the head was there
        self.assertIn("2 new runs", r.stderr)

    def test_a_new_run_of_another_commit_is_not_the_run_of_main_s_head(self):
        self.set(no_run=True, also=[{"databaseId": 10, "headSha": "c" * 40, "url": "https://example.test/run/10"}])
        r = self.go("dotfiles")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([x["result"] for x in self.results()], ["no-run"])
        self.assertNotIn("run watch", self.calls.read_text())

    def test_starts_on_one_machine_take_turns(self):
        import fcntl
        import select
        self.measures.parent.mkdir(parents=True, exist_ok=True)
        with open(str(self.measures) + ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)   # another start holds the lock
            env = {**os.environ, "PATH": "%s:%s" % (Path(self.tmp.name) / "bin", os.environ["PATH"]), "FAKE_GH_STATE": str(self.state),
                   "FAKE_GH_CALLS": str(self.calls), "MAIN_BATCH_MEASURES": str(self.measures)}
            announce_lock = """
import fcntl, runpy, sys
sys.argv.pop(0)
flock = fcntl.flock
def observe(file, operation):
    if operation == fcntl.LOCK_EX:
        try:
            flock(file, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            print("contended", flush=True)
    return flock(file, operation)
fcntl.flock = observe
runpy.run_path(sys.argv[0], run_name="__main__")
"""
            proc = subprocess.Popen([sys.executable, "-c", announce_lock, str(SCRIPT), "dotfiles", "--find-tries", "2", "--find-wait", "0"],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(lambda: (proc.kill(), proc.wait()))
            self.assertTrue(select.select([proc.stdout], [], [], 30)[0], "the second start never reached the lock")
            self.assertEqual(proc.stdout.readline().strip(), "contended")
            self.assertIsNone(proc.poll(), "it ran while another start held the lock")
            self.assertFalse(self.calls.exists() and "workflow run" in self.calls.read_text())
        out, err = proc.communicate(timeout=30)   # released: it goes on
        self.assertEqual(proc.returncode, 0, out + err)

    def test_a_red_run_is_a_failure_line_and_exit_1(self):
        self.set(conclusion="failure")
        r = self.go("dotfiles")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ci.yml -R cartwmic/dotfiles", self.calls.read_text())
        self.assertEqual([x["result"] for x in self.results()], ["failure"])

    def test_agent_kit_is_refused_like_any_name_it_does_not_know_and_nothing_starts(self):
        refusals = {}
        for name in ("agent-kit", "no-such-repo"):
            r = self.go(name)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            refusals[name] = (r.stdout + r.stderr).replace(name, "NAME")
        self.assertEqual(refusals["agent-kit"], refusals["no-such-repo"])
        self.assertFalse(self.calls.exists() or self.measures.exists(), "it called gh or logged a run")

    def test_a_dispatch_gh_refuses_leaves_a_line_with_the_reason(self):
        self.set(refuse=True)
        r = self.go("dotfiles", "--prs", "5")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        (row,) = self.results()
        self.assertEqual((row["result"], row["prs"], row["run"]), ("dispatch-refused", [5], None))
        self.assertIn("workflow_dispatch", row["error"])

    def test_no_new_run_leaves_a_no_run_line(self):
        self.set(no_run=True)
        r = self.go("dotfiles")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([x["result"] for x in self.results()], ["no-run"])

    def test_a_wait_that_runs_out_leaves_a_timeout_line_that_names_the_run(self):
        self.set(hang=True)
        r = self.go("dotfiles", timeout="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        (row,) = self.results()
        self.assertEqual((row["result"], row["run"]), ("timeout", "https://example.test/run/9"))

    def test_a_result_gh_cannot_read_leaves_an_unreadable_line(self):
        self.set(view_fails=True)
        r = self.go("dotfiles")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([x["result"] for x in self.results()], ["unreadable"])

    def test_a_crash_still_leaves_its_line(self):
        self.set(garbage=True)   # gh prints something that is not JSON: an unexpected exception, not a refusal
        r = self.go("dotfiles")
        self.assertNotEqual(r.returncode, 0)
        (row,) = self.results()
        self.assertEqual(row["result"], "error")
        self.assertIn("JSONDecodeError", row["error"])

    def queries(self):
        """The two jq queries the docstring gives for the change-course number, as written there."""
        found = re.findall(r"^  jq -s '(.*)' <measures file>$", SCRIPT.read_text(), re.M)
        self.assertEqual(len(found), 2, found)   # the reds, then the merges
        return found

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_the_docstring_queries_count_the_reds_of_on_demand_runs_and_the_merges_curated_applies_covered(self):
        for fields in ({"conclusion": "failure"}, {"conclusion": "cancelled"}, {"refuse": True}, {"no_run": True}, {}):
            self.set(**fields)
            self.go("dotfiles")
        with open(self.measures, "a") as handle:   # what dotfiles-apply writes for a curated apply: two merged pull requests, and a refusal that names a third
            handle.write(json.dumps({"what": "curated apply", "curated": True, "prs": [11, 12]}) + "\n")
            handle.write(json.dumps({"what": "curated apply", "curated": True, "prs": [12, 13]}) + "\n")
            handle.write(json.dumps({"what": "curated apply", "curated": False, "prs": [], "refused_pr": 14}) + "\n")
        reds, merges = (subprocess.run(["jq", "-s", q, str(self.measures)], capture_output=True, text=True, check=True).stdout.strip() for q in self.queries())
        self.assertEqual(reds, "1")     # one run came back red; a cancelled run, a refused start and no run are not reds found
        self.assertEqual(merges, "3")   # pull requests 11, 12 and 13 once each

    def test_a_repo_it_does_not_know_is_wrong_usage(self):
        self.assertEqual(self.go("loop-engine").returncode, 2)


if __name__ == "__main__":
    unittest.main()

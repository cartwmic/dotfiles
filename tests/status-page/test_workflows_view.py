#!/usr/bin/env python3
"""Tests of the stop-gap workflows view (scripts/workflows_view.py), run as it is run: as a process, against a stand-in for the installed `workflows` command and, for
one case, through the feed. Run: python3 -I tests/status-page/test_workflows_view.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parents[1] / "dot_local/share/agent-harness/canonical/skills/status-page"
SCRIPT = SKILL / "scripts" / "workflows_view.py"
TESTS_HOME = Path.home() / ".cache" / "status-page-tests"  # test folders live in the home folder, not in /tmp
TESTS_HOME.mkdir(parents=True, exist_ok=True)
SCRATCH = Path(tempfile.mkdtemp(prefix="workflows-view-test-", dir=TESTS_HOME))

# What the installed `workflows --database FILE list` printed on the real catalog (five runs, none active).
REAL = {"operation": "list", "status": "completed", "result": [
    {"id": "a-node-start", "label": "fast-tests a-node-start", "workflow_id": "lean-change", "lifecycle": "terminated", "current_state": "explore", "has_overrides": False, "override_count": 0, "completion_mode": None},
    {"id": "fast-tests-b-cursor-probe", "label": "fast-tests b-cursor-probe", "workflow_id": "lean-change", "lifecycle": "final", "current_state": "end", "has_overrides": False, "override_count": 0, "completion_mode": "completed"},
    {"id": "a-node-start-2", "label": "fast-tests a-node-start", "workflow_id": "lean-change", "lifecycle": "final", "current_state": "end", "has_overrides": False, "override_count": 0, "completion_mode": "completed"},
    {"id": "e-long-journeys", "label": "fast-tests e-long-journeys", "workflow_id": "lean-change", "lifecycle": "final", "current_state": "end", "has_overrides": False, "override_count": 0, "completion_mode": "completed"},
    {"id": "change-proof-1", "label": "change-proof", "workflow_id": "change", "lifecycle": "final", "current_state": "end", "has_overrides": False, "override_count": 0, "completion_mode": "completed"}]}

FAKE = """#!%(py)s
import os, sys
fix = os.environ["FAKE_FIX"]
open(os.path.join(fix, "argv"), "w").write(" ".join(sys.argv[1:]))
mode = open(os.path.join(fix, "mode")).read()
if mode == "fail":
    sys.stderr.write("catalog is locked\\n")
    sys.exit(3)
if mode == "slow":
    import time
    time.sleep(60)
sys.stdout.write(open(os.path.join(fix, "out")).read())
"""


def run_view(fix, out, mode="ok"):
    (fix / "catalog.db").write_text("")
    (fix / "out").write_text(out if isinstance(out, str) else json.dumps(out))
    (fix / "mode").write_text(mode)
    done = subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
                          env={"PATH": os.environ["PATH"], "HOME": str(fix / "home"), "AGENT_KIT": str(fix / "kit"), "WORKFLOWS_DATABASE": str(fix / "catalog.db"), "FAKE_FIX": str(fix)})
    return done, json.loads(done.stdout)


def run(n, lifecycle="final", mode="completed", state="end", wf="change"):
    return {"id": f"r{n}", "label": f"run {n}", "workflow_id": wf, "lifecycle": lifecycle, "current_state": state, "completion_mode": mode}


class WorkflowsView(unittest.TestCase):
    def setUp(self):
        self.fix = Path(tempfile.mkdtemp(dir=SCRATCH))
        (self.fix / "kit" / "bin").mkdir(parents=True)
        (self.fix / "home").mkdir()
        program = self.fix / "kit" / "bin" / "workflows"
        program.write_text(FAKE % {"py": sys.executable})
        program.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.fix, True)

    def test_the_real_catalog(self):
        done, snap = run_view(self.fix, REAL)
        self.assertEqual((done.returncode, snap["view"], snap["title"], snap["ok"]), (0, "workflows", "Workflows", True))
        self.assertEqual((self.fix / "argv").read_text(), f"--database {self.fix / 'catalog.db'} list", "it runs the list and nothing that changes a run")
        self.assertEqual([l["key"] for l in snap["lines"]], ["workflows:change-proof-1", "workflows:e-long-journeys", "workflows:a-node-start-2", "workflows:fast-tests-b-cursor-probe", "workflows:a-node-start"],
                         "newest first (the list is oldest first)")
        by = {l["key"]: l for l in snap["lines"]}
        self.assertEqual((by["workflows:change-proof-1"]["kind"], by["workflows:change-proof-1"]["title"], by["workflows:change-proof-1"]["ws"]), ("done", "Run change-proof-1 of change finished at end", "change"))
        ended = by["workflows:a-node-start"]
        self.assertEqual((ended["kind"], ended["check"], ended["title"]), ("corrected", "failed", "Run a-node-start of lean-change was ended early at explore"))
        for line in snap["lines"]:  # every field the page reads, and nothing the page does not know
            self.assertEqual(set(line) - {"check"}, {"key", "kind", "ws", "time", "title", "detail", "tag", "source", "rev"})
            self.assertRegex(line["time"], r"^\d\d:\d\d$")
            self.assertEqual(len(line["rev"]), 12)

    def test_running_corrected_and_the_cap(self):
        runs = [run(n) for n in range(1, 13)]                       # 12 finished, oldest first
        runs.insert(3, run(100, "active", None, "build"))
        runs.append(run(101, "active", None, "verify"))
        runs.append(run(102, "final", "abandoned", "end"))
        _, snap = run_view(self.fix, {"operation": "list", "status": "completed", "result": runs})
        keys = [l["key"] for l in snap["lines"]]
        self.assertEqual(keys[:2], ["workflows:r101", "workflows:r100"], "runs that are going come first, newest first, and all of them are shown")
        self.assertEqual(len(keys), 2 + 10, "and the 10 newest runs that are not going")
        self.assertEqual(keys[2:5], ["workflows:r102", "workflows:r12", "workflows:r11"])
        by = {l["key"]: l for l in snap["lines"]}
        self.assertEqual((by["workflows:r100"]["kind"], by["workflows:r100"]["title"]), ("running", "Run r100 of change is at build"))
        self.assertEqual((by["workflows:r102"]["kind"], by["workflows:r102"].get("check")), ("corrected", None), "finished any way but completed")
        self.assertIn("abandoned", by["workflows:r102"]["detail"])
        self.assertNotIn("workflows:r1", keys, "older finished runs are left off")

    def test_the_rev_changes_with_the_run_and_not_with_the_clock(self):
        a = run_view(self.fix, {"operation": "list", "status": "completed", "result": [run(1, "active", None, "build")]})[1]["lines"][0]
        again = run_view(self.fix, {"operation": "list", "status": "completed", "result": [run(1, "active", None, "build")]})[1]["lines"][0]
        moved = run_view(self.fix, {"operation": "list", "status": "completed", "result": [run(1, "active", None, "verify")]})[1]["lines"][0]
        self.assertEqual(a["rev"], again["rev"])
        self.assertNotEqual(a["rev"], moved["rev"], "a run that moves on comes back flagged for a line the owner ticked")

    def test_a_view_that_cannot_be_read_is_ok_false_with_no_lines(self):
        for name, out, mode, why in (("the command fails", "", "fail", "exited 3: catalog is locked"), ("junk", "not json at all", "ok", "not JSON"),
                                     ("a list that is not a list", {"status": "completed", "result": {}}, "ok", "listed runs in a shape"),
                                     ("a run with no id", {"status": "completed", "result": [{"lifecycle": "active"}]}, "ok", "listed runs in a shape"),
                                     ("a run of a state this view does not know", {"status": "completed", "result": [run(1, "paused")]}, "ok", "listed runs in a shape"),
                                     ("not completed", {"status": "failed", "message": "no such database"}, "ok", "said failed: no such database"),
                                     ("not an object", [1], "ok", "not a run list"), ("the word null", "null", "ok", "not a run list")):
            with self.subTest(name):
                done, snap = run_view(self.fix, out, mode)
                self.assertEqual((done.returncode, snap["ok"], snap["lines"]), (0, False, []), "always exit 0 and one snapshot")
                self.assertIn(why, snap["error"])
                self.assertEqual(set(snap), {"view", "title", "read_at", "ok", "error", "lines"})
        shutil.rmtree(self.fix / "kit")
        done, snap = run_view(self.fix, REAL)
        self.assertEqual((snap["ok"], "could not start" in snap["error"]), (False, True), "no workflows command")
        (self.fix / "kit" / "bin").mkdir(parents=True)
        (self.fix / "kit" / "bin" / "workflows").write_text(FAKE % {"py": sys.executable})
        (self.fix / "kit" / "bin" / "workflows").chmod(0o755)
        (self.fix / "catalog.db").unlink()
        (self.fix / "argv").unlink(missing_ok=True)
        done = subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
                              env={"PATH": os.environ["PATH"], "HOME": str(self.fix / "home"), "AGENT_KIT": str(self.fix / "kit"), "WORKFLOWS_DATABASE": str(self.fix / "catalog.db"), "FAKE_FIX": str(self.fix)})
        snap = json.loads(done.stdout)
        self.assertEqual((snap["ok"], snap["lines"], "no workflows catalog" in snap["error"], (self.fix / "argv").exists()), (False, [], True, False), "a missing catalog is a fault, and the command is not run (it would make one)")

    def test_a_slow_command_is_cut_off(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("workflows_view", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.COMMAND_SECONDS = 1
        (self.fix / "mode").write_text("slow")
        (self.fix / "out").write_text("")
        os.environ["FAKE_FIX"] = str(self.fix)
        import datetime
        (self.fix / "catalog.db").write_text("")
        snap = module.snapshot(str(self.fix / "kit" / "bin" / "workflows"), str(self.fix / "catalog.db"), datetime.datetime.now(datetime.timezone.utc))
        self.assertEqual((snap["ok"], snap["lines"]), (False, []))
        self.assertIn("took over 1 seconds", snap["error"])

    def test_through_the_feed(self):
        sys.path.insert(0, str(HERE))
        import test_feed
        rig = test_feed.Rig()
        self.addCleanup(rig.close)
        rig.put("workflows-list.json", {"operation": "list", "status": "completed", "result": [run(1, "active", None, "build"), run(2)]})
        rig.view([])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual([k for k in rig.lines if k.startswith("workflows:")], ["workflows:r1", "workflows:r2"], "the run that is going first")
        self.assertEqual(rig.lines["workflows:r1"]["kind"], "running")
        self.assertEqual(rig.log()[-1]["views"]["workflows"], {"ok": True, "lines": 2})
        self.assertEqual(rig.page("page1", "views")["views"][1]["id"], "workflows")
        # the catalog cannot be read: one red line, nothing from the earlier read
        (rig.fix / "workflows-mode").write_text("fail")
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual([k for k in rig.lines if k.startswith(("workflows:", "view:"))], ["view:workflows"])
        self.assertIn("The workflows view cannot be read", rig.lines["view:workflows"]["title"])
        self.assertEqual(rig.log()[-1]["views"]["workflows"]["ok"], False)
        # the way back
        self.assertEqual(rig.feed("--off", "workflows").returncode, 0)
        rig.once()
        self.assertEqual([k for k in rig.lines if k.startswith(("workflows:", "view:"))], [])
        self.assertEqual(rig.log()[-1]["views_off"], ["workflows"])


def tidy():
    shutil.rmtree(SCRATCH, True)


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        tidy()

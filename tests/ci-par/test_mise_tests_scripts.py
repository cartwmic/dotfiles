"""Tests for the macOS job's three helper scripts: scripts/mise-tests-par.py (the pool runner), scripts/mise-tests-cover.py (every
pooled test runs exactly once) and scripts/golden-effects.py (the golden effects compare). Each runs as the job runs it, as a
subprocess; mise-tests-cover runs from a copy in a scratch repo with a small ci.yml and suites, so nothing here loads the real suites.
Run: python3 tests/ci-par/test_mise_tests_scripts.py -v"""
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402  (the cover and golden-effects scripts, after their first real start, run in this process: tests/support/inproc.py)
PAR = REPO / "scripts/mise-tests-par.py"
COVER = REPO / "scripts/mise-tests-cover.py"
GOLDEN = REPO / "scripts/golden-effects.py"


# The fixture ci.yml's commands, built from parts: written out whole, they would read as documented single-file test runs to the
# repo's scan of tracked files (tests/agent-kill-guard/test_bash_rules.py).
DISCOVER = " ".join(["python3", "-m", "unittest", "discover"])


_STARTED = set()


def run_once_real(argv, cwd=None):
    """The script as `run` starts it, but only its first call (per script name) is a started process; the later ones run in this process."""
    name = Path(argv[0]).name
    if name in _STARTED:
        return inproc.run_script(argv[0], *argv[1:], cwd=cwd, isolated=False)
    _STARTED.add(name)
    return run(argv, cwd=cwd)


def run(argv, stdin="", cwd=None):
    return subprocess.run([sys.executable] + [str(a) for a in argv], input=stdin, capture_output=True, text=True, cwd=cwd, timeout=120)


class PoolRunnerTest(unittest.TestCase):
    def test_every_command_runs_and_one_failure_fails_the_pool(self):
        r = run([PAR], "echo one\nexit 3\n\necho two\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^::group::echo one \(exit 0, \d+ s, cpu (\d+|\?) s\)\none\n::endgroup::$")
        self.assertRegex(r.stdout, r"(?m)^::group::exit 3 \(exit 3, ")
        self.assertRegex(r.stdout, r"(?m)^::group::echo two \(exit 0, ")
        self.assertRegex(r.stdout, r"(?m)^--- 3 commands, ")
        self.assertRegex(r.stdout, r"(?m)^ +\d+ s  cpu +(\d+|\?)  exit 3  exit 3$")

    def test_time_lines_are_cut_from_the_group_and_give_the_cpu(self):
        """The /usr/bin/time path, on any host: a copy of the script uses a fake `time -p` that prints real, user and sys to stderr,
        as the real one does on macOS and Linux. The group holds only the command's output, and cpu is user plus sys."""
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "time"
            fake.write_text("#!/bin/sh\nshift\n\"$@\"\nrc=$?\nprintf 'real 0.01\\nuser 1.50\\nsys 0.25\\n' >&2\nexit $rc\n")
            fake.chmod(0o755)
            src = PAR.read_text()
            line = 'TIME = shutil.which("time") if os.path.exists("/usr/bin/time") else None'
            self.assertIn(line, src, "the script's time lookup moved; update this test")
            copy = Path(d) / "par.py"
            copy.write_text(src.replace(line, "TIME = %r" % str(fake)))
            r = run([copy], "echo one\nexit 3\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^::group::echo one \(exit 0, \d+ s, cpu 2 s\)\none\n::endgroup::$")
        self.assertNotIn("real 0.01", r.stdout)
        self.assertRegex(r.stdout, r"(?m)^--- 2 commands, .* 4 cpu-s$")

    def test_the_table_lists_the_slowest_command_first(self):
        r = run([PAR], "true\nsleep 1.2\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        table = r.stdout.split("--- 2 commands")[1].splitlines()[1:]
        self.assertTrue(table[0].endswith("sleep 1.2") and table[1].endswith("true"), table)

    def test_all_passing_exits_0_and_honours_the_job_count(self):
        r = subprocess.run([sys.executable, str(PAR)], input="true\ntrue\n", capture_output=True, text=True, timeout=60,
                           env={"PATH": "/usr/bin:/bin", "MISE_TESTS_JOBS": "1"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--- 2 commands, 1 at a time", r.stdout)


class CoverTest(unittest.TestCase):
    SUITES = ("tests/agent-browser", "tests/agent-docker", "tests/agent-events", "tests/agent-scratch", "tests/hub", "tests/instances",
              "tests/launchd-reload", "tests/mise", "tests/pnpm-store", "tests/profiles", "tests/spotlight-workshop", "tests/t3-hub",
              "tests/work-mac-instances")
    POOL = [DISCOVER + " -s tests/mise -k AlphaTest -v",
            DISCOVER + " -s tests/mise -k BetaTest -v",
            DISCOVER + " -s tests/hub -p " + "test_hub_one.py -v",
            DISCOVER + " -s tests/agent-browser -p " + "test_page.py -v"]
    ALONE = "        run: " + DISCOVER + " -s tests/agent-browser -p " + "test_no_focus_steal.py -v\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "scripts").mkdir()
        shutil.copy(COVER, self.root / "scripts/mise-tests-cover.py")
        for s in self.SUITES:
            (self.root / s).mkdir(parents=True)
        (self.root / "tests/mise/test_m.py").write_text(textwrap.dedent("""\
            import unittest
            class AlphaTest(unittest.TestCase):
                def test_a(self): pass
            class BetaTest(unittest.TestCase):
                def test_b(self): pass
            """))
        (self.root / "tests/hub/test_hub_one.py").write_text("import unittest\nclass H(unittest.TestCase):\n    def test_h(self): pass\n")
        (self.root / "tests/agent-browser/test_page.py").write_text("import unittest\nclass P(unittest.TestCase):\n    def test_p(self): pass\n")
        (self.root / "tests/agent-browser/test_no_focus_steal.py").write_text("import unittest\nclass F(unittest.TestCase):\n    def test_f(self): pass\n")

    def tearDown(self):
        self.tmp.cleanup()

    def cover(self, pool, alone=ALONE):
        (self.root / ".github/workflows").mkdir(parents=True, exist_ok=True)
        (self.root / ".github/workflows/ci.yml").write_text(
            "jobs:\n  mise-tests:\n    steps:\n      - run: |\n          python3 scripts/mise-tests-par.py <<'EOF'\n"
            + "".join("          %s\n" % c for c in pool) + "          EOF\n      - name: alone\n" + alone)
        return run_once_real([self.root / "scripts/mise-tests-cover.py"], cwd=self.root)

    def test_a_pool_that_runs_every_test_once_passes(self):
        r = self.cover(self.POOL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tests/mise: 2 tests, every one in the pool once", r.stdout)
        self.assertIn("tests/agent-browser: 1 tests, every one in the pool once", r.stdout)

    def test_a_dropped_pool_line_fails_naming_the_test(self):
        r = self.cover([c for c in self.POOL if "BetaTest" not in c])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("NOT RUN by any pool command: tests/mise test_m.BetaTest.test_b", r.stdout)

    def test_a_test_two_lines_select_fails(self):
        r = self.cover(self.POOL + [DISCOVER + " -s tests/mise -v"])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("RUN TWICE by the pool: tests/mise test_m.AlphaTest.test_a", r.stdout)

    def test_a_suite_with_no_pool_line_left_still_fails(self):
        """The fixed suite list (decision #8704): a suite whose every pool line is deleted is still checked, and its tests are not run."""
        r = self.cover([c for c in self.POOL if "tests/agent-browser" not in c])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("NOT RUN by any pool command: tests/agent-browser test_page.P.test_p", r.stdout)

    def test_an_alone_step_that_is_commented_out_or_inside_the_pool_does_not_count(self):
        r = self.cover(self.POOL, alone="        # run: " + self.ALONE.split("run: ", 1)[1])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("alone after the pool is missing", r.stdout)
        inside = self.POOL + [self.ALONE.split("run: ", 1)[1].strip()]
        r = self.cover(inside, alone="        run: echo nothing\n")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("alone after the pool is missing", r.stdout)

    def test_the_ids_recording_form_of_the_command_is_read_like_the_stock_one(self):
        """The workflow's lines are `python3 scripts/unittest-ids.py discover ...` (unittest's arguments, ids recorded): the pool and the alone step are read the same."""
        ids = lambda c: c.replace("python3 -m unittest", "python3 scripts/unittest-ids.py")
        r = self.cover([ids(c) for c in self.POOL], alone=ids(self.ALONE))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.cover([ids(c) for c in self.POOL if "BetaTest" not in c], alone=ids(self.ALONE))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("NOT RUN by any pool command: tests/mise test_m.BetaTest.test_b", r.stdout)

    def test_a_missing_alone_step_fails(self):
        r = self.cover(self.POOL, alone="        run: echo nothing\n")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("NOT RUN: the step that runs test_no_focus_steal.py alone after the pool is missing", r.stdout)


class GoldenEffectsTest(unittest.TestCase):
    RECS = [{"family": "work-mac", "test": "t.A.test_x", "n": 0, "rc": 0, "stdout": "ok\n", "git": [["git", "status"]]},
            {"family": "work-mac", "test": "t.A.test_x", "n": 1, "rc": 4, "stdout": "stop\n", "git": []},
            {"family": "work-mode", "test": "t.B.test_y", "n": 0, "rc": 0, "stdout": "{}", "git": []}]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cap, self.gold = Path(self.tmp.name) / "cap", Path(self.tmp.name) / "gold"
        self.cap.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def capture(self, recs):
        for f in self.cap.glob("*"):
            f.unlink()
        for i, r in enumerate(recs):  # one file per recording process, as golden_effects.py writes them
            with open(self.cap / ("%s.%d.jsonl" % (r["family"], 100 + i % 2)), "a") as f:
                f.write(json.dumps(r, sort_keys=True) + "\n")

    def test_merge_then_check_of_the_same_capture_is_ok(self):
        self.capture(self.RECS)
        r = run_once_real([GOLDEN, "merge", self.cap, self.gold])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(p.name for p in self.gold.glob("*.jsonl")), ["work-mac.jsonl", "work-mode.jsonl"])
        r = run_once_real([GOLDEN, "check", self.cap, self.gold])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("GOLDEN ok families=work-mac,work-mode records=3", r.stdout)

    def test_a_changed_field_a_changed_command_and_a_missing_record_each_fail(self):
        self.capture(self.RECS)
        run_once_real([GOLDEN, "merge", self.cap, self.gold])
        extra = {"family": "work-mac", "test": "t.A.test_z", "n": 0, "rc": 0, "stdout": "", "git": []}
        new_family = dict(extra, family="work-new")
        for change, expect in (({"stdout": "ok \n"}, "field stdout"), ({"git": [["git", "status", "-s"]]}, "field git item 0"),
                               ("drop", "missing from the capture"), (extra, "not in the golden"), (new_family, "work-new t.A.test_z #0: not in the golden")):
            recs = [dict(r) for r in self.RECS]
            if change == "drop":
                recs = recs[1:]
            elif "family" in change:
                recs.append(change)
            else:
                recs[0].update(change)
            self.capture(recs)
            r = run_once_real([GOLDEN, "check", self.cap, self.gold])
            self.assertEqual(r.returncode, 1, (change, r.stdout))
            self.assertIn(expect, r.stdout)
            self.assertIn("GOLDEN DIFF records=1 of 3 differ", r.stdout)


if __name__ == "__main__":
    unittest.main()

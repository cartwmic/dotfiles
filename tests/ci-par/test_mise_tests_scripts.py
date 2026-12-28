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
PAR = REPO / "scripts/mise-tests-par.py"
COVER = REPO / "scripts/mise-tests-cover.py"
GOLDEN = REPO / "scripts/golden-effects.py"


# The fixture ci.yml's commands, built from parts: written out whole, they would read as documented single-file test runs to the
# repo's scan of tracked files (tests/agent-kill-guard/test_bash_rules.py).
DISCOVER = " ".join(["python3", "-m", "unittest", "discover"])


def run(argv, stdin="", cwd=None):
    return subprocess.run([sys.executable] + [str(a) for a in argv], input=stdin, capture_output=True, text=True, cwd=cwd, timeout=120)


class PoolRunnerTest(unittest.TestCase):
    def test_one_mac_job_runs_the_whole_pool_and_checks_every_golden_record(self):
        """One runner, and no step picks a part of the pool or of the records. (CoverTest: every test is in the pool once.)"""
        text = (REPO / ".github/workflows/ci.yml").read_text().split("\n  mise-tests:\n", 1)[1].split("\n  ci-ok:\n", 1)[0]
        job = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        head, *steps = job.split("\n      - ")
        self.assertNotIn("strategy:", head)
        compare, = (step for step in steps if "golden-effects.py check" in step)
        self.assertIn("if: ${{ !cancelled() }}", compare, "it also runs, and counts, when a test failed")
        self.assertNotIn("continue-on-error", compare)
        self.assertEqual(compare.split("golden-effects.py check", 1)[1].split(), ['"$RUNNER_TEMP/golden-effects"', "tests/golden-effects"])

    def test_every_command_runs_and_one_failure_fails_the_pool(self):
        r = run([PAR], "echo one\nexit 3\n\necho two\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^::group::echo one \(exit 0, \d+ s, cpu (\d+|\?) s\)\none\n::endgroup::$")
        self.assertRegex(r.stdout, r"(?m)^::group::exit 3 \(exit 3, ")
        self.assertRegex(r.stdout, r"(?m)^::group::echo two \(exit 0, ")
        self.assertRegex(r.stdout, r"(?m)^--- 3 commands, ")
        self.assertRegex(r.stdout, r"(?m)^ +\d+ s  cpu +(\d+|\?)  exit 3  exit 3$")

    def test_later_output_cannot_hide_the_failed_test_and_error(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "test_setup.py").write_text(textwrap.dedent("""\
                import unittest

                class Setup(unittest.TestCase):
                    @unittest.expectedFailure
                    def test_unexpected(self):
                        pass

                    def test_record(self):
                        self.fail("missing setup record")

                    def test_script(self):
                        raise RuntimeError("setup stopped")
            """))
            commands = f"echo runtime-unavailable >&2; exit 7\n{DISCOVER} -k test_unexpected -v\n{DISCOVER} -k test_record -k test_script -v\npython3 -c 'print(4096 * \"passed task\")'\n"
            r = subprocess.run([sys.executable, str(PAR)], input=commands, cwd=d, capture_output=True,
                               text=True, timeout=60, env={"PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
                                                         "MISE_TESTS_JOBS": "1"})
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertGreater(r.stdout.count("passed task"), 4000)
        tail = r.stdout[-32000:]
        for detail in ("UNEXPECTED SUCCESS: test_unexpected", "\nruntime-unavailable\n", "FAIL: test_record", "AssertionError: missing setup record",
                       "ERROR: test_script", "RuntimeError: setup stopped"):
            self.assertIn(detail, tail, detail)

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
        # real-clock: make the measured duration distinguishable from the fast command
        r = run([PAR], "true\nsleep 1.2\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        table = r.stdout.split("--- 2 commands")[1].splitlines()[1:]
        # real-clock: the assertion matches the exact timed command in the output
        self.assertTrue(table[0].endswith("sleep 1.2") and table[1].endswith("true"), table)

    def test_all_passing_exits_0_and_honours_the_job_count(self):
        r = subprocess.run([sys.executable, str(PAR)], input="true\ntrue\n", capture_output=True, text=True, timeout=60,
                           env={"PATH": "/usr/bin:/bin", "MISE_TESTS_JOBS": "1"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--- 2 commands, 1 at a time", r.stdout)

    def test_shared_source_dir_and_warm_pycache_are_created_shared_and_cleaned_up(self):
        env = {"PATH": "/usr/bin:/bin", "MISE_TESTS_JOBS": "2"}
        cmds = "\n".join('printf "SRC=%s PYC=%s\\n" "$DOTFILES_TEST_SOURCE_DIR" "$PYTHONPYCACHEPREFIX"' for _ in range(4)) + "\n"
        r = subprocess.run([sys.executable, str(PAR)], input=cmds, capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        srcs = {line.split("SRC=", 1)[1].split(" PYC=", 1)[0] for line in r.stdout.splitlines() if line.startswith("SRC=")}
        pycs = {line.split(" PYC=", 1)[1] for line in r.stdout.splitlines() if line.startswith("SRC=")}
        self.assertEqual(len(srcs), 1, srcs)
        self.assertEqual(len(pycs), 1, pycs)
        src, pyc = next(iter(srcs)), next(iter(pycs))
        self.assertTrue(src and not Path(src).exists(), "owned source dir should be removed on exit: " + src)
        self.assertTrue(pyc and not Path(pyc).exists(), "owned pycache dir should be removed on exit: " + pyc)

    def test_caller_source_dir_is_preserved_not_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"PATH": "/usr/bin:/bin", "MISE_TESTS_JOBS": "1", "DOTFILES_TEST_SOURCE_DIR": d}
            r = subprocess.run([sys.executable, str(PAR)], input='printf "SRC=%s\\n" "$DOTFILES_TEST_SOURCE_DIR"\n',
                               capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("SRC=" + d, r.stdout)
            self.assertTrue(Path(d).is_dir())


class MacTimesTest(unittest.TestCase):
    """You open a finished run and read how long the Mac job waited for a machine and how long it ran: the step of ci-ok, on job lists as GitHub gives them."""

    @staticmethod
    def job(name, created, started, completed, runner="GitHub Actions 1"):
        clock = "2026-12-23T%sZ".__mod__
        return {"name": name, "conclusion": "success" if runner else "skipped", "runner_name": runner, "created_at": clock(created), "started_at": clock(started), "completed_at": clock(completed)}

    def read(self, jobs, attempt="1"):
        step = (REPO / ".github/workflows/ci.yml").read_text().split("      - name: Report how long the Mac job waited and ran\n", 1)[1].split("\n      - ", 1)[0]
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "jobs.json").write_text(json.dumps({"jobs": jobs}))
            gh, summary = Path(d) / "gh", Path(d) / "summary"
            gh.write_text('#!/bin/sh\ncase "$2" in\n  repos/o/r/actions/runs/7/attempts/%s/jobs*) cat "$(dirname "$0")/jobs.json" ;;\n  *) exit 1 ;;\nesac\n' % attempt)
            gh.chmod(0o755)
            r = subprocess.run([sys.executable, "-c", textwrap.dedent(step.split("        run: |\n", 1)[1])], capture_output=True, text=True, timeout=60,
                               env={"PATH": d + ":/usr/bin:/bin", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": attempt, "GITHUB_STEP_SUMMARY": str(summary)})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(summary.read_text(), r.stdout)
        return r.stdout.strip()

    def test_a_full_run(self):
        mac = self.job("mise-tests", "10:00:00", "10:05:06", "10:08:30")
        linux = [self.job("linux-1", "10:00:00", "10:00:04", "10:03:00"), self.job("linux-2", "10:00:00", "10:00:09", "10:03:30")]
        self.assertEqual(self.read([*linux, mac]), "The Mac job waited 306s for a machine and ran 204s. It ended 300s after the last Linux job.")

    def test_a_push_to_main_that_reuses_a_run(self):
        skipped = [self.job(name, "10:00:00", "10:00:00", "10:00:00", runner=None) for name in ("mise-tests", "linux-${{ matrix.shard }}")]
        self.assertEqual(self.read(skipped), "No Mac job ran in this attempt.")

    def test_a_rerun_of_the_failed_jobs(self):
        """The jobs that are not repeated are listed again with a new created_at and their old times."""
        old, new = ("10:30:05", "10:01:00", "10:04:00"), ("10:30:05", "10:30:15", "10:33:15")
        self.assertEqual(self.read([self.job("mise-tests", *new), self.job("linux-1", *old)], "2"), "The Mac job waited 10s for a machine and ran 180s.")
        self.assertEqual(self.read([self.job("mise-tests", *new), self.job("linux-1", *new)], "2"), "The Mac job waited 10s for a machine and ran 180s.")
        self.assertEqual(self.read([self.job("mise-tests", *old), self.job("linux-1", *new)], "2"), "No Mac job ran in this attempt.")


class CoverTest(unittest.TestCase):
    SUITES = ("tests/agent-browser", "tests/agent-docker", "tests/agent-events", "tests/agent-scratch", "tests/hub", "tests/instances",
              "tests/launchd-reload", "tests/mise", "tests/pnpm-store", "tests/profiles", "tests/spotlight-workshop", "tests/t3-hub")
    POOL = [DISCOVER + " -s tests/mise -k AlphaTest -v",
            DISCOVER + " -s tests/mise -k BetaTest -v",
            DISCOVER + " -s tests/hub -p " + "test_hub_one.py -v",
            DISCOVER + " -s tests/agent-browser -p " + "test_page.py -v"]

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

    def tearDown(self):
        self.tmp.cleanup()

    def cover(self, pool):
        (self.root / ".github/workflows").mkdir(parents=True, exist_ok=True)
        (self.root / ".github/workflows/ci.yml").write_text(
            "jobs:\n  mise-tests:\n    steps:\n      - run: |\n          python3 scripts/mise-tests-par.py <<'EOF'\n"
            + "".join("          %s\n" % c for c in pool) + "          EOF\n")
        return run([self.root / "scripts/mise-tests-cover.py"], cwd=self.root)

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
        r = run([GOLDEN, "merge", self.cap, self.gold])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(p.name for p in self.gold.glob("*.jsonl")), ["work-mac.jsonl", "work-mode.jsonl"])
        r = run([GOLDEN, "check", self.cap, self.gold])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("GOLDEN ok families=work-mac,work-mode records=3", r.stdout)

    def test_a_changed_field_a_changed_command_and_a_missing_record_each_fail(self):
        self.capture(self.RECS)
        run([GOLDEN, "merge", self.cap, self.gold])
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
            r = run([GOLDEN, "check", self.cap, self.gold])
            self.assertEqual(r.returncode, 1, (change, r.stdout))
            self.assertIn(expect, r.stdout)
            self.assertIn("GOLDEN DIFF records=1 of 3 differ", r.stdout)


if __name__ == "__main__":
    unittest.main()

"""Tests for `kgate test` and the days of `kgate report` (docs/kgate.md, "kgate test" and "Report").

The functions that decide (what was typed -> what runs, the output -> how many skipped, the records -> one row per day) are called directly. The command itself runs through
kgate's own main with the fake cluster of test_kgate, and its scratch lock and a limit of a second stand in for the computer's lock and the minute.
"""
import datetime
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kgate as T  # noqa: E402
import inproc  # noqa: E402

K = T.K
# test_kgate deletes its rendered script when its own module ends, which can come before this module runs, so render a copy here (as test_report does).
if T.SCRIPT_IS_SHARED:
    SCRIPT = T.SCRIPT
else:
    _SCRIPT_DIR = tempfile.mkdtemp(prefix="kgate-test-script-")
    SCRIPT = Path(_SCRIPT_DIR) / "kgate"
    SCRIPT.write_text(T.render_script("personal"))
    SCRIPT.chmod(0o755)


def tearDownModule():
    if not T.SCRIPT_IS_SHARED:
        shutil.rmtree(_SCRIPT_DIR, True)


def write(folder, files):
    for name, text in files.items():
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


UNITTEST = "python3 -m unittest discover"   # what kgate runs for unittest. Apart from its arguments, so no line here reads as a command to type (test_bash_rules scans for those)
UNIT = "import unittest\nclass C(unittest.TestCase):\n    def test_a(self):\n        pass\n"


class Plan(unittest.TestCase):
    """What was typed -> (folder it runs in, command, one named test?)."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="kt-plan-")).resolve()
        self.addCleanup(shutil.rmtree, self.repo, True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        T.git(self.repo, "config", "remote.origin.url", "https://github.com/cartwmic/repo")   # ours: an unknown repository runs no test here (test_any_repository.py)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)

    def plan(self, *typed):
        cwd, cmd, one, self.said, self.settings = K.test_plan(list(typed))
        return os.path.relpath(cwd, self.repo), " ".join(cmd), one

    def refused(self, *typed):
        with self.assertRaises(K.Refused) as got:
            K.test_plan(list(typed))
        self.assertNotIn("\n", str(got.exception))
        self.assertRegex(str(got.exception), "type |run it with")
        return str(got.exception)

    def test_a_unittest_file_a_name_and_a_folder(self):
        write(self.repo, {"tests/x/test_y.py": UNIT})
        file = UNITTEST + " -s tests/x -p test_y.py"
        self.assertEqual(self.plan("tests/x/test_y.py"), (".", file, False))
        for typed in (["tests/x/test_y.py", "C.test_a"], ["tests/x/test_y.py::C::test_a"], ["tests/x/test_y.py", "test_y.C.test_a"], [str(self.repo / "tests/x/test_y.py"), "C::test_a"]):
            self.assertEqual(self.plan(*typed), (".", file + " -k *.C.test_a", True), typed)
        self.assertEqual(self.plan("tests/x/test_y.py", "C"), (".", file + " -k *.C.*", False), "a whole class is not one named test")
        self.assertEqual(self.plan("tests/x"), (".", UNITTEST + " -s tests/x", False))
        self.assertTrue(self.settings, "a repository of ours needs no settings file (without that rule: test_any_repository.WayBack)")

    def test_folder_discovery_uses_the_checkout_runner_only_for_whole_folders(self):
        folder = "tests/t3-workflows"
        write(self.repo, {folder + "/test_y.py": UNIT})
        scripts = ["scripts/ci-par.py", "scripts/ci-par-suites.py"]
        for script in scripts:
            write(self.repo, {script: (Path(__file__).resolve().parents[2] / script).read_text()})
        _, cmd, *_ = K.test_plan([folder])
        expected = ["python3", scripts[0], "--folder", folder]
        for args in (cmd, [*cmd, "-v"], cmd[:4] + ["./" + folder + "/"], cmd[:4] + ["-s" + folder], cmd[:4] + ["--start-directory=" + folder]):
            self.assertEqual(K.folder_command(args, str(self.repo), scripts), expected)
        for args in (cmd + ["-k", "abc"], cmd + ["-p", "test_y.py"], ["sh", "-c", " ".join(cmd)]):
            self.assertEqual(K.folder_command(args, str(self.repo), scripts), args)
        self.assertEqual(K.folder_command(cmd, str(self.repo), []), cmd)
        for path in (folder, folder + "/", "./" + folder, "tests//t3-workflows/.", str(self.repo / folder)):
            for args in ([path], ["--folder", path], ["--folder=" + path]):
                self.assertTrue(K.workflow_pool(["python3", "./" + scripts[0], *args], str(self.repo)), args)
        for args in ([folder, "tests/x"], [folder + ":test_y.py"], ["--per-test", folder], ["tests/x"], ["missing/../" + folder]):
            self.assertFalse(K.workflow_pool(["python3", scripts[0], *args], str(self.repo)), args)

        os.chdir(self.repo / "tests")
        self.assertTrue(K.workflow_pool(["python3", "../scripts/ci-par.py", "t3-workflows/"], str(self.repo)))
        self.assertEqual(K.folder_command(cmd[:4] + ["-s", "t3-workflows/"], str(self.repo), scripts),
                         ["python3", "../scripts/ci-par.py", "--folder", "t3-workflows"])

    def test_a_path_is_read_from_the_folder_it_was_typed_in(self):
        write(self.repo, {"tests/x/test_y.py": UNIT})
        os.chdir(self.repo / "tests" / "x")
        self.assertEqual(self.plan("test_y.py"), (".", UNITTEST + " -s tests/x -p test_y.py", False))

    def test_pytest_where_the_repo_sets_it_up_or_the_file_imports_it(self):
        write(self.repo, {"evals/pyproject.toml": "[tool.pytest.ini_options]\n", "evals/uv.lock": "", "evals/tests/test_y.py": UNIT, "tests/test_z.py": "import pytest\n"})
        self.assertEqual(self.plan("evals/tests/test_y.py", "C.test_a[1.5-x]"), ("evals", "uv run python3 -m pytest tests/test_y.py::C::test_a[1.5-x]", True))
        self.assertEqual(self.plan("evals/tests"), ("evals", "uv run python3 -m pytest tests", False))
        self.assertEqual(self.plan("tests/test_z.py"), (".", "python3 -m pytest tests/test_z.py", False))

    def test_javascript_runs_with_the_runner_the_file_imports(self):
        write(self.repo, {"package.json": '{"devDependencies": {"vitest": "1"}}', "src/a.test.ts": 'import { it } from "vitest"\n', "src/b.test.ts": "it('x')\n",
                          "n/a.test.mjs": "import test from 'node:test'\n", "n/b.test.ts": "import test from 'node:test'\n", "b/a.test.ts": 'import { test } from "bun:test"\n'})
        self.assertEqual(self.plan("src/a.test.ts"), (".", "npx vitest run src/a.test.ts", False))
        self.assertEqual(self.plan("src/b.test.ts", "adds 1+1"), (".", r"npx vitest run src/b.test.ts -t adds 1\+1", True))
        self.assertEqual(self.plan("n/a.test.mjs"), (".", "node --test n/a.test.mjs", False))
        self.assertEqual(self.plan("n/b.test.ts", "one"), (".", "node --experimental-strip-types --test --test-name-pattern one n/b.test.ts", True))
        self.assertEqual(self.plan("n"), (".", "node --experimental-strip-types --test n/a.test.mjs n/b.test.ts", False))
        self.assertEqual(self.plan("b/a.test.ts"), (".", "bun test ./b/a.test.ts", False))
        self.assertIn("vitest", self.refused("."))

    def test_what_it_cannot_place_is_refused_with_what_to_type(self):
        write(self.repo, {"tests/test_a.py": UNIT, "tests/b.test.mjs": "import 'node:test'\n", "lib/x.py": "", "deep/one/test_c.py": UNIT, "src/a.test.ts": "it('x')\n"})
        self.refused()
        self.refused("-v", "tests/test_a.py")
        self.refused("tests/test_a.py", "lib/x.py")
        self.refused("tests/test_a.py", "C.test_a", "C.test_b")
        self.refused("tests/test_a.py", "not a name")
        self.refused("lib/x.py")
        self.refused("lib")
        self.refused("tests/test_nope.py")
        self.refused("deep/one", "C.test_a")
        self.assertIn("kgate test deep/one", self.refused("deep"))
        self.assertIn("type one file at a time", self.refused("tests"))
        self.assertIn("vitest", self.refused("src/a.test.ts"))

    def test_a_folder_says_which_folders_below_it_do_not_run(self):
        write(self.repo, {"tests/test_a.py": UNIT, "tests/pkg/__init__.py": "", "tests/pkg/test_b.py": UNIT, "tests/loose/test_c.py": UNIT})
        self.plan("tests")
        self.assertIn("tests/loose", self.said)
        self.assertNotIn("tests/pkg", self.said)


class Skips(unittest.TestCase):
    def test_each_runners_summary(self):
        for text, want in (
                ("Ran 3 tests in 0.001s\n\nOK (skipped=2)\n", 2), ("Ran 3 tests in 0.001s\n\nOK\n", 0), ("Ran 9 tests in 1.2s\n\nFAILED (failures=1, skipped=4)\n", 4),
                ("===== 3 passed, 2 skipped in 0.12s =====\n", 2), ("1 failed, 3 passed in 0.12s\n", 0),
                ("# tests 2\n# skipped 1\n# todo 0\n", 1), ("\u2139 tests 2\n\u2139 skipped 0\n", 0),
                (" Test Files  1 passed (1)\n      Tests  4 passed | 3 skipped (7)\n", 3), ("\x1b[2m      Tests \x1b[22m \x1b[32m4 passed\x1b[39m (4)\n", 0),
                (" 3 pass\n 1 skip\n 0 fail\n", 1), (" 3 pass\n 0 fail\n", 0)):
            self.assertEqual(K.skipped_tests(text), want, text)

    def test_what_the_tests_printed_can_stand_between_the_two_lines_of_a_summary(self):
        # a job writes one stream: what the tests printed comes out when the runner ends, after "Ran" and before its result
        self.assertEqual(K.skipped_tests("Ran 150 tests in 11.091s\n\n\nrules: 140   lag: 25\n  lag  A-01\nOK (skipped=4)\n"), 4)
        self.assertEqual(K.skipped_tests("Ran 9 tests in 1.0s\n\nOK\nprinted by a test\nFAILED (failures=1, skipped=9)\n"), 9, "an OK that a test printed is not the result")
        self.assertIsNone(K.skipped_tests("Ran 9 tests in 1.0s\n\nprinted by a test\nOKAY then\n"), "no result line: unknown")

    def test_no_summary_is_unknown_and_never_0(self):
        self.assertIsNone(K.skipped_tests("Traceback: no module\n0 skipped, said a log line\n"))
        self.assertIn("skips unknown", K.test_line("here", 1, "boom\n"))

    def test_the_last_summary_counts(self):
        self.assertEqual(K.skipped_tests("Ran 1 test in 0.1s\n\nOK (skipped=1)\nlater\nRan 5 tests in 0.1s\n\nOK\n"), 0)

    def test_a_name_that_matches_no_javascript_test_is_said(self):
        # node v26 with a --test-name-pattern that matches nothing: it exits 0 and counts the file as one test that passed
        none = "\u2714 x.test.ts (150.584891ms)\n\u2139 tests 1\n\u2139 suites 0\n\u2139 pass 1\n\u2139 skipped 0\n"
        self.assertIn("NO TEST RAN", K.test_line("here", 0, none))
        self.assertIn("NO TEST RAN", K.test_line("here", 0, "      Tests  4 skipped (4)\n"))
        for ran in (none.replace("x.test.ts", "one"), "      Tests  1 passed | 3 skipped (4)\n", "Ran 1 test in 0.1s\n\nOK\n"):
            self.assertNotIn("NO TEST RAN", K.test_line("here", 0, ran), ran)


class LastLine(unittest.TestCase):
    """The last line of a run that kgate ended itself. NEVER RAN is a promise that the test did not start; in doubt it is NO RESULT."""

    def test_the_words(self):
        self.assertEqual(K.no_result("no place\nmore", False), "NEVER RAN (neither a pass nor a fail): no place")
        self.assertEqual(K.no_result("interrupted (SIGTERM)", True), "NO RESULT (neither a pass nor a fail): interrupted (SIGTERM)")

    def test_a_test_that_was_stopped_here_first_says_both(self):
        """It got no place on the cluster, and it did run here for a while: both are true. Once a pod was given it, that is what counts."""
        self.assertEqual(K.no_result("quota not available\nmore", False, ran_here=True), "NEVER RAN on the cluster (neither a pass nor a fail): it got no place there; "
                         "before that it ran here until its minute was up and was stopped, which is no result: quota not available")
        self.assertEqual(K.no_result("interrupted (SIGTERM)", True, ran_here=True), "NO RESULT (neither a pass nor a fail): interrupted (SIGTERM)")

    def test_a_lost_answer_does_not_say_when_the_test_ended(self):
        """The test can have finished: only its answer is missing."""
        self.assertEqual(K.no_result("lost the pod before CMD finished (kubectl exit 255)", True, True),
                         "NO RESULT (neither a pass nor a fail): no result came back from the pod, and how far the test got is not known")

    def test_from_the_hand_over_on_it_never_says_never_ran(self):
        """The mark is set before the connection opens, and it stays when a second pod is asked for and never comes."""
        class Broken:
            def exec_script(self, _):
                at_hand_over.append(job.given)
                raise OSError("no process")
        at_hand_over, job = [], K.TestJob.__new__(K.TestJob)
        job.id, job.cluster = "kgate-1-1", Broken()
        self.assertFalse(job.given)
        with self.assertRaises(OSError):
            job.execute(b"")
        self.assertEqual((at_hand_over, job.given), ([True], True))
        self.assertTrue(K.no_result("quota not available within 3s", job.given, job.lost).startswith("NO RESULT"))

    def test_only_a_job_that_ended_as_lost_is_marked_lost(self):
        class Ends(K.Job):
            def run(self):
                raise self.error
        class Tried(K.TestJob, Ends):
            pass
        for error, lost in ((K.Lost("lost the pod before CMD finished"), True), (K.Unavailable("evicted: disk"), False)):
            job = Tried.__new__(Tried)
            job.error = error
            with self.assertRaises(K.Unavailable) as got:
                job.run()
            self.assertEqual((job.lost, got.exception), (lost, error))


class Below(unittest.TestCase):
    def test_every_process_under_one(self):
        self.assertEqual(K.below(10, [(11, 10), (12, 11), (13, 12), (20, 1), (21, 20), (10, 1)]), {11, 12, 13})


UTC = datetime.timezone.utc


def counters(hours, throttled=0, periods=0, boot="b1"):
    return {"boot": boot, "period_usec": 100000, "usage_usec": int(hours * 3.6e9), "nr_throttled": throttled, "nr_periods": periods}


class Days(unittest.TestCase):
    NOW = datetime.datetime(2026, 11, 19, 12, 0, tzinfo=UTC)

    def days(self, records=(), here=(), live=None, days=7):
        return {r["day"]: r for r in K.report_days(list(records), list(here), live, self.NOW, days, UTC)}

    def test_hours_are_the_difference_between_records_of_one_boot(self):
        rows = self.days(here=[{"end": "2026-11-19T01:00:00Z", "agents_cpu": counters(100)}, {"end": "2026-11-19T03:00:00Z", "agents_cpu": counters(104)},
                               {"end": "2026-11-19T05:00:00Z", "agents_cpu": counters(1, boot="b2")}], live=counters(2.5, boot="b2"))
        self.assertEqual(rows["2026-11-19"]["agents_cpu_h"], 5.5)   # 4 of the first boot and 1.5 of the second; nothing across the restart
        self.assertEqual(rows["2026-11-19"]["measured_pct"], 75)   # 2 h and 7 h of 12
        self.assertIsNone(rows["2026-11-19"]["held_h"], "no period was counted: there was no limit")

    def test_a_difference_across_midnight_is_split_by_time_and_a_day_without_records_is_shown(self):
        rows = self.days(here=[{"end": "2026-11-16T23:00:00Z", "agents_cpu": counters(0)}, {"end": "2026-11-18T01:00:00Z", "agents_cpu": counters(26)}])
        self.assertEqual([rows["2026-11-%d" % d]["agents_cpu_h"] for d in (16, 17, 18, 19)], [1.0, 24.0, 1.0, None])
        self.assertEqual(rows["2026-11-17"]["records"], 0)
        text = "\n".join(K.report_days_text(list(rows.values())))
        self.assertRegex(text, r"2026-11-17 .*no records")
        self.assertRegex(text, r"2026-11-19 +- .*incomplete")

    def test_time_held_is_the_throttled_periods_times_the_period(self):
        rows = self.days(here=[{"end": "2026-11-19T01:00:00Z", "agents_cpu": counters(1, 1000, 5000)}, {"end": "2026-11-19T02:00:00Z", "agents_cpu": counters(2, 19000, 41000)}])
        self.assertEqual(rows["2026-11-19"]["held_h"], 0.5)   # 18000 periods of 0.1 s

    def test_no_job_share_and_waits(self):
        job = lambda start, end, wait=None, node="n1": {"start": "2026-11-19T%s:00Z" % start, "end": "2026-11-19T%s:00Z" % end, "node": node, "queue_wait_s": wait}
        rows = self.days([job("00:00", "02:00", 3600), job("01:30", "03:00"), job("04:00", "05:00", 3600, node=None)])
        day = rows["2026-11-19"]
        self.assertEqual(day["no_job_pct"], 83)   # 01:00 to 03:00 of 12 hours: the hour of waiting is no job, the overlap counts once, the job with no place not at all
        self.assertEqual((day["jobs"], day["wait_median_s"], day["wait_p90_s"]), (3, 3600, 3600))

    def test_nothing_recorded_gives_no_rows(self):
        self.assertEqual(self.days(live=counters(5)), {})
        self.assertEqual(K.report_days_text([]), [])


class Counters(unittest.TestCase):
    def test_the_groups_files(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(K.agents_cpu(d), "no such group: a Mac, a pod")
            write(d, {"cpu.stat": "usage_usec 7\nuser_usec 3\nnr_periods 5\nnr_throttled 2\nthrottled_usec 99\n", "cpu.max": "max 100000\n"})
            got = K.agents_cpu(d)
        self.assertEqual({k: v for k, v in got.items() if k != "boot"}, {"period_usec": 100000, "usage_usec": 7, "nr_throttled": 2, "nr_periods": 5})


SLOW = '''import os, signal, subprocess, sys, unittest
class C(unittest.TestCase):
    def test_slow(self):
        if not os.environ.get("KGATE_OUT"):   # here: say it passed, leave a process in a session of its own whose parent is gone, and never end
            print("PASSED HERE", flush=True)
            # real-clock: The orphan must survive its parent and have a finite lifetime if cleanup fails.
            start = "import subprocess; print(subprocess.Popen(['sleep', '600'], start_new_session=True, stdout=subprocess.DEVNULL).pid)"
            pid = subprocess.check_output([sys.executable, "-c", start], text=True)
            with open(%r, "w") as f:
                f.write("%%d %%s" %% (os.getpid(), pid))
            signal.pause()
        self.fail("THE CLUSTER RAN IT")
'''

# kgate's clock for a slow test: 0 until it wrote its ids (its start may take any time), then 59 s at one look and 60 s at the next. The file says that kgate looked at 60 s.
A_MINUTE = '''clock, ids = K.time, %r
class Minute:
    at, end = 0, None
    __getattr__ = lambda self, name: getattr(clock, name)
    def monotonic(self):
        if self.end is None and K.read_text(ids).endswith("\\n"):
            self.at = 60 if self.at else 59
            if self.at == 60:
                self.end = clock.monotonic()
                open(ids + ".minute", "w").close()
        return self.at + (clock.monotonic() - self.end if self.end is not None else 0)
K.time = Minute()
'''


class Command(unittest.TestCase):
    """The command, through kgate's main, with the fake cluster."""
    for _name in ("kgate_popen", "records", "calls", "op_env", "profile"):
        locals()[_name] = getattr(T.Black, _name)
    limit, setup = 60, ""

    def setUp(self):
        T.Black.setUp(self)
        self.lock = self.tmp / "tests.lock"
        self.pids = self.tmp / "pids"
        write(self.repo, {"tests/x y/test_a.py": "import unittest\nclass C(unittest.TestCase):\n    def test_a(self):\n        print('ONE')\n    @unittest.skip('no')\n    def test_b(self):\n        pass\n",
                          "tests/x y/test_b.py": "import unittest\nclass C(unittest.TestCase):\n    def test_c(self):\n        self.fail('BAD')\n",
                          "tests/slow/test_s.py": SLOW % str(self.pids), "tests/code/test_e.py": "import os, unittest\nclass C(unittest.TestCase):\n    def test_exit(self):\n        os._exit(69)\n"})

    def stub(self):
        return T.PLAIN_LAUNCH.replace("sys.exit(", self.setup + "K.TEST_LOCK, K.TEST_LIMIT_S = %r, %r\nK.QUEUE_POLL_S, K.QUEUE_LOCAL_POLL_S = 60, 30\nK.QUOTA_FIRST_DELAY, K.QUOTA_MAX_DELAY = 60, 120\nsys.exit(" % (str(self.lock), self.limit))

    def launcher(self):   # for kgate_popen
        return T.stub_launcher(self.tmp, "launch.py", self.stub())[:2] + [str(SCRIPT)]

    def ask(self, *typed, direct=False, **env):
        """`kgate test ...`: exit code, stdout, stderr."""
        if not hasattr(self, "fakes"):
            self.fakes = [inproc.FakeSsh(T.FAKE_SSH, self.clock, SCRIPT, "ssh")]
            self.addCleanup(inproc.settle, self.fakes)
        base = inproc.base_environ()
        env = {**base, "PATH": "%s:%s" % (self.bin, base["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", "KGATE_OUT": "", **self.op_env(), **env}
        done = inproc.run_client(SCRIPT, self.stub(), ["--" if direct else "test", *typed], self.repo, env, self.fakes, self.clock, split=True)
        return done.returncode, done.stdout, done.stderr

    def here(self):
        return T.read_jsonl(self.state / "kgate" / "here.jsonl")

    def last(self, err):
        return err.splitlines()[-1]

    def assertNothingLeft(self):
        for pid in self.pids.read_text().split():
            self.assertFalse(Path("/proc", pid).exists() if sys.platform.startswith("linux") else subprocess.run(["ps", "-p", pid], stdout=subprocess.DEVNULL).returncode == 0, "process %s is still there" % pid)

    def test_one_named_test_is_answered_by_this_computer(self):
        """An agent types one named test and gets the answer from this computer."""
        code, out, err = self.ask("tests/x y/test_a.py", "C.test_a")
        self.assertEqual(code, 0, err)
        self.assertIn("ONE", out)
        self.assertNotIn("kgate:", out)
        self.assertEqual(self.last(err), "ran here, exit 0, 0 skipped")
        self.assertEqual((self.calls(), self.records()), ([], []), "no cluster job")
        self.assertEqual([(r["outcome"], r["exit"], r["skipped"]) for r in self.here()], [("done", 0, 0)])

    def test_a_folder_runs_on_the_cluster_with_the_same_result_as_here(self):
        """You see an agent run a whole test folder with `kgate test`, and the result comes from the cluster with the same pass or fail as here."""
        code, out, err = self.ask("tests/x y")
        here = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests/x y"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual((code, here.returncode), (1, 1), out + err)
        self.assertRegex(out, r"(?s)FAIL: test_c .*FAILED \(failures=1, skipped=1\)")
        self.assertNotRegex(out, r"(?m)^kgate")
        self.assertEqual(self.last(err), "ran on the cluster, exit 1, 1 skipped")
        self.assertEqual([(r["exit"], r["skipped"], r["node"]) for r in self.records()], [(1, 1, "fake-node")])
        self.assertEqual(self.here(), [])

    def test_workflow_folder_through_both_commands(self):
        for script in ("scripts/ci-par.py", "scripts/ci-par-suites.py"):
            write(self.repo, {script: (Path(__file__).resolve().parents[2] / script).read_text()})
        folder = "tests/t3-workflows"
        write(self.repo, {folder + "/test_land_workflow.py": UNIT.replace("class C(", "class Land(")})
        for direct in (False, True):
            args = UNITTEST.split() + ["-s", folder] if direct else [folder]
            code, out, err = self.ask(*args, direct=direct)
            self.assertEqual(code, 0, out + err)
            self.assertIn("test_land_workflow.py#Land/1:", out)
            self.assertIn("1 ran, 0 skipped", out)
        other = "dot_local/share/session-recap"
        write(self.repo, {other + "/test_other.py": UNIT})
        code, out, err = self.ask(other)
        self.assertEqual(code, 0, out + err)
        self.assertIn("ids run " + other + ":part-", out)

    def test_parallel_folder_reports_the_failure_and_total_skips(self):
        for script in ("scripts/ci-par.py", "scripts/ci-par-suites.py"):
            write(self.repo, {script: (Path(__file__).resolve().parents[2] / script).read_text()})
        code, out, err = self.ask("tests/x y")
        self.assertEqual(code, 1, out + err)
        self.assertIn("ci-par:", out)
        self.assertIn("FAIL: test_c", out)
        self.assertIn("3 ran, 1 skipped", out)
        self.assertEqual(self.last(err), "ran on the cluster, exit 1, 1 skipped")

    def test_a_test_not_done_in_time_stops_here_and_the_cluster_answers(self):
        """A named test that is not done after a minute stops here, runs on the cluster, and shows the cluster's result, never a pass from the stopped run."""
        self.setup = A_MINUTE % str(self.pids)
        code, out, err = self.ask("tests/slow/test_s.py", "C.test_slow")
        self.assertEqual(code, 1, out + err)
        self.assertIn("THE CLUSTER RAN IT", out)
        self.assertNotIn("PASSED HERE", out + err)
        self.assertTrue(Path(str(self.pids) + ".minute").exists(), "it was stopped before its minute was up")
        self.assertRegex(err, r"(?m)^kgate: not done after 60 s here, so it was stopped; it runs on the cluster now, and only that result counts$")
        self.assertEqual(self.last(err), "ran on the cluster, exit 1, 0 skipped")
        self.assertEqual([r["outcome"] for r in self.here()], ["moved"])
        self.assertEqual(self.records()[0]["test"], self.here()[0]["id"])
        self.assertNothingLeft()

    def test_the_wait_for_the_lock_counts_in_the_minute(self):
        self.limit = 1
        with open(self.lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            code, out, err = self.ask("tests/x y/test_a.py", "C.test_a")
        self.assertEqual(code, 0, out + err)
        self.assertIn("waiting: another test is running here", err)
        self.assertIn("no turn here after 1 s, so it did not start", err)
        self.assertEqual(self.last(err), "ran on the cluster, exit 0, 0 skipped")

    def test_a_full_cluster_says_never_ran(self):
        """The cluster has no free place, and the last line says NEVER RAN, not that the tests passed."""
        (self.fake / "quota-full").write_text("12")
        code, out, err = self.ask("tests/x y", FAKE_QUOTA_CPU="12")
        self.assertNotEqual(code, 0)
        self.assertRegex(self.last(err), r"^NEVER RAN \(neither a pass nor a fail\): ")
        self.assertRegex(err, r"(?i)kgate: .*(wait|queue)")
        self.assertEqual(out, "")
        self.assertEqual(self.here(), [], "nothing falls back to this computer")

    def test_a_test_stopped_here_that_gets_no_place_says_both(self):
        """It never ran on the cluster, and it ran here in part."""
        self.setup = A_MINUTE % str(self.pids)
        (self.fake / "quota-full").write_text("12")
        code, out, err = self.ask("tests/slow/test_s.py", "C.test_slow", FAKE_QUOTA_CPU="12")
        self.assertEqual((code, out), (69, ""), err)
        self.assertIn("not done after 60 s here, so it was stopped", err)
        self.assertRegex(self.last(err), r"^NEVER RAN on the cluster \(neither a pass nor a fail\): it got no place there; .* it ran here .* was stopped, .*: quota not available ")
        self.assertNothingLeft()

    def test_without_a_settings_file_a_repository_of_ours_follows_the_same_rules(self):
        (self.repo / "kgate.toml").unlink()
        for typed, where in ((["tests/x y"], "on the cluster"), (["tests/x y/test_b.py", "C.test_c"], "here")):
            code, out, err = self.ask(*typed)
            self.assertEqual(code, 1)
            self.assertIn("BAD", out)
            self.assertRegex(self.last(err), "^ran %s, exit 1, " % where)

    def test_a_folder_that_is_in_no_repository_runs_here_with_no_limit(self):
        shutil.rmtree(self.repo / ".git")
        (self.repo / "kgate.toml").unlink()
        self.limit = -1   # the time is up before it starts
        code, out, err = self.ask("tests/x y")
        self.assertEqual(code, 1)
        self.assertIn("BAD", out)
        self.assertEqual(self.last(err), "ran here, exit 1, 1 skipped")
        self.assertEqual(self.calls(), [])

    def test_a_test_that_exits_69_by_itself_is_a_result(self):
        for typed, where in ((["tests/code/test_e.py", "C.test_exit"], "here"), (["tests/code/test_e.py"], "on the cluster")):
            code, _, err = self.ask(*typed)
            self.assertEqual((code, self.last(err)), (69, "ran %s, exit 69, skips unknown" % where))

    def test_a_file_that_does_not_exist_is_refused(self):
        code, out, err = self.ask("tests/x y/test_nope.py")
        self.assertEqual((code, out), (64, ""))
        self.assertRegex(err, r"\Akgate: refused: there is no tests/x y/test_nope\.py in .*type .*\n\Z")
        self.assertEqual([(r["outcome"], r["exit"]) for r in self.here()], [("refused", 64)])

    def test_stopped_while_it_runs_here_it_leaves_nothing_and_says_so(self):
        proc = self.kgate_popen("test", "tests/slow/test_s.py", "C.test_slow", env={"KGATE_OUT": "", "PLANE_JOB": "WORK-1"})
        self.addCleanup(proc.stdout.close)
        while not (self.pids.exists() and self.pids.read_text().endswith("\n")):   # the test runs, and so does the process it left
            self.assertIsNone(proc.poll(), "it ended before the test ran")
            time.sleep(0.05)
        directory = self.state / "kgate/local-tests"
        active = [json.loads(path.read_text()) for path in directory.glob("*.json")]
        proc.send_signal(signal.SIGTERM)
        rest = proc.communicate(timeout=30)[0]
        self.assertEqual(proc.returncode, 143, rest)
        if Path("/proc/self/stat").exists():
            self.assertEqual([(e["ticket"], e["pid"]) for e in active], [("WORK-1", proc.pid)])
            self.assertFalse(list(directory.glob("*.json")))
        self.assertEqual(rest.splitlines()[-1], "NO RESULT (neither a pass nor a fail): interrupted (SIGTERM)")
        self.assertNothingLeft()

    def test_a_lost_connection_or_a_stop_on_the_cluster_never_reads_as_a_result(self):
        """The cluster runs the test, but kgate does not get the answer: the last line says NO RESULT, and no line says it ran."""
        last = "NO RESULT (neither a pass nor a fail): "
        code, _, err = self.ask("tests/x y/test_a.py", FAKE_DIE="1")
        self.assertEqual(code, 69, err)
        self.assertNotRegex(err, r"(?m)^ran ")
        advice = "The job may have run in part. Check what it changed before starting it again"
        self.assertEqual(self.last(err), last + "The result is unknown. " + advice + ".")
        self.assertIn("the result is unknown and the job is not rerun. " + advice, self.records()[-1]["reason"])
        self.assertEqual((self.records()[-1]["skipped"], self.records()[-1]["reason"][:34]), (None, "lost the pod before CMD finished ("), "the record keeps the words other tools read")
        self.assertStopNoticed()

    def test_a_stop_that_python_misses_as_it_starts_to_wait_is_still_noticed(self):
        """Python acts on a stop that comes in the instant before a wait only when that wait ends. Here every stop is like that: another thread takes the signal, so it ends no wait of kgate's."""
        self.setup = "import signal, threading\nthreading.Thread(target=threading.Event().wait, daemon=True).start()\nsignal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])\n"
        self.assertStopNoticed(once_it_waits=True)

    def assertStopNoticed(self, once_it_waits=False):
        last = "NO RESULT (neither a pass nor a fail): "
        write(self.repo, {"tests/hold/test_h.py": "import signal, unittest\nclass C(unittest.TestCase):\n    def test_hold(self):\n        signal.alarm(60)\n        signal.pause()\n"})
        proc = self.kgate_popen("test", "tests/hold", env={"KGATE_OUT": ""})
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, 9), proc.wait(), proc.stdout.close()))
        self.assertTrue(any("]: running" in line for line in proc.stdout), "it ended before the test ran")
        looks = [None, ""]
        while once_it_waits and looks[-1] != looks[-2]:   # its main thread did nothing between two looks (Linux; on a Mac the stop goes out at once)
            time.sleep(0.05)
            looks.append(T.K.read_text("/proc/%d/task/%d/status" % (proc.pid, proc.pid)))
        proc.send_signal(signal.SIGTERM)
        rest = proc.communicate(timeout=30)[0]
        self.assertEqual((proc.returncode, rest.splitlines()[-1]), (143, last + "interrupted (SIGTERM)"), rest)
        self.assertNotRegex(rest, r"(?m)^ran ")

    def test_the_report_shows_the_days_hours_as_a_number(self):
        """You run `kgate report` and read how many processor hours agents used here that day, as a number."""
        now = datetime.datetime.now(UTC)
        rec = lambda ago, hours: json.dumps({"id": "test-1", "end": (now - datetime.timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%SZ"), "outcome": "done", "agents_cpu": counters(hours)}) + "\n"
        write(self.state, {"kgate/log.jsonl": "", "kgate/here.jsonl": rec(2, 10) + rec(1, 13.5)})
        env = {**os.environ, "XDG_STATE_HOME": str(self.state)}
        done = subprocess.run([sys.executable, str(SCRIPT), "report"], env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stdout, r"(?m)^\d{4}-\d\d-\d\d +3\.5 +- +100% +0 ")
        rows = json.loads(subprocess.run([sys.executable, str(SCRIPT), "report", "--json"], env=env, capture_output=True, text=True).stdout)["per_day"]
        self.assertEqual(round(sum(r["agents_cpu_h"] or 0 for r in rows), 1), 3.5)


class WorkProfile(unittest.TestCase):
    def test_the_work_profile_has_no_kgate_test_and_nothing_else_changed(self):
        """Every line of `kgate test` is in a personal-only block: without those blocks the template gives the work profile the very same text."""
        text = T.TEMPLATE.read_text()
        first, last = '{{- if eq .profile "personal" }}\n', "{{- end }}\n"
        kept, at = "", 0
        while (start := text.find(first, at)) >= 0:
            kept += text[at:start]
            at = text.index(last, start) + len(last)
        kept += text[at:]
        work = T.render_script("axon-work-computer")
        self.assertNotIn("kgate test", work)
        self.assertNotIn("TestJob", work)
        self.assertEqual(work, T._render_script("axon-work-computer", kept))


if __name__ == "__main__":
    unittest.main()

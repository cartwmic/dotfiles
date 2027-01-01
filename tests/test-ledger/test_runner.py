"""test-ledger run (runner.py and `test-ledger run`): commit resolution, node outcomes, the node limit, the run file. kgate is a fake script here."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/test-ledger"))
import runner  # noqa: E402
sys.path.append(str(ROOT / "tests/support"))

FAKE_KGATE = r'''#!/usr/bin/env python3
import json, os, re, sys, time
args = sys.argv[1:]
state = os.environ["FAKE_STATE"]
if args[:1] == ["nodes"]:
    print("\n".join(os.environ.get("FAKE_NODES", "a b").split())); sys.exit(0)
reg = os.path.join(state, "reg")   # the registry `kgate cancel --list` reads: one file per job, named by its id, holding the kgate pid
os.makedirs(reg, exist_ok=True)
if args[:2] == ["cancel", "--list"]:
    for name in sorted(os.listdir(reg)):
        print("%s job=- pid=%s" % (name, open(os.path.join(reg, name)).read()))
    sys.exit(0)
if args[:1] == ["cancel"]:
    if os.path.exists(os.path.join(reg, args[1])):
        os.remove(os.path.join(reg, args[1]))
    open(os.path.join(state, "cancelled-" + args[1]), "w").close(); sys.exit(0)
node = args[args.index("--node") + 1]
cmd = args[-1]
job = "kgate-1-%d" % {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}[node]
open(os.path.join(reg, job), "w").write(str(os.getpid()))
if os.getenv("STOP_AT_REGISTER"):
    import signal
    os.kill(os.getpid(), signal.SIGSTOP)
print("kgate: pod %s on any node" % job, flush=True)
run_id = re.search(r"NOSKIP_RUN_ID=(\S+)", open(cmd, encoding="utf-8").read()).group(1)
if node == "a":   # finishes, writes its sentinel, exit 0
    d = os.path.join(state, "kgate", job + ".out", "test-results"); os.makedirs(d, exist_ok=True)
    json.dump({"run_id": run_id, "node": node, "exit": 0}, open(os.path.join(d, "node-done.json"), "w"))
    sys.exit(0)
if node == "d":   # a suite that exits 69 itself, with its sentinel: done, not unavailable
    d = os.path.join(state, "kgate", job + ".out", "test-results"); os.makedirs(d, exist_ok=True)
    json.dump({"run_id": run_id, "node": node, "exit": 69}, open(os.path.join(d, "node-done.json"), "w"))
    sys.exit(69)
if node == "b":   # kgate's own 69 with no sentinel: unavailable
    sys.exit(69)
if node == "e":   # 75 with no sentinel: not scheduled
    sys.exit(75)
# c: runs until cancelled. The cancel branch above removes this job's registry file, and the job exits 143 then.
mine = os.path.join(reg, job)
# safety-deadline: the runner cancels a timed-out job; the bound only stops a job nobody cancels from hanging the test
for _ in range(1200):
    if not os.path.exists(mine):
        sys.exit(143)
    time.sleep(0.05)
sys.exit(1)
'''


def fake_kgate(dirname):
    path = os.path.join(dirname, "kgate")
    with open(path, "w", encoding="utf-8") as f:
        f.write(FAKE_KGATE)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def fake_gh(dirname, sha, fail=False):
    path = os.path.join(dirname, "gh")
    body = "import sys\nsys.stderr.write('no such commit')\nsys.exit(1)\n" if fail else "print('%s')\n" % sha
    with open(path, "w", encoding="utf-8") as f:
        f.write("#!/usr/bin/env python3\nimport sys\nopen(sys.argv[0] + '.calls', 'a').write(' '.join(sys.argv) + '\\n')\n" + body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True).stdout.strip()


class ResolveCommit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runner-gh-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sha = "228d982f2c8e588e08acaad83171ea3936e78aed"

    def test_a_full_id_makes_no_gh_call(self):
        gh = fake_gh(self.tmp, self.sha)
        self.assertEqual(runner.resolve_commit(self.sha, gh), self.sha)
        self.assertFalse(os.path.exists(gh + ".calls"))

    def test_a_short_id_is_resolved_by_gh_api(self):
        gh = fake_gh(self.tmp, self.sha)
        self.assertEqual(runner.resolve_commit("228d982f", gh), self.sha)
        with open(gh + ".calls", encoding="utf-8") as f:
            self.assertIn("repos/cartwmic/dotfiles/commits/228d982f", f.read())

    def test_a_short_id_gh_cannot_resolve_is_a_usage_error(self):
        gh = fake_gh(self.tmp, self.sha, fail=True)
        with self.assertRaises(runner.RunError) as err:
            runner.resolve_commit("228d982f", gh)
        self.assertEqual(err.exception.code, 2)

    def test_a_name_that_is_not_hex_is_a_usage_error(self):
        with self.assertRaises(runner.RunError) as err:
            runner.resolve_commit("main", "gh-not-run")
        self.assertEqual(err.exception.code, 2)


class Outcomes(unittest.TestCase):
    def test_a_sentinel_decides_done_whatever_kgate_returned(self):
        self.assertEqual(runner.classify(False, 69, {"exit": 69}), ("done", 69))
        self.assertEqual(runner.classify(False, 0, {"exit": 1}), ("done", 1))

    def test_without_a_sentinel_kgate_codes_decide(self):
        self.assertEqual(runner.classify(False, 69, None), ("unavailable", 69))
        self.assertEqual(runner.classify(False, 75, None), ("not_scheduled", 75))
        self.assertEqual(runner.classify(False, 3, None), ("unavailable", 3))
        self.assertEqual(runner.classify(True, 143, None), ("timeout", 143))

    def test_a_usage_exit_from_kgate_refuses_the_run(self):
        with self.assertRaises(runner.RunError) as err:
            runner.classify(False, 64, None)
        self.assertEqual(err.exception.code, 3)

    def test_a_sentinel_saying_exit_64_is_done_and_does_not_abort_the_run(self):
        # The suite's own 64 is passed on as its exit; only kgate's 64 (no sentinel) refuses the run.
        self.assertEqual(runner.classify(False, 0, {"exit": 64}), ("done", 64))
        self.assertEqual(runner.classify(False, 64, {"exit": 64}), ("done", 64))


class SentinelRunId(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="runner-state-")
        self.addCleanup(shutil.rmtree, self.state, True)
        self.folder = os.path.join(self.state, "kgate-1-2.out", "test-results")
        os.makedirs(self.folder)

    def write_sentinel(self, run_id):
        with open(os.path.join(self.folder, "node-done.json"), "w", encoding="utf-8") as f:
            json.dump({"run_id": run_id, "node": "n1", "exit": 0}, f)

    def test_a_sentinel_from_another_run_is_ignored(self):
        self.write_sentinel("A-FOREIGN-RUN")
        self.assertIsNone(runner.read_sentinel(self.state, "kgate-1-2", "MINE"))

    def test_a_sentinel_with_this_run_id_is_read(self):
        self.write_sentinel("MINE")
        self.assertEqual(runner.read_sentinel(self.state, "kgate-1-2", "MINE")["exit"], 0)


class Pieces(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runner-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "tests/a"))
        os.makedirs(os.path.join(self.tmp, "tests/b"))

    def test_the_node_command_sets_root_run_id_and_the_hook_then_runs_each_suite(self):
        text = runner.node_command(self.tmp, "RUN-1", "node-x", "c" * 40, [["tests/a", "test*.py"], ["tests/b", "x.py"]], ["tests/a", "tests/b"])
        self.assertIn('NOSKIP_ROOT="$(pwd)"', text)
        self.assertIn("NOSKIP_RUN_ID=RUN-1", text)
        self.assertIn("NOSKIP_COMMIT=" + "c" * 40, text)
        self.assertIn('PYTHONPATH="$(pwd)/.no-skip-hook"', text)
        # the pattern is shell-quoted, so sh never glob-expands it against files at the repo root (neon 5)
        self.assertIn("node_line.py -- sh -c 'python3 -m unittest discover -s tests/a -p '\\''test*.py'\\''; python3 -m unittest discover -s tests/b -p x.py'", text)

    def test_the_node_command_puts_the_hook_bin_first_on_path(self):
        text = runner.node_command(self.tmp, "RUN-1", "node-x", "c" * 40, [["tests/a", "test*.py"]], "all")
        self.assertIn('PATH="$(pwd)/.no-skip-hook/bin:$PATH"', text)

    def test_a_full_run_runs_ci_linux_itself_inside_the_node_line(self):
        text = runner.node_command(self.tmp, "RUN-1", "node-x", "c" * 40, [["tests/a", "test*.py"]], "all")
        self.assertIn("node_line.py -- sh -c 'sh scripts/ci-linux.sh'", text)

    def test_a_suites_file_gives_its_folders_with_their_run_list_pattern_and_a_missing_one_is_refused(self):
        os.makedirs(os.path.join(self.tmp, "scripts"), exist_ok=True)
        with open(os.path.join(self.tmp, "scripts/ci-linux.sh"), "w", encoding="utf-8") as f:
            f.write("status=0\npython3 scripts/ci-par.py tests/a:x.py tests/b || status=1\n")
        listing = os.path.join(self.tmp, "suites.txt")
        with open(listing, "w", encoding="utf-8") as f:
            f.write("tests/a\n\ntests/b\n")
        run_list, suites = runner.run_list_for(self.tmp, listing)
        self.assertEqual(run_list, [["tests/a", "x.py"], ["tests/b", "test*.py"]])
        self.assertEqual(suites, ["tests/a", "tests/b"])
        with open(listing, "w", encoding="utf-8") as f:
            f.write("tests/missing\n")
        with self.assertRaises(runner.RunError) as err:
            runner.run_list_for(self.tmp, listing)
        self.assertEqual(err.exception.code, 2)

    def test_run_suites_classifies_each_node_and_writes_the_run_fields(self):
        fake_dir = tempfile.mkdtemp(prefix="runner-fake-")
        self.addCleanup(shutil.rmtree, fake_dir, True)
        kgate = fake_kgate(fake_dir)
        state = os.path.join(fake_dir, "state")
        os.environ["FAKE_STATE"] = state
        os.makedirs(state)
        self.addCleanup(os.environ.pop, "FAKE_STATE", None)
        doc = runner.run_suites(kgate, self.tmp, "RUN-9", "c" * 40, [["tests/a", "test*.py"]], "all", os.path.join(state, "kgate"),
                                nodes=["a", "b", "d", "e"], poll_s=0.01)
        states = {j["node"]: (j["state"], j["exit"]) for j in doc["jobs"]}
        self.assertEqual(states, {"a": ("done", 0), "b": ("unavailable", 69), "d": ("done", 69), "e": ("not_scheduled", 75)})
        self.assertEqual(doc["nodes_done"], ["a", "d"])
        self.assertEqual(doc["nodes_missing"], [{"node": "b", "why": "unavailable"}, {"node": "e", "why": "not_scheduled"}])
        for field in ("run_id", "nodes", "job_ids", "nodes_done", "nodes_missing", "suites", "run_list", "jobs", "wall_s", "started", "ended"):
            self.assertIn(field, doc)
        self.assertEqual(doc["run_list"], [["tests/a", "test*.py"]])

    def test_a_node_over_its_limit_is_cancelled_and_listed_as_timeout(self):
        fake_dir = tempfile.mkdtemp(prefix="runner-fake-")
        self.addCleanup(shutil.rmtree, fake_dir, True)
        kgate = fake_kgate(fake_dir)
        state = os.path.join(fake_dir, "state")
        os.environ["FAKE_STATE"] = state
        os.makedirs(state)
        self.addCleanup(os.environ.pop, "FAKE_STATE", None)
        ticks = iter([0, 0] + [10000] * 1000)   # the first two reads are the start times; then every read is past the limit
        with self.assertRaises(runner.RunError):   # no node finished, so nothing to judge: exit 3
            runner.run_suites(kgate, self.tmp, "RUN-T", "c" * 40, [["tests/a", "test*.py"]], "all", os.path.join(state, "kgate"), limit_s=60,
                              clock=lambda: next(ticks), poll_s=0.01, nodes=["c"])
        self.assertTrue(os.path.exists(os.path.join(state, "cancelled-kgate-1-3")))


SLEEPING_KGATE = r'''#!/usr/bin/env python3
import os, sys, time
args = sys.argv[1:]
state = os.environ["FAKE_STATE"]
reg = os.path.join(state, "reg")
os.makedirs(reg, exist_ok=True)
if args[:2] == ["cancel", "--list"]:
    for name in sorted(os.listdir(reg)):
        print("%s job=- pid=%s" % (name, open(os.path.join(reg, name)).read()))
    sys.exit(0)
if args[:1] == ["cancel"]:
    with open(os.path.join(state, "cancels.log"), "a", encoding="utf-8") as f:
        f.write(args[1] + "\n")
    if os.path.exists(os.path.join(reg, args[1])):
        os.remove(os.path.join(reg, args[1]))
    sys.exit(0)
node = args[args.index("--node") + 1]
# No pod line: the job has not printed its pod id yet. It is still in the registry, so it is cancelled all the same.
mine = os.path.join(reg, "kgate-7-%d" % ord(node))
open(mine, "w").write(str(os.getpid()))
# runs until cancelled: the cancel branch above removes this job's registry file, and the job exits 143 then.
# safety-deadline: the bound only stops a job nobody cancels from hanging the test
for _ in range(1200):
    if not os.path.exists(mine):
        sys.exit(143)
    time.sleep(0.05)
sys.exit(1)
'''


class TerminatedRun(unittest.TestCase):
    """SIGTERM on `run`: run_suites cancels each started job once. No real signal: the sleep callable raises Terminated."""

    def test_each_started_job_is_cancelled_once_when_the_run_is_terminated(self):
        fake_dir = tempfile.mkdtemp(prefix="runner-term-")
        self.addCleanup(shutil.rmtree, fake_dir, True)
        kgate = os.path.join(fake_dir, "kgate")
        with open(kgate, "w", encoding="utf-8") as f:
            f.write(SLEEPING_KGATE)
        os.chmod(kgate, 0o755)
        state = os.path.join(fake_dir, "state")
        os.makedirs(state)
        os.makedirs(os.path.join(state, "reg"))   # the fake kgate's registry; the terminate step counts it before any job has run
        os.environ["FAKE_STATE"] = state
        self.addCleanup(os.environ.pop, "FAKE_STATE", None)
        clone = os.path.join(fake_dir, "clone")
        os.makedirs(os.path.join(clone, ".no-skip-cmd"))

        def terminate_once_both_jobs_are_running(_seconds):
            deadline = time.monotonic() + 10
            # safety-deadline: both fake jobs register within milliseconds; the bound only stops a test whose jobs never start
            while time.monotonic() < deadline and len(os.listdir(os.path.join(state, "reg"))) < 2:
                time.sleep(0.05)
            if len(os.listdir(os.path.join(state, "reg"))) < 2:
                raise AssertionError("both fake jobs must register before the run is terminated")
            raise runner.Terminated()

        with self.assertRaises(runner.Terminated):
            runner.run_suites(kgate, clone, "RUN-TERM", "c" * 40, [["tests/a", "test*.py"]], "all", os.path.join(state, "kgate"),
                              sleep=terminate_once_both_jobs_are_running, poll_s=0.01, nodes=["a", "b"])
        with open(os.path.join(state, "cancels.log"), encoding="utf-8") as f:
            cancelled = sorted(f.read().split())
        self.assertEqual(cancelled, ["kgate-7-97", "kgate-7-98"])


class LateJobId(unittest.TestCase):
    """neon 2: a job that finishes before its pod line is first read is still matched to its sentinel, so it is not `unavailable`."""

    def test_a_job_that_finishes_before_its_pod_line_is_read_is_done(self):
        fake_dir = tempfile.mkdtemp(prefix="runner-late-")
        self.addCleanup(shutil.rmtree, fake_dir, True)
        kgate = fake_kgate(fake_dir)
        state = os.path.join(fake_dir, "state")
        os.makedirs(state)
        os.environ["FAKE_STATE"] = state
        self.addCleanup(os.environ.pop, "FAKE_STATE", None)
        clone = os.path.join(fake_dir, "clone")
        os.makedirs(clone)
        logs = os.path.join(fake_dir, "logs")
        real_pod_id = runner.pod_id
        looks = {"n": 0}
        sentinel = os.path.join(state, "kgate", "kgate-1-1.out", "test-results", "node-done.json")

        def late_pod_id(path):
            looks["n"] += 1
            if looks["n"] == 1:   # the first look: the job has written its sentinel and exited, but its pod line is not read yet
                deadline = time.monotonic() + 20
                # safety-deadline: the fake job writes its sentinel at once; the bound only stops a job that never finishes from hanging the test
                while not os.path.exists(sentinel) and time.monotonic() < deadline:
                    time.sleep(0.02)
                if not os.path.exists(sentinel):
                    raise AssertionError("the fake job wrote no sentinel within 20 s")
                return None
            return real_pod_id(path)

        with mock.patch.object(runner, "pod_id", side_effect=late_pod_id):
            doc = runner.run_suites(kgate, clone, "RUN-LATE", "c" * 40, [["tests/a", "test*.py"]], "all", os.path.join(state, "kgate"),
                                    nodes=["a"], poll_s=0.01, logs_dir=logs)
        self.assertGreaterEqual(looks["n"], 2)
        self.assertEqual(doc["jobs"][0]["state"], "done")
        self.assertEqual(doc["jobs"][0]["job_id"], "kgate-1-1")
        self.assertEqual(doc["jobs"][0]["exit"], 0)
        # the kgate logs are beside the clone, never inside it; the command file is inside it
        self.assertTrue(os.path.exists(os.path.join(logs, "a.log")))
        self.assertFalse(os.path.exists(os.path.join(clone, ".no-skip-cmd", "a.log")))
        self.assertTrue(os.path.exists(os.path.join(clone, ".no-skip-cmd", "a.sh")))


class JsSuites(unittest.TestCase):
    """A --suites run runs the JS test files of its folders, with the runner ci-linux.sh uses; the list comes from ci-linux.sh's text."""

    def setUp(self):
        self.tree = Path(tempfile.mkdtemp(prefix="runner-js-"))
        self.addCleanup(shutil.rmtree, self.tree, True)
        (self.tree / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/ci-linux.sh", self.tree / "scripts/ci-linux.sh")

    def test_the_real_ci_linux_names_38_js_test_files_with_pi_on_its_own(self):
        runs = runner._runlist().js_runs((ROOT / "scripts/ci-linux.sh").read_text(encoding="utf-8"))
        self.assertEqual([(name, len(files)) for name, files in runs], [("node", 8), ("node", 27), ("node", 1), ("bun", 2)])
        self.assertEqual(runs[2][1], ["tests/pi-trim/runtime.test.mjs"])
        self.assertEqual(len({f for _name, files in runs for f in files}), 38)

    def test_js_list_for_gives_each_folders_files_with_their_runner(self):
        js = runner.js_list_for(str(self.tree), ["tests/node-no-leak", "dot_pi/private_agent/extensions/goal"])
        self.assertEqual([(folder, name) for folder, name, _files in js],
                         [("tests/node-no-leak", "node"), ("dot_pi/private_agent/extensions/goal", "bun")])
        self.assertEqual(js[1][2], ["dot_pi/private_agent/extensions/goal/helpers.test.ts"])
        for folder, _name, files in js:
            self.assertTrue(all(f.startswith(folder + "/") for f in files))

    def test_a_suites_node_command_runs_unittest_then_the_js_files_of_its_folders(self):
        text = runner.node_command(str(self.tree), "RUN-J", "a", "c" * 40, [["tests/x", "test*.py"]], ["tests/x"],
                                   js_list=[["tests/x", "node", ["tests/x/a.test.mjs"]], ["tests/x", "bun", ["tests/x/b.test.ts"]]])
        self.assertIn("python3 -m unittest discover -s tests/x -p '\\''test*.py'\\''", text)
        self.assertIn("node --experimental-strip-types --disable-warning=ExperimentalWarning --test tests/x/a.test.mjs", text)
        self.assertIn("bun test tests/x/b.test.ts", text)

    def test_job_id_for_pid_finds_the_registry_line_of_that_kgate_process(self):
        fake_dir = tempfile.mkdtemp(prefix="runner-list-")
        self.addCleanup(shutil.rmtree, fake_dir, True)
        kgate = os.path.join(fake_dir, "kgate")
        with open(kgate, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 'kgate-1-2 job=- pid=77 node=n age=1s cwd=/x cmd=sh'\necho 'kgate-1-3 job=- pid=78 node=- age=1s cwd=/x cmd=sh'\n")
        os.chmod(kgate, 0o755)
        self.assertEqual(runner.job_id_for_pid(kgate, fake_dir, 78), "kgate-1-3")
        self.assertIsNone(runner.job_id_for_pid(kgate, fake_dir, 79))


class RunCommand(unittest.TestCase):
    """`test-ledger run` end to end, except the cluster: a local bare remote, a fake kgate, a scratch state folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="run-cmd-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        work = os.path.join(self.tmp, "work")
        os.makedirs(os.path.join(work, "scripts"))
        os.makedirs(os.path.join(work, "tests/a"))
        Path(work, "scripts/ci-linux.sh").write_text("status=0\npython3 scripts/ci-par.py tests/a || status=1\n[ $status -eq 0 ]\n", encoding="utf-8")
        Path(work, "tests/a/test_x.py").write_text("", encoding="utf-8")
        git(work, "init", "-q", "-b", "main")
        git(work, "-c", "user.email=b@example.invalid", "-c", "user.name=b", "add", "-A")
        git(work, "-c", "user.email=b@example.invalid", "-c", "user.name=b", "commit", "-q", "-m", "one")
        self.sha = git(work, "rev-parse", "HEAD")
        bare = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "clone", "-q", "--bare", work, bare], check=True)
        git(bare, "config", "uploadpack.allowReachableSHA1InWant", "true")
        self.remote = bare
        self.fake_dir = tempfile.mkdtemp(prefix="run-fake-")
        self.addCleanup(shutil.rmtree, self.fake_dir, True)
        self.state = os.path.join(self.fake_dir, "state")
        os.makedirs(self.state)
        self.gh = fake_gh(self.fake_dir, self.sha)
        self.kgate = fake_kgate(self.fake_dir)
        self.env = dict(os.environ, FAKE_STATE=self.state, FAKE_NODES="a b", XDG_STATE_HOME=self.state)

    def run_cmd(self, *extra):
        out = os.path.join(self.tmp, "run.json")
        proc = subprocess.run([sys.executable, str(ROOT / "dot_local/bin/executable_test-ledger"), "run", "--out", out,
                               "--kgate", self.kgate, "--gh", self.gh, "--remote", self.remote, *extra],
                              capture_output=True, text=True, env=self.env)
        return proc, out

    def test_stop_during_node_launch(self):
        from procscan import stop_at_launch
        self.env.update(stop_at_launch(Path(self.tmp), self.kgate, wait_for_stop=True, first_arg="--node"))
        self.env.update(FAKE_NODES="c", STOP_AT_REGISTER="1")
        proc, out = self.run_cmd("--commit", self.sha)
        self.assertEqual(proc.returncode, 143, proc.stderr)
        self.assertFalse(Path(out).exists())
        self.assertTrue(Path(self.state, "cancelled-kgate-1-3").exists(), proc.stderr)
        self.assertFalse(Path(self.state, "reg", "kgate-1-3").exists())

    def test_a_full_run_with_no_pr_writes_the_run_file(self):
        proc, out = self.run_cmd("--commit", self.sha)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(doc["commit"], self.sha)
        self.assertIsNone(doc["pr"])
        self.assertEqual(doc["suites"], "all")
        self.assertEqual(doc["run_list"], [["tests/a", "test*.py"]])
        self.assertEqual(doc["nodes_done"], ["a"])
        self.assertEqual(doc["nodes_missing"], [{"node": "b", "why": "unavailable"}])
        self.assertIsNotNone(doc["merge_base"])
        self.assertIn("run_id", doc)
        self.assertIn("wall_s", doc)
        summary = json.loads(proc.stdout)   # stdout is one JSON object (r12 design 5); the human line is on stderr
        self.assertEqual(summary["run_id"], doc["run_id"])
        self.assertEqual(summary["nodes_done"], ["a"])
        self.assertIn("run_id=%s" % doc["run_id"], proc.stderr)

    def test_the_clone_says_where_its_code_comes_from(self):
        clone = tempfile.mkdtemp(prefix="run-clone-")
        self.addCleanup(shutil.rmtree, clone, True)
        runner.fetch_commit(clone, self.remote, self.sha)
        self.assertEqual(git(clone, "config", "remote.origin.url"), self.remote, "kgate runs a folder without an origin as unknown code")

    def test_a_pr_that_cannot_be_fetched_is_refused_with_exit_3(self):
        proc, out = self.run_cmd("--commit", "0" * 40, "--pr", "1")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertFalse(os.path.exists(out))

    def test_a_short_commit_is_resolved_by_gh_then_fetched_by_its_full_id(self):
        # the local remote refuses a short id (git reads it as a ref name), so only the full id from gh can be fetched
        probe = os.path.join(self.tmp, "probe")
        git(self.tmp, "init", "-q", probe)
        refused = subprocess.run(["git", "-C", probe, "fetch", "-q", self.remote, self.sha[:12]], capture_output=True)
        self.assertNotEqual(refused.returncode, 0)
        proc, out = self.run_cmd("--commit", self.sha[:12])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["commit"], self.sha)
        with open(self.gh + ".calls", encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 1)

    def test_a_pr_whose_head_moved_is_refused_with_exit_3_and_no_run_file(self):
        work = os.path.join(self.tmp, "work")
        git(work, "-c", "user.email=b@example.invalid", "-c", "user.name=b", "commit", "-q", "--allow-empty", "-m", "two")
        subprocess.run(["git", "-C", work, "push", "-q", self.remote, "HEAD:refs/pull/1/head"], check=True, capture_output=True)
        proc, out = self.run_cmd("--commit", self.sha, "--pr", "1")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("head moved", proc.stderr)
        self.assertFalse(os.path.exists(out))


if __name__ == "__main__":
    unittest.main()

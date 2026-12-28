"""Tests for dot_local/bin/executable_kgate-split.

The pure parts (the deal, the limits, the settings, the verdict of a run directory) are called directly. The tool also runs as a real process
against a fake `kgate` first on PATH: the fake runs the pod command on this machine, with $KGATE_OUT as /out, writes a job record the way kgate
does, and can be told to never start a pod or to hang. The pod worker is the real one: it is fetched from the real queue server over HTTP.
Ports: every run uses an ephemeral port (KGATE_SPLIT_PORTS=0), never the range the host firewall opens.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
import gitcopy  # noqa: E402
from old_suite import pruned  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_kgate-split"


def load():
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("kgate_split_under_test", str(SCRIPT))
    spec = importlib.util.spec_from_loader("kgate_split_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


K = load()

FAKE_KGATE = '''#!/usr/bin/env python3
"""A kgate that runs the pod command here. FAKE_KGATE_NOSTART=<pod> makes that pod's first job end 75; FAKE_KGATE_HANG=1 makes jobs wait for TERM."""
import json, os, signal, subprocess, sys, time
args = sys.argv[1:]
cmd = args[args.index("--") + 1:]
if "KGATE_WORKFLOW_QUEUE=1" in cmd and os.environ.get("RUN_AND_WAKE_JOB"):
    sys.exit("worker inherited the parent cancellation id")
if any(arg.startswith("KGATE_SPLIT_TOKEN=") for arg in cmd):
    sys.exit("queue credential supplied as command argument")
state = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "kgate")
os.makedirs(state, exist_ok=True)
with open(os.path.join(state, "argv.jsonl"), "a") as f:   # what kgate was given before `--`: the profile and any pin
    f.write(json.dumps(args[:args.index("--")]) + "\\n")
kid = "kgate-%d-%d" % (time.time(), os.getpid())
print("kgate: pod %s on fake" % kid, flush=True)
pod = next((w.split("=", 1)[1] for w in cmd if w.startswith("KGATE_SPLIT_POD=")), "?")
def record(code, ran=True):
    with open(os.path.join(state, "log.jsonl"), "a") as f:
        f.write(json.dumps({"id": kid, "exit": code, "ran": ran, "node": "fake-node", "tree": "fixture"}) + "\\n")
def on_term(*_):
    open(os.path.join(state, "termed-" + kid), "w").write("x")
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except Exception:
        pass
    record(143)
    sys.exit(143)
signal.signal(signal.SIGTERM, on_term)
marker = os.path.join(state, "attempt-" + pod)
if os.environ.get("FAKE_KGATE_NOSTART") == pod and not os.path.exists(marker):
    open(marker, "w").write("1")
    record(75, ran=False)
    sys.exit(75)
if os.environ.get("FAKE_KGATE_HANG"):
    child = subprocess.Popen(["cat"], stdin=subprocess.PIPE, start_new_session=True)
    open(os.path.join(state, "hanging-" + kid), "w").write("x")   # the TERM handler is set and the job is up: safe to stop
    child.wait()
    sys.exit(0)
out = os.path.join(state, kid + ".out")
os.makedirs(out)
child = subprocess.Popen(cmd, env=dict(os.environ, KGATE_OUT=out), start_new_session=True)
code = child.wait()
record(code)
sys.exit(code)
'''


def write_repo(tmp, tests, split_extra=""):
    repo = Path(tmp) / "repo"
    gitcopy.init_empty(repo)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    for name, body in tests.items():
        (repo / "tests" / name).write_text(body)
    (repo / "kgate.toml").write_text('image = "x"\n[split]\nlist = "ls tests"\nrun = "sh tests/$(cat {items})"\n' + split_extra)
    return repo


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ks-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "kgate").write_text(FAKE_KGATE)
        (self.bin / "kgate").chmod(0o755)
        self.state = self.tmp / "state"
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", XDG_STATE_HOME=str(self.state), KGATE_SPLIT_HOST="127.0.0.1",
                        KGATE_SPLIT_PORTS="0", PYTHONDONTWRITEBYTECODE="1")
        K.STAGGER_S = 0

    def run_split(self, repo, *args, env=None, timeout=60):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=repo, capture_output=True, text=True, env=dict(self.env, **(env or {})), timeout=timeout)

    def rundir(self):
        dirs = sorted((self.state / "kgate").glob("split-*-*"))
        self.assertEqual(len(dirs), 1)
        return dirs[0]


class Deal(unittest.TestCase):
    IDS = [f"t{i:02d}" for i in range(20)]
    DUR = {f"t{i:02d}": float(20 - i) for i in range(20)}

    def test_longer_than_the_median_come_first(self):
        order, est, median = K.deal(self.IDS, self.DUR, 1)
        self.assertEqual(median, 10.5)
        self.assertEqual(set(order[:10]), {f"t{i:02d}" for i in range(10)})

    def test_a_test_far_longer_than_the_rest_is_always_first(self):
        dur = dict(self.DUR, t00=400.0)
        for seed in range(100):
            with self.subTest(seed=seed):
                self.assertEqual(K.deal(self.IDS, dur, seed)[0][0], "t00")

    def test_the_seed_changes_the_order_even_when_every_id_has_a_record(self):
        a = K.deal(self.IDS, self.DUR, 1)[0]
        b = K.deal(self.IDS, self.DUR, 2)[0]
        self.assertNotEqual(a, b)
        self.assertEqual(set(a[:10]), set(b[:10]))
        self.assertEqual(sorted(a), sorted(self.IDS))

    def test_the_seed_also_moves_the_long_half_with_distinct_recorded_times(self):
        # the long half has no tied times here (20..11 s), so the order would be the same for every seed if the seed only broke ties
        orders = {tuple(K.deal(self.IDS, self.DUR, seed)[0][:10]) for seed in range(30)}
        self.assertGreater(len(orders), 15)

    def test_the_same_seed_gives_the_same_order_whatever_order_the_list_came_in(self):
        self.assertEqual(K.deal(self.IDS, self.DUR, 7)[0], K.deal(list(reversed(self.IDS)), self.DUR, 7)[0])

    def test_with_one_id_or_no_records_it_still_deals_every_id_once(self):
        self.assertEqual(K.deal(["only"], {}, 3)[0], ["only"])
        order, est, median = K.deal(self.IDS, {}, 3)
        self.assertEqual(sorted(order), self.IDS)
        self.assertEqual(set(est.values()), {median})

    def test_an_unknown_id_counts_as_the_median_and_is_shuffled_with_the_short_ones(self):
        order, est, median = K.deal(self.IDS + ["new"], self.DUR, 1)
        self.assertEqual(est["new"], median)
        self.assertGreater(order.index("new"), 9)


class Limits(unittest.TestCase):
    def test_ten_times_the_record_with_a_floor_of_120_s(self):
        self.assertEqual(K.stuck_limit(30, 5), (300, 30))
        self.assertEqual(K.stuck_limit(4, 5), (120, 4))

    def test_an_unknown_id_is_judged_against_the_median(self):
        self.assertEqual(K.stuck_limit(None, 20), (200, 20))

    def test_the_kill_message_names_the_time_and_the_record(self):
        self.assertEqual(K.killed_message(121.4, 4.0, 5), "killed after 121 s; its recorded time is 4 s")
        self.assertIn("no recorded time", K.killed_message(200, None, 20))


class Settings(unittest.TestCase):
    def test_defaults_and_overrides(self):
        s = K.parse_settings('[split]\nlist = "a"\nrun = "b {items}"\n')
        self.assertEqual((s["pods"], s["lanes"], s["setup"], s["claim_seconds"]), (1, 1, "", 0))
        s = K.parse_settings('[split]\nlist = "a"\nrun = "b {items}"\npods = 6\nlanes = 4\n', pods=2)
        self.assertEqual((s["pods"], s["lanes"]), (2, 4))

    def test_files_is_a_table_of_names_and_paths(self):
        s = K.parse_settings('[split]\nlist = "a"\nrun = "b {items}"\n[split.files]\ncore = "~/x/core"\n')
        self.assertEqual(s["files"], {"core": "~/x/core"})
        self.assertEqual(K.parse_settings('[split]\nlist = "a"\nrun = "b {items}"\n')["files"], {})
        for text, why in (('[split]\nlist = "a"\nrun = "b {items}"\nfiles = "x"\n', "table"), ('[split]\nlist = "a"\nrun = "b {items}"\n[split.files]\n"a/b" = "x"\n', "name"),
                          ('[split]\nlist = "a"\nrun = "b {items}"\n[split.files]\n"-x" = "x"\n', "name"), ('[split]\nlist = "a"\nrun = "b {items}"\n[split.files]\ncore = 3\n', "path")):
            with self.subTest(text):
                with self.assertRaises(ValueError) as e:
                    K.parse_settings(text)
                self.assertIn(why, str(e.exception))

    def test_bad_settings_are_refused_with_the_reason(self):
        for text, why in (("", "no [split]"), ('[split]\nlist = "a"\n', "run"), ('[split]\nlist = "a"\nrun = "b"\n', "{items}"),
                          ('[split]\nlist = "a"\nrun = "b {items}"\npods = 0\n', "pods"), ('[split]\nlist = "a"\nrun = "b {items}"\nwhat = 1\n', "unknown")):
            with self.subTest(why):
                with self.assertRaises(ValueError) as e:
                    K.parse_settings(text)
                self.assertIn(why, str(e.exception))


class QueueTest(unittest.TestCase):
    def queue(self, cap=0, pods=2):
        import io
        return K.Queue(["a", "b", "c"], {i: (120, None) for i in "abc"}, pods, cap, io.StringIO())

    def test_a_waiting_worker_can_leave_and_running_workers_return_idle_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = K.Queue([], {}, 2, 0, io.StringIO())
            q.workflow_dir = Path(tmp)
            q.register({"first": ["a"], "last": ["b"]})
            self.assertEqual(q.claim(1, 0)["item"], "first")
            self.assertFalse((Path(tmp) / "active-2").exists())
            self.assertEqual(q.claim(1, 1)["item"], "last")
            self.assertEqual((Path(tmp) / "active-2").read_text(), "0")
            self.assertEqual((Path(tmp) / "active-1").read_text(), "2")
            for lane in (0, 0, 1):
                self.assertIsNone(q.claim(1, lane)["item"])
                self.assertEqual((Path(tmp) / "active-1").read_text(), str(1 - lane))

    def test_workers_agree_on_every_group_before_claiming_and_never_reset_the_cursor(self):
        q = K.Queue([], {}, 2, 0, io.StringIO())
        groups = {"large": ["a", "b"], "small": ["c"]}
        q.register(groups)
        first = q.claim(1)
        self.assertEqual(first["item"], "large")
        self.assertIsNone(first["limit_s"], "workflow groups keep the harness and job deadlines")
        q.register(groups)
        self.assertEqual(q.claim(2)["item"], "small")
        self.assertTrue(q.drained())
        for invalid in ({}, {"large": ["a", "b"], "small": ["a"]}, {"large": ["a", "b"]}):
            with self.subTest(groups=invalid), self.assertRaises(ValueError):
                q.register(invalid)
        self.assertIsNone(q.claim(2)["item"])

    def test_every_id_is_handed_out_once_in_order_and_then_none(self):
        q = self.queue()
        self.assertEqual([q.claim(1)["item"] for _ in range(4)], ["a", "b", "c", None])
        self.assertTrue(q.drained())

    def test_a_capped_pod_gets_nothing_after_its_cap_but_the_leftover_pod_does(self):
        q = self.queue(cap=0.05)
        self.assertEqual(q.claim(1)["item"], "a")
        q.first[1] -= q.cap * 2   # 0.1 s past a 0.05 s cap: a cap rounded up to a whole second would still claim
        self.assertIsNone(q.claim(1)["item"])
        self.assertEqual(q.claim(3)["item"], "b")   # pod 3 is the leftover pod of a 2-pod run: no cap


class Verdict(Base):
    """The verdict is read from a run directory alone, so these build one by hand."""

    def make(self, ids=("a", "b", "c"), pods=((1, 0), (2, 0)), handed=None, results=None):
        d = self.tmp / "run"
        shutil.rmtree(d, True)
        (d / "pods").mkdir(parents=True)
        order = list(ids)
        (d / "plan.json").write_text(json.dumps({"ids": sorted(ids), "order": order, "est": {i: 1 for i in ids}, "median": 1, "pods": 2, "lanes": 1,
                                                 "seed": 5, "repo": "r", "head": "h" * 40, "recorded": 0, "queue": "q", "rerun": ["kgate-split", "run", "--seed", "5"]}))
        (d / "pods.json").write_text(json.dumps({"elapsed_s": 9, "pods": [{"pod": k, "exit": code, "id": f"kgate-{k}"} for k, code in pods]}))
        handed = handed if handed is not None else {"a": 1, "b": 2, "c": 1}
        (d / "queue.jsonl").write_text("".join(json.dumps({"item": i, "pod": k, "at": "t"}) + "\n" for i, k in handed.items()))
        results = results if results is not None else {1: [("a", 0), ("c", 0)], 2: [("b", 0)]}
        for k, rs in results.items():
            (d / "pods" / str(k)).mkdir(exist_ok=True)
            (d / "pods" / str(k) / "results.jsonl").write_text("".join(json.dumps({"id": i, "pod": k, "exit": code, "seconds": 1, "start": 1}) + "\n" for i, code in rs))
        return d

    def test_every_id_once_and_every_pod_ended_is_a_pass(self):
        got = K.check(self.make())
        self.assertEqual((got["exit"], got["verdict"]), (0, "PASS"))

    def test_workflow_receipt_needs_one_tree_and_matching_test_names_per_group(self):
        d = self.make()
        plan = json.loads((d / "plan.json").read_text())
        plan.update(workflow=True, groups={name: [name + ".test"] for name in plan["ids"]})
        (d / "plan.json").write_text(json.dumps(plan))
        meta = json.loads((d / "pods.json").read_text())
        for pod in meta["pods"]:
            pod["tree"] = "same"
            folder = d / "pods" / str(pod["pod"])
            path = folder / "results.jsonl"
            records = K.read_jsonl(path)
            for r in records:
                name = r["id"]
                r["log"] = name + ".log"
                (folder / r["log"]).write_text(f"ids run {name}: {name}.test\n")
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
        (d / "pods.json").write_text(json.dumps(meta))
        self.assertEqual(K.check(d)["exit"], 0)
        meta["pods"][1]["tree"] = "different"
        (d / "pods.json").write_text(json.dumps(meta))
        self.assertEqual(K.check(d)["exit"], 1)
        meta["pods"][1]["tree"] = "same"
        (d / "pods.json").write_text(json.dumps(meta))
        for wrong in ("", "ids run b: a.test", "ids run b: b.test b.test"):
            (d / "pods/2/b.log").write_text(wrong)
            self.assertEqual(K.check(d)["exit"], 1)

    def test_only_a_worker_released_before_starting_can_be_absent(self):
        d = self.make(ids=("a",), pods=((1, 69), (2, 0)), handed={"a": 2}, results={2: [("a", 0)]})
        plan = json.loads((d / "plan.json").read_text())
        plan.update(workflow=True, groups={"a": ["a.test"]})
        (d / "plan.json").write_text(json.dumps(plan))
        meta = json.loads((d / "pods.json").read_text())
        meta["pods"][1]["tree"] = "same"
        folder = d / "pods/2"
        (folder / "a.log").write_text("ids run a: a.test\n")
        records = folder / "results.jsonl"
        records.write_text(json.dumps(dict(K.read_jsonl(records)[0], log="a.log")) + "\n")
        for unused, expected in ((False, 69), (True, 0)):
            meta["pods"][0]["unused"] = unused
            (d / "pods.json").write_text(json.dumps(meta))
            self.assertEqual(K.check(d)["exit"], expected)
        records.write_text("")
        self.assertNotEqual(K.check(d)["exit"], 0)

    def test_unfinished_workflow_worker_is_not_a_test_failure(self):
        for handed in ({}, {"a": 1}):
            d = self.make(ids=("a",), pods=((1, 69), (2, 0)), handed=handed, results={})
            plan = json.loads((d / "plan.json").read_text())
            plan.update(workflow=True, groups={"a": ["a.test"]})
            (d / "plan.json").write_text(json.dumps(plan))
            meta = json.loads((d / "pods.json").read_text())
            meta["pods"][1]["tree"] = "same"
            (d / "pods.json").write_text(json.dumps(meta))
            code, text = K.receipt(d)
            self.assertEqual(code, 69, text)
            self.assertIn("NOT RUN: pod 1", text)

    def test_an_id_removed_from_the_outputs_is_incomplete_and_exit_1(self):
        got = K.check(self.make(results={1: [("a", 0)], 2: [("b", 0)]}))
        self.assertEqual((got["exit"], got["verdict"]), (1, "INCOMPLETE"))
        self.assertIn("INCOMPLETE: lost: c handed out to pod 1, no result", got["lines"])

    def test_an_id_reported_twice_is_incomplete(self):
        got = K.check(self.make(results={1: [("a", 0), ("c", 0)], 2: [("b", 0), ("a", 0)]}))
        self.assertEqual(got["exit"], 1)
        self.assertTrue(any(l.startswith("INCOMPLETE: dup: a reported 2 times") for l in got["lines"]))

    def test_an_id_that_is_not_in_the_list_is_incomplete(self):
        got = K.check(self.make(results={1: [("a", 0), ("c", 0), ("zzz", 0)], 2: [("b", 0)]}))
        self.assertEqual(got["exit"], 1)
        self.assertTrue(any("extra: zzz" in l for l in got["lines"]))

    def test_ids_lost_with_a_pod_that_did_not_run_to_its_end_are_not_run_not_failed(self):
        got = K.check(self.make(pods=((1, 69), (2, 0)), results={1: [], 2: [("b", 0)]}))
        self.assertEqual((got["exit"], got["verdict"]), (69, "NOT RUN"))

    def test_a_failure_wins_over_a_pod_that_did_not_run(self):
        got = K.check(self.make(pods=((1, 69), (2, 1)), results={1: [], 2: [("b", 1)]}))
        self.assertEqual(got["exit"], 1)

    def test_a_pod_that_never_started_and_took_nothing_is_dropped_when_the_others_ran_everything(self):
        got = K.check(self.make(pods=((1, 0), (2, 75)), handed={"a": 1, "b": 1, "c": 1}, results={1: [("a", 0), ("b", 0), ("c", 0)], 2: []}))
        self.assertEqual(got["exit"], 0)
        self.assertTrue(any(l.startswith("note: pod 2 did not run") for l in got["lines"]))

    def test_ids_nobody_took_because_a_pod_did_not_run_are_not_run(self):
        got = K.check(self.make(pods=((1, 0), (2, 69)), handed={"a": 1}, results={1: [("a", 0)], 2: []}))
        self.assertEqual(got["exit"], 69)

    def test_ids_nobody_took_though_every_pod_ended_are_incomplete(self):
        got = K.check(self.make(handed={"a": 1}, results={1: [("a", 0)], 2: []}))
        self.assertEqual(got["exit"], 1)

    def test_the_check_command_reads_only_the_directory(self):
        d = self.make(results={1: [("a", 0)], 2: [("b", 0)]})
        done = self.run_split(self.tmp, "check", str(d))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("VERDICT: INCOMPLETE", done.stdout)
        self.assertIn("rerun with: kgate-split run --seed 5", done.stdout)


class PodWorker(Base):
    def test_a_test_over_its_limit_is_killed_with_the_message_and_its_group_ends(self):
        out = self.tmp / "out"
        (out / "logs").mkdir(parents=True)
        marker = self.tmp / "child.pid"
        claimed = {"item": "stuck", "limit_s": 1, "recorded_s": 0.5}
        t0 = time.time()
        # real-clock: A live child must outlast the worker deadline unless the whole group is killed.
        r = K.run_one(claimed, 1, 0, 1, out, self.tmp, f"sleep 60 & echo $! > {marker}; wait", 1.0)
        # real-clock: A worker that waits for the stuck command violates the live process timeout.
        self.assertLess(time.time() - t0, 20)
        self.assertEqual((r["exit"], r["killed"]), (124, True))
        self.assertRegex(r["message"], r"^killed after \d+ s; its recorded time is 0\.5 s$")
        child = int(marker.read_text())
        deadline = time.monotonic() + 10
        # safety-deadline: Fail if the child remains live after group cleanup.
        while time.monotonic() < deadline:
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True, text=True, check=False)
            if state.returncode == 1 or state.stdout.strip().startswith("Z"):
                break
            time.sleep(0.02)
        else:
            os.kill(child, signal.SIGKILL)
            self.fail("a child of the killed test survived")

    def test_the_command_gets_the_id_in_the_file_and_its_pod_and_lane_in_the_environment(self):
        out = self.tmp / "out"
        (out / "logs").mkdir(parents=True)
        r = K.run_one({"item": "my id", "limit_s": 30, "recorded_s": None}, 3, 2, 1, out, self.tmp, 'echo "$(cat {items}) $KGATE_SPLIT_ID $KGATE_SPLIT_POD $KGATE_SPLIT_LANE"', 1.0)
        self.assertEqual(r["exit"], 0)
        self.assertEqual((out / r["log"]).read_text().strip(), "my id my id 3 2")


class PodOwnId(Base):
    """A pod that reaped dead jobs before it named its own is credited with its own results (coordinator main run 74695fd93ae6, pods 5 and 6)."""

    def test_a_pod_that_reaped_dead_jobs_first_gets_its_64_pass_not_lost(self):
        # fixtures/pod5/output.txt is all 102 lines pod 5 printed in that run: two "kgate: ended ..." reap lines come before its own "kgate: pod ... on"
        # line. results.jsonl is the file that pod's job wrote to /out (64 results, all exit 0). The queue token, two private IPs and the node name
        # are replaced; nothing else is cut.
        fixture = Path(__file__).parent / "fixtures" / "pod5"
        own, reaped = "kgate-1795467050-28873", ("kgate-1795465837-822040", "kgate-1795466738-1222634")
        ids = [json.loads(line)["id"] for line in (fixture / "results.jsonl").read_text().splitlines()]
        self.assertEqual(len(ids), 64)
        state = self.state / "kgate"
        state.mkdir(parents=True)
        with open(state / "log.jsonl", "w") as f:
            for kid, code in ((reaped[0], 143), (reaped[1], 143), (own, 0)):
                f.write(json.dumps({"id": kid, "exit": code, "ran": True, "node": "node-1"}) + "\n")
        for kid in reaped:   # the dead jobs left an output folder with no results
            (state / f"{kid}.out").mkdir()
            (state / f"{kid}.out" / "results.jsonl").write_text("")
        (state / f"{own}.out").mkdir()
        shutil.copy(fixture / "results.jsonl", state / f"{own}.out" / "results.jsonl")
        rundir = self.tmp / "split-1-1"
        (rundir / "pods" / "5").mkdir(parents=True)
        (rundir / "plan.json").write_text(json.dumps({"run": rundir.name, "repo": "r", "head": "h" * 40, "seed": 1, "ids": sorted(ids), "order": ids, "est": {}, "median": 10,
                                                      "recorded": 0, "pods": 7, "lanes": 3, "queue": "http://q", "rerun": ["kgate-split", "run"]}))
        (rundir / "queue.jsonl").write_text("".join(json.dumps({"item": i, "pod": 5}) + "\n" for i in ids))

        class Replay:   # stands for the kgate client: prints what the real one printed
            def start(self, argv, **kw):
                return subprocess.Popen(["cat", str(fixture / "output.txt")], **kw)

        with contextlib.redirect_stdout(io.StringIO()):   # run_pod echoes every pod line
            done = {5: K.run_pod(5, 7, Replay(), [], [], "", io.StringIO(), state, threading.Event(), "fixture")}
        K.merge_pod_outputs(done, state, rundir)
        (rundir / "pods.json").write_text(json.dumps({"pods": [done[5]]}))
        code, text = K.receipt(rundir)
        self.assertIn("VERDICT: PASS: 64 PASS, 0 FAIL of 64", text)
        self.assertNotIn("lost", text)
        self.assertNotIn("INCOMPLETE", text)
        self.assertEqual(code, 0)
        self.assertEqual(done[5]["id"], own)


class Runs(Base):
    def shard_flags(self):
        return [json.loads(line) for line in (self.state / "kgate" / "argv.jsonl").read_text().splitlines()]

    def test_a_shard_is_started_unpinned_unless_the_caller_pins_it(self):
        # kgate-split makes no pod itself: each shard is one `kgate ... -- CMD` job, and kgate keeps an unpinned pod off a machine labelled `pinned` (tests/kgate: PodSpec)
        repo = write_repo(self.tmp / "a", {f"t{i}.sh": "exit 0\n" for i in range(4)}, "pods = 2\nlanes = 1\n")
        done = self.run_split(repo, "run")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        flags = self.shard_flags()
        self.assertEqual(len(flags), 2)
        self.assertFalse(any("--node" in f for f in flags), flags)
        shutil.rmtree(self.state, True)
        repo = write_repo(self.tmp / "b", {f"t{i}.sh": "exit 0\n" for i in range(4)}, "pods = 2\nlanes = 1\n")
        self.assertEqual(self.run_split(repo, "run", "--", "--node", "cartwmic-g14-wsl").returncode, 0)
        self.assertTrue(all(f[-2:] == ["--node", "cartwmic-g14-wsl"] for f in self.shard_flags()))

    def test_workflow_workers_discover_and_report_the_checkout_tests(self):
        repo = write_repo(self.tmp, {})
        (repo / "scripts").mkdir()
        for script in ("ci-par.py", "ci-par-suites.py"):
            shutil.copy(ROOT / "scripts" / script, repo / "scripts" / script)
        folder = repo / "tests" / "t3-workflows"
        folder.mkdir()
        (folder / "test_t3_workflows_gate_and_watchdog.py").write_text(
            "import unittest\nclass T3WorkflowsTests(unittest.TestCase):\n"
            "    def test_watchdog_is_crash_aware_and_logs_every_scan_first(self): pass\n")
        (folder / "test_new.py").write_text("import unittest\nclass New(unittest.TestCase):\n    def test_added(self): pass\n")
        done = self.run_split(repo, "run", "--pods", "2", "--workers", "8", env={"RUN_AND_WAKE_JOB": "parent"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Ran 2 tests", done.stdout)
        self.assertNotIn("seed:", done.stdout)
        self.assertIn("test_new.New.test_added", done.stdout)
        self.assertEqual(K.check(self.rundir())["verdict"], "PASS")
        self.assertEqual(self.shard_flags(), [[], []])

        (folder / "test_new.py").write_text("def renamed(): pass\n")
        empty = self.run_split(repo, "run", "--pods", "2", "--workers", "8")
        self.assertNotEqual(empty.returncode, 0, empty.stdout + empty.stderr)
        self.assertIn("test_new.py", empty.stdout + empty.stderr)

    def test_a_green_run_over_two_pods_and_two_lanes_reports_every_id_once(self):
        barrier = self.tmp / "lanes"
        barrier.mkdir()
        body = f"""touch "{barrier}/$KGATE_SPLIT_POD-$KGATE_SPLIT_LANE"
# real-clock: separate worker processes rendezvous through files before any lane exits
until [ "$(ls "{barrier}" | wc -l)" -eq 4 ]; do sleep 0.01; done
"""
        repo = write_repo(self.tmp, {f"t{i}.sh": body for i in range(8)}, "pods = 2\nlanes = 2\n")
        done = self.run_split(repo, "run", "--seed", "11")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("VERDICT: PASS: 8 PASS, 0 FAIL of 8", done.stdout)
        self.assertIn("seed: 11", done.stdout)
        self.assertIn("rerun with: kgate-split run --seed 11", done.stdout)
        got = K.check(self.rundir())
        self.assertEqual(sorted(r["id"] for r in got["results"]), sorted(f"t{i}.sh" for i in range(8)))
        self.assertEqual(len(got["pods"]), 2)

    def test_a_failing_test_is_reported_with_its_output_and_exit_1(self):
        repo = write_repo(self.tmp, {"ok.sh": "exit 0\n", "bad.sh": "echo why-it-broke\nexit 3\n"})
        done = self.run_split(repo, "run")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("FAIL bad.sh", done.stdout)
        self.assertIn("why-it-broke", done.stdout)
        self.assertIn("VERDICT: FAILED", done.stdout)

    def test_the_same_seed_hands_the_tests_out_in_the_same_order_and_another_seed_does_not(self):
        orders = {}
        for name, seed in (("a", "5"), ("b", "5"), ("c", "6")):
            repo = write_repo(self.tmp / name, {f"t{i:02d}.sh": "exit 0\n" for i in range(12)})
            shutil.rmtree(self.state, True)
            self.assertEqual(self.run_split(repo, "run", "--seed", seed).returncode, 0)
            orders[name] = [h["item"] for h in K.read_jsonl(self.rundir() / "queue.jsonl")]
        self.assertEqual(orders["a"], orders["b"])
        self.assertNotEqual(orders["a"], orders["c"])

    def test_the_rerun_line_keeps_the_pods_and_lanes_it_was_given(self):
        repo = write_repo(self.tmp, {"t.sh": "exit 0\n"})
        done = self.run_split(repo, "run", "--seed", "9", "--pods", "1", "--lanes", "2")
        self.assertIn("rerun with: kgate-split run --seed 9 --pods 1 --lanes 2", done.stdout)

    def test_a_pod_that_never_started_is_started_once_more(self):
        repo = write_repo(self.tmp, {f"t{i}.sh": "exit 0\n" for i in range(4)}, "pods = 2\n")
        done = self.run_split(repo, "run", env={"FAKE_KGATE_NOSTART": "2"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("never started (kgate exit 75", done.stdout)

    def test_a_failing_setup_means_the_pod_did_not_run_and_the_run_is_not_run_not_failed(self):
        repo = write_repo(self.tmp, {"t.sh": "exit 0\n"}, 'setup = "exit 7"\n')
        done = self.run_split(repo, "run")
        self.assertEqual(done.returncode, 69, done.stdout + done.stderr)
        self.assertIn("setup failed (exit 7)", done.stdout)
        self.assertIn("VERDICT: NOT RUN", done.stdout)

    def test_a_host_file_is_served_to_every_pods_setup_and_tests_by_name(self):
        core = self.tmp / "host-core"
        core.write_bytes(b"core\x00bytes\n")
        repo = write_repo(self.tmp, {"t.sh": 'cmp "$KGATE_SPLIT_FILES/core" "' + str(core) + '" && echo ok > /dev/null\n'},
                          f'pods = 2\nsetup = \'test -s "$KGATE_SPLIT_FILES/core" && cp "$KGATE_SPLIT_FILES/core" "$KGATE_OUT/core-seen"\'\n[split.files]\ncore = "{core}"\n')
        done = self.run_split(repo, "run", "--seed", "3")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        plan = json.loads((self.rundir() / "plan.json").read_text())
        self.assertEqual(list(plan["files"]), ["core"])
        self.assertEqual(len(plan["files"]["core"]), 64)
        for pod in (1,):
            self.assertEqual((self.rundir() / "pods" / str(pod) / "core-seen").read_bytes(), b"core\x00bytes\n")

    def test_a_host_file_that_is_missing_stops_the_run_before_any_pod_starts(self):
        repo = write_repo(self.tmp, {"t.sh": "exit 0\n"}, '[split.files]\ncore = "' + str(self.tmp / "nope") + '"\n')
        done = self.run_split(repo, "run")
        self.assertEqual(done.returncode, 69, done.stdout + done.stderr)
        self.assertIn("files.core: cannot read", done.stderr)
        self.assertIn("No kgate job was started", done.stderr)
        self.assertEqual(list((self.state / "kgate").glob("kgate-*.out")), [])

    def test_a_relative_host_file_is_read_next_to_the_profile(self):
        repo = write_repo(self.tmp, {"t.sh": 'test -s "$KGATE_SPLIT_FILES/core"\n'}, '[split.files]\ncore = "core.bin"\n')
        (repo / "core.bin").write_text("x")
        done = self.run_split(repo, "run")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_pod_stops_claiming_after_the_cap_and_a_leftover_pod_runs_the_rest(self):
        # real-clock: the claim cap is read from kgate-split's own Python clock, which the shared clock does not reach yet.
        repo = write_repo(self.tmp, {f"t{i}.sh": "sleep 0.6\n" for i in range(6)}, "claim_seconds = 1\n")
        done = self.run_split(repo, "run")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("leftover pod 2", done.stdout)

    def test_a_removed_report_in_a_saved_run_is_found_by_check(self):
        repo = write_repo(self.tmp, {f"t{i}.sh": "exit 0\n" for i in range(5)})
        self.assertEqual(self.run_split(repo, "run").returncode, 0)
        run = self.rundir()
        results = run / "pods" / "1" / "results.jsonl"
        lines = results.read_text().splitlines()
        results.write_text("\n".join(lines[1:]) + "\n")
        done = self.run_split(repo, "check", str(run))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("VERDICT: INCOMPLETE", done.stdout)

    def test_a_list_that_prints_an_id_twice_or_nothing_is_refused_before_any_pod(self):
        repo = write_repo(self.tmp, {"t.sh": "exit 0\n"})
        (repo / "kgate.toml").write_text('[split]\nlist = "echo a; echo a"\nrun = "true {items}"\n')
        done = self.run_split(repo, "run")
        self.assertEqual(done.returncode, 64, done.stderr)
        (repo / "kgate.toml").write_text('[split]\nlist = "true"\nrun = "true {items}"\n')
        self.assertEqual(self.run_split(repo, "run").returncode, 64)

    def test_term_stops_every_pod_and_merges_nothing(self):
        repo = write_repo(self.tmp, {"t.sh": "exit 0\n"}, "pods = 2\n")
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "run"], cwd=repo, env=dict(self.env, FAKE_KGATE_HANG="1"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        # Stop only once both fake pods are up and hold their TERM handler; a pod still starting up would be killed by the default action, unrecorded.
        deadline = time.time() + 20
        # safety-deadline: Both pods must install their signal handlers before TERM.
        while time.time() < deadline and len(list((self.state / "kgate").glob("hanging-*"))) < 2:
            time.sleep(0.05)
        if len(list((self.state / "kgate").glob("hanging-*"))) != 2:
            proc.terminate()
            proc.communicate(timeout=30)
            self.fail("both pods should be up before TERM")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143, out + err)
        self.assertEqual(len(list((self.state / "kgate").glob("termed-*"))), 2)
        self.assertFalse((self.rundir() / "receipt.txt").exists())
        self.assertIn("stopped by SIGTERM", err)


class Durations(Base):
    def test_it_refits_the_file_from_green_runs_with_the_median_per_id(self):
        # real-clock: the worker times each job with its own clock; only a job that takes time shows it records the time.
        repo = write_repo(self.tmp, {"slow.sh": "sleep 0.6\n", "fast.sh": "exit 0\n"}, 'durations = "d.json"\n')
        for slow in (2, 6):
            previous = set((self.state / "kgate").glob("split-*-*"))
            self.assertEqual(self.run_split(repo, "run").returncode, 0)
            run, = set((self.state / "kgate").glob("split-*-*")) - previous
            path = run / "pods" / "1" / "results.jsonl"
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertGreater(next(r["seconds"] for r in rows if r["id"] == "slow.sh"), 0.5, rows)
            for row in rows:
                row["seconds"] = slow if row["id"] == "slow.sh" else 1
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        done = self.run_split(repo, "durations")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        fitted = json.loads((repo / "d.json").read_text())
        self.assertEqual(list(fitted), ["slow.sh", "fast.sh"])
        self.assertEqual(fitted, {"slow.sh": 4.0, "fast.sh": 1.0})
        self.assertIn("plan against actual", done.stdout)
        self.assertIn("pod 1/1", done.stdout)


class StartupImports(unittest.TestCase):
    def test_a_start_does_not_import_what_only_some_paths_use(self):
        # statistics and tomllib are for the host side, urllib.request for a pod worker: importing them costs every start about 20 to 30 ms of CPU.
        probe = """import contextlib, io, runpy, sys
script, names = sys.argv[1], sys.argv[2:]
sys.argv = [script, "-h"]
try:
    with contextlib.redirect_stdout(io.StringIO()):
        runpy.run_path(script, run_name="__main__")
except SystemExit:
    pass
print(" ".join(n for n in names if n in sys.modules))
"""
        r = subprocess.run([sys.executable, "-c", probe, str(SCRIPT), "statistics", "tomllib", "urllib.request"], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, ""), r.stderr)


if __name__ == "__main__":
    unittest.main()

"""steward-inputs-push end to end: the real command and the real rsync, with a stand-in for kubectl.sh that runs the pod's side in a scratch folder.
Also which profiles get the command, and that session-cost.service runs it last without letting it fail the unit.
Run: python3 -m unittest discover -s tests/session-cost
"""
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)

COMMAND = REPO / "dot_local/bin/executable_steward-inputs-push"
FILES = {".local/bin/steward-inputs-push", ".local/share/agent-host-copy/pod-rsh.sh"}
STATE, SHARE = ".local/state", ".local/share"
DB = STATE + "/token-efficiency/usage.sqlite"
REVIEW = SHARE + "/agent-traces/emitted/review"
RECORDS = STATE + "/agent-ops/change-records"
INTENTS = STATE + "/coordinator/intents"
LOGS = ("workflows", "agent-check", "vouch", "decision-cli", "plane-sync")

# Runs the command after "--" here, as the pod would. STUB_CUT=N passes only the first N bytes to the receiving side of the usage.sqlite copy, then hangs up.
STUB = """#!/bin/sh
[ -n "${STUB_FAIL:-}" ] && { echo "stub: pod unreachable" >&2; exit 1; }
while [ "$1" != "--" ]; do shift; done
shift
case "${STUB_CUT:-}:$*" in
  :*) exec "$@" ;;
  */.local/state/token-efficiency/*) dd bs=1 count="$STUB_CUT" status=none | "$@" ;;
  *) exec "$@" ;;
esac
"""


def write(path, text, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def database(path, rows, mtime=1_800_000_000):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("create table requests(msgid text, ts text, pad text)")
    db.executemany("insert into requests values(?, '2026-12-21T07:00:00.000Z', ?)", [("m%d" % i, os.urandom(200).hex()) for i in range(rows)])
    db.commit()
    db.close()
    os.utime(path, (mtime, mtime))


def count(path):
    db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    try:
        assert db.execute("pragma integrity_check").fetchone() == ("ok",)
        return db.execute("select count(*) from requests").fetchone()[0]
    finally:
        db.close()


def tree(root):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(root.rglob("*")) if p.is_file()}


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("rsync"), "Linux and rsync needed")
class PushTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home, self.pod = self.tmp / "home", self.tmp / "pod"
        self.pod.mkdir()
        write(self.tmp / "kubectl.sh", STUB)
        database(self.home / DB, 2000)
        write(self.home / STATE / "token-efficiency/log.jsonl", '{"host":"desk"}\n')
        write(self.home / SHARE / "token-efficiency-snapshots/2026-12-21.json", "{}\n")
        write(self.home / INTENTS / ("a" * 64 + ".json"), '{"lines":[]}\n')
        write(self.home / RECORDS / "one.json", '{"outcome":"completed"}\n')
        write(self.home / REVIEW / "repo#1/findings.jsonl", '{"round":1}\n')
        write(self.home / REVIEW / "agent-3:x/round-1/REVIEW.md", "VERDICT: PASS\n")
        for name in LOGS:
            write(self.home / STATE / "agent-ops" / (name + ".jsonl"), '{"log":"%s"}\n' % name)
        # never sent
        write(self.home / STATE / "agent-ops/quota-report.jsonl", "{}\n")
        write(self.home / ".claude/projects/p/s.jsonl", "{}\n")
        write(self.home / ".t3/userdata/statev2.sqlite", "x")

    def push(self, *args, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "AGENT_", "STEWARD_"))}
        e.update(HOME=str(self.home), XDG_RUNTIME_DIR=str(self.tmp), AGENT_HOST_KUBECTL=str(self.tmp / "kubectl.sh"), AGENT_HOST_HOME=str(self.pod), **env)
        return subprocess.run([sys.executable, str(COMMAND), *args], capture_output=True, text=True, env=e, timeout=30)

    def rows(self):
        return [json.loads(x) for x in (self.home / STATE / "agent-ops/steward-inputs-push.jsonl").read_text().splitlines()]

    def item(self, name, row=-1):
        return next(i for i in self.rows()[row]["items"] if i["name"] == name)

    def test_first_copy_sends_each_input_to_its_place_and_nothing_else(self):
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(count(self.pod / DB), 2000)
        same = [SHARE + "/token-efficiency-snapshots/2026-12-21.json", INTENTS + "/" + "a" * 64 + ".json", RECORDS + "/one.json",
                REVIEW + "/repo#1/findings.jsonl", REVIEW + "/agent-3:x/round-1/REVIEW.md"]
        moved = {"omarchy-state/token-efficiency/log.jsonl": STATE + "/token-efficiency/log.jsonl",
                 **{"omarchy-state/agent-ops/%s.jsonl" % n: STATE + "/agent-ops/%s.jsonl" % n for n in LOGS}}
        got = tree(self.pod)
        self.assertEqual(set(got), {DB, *same, *moved})
        for there, here in {**{p: p for p in same}, **moved}.items():
            self.assertEqual(got[there][1], (self.home / here).read_bytes(), there)
        row = self.rows()[-1]
        self.assertEqual((row["action"], row["outcome"], row["dry_run"]), ("steward-inputs-push", "ok", False))
        self.assertEqual(self.item("reviews")["new"], 2)

    def test_an_unchanged_second_copy_sends_nothing(self):
        self.push()
        before = tree(self.pod)
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(tree(self.pod), before)
        self.assertEqual([(i["new"], i["replaced"]) for i in self.rows()[-1]["items"]], [(0, 0)] * len(self.rows()[-1]["items"]))

    def test_a_changed_file_is_sent_again_and_a_file_deleted_here_stays_there(self):
        self.push()
        write(self.home / REVIEW / "repo#1/findings.jsonl", '{"round":1}\n{"round":2}\n')
        (self.home / RECORDS / "one.json").unlink()
        self.push()
        self.assertIn('"round":2', (self.pod / REVIEW / "repo#1/findings.jsonl").read_text())
        self.assertTrue((self.pod / RECORDS / "one.json").exists())
        self.assertEqual((self.item("reviews")["new"], self.item("reviews")["replaced"]), (0, 1))

    def test_a_newer_pod_file_is_kept_and_counted(self):
        for rel in (DB, RECORDS + "/one.json", REVIEW + "/repo#1/findings.jsonl"):
            write(self.pod / rel, "the pod's own", mtime=4_000_000_000)
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for rel in (DB, RECORDS + "/one.json", REVIEW + "/repo#1/findings.jsonl"):
            self.assertEqual((self.pod / rel).read_text(), "the pod's own", rel)
        self.assertEqual([self.item(n)["kept"] for n in ("usage-db", "change-records", "reviews")], [1, 1, 1])

    def test_an_older_pod_file_that_is_replaced_is_set_aside_first(self):
        for rel in (RECORDS + "/one.json", REVIEW + "/repo#1/findings.jsonl"):
            write(self.pod / rel, "only the pod had this", mtime=1)
        self.assertEqual(self.push().returncode, 0)
        self.assertEqual((self.pod / RECORDS / "one.json").read_text(), '{"outcome":"completed"}\n')
        kept = {str(p.relative_to(self.pod / "omarchy-state/replaced")).split("/", 1)[1]: p.read_text() for p in (self.pod / "omarchy-state/replaced").rglob("*") if p.is_file()}
        self.assertEqual(kept, {"change-records/one.json": "only the pod had this", "reviews/repo#1/findings.jsonl": "only the pod had this"})

    def test_a_review_file_that_differs_only_in_time_is_not_replaced(self):
        write(self.pod / REVIEW / "repo#1/findings.jsonl", '{"round":1}\n', mtime=1)
        self.push()
        self.assertEqual((self.item("reviews")["new"], self.item("reviews")["replaced"]), (1, 0))

    def test_an_intent_the_pod_already_has_is_never_replaced(self):
        write(self.pod / INTENTS / ("a" * 64 + ".json"), "the pod's own", mtime=1)
        self.push()
        self.assertEqual((self.pod / INTENTS / ("a" * 64 + ".json")).read_text(), "the pod's own")

    def test_an_older_usage_database_is_replaced_with_a_consistent_copy_while_the_source_is_open(self):
        database(self.pod / DB, 5, mtime=1_700_000_000)
        writer = sqlite3.connect(self.home / DB)   # committed rows that sit beside the main file: copying that file alone would lose them
        self.addCleanup(writer.close)
        writer.execute("pragma journal_mode=wal")
        writer.executemany("insert into requests values(?, '2026-12-21T07:30:00.000Z', '')", [("w%d" % i,) for i in range(10)])
        writer.commit()
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(count(self.pod / DB), 2010)

    def test_a_cut_off_copy_leaves_the_old_database_whole_and_sends_the_rest(self):
        database(self.pod / DB, 5, mtime=1_700_000_000)
        before = (self.pod / DB).read_bytes()
        r = self.push(STUB_CUT="200000")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.pod / DB).read_bytes(), before)
        self.assertEqual([p.name for p in (self.pod / DB).parent.iterdir()], ["usage.sqlite"])   # no half file left behind
        self.assertIn("ERROR: usage-db", r.stderr)
        self.assertEqual((self.rows()[-1]["outcome"], self.item("usage-db")["outcome"], self.item("reviews")["outcome"]), ("failed", "failed", "ok"))
        self.assertTrue(self.item("usage-db")["error"])
        self.assertEqual(self.push().returncode, 0)   # the next run repairs it
        self.assertEqual(count(self.pod / DB), 2000)

    def test_an_unreachable_pod_is_loud_and_leaves_a_row(self):
        r = self.push(STUB_FAIL="1")
        self.assertEqual(r.returncode, 69)
        self.assertIn("ERROR: cannot reach the pod: stub: pod unreachable", r.stderr)
        self.assertEqual((self.rows()[-1]["outcome"], self.rows()[-1]["error"]), ("unreachable", "stub: pod unreachable"))

    def test_dry_run_writes_nothing_on_the_pod_and_says_what_it_would_do(self):
        write(self.pod / RECORDS / "one.json", "older", mtime=1)
        before = tree(self.pod), sorted(self.pod.rglob("*"))
        r = self.push("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((tree(self.pod), sorted(self.pod.rglob("*"))), before)   # no file and no folder
        self.assertRegex(r.stdout, r"change-records: would send 0 new, replace 1")
        self.assertRegex(r.stdout, r"would replace <f\S+ one.json")
        self.assertIs(self.rows()[-1]["dry_run"], True)

    def test_a_second_run_at_the_same_time_steps_aside(self):
        with open(self.tmp / "steward-inputs-push.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            r = self.push()
        self.assertEqual(r.returncode, 0)
        self.assertEqual((self.rows()[-1]["outcome"], list(self.pod.iterdir())), ("busy", []))

    def test_a_missing_input_is_a_failure_the_others_survive(self):
        shutil.rmtree(self.home / INTENTS)
        r = self.push()
        self.assertEqual(r.returncode, 1)
        self.assertIn("intents", r.stderr)
        self.assertEqual(self.item("intents")["outcome"], "failed")
        self.assertTrue((self.pod / RECORDS / "one.json").exists())


class ServiceTest(unittest.TestCase):
    def test_the_push_is_the_last_step_and_its_failure_does_not_fail_the_unit(self):
        steps = re.findall(r"^ExecStart=(.*)$", (REPO / "dot_config/systemd/user/session-cost.service").read_text(), re.M)
        self.assertEqual([s.split("/")[-1] for s in steps], ["collect.py", "session_cost.py --snapshot", "steward-inputs-push"])
        self.assertEqual([s.startswith("-") for s in steps], [False, False, True])


def managed(profile, extra=""):
    with tempfile.TemporaryDirectory() as tmp:
        home, cfg = Path(tmp) / "home", Path(tmp) / "chezmoi.yaml"
        home.mkdir()
        cfg.write_text("data:\n  profile: %s\n%s" % (profile, extra))
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home), "managed"],
                           capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
    assert r.returncode == 0, r.stderr
    return set(r.stdout.split())


@unittest.skipUnless(sys.platform.startswith("linux"), "the gate needs Linux")
class GateTest(unittest.TestCase):
    def test_only_the_personal_linux_desktop_gets_it(self):
        with ThreadPoolExecutor() as pool:
            desk, work, pod = pool.map(lambda a: managed(*a), [("personal",), ("axon-work-computer",), ("personal", "  container:\n    enabled: true\n")])
        self.assertLessEqual(FILES, desk)
        self.assertEqual((FILES & work, FILES & pod), (set(), set()))


if __name__ == "__main__":
    unittest.main()

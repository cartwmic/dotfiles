"""steward-inputs-push end to end: the real command and the real rsync, with a stand-in for kubectl.sh that runs the pod's side in a scratch folder.
Also which profiles get the command, and that session-cost.service runs it last without letting it fail the unit.
Run: python3 -m unittest discover -s tests/session-cost
"""
import json
import os
import re
import runpy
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
STATE, SHARE, DESK = ".local/state/", ".local/share/", "omarchy-state/"
DB, REVIEW, INTENT = "token-efficiency/usage.sqlite", "agent-traces/emitted/review", "coordinator/intents/" + "a" * 64 + ".json"
RECEIPT = "steward-inputs-receipt.json"
# Each input file here -> its place under ~/omarchy-state on the pod.
INPUTS = {STATE + "token-efficiency/log.jsonl": "token-efficiency/log.jsonl", SHARE + "token-efficiency-snapshots/2026-12-21.json": "token-efficiency-snapshots/2026-12-21.json",
          STATE + INTENT: INTENT, STATE + "agent-ops/change-records/one.json": "agent-ops/change-records/one.json",
          SHARE + REVIEW + "/repo#1/findings.jsonl": REVIEW + "/repo#1/findings.jsonl", SHARE + REVIEW + "/agent-3:x/round-1/REVIEW.md": REVIEW + "/agent-3:x/round-1/REVIEW.md",
          **{STATE + "agent-ops/%s.jsonl" % n: "agent-ops/%s.jsonl" % n for n in ("workflows", "agent-check", "vouch", "decision-cli", "plane-sync")}}

# Runs the command after "--" here, as the pod would, and notes it in calls. STUB_CUT=N passes only the first N bytes of the usage database, then hangs up. STUB_HOLD=FIFO waits for a line on it first.
STUB = """#!/bin/sh
[ -n "${STUB_FAIL:-}" ] && { echo "stub: pod unreachable" >&2; exit 1; }
[ -n "${STUB_HOLD:-}" ] && [ -e "$STUB_HOLD" ] && { echo up > "$STUB_HOLD.up"; read -r _ < "$STUB_HOLD"; rm -f "$STUB_HOLD"; }
while [ "$1" != "--" ]; do shift; done
shift
echo "$*" >> "$(dirname "$0")/calls"
n=$(grep -c 'rsync.*/token-efficiency/$' "$(dirname "$0")/calls")
case "${STUB_CUT:-}:$n:$*" in
  :*) exec "$@" ;;
  *:1:*/token-efficiency/) dd bs=1 count="$STUB_CUT" status=none | "$@" ;;
  *) exec "$@" ;;
esac
"""


def write(path, text, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mtime is not None:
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


class ReceiptTest(unittest.TestCase):
    """The receipt on its own: no files, no clock."""

    def test_an_input_that_was_copied_gets_its_new_time_and_one_that_was_not_keeps_the_old_one(self):
        merged = runpy.run_path(str(COMMAND))["receipt_items"](
            {"a": {"copied": "T1"}, "b": {"copied": "T1"}, DB: {"copied": "T1", "newest_request": "R1"}},
            [dict(name="a", outcome="ok", copied="T2", files=3), dict(name="b", outcome="failed", error="x"), dict(name=DB, outcome="ok", copied="T2", newest_request="R2"),
             dict(name="c", outcome="failed")])
        self.assertEqual(merged, {"a": {"copied": "T2"}, "b": {"copied": "T1"}, DB: {"copied": "T2", "newest_request": "R2"}})


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("rsync"), "Linux and rsync needed")
class PushTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):   # one prepared home; each test gets a copy
        cls.base = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.base)
        home = cls.base / "home"
        for here in INPUTS:
            write(home / here, '{"from":"%s"}\n' % here)
        (home / STATE / DB).parent.mkdir(exist_ok=True)
        db = sqlite3.connect(home / STATE / DB)
        db.execute("create table requests(msgid text, ts text, pad text)")
        db.executemany("insert into requests values(?, '2026-12-21T07:00:00.000Z', ?)", [("m%d" % i, os.urandom(200).hex()) for i in range(2000)])
        db.commit()
        db.close()
        for never in (STATE + "agent-ops/quota-report.jsonl", ".claude/projects/p/s.jsonl", ".t3/userdata/statev2.sqlite"):
            write(home / never, "never sent\n")
        for part in ("dot_local/bin/executable_steward-inputs-push", "dot_local/share/agent-host-copy/pod-rsh.sh"):   # a path with a space: rsync splits its remote shell on spaces
            (cls.base / "a b" / part).parent.mkdir(parents=True)
            shutil.copy(REPO / part, cls.base / "a b" / part)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home, self.pod, self.desk = self.tmp / "home", self.tmp / "pod", self.tmp / "pod" / DESK
        shutil.copytree(self.base / "home", self.home)
        self.pod.mkdir()
        write(self.tmp / "kubectl.sh", STUB)

    def start(self, *args, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "AGENT_", "STEWARD_"))}
        e.update({"HOME": str(self.home), "AGENT_HOST_KUBECTL": str(self.tmp / "kubectl.sh"), "AGENT_HOST_HOME": str(self.pod), **env})
        return subprocess.Popen([sys.executable, str(self.base / "a b/dot_local/bin/executable_steward-inputs-push"), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=e)

    def push(self, *args, want=0, **env):
        p = self.start(*args, **env)
        p.out, p.err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, want, p.out + p.err)
        return p

    def row(self):
        return json.loads((self.home / STATE / "agent-ops/steward-inputs-push.jsonl").read_text().splitlines()[-1])

    def item(self, name):
        return next(i for i in self.row()["items"] if i["name"] == name)

    def receipt(self):
        here, there = (self.home / STATE / "agent-ops" / RECEIPT).read_text(), (self.desk / RECEIPT).read_text()
        self.assertEqual(here, there)
        return json.loads(there)["items"]

    def test_every_input_lands_in_the_one_folder_and_nothing_else_on_the_pod_is_touched(self):
        for own in (STATE + DB, STATE + INTENT, SHARE + REVIEW + "/repo#1/findings.jsonl", DESK + "review-intent/log.jsonl"):
            write(self.pod / own, "the pod's own")
        before = tree(self.pod)
        self.push()
        got = tree(self.pod)
        self.assertEqual({p: got[p] for p in before}, before)
        self.assertEqual(set(got) - set(before), {DESK + p for p in (*INPUTS.values(), DB, RECEIPT)})
        for here, there in INPUTS.items():
            self.assertEqual(got[DESK + there][1], (self.home / here).read_bytes(), there)
        self.assertEqual(count(self.desk / DB), 2000)
        row = self.row()
        self.assertEqual((row["action"], row["outcome"], row["dry_run"], self.item(REVIEW)["files"]), ("steward-inputs-push", "ok", False, 2))
        receipt = self.receipt()
        self.assertEqual(set(receipt), {i["name"] for i in row["items"]})
        self.assertEqual(receipt[DB]["newest_request"], "2026-12-21T07:00:00.000Z")
        self.assertRegex(receipt[DB]["copied"], r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue((self.tmp / "calls").read_text().splitlines()[-1].endswith("/" + DESK))   # the receipt goes last

    def test_the_desktops_copy_wins_unchanged_files_are_not_sent_and_nothing_is_deleted(self):
        self.push()
        write(self.desk / "agent-ops/vouch.jsonl", "changed there", mtime=4_000_000_000)
        write(self.home / SHARE / REVIEW / "repo#1/findings.jsonl", "round 2\n")
        (self.home / STATE / "agent-ops/change-records/one.json").rename(self.home / STATE / "agent-ops/change-records/two.json")
        self.push()
        self.assertEqual((self.desk / "agent-ops/vouch.jsonl").read_bytes(), (self.home / STATE / "agent-ops/vouch.jsonl").read_bytes())
        self.assertEqual((self.desk / REVIEW / "repo#1/findings.jsonl").read_text(), "round 2\n")
        self.assertEqual({p.name for p in (self.desk / "agent-ops/change-records").iterdir()}, {"one.json", "two.json"})
        self.assertEqual({i["name"]: i["files"] for i in self.row()["items"] if i["files"]}, {"agent-ops/vouch.jsonl": 1, REVIEW: 1, "agent-ops/change-records": 1})

    def test_the_database_copy_is_whole_while_something_writes_to_it(self):
        writer = sqlite3.connect(self.home / STATE / DB)   # committed rows that sit beside the main file: copying that file alone would lose them
        self.addCleanup(writer.close)
        writer.execute("pragma journal_mode=wal")
        writer.executemany("insert into requests values(?, '2026-12-21T07:30:00.000Z', '')", [("w%d" % i,) for i in range(10)])
        writer.commit()
        self.push()
        self.assertEqual(count(self.desk / DB), 2010)
        self.assertEqual(self.receipt()[DB]["newest_request"], "2026-12-21T07:30:00.000Z")

    def test_a_cut_off_copy_leaves_the_old_database_whole_sends_the_rest_and_keeps_its_old_time(self):
        self.push()
        receipt = self.home / STATE / "agent-ops" / RECEIPT
        write(receipt, re.sub(r'"copied": "[^"]*"', '"copied": "2026-12-01T08:00:00Z"', receipt.read_text()))
        before = (self.desk / DB).read_bytes()
        db = sqlite3.connect(self.home / STATE / DB)
        db.execute("update requests set pad = hex(randomblob(200))")
        db.commit()
        db.close()
        (self.tmp / "calls").unlink()
        r = self.push(STUB_CUT="200000", want=1)
        self.assertEqual((self.desk / DB).read_bytes(), before)
        self.assertEqual({p.name for p in (self.desk / DB).parent.iterdir()}, {"usage.sqlite", "log.jsonl"})   # no half file left behind
        self.assertIn("ERROR: " + DB, r.err)
        self.assertEqual((self.row()["outcome"], self.item(DB)["outcome"], bool(self.item(DB)["error"]), self.item(REVIEW)["outcome"]), ("failed", "failed", True, "ok"))
        self.assertEqual(self.receipt()[DB]["copied"], "2026-12-01T08:00:00Z")
        self.assertGreater(self.receipt()[REVIEW]["copied"], "2026-12-22")

    def test_an_input_that_is_not_here_is_a_failure_the_others_survive(self):
        (self.home / STATE / "agent-ops/vouch.jsonl").unlink()   # one log of five: its folder is still there
        shutil.rmtree(self.home / STATE / "coordinator/intents")
        r = self.push(want=1)
        self.assertEqual([i["name"] for i in self.row()["items"] if i["outcome"] != "ok"], ["coordinator/intents", "agent-ops/vouch.jsonl"])
        self.assertIn("vouch.jsonl", r.err)
        self.assertFalse({"coordinator/intents", "agent-ops/vouch.jsonl"} & set(self.receipt()))
        self.assertTrue((self.desk / "agent-ops/workflows.jsonl").exists())

    def test_a_pod_that_cannot_be_reached_or_has_a_relative_home_is_loud_and_leaves_a_row(self):
        for env, code, outcome, why in ((dict(STUB_FAIL="1"), 69, "unreachable", "stub: pod unreachable"), (dict(AGENT_HOST_HOME="home/agent"), 64, "failed", "AGENT_HOST_HOME must be a full path, not 'home/agent'")):
            r = self.push(want=code, **env)
            self.assertIn(why, r.err)
            self.assertEqual((self.row()["outcome"], self.row()["error"], (self.tmp / "calls").exists()), (outcome, why, False))

    def test_a_dry_run_writes_nothing_on_the_pod_and_no_receipt_and_says_the_total(self):
        r = self.push("--dry-run")
        self.assertEqual(list(self.pod.iterdir()), [])
        self.assertFalse((self.home / STATE / "agent-ops" / RECEIPT).exists())
        self.assertRegex(r.out, r"agent-ops/change-records: would send 1 file")
        self.assertRegex(r.out, r"total: would send 12 files, [\d.]+ MB")
        self.assertIs(self.row()["dry_run"], True)

    def test_of_two_copies_at_the_same_time_the_second_steps_aside(self):
        hold = self.tmp / "hold"
        os.mkfifo(hold)
        os.mkfifo(str(hold) + ".up")
        first = self.start(STUB_HOLD=str(hold))
        (self.tmp / "hold.up").read_text()   # the first one has the lock and waits for the pod
        self.push(XDG_RUNTIME_DIR=str(self.tmp))   # as from the service; the first is as from a shell without that folder
        self.assertEqual((self.row()["outcome"], list(self.pod.iterdir())), ("busy", []))
        hold.write_text("go\n")
        self.assertEqual((first.communicate(timeout=30)[1], first.returncode), ("", 0))
        self.assertEqual(self.row()["outcome"], "ok")


class ServiceTest(unittest.TestCase):
    def test_the_push_is_the_last_step_and_its_failure_does_not_fail_the_unit(self):
        steps = re.findall(r"^ExecStart=(.*)$", (REPO / "dot_config/systemd/user/session-cost.service").read_text(), re.M)
        self.assertEqual([s[0] for s in steps], ["/", "/", "-"])
        self.assertEqual(steps[-1], "-%h/.local/bin/steward-inputs-push")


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

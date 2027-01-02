#!/usr/bin/env python3
"""blood/plane-order: end-to-end tests of the compiled program with a fake board, `pace-check` and T3.

    python3 tests/blood/test_plane_order.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from blood_toolchain import require_compiler

PKG_DIR = Path(__file__).resolve().parents[2] / "blood/plane-order"


class PlaneOrder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        blood = require_compiler()
        cls.build = tempfile.TemporaryDirectory(prefix="plane-order-build-")
        cls.addClassCleanup(cls.build.cleanup)
        cls.binary = Path(cls.build.name) / "plane-order"
        db = Path(cls.build.name) / "db"
        db.mkdir()
        done = subprocess.run([blood, "--db", str(db), "build", "--release", "-o", str(cls.binary)], cwd=PKG_DIR, capture_output=True, text=True, timeout=180)
        if done.returncode:
            raise RuntimeError(done.stdout + done.stderr)

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="plane-order-test-")
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.ranks = self.dir / "state/pace-check/ranks.json"
        self.newest = "2026-12-30T09:00:00Z"
        self.labels = ["Paused"]
        self.jobs = [
            dict(key="JOB-1", title="One", group="started", priority="low", labels=[], lead="mcp:a"),
            dict(key="JOB-2", title="Two", group="started", priority="medium", labels=[], lead="mcp:c"),
            dict(key="JOB-3", title="Three", group="started", priority="high", labels=[], lead="mcp:b"),
            {"key": "JOB-4", "group": "completed"},
        ]
        self.script("plane-item", 'echo "$*" >> "$D/calls"; case "$*" in *--newest*) cat "$D/newest";; *--put-back*) [ ! -e "$D/refused" ] || exit 1; echo \'["mcp:changer"]\';; activity*) [ ! -e "$D/activity_fail" ] || exit 1; cat > /dev/null;; progress*) [ ! -e "$D/progress_fail" ] || exit 1; cat "$D/facts" || { shift 4; for j; do echo "{\\"key\\":\\"${j%%=*}\\"}"; done | paste -sd, | sed "s/^/[/;s/$/]/"; };; *) cat "$D/board";; esac')
        self.script("pace-check", 'echo \'{"unranked":[{"thread":"mcp:loose"}]}\'')
        self.script("t3", 'echo "$3" >> "$D/sent"; cat >> "$D/sent"')

    def script(self, name, body):
        path = self.dir / name
        path.write_text(f'#!/bin/sh\nD="{self.dir}"\n{body}\n')
        path.chmod(0o755)

    def run_it(self, *args, board=None):
        (self.dir / "newest").write_text(self.newest + "\n")
        (self.dir / "board").write_text(json.dumps(dict(jobs=self.jobs, no_job=getattr(self, "missing", []), label_names=self.labels, unknown_chats=getattr(self, "unknown_chats", []))))
        env = dict(PATH=os.environ["PATH"], HOME=str(self.dir), XDG_STATE_HOME=str(self.dir / "state"), XDG_CONFIG_HOME=str(self.dir / "config"),
                   PLANE_ORDER_PLANE_ITEM=board or str(self.dir / "plane-item"), PACE_CHECK_BIN=str(self.dir / "pace-check"), T3_BIN=str(self.dir / "t3"))
        return subprocess.run([str(self.binary), *(args or ("run",))], env=env, capture_output=True, text=True, timeout=30)

    def history(self, priority, *events):
        self.jobs[0].update(updated_at=self.newest, history_failed=False, priority_history=dict(priority=priority, events=[dict(at=at, to=to, by=by) for at, to, by in events]))

    def order(self):
        return [e["thread"] for e in json.loads(self.ranks.read_text())["entries"]]

    def sent(self):
        path = self.dir / "sent"
        return path.read_text() if path.exists() else ""

    def test_assignments_refresh_even_on_a_quiet_board(self):
        self.jobs[2].update(labels=["May pass the pace"], workers=["x", "y"])
        self.script("pace-check", 'echo \'{"held_threads":["x"],"stopped_threads":["y"],"ranks":[{"thread":"old"}]}\'')
        self.assertEqual(self.run_it().returncode, 0)
        def ranks():
            return {e["thread"]:(e["rank"], e["top"]) for e in json.loads(self.ranks.read_text())["entries"]}
        self.assertEqual(ranks()["mcp:b"], (20, True))
        self.assertEqual([ranks()[key] for key in ("x","y")], [(20,False)] * 2)
        self.jobs[2].update(lead="x", workers=["y"])
        self.missing = ["mcp:b"]
        notice = self.dir / ".local/share/agent-harness/workflow_clients/notice_delivery.py"
        notice.parent.mkdir(parents=True)
        notice.write_text("import sys\nopen(%r,'a').write(sys.stdin.read())\n" % str(self.dir / "alerts"))
        for _ in range(2):
            self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(ranks()["mcp:b"], (50,False))
        self.assertEqual(ranks()["x"], (20,True))
        self.assertEqual(ranks()["y"], (20,False))
        self.assertIn("mcp:b [no job]", self.run_it("show").stdout)
        self.assertEqual((self.dir / "alerts").read_text().count("mcp:b"), 1)
        for missing, workers, count in [([], ["y"], 1), (["mcp:b"], ["y"], 1),
                                        ([], ["y", "mcp:b"], 1), (["mcp:b"], ["y"], 2)]:
            self.missing = missing
            self.jobs[2]["workers"] = workers
            self.assertEqual(self.run_it().returncode, 0)
            self.assertEqual((self.dir / "alerts").read_text().count("mcp:b"), count)
        calls = (self.dir / "calls").read_text()
        for chat in ("x","y","old"):
            self.assertIn("--chat " + chat, calls)
        before = self.ranks.read_bytes()
        self.script("pace-check", "exit 1")
        self.newest = "2026-12-30T10:06:00Z"
        self.assertEqual(self.run_it().returncode, 1)
        self.assertFalse((self.dir / "changes").exists())
        self.assertEqual(before, self.ranks.read_bytes())

    def test_the_steps_follow_the_order_and_stay_when_they_cannot_be_read(self):
        self.labels = ["Step 2: building", "Step 4: part live"]
        client = (self.dir / "plane-item").read_text()
        self.script("plane-item", client.split("\n", 2)[2].replace('case "$*" in', 'case "$*" in activity*) cat > "$D/written";;', 1))
        (self.dir / "facts").write_text(json.dumps([dict(key="JOB-1", requested=True), dict(key="JOB-2", merged=1, live=1), dict(key="JOB-3")]))
        self.jobs[0]["updated_at"] = "2026-12-30T08:00:00Z"
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(json.loads((self.dir / "written").read_text()), [dict(key="JOB-1", labels=["Step 2: building"]), dict(key="JOB-2", labels=["Step 4: part live"])])
        self.assertIn("JOB-1=2026-12-30T08:00:00Z", (self.dir / "calls").read_text())
        self.assertNotIn("JOB-4=", (self.dir / "calls").read_text())
        def last():
            return json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
        self.assertEqual([f["key"] for f in last()["progress"]], ["JOB-1", "JOB-2"], "the log says why")
        (self.dir / "facts").write_text(json.dumps([dict(key="JOB-1", requested=True), dict(key="JOB-3")]))
        partial = self.run_it()
        self.assertEqual(partial.returncode, 1)
        self.assertEqual(last()["failed"], ["progress JOB-2"], "a job that stays unreadable is no success")
        self.assertIn("JOB-2", last()["error"])
        self.assertIn("JOB-2", partial.stderr)
        (self.dir / "written").unlink()
        (self.dir / "facts").write_text("broken")
        self.jobs[0].update(labels=["Step 2: building"], priority="urgent")
        self.jobs[1].update(labels=["Step 4: part live"])
        self.newest = "2026-12-30T10:05:00Z"
        self.assertEqual(self.run_it().returncode, 1)
        self.assertEqual(self.order()[0], "mcp:a", "the order goes on")
        self.assertFalse((self.dir / "written").exists(), "the steps stay as they are")
        self.assertEqual((last()["outcome"], last()["failed"]), ("written", ["progress"]))

    def test_single_job_progress_failure_sends_routine_notice_not_urgent_alarm(self):
        self.run_it()
        notice = self.dir / ".local/share/agent-harness/workflow_clients/notice_delivery.py"
        notice.parent.mkdir(parents=True)
        notice.write_text("import sys\nopen(%r, 'a').write(' '.join(sys.argv[1:]) + '|' + sys.stdin.read() + '\\n')\n" % str(self.dir / "warned"))
        (self.dir / "facts").write_text(json.dumps([dict(key="JOB-1", requested=True), dict(key="JOB-3")]))
        res = self.run_it()
        self.assertEqual(res.returncode, 1)
        self.assertIn("JOB-2", res.stderr)
        self.assertFalse((self.dir / "warned").exists())
        state = self.dir / "state/plane-order/state.json"
        saved = json.loads(state.read_text())
        self.assertEqual(saved["failing_since_ms"], 0, "whole-board failure clock stays clear")
        self.assertIn("JOB-2", saved["progress_failing"])
        saved["progress_failing"]["JOB-2"] -= 1_800_000
        state.write_text(json.dumps(saved))
        for _ in range(2):
            self.assertEqual(self.run_it().returncode, 1)
        warned = (self.dir / "warned").read_text()
        self.assertEqual(warned.count("coordinator routine|"), 1)
        self.assertNotIn("coordinator now|", warned)
        self.assertNotIn("URGENT:", warned)
        self.assertIn("JOB-2", warned)
        # While JOB-2 stays unreadable, a second job (JOB-3) that fails gets its own 30-minute routine notice.
        (self.dir / "warned").unlink()
        (self.dir / "facts").write_text(json.dumps([dict(key="JOB-1", requested=True)]))
        self.assertEqual(self.run_it().returncode, 1)
        self.assertFalse((self.dir / "warned").exists(), "JOB-3 starts its own 30-minute clock")
        saved = json.loads(state.read_text())
        saved["progress_failing"]["JOB-3"] -= 1_800_000
        state.write_text(json.dumps(saved))
        self.assertEqual(self.run_it().returncode, 1)
        warned2 = (self.dir / "warned").read_text()
        self.assertEqual(warned2.count("coordinator routine|"), 1)
        self.assertIn("JOB-3", warned2)
        self.assertNotIn("JOB-2", warned2)
        # If JOB-2 recovers while an activity label write fails, JOB-2's warning state is still cleared so a later outage alerts again.
        self.labels = ["Step 2: building"]
        client = (self.dir / "plane-item").read_text()
        self.script("plane-item", client.split("\n", 2)[2].replace('case "$*" in', 'case "$*" in activity*) exit 1;;', 1))
        (self.dir / "facts").write_text(json.dumps([dict(key="JOB-1", requested=True), dict(key="JOB-2", requested=True), dict(key="JOB-3", requested=True)]))
        self.assertEqual(self.run_it().returncode, 1)
        saved = json.loads(state.read_text())
        self.assertEqual(saved["progress_failing"], {})
        self.assertEqual(saved["progress_told"], [])
        self.script("plane-item", client.split("\n", 2)[2])
        self.labels = ["Paused"]
        # A later whole-board failure still gets its own 30-minute urgent alarm.
        (self.dir / "warned").unlink()
        (self.dir / "facts").write_text("broken")
        self.assertEqual(self.run_it().returncode, 1)
        self.assertFalse((self.dir / "warned").exists(), "whole-board clock starts fresh")
        saved = json.loads(state.read_text())
        saved["failing_since_ms"] -= 1_800_000
        state.write_text(json.dumps(saved))
        self.assertEqual(self.run_it().returncode, 1)
        urgent = (self.dir / "warned").read_text()
        self.assertIn("coordinator now|", urgent)
        self.assertIn("URGENT:", urgent)

    def test_unknown_chat_is_dropped_from_saved_order_and_show(self):
        self.ranks.parent.mkdir(parents=True)
        self.ranks.write_text(json.dumps({"entries": [dict(thread="the", rank=50, top=False, since="t0"), dict(thread="mcp:b", rank=20, top=False, since="t0")]}))
        self.unknown_chats = ["the"]
        self.assertEqual(self.run_it().returncode, 0)
        self.assertNotIn("the", self.order())
        self.assertNotIn(" the", self.run_it("show").stdout)

    def test_a_large_label_change_is_written_in_parts_after_the_order(self):
        self.jobs = [dict(key=f"JOB-{n}", group="started", priority="low", labels=[], lead=f"mcp:{n}", working=n == 150) for n in range(1, 151)]
        client = (self.dir / "plane-item").read_text()
        self.script("plane-item", client.split("\n", 2)[2].replace('case "$*" in', 'case "$*" in activity*) cp "$D/state/pace-check/ranks.json" "$D/then"; cat > "$D/written";;', 1))
        self.script("pace-check", "echo '%s'" % json.dumps(dict(paused=[dict(thread=f"mcp:{n}", reasons=["by hand"]) for n in range(1, 150)])))
        written = []
        self.jobs[149]["priority"] = "high"
        def log():
            return json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
        for left in (130, 110, 90, 70, 50, 30, 10, 0):
            self.assertEqual(self.run_it().returncode, 0)
            part = json.loads((self.dir / "written").read_text())
            self.assertEqual(json.loads((self.dir / "then").read_text())["entries"][0]["thread"], "mcp:150", "the order is there before the labels")
            self.assertEqual((len(log()["labels"]), log()["labels_left"]), (len(part), left))
            for change in part:
                self.jobs[int(change["key"][4:]) - 1]["labels"] = change["labels"]
            written += part
        self.assertEqual(written[0], dict(key="JOB-150", labels=["Working now"]))
        self.assertEqual(sorted(c["labels"][0] for c in written), ["Paused"] * 149 + ["Working now"])
        (self.dir / "written").unlink()
        self.assertEqual(self.run_it().returncode, 0)
        self.assertFalse((self.dir / "written").exists(), "without the other labels a pause stays plain, and is not sent again")
        self.assertEqual(log()["paused"][0], dict(thread="mcp:1", reasons=["by hand"]), "the log has the reason")
        self.labels = ["Paused", "Paused by hand"]
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(json.loads((self.dir / "written").read_text())[0], dict(key="JOB-1", labels=["Paused by hand"]))
        self.labels = ["Paused"]
        (self.dir / "written").unlink()
        self.assertEqual(self.run_it().returncode, 0)
        self.assertFalse((self.dir / "written").exists(), "nothing changed, so nothing is written")
        self.jobs[149].update(working=False)
        self.jobs[0]["history_failed"] = True
        self.newest = "2026-12-30T10:05:00Z"
        self.assertEqual(self.run_it().returncode, 1)
        self.assertFalse((self.dir / "written").exists(), "one ticket that cannot be read keeps back the labels of all")
        self.jobs[0]["history_failed"] = False
        self.jobs[149]["priority"] = "urgent"
        self.newest = "2026-12-30T10:06:00Z"
        self.script("plane-item", client.split("\n", 2)[2].replace('case "$*" in', 'case "$*" in activity*) exit 1;;', 1))
        self.assertEqual(self.run_it().returncode, 1)
        self.assertEqual(self.order()[0], "mcp:150", "a label that cannot be written does not hold up the order")
        self.assertEqual(log()["failed"], ["activity labels"])
        since = json.loads((self.dir / "state/plane-order/state.json").read_text())["failing_since_ms"]
        self.run_it()
        self.assertEqual(json.loads((self.dir / "state/plane-order/state.json").read_text())["failing_since_ms"], since, "a lasting fault reaches the 30 minute warning")

    def test_a_raised_job_goes_first_without_a_multi_job_notice(self):
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.order(), ["mcp:b", "mcp:c", "mcp:a", "mcp:loose"])
        self.assertEqual(self.sent(), "")
        self.jobs[0]["priority"], self.newest = "urgent", "2026-12-30T10:06:00Z"
        self.history("urgent", ("2026-12-30T10:00:00Z", "urgent", "owner"))
        self.run_it()
        self.assertEqual(self.order(), ["mcp:a", "mcp:b", "mcp:c", "mcp:loose"])
        self.assertEqual(self.sent(), "")
        told = self.sent()
        self.newest = "2026-12-30T10:08:00Z"
        self.run_it()
        self.assertEqual(self.sent(), told)

    def test_a_priority_the_owner_set_is_put_back_after_an_agent_changed_it(self):
        self.jobs[2]["priority"], self.jobs[0]["priority"] = "medium", "urgent"
        self.run_it()
        self.jobs[0]["priority"], self.newest = "low", "2026-12-30T10:06:00Z"
        self.history("low", ("2026-12-30T10:00:00Z", "urgent", "owner"), ("2026-12-30T10:05:00Z", "low", "agents"))
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.order()[0], "mcp:a")
        self.assertIn("priority JOB-1 --put-back urgent", (self.dir / "calls").read_text())
        action = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])["action_id"]
        self.assertIn("--put-back urgent --from low --reader-run " + action, (self.dir / "calls").read_text())
        self.assertTrue(self.sent().startswith("mcp:changer\n"), self.sent())
        self.assertIn("it is urgent again", self.sent())
        self.assertEqual(json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])["put_back"], ["JOB-1 low>urgent"])
        # The board shows the owner's priority again, so nothing more happens and nobody is told twice.
        self.jobs[0]["priority"], told = "urgent", self.sent()
        self.history("urgent", ("2026-12-30T10:00:00Z", "urgent", "owner"), ("2026-12-30T10:05:00Z", "low", "agents"), ("2026-12-30T10:06:30Z", "urgent", "agents"))
        self.run_it()
        self.assertEqual(self.sent(), told)

    def test_only_pending_correction_notices_survive_an_upgrade_and_retry(self):
        self.run_it()
        path = self.dir / "state/plane-order/state.json"
        state = json.loads(path.read_text())
        state["unsent"] = [dict(thread="mcp:a", key="JOB-1", was="low", text="old order"),
                           dict(thread="mcp:changer", text="correction")]
        path.write_text(json.dumps(state))
        self.script("t3", "exit 1")
        self.assertEqual(self.run_it().returncode, 0)
        self.script("t3", 'echo "$3" >> "$D/sent"; cat >> "$D/sent"')
        self.run_it()
        self.run_it()
        self.assertEqual(self.sent(), "mcp:changer\ncorrection")

    def test_one_unreadable_history_holds_the_whole_snapshot_until_recovery(self):
        self.assertEqual(self.run_it().returncode, 0)
        before = self.ranks.read_bytes()
        self.jobs[2].update(priority="low", history_failed=True)
        self.jobs[0].update(priority="urgent", working=True)
        self.newest = "2026-12-30T10:06:00Z"
        self.history("urgent", ("2026-12-30T10:03:00Z", "urgent", "owner"))
        failed = self.run_it()
        self.assertEqual(self.ranks.read_bytes(), before)
        self.assertFalse(self.sent())
        self.assertEqual(failed.returncode, 1)
        self.assertIn("JOB-3", failed.stderr)
        self.jobs[2]["history_failed"] = False
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.order()[0], "mcp:a")

    def test_a_change_whose_history_cannot_be_read_waits(self):
        self.jobs[0]["priority"] = "urgent"
        self.run_it()
        self.jobs[0].update(priority="low", history_failed=True)
        self.newest = "2026-12-30T10:06:00Z"
        self.run_it()
        self.assertEqual(self.order()[0], "mcp:a")
        self.history("low", ("2026-12-30T10:00:00Z", "urgent", "owner"), ("2026-12-30T10:05:00Z", "low", "agents"))
        self.run_it()
        self.assertIn("--put-back urgent --from low", (self.dir / "calls").read_text())

    def came_and_went(self):
        """The owner set urgent, an agent set low again, and the board shows low as before."""
        self.newest = "2026-12-30T10:06:00Z"
        self.history("low", ("2026-12-30T10:05:10Z", "urgent", "owner"), ("2026-12-30T10:05:40Z", "low", "agents"))

    def test_a_refused_put_back_keeps_the_owners_order_and_runs_the_warning_clock(self):
        notice = self.dir / ".local/share/agent-harness/workflow_clients/notice_delivery.py"
        notice.parent.mkdir(parents=True)
        notice.write_text("import sys\nopen(%r, 'a').write(' '.join(sys.argv[1:]) + '|' + sys.stdin.read() + '\\n')\n" % str(self.dir / "warned"))
        self.labels = ["Step 2: building"]
        self.jobs[2]["priority"], self.jobs[0]["priority"] = "medium", "urgent"
        self.run_it()
        self.jobs[0]["priority"], self.newest = "low", "2026-12-30T10:06:00Z"
        self.history("low", ("2026-12-30T10:00:00Z", "urgent", "owner"), ("2026-12-30T10:05:00Z", "low", "agents"))
        (self.dir / "refused").touch()
        st_path = self.dir / "state/plane-order/state.json"
        st = json.loads(st_path.read_text())
        st["failing_since_ms"], st["told_stale"] = 1_000, True
        st_path.write_text(json.dumps(st))
        for _ in range(2):
            run = self.run_it()
            self.assertEqual((run.returncode, self.order()[0]), (1, "mcp:a"))
            self.assertIn("JOB-1", run.stderr)
            last = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
            self.assertEqual(last["failed"], ["put back JOB-1"])
            self.assertIn("JOB-1", last["error"])
            self.assertIn("JOB-1", json.loads(st_path.read_text())["put_back_failing"])
        (self.dir / "facts").write_text(json.dumps([dict(key="JOB-1", requested=True), dict(key="JOB-3", requested=True)]))
        (self.dir / "activity_fail").touch()
        self.jobs[1].update(priority="low", updated_at=self.newest, history_failed=False,
                            priority_history=dict(priority="low", events=[dict(at="2026-12-30T10:00:00Z", to="high", by="owner"), dict(at="2026-12-30T10:05:00Z", to="low", by="agents")]))
        now_ms = int(time.time() * 1000)
        past = now_ms - 31 * 60 * 1000
        st = json.loads(st_path.read_text())
        st["put_back_failing"] = {"JOB-1": past, "JOB-2": now_ms - 5 * 60 * 1000}
        st["put_back_told"] = []
        st["progress_failing"] = {"JOB-2": past}
        st["progress_told"] = []
        st_path.write_text(json.dumps(st))
        run = self.run_it()
        self.assertEqual(run.returncode, 1)
        warned = (self.dir / "warned").read_text()
        self.assertIn("coordinator now|URGENT: Plane still shows a priority that the owner did not choose for 30 minutes (JOB-1)", warned)
        self.assertNotIn("30 minutes (JOB-1, JOB-2)", warned)
        self.assertIn("coordinator routine|Plane progress could not be read for 30 minutes", warned)
        self.assertIn("JOB-2", warned)
        (self.dir / "activity_fail").unlink()
        (self.dir / "progress_fail").touch()
        st = json.loads(st_path.read_text())
        st["put_back_failing"]["JOB-2"] = past
        st["failing_since_ms"], st["told_stale"] = past, False
        st_path.write_text(json.dumps(st))
        self.assertEqual(self.run_it().returncode, 1)
        warned = (self.dir / "warned").read_text()
        self.assertIn("coordinator now|URGENT: Plane still shows a priority that the owner did not choose for 30 minutes (JOB-2)", warned)
        self.assertIn("the progress of the jobs could not be read", warned)
        (self.dir / "progress_fail").unlink()
        (self.dir / "refused").unlink()
        (self.dir / "facts").unlink()
        self.jobs[1].pop("priority_history", None)
        self.assertEqual((self.run_it().returncode, json.loads(st_path.read_text())["put_back_failing"]), (0, {}))

    def assert_put_back(self):
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.order()[0], "mcp:a")
        calls = (self.dir / "calls").read_text()
        self.assertIn("--put-back urgent --from low", calls)
        self.assertIn("--priorities-since 2026-12-30T08:58:00Z", calls, "from the last good check, two minutes earlier")

    def test_a_change_of_the_owner_undone_within_the_minute_is_put_back(self):
        self.run_it()
        self.came_and_went()
        self.assert_put_back()

    def test_a_change_of_the_owner_undone_while_the_program_was_off_is_put_back(self):
        self.run_it()
        self.run_it("off")
        self.came_and_went()
        self.run_it()
        self.run_it("on")
        self.assert_put_back()

    def test_a_change_of_the_owner_undone_while_plane_was_away_is_put_back(self):
        self.run_it()
        self.came_and_went()
        self.assertEqual(self.run_it(board="/bin/false").returncode, 1)
        self.assert_put_back()

    def test_a_change_undone_before_the_first_read_is_put_back(self):
        self.came_and_went()
        self.assertEqual(self.run_it().returncode, 0)
        calls = (self.dir / "calls").read_text()
        self.assertIn("--priorities-since 2026-12-30T17:48:00Z", calls)
        self.assertIn("--put-back urgent --from low", calls)

    def test_a_note_about_a_put_back_survives_an_order_that_cannot_be_written(self):
        self.run_it()
        self.came_and_went()
        order, saved = self.ranks, self.ranks.read_text()
        order.unlink()
        order.mkdir()
        self.assertEqual(self.run_it().returncode, 1)
        self.assertEqual(self.sent(), "")
        order.rmdir()
        order.write_text(saved)
        self.jobs[0]["priority"] = "urgent"
        self.history("urgent", ("2026-12-30T10:05:10Z", "urgent", "owner"), ("2026-12-30T10:05:40Z", "low", "agents"), ("2026-12-30T10:06:30Z", "urgent", "agents"))
        self.run_it()
        self.assertIn("mcp:changer\n", self.sent())

    def test_the_whole_board_is_read_only_after_a_change(self):
        for _ in range(3):
            self.run_it()
        calls = (self.dir / "calls").read_text().splitlines()
        self.assertEqual(len([c for c in calls if "--newest" in c]), 3)
        self.assertEqual(len([c for c in calls if "--priorities-since" in c]), 1)

    def test_without_plane_the_last_order_holds(self):
        self.run_it()
        before = self.ranks.read_text()
        for bad in ("/bin/false", str(self.dir / "missing")):
            self.assertEqual(self.run_it(board=bad).returncode, 1)
        self.assertGreater(json.loads((self.dir / "state/plane-order/state.json").read_text())["failing_since_ms"], 0)
        self.jobs, self.newest = [], "2026-12-30T10:06:00Z"
        self.assertEqual(self.run_it().returncode, 1)
        self.assertEqual(self.ranks.read_text(), before)

    def test_the_coordinator_is_told_once_when_plane_was_away_for_half_an_hour(self):
        self.run_it()
        order = self.ranks.read_text()
        notice = self.dir / ".local/share/agent-harness/workflow_clients/notice_delivery.py"
        notice.parent.mkdir(parents=True)
        notice.write_text("import sys\nopen(%r, 'a').write(' '.join(sys.argv[1:]) + sys.stdin.read())\n" % str(self.dir / "warned"))
        self.half_an_hour(board="/bin/false")
        self.assertEqual(self.ranks.read_text(), order)
        # The same when only a history stays unreadable: Plane answers, but nobody can tell whose a change is.
        self.run_it()
        (self.dir / "warned").unlink()
        self.jobs[0].update(priority="urgent", history_failed=True)
        self.newest = "2026-12-30T10:06:00Z"
        self.half_an_hour()
        self.assertIn("JOB-1", (self.dir / "warned").read_text())
        self.assertEqual(self.ranks.read_text(), order)
        self.jobs[0].update(history_failed=False, working=True)
        self.newest = "2026-12-30T11:00:00Z"
        self.run_it()
        (self.dir / "warned").unlink()
        self.script("pace-check", "echo invalid")
        self.half_an_hour()
        self.assertIn("pace list", (self.dir / "warned").read_text())

    def half_an_hour(self, **board):
        self.run_it(**board)
        self.assertFalse((self.dir / "warned").exists())
        state = self.dir / "state/plane-order/state.json"
        saved = json.loads(state.read_text())
        saved["failing_since_ms"] -= 1_800_000
        state.write_text(json.dumps(saved))
        for _ in range(2):
            self.run_it(**board)
        self.assertEqual((self.dir / "warned").read_text().count("coordinator now"), 1)

    def test_a_rank_given_by_hand_is_replaced_and_a_start_under_way_is_kept(self):
        self.ranks.parent.mkdir(parents=True)
        self.ranks.write_text(json.dumps({"entries": [dict(thread="mcp:b", rank=1, top=True, since="t"), dict(thread="item:JOB-9", rank=10, top=False, since="t")]}))
        self.run_it()
        self.assertEqual(self.order(), ["item:JOB-9", "mcp:b", "mcp:c", "mcp:a", "mcp:loose"])
        self.assertFalse(any(e["top"] for e in json.loads(self.ranks.read_text())["entries"]))

    def test_launch_finishing_during_read_keeps_its_place_until_the_next_snapshot(self):
        self.ranks.parent.mkdir(parents=True)
        self.ranks.write_text(json.dumps(dict(entries=[dict(thread="item:JOB-9", rank=10, top=True, since="before")])))
        launched = dict(thread="new", rank=10, top=True, since="during")
        (self.dir / "launched").write_text(json.dumps(dict(entries=[launched])))
        self.script("overlap", 'case "$*" in *--assignments*) mv "$D/launched" "$D/state/pace-check/ranks.json";; esac; exec "$D/plane-item" "$@"')
        result = self.run_it(board=str(self.dir / "overlap"))
        self.assertEqual(json.loads(self.ranks.read_text())["entries"], [launched])
        self.assertEqual(result.returncode, 1)
        self.assertIn("order changed", result.stderr)
        self.jobs.append(dict(key="JOB-9", lead="new", priority="high", group="started"))
        self.assertEqual(self.run_it().returncode, 0)
        current = next(e for e in json.loads(self.ranks.read_text())["entries"] if e["thread"] == "new")
        self.assertEqual((current["rank"], current["top"]), (20, False))

    def test_log_shows_the_order_and_the_pass_after_handover(self):
        log = self.dir / "state/plane-order/log.jsonl"
        for lead, helper in [("mcp:b", "helper"), ("helper", "mcp:b")]:
            self.jobs[2].update(lead=lead, workers=[helper], labels=["May pass the pace"])
            self.assertEqual(self.run_it().returncode, 0)
            row = json.loads(log.read_text().splitlines()[-1])
            self.assertEqual([e["thread"] for e in row["order"] if e["top"]], [lead])
            shown = self.run_it("show")
            self.assertEqual(shown.returncode, 0)
            view = json.loads(log.read_text().splitlines()[-1])
            self.assertEqual(view["action"], "show")
            self.assertEqual(view["order"], row["order"])
            self.assertIn(f"20 {lead} [may pass the pace]", shown.stdout)
            self.assertEqual([line.split()[1] for line in shown.stdout.splitlines()[1:]], [e["thread"] for e in view["order"]])

    def check_next_turns(self, chats, allowed):
        from test_pace_check import PaceCheckCli
        if not hasattr(self, "pace_fixture"):
            PaceCheckCli.setUpClass()
            self.addCleanup(PaceCheckCli.tearDownClass)
            self.pace_fixture = PaceCheckCli
        pace = self.pace_fixture()
        try:
            pace.setUp()
            pace.state_dir.mkdir(exist_ok=True)
            (pace.state_dir / "ranks.json").write_bytes(self.ranks.read_bytes())
            pace._write_history([
                dict(at="2026-12-28T02:00:00Z", account="acc-codex", usedPercent=40, resetsAt="2026-12-30T06:00:00Z"),
                dict(at="2026-12-28T06:00:00Z", account="acc-codex", usedPercent=52, resetsAt="2026-12-30T06:00:00Z"),
            ])
            for thread in chats:
                pace._add_thread(thread, "codex", "gpt-6.3-astra", thread)
                pace._add_run("run-" + thread, thread, "codex", "gpt-6.3-astra", "2026-12-28T02:00:00Z", "2026-12-28T06:00:00Z")
            for thread in [*allowed, *(t for t in chats if t not in allowed)]:
                result = pace.run_cli("hook", "codex", stdin='{"prompt":"work"}', extra_env={"T3CODE_THREAD_ID": thread})
                self.assertEqual(result.returncode, 0, result.stderr)
                if thread in allowed:
                    self.assertEqual(result.stdout.strip(), "", thread)
                else:
                    self.assertEqual(json.loads(result.stdout)["decision"], "block", thread)
        finally:
            pace.doCleanups()

    def test_next_turn_after_priority_changes_and_lead_reassignment(self):
        for minute, priority, allowed in (("01", "low", "mcp:b"), ("02", "urgent", "mcp:a"), ("03", "low", "mcp:b")):
            self.newest = f"2026-12-30T10:{minute}:00Z"
            self.jobs[0]["priority"] = priority
            self.history(priority, (self.newest, priority, "owner"))
            result = self.run_it()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.check_next_turns(["mcp:a", "mcp:b"], [allowed])
        job = self.jobs[2]
        job.update(labels=["May pass the pace"])
        chats = ["mcp:b", "helper", "other"]
        for lead in chats[:2]:
            job.update(lead=lead, workers=[t for t in chats if t != lead])
            result = self.run_it()
            self.assertEqual(result.returncode, 0, result.stderr)
            entries = json.loads(self.ranks.read_text())["entries"]
            self.assertCountEqual([e["thread"] for e in entries if e["rank"] == 20], chats)
            self.assertEqual([e["thread"] for e in entries if e["top"]], [lead])
            self.check_next_turns(chats, [lead])
            self.check_next_turns(chats + ["mcp:a"], chats)

    def test_switching_off_during_the_read_preserves_manual_order(self):
        self.assertEqual(self.run_it().returncode, 0)
        before = self.ranks.read_bytes()
        self.script("plane-item", 'case "$*" in *--newest*) cat "$D/newest";; *) mkdir -p "$D/config/agent-harness"; touch "$D/config/agent-harness/plane-order.off"; cat "$D/board";; esac')
        self.jobs[2]["lead"] = "replacement"
        self.assertEqual(self.run_it().returncode, 1)
        self.assertEqual(self.ranks.read_bytes(), before)

    def test_switched_off_it_changes_nothing(self):
        self.run_it()
        before = self.ranks.read_text()
        self.assertEqual(self.run_it("off").returncode, 0)
        log = self.dir / "state/plane-order/log.jsonl"
        stopped = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual((stopped["action"], stopped["outcome"]), ("off", "disabled"))
        self.assertEqual(self.run_it("off", board="/bin/false").returncode, 0)
        self.jobs[0]["priority"], self.newest = "urgent", "2026-12-30T10:06:00Z"
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.ranks.read_text(), before)
        self.assertEqual(self.run_it("on").returncode, 0)
        self.assertEqual(json.loads(log.read_text().splitlines()[-1])["outcome"], "enabled")
        self.history("urgent", ("2026-12-30T10:00:00Z", "urgent", "owner"))
        self.run_it()
        self.assertEqual(self.order()[0], "mcp:a")


if __name__ == "__main__":
    unittest.main()

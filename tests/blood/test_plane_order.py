#!/usr/bin/env python3
"""blood/plane-order: end-to-end tests of the compiled program with a fake board, `pace-check` and T3.

    python3 tests/blood/test_plane_order.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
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
        self.jobs = [
            dict(key="JOB-1", title="One", group="started", priority="low", labels=[], lead="mcp:a"),
            dict(key="JOB-2", title="Two", group="started", priority="medium", labels=[], lead="mcp:a, for part B"[:6]),
            dict(key="JOB-3", title="Three", group="started", priority="high", labels=[], lead="mcp:b"),
            {"key": "JOB-4", "group": "completed"},
        ]
        self.script("plane-item", 'echo "$*" >> "$D/calls"; case "$*" in *--newest*) cat "$D/newest";; *--put-back*) echo \'["mcp:changer"]\';; *) cat "$D/board";; esac')
        self.script("pace-check", 'echo \'{"unranked":[{"thread":"mcp:loose"}]}\'')
        self.script("t3", 'echo "$3" >> "$D/sent"; cat >> "$D/sent"')

    def script(self, name, body):
        path = self.dir / name
        path.write_text(f'#!/bin/sh\nD="{self.dir}"\n{body}\n')
        path.chmod(0o755)

    def run_it(self, *args, board=None):
        (self.dir / "newest").write_text(self.newest + "\n")
        (self.dir / "board").write_text(json.dumps(self.jobs))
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

    def test_scheduled_history_failure_keeps_ranks_and_retries_the_changed_board(self):
        import runpy
        import threading
        from http.server import ThreadingHTTPServer
        board = runpy.run_path(str(PKG_DIR.parents[1] / "tests/plane-page/test_plane_item.py"))
        server = ThreadingHTTPServer(("127.0.0.1", 0), board["FakePlane"])
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.shutdown)
        store = self.dir / ".t3"
        add = board["t3_store"].add
        add(store, "orchestration_v2_projection_runs", run_id="r", thread_id="t", status="completed", completed_at="1", payload_json="{}")
        add(store, "orchestration_v2_projection_run_attempts", run_id="r", attempt_id="a")
        add(store, "orchestration_v2_projection_provider_turns", run_attempt_id="a", provider_turn_id="turn", completed_at=None)
        add(store, "workflow_runs", workflow="review", status="completed", ended_at="1", input_json="{}")
        jobs = board["items"](201, "s-prog")
        server.state = dict(identifier="AGENT", items=jobs, comments={}, requests=[], patches=[], page_size=100)
        for job in jobs:
            job.update(priority="low", updated_at="2026-12-30T18:00:00Z")
        jobs[0]["description_html"] = "Given to: mcp:reader"
        self.script("adapter", f'export PLANE_BASE_URL=http://127.0.0.1:{server.server_port} PLANE_API_KEY={board["KEY"]} PLANE_ITEM_LOG="$D/log.jsonl"\nexec "{board["SCRIPT"]}" "$@"')
        def tick(code, outcome):
            result = self.run_it(board=str(self.dir / "adapter"))
            self.assertEqual(result.returncode, code, result.stderr)
            row = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
            self.assertEqual(row["outcome"], outcome)
            self.assertEqual(row["activity_scan"], "attempted" if code else "completed")
            return row
        def rank():
            return next(e["rank"] for e in json.loads(self.ranks.read_text())["entries"] if e["thread"] == "mcp:reader")
        tick(0, "written")
        self.assertEqual(rank(), 40)
        previous = self.ranks.read_bytes()
        for job in jobs:
            job["updated_at"] = "2026-12-30T18:05:00Z"
        server.state["histories"] = {"item-2": board["overridden_priority"](3)}
        server.state["fail_history"] = "item-150"
        failed = tick(1, "kept")
        self.assertIn("AGENT-150", failed["error"])
        self.assertIn("history AGENT-150", failed["failed"])
        self.assertEqual(self.ranks.read_bytes(), previous)
        self.assertEqual(server.state["patches"], [])
        del server.state["fail_history"]
        server.state["histories"]["item-3"] = board["overridden_priority"](5)
        jobs[2]["updated_at"] = "2026-12-30T18:06:00Z"
        jobs[0].update(priority="high", updated_at="2026-12-30T18:06:00Z")
        server.state["requests"].clear()
        self.assertFalse(tick(0, "written")["failed"])
        self.assertEqual(rank(), 20)
        self.assertCountEqual(server.state["patches"], [(key, {"priority": "urgent"}) for key in ("item-2", "item-3")])
        self.assertCountEqual([path.split("/")[-3] for _, path in server.state["requests"]
                               if path.endswith("/activities/")], ["item-1", "item-3", "item-150", "item-2", "item-3"])

    def test_helper_shares_priority_while_linked_but_only_the_lead_has_the_pass(self):
        self.jobs[2]["labels"] = ["May pass the pace"]
        for workers, expected in (([], None), (["helper"], (20, False)), ([], (50, False))):
            self.jobs[2]["workers"] = workers
            result = self.run_it()
            self.assertEqual(result.returncode, 0, result.stderr)
            ranks = {e["thread"]: (e["rank"], e.get("top", False)) for e in json.loads(self.ranks.read_text())["entries"]}
            self.assertEqual(ranks.get("helper"), expected)
            self.assertEqual(ranks["mcp:b"], (20, True))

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
            for thread in [allowed, *(t for t in chats if t != allowed)]:
                result = pace.run_cli("hook", "codex", stdin='{"prompt":"work"}', extra_env={"T3CODE_THREAD_ID": thread})
                self.assertEqual(result.returncode, 0, result.stderr)
                if thread == allowed:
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
            self.check_next_turns(["mcp:a", "mcp:b"], allowed)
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
            self.check_next_turns(chats, lead)

    def test_a_queued_job_reports_the_separate_wait_and_suspended_pass(self):
        job = self.jobs[2]
        job.update(labels=["May pass the pace"], handoff="Waits for: decision, until card pending")
        pace = {"held": [{"thread": "mcp:b"}]}
        self.script("pace-check", f"echo '{json.dumps(pace)}'")
        self.assertEqual(self.run_it().returncode, 0)
        row = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
        change = next(c for c in row["activity"] if c["key"] == job["key"])
        self.assertTrue(change["blocked"])
        self.assertTrue(change["inactive_pass"])

    def test_a_held_helper_stays_with_its_job_until_release(self):
        job = self.jobs[2]
        job.update(workers=["helper"], working=True)
        self.assertEqual(self.run_it().returncode, 0)
        job.update(workers=[], working=False)
        for pace, rank, reason in (({"held_threads": ["mcp:helper"]}, 20, "manual"),
                                   ({"held": [{"thread": "helper"}]}, 20, "room"),
                                   ({}, 50, None)):
            self.script("pace-check", f"echo '{json.dumps(pace)}'")
            self.assertEqual(self.run_it().returncode, 0)
            entries = json.loads(self.ranks.read_text())["entries"]
            self.assertEqual(next(e["rank"] for e in entries if e["thread"] == "helper"), rank)
            row = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
            self.assertEqual([e["reason"] for e in row["activity"] if e["key"] == job["key"]],
                             [reason] if reason else [])

    def test_answer_restores_last_checked_priority_without_a_board_edit(self):
        job = self.jobs[2]
        job.update(handoff="Waits for: decision, until card pending")
        for handoff, expected in ((job["handoff"], 50), ("", 20)):
            job["handoff"] = handoff
            self.assertEqual(self.run_it().returncode, 0)
            self.assertEqual(next(e["rank"] for e in json.loads(self.ranks.read_text())["entries"]
                                  if e["thread"] == "mcp:b"), expected)
        job.update(priority="urgent", workers=["helper"])
        self.assertEqual(self.run_it().returncode, 0)
        ranks = {e["thread"]: e["rank"] for e in json.loads(self.ranks.read_text())["entries"]}
        self.assertEqual((ranks["mcp:b"], ranks["helper"]), (20, 20))

    def test_work_starts_and_stops_go_before_the_waiting_backlog(self):
        self.jobs[0].update(handoff="Waits for: decision")
        self.jobs[1].update(handoff="Waits for: delivery", labels=["Working now"])
        self.jobs[2].update(working=True)
        self.assertEqual(self.run_it().returncode, 0)
        row = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
        self.assertEqual([(c["key"], c["label"]) for c in row["activity"]],
                         [("JOB-2", "Waiting"), ("JOB-3", "Working now"), ("JOB-1", "Waiting")])

    def test_unchanged_tick_still_scans_activity(self):
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.run_it().returncode, 0)
        row = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
        self.assertEqual(row["activity"], [])
        self.assertEqual(row["activity_scan"], "completed")
        self.assertIn("--newest --reader-run " + row["action_id"], (self.dir / "calls").read_text())

    def test_timer_rejects_unverified_new_jobs(self):
        self.assertEqual(self.run_it().returncode, 0)
        before = self.ranks.read_bytes()
        self.assertEqual(self.run_it().returncode, 0)
        self.jobs.append(dict(key="JOB-5", group="started", lead="mcp:new", priority="urgent", history_failed=True))
        self.newest = "2026-12-30T10:06:00Z"
        self.assertEqual(self.run_it().returncode, 1)
        self.assertEqual(self.ranks.read_bytes(), before)
        calls = (self.dir / "calls").read_text()
        self.assertNotIn("activity AGENT", calls)
        self.assertEqual(calls.count("--activity"), 3)
        self.assertEqual(calls.count("--priorities-since"), 2)

    def test_scheduled_activity_uses_the_same_releases_as_the_order(self):
        self.script("plane-item", 'case "$1" in activity) cat > "$D/changes";; list) case "$*" in *--newest*) cat "$D/newest";; *) cat "$D/board";; esac;; esac')
        self.jobs[0].update(handoff="Waits for: delivery, until JOB-4", waiting=True, labels=["Waiting"])
        self.jobs[1].update(handoff="Waits for: time, until 2025-01-01", waiting=True, labels=["Waiting"])
        self.jobs[2].update(waits_for_owner=True)
        for _ in range(2):
            self.assertEqual(self.run_it().returncode, 0)
            changes = self.dir / "changes"
            self.assertTrue(changes.exists())
            self.assertEqual({c["key"]: c["label"] for c in json.loads(changes.read_text())},
                             {"JOB-1": "", "JOB-2": "", "JOB-3": "Waiting"})
            changes.unlink()

    def test_live_activity_is_independent_of_the_priority_refresh(self):
        self.script("plane-item", 'case "$1" in activity) cat > "$D/changes"; test ! -f "$D/deny";; list) case "$*" in *--newest*) cat "$D/newest";; *) cat "$D/board";; esac;; esac')
        self.jobs[0].update(handoff="Waits for: delivery", working=True)
        self.jobs[1].update(group="backlog", lead="")
        self.jobs[2].update(labels=["Working now"])
        self.jobs[3].update(labels=["Paused"])
        self.script("pace-check", 'echo \'{"stopped_threads":["mcp:a"],"held_threads":["mcp:b"],"held":[]}\'')
        changes = self.dir / "changes"
        def read():
            self.assertEqual(self.run_it().returncode, 0)
            return {c["key"]: c["label"] for c in json.loads(changes.read_text())}
        self.assertEqual(read(), {"JOB-1":"Working now", "JOB-2":"Not started", "JOB-3":"Paused", "JOB-4":""})
        self.assertEqual(next(c for c in json.loads(changes.read_text()) if c["key"] == "JOB-3")["reason"], "manual")
        self.jobs[0]["working"] = False
        self.assertEqual(read()["JOB-1"], "Paused")
        self.assertEqual(next(c for c in json.loads(changes.read_text()) if c["key"] == "JOB-1")["reason"], "plan")
        self.script("pace-check", 'echo \'{"held":[{"thread":"mcp:a"}]}\'')
        self.jobs[0]["lead"] = "a"
        self.assertEqual(read()["JOB-1"], "Paused")
        self.script("pace-check", 'echo \'{"held":[]}\'')
        (self.dir / "deny").touch()
        self.assertEqual(self.run_it().returncode, 1)
        (self.dir / "deny").unlink()
        changes.unlink()
        self.assertEqual(read()["JOB-1"], "Waiting")
        before = self.ranks.read_bytes()
        self.script("pace-check", "exit 1")
        self.newest = "2026-12-30T10:06:00Z"
        changes.unlink()
        self.assertEqual(self.run_it().returncode, 1)
        self.assertFalse(changes.exists())
        self.assertEqual(before, self.ranks.read_bytes())

    def test_a_raised_job_goes_first_and_its_chat_is_told_once(self):
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.order(), ["mcp:b", "mcp:a", "mcp:loose"])
        self.assertEqual(self.sent(), "")
        self.jobs[0]["priority"], self.newest = "urgent", "2026-12-30T10:06:00Z"
        self.history("urgent", ("2026-12-30T10:00:00Z", "urgent", "owner"))
        self.run_it()
        self.assertEqual(self.order(), ["mcp:a", "mcp:b", "mcp:loose"])
        self.assertIn("JOB-1 changed in Plane from low to urgent", self.sent())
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
        self.assertTrue(self.sent().startswith("mcp:changer\n"), self.sent())
        self.assertIn("it is urgent again", self.sent())
        self.assertEqual(json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])["put_back"], ["JOB-1 low>urgent"])
        # The board shows the owner's priority again, so nothing more happens and nobody is told twice.
        self.jobs[0]["priority"], told = "urgent", self.sent()
        self.history("urgent", ("2026-12-30T10:00:00Z", "urgent", "owner"), ("2026-12-30T10:05:00Z", "low", "agents"), ("2026-12-30T10:06:30Z", "urgent", "agents"))
        self.run_it()
        self.assertEqual(self.sent(), told)

    def test_an_order_that_did_not_reach_its_chat_is_sent_again(self):
        self.run_it()
        self.script("t3", "exit 1")
        self.jobs[0]["priority"], self.newest = "urgent", "2026-12-30T10:06:00Z"
        self.history("urgent", ("2026-12-30T10:00:00Z", "urgent", "owner"))
        self.assertEqual(self.run_it().returncode, 0)
        self.script("t3", 'echo "$3" >> "$D/sent"; cat >> "$D/sent"')
        self.run_it()
        self.run_it()
        self.assertEqual(self.sent().count("JOB-1 changed in Plane from low to urgent"), 1)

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
        self.assertNotIn("activity AGENT", (self.dir / "calls").read_text())
        self.assertEqual(failed.returncode, 1)
        self.assertIn("JOB-3", failed.stderr)
        row = json.loads((self.dir / "state/plane-order/log.jsonl").read_text().splitlines()[-1])
        self.assertEqual(row["activity_scan"], "attempted")
        self.jobs[2]["history_failed"] = False
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.order()[0], "mcp:a")
        self.assertIn("activity AGENT", (self.dir / "calls").read_text())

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
        self.script("plane-item", 'case "$1" in activity) exit 1;; list) case "$*" in *--newest*) cat "$D/newest";; *) cat "$D/board";; esac;; esac')
        self.half_an_hour()
        warning = (self.dir / "warned").read_text()
        self.assertIn("activity labels", warning)
        self.assertNotIn("has no effect", warning)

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
        self.assertEqual(self.order(), ["item:JOB-9", "mcp:b", "mcp:a", "mcp:loose"])
        self.assertFalse(any(e["top"] for e in json.loads(self.ranks.read_text())["entries"]))

    def test_off_clears_interrupted_histories_without_board_access(self):
        folder = self.dir / "state/agent-harness/plane-priority-history"
        folder.mkdir(parents=True)
        for name in ["a" * 64, "b" * 64 + "." + "c" * 32, "keep"]:
            (folder / name).write_text("saved")
        client = PKG_DIR.parents[1] / "dot_local/bin/executable_plane-item"
        result = self.run_it("off", board=str(client))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(folder.iterdir()), [folder / "keep"])

    def test_switched_off_it_changes_nothing(self):
        self.run_it()
        before = self.ranks.read_text()
        self.run_it("off")
        self.jobs[0]["priority"], self.newest = "urgent", "2026-12-30T10:06:00Z"
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(self.ranks.read_text(), before)
        self.run_it("on")
        self.history("urgent", ("2026-12-30T10:00:00Z", "urgent", "owner"))
        self.run_it()
        self.assertEqual(self.order()[0], "mcp:a")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""blood/plane-order: end-to-end tests of the compiled program with a fake board, `pace-check` and T3.

    python3 tests/blood/test_plane_order.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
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
        self.script("plane-item", 'echo "$*" >> "$D/calls"; case "$*" in progress*) cat > "$D/changes"; test ! -e "$D/refuse";; *--newest*) cat "$D/newest";; *--put-back*) echo \'["mcp:changer"]\';; *) cat "$D/board";; esac')
        self.script("pace-check", 'echo \'{"unranked":[{"thread":"mcp:loose"}]}\'')
        self.script("t3", 'echo "$3" >> "$D/sent"; cat >> "$D/sent"')

    def script(self, name, body):
        path = self.dir / name
        path.write_text(f'#!/bin/sh\nD="{self.dir}"\n{body}\n')
        path.chmod(0o755)

    def run_it(self, *args, board=None, **options):
        (self.dir / "newest").write_text(self.newest + "\n")
        (self.dir / "board").write_text(json.dumps(self.jobs))
        env = dict(PATH=os.environ["PATH"], HOME=str(self.dir), XDG_STATE_HOME=str(self.dir / "state"), XDG_CONFIG_HOME=str(self.dir / "config"),
                   PLANE_ORDER_PLANE_ITEM=board or str(self.dir / "plane-item"), PACE_CHECK_BIN=str(self.dir / "pace-check"), T3_BIN=str(self.dir / "t3"))
        env.update(options)
        return subprocess.run([str(self.binary), *(args or ("run",))], env=env, capture_output=True, text=True, timeout=30)

    def history(self, priority, *events):
        self.jobs[0].update(updated_at=self.newest, history_failed=False, priority_history=dict(priority=priority, events=[dict(at=at, to=to, by=by) for at, to, by in events]))

    def order(self):
        return [e["thread"] for e in json.loads(self.ranks.read_text())["entries"]]

    def sent(self):
        path = self.dir / "sent"
        return path.read_text() if path.exists() else ""

    def test_work_changes_without_a_board_edit_and_a_failed_write_is_retried(self):
        self.newest += "|first"
        self.jobs[2]["work"] = {"testing": True}
        (self.dir / "refuse").touch()
        self.assertEqual(self.run_it().returncode, 0)
        changes = self.dir / "changes"
        self.assertEqual(json.loads(changes.read_text()), [{"key": "JOB-3", "labels": ["Working now", "Step 2: building"], "manual": False}])
        state = self.dir / "state/plane-order/state.json"
        self.assertEqual(json.loads(state.read_text())["checked"], self.newest.split("|")[0])
        (self.dir / "refuse").unlink()
        changes.unlink()
        self.assertEqual(self.run_it().returncode, 0)
        self.assertTrue(changes.is_file())
        self.jobs[2]["work"] = {"held": True, "building": True}
        self.newest = self.newest.replace("|first", "|second")
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(json.loads(changes.read_text())[0]["labels"], ["Paused until room opens", "Step 2: building"])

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
        self.assertEqual(len([c for c in calls if "--leads" in c]), 1)

    @unittest.skipUnless(sys.platform == "linux", "Linux process records")
    def test_quiet_chat_with_a_live_test_then_review_then_manual_hold(self):
        from http.server import ThreadingHTTPServer
        import threading
        sys.path.insert(0, str(PKG_DIR.parents[1] / "tests/plane-page"))
        import test_plane_item as board
        server = ThreadingHTTPServer(("127.0.0.1", 0), board.FakePlane)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        labels = ["Working now", "Step 2: building", "Step 3: in review or going live", "Waiting", "May pass the pace"]
        item = dict(board.items(1, "s-prog")[0], updated_at=self.newest, created_at=self.newest, labels=["4"], priority="high")
        server.state = dict(identifier="AGENT", requests=[], patches=[], items=[item], page_size=2,
            comments={"item-1": [dict(id="c1", comment_html="<p>Given to: lead</p>", created_at="01")]},
            labels=[dict(id=str(i), name=name) for i, name in enumerate(labels)])
        root = self.dir / "state"
        store = self.dir / ".t3"
        add = board.t3_store.add
        add(store, "orchestration_v2_projection_threads", payload_json="{}")
        add(store, "orchestration_v2_projection_runs", run_id="r", thread_id="second", status="completed",
            payload_json=json.dumps(dict(startedAt="2026-01-01T00:00:00Z")), completed_at="2026-01-01T01:00:00Z")
        add(store, "orchestration_v2_projection_run_attempts", run_id="r", attempt_id="a")
        add(store, "orchestration_v2_projection_provider_turns", run_attempt_id="a", provider_turn_id="t")
        add(store, "workflow_runs", run_id="review", workflow="review", input_json='{"repo":"unit/test","pr":7}', status="completed", ended_at=None)
        self.script("task-cost", 'test "$1" = --turns && test ! -e "$D/offline" || exit 1; printf "t\\tAGENT-1\\twritten\\n"')
        env = dict(PATH=f"{self.dir}:{os.environ['PATH']}", PLANE_BASE_URL=f"http://127.0.0.1:{server.server_port}", PLANE_API_KEY=board.KEY)
        active = root / "kgate/local/test.json"
        active.parent.mkdir(parents=True)
        active.write_text(json.dumps(dict(thread="second", dispatched="2026-01-01T00:20:00Z", pid=os.getpid(),
                                          start=Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])))
        def read(expected, exit_code=0):
            result = self.run_it(board=str(board.SCRIPT), **env)
            self.assertEqual(result.returncode, exit_code, result.stderr)
            self.assertEqual(set(item["labels"]), set(expected))
        read("014")
        self.assertLess(self.order().index("second"), self.order().index("mcp:loose"))
        (self.dir / "offline").touch()
        (root / "pace-check/queue.json").write_text('{"held_threads":["lead"],"held":[]}')
        read("014", 1)
        self.assertLess(self.order().index("second"), self.order().index("mcp:loose"))
        (self.dir / "offline").unlink()
        read("014")
        install = root / "dotfiles-apply/active/install.json"
        install.parent.mkdir(parents=True)
        active.rename(install)
        read("024")
        install.unlink()
        digest = "b" * 64
        (root / "coordinator/intents").mkdir(parents=True)
        (root / "coordinator/intents" / (digest + ".json")).write_text('{"plane":"Plane: AGENT-1"}')
        (root / "coordinator/actions.jsonl").write_text(json.dumps(dict(action="review", stage="evidence", intent=digest, repo="unit/test", pr=7)))
        board.t3_store.update(store, "workflow_runs", "run_id", "review", status="waiting")
        read("024")
        self.assertEqual(self.order()[-1], "second")
        board.t3_store.finish_workflow(store, "review")
        read("34")
        self.assertIn("release", server.state["comments"]["item-1"][-1]["comment_html"])
        item.update(state="s-done", updated_at="2026-12-30T10:00:00Z")
        read("4")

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

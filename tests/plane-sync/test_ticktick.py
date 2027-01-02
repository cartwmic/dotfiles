"""plane-sync ticktick: the Open API adapter (plane_sync_ticktick) against a fake TickTick, fake Plane and a stub 1Password helper.

TickTick is reached with an OAuth bearer token only (the owner signs in with Google). Nothing here touches the real service; the real-API facts are secondary-source
until the owner provides the token and `plane-sync ticktick --probe` is run.
Covers plane_sync_ticktick and plane_sync_ticktick_complete, plus the completion phase of plane_sync_cli (sync_source) and the ticktick-filed skip of plane_sync_engine
(build_plan).
Run directly: python3 tests/plane-sync/test_ticktick.py
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import LIB, Env, FakeTickTick, task  # noqa: E402

sys.path.insert(0, str(LIB))
import plane_sync_model as model  # noqa: E402

P1, P2 = {"id": "p1", "name": "Home"}, {"id": "p2", "name": "Work"}
P3 = {"id": "p3", "name": "Personal"}   # the one list completion covers by default


class Base(unittest.TestCase):
    def setUp(self):
        self.tick = FakeTickTick()
        self.e = Env(tick=self.tick, gh=False)
        self.addCleanup(lambda: self.e.close())
        self.tick.world["projects"] = [P1, P2]

    def tasks(self, p1=(), p2=(), inbox=None):
        self.tick.world["data"] = {"p1": list(p1), "p2": list(p2)}
        self.tick.world["inbox"] = inbox

    def sync(self, *args, **env):
        return self.e.run("ticktick", *args, **env)

    @property
    def plane(self):
        return self.e.plane

    def group(self, key):
        return self.plane.group("TT", key, "ticktick")

    def item(self, key):
        return self.plane.by_key("TT", key, "ticktick")

    def helper(self, body):
        path = self.e.dir / "op-helper"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)


class SyncTest(Base):
    def test_tasks_across_lists_and_the_inbox_are_created_with_list_and_tag_labels_and_a_rerun_writes_nothing(self):
        self.tasks([task("a", "Buy milk", "p1", tags=["home", "errand"], content="two litres", dueDate="2026-12-05T00:00:00+0000")],
                   [task("b", "Ship it", "p2")], inbox=[task("c", "Loose thought", "inbox123")])
        code, out, _ = self.sync()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.plane.issues("TT")), 3)
        self.assertEqual(self.plane.label_names("TT", "a", "ticktick"), {"src:ticktick", "tt:home", "tt:errand", "list:Home"})
        self.assertEqual(self.plane.label_names("TT", "c", "ticktick"), {"src:ticktick", "list:Inbox"})
        self.assertIn("two litres", self.item("a")["description_html"])
        before = len(self.plane.writes())
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), before)
        self.assertEqual(self.e.last()["counts"]["unchanged"], 3)

    def test_an_edit_updates_and_a_moved_list_or_changed_due_date_counts_as_an_edit(self):
        self.tasks([task("a", "Buy milk", "p1")])
        self.sync()
        self.tasks([task("a", "Buy oat milk", "p1", dueDate="2026-12-06T00:00:00+0000")])
        self.sync()
        self.assertEqual(self.item("a")["name"], "Buy oat milk")
        self.assertEqual(self.e.last()["counts"]["updated"], 1)
        self.tasks([], [task("a", "Buy oat milk", "p2", dueDate="2026-12-06T00:00:00+0000")])
        self.sync()
        self.assertIn("list:Work", self.plane.label_names("TT", "a", "ticktick"))
        self.assertNotIn("list:Home", self.plane.label_names("TT", "a", "ticktick"))

    def test_a_task_completed_in_ticktick_goes_done_and_reopens_only_when_the_content_moves(self):
        self.tasks([task("a", "Buy milk", "p1")])
        self.sync()
        self.tasks([])
        self.tick.world["tasks"]["p1/a"] = task("a", "Buy milk", "p1", status=2)
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.group("a"), "completed")
        self.assertEqual(self.e.last()["counts"]["closed"], 1)
        self.sync()
        self.assertEqual(self.e.last()["counts"]["closed"], 0)
        self.tasks([task("a", "Buy milk", "p1")])
        self.sync()
        self.assertEqual(self.group("a"), "unstarted")

    def test_an_explicit_cancel_goes_cancelled_but_a_task_that_just_disappears_stays_open_and_is_labelled(self):
        self.tasks([task("a", "A", "p1"), task("b", "B", "p1")])
        self.sync()
        self.tasks([])
        self.tick.world["tasks"]["p1/a"] = task("a", "A", "p1", status=-1)
        before = len(self.tick.requests)
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.group("a"), "cancelled")
        self.assertEqual(self.group("b"), "backlog")
        self.assertIn("upstream-vanished", self.plane.label_names("TT", "b", "ticktick"))
        self.assertEqual(len(self.plane.projects["TT"].comments), 1)
        lookups = [r for r in self.tick.requests[before:] if "/task/" in r[1]]
        self.assertEqual(len(lookups), 3, "only items missing from the listing are looked up: a is found in p1 (1), b is tried in p1 and p2 (2)")
        self.sync()
        self.assertEqual(len(self.plane.projects["TT"].comments), 1, "one comment, not repeated")

    def test_an_already_vanished_task_costs_no_lookups_on_later_runs_and_stays_reported(self):
        self.tasks([task("a", "A", "p1"), task("b", "B", "p1")])
        self.sync()
        self.tasks([task("b", "B", "p1")])   # a is deleted
        before = len(self.tick.requests)
        self.assertEqual(self.sync()[0], 0)
        first = [r for r in self.tick.requests[before:] if "/task/" in r[1]]
        self.assertEqual(len(first), 2, "the first run after the deletion tries a in p1 and p2")
        self.assertIn("upstream-vanished", self.plane.label_names("TT", "a", "ticktick"))
        for _ in range(2):
            before, writes = len(self.tick.requests), len(self.plane.writes())
            self.assertEqual(self.sync()[0], 0)
            self.assertEqual([r for r in self.tick.requests[before:] if "/task/" in r[1]], [], "no per-list lookup for an item already labelled vanished")
            self.assertEqual(self.e.last()["counts"]["lookups"], 0)
            self.assertEqual(len(self.plane.writes()), writes, "and no write")
        code, out, _ = self.e.run("check", "--json", "--sources", "ticktick")
        self.assertEqual(json.loads(out)["drift"]["vanished_open"], 1, "check still reports it")
        self.tasks([task("a", "A", "p1"), task("b", "B", "p1")])   # it is back in the open listing
        self.sync()
        self.assertNotIn("upstream-vanished", self.plane.label_names("TT", "a", "ticktick"))

    def test_a_vanished_task_that_comes_back_is_unlabelled(self):
        self.tasks([task("a", "A", "p1")])
        self.sync()
        self.tasks([])
        self.sync()
        self.assertIn("upstream-vanished", self.plane.label_names("TT", "a", "ticktick"))
        self.tasks([task("a", "A", "p1")])
        self.sync()
        self.assertNotIn("upstream-vanished", self.plane.label_names("TT", "a", "ticktick"))

    def test_a_server_error_on_a_list_is_a_partial_fetch_with_zero_writes(self):
        self.tasks([task("a", "A", "p1")])
        self.tick.world["data"].pop("p2")   # p2 answers 404 -> not a complete read
        code, out, _ = self.sync()
        self.assertEqual(code, 1)
        self.assertEqual((self.e.last()["outcome"], self.e.last()["error_class"]), ("partial-fetch", "ticktick-http-404"))
        self.assertEqual(self.plane.writes(), [])

    def test_dry_run_writes_nothing(self):
        self.tasks([task("a", "A", "p1")])
        self.assertEqual(self.sync("--dry-run")[0], 0)
        self.assertEqual(self.plane.writes(), [])
        self.assertEqual(self.e.last()["counts"]["created"], 1)

    def test_ticktick_only_ever_sees_get_requests(self):
        self.tasks([task("a", "A", "p1")], inbox=[task("c", "C", "inbox123")])
        self.sync()
        self.tasks([])
        self.sync()
        self.assertTrue(self.tick.requests)
        self.assertEqual({r[0] for r in self.tick.requests}, {"GET"})


def posts(tick):
    return [r[1] for r in tick.requests if r[0] == "POST"]


class CompleteTest(Base):
    """Completing a task in TickTick once its Plane item is read back (plane_sync_ticktick_complete)."""

    ON = {"PLANE_SYNC_TICKTICK_COMPLETE": "1", "PLANE_SYNC_TICKTICK_COMPLETE_LISTS": "*"}   # every list, unless a test sets the scope

    def tasks(self, p1=(), p2=(), inbox=()):
        """The Inbox is reachable (empty) unless a test passes inbox=None: completion is held back while the scope is incomplete."""
        super().tasks(p1, p2, None if inbox is None else list(inbox))

    def run_sync(self, *args, **env):
        return self.e.run(*(args or ("ticktick",)), **{**self.ON, **env})

    def results(self):
        return {l["ticktick_id"]: l["result"] for l in self.e.lines() if l["command"] == "ticktick-complete"}

    def lines(self):
        return [l for l in self.e.lines() if l["command"] == "ticktick-complete"]

    def undone(self, pid="p1"):
        return [t["id"] for t in self.tick.world["data"][pid]]

    def test_a_plain_task_is_completed_after_the_read_back_and_logged_with_its_plane_key(self):
        self.tasks([task("a", "Buy milk", "p1", repeatFlag="", reminders=[])])
        code, out, _ = self.run_sync()
        self.assertEqual(code, 0, out)
        self.assertEqual(posts(self.tick), ["/open/v1/project/p1/task/a/complete"])
        self.assertEqual(self.tick.world["tasks"]["p1/a"]["status"], 2)
        line = self.lines()[0]
        self.assertEqual((line["ticktick_id"], line["plane_key"], line["result"]), ("a", "TT-1", "completed"))
        self.assertEqual(self.e.last()["counts"]["ticktick_completed"], 1)
        self.assertIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.assertEqual({r[0] for r in self.tick.requests}, {"GET", "POST"}, "TickTick sees only reads and the complete POST")

    def test_the_item_stays_open_in_plane_and_a_second_run_completes_nothing_more(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync()
        before = len(self.lines())
        code, _, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.group("a"), "backlog")
        self.assertEqual(len(self.lines()), before, "no new line: the task is gone from the open list")
        self.assertEqual(self.e.last()["counts"]["ticktick_completed"], 0)
        labels = self.item("a")["labels"]
        self.assertEqual(len(labels), len(set(labels)))

    def test_inbox_tasks_complete_on_the_real_project_id_never_the_inbox_alias(self):
        self.tasks([], [], inbox=[task("c", "Loose", "inbox123")])
        self.run_sync()
        self.assertEqual(posts(self.tick), ["/open/v1/project/inbox123/task/c/complete"])
        self.assertEqual(self.results(), {"c": "completed"})

    def test_a_task_with_no_project_id_anywhere_is_not_completed(self):
        t = task("c", "Loose")
        t.pop("projectId", None)
        self.tasks([], [], inbox=[t])
        orig = self.tick.handle

        def no_project(path):
            status, body = orig(path)
            if isinstance(body, dict) and body.get("project"):
                body = {"tasks": body["tasks"]}
            return status, body
        self.tick.handle = no_project
        code, _, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.results(), {"c": "complete_failed:no-project-id"})
        self.assertEqual(posts(self.tick), [])
        self.assertEqual([r for r in self.plane.requests if r[0] == "PATCH"], [], "nothing is labelled before the ids are checked")

    def test_no_complete_on_a_failed_create_and_the_other_tasks_stay_open_too(self):
        self.tasks([task("a", "A", "p1"), task("b", "B", "p1"), task("c", "C", "p1")])
        self.plane.fail_create = {"b"}
        code, _, _ = self.run_sync()
        self.assertEqual(code, 1)
        self.assertEqual(posts(self.tick), [])
        self.assertEqual(self.lines(), [])

    def test_no_complete_on_a_failed_or_lying_read_back(self):
        expect = {"404": "complete_failed:readback-missing", "500": "complete_failed:plane-http-500", "marker": "complete_failed:readback-mismatch",
                  "dict-wrong-id": "complete_failed:readback-mismatch", "dict-wrong-source": "complete_failed:readback-mismatch",
                  "results-wrong-id": "complete_failed:readback-missing", "results-wrong-source": "complete_failed:readback-missing",
                  "archive": "complete_failed:plane-hidden"}
        for mode, result in expect.items():
            with self.subTest(mode=mode):
                self.e.close()
                Base.setUp(self)
                self.tasks([task("a", "A", "p1")])
                self.plane.readback = mode
                code, out, _ = self.run_sync()
                self.assertEqual(posts(self.tick), [], mode)
                self.assertEqual(self.results(), {"a": result}, mode)
                self.assertEqual(self.lines()[0]["plane_key"], "TT-1", mode)   # every skip names the Plane item the task already has
                self.assertEqual(self.e.last()["counts"]["ticktick_complete_failed"], 1)
                self.assertEqual(self.undone(), ["a"])
                self.assertEqual(code, 0, "a complete failure never fails the sync: " + out)

    def test_a_hidden_plane_item_is_a_failed_read_back_and_the_task_stays_open(self):
        for hidden_mode in (True, False):   # True: the list omits it and the create answers 409; False: the list shows it archived
            with self.subTest(hidden_mode=hidden_mode):
                self.e.close()
                Base.setUp(self)
                self.tasks([task("a", "A", "p1")])
                self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")
                self.item("a")["archived_at"] = "2026-12-08T00:00:00Z"
                self.plane.hidden_mode = hidden_mode
                code, out, _ = self.run_sync()
                self.assertEqual((code, posts(self.tick), self.results()), (0, [], {"a": "complete_failed:plane-hidden"}), out)

    def test_a_dry_run_a_probe_and_a_check_complete_nothing(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync("ticktick", "--dry-run")
        self.run_sync("ticktick", "--probe")
        self.run_sync("check", "--sources", "ticktick")
        self.assertEqual(posts(self.tick), [])
        self.assertEqual(self.undone(), ["a"])

    def test_an_unreachable_inbox_holds_completion_back_and_logs_why(self):
        self.tasks([task("a", "A", "p1")], inbox=None)
        code, _, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(posts(self.tick), [])
        self.assertTrue(self.lines()[0]["result"].startswith("phase-skipped:"), self.lines())
        self.assertEqual(self.e.last()["counts"]["ticktick_phase_skipped"], 1)

    def test_a_partial_fetch_completes_nothing(self):
        self.tasks([task("a", "A", "p1")])
        orig = self.tick.handle
        self.tick.handle = lambda path: (500, {}) if path.endswith("/p2/data") else orig(path)
        code, _, _ = self.run_sync()
        self.assertEqual(code, 1)
        self.assertEqual(posts(self.tick), [])

    def test_a_label_failure_makes_no_ticktick_call(self):
        self.tasks([task("a", "A", "p1")])
        self.plane.fail_label_patch = True
        code, _, _ = self.run_sync()
        self.assertEqual((code, self.results(), posts(self.tick)), (0, {"a": "complete_failed:label"}, []))

    def test_a_filed_label_this_account_may_not_create_makes_no_ticktick_call_and_no_failed_sync(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")
        self.plane.no_new_labels = True
        code, _, _ = self.run_sync()
        self.assertEqual((code, self.results(), posts(self.tick)), (0, {"a": "complete_failed:label"}, []))
        self.assertIn("ticktick-filed", self.e.last()["labels_left_out"])

    def test_a_task_with_a_tag_or_list_the_board_does_not_know_is_kept_open_like_one_with_a_reminder(self):
        self.tasks([task("a", "A", "p1", tags=["known"])])
        self.run_sync()   # completed, so its ticket carries ticktick-filed
        self.assertIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.plane.no_new_labels = True
        before = len(posts(self.tick))
        self.tasks([task("a", "A", "p1", tags=["known", "fresh"])], [task("b", "B", "p2")])   # reopened with a new tag; and a list never seen before
        for run in (1, 2):
            seen = len(self.lines())
            self.assertEqual(self.run_sync()[0], 0)
            self.assertEqual({l["ticktick_id"]: l["result"] for l in self.lines()[seen:]}, {"a": "kept_open:label-not-on-board", "b": "kept_open:label-not-on-board"})
            self.assertEqual(len(posts(self.tick)), before)
            self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"), "so finishing it by hand still closes the ticket")
            if run == 1:
                self.assertEqual(self.e.last()["labels_left_out"], sorted(["list:" + P2["name"], "tt:fresh"]))
            else:
                self.assertNotIn("labels_left_out", self.e.last())
        for name in ("tt:fresh", "list:" + P2["name"]):
            self.plane.projects["TT"].labels.append({"id": "lb-" + name, "name": name})
        self.run_sync()
        self.assertEqual({l["ticktick_id"]: l["result"] for l in self.lines()[-2:]}, {"a": "complete_failed:ticket-lacks-label", "b": "complete_failed:ticket-lacks-label"})
        self.assertEqual((len(posts(self.tick)), self.undone(), self.undone("p2")), (before, ["a"], ["b"]), "the tickets still lack them")
        self.tasks([task("a", "A again", "p1", tags=["known", "fresh"])], [task("b", "B", "p2")])
        self.run_sync()
        self.assertEqual({l["ticktick_id"]: l["result"] for l in self.lines()[-2:]}, {"a": "completed", "b": "complete_failed:ticket-lacks-label"})
        self.assertLessEqual({"tt:known", "tt:fresh"}, self.plane.label_names("TT", "a", "ticktick"))

    def test_scheduled_all_run_names_refused_ticktick_tag_and_list_in_the_log(self):
        env = Env(tick=self.tick, gh=True)
        self.addCleanup(lambda: env.close())
        env.plane.no_new_labels = True
        self.tasks([task("a", "A", "p1", tags=["fresh"])], [task("b", "B", "p2")])
        code, out, _ = env.run("all", "--scheduled", "--sources", "github,ticktick", **self.ON)
        self.assertEqual(code, 0, out)
        row = env.last()
        self.assertEqual((row["command"], row["scheduled"], row["outcome"]), ("all", True, "ok"))
        self.assertEqual(row["parts"]["ticktick"]["labels_left_out"], sorted(["list:" + P1["name"], "list:" + P2["name"], "src:ticktick", "tt:fresh"]))
        self.assertEqual({l["ticktick_id"]: l["result"] for l in env.lines() if l["command"] == "ticktick-complete"},
                         {"a": "kept_open:label-not-on-board", "b": "kept_open:label-not-on-board"})
        self.assertEqual(posts(self.tick), [])

    def test_skipped_archived_and_marker_repair_tickets_do_not_log_unrefused_labels(self):
        self.tasks([task("a", "A", "p1")], [task("b", "B", "p2")])
        self.assertEqual(self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")[0], 0)
        self.plane.set_group("TT", "a", "completed", "ticktick")
        self.item("a")["description_html"] = "<p>closed note</p>"
        self.item("b")["archived_at"] = "2026-12-30T00:00:00Z"
        self.plane.hidden_mode = False
        self.plane.no_new_labels = True
        self.tasks([task("a", "A", "p1", tags=["private-tag"])], [task("b", "B", "p2", tags=["archived-tag"])])
        self.plane.requests.clear()
        self.assertEqual(self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")[0], 0)
        self.assertEqual([q for q in self.plane.requests if q[0] == "POST" and "/labels/" in q[1]], [])
        self.assertNotIn("labels_left_out", self.e.last())

    def test_replacing_the_description_of_a_closed_incomplete_ticket_keeps_the_incomplete_marker_and_the_task_open(self):
        self.plane.no_new_labels = True
        self.tasks([task("a", "A", "p1", tags=["fresh"])], [task("b", "B", "p2")])
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual({l["ticktick_id"]: l["result"] for l in self.lines()[-2:]}, {"a": "kept_open:label-not-on-board", "b": "kept_open:label-not-on-board"})
        self.plane.set_group("TT", "a", "completed", "ticktick")
        self.plane.set_group("TT", "b", "completed", "ticktick")
        self.item("a")["description_html"] = "<p>closed note a</p>"
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual((posts(self.tick), self.undone("p1"), self.undone("p2")), ([], ["a"], ["b"]))
        self.item("b")["description_html"] = "<p>closed note b</p>"
        for name in ("src:ticktick", "list:" + P1["name"], "tt:fresh", "list:" + P2["name"]):
            if name not in {l["name"] for l in self.plane.projects["TT"].labels}:
                self.plane.projects["TT"].labels.append({"id": "lb-" + name, "name": name})
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual({l["ticktick_id"]: l["result"] for l in self.lines()[-2:]}, {"a": "complete_failed:ticket-lacks-label", "b": "complete_failed:ticket-lacks-label"})
        self.assertEqual((posts(self.tick), self.undone("p1"), self.undone("p2")), ([], ["a"], ["b"]))
        self.assertEqual((self.group("a"), self.group("b")), ("completed", "completed"))
        self.assertIn("closed note a", self.item("a")["description_html"])
        self.assertIn("closed note b", self.item("b")["description_html"])
        writes = len(self.plane.writes())
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), writes)
        self.assertEqual({l["ticktick_id"]: l["result"] for l in self.lines()[-2:]}, {"a": "complete_failed:ticket-lacks-label", "b": "complete_failed:ticket-lacks-label"})
        self.assertEqual(posts(self.tick), [])
        code, out, _ = self.e.run("check", "--json", "--sources", "ticktick")
        self.assertEqual((code, json.loads(out)["drift"]["plane_done_upstream_open"]), (0, 2))

    def test_a_bad_path_id_is_a_logged_failure_not_a_failed_sync(self):
        self.tasks([task("..", "Odd", "p1")])
        code, _, _ = self.run_sync()
        self.assertEqual((code, self.results(), posts(self.tick)), (0, {"..": "complete_failed:bad-path"}, []))
        self.assertEqual(self.e.last()["outcome"], "ok")

    def test_repeat_reminder_and_due_date_stay_open_every_run_but_still_reach_plane(self):
        self.tasks([task("r", "R", "p1", repeatFlag="RRULE:FREQ=DAILY"), task("m", "M", "p1", reminders=["TRIGGER:PT0S"]),
                    task("d", "D", "p1", dueDate="2026-12-20T00:00:00+0000"), task("x", "X", "p1", repeatFlag="", reminders=[], dueDate="")])
        self.run_sync()
        self.run_sync()
        self.assertEqual(posts(self.tick), ["/open/v1/project/p1/task/x/complete"])
        self.assertEqual(self.results(), {"r": "kept_open:repeat", "m": "kept_open:reminder", "d": "kept_open:due-date", "x": "completed"})
        self.assertEqual([l["result"] for l in self.lines() if l["ticktick_id"] == "r"], ["kept_open:repeat"] * 2)
        self.assertEqual(len(self.plane.issues("TT")), 4)
        self.assertEqual(self.e.last()["counts"]["ticktick_kept_open"], 3)
        keys = {l["ticktick_id"]: l["plane_key"] for l in self.lines()}
        self.assertTrue(all(v and v.startswith("TT-") for v in keys.values()), keys)   # a new dated task and a kept-open backlog task both name their Plane item
        self.assertEqual(len(set(keys.values())), 4)

    def test_nothing_else_is_kept_open(self):
        self.tasks([task("s", "S", "p1", startDate="2026-12-20T00:00:00+0000"), task("p", "P", "p1", childIds=["kid"]), task("kid", "Kid", "p1", parentId="p")])
        self.run_sync()
        self.assertEqual({l["result"] for l in self.lines()}, {"completed"})

    def test_a_ticktick_failure_is_logged_and_retried_on_the_next_run(self):
        self.tasks([task("a", "A", "p1")])
        self.tick.world["complete_status"] = 500
        code, _, _ = self.run_sync()
        self.assertEqual((code, self.results()), (0, {"a": "complete_failed:ticktick-http-500"}))
        self.assertEqual(self.e.last()["counts"]["ticktick_complete_failed"], 1)
        self.tick.world["complete_status"] = None
        self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"), "a failed completion leaves no label")
        self.run_sync()
        self.assertEqual(self.results(), {"a": "completed"})
        self.assertIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.assertEqual(self.group("a"), "backlog")
        self.tasks([task("b", "B", "p1")])
        self.tick.world["complete_status"] = 403
        self.run_sync()
        self.assertEqual(self.results()["b"], "complete_failed:ticktick-http-403")
        self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "b", "ticktick"))

    def test_a_refused_completion_leaves_no_label_so_a_hand_completed_task_still_closes_its_item(self):
        for status in (403, 500):
            with self.subTest(status=status):
                self.e.close()
                Base.setUp(self)
                self.tasks([task("a", "A", "p1")])
                self.tick.world["complete_status"] = status
                code, out, _ = self.run_sync()
                self.assertEqual((code, self.results()), (0, {"a": "complete_failed:ticktick-http-%d" % status}), out)
                self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
                self.tasks([])   # the owner completes it by hand: it leaves the open listing
                self.tick.world["tasks"]["p1/a"] = task("a", "A", "p1", status=2)
                self.run_sync()
                self.assertEqual(self.group("a"), "completed", "the close-sync still works")

    def test_an_owner_label_survives_a_failed_completion(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")
        self.plane.projects["TT"].labels.append({"id": "lb-own", "name": "mine"})
        self.item("a")["labels"].append("lb-own")
        before = list(self.item("a")["labels"])
        self.tick.world["complete_status"] = 403
        self.run_sync()
        self.assertEqual(self.item("a")["labels"], before)

    def test_a_403_stops_the_phase_for_the_run_without_labelling_the_rest(self):
        self.tasks([task("a", "A", "p1"), task("b", "B", "p1"), task("c", "C", "p1")])
        self.tick.world["complete_status"] = 403
        self.run_sync()
        self.assertEqual(sorted(self.results().values()), ["complete_failed:ticktick-http-403", "complete_failed:ticktick-write-denied", "complete_failed:ticktick-write-denied"])
        self.assertEqual(len(posts(self.tick)), 1)
        for k in "abc":
            self.assertNotIn("ticktick-filed", self.plane.label_names("TT", k, "ticktick"))
        lookups = [r for r in self.plane.requests if r[0] == "GET" and "external_id=" in r[1]]
        self.assertEqual(len(lookups), 1, "after the 403 the phase reads nothing more from Plane: %s" % lookups)

    def test_a_stale_label_left_by_a_failed_take_off_is_taken_off_when_the_retry_fails_too(self):
        self.tasks([task("a", "A", "p1")])
        self.tick.world["complete_status"] = 500
        self.run_sync()
        label = next(l["id"] for l in self.plane.projects["TT"].labels if l["name"] == "ticktick-filed")
        self.item("a")["labels"].append(label)   # run 1's take-off PATCH failed: the label is stuck on the item
        self.run_sync()
        self.assertEqual(self.results(), {"a": "complete_failed:ticktick-http-500"})
        self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.tasks([])   # the owner completes it by hand: the close-sync works
        self.tick.world["tasks"]["p1/a"] = task("a", "A", "p1", status=2)
        self.tick.world["complete_status"] = None
        self.run_sync()
        self.assertEqual(self.group("a"), "completed")

    def test_reopening_a_filed_task_and_giving_it_a_due_date_takes_the_label_off(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync()
        self.assertIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.tasks([task("a", "A", "p1", dueDate="2026-12-20T00:00:00+0000")])   # reopened, now with a due date
        self.run_sync()
        self.assertEqual(self.results(), {"a": "kept_open:due-date"})
        self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.tasks([])   # the dated task is completed by hand later: the item closes
        self.tick.world["tasks"]["p1/a"] = task("a", "A", "p1", status=2, dueDate="2026-12-20T00:00:00+0000")
        self.run_sync()
        self.assertEqual(self.group("a"), "completed")

    def test_reopening_a_filed_task_with_a_due_date_and_a_new_tag_keeps_the_synced_labels(self):
        self.tasks([task("a", "A", "p1", tags=["old"])])
        self.run_sync()
        self.assertIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.tasks([task("a", "A", "p1", tags=["new"], dueDate="2026-12-20T00:00:00+0000")])   # reopened, dated and re-tagged: the sync pass patches the labels first
        self.run_sync()
        names = self.plane.label_names("TT", "a", "ticktick")
        self.assertEqual(self.results(), {"a": "kept_open:due-date"})
        self.assertNotIn("ticktick-filed", names)
        self.assertTrue(any("new" in n for n in names), names)
        self.assertFalse(any("old" in n for n in names), names)

    def test_a_kept_open_task_that_was_never_filed_costs_no_label_patch(self):
        self.tasks([task("d", "D", "p1", dueDate="2026-12-20T00:00:00+0000")])
        self.run_sync()
        self.run_sync()
        self.assertEqual([r for r in self.plane.requests if r[0] == "PATCH"], [])

    def test_a_bad_id_leaves_no_label_and_makes_no_label_patch(self):
        self.tasks([task("..", "Odd", "p1")])
        self.run_sync()
        self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "..", "ticktick"))
        self.assertEqual([r for r in self.plane.requests if r[0] == "PATCH"], [])

    def test_the_backlog_is_completed_through_the_same_path_in_one_run(self):
        self.tasks([task("a", "A", "p1"), task("b", "B", "p1")], [task("c", "C", "p2")])
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")   # filed in Plane, still open in TickTick
        self.assertEqual(posts(self.tick), [])
        self.run_sync()
        self.assertEqual(self.e.last()["counts"]["ticktick_completed"], 3)
        self.assertEqual(len(posts(self.tick)), 3)

    def test_the_switch_off_changes_nothing_else_and_unset_means_on(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")
        self.assertEqual((posts(self.tick), self.lines()), ([], []))
        self.assertNotIn("ticktick_completed", self.e.last()["counts"])
        self.assertEqual(len(self.plane.issues("TT")), 1)
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE=None)
        self.assertEqual(len(posts(self.tick)), 1)

    def test_the_list_filter_matches_by_name_only(self):
        cases = (("Work", ["b"]), ("Inbox", ["c"]), ("Personal", ["d"]), ("personal", []), ("p1", []), ("", []), ("*", ["a", "b", "c", "d"]),
                 ("Work, Inbox", ["b", "c"]), (None, ["d"]))
        for lists, expected in cases:
            with self.subTest(lists=lists):
                self.e.close()
                Base.setUp(self)
                self.tick.world["projects"] = [P1, P2, P3]
                self.tasks([task("a", "A", "p1")], [task("b", "B", "p2")], inbox=[task("c", "C", "inbox123")])
                self.tick.world["data"]["p3"] = [task("d", "D", "p3")]
                self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE_LISTS=lists)
                self.assertEqual(self.results(), {tid: "completed" if tid in expected else "kept_open:list-not-in-scope" for tid in ("a", "b", "c", "d")})

    def test_by_default_only_personal_is_completed_and_the_other_lists_and_the_inbox_are_kept_open(self):
        self.tick.world["projects"] = [P1, P2, P3]
        self.tasks([task("a", "A", "p1")], [task("b", "B", "p2")], inbox=[task("c", "C", "inbox123")])
        self.tick.world["data"]["p3"] = [task("d", "D", "p3")]
        code, out, _ = self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE=None, PLANE_SYNC_TICKTICK_COMPLETE_LISTS=None)   # the shipped all-unset environment
        self.assertEqual(code, 0, out)
        self.assertEqual(posts(self.tick), ["/open/v1/project/p3/task/d/complete"])
        self.assertEqual(self.results(), {"a": "kept_open:list-not-in-scope", "b": "kept_open:list-not-in-scope", "c": "kept_open:list-not-in-scope", "d": "completed"})
        self.assertTrue(all(l["plane_key"] and l["plane_key"].startswith("TT-") for l in self.lines()), self.lines())   # every line names its Plane item
        counts = self.e.last()["counts"]
        self.assertEqual((counts["ticktick_completed"], counts["ticktick_kept_open"], counts["ticktick_complete_failed"]), (1, 3, 0))
        self.assertEqual((self.undone("p1"), self.undone("p2"), self.undone("p3")), (["a"], ["b"], []))
        self.assertEqual([t["id"] for t in self.tick.world["inbox"]], ["c"])
        self.assertEqual(len(self.plane.issues("TT")), 4, "every open task, in scope or not, reaches Plane")
        mine = [self.item(k)["id"] for k in "abc"]
        self.assertEqual([r for r in self.plane.requests if r[0] == "PATCH" and any(i in r[1] for i in mine)], [], "unlabelled out-of-scope items get no PATCH")

    def test_an_out_of_scope_item_that_carries_the_filed_label_loses_it_in_one_patch_and_a_hand_completion_then_closes_it(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE_LISTS="*")   # completed in TickTick and filed in Plane
        self.assertIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        self.tasks([task("a", "A", "p1")])   # reopened: Home is outside the default scope
        before = len(self.plane.requests)
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE_LISTS=None)
        self.assertEqual(self.results()["a"], "kept_open:list-not-in-scope")
        self.assertNotIn("ticktick-filed", self.plane.label_names("TT", "a", "ticktick"))
        patches = [r for r in self.plane.requests[before:] if r[0] == "PATCH" and self.item("a")["id"] in r[1]]
        self.assertEqual(len(patches), 1, patches)
        before = len(self.plane.requests)
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE_LISTS=None)
        self.assertEqual([r for r in self.plane.requests[before:] if r[0] == "PATCH"], [], "nothing left to take off on the next run")
        self.tasks([])   # the owner completes it by hand in TickTick
        self.tick.world["tasks"]["p1/a"] = task("a", "A", "p1", status=2)
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE_LISTS=None)
        self.assertEqual(self.group("a"), "completed", "the Plane item closes, because the label is gone")

    def test_the_star_widens_the_scope_to_every_list_after_a_default_run(self):
        self.tick.world["projects"] = [P1, P2, P3]
        self.tasks([task("a", "A", "p1")], [task("b", "B", "p2")], inbox=[task("c", "C", "inbox123")])
        self.tick.world["data"]["p3"] = [task("d", "D", "p3")]
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE_LISTS=None)
        self.assertEqual(self.results(), {"a": "kept_open:list-not-in-scope", "b": "kept_open:list-not-in-scope", "c": "kept_open:list-not-in-scope", "d": "completed"})
        code, out, _ = self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE_LISTS="*")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.results(), {tid: "completed" for tid in "abcd"})
        counts = self.e.last()["counts"]
        self.assertEqual((counts["ticktick_completed"], counts["ticktick_kept_open"], counts["ticktick_complete_failed"]), (3, 0, 0))
        self.assertEqual([self.tick.world["tasks"]["p1/a"]["status"], self.tick.world["tasks"]["p2/b"]["status"]], [2, 2])

    def test_with_the_switch_off_nothing_is_completed_or_logged_whatever_the_list(self):
        self.tick.world["projects"] = [P1, P2, P3]
        self.tasks([task("a", "A", "p1")], inbox=[task("c", "C", "inbox123")])
        self.tick.world["data"]["p3"] = [task("d", "D", "p3")]
        code, out, _ = self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0", PLANE_SYNC_TICKTICK_COMPLETE_LISTS=None)
        self.assertEqual(code, 0, out)
        self.assertEqual((posts(self.tick), self.lines()), ([], []))
        self.assertNotIn("ticktick_completed", self.e.last()["counts"])
        self.assertEqual(self.undone("p3"), ["d"])
        self.assertEqual(len(self.plane.issues("TT")), 3)

    def test_a_filed_item_stays_open_in_plane_and_a_reopened_edit_still_updates(self):
        self.tasks([task("a", "A", "p1")])
        self.run_sync()
        self.run_sync()
        self.assertEqual(self.group("a"), "backlog")
        self.tasks([task("a", "A edited", "p1")])   # reopened and edited upstream
        self.run_sync(PLANE_SYNC_TICKTICK_COMPLETE="0")
        self.assertIn("A edited", self.item("a")["name"])

    def test_a_budget_stop_before_any_write_is_a_failure_and_completes_nothing(self):
        self.tasks([task("a", "A", "p1")])
        code, _, _ = self.run_sync(PLANE_SYNC_BUDGET_S="0")
        self.assertEqual(code, 1)
        self.assertEqual(posts(self.tick), [])

    def test_all_runs_the_phase_and_the_check_sees_no_drift(self):
        self.tasks([task("a", "A", "p1")])
        code, out, _ = self.run_sync("all", "--sources", "ticktick")
        self.assertEqual(code, 0, out)
        last = self.e.last()
        self.assertEqual((last["outcome"], last["parts"]["check"]["outcome"], last["counts"]["ticktick_completed"]), ("ok", "ok", 1))


class InboxTest(Base):
    def test_the_literal_inbox_path_is_tried_first_and_mirrors_inbox_tasks(self):
        self.tasks([], [], inbox=[task("c", "Loose", "inbox123")])
        self.sync()
        self.assertIsNotNone(self.item("c"))
        self.assertEqual(self.e.last()["skipped"], [])

    def test_when_the_literal_path_fails_the_owner_supplied_id_is_used(self):
        self.tasks([], [], inbox=[task("c", "Loose", "inbox123")])
        self.tick.world["hide_inbox_literal"] = True
        self.sync(PLANE_SYNC_TICKTICK_INBOX="inbox123")
        self.assertIsNotNone(self.item("c"))
        self.assertEqual(self.e.last()["skipped"], [])

    def test_when_neither_works_the_run_goes_on_and_says_the_inbox_is_not_mirrored(self):
        self.tasks([task("a", "A", "p1")], [], inbox=None)
        code, out, _ = self.sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.e.last()["skipped"], ["ticktick-inbox:unreachable"])
        self.assertIn("note: ticktick-inbox:unreachable", out)
        self.assertIsNotNone(self.item("a"))

    def test_only_the_token_is_read_from_the_password_manager(self):
        self.tasks([], [], inbox=[task("c", "Loose", "inbox123")])
        calls = self.e.dir / "reads"
        helper = self.helper(f'echo "$*" >> "{calls}"\necho tok-1\n')
        code, _, _ = self.sync(PLANE_SYNC_TICKTICK_INBOX=None, PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=helper)
        self.assertEqual(code, 0)
        self.assertIsNotNone(self.item("c"))
        self.assertEqual([line.split("/")[-1] for line in calls.read_text().splitlines()], ["access_token"])


class TokenTest(Base):
    def stub(self, first, second):
        """A 1Password stand-in: `first` for a plain read, `second` for `--refresh`; exit 69 when the value is `69`."""
        return self.helper('log=%s/op-calls\necho "$*" >> $log\ncase "$*" in *--refresh*) v=%s;; *) v=%s;; esac\n[ "$v" = 69 ] && exit 69\n[ -z "$v" ] && exit 66\necho "$v"\n'
                           % (self.e.dir, second, first))

    def calls(self):
        path = self.e.dir / "op-calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_a_401_bypasses_the_cache_once_and_the_retry_succeeds(self):
        self.tick.accepted = {"tok-new"}
        self.tasks([task("a", "A", "p1")])
        code, out, _ = self.sync(PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=self.stub("tok-old", "tok-new"))
        self.assertEqual(code, 0, out)
        self.assertEqual([c for c in self.calls() if "--refresh" in c].__len__(), 1)
        self.assertIsNotNone(self.item("a"))

    def test_a_401_whose_refresh_read_fails_is_a_failure_never_a_skip(self):
        self.tasks([task("a", "A", "p1")])
        # the plain read serves a cached (bad) token; the --refresh read fails with any code (66 is the helper's "no such field": a token was held, so it is a failure too)
        for refresh_exit in (1, 2, 66, 69, 75, 77):
            helper = self.helper('case "$*" in *--refresh*) exit %d;; *) echo tok-old;; esac\n' % refresh_exit)
            code, out, _ = self.sync(PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=helper)
            self.assertEqual(code, 1, "refresh exit %d: %s" % (refresh_exit, out))
            last = self.e.last()
            self.assertEqual(last["outcome"], "failed", refresh_exit)
            self.assertEqual(last["error_class"], "secret-unavailable:TickTick")
        self.assertEqual(self.plane.writes(), [])

    def test_a_1password_read_error_on_the_first_read_is_a_failure_and_only_exit_66_or_an_empty_env_token_is_a_skip(self):
        self.tasks([task("a", "A", "p1")])
        # 1 (op answered nothing), 2 (usage), 69 (no service-account token), 75 (outage or timeout), 77 (credential refused), 137 and 143 (killed) all fail closed
        for status in (1, 2, 3, 69, 75, 77, 137, 143):
            code, _, _ = self.sync(PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=self.helper("exit %d\n" % status))
            self.assertEqual((code, self.e.last()["outcome"], self.e.last()["error_class"]), (1, "failed", "secret-unavailable:TickTick"), status)
        code, _, _ = self.sync(PLANE_SYNC_TICKTICK_TOKEN=None)   # the helper does not exist: an OSError, not an unset field
        self.assertEqual((code, self.e.last()["outcome"], self.e.last()["error_class"]), (1, "failed", "secret-unavailable:TickTick"))
        code, _, _ = self.sync(PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=self.helper("exit 66\n"))   # the helper's "the field or item does not exist"
        self.assertEqual((code, self.e.last()["outcome"]), (0, "skipped-unconfigured"))
        self.assertEqual(self.plane.writes(), [])

    def test_a_second_401_is_ticktick_auth_and_does_not_loop(self):
        self.tasks([task("a", "A", "p1")])
        code, _, _ = self.sync(PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=self.stub("bad", "worse"))
        self.assertEqual(code, 1)
        self.assertEqual((self.e.last()["outcome"], self.e.last()["error_class"]), ("failed", "ticktick-auth"))
        self.assertEqual(len([c for c in self.calls() if "--refresh" in c]), 1)
        self.assertEqual(self.plane.writes(), [])

    def test_an_empty_token_is_skipped_unconfigured_exit_0_and_touches_nothing(self):
        self.tasks([task("a", "A", "p1")])
        for env in ({"PLANE_SYNC_TICKTICK_TOKEN": ""}, {"PLANE_SYNC_TICKTICK_TOKEN": None, "PLANE_SYNC_OP_HELPER": self.stub("", "")}):
            code, out, _ = self.sync(**env)
            self.assertEqual(code, 0)
            self.assertEqual((self.e.last()["outcome"], self.e.last()["error_class"]), ("skipped-unconfigured", "ticktick-not-configured"))
        self.assertEqual(self.plane.requests, [])
        self.assertEqual(self.tick.requests, [])

    def test_no_service_account_token_exit_69_is_a_failure_not_a_skip(self):
        code, _, _ = self.sync(PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=self.stub("69", "69"))
        self.assertEqual(code, 1)
        self.assertEqual((self.e.last()["outcome"], self.e.last()["error_class"]), ("failed", "secret-unavailable:TickTick"))

    def test_the_token_is_sent_as_a_bearer_header_and_never_logged_or_printed(self):
        self.tasks([task("a", "A", "p1")])
        code, out, err = self.sync(PLANE_SYNC_TICKTICK_TOKEN="tok-1")
        self.assertTrue(all(r[2] == "Bearer tok-1" for r in self.tick.requests))
        self.assertNotIn("tok-1", self.e.log.read_text() + out + err)

    def test_all_skips_an_unconfigured_ticktick_without_failing_the_run(self):
        self.tasks([task("a", "A", "p1")])
        code, out, _ = self.e.run("all", "--sources", "ticktick", PLANE_SYNC_TICKTICK_TOKEN="")
        self.assertEqual(code, 0)
        self.assertEqual(self.e.last()["parts"]["ticktick"]["outcome"], "skipped-unconfigured")


    def test_all_with_an_unconfigured_ticktick_and_no_tt_project_does_not_touch_plane_for_it_or_fail_check(self):
        from support import FakePlane
        self.e.plane.close()
        self.e.plane = FakePlane(idents=("GH", "AGENT"))
        self.tasks([task("a", "A", "p1")])
        code, out, _ = self.e.run("all", "--sources", "ticktick", PLANE_SYNC_TICKTICK_TOKEN="")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.e.last()["parts"]["ticktick"]["outcome"], "skipped-unconfigured")
        self.assertEqual(self.e.plane.requests, [], "an unconfigured source costs no Plane request, in sync or in check")


class ProbeTest(Base):
    def test_the_probe_reports_what_answers_and_writes_nothing_anywhere(self):
        self.tasks([task("a", "A", "p1", createdTime="x", modifiedTime="y")], inbox=[task("c", "C", "inbox123")])
        code, out, _ = self.sync("--probe")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual((report["projects"], report["tasks"], report["inbox"]), (2, 2, "reachable"))
        self.assertEqual(report["timestamp_fields"], ["createdTime", "modifiedTime"])
        self.assertEqual(report["statuses"], [0])
        self.assertEqual(self.plane.writes(), [])
        self.assertEqual({r[0] for r in self.tick.requests}, {"GET"})
        self.assertTrue(self.e.last()["probe"])

    def test_the_probe_counts_the_fields_present_on_undone_tasks_and_never_prints_values(self):
        self.tasks([task("a", "A", "p1", repeatFlag="RRULE:secret-rule", reminders=[], dueDate="2026-12-20T00:00:00+0000", childIds=["c"], zzFlag="y")])
        code, out, _ = self.sync("--probe")
        self.assertEqual(code, 0)
        fields = json.loads(out)["task_fields"]
        self.assertEqual((fields["repeatFlag"], fields["dueDate"], fields["childIds"], fields["zzFlag"]), (1, 1, 1, 1))
        self.assertNotIn("reminders", fields)
        self.assertNotIn("secret-rule", out)

    def test_the_probe_with_no_token_is_skipped_unconfigured(self):
        code, _, _ = self.sync("--probe", PLANE_SYNC_TICKTICK_TOKEN="")
        self.assertEqual((code, self.e.last()["outcome"]), (0, "skipped-unconfigured"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

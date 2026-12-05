"""plane-sync ticktick: the Open API adapter (plane_sync_ticktick) against a fake TickTick, fake Plane and a stub 1Password helper.

TickTick is reached with an OAuth bearer token only (the owner signs in with Google). Nothing here touches the real service; the real-API facts are secondary-source
until the owner provides the token and `plane-sync ticktick --probe` is run.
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

    def test_the_inbox_id_comes_from_the_1password_field_when_the_env_override_is_absent(self):
        self.tasks([], [], inbox=[task("c", "Loose", "inbox123")])
        self.tick.world["hide_inbox_literal"] = True
        helper = self.helper('case "$*" in *inbox_project_id*) echo inbox123;; *) echo tok-1;; esac\n')
        code, _, _ = self.sync(PLANE_SYNC_TICKTICK_INBOX=None, PLANE_SYNC_TICKTICK_TOKEN=None, PLANE_SYNC_OP_HELPER=helper)
        self.assertEqual(code, 0)
        self.assertIsNotNone(self.item("c"))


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

    def test_the_probe_with_no_token_is_skipped_unconfigured(self):
        code, _, _ = self.sync("--probe", PLANE_SYNC_TICKTICK_TOKEN="")
        self.assertEqual((code, self.e.last()["outcome"]), (0, "skipped-unconfigured"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

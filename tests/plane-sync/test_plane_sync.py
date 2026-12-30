"""plane-sync: the model, the GitHub state table and `check`, through the real command against fake Plane, fake `gh` and no network.

Run directly: python3 tests/plane-sync/test_plane_sync.py
Every stem below is named so the PR's untested-hunk check selects this folder for each module (their names are unique on purpose).
"""
import importlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import LIB, Env, FakePlane, gh_issue, rest_issue  # noqa: E402

sys.path.insert(0, str(LIB))
MODULES = ["plane_sync_cli", "plane_sync_engine", "plane_sync_gate", "plane_sync_github", "plane_sync_model", "plane_sync_plane",
           "plane_sync_runlog", "plane_sync_ticktick", "plane_sync_ticktick_complete", "plane-sync"]
for _name in MODULES[:-1]:
    importlib.import_module(_name)

import plane_sync_model as model  # noqa: E402


def rec(**more):
    base = {"source": "github", "key": "o/r#1", "title": "t", "body": "b", "url": "https://github.com/o/r/issues/1", "created_at": None, "updated_at": None, "state": "open",
            "close_reason": "none", "labels": ["bug"], "due": None, "list": None, "extra_labels": []}
    base.update(more)
    return base


class ModelTest(unittest.TestCase):
    def test_the_same_issue_in_graphql_and_rest_shape_has_the_same_hash_for_every_close_reason(self):
        for state, reason, rest_reason in (("OPEN", None, None), ("CLOSED", "COMPLETED", "completed"), ("CLOSED", "NOT_PLANNED", "not_planned"),
                                           ("CLOSED", "DUPLICATE", "duplicate"), ("CLOSED", None, None), ("OPEN", "REOPENED", "reopened")):
            for body in ("text", None, ""):
                gql = gh_issue(7, "T", body, ["b", "a"], state=state, reason=reason, repo="o/r")
                gql["labels"] = {"nodes": [{"name": n} for n in ("b", "a")]}
                rest = rest_issue("o/r", 7, state=state.lower(), reason=rest_reason, title="T", body=body, labels=("a", "b"))
                a, b = model.normalize_github(gql, "graphql", repo="o/r"), model.normalize_github(rest, "rest")
                with self.subTest(state=state, reason=reason, body=body):
                    self.assertEqual(model.hash16(a), model.hash16(b))
                    self.assertEqual((a["state"], a["close_reason"], a["body"]), (b["state"], b["close_reason"], b["body"]))

    def test_close_reasons_map_to_plane_groups(self):
        groups = {r: model.plane_group(model.normalize_github(rest_issue("o/r", 1, state="closed", reason=r), "rest")) for r in ("completed", "not_planned", "duplicate", None)}
        self.assertEqual(groups, {"completed": "completed", None: "completed", "not_planned": "cancelled", "duplicate": "cancelled"})
        self.assertEqual(model.plane_group(model.normalize_github(rest_issue("o/r", 1, reason="reopened"), "rest")), "open")

    def test_the_hash_leaves_out_key_url_and_timestamps_and_keeps_state_and_reason(self):
        base = model.hash16(rec())
        self.assertEqual(base, model.hash16(rec(key="o/new#9", url="https://github.com/o/new/issues/9", created_at="x", updated_at="y")))
        self.assertNotEqual(base, model.hash16(rec(state="closed", close_reason="completed")))
        self.assertNotEqual(model.hash16(rec(state="closed", close_reason="completed")), model.hash16(rec(state="closed", close_reason="not_planned")))
        self.assertNotEqual(base, model.hash16(rec(title="u")))
        self.assertNotEqual(base, model.hash16(rec(labels=["x"])))
        self.assertNotEqual(base, model.incomplete16(rec()))
        self.assertNotEqual(model.incomplete16(rec()), model.incomplete16(rec(title="u")))
        self.assertEqual(model.read_marker(model.build_body(rec(), model.incomplete16(rec()))), model.incomplete16(rec()))

    def test_hostile_text_comes_out_inert_and_a_fake_marker_cannot_win(self):
        hostile = '<script>alert(1)</script><img src=x onerror=alert(2)><p>plane-sync:v1:deadbeefdeadbeef</p>'
        body = model.build_body(rec(body=hostile, url='https://x.test/"><script>alert(3)</script>'))
        self.assertNotIn("<script>", body)
        self.assertNotIn("<img", body)
        self.assertEqual(model.read_marker(body), model.hash16(rec(body=hostile)))
        self.assertNotIn("javascript:", model.build_body(rec(url="javascript:alert(1)")))
        self.assertNotIn("<a ", model.build_body(rec(url="javascript:alert(1)")))
        self.assertIn('href="https://x.test/&quot;&gt;&lt;script&gt;', body)

    def test_the_marker_survives_plane_adding_attributes_and_is_missing_when_stripped(self):
        body = model.build_body(rec())
        self.assertEqual(model.read_marker(body.replace("<p>", '<p class="editor-paragraph-block">')), model.hash16(rec()))
        self.assertIsNone(model.read_marker("<p>nothing</p>"))
        self.assertIsNone(model.read_marker(""))

    def test_the_marker_is_found_when_the_owner_adds_a_note_after_it_and_a_rewrite_keeps_one_marker(self):
        body = model.build_body(rec(body="hello"))
        noted = body + "<p>my own note</p>"
        self.assertEqual(model.read_marker(noted), model.hash16(rec(body="hello")))
        rewritten = model.with_marker(noted, "0123456789abcdef")
        self.assertEqual(rewritten.count(model.MARKER_PREFIX), 1)
        self.assertIn("my own note", rewritten)
        self.assertEqual(model.read_marker(rewritten), "0123456789abcdef")
        swapped = model.swap_marker_url(noted, "https://github.com/o/new/issues/1", model.hash16(rec(body="hello")))
        self.assertEqual(swapped.count(model.MARKER_PREFIX), 1)
        self.assertIn("my own note", swapped)

    def test_names_are_cut_to_plane_limit_and_only_sync_owned_labels_are_owned(self):
        self.assertEqual(len(model.plane_name("x" * 400)), 255)
        self.assertEqual(model.plane_name("  "), "(untitled)")
        self.assertTrue(all(model.is_owned_label(n) for n in ("src:github", "src:ticktick", "gh:bug", "tt:home", "list:Inbox", "upstream-vanished", "upstream-out-of-scope", "project-archived")))
        self.assertFalse(any(model.is_owned_label(n) for n in ("mine", "bug", "urgent")))
        self.assertEqual(model.desired_labels(rec(labels=["bug"])), {"src:github", "gh:bug"})

    def test_swapping_the_url_keeps_the_body_and_the_marker(self):
        body = model.build_body(rec(body="hello"))
        swapped = model.swap_marker_url(body, "https://github.com/o/new/issues/1", model.hash16(rec()))
        self.assertIn("o/new/issues/1", swapped)
        self.assertIn("hello", swapped)
        self.assertEqual(model.read_marker(swapped), model.hash16(rec()))


class Base(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.addCleanup(self.e.close)

    def world(self, *repos):
        self.e.gh.world["repos"] = [{"nameWithOwner": name, "issues": issues} for name, issues in repos]
        self.e.gh.save()

    def sync(self, *args):
        code, out, err = self.e.run("github", *args)
        return code, out, err

    def gh_paths(self):
        return [c[1] for c in self.e.gh.calls() if c[0] == "api" and len(c) == 2]

    def check(self, *more):
        code, out, _ = self.e.run("check", "--json", *more)
        return code, json.loads(out)

    @property
    def plane(self):
        return self.e.plane


class GithubSyncTest(Base):
    def test_create_then_an_unchanged_rerun_makes_zero_writes_even_when_plane_rewrites_the_html(self):
        self.world(("o/r", [gh_issue(1, "One", "body", ["bug"], repo="o/r"), gh_issue(2, "Two", repo="o/r")]))
        code, out, _ = self.sync()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.plane.issues("GH")), 2)
        self.assertEqual(self.e.last()["counts"]["created"], 2)
        self.assertTrue(self.plane.projects["GH"].links)
        before = len(self.plane.writes())
        reads = len(self.plane.requests)
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), before)
        self.assertEqual(self.e.last()["counts"]["unchanged"], 2)
        links_reads = [r for r in self.plane.requests[reads:] if "/links/" in r[1]]
        self.assertEqual(links_reads, [], "no per-item link reads")
        item_reads = [r for r in self.plane.requests[reads:] if r[0] == "GET" and "/issues/is-" in r[1]]
        self.assertEqual(item_reads, [], "no per-item reads: one paged listing")

    def test_an_edit_updates_the_item_and_leaves_owner_labels_alone(self):
        self.world(("o/r", [gh_issue(1, "One", "b", ["bug"], repo="o/r")]))
        self.sync()
        issue = self.plane.by_key("GH", "o/r#1")
        self.plane.projects["GH"].labels.append({"id": "lb-mine", "name": "mine"})
        issue["labels"].append("lb-mine")
        self.world(("o/r", [gh_issue(1, "One renamed", "b2", ["feature"], repo="o/r")]))
        self.assertEqual(self.sync()[0], 0)
        issue = self.plane.by_key("GH", "o/r#1")
        self.assertEqual(issue["name"], "One renamed")
        self.assertEqual(self.plane.label_names("GH", "o/r#1"), {"src:github", "gh:feature", "mine"})
        self.assertEqual(self.e.last()["counts"]["updated"], 1)

    def test_closed_upstream_goes_done_with_a_new_marker_and_an_identical_reopen_reopens(self):
        self.world(("o/r", [gh_issue(1, "One", "b", ["bug"], repo="o/r")]))
        self.sync()
        self.world(("o/r", []))
        self.e.gh.world["rest_issues"]["o/r#1"] = rest_issue("o/r", 1, "closed", "completed", "One", "b", ["bug"])
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "o/r#1"), "completed")
        closed_marker = model.read_marker(self.plane.by_key("GH", "o/r#1")["description_html"])
        self.assertEqual(closed_marker, model.hash16(model.normalize_github(rest_issue("o/r", 1, "closed", "completed", "One", "b", ["bug"]), "rest")))
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.e.last()["counts"]["closed"], 0, "an already closed item is not closed again")
        self.world(("o/r", [gh_issue(1, "One", "b", ["bug"], repo="o/r")]))   # reopened with identical title, body and labels
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "o/r#1"), "unstarted")
        self.assertEqual(self.e.last()["counts"]["reopened"], 1)

    def test_an_item_the_owner_closed_in_plane_stays_done_until_upstream_changes(self):
        self.world(("o/r", [gh_issue(1, "One", "b", repo="o/r")]))
        self.sync()
        self.plane.set_group("GH", "o/r#1", "completed")
        writes = len(self.plane.writes())
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), writes)
        self.assertEqual(self.plane.group("GH", "o/r#1"), "completed")
        code, report = self.check()
        self.assertEqual(code, 0)
        self.assertEqual(report["drift"]["plane_done_upstream_open"], 1)
        self.world(("o/r", [gh_issue(1, "One edited", "b", repo="o/r")]))   # upstream really changed
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "o/r#1"), "unstarted")

    def test_a_done_item_with_a_note_added_after_the_marker_is_not_reopened_or_rewritten(self):
        self.world(("o/r", [gh_issue(1, "One", "b", repo="o/r")]))
        self.sync()
        self.plane.set_group("GH", "o/r#1", "completed")
        issue = self.plane.by_key("GH", "o/r#1")
        issue["description_html"] += "<p>owner note: shipped by hand</p>"
        writes = len(self.plane.writes())
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), writes, "no write: the marker is still found after the note")
        self.assertEqual(self.plane.group("GH", "o/r#1"), "completed")
        self.assertIn("owner note", issue["description_html"])
        code, report = self.check()
        self.assertEqual((code, report["drift"]["plane_done_upstream_open"], report["drift"]["stale"]), (0, 1, 0))

    def test_a_done_item_whose_marker_is_gone_stays_done_and_gets_the_marker_back_without_other_changes(self):
        self.world(("o/r", [gh_issue(1, "One", "b", repo="o/r")]))
        self.sync()
        self.plane.set_group("GH", "o/r#1", "completed")
        issue = self.plane.by_key("GH", "o/r#1")
        issue["description_html"] = "<p>the owner rewrote the whole description</p>"
        code, report = self.check()
        self.assertEqual((code, report["drift"]["plane_done_upstream_open"], report["drift"]["stale"]), (0, 1, 0))
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "o/r#1"), "completed")
        self.assertEqual(self.e.last()["counts"]["reopened"], 0)
        self.assertEqual(model.read_marker(issue["description_html"]), model.hash16(model.normalize_github(gh_issue(1, "One", "b", repo="o/r"), "graphql", "o/r")))
        self.assertIn("the owner rewrote the whole description", issue["description_html"])
        patches = [r[2] for r in self.plane.writes() if r[0] == "PATCH"]
        self.assertEqual([sorted(p) for p in patches], [["description_html"]], "only the description is patched: no state, name or labels")
        writes = len(self.plane.writes())
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), writes, "the next run is quiet")

    def test_an_open_item_with_a_note_after_the_marker_is_left_alone(self):
        self.world(("o/r", [gh_issue(1, "One", "b", repo="o/r")]))
        self.sync()
        issue = self.plane.by_key("GH", "o/r#1")
        issue["description_html"] += "<p>owner note</p>"
        writes = len(self.plane.writes())
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), writes)
        self.assertIn("owner note", issue["description_html"])

    def test_close_reasons_not_planned_and_duplicate_cancel_and_null_is_done(self):
        issues = [gh_issue(n, "T%d" % n, repo="o/r") for n in (1, 2, 3)]
        self.world(("o/r", issues))
        self.sync()
        self.world(("o/r", []))
        for n, reason in ((1, "not_planned"), (2, "duplicate"), (3, None)):
            self.e.gh.world["rest_issues"]["o/r#%d" % n] = rest_issue("o/r", n, "closed", reason, "T%d" % n)
        self.e.gh.save()
        self.sync()
        self.assertEqual([self.plane.group("GH", "o/r#%d" % n) for n in (1, 2, 3)], ["cancelled", "cancelled", "completed"])
        self.assertEqual(self.e.last()["counts"]["cancelled"], 2)

    def test_a_vanished_issue_stays_open_is_labelled_and_commented_once_and_comes_back_clean(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.world(("o/r", []))   # no rest answer: 404
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "o/r#1"), "backlog")
        self.assertIn("upstream-vanished", self.plane.label_names("GH", "o/r#1"))
        self.assertEqual(len(self.plane.projects["GH"].comments), 1)
        self.sync()
        self.assertEqual(len(self.plane.projects["GH"].comments), 1, "not repeated")
        code, report = self.check()
        self.assertEqual((code, report["drift"]["vanished_open"]), (0, 1))
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.assertNotIn("upstream-vanished", self.plane.label_names("GH", "o/r#1"))
        self.assertEqual(self.e.last()["counts"]["unvanished"], 1)

    def test_an_archived_repo_is_out_of_scope_with_one_repo_lookup_and_no_per_issue_calls(self):
        self.world(("o/old", [gh_issue(n, "T%d" % n, repo="o/old") for n in range(1, 6)]))
        self.sync()
        self.world(("o/other", []))
        self.e.gh.world["repo_info"]["o/old"] = {"full_name": "o/old", "archived": True, "fork": False}
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual([p for p in self.gh_paths() if p.startswith("repos/o/old")], ["repos/o/old"])
        self.assertTrue(all("upstream-out-of-scope" in self.plane.label_names("GH", "o/old#%d" % n) for n in range(1, 6)))
        code, report = self.check()
        self.assertEqual((code, report["drift"]["out_of_scope_open"]), (0, 5))
        self.assertEqual(len(self.plane.projects["GH"].comments), 5)
        self.sync()
        self.assertEqual(len(self.plane.projects["GH"].comments), 5, "one comment each, not repeated")

    def test_a_label_this_account_may_not_create_is_left_out_and_named_in_the_log_and_the_rest_goes_through(self):
        self.world(("o/r", [gh_issue(1, "One", labels=("known",)), gh_issue(3, "Three", labels=("second",))]))
        self.sync()
        self.plane.no_new_labels = True
        self.world(("o/r", [gh_issue(1, "One changed", labels=("second", "fresh")), gh_issue(2, "Two", labels=("fresh",)), gh_issue(3, "Three", labels=("second",))]))
        self.plane.requests.clear()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.by_key("GH", "o/r#1")["name"], "One changed")
        self.assertEqual(self.plane.label_names("GH", "o/r#1"), {"src:github", "gh:second"}, "the old one off, the new known one on")
        self.assertEqual(self.plane.label_names("GH", "o/r#2"), {"src:github"})
        self.assertEqual(self.e.last()["labels_left_out"], ["gh:fresh"])
        self.assertEqual(sum(1 for q in self.plane.requests if q[0] == "POST" and "/labels/" in q[1]), 1, "asked once per run, not once per item")
        self.plane.requests.clear()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual([q for q in self.plane.requests if q[0] != "GET"], [], "a left-out label does not make the item look changed")
        self.assertEqual(self.e.last()["labels_left_out"], ["gh:fresh"], "named in every run while it is missing")
        self.assertEqual(self.check()[0], 0)
        self.plane.set_group("GH", "o/r#2", "completed")
        self.plane.requests.clear()
        self.plane.projects["GH"].labels.append({"id": "lb-fresh", "name": "gh:fresh"})
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual([q for q in self.plane.requests if q[0] != "GET"], [], "what the owner wrote or closed on the ticket is not touched for a label")
        self.assertEqual(self.plane.group("GH", "o/r#2"), "completed")
        self.assertNotIn("labels_left_out", self.e.last())
        self.world(("o/r", [gh_issue(1, "One again", labels=("second", "fresh"))]))
        self.sync()
        self.assertIn("gh:fresh", self.plane.label_names("GH", "o/r#1"), "it joins with the next change of the issue")

    def test_without_its_label_a_flag_posts_no_comment_that_would_come_again_each_run(self):
        self.world(("o/gone", [gh_issue(1, "One", repo="o/gone")]), ("o/r", []))
        self.sync()
        self.plane.no_new_labels = True
        self.world(("o/r", []))
        before = json.dumps(self.plane.by_key("GH", "o/gone#1"), sort_keys=True)
        for _ in range(2):
            self.assertEqual(self.sync()[0], 0)
            row = self.e.last()
            self.assertEqual((row["labels_left_out"], row["counts"]["warnings"], row["counts"]["vanished"]), (["upstream-vanished"], 1, 0))
            self.assertEqual(json.dumps(self.plane.by_key("GH", "o/gone#1"), sort_keys=True), before, "the whole ticket stays as it is")
        self.assertEqual(self.plane.projects["GH"].comments, [])

    def test_flagging_an_item_never_duplicates_the_owners_own_label_ids(self):
        self.world(("o/gone", [gh_issue(1, "One", repo="o/gone")]))
        self.sync()
        project = self.plane.projects["GH"]
        project.labels.append({"id": "lb-mine", "name": "mine"})
        self.plane.by_key("GH", "o/gone#1")["labels"].append("lb-mine")
        self.world(("o/other", []))
        self.e.gh.world["repo_info"]["o/gone"] = {"full_name": "o/gone", "archived": True, "fork": False}
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        labels = self.plane.by_key("GH", "o/gone#1")["labels"]
        self.assertEqual(len(labels), len(set(labels)), labels)
        self.assertIn("lb-mine", labels)
        self.assertIn("upstream-out-of-scope", self.plane.label_names("GH", "o/gone#1"))

    def test_a_transfer_to_a_repo_outside_the_scope_is_out_of_scope_not_a_rekey(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.world(("o/r", []))
        self.e.gh.world["rest_issues"]["o/r#1"] = rest_issue("elsewhere/x", 4, "open", None, "One")
        self.e.gh.save()
        self.sync()
        self.assertIsNotNone(self.plane.by_key("GH", "o/r#1"))
        self.assertIn("upstream-out-of-scope", self.plane.label_names("GH", "o/r#1"))

    def test_a_renamed_repo_costs_one_lookup_rekeys_in_place_creates_nothing_and_keeps_owner_state(self):
        old = [gh_issue(n, "T%d" % n, repo="o/old") for n in range(1, 21)]
        self.world(("o/old", old))
        self.sync()
        for n in (3, 4, 5):
            self.plane.set_group("GH", "o/old#%d" % n, "completed")   # the owner closed these in Plane
        markers = {n: model.read_marker(self.plane.by_key("GH", "o/old#%d" % n)["description_html"]) for n in range(1, 21)}
        count = len(self.plane.issues("GH"))
        self.world(("o/new", [gh_issue(n, "T%d" % n, repo="o/new") for n in range(1, 21)]))
        self.e.gh.world["repo_info"]["o/old"] = {"full_name": "o/new", "archived": False, "fork": False}
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.issues("GH")), count, "no duplicates")
        self.assertEqual([p for p in self.gh_paths() if p.startswith("repos/o/old")], ["repos/o/old"], "one repo lookup, no per-item lookup")
        self.assertEqual(self.e.last()["counts"]["rekeyed"], 20)
        self.assertEqual(self.e.last()["counts"]["created"], 0)
        for n in range(1, 21):
            item = self.plane.by_key("GH", "o/new#%d" % n)
            self.assertIsNotNone(item)
            self.assertEqual(model.read_marker(item["description_html"]), markers[n], "the marker is kept by a re-key")
            self.assertIn("o/new/issues/%d" % n, item["description_html"])
        self.assertEqual({self.plane.group("GH", "o/new#%d" % n) for n in (3, 4, 5)}, {"completed"}, "a re-key never reopens a Done item")
        for n in range(1, 21):
            self.assertNotIn("upstream-vanished", self.plane.label_names("GH", "o/new#%d" % n), "the open list holds it under the new name: it is not vanished")
        self.assertEqual(self.plane.projects["GH"].comments, [], "no vanished comment")
        self.assertEqual([p for p in self.gh_paths() if p.startswith("repos/o/new/issues")], [], "no per-issue call for an issue the open list holds")
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.e.last()["counts"]["rekeyed"], 0)

    def test_an_open_item_in_a_repo_renamed_out_of_the_scope_is_flagged_where_it_is_and_never_rekeyed(self):
        self.world(("o/old", [gh_issue(1, "T1", repo="o/old")]))
        self.sync()
        self.world(("o/other", []))
        self.e.gh.world["repo_info"]["o/old"] = {"full_name": "elsewhere/x", "archived": False, "fork": False}
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertIsNotNone(self.plane.by_key("GH", "o/old#1"))
        self.assertIsNone(self.plane.by_key("GH", "elsewhere/x#1"))
        self.assertIn("upstream-out-of-scope", self.plane.label_names("GH", "o/old#1"))
        self.assertEqual(self.e.last()["counts"]["rekeyed"], 0)

    def test_a_done_item_in_a_renamed_repo_that_is_closed_upstream_is_rekeyed_without_a_lookup_or_a_create(self):
        self.world(("o/old", [gh_issue(1, "T1", repo="o/old")]))
        self.sync()
        self.plane.set_group("GH", "o/old#1", "completed")
        self.world(("o/new", []))   # the issue is closed upstream: not in the open list
        self.e.gh.world["repo_info"]["o/old"] = {"full_name": "o/new", "archived": False, "fork": False}
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertIsNotNone(self.plane.by_key("GH", "o/new#1"))
        self.assertEqual(len(self.plane.issues("GH")), 1)
        self.assertEqual(self.plane.group("GH", "o/new#1"), "completed")

    def test_an_in_scope_transfer_rekeys_before_it_creates(self):
        self.world(("o/a", [gh_issue(10, "T", repo="o/a")]), ("o/b", []))
        self.sync()
        self.world(("o/a", []), ("o/b", [gh_issue(5, "T", repo="o/b")]))
        self.e.gh.world["rest_issues"]["o/a#10"] = rest_issue("o/b", 5, "open", None, "T")
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.issues("GH")), 1)
        self.assertIsNotNone(self.plane.by_key("GH", "o/b#5"))
        self.assertEqual(self.e.last()["counts"]["created"], 0)

    def test_a_transfer_whose_new_key_already_has_a_mirror_cancels_the_old_one_with_a_comment(self):
        self.world(("o/a", [gh_issue(10, "T", repo="o/a")]), ("o/b", [gh_issue(5, "T", repo="o/b")]))
        self.sync()
        self.world(("o/a", []), ("o/b", [gh_issue(5, "T", repo="o/b")]))
        self.e.gh.world["rest_issues"]["o/a#10"] = rest_issue("o/b", 5, "open", None, "T")
        self.e.gh.save()
        self.sync()
        self.assertEqual(self.plane.group("GH", "o/a#10"), "cancelled")
        self.assertEqual(self.plane.group("GH", "o/b#5"), "backlog")
        self.assertEqual(len(self.plane.projects["GH"].comments), 1)

    def test_a_transfer_not_yet_rekeyed_reads_as_stale_drift_in_check(self):
        self.world(("o/a", [gh_issue(10, "T", repo="o/a")]), ("o/b", []))
        self.sync()
        self.world(("o/a", []), ("o/b", [gh_issue(5, "T", repo="o/b")]))
        self.e.gh.world["rest_issues"]["o/a#10"] = rest_issue("o/b", 5, "open", None, "T")
        self.e.gh.save()
        code, report = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(report["drift"]["stale"], 1)
        self.assertEqual(len(self.plane.issues("GH")), 1, "check wrote nothing")

    def test_more_than_100_issues_in_a_repo_50_repos_and_50_labels_are_read_in_full(self):
        big = [gh_issue(n, "T%d" % n, repo="o/big", labels=["l%d" % (n % 3)]) for n in range(1, 124)]
        big[4]["labels"] = ["label%d" % k for k in range(60)]
        repos = [("o/big", big)] + [("o/small%d" % k, [gh_issue(1, "S", repo="o/small%d" % k)]) for k in range(54)]
        self.world(*repos)
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.e.last()["counts"]["created"], 123 + 54)
        self.assertEqual(len([l for l in self.plane.label_names("GH", "o/big#5") if l.startswith("gh:label")]), 60)

    def test_an_incomplete_fetch_marks_nothing_and_exits_1(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.e.gh.world["fail"] = {"contains": "graphql", "code": 75}
        self.e.gh.save()
        writes = len(self.plane.writes())
        code, _, _ = self.sync()
        self.assertEqual(code, 1)
        self.assertEqual(self.e.last()["outcome"], "partial-fetch")
        self.assertEqual(len(self.plane.writes()), writes)

    def test_a_lookup_that_errors_ends_the_pass_partial_and_closes_nothing(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.world(("o/r", []))
        self.e.gh.world["fail"] = {"contains": "repos/o/r/issues/1", "status": 500}
        self.e.gh.save()
        writes = len(self.plane.writes())
        self.assertEqual(self.sync()[0], 1)
        self.assertEqual(self.e.last()["outcome"], "partial-fetch")
        self.assertEqual(len(self.plane.writes()), writes)
        self.assertEqual(self.plane.group("GH", "o/r#1"), "backlog")

    def test_dry_run_writes_nothing_to_plane(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        code, out, _ = self.sync("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.plane.writes(), [])
        self.assertEqual(self.e.last()["counts"]["created"], 1)
        self.assertTrue(self.e.last()["dry_run"])

    def test_a_missing_destination_project_stops_with_zero_writes(self):
        self.e.close()
        self.e = Env(plane=FakePlane(idents=("AGENT",)))
        self.addCleanup(self.e.close)
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        code, out, err = self.sync()
        self.assertEqual(code, 1)
        self.assertEqual(self.e.last()["error_class"], "project-missing")
        self.assertEqual(self.plane.writes(), [])

    def test_pull_requests_do_not_appear_because_the_query_lists_issues_only(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        graphql = [c[3] for c in self.e.gh.calls() if c[:2] == ["api", "graphql"]]
        self.assertTrue(graphql and all("pullRequests" not in q for q in graphql))

    def test_a_long_title_is_cut_to_the_plane_name_limit(self):
        self.world(("o/r", [gh_issue(1, "x" * 400, repo="o/r")]))
        self.sync()
        self.assertEqual(len(self.plane.by_key("GH", "o/r#1")["name"]), 255)
        self.sync()
        self.assertEqual(self.e.last()["counts"]["unchanged"], 1)


class DraftTest(Base):
    def project(self, items):
        return {"id": "PVT_1", "title": "Board", "url": "https://github.com/users/o/projects/1", "items": items}

    def draft(self, item_id, title="D", archived=False):
        return {"id": item_id, "isArchived": archived, "type": "DRAFT_ISSUE", "content": {"__typename": "DraftIssue", "title": title, "body": "db",
                                                                                         "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-02T00:00:00Z"}}

    def test_drafts_are_mirrored_archived_ones_go_done_and_deleted_ones_vanish(self):
        self.world(("o/r", []))
        self.e.gh.world["projects"] = [self.project([self.draft("PVTI_1", "Keep"), self.draft("PVTI_2", "Gone soon")])]
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.issues("GH")), 2)
        self.assertIsNotNone(self.plane.by_key("GH", "PVT_1:PVTI_1", "github-project-draft"))
        self.e.gh.world["projects"] = [self.project([self.draft("PVTI_1", "Keep", archived=True)])]
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "PVT_1:PVTI_1", "github-project-draft"), "completed")
        self.assertIn("project-archived", self.plane.label_names("GH", "PVT_1:PVTI_1", "github-project-draft"))
        self.assertEqual(self.plane.group("GH", "PVT_1:PVTI_2", "github-project-draft"), "backlog")
        self.assertIn("upstream-vanished", self.plane.label_names("GH", "PVT_1:PVTI_2", "github-project-draft"))

    def test_an_already_archived_draft_is_created_done_and_a_stuck_open_one_is_closed_on_the_next_run(self):
        self.world(("o/r", []))
        self.e.gh.world["projects"] = [self.project([self.draft("PVTI_9", "Old", archived=True)])]
        self.e.gh.save()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "PVT_1:PVTI_9", "github-project-draft"), "completed")
        self.assertIn("project-archived", self.plane.label_names("GH", "PVT_1:PVTI_9", "github-project-draft"))
        # an item an earlier version created Open with the closed marker already written is closed, not left as unchanged
        self.plane.set_group("GH", "PVT_1:PVTI_9", "backlog", "github-project-draft")
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.plane.group("GH", "PVT_1:PVTI_9", "github-project-draft"), "completed")
        writes = len(self.plane.writes())
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), writes, "settled: a further run writes nothing")

    def test_a_draft_converted_to_an_issue_is_rekeyed_in_place(self):
        self.world(("o/r", []))
        self.e.gh.world["projects"] = [self.project([self.draft("PVTI_1")])]
        self.e.gh.save()
        self.sync()
        converted = {"id": "PVTI_1", "isArchived": False, "type": "ISSUE", "content": {"__typename": "Issue", "number": 9, "url": "https://github.com/o/r/issues/9",
                                                                                      "repository": {"nameWithOwner": "o/r"}}}
        self.world(("o/r", [gh_issue(9, "D", "db", repo="o/r")]))
        self.e.gh.world["projects"] = [self.project([converted])]
        self.e.gh.save()
        self.sync()
        self.assertEqual(len(self.plane.issues("GH")), 1)
        item = self.plane.issues("GH")[0]
        self.assertEqual((item["external_source"], item["external_id"]), ("github", "o/r#9"))

    def test_a_draft_converted_to_an_issue_that_already_has_a_mirror_is_retired_with_a_comment(self):
        self.world(("o/r", [gh_issue(9, "D", "db", repo="o/r")]))
        self.e.gh.world["projects"] = [self.project([self.draft("PVTI_1")])]
        self.e.gh.save()
        self.sync()
        converted = {"id": "PVTI_1", "isArchived": False, "type": "ISSUE", "content": {"__typename": "Issue", "number": 9, "url": "https://github.com/o/r/issues/9",
                                                                                      "repository": {"nameWithOwner": "o/r"}}}
        self.e.gh.world["projects"] = [self.project([converted])]
        self.e.gh.save()
        self.sync()
        self.assertEqual(self.plane.group("GH", "PVT_1:PVTI_1", "github-project-draft"), "completed")
        self.assertEqual(len(self.plane.projects["GH"].comments), 1)

    def test_a_token_without_the_project_scope_skips_drafts_and_names_it(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.e.gh.world["projects_scope_error"] = True
        self.e.gh.save()
        code, out, _ = self.sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.e.last()["skipped"], ["github-drafts:no-scope"])
        self.assertIn("github-drafts:no-scope", out)


class HiddenItemTest(Base):
    def test_an_owner_archived_mirror_in_a_list_that_omits_archived_is_neither_recreated_nor_drift_inside_all(self):
        self.e.close()
        self.e = Env(plane=FakePlane(hidden_mode=True))
        self.addCleanup(self.e.close)
        self.world(("o/r", [gh_issue(1, "One", repo="o/r"), gh_issue(2, "Two", repo="o/r")]))
        self.sync()
        self.plane.by_key("GH", "o/r#1")["archived_at"] = "2026-12-01T00:00:00Z"   # the owner archived it
        code, out, _ = self.e.run("all", "--sources", "github")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.plane.issues("GH")), 2, "not recreated")
        self.assertEqual(self.e.last()["counts"]["plane_hidden"], 1)
        self.assertEqual(self.e.last()["drift"]["plane_hidden"], 1)
        self.assertEqual(self.e.last()["drift"]["missing_open"], 0)

    def test_a_standalone_check_tells_an_archived_mirror_from_a_missing_one_by_a_read_only_lookup(self):
        self.e.close()
        self.e = Env(plane=FakePlane(hidden_mode=True))
        self.addCleanup(self.e.close)
        self.world(("o/r", [gh_issue(1, "One", repo="o/r"), gh_issue(2, "Two", repo="o/r")]))
        self.sync()
        self.plane.by_key("GH", "o/r#1")["archived_at"] = "2026-12-01T00:00:00Z"   # the owner archived it: the list hides it
        self.plane.projects["GH"].issues.remove(self.plane.by_key("GH", "o/r#2"))   # a mirror that is really gone
        writes = len(self.plane.writes())
        mark = len(self.plane.requests)
        code, report = self.check()
        self.assertEqual((code, report["drift"]["plane_hidden"], report["drift"]["missing_open"], report["keys"]["missing_open"]), (1, 1, 1, ["o/r#2"]))
        lookups = [r for r in self.plane.requests[mark:] if "external_id=" in r[1]]
        self.assertEqual([r[0] for r in lookups], ["GET", "GET"], "one GET lookup per missing key")
        self.assertEqual(len(self.plane.writes()), writes, "the check never writes")

    def test_a_standalone_check_with_only_an_archived_mirror_is_clean(self):
        self.e.close()
        self.e = Env(plane=FakePlane(hidden_mode=True))
        self.addCleanup(self.e.close)
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.plane.by_key("GH", "o/r#1")["archived_at"] = "2026-12-01T00:00:00Z"
        code, report = self.check()
        self.assertEqual((code, report["drift"]["plane_hidden"], report["drift"]["missing_open"]), (0, 1, 0))

    def test_a_standalone_check_makes_at_most_fifty_archive_lookups(self):
        self.world(("o/r", [gh_issue(n, "T%d" % n, repo="o/r") for n in range(1, 53)]))
        self.sync()
        self.plane.projects["GH"].issues.clear()
        mark = len(self.plane.requests)
        code, report = self.check()
        self.assertEqual((code, report["drift"]["missing_open"]), (1, 52), "all stay missing: none is archived")
        self.assertEqual(len([r for r in self.plane.requests[mark:] if "external_id=" in r[1]]), 50, "the cap keeps a first import from being walked item by item")

    def test_a_list_that_includes_archived_items_leaves_the_archived_mirror_alone_and_reports_it(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.plane.by_key("GH", "o/r#1")["archived_at"] = "2026-12-01T00:00:00Z"
        writes = len(self.plane.writes())
        self.world(("o/r", [gh_issue(1, "One edited", repo="o/r")]))
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(len(self.plane.writes()), writes, "never unarchived, never edited")
        code, report = self.check()
        self.assertEqual((code, report["drift"]["plane_hidden"]), (0, 1))

    def test_a_deleted_item_whose_key_is_blocked_is_hidden_not_recreated_and_not_drift(self):
        self.e.close()
        self.e = Env(plane=FakePlane(hidden_mode=True))
        self.addCleanup(self.e.close)
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        # Plane deleted the item but still holds the key: the list omits it and a create answers 409 (the same as archived)
        self.plane.by_key("GH", "o/r#1")["archived_at"] = "deleted"
        code, out, _ = self.e.run("all", "--sources", "github")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.e.last()["drift"]["plane_hidden"], 1)


class CheckTest(Base):
    def test_an_item_created_after_the_check_started_is_ignored_new_not_missing(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.world(("o/r", [gh_issue(1, "One", repo="o/r"), gh_issue(2, "Two", repo="o/r", created="2999-01-01T00:00:00Z")]))
        code, report = self.check()
        self.assertEqual(code, 0)
        self.assertEqual((report["drift"]["ignored_new"], report["drift"]["missing_open"]), (1, 0))
        self.assertEqual(report["keys"]["ignored_new"], ["o/r#2"])

    def test_an_item_edited_after_the_check_started_is_changed_during_run_not_stale(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.sync()
        self.world(("o/r", [gh_issue(1, "One edited", repo="o/r", updated="2999-01-01T00:00:00Z")]))
        code, report = self.check()
        self.assertEqual(code, 0)
        self.assertEqual((report["drift"]["changed_during_run"], report["drift"]["stale"]), (1, 0))
        self.world(("o/r", [gh_issue(1, "One edited", repo="o/r")]))   # an edit that is not recent is real drift
        code, report = self.check()
        self.assertEqual((code, report["drift"]["stale"]), (1, 1))

    def test_a_standalone_check_takes_its_start_time_before_it_reads_anything(self):
        import os
        import plane_sync_cli as cli
        import plane_sync_runlog as runlog
        from unittest import mock
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        order = []
        real_fetch, real_now = cli.GitHub.fetch, runlog.utc_now

        def fetch(adapter):
            order.append("fetch")
            return real_fetch(adapter)

        def now():
            order.append("now")
            return real_now()

        with mock.patch.dict(os.environ, self.e.env()), mock.patch.object(cli.GitHub, "fetch", fetch), mock.patch.object(runlog, "utc_now", now):
            cli.run_check(["github"], cli.Run(False, cli.CLOCK).plane())
        self.assertIn("fetch", order)
        self.assertLess(order.index("now"), order.index("fetch"))

    def test_check_finds_a_deleted_mirror_and_a_sync_repairs_it(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r"), gh_issue(2, "Two", repo="o/r")]))
        self.sync()
        self.plane.projects["GH"].issues.remove(self.plane.by_key("GH", "o/r#2"))
        code, report = self.check()
        self.assertEqual((code, report["drift"]["missing_open"], report["keys"]["missing_open"]), (1, 1, ["o/r#2"]))
        self.assertEqual(self.e.last()["error_class"], "drift")
        self.sync()
        self.assertEqual(self.check()[0], 0)

    def test_check_names_what_it_did_not_read(self):
        self.world(("o/r", []))
        code, report = self.check()
        self.assertEqual(report["covered"], ["github"])
        self.assertEqual(report["skipped"], ["ticktick:not-configured"])
        code, out, _ = self.e.run("check")
        self.assertIn("skipped: ticktick:not-configured", out)

    def test_an_incomplete_fetch_makes_check_exit_3_never_a_clean_zero(self):
        self.world(("o/r", []))
        self.e.gh.world["fail"] = {"contains": "graphql", "code": 75}
        self.e.gh.save()
        code, report = self.check()
        self.assertEqual(code, 3)
        self.assertEqual(report["outcome"], "partial-fetch")

    def test_check_never_takes_the_lock_and_never_writes(self):
        self.world(("o/r", [gh_issue(1, "One", repo="o/r")]))
        self.check()
        self.assertEqual(self.plane.writes(), [])

    def test_check_dry_run_is_not_a_flag(self):
        code, out, err = self.e.run("check", "--dry-run")
        self.assertEqual(code, 2)
        self.assertEqual(self.e.last()["outcome"], "refused")

    def test_check_with_unknown_sources_is_refused(self):
        code, out, err = self.e.run("check", "--sources", "github,nope")
        self.assertEqual(code, 2)
        self.assertEqual(self.e.last()["outcome"], "refused")


if __name__ == "__main__":
    unittest.main(verbosity=2)

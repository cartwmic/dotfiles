"""fleet-view (dot_local/bin/executable_fleet-view): one short list of what is moving in T3 Code, read from T3 when asked.

Run the real script with a private SQLite database, action log, open-items command and clock.
The general check-in also runs the real open-items against scripted workflow and decision replies.

Run directly: python3 tests/fleet-view/test_fleet_view.py
"""
import json
import os
import re
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlite_fixture import add_thread, add_wait, add_workflow, make_db, pr_obj

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402

SCRIPT = ROOT / "dot_local/bin/executable_fleet-view"
fleet_view = SimpleNamespace(**runpy.run_path(str(SCRIPT)))
REAL_OPEN_ITEMS = ROOT / "dot_local/bin/executable_open-items"
NOW = "2026-12-08T20:00:00Z"
COORDINATOR = "mcp:coordinator"
SHA = "d" * 40

FAKE_OPEN_ITEMS = """#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_OI_CALLS"], "a") as calls:
    calls.write(json.dumps(argv) + "\\n")
mode = "match" if "--match" in argv else ("measures" if "--measures" in argv else "json")
if mode == "match":
    sys.stdin.read()
spec = json.load(open(os.environ["FAKE_OI_CONFIG"]))[mode]
sys.stdout.write(spec.get("stdout", ""))
sys.stderr.write(spec.get("stderr", ""))
sys.exit(spec.get("exit", 0))
"""

ZERO_MEASURES = json.dumps({"primary": {"missed": [], "missed_count": 0, "max_age_h": 0, "no_row": 0, "table_missing": False, "status_unknown": 0},
                            "duplicates": 0, "unmapped": {"log_rows": 0, "open_gates_without_row": 0}})


def gate_entry(run_id, name, title, mover="owner", asked="2026-12-08T18:00:00Z", links=(), recommendation=None, page=False, folded=()):
    """One open-items --json entry in its real shape: links at the top level, no data field."""
    return {"key": "%s:%s" % (run_id, name), "kind": "gate", "mover": mover, "pageBacked": page, "item": "%s:%s" % (run_id, name),
            "question": title, "choices": [], "links": [{"label": "L", "url": u} for u in links], "recommendation": recommendation,
            "also_recommended": [], "folded_cards": list(folded), "runId": run_id, "name": name, "askedAt": asked, "thread": None,
            "complete": True}


def card_entry(run_id, title, item, links=(), recommendation=None):
    return {"key": "%s:card" % run_id, "kind": "card", "mover": "card", "pageBacked": False, "item": item, "question": title, "choices": [],
            "links": [{"label": "L", "url": u} for u in links], "recommendation": recommendation, "also_recommended": [], "folded_cards": [],
            "runId": run_id, "name": "card", "askedAt": "2026-12-08T18:00:00Z", "thread": None, "complete": True}


def item(kind, key, run_id, first_seen, **over):
    """An open-items.json item in the v1 shape; `over` sets any field."""
    row = {"kind": kind, "key": key, "runId": run_id, "workflow": None, "detail": "", "firstSeen": first_seen, "lastStep": "seen",
           "lastStepAt": first_seen, "toldPauseCount": 0, "owner": "coordinator", "carded": False}
    row.update(over)
    return row


def keyed(*rows):
    return {row["key"]: row for row in rows}


class FleetFormatting(unittest.TestCase):
    def test_a_run_detail_cut_never_lands_inside_a_link(self):
        url = "https://example.org/a/long/path/that/crosses/the/cut"
        for detail, expected in (("w " * 30 + url + " and more words after it", ("w " * 30).strip() + "…"),
                                 ("see " + url + " now", "see " + url + " now")):
            with self.subTest(detail=detail):
                run = {"runId": "r1", "workflow": "change", "title": "change Build", "status": "running", "detail": detail}
                self.assertEqual(fleet_view.run_line(run, {}), "Build: " + expected)

    def test_a_last_message_longer_than_160_characters_prints_whole_with_no_ellipsis(self):
        words = "Merged the slice and proved it on the live stack. Next comes the check-in. " * 3
        self.assertEqual(fleet_view.lead_quote(words), words.strip())

    def test_a_quote_past_800_characters_ends_at_a_sentence_with_more_in_the_thread(self):
        sentences = ["Sentence %02d ends here." % n for n in range(1, 200)]
        self.assertEqual(fleet_view.lead_quote(" ".join(sentences)),
                         " ".join(sentences[:34]) + " (more in the thread)")

    def test_a_quote_past_800_characters_never_splits_a_link_or_a_word(self):
        text = "word " * 150 + "https://example.org/" + "p" * 120 + " and the tail is here."
        self.assertEqual(fleet_view.lead_quote(text), " ".join(["word"] * 150) + " (more in the thread)")
        huge = "https://example.org/" + "q" * 900
        self.assertEqual(fleet_view.lead_quote(huge), huge)

    def test_a_cut_never_lands_inside_a_markdown_link_label(self):
        text = "x " * 385 + "See [the fix. it here and more words](http://a.b) " + "y " * 100
        self.assertEqual(fleet_view.lead_quote(text), "x " * 385 + "See (more in the thread)")

    def test_a_first_word_over_800_characters_is_cut_at_the_next_space(self):
        text = "w" * 900 + " " + "tail words " * 50
        self.assertEqual(fleet_view.lead_quote(text), "w" * 900 + " (more in the thread)")

    def test_a_later_paragraph_is_never_dropped_without_a_marker(self):
        self.assertEqual(fleet_view.lead_quote("First paragraph.\n\nSecond paragraph with the detail."),
                         "First paragraph. (more in the thread)")
        self.assertEqual(fleet_view.lead_quote("Only paragraph."), "Only paragraph.")

    def test_an_idle_lead_with_no_reason_says_so_only_after_an_hour(self):
        now = fleet_view.fs.parse_time(NOW)
        self.assertEqual(fleet_view.idle_reason({"updatedAt": "2026-12-08T19:00:00Z"}, "Stopped.", now), "")
        old = {"updatedAt": "2026-12-08T18:30:00Z"}
        self.assertEqual(fleet_view.idle_reason(old, "Stopped.", now), "no idle reason given")
        lowercase = "idle: waiting on Kelsey"
        self.assertEqual(fleet_view.idle_reason(old, lowercase, now), "no idle reason given")
        self.assertEqual(fleet_view.lead_quote(lowercase), lowercase)

    def test_a_working_lead_or_one_waiting_on_a_helper_shows_no_reason(self):
        now = fleet_view.fs.parse_time(NOW)
        for fields in ({"status": "running"}, {"pendingBackgroundTasks": [{"taskId": "t", "kind": "agent"}]}):
            thread = {"updatedAt": "2026-12-08T10:00:00Z", **fields}
            self.assertEqual(fleet_view.idle_reason(thread, "Building.\nIdle: should not show", now), "")
            self.assertEqual(fleet_view.lead_quote("Building.\nIdle: should not show"), "Building.")


class FleetCounts(unittest.TestCase):
    """build() on records in memory: no database, no files, no process."""

    def data(self, **fields):
        return {"threads": [], "closed_leads": [], "other_threads": {}, "active_runs": [], "run_threads": {}, "questions": [], "changes_ended": [],
                "decisions_ended": [], "coordinator": COORDINATOR, "leads_outside_hq": 0, "actions": {"merged": [], "refused": [], "latest_refusal": {}, "ignored": 0},
                "gate_read": {"entries": [], "folds": {}, "json_error": None, "table_missing": False, "table_path": ""}, **fields}

    def lead(self, tid, hours, parked=False):
        at = fleet_view.fs.parse_time(NOW) - timedelta(hours=hours)
        return {"threadId": tid, "title": tid, "updatedAt": at.isoformat(), "parked": parked}

    def build(self, show_all=False, **fields):
        return fleet_view.build(self.data(**fields), fleet_view.fs.parse_time(NOW), show_all=show_all)

    def test_active_in_the_last_day_means_updated_in_it_or_a_run_reporting_and_a_decision_card_is_not_a_run(self):
        leads = [self.lead("fresh", 1), self.lead("day-old", 24), self.lead("busy", 30), self.lead("asking", 30), self.lead("quiet", 49)]
        runs = [{"runId": "r1", "workflow": "change", "title": "change a", "status": "running"},
                {"runId": "r2", "workflow": "decision", "title": "decision b", "status": "waiting"}]
        text, counts = self.build(threads=leads, active_runs=runs, run_threads={"r1": "busy", "r2": "asking"})
        self.assertIn("**Open (5 leads, 3 active in the last day)**", text)
        self.assertEqual((counts["open"], counts["open_idle_48h"], counts["parked_count"], counts["coordinator_runs"]), (5, 1, 0, 0))

    def test_parked_leads_fold_into_one_line_with_the_oldest_age_until_all_is_asked(self):
        leads = [self.lead("fresh", 1), self.lead("parked-a", 72, True), self.lead("parked-b", 48, True)]
        folded, counts = self.build(threads=leads)
        self.assertIn("- Parked (>24h idle): 2 leads — oldest 3d; run `fleet-view --all` to list", folded)
        self.assertNotIn("parked-a", folded)
        self.assertEqual((counts["parked_ids"], counts["parked_oldest_s"]), (["parked-b", "parked-a"], 259200))
        expanded, same = self.build(threads=leads, show_all=True)
        self.assertNotIn("Parked (", expanded)
        self.assertTrue("parked-a" in expanded and "parked-b" in expanded)
        self.assertEqual(same, counts)


class FleetCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "statev2.sqlite"
        self.con = make_db(self.db)
        self.addCleanup(self.con.close)
        (self.dir / "environment-id").write_text("env-test\n")
        self.state = self.dir / "agent-ops"
        (self.state / "change-runs").mkdir(parents=True)
        (self.state / "coordinator-thread-id").write_text(COORDINATOR + "\n", encoding="utf-8")
        self.log = self.dir / "fleet.jsonl"
        self.oi_bin = self.dir / "open-items"
        self.oi_bin.write_text(FAKE_OPEN_ITEMS, encoding="utf-8")
        self.oi_bin.chmod(self.oi_bin.stat().st_mode | stat.S_IXUSR)
        self.oi_calls = self.dir / "oi-calls.jsonl"
        self.oi = {"json": {"exit": 0, "stdout": "[]"}, "measures": {"exit": 0, "stdout": ZERO_MEASURES}, "match": {"exit": 1}}

    def oi_calls_made(self):
        return [json.loads(line) for line in self.oi_calls.read_text(encoding="utf-8").splitlines()] if self.oi_calls.exists() else []

    def add_questions(self, questions):
        for question in questions:
            add_wait(self.con, **question)

    def env(self, **extra):
        self.con.commit()
        (self.dir / "oi.json").write_text(json.dumps(self.oi), encoding="utf-8")
        env = dict(os.environ, AGENT_COORDINATOR_THREAD_ID="", FLEET_VIEW_T3_DB=str(self.db), FLEET_VIEW_STATE=str(self.state), FLEET_VIEW_LOG=str(self.log),
                   FLEET_VIEW_NOW=NOW, FLEET_VIEW_COORDINATOR_DIR=str(self.dir), TZ="UTC",
                   FLEET_VIEW_HQ_ROOT="/home/u/.local/share/coordinator-workspace",
                   FLEET_VIEW_OPEN_ITEMS=str(self.oi_bin), FAKE_OI_CONFIG=str(self.dir / "oi.json"), FAKE_OI_CALLS=str(self.oi_calls),
                   GATE_MOVERS_PATH=str(self.dir / "gate-movers.json"))
        env.update(extra)
        return env

    def view(self, *args, env_extra=None):
        return inproc.run(SCRIPT, *args, env=self.env(**(env_extra or {})), isolated=False)

    def rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def section(self, out, heading):
        """The lines under one bold heading, up to the next blank line."""
        lines = out.splitlines()
        at = next(n for n, line in enumerate(lines) if line.startswith("**" + heading))
        end = next((n for n in range(at, len(lines)) if not lines[n]), len(lines))
        return lines[at:end]

    def add_thread(self, tid, title, msg, *, project="hq", updated_at="2026-12-08T19:55:00Z",
                   created_at="2026-12-07T20:00:00Z", **fields):
        add_thread(self.con, tid, "p-" + project, title, "codex", updated_at, created_at=created_at, msg=msg, **fields)

    def add_run(self, rid, workflow, name, *, status="waiting", started_at="2026-12-08T18:00:00Z", plane=None, **fields):
        add_workflow(self.con, rid, workflow, workflow + " " + name, status, started_at, **fields)
        if plane:
            (self.state / "change-runs" / (rid + ".json")).write_text(json.dumps({"claim": {"key": plane}}))

    def write_items(self, rows=None, raw=None):
        """open-items.json: the v1 document holding `rows` (items by key), or `raw` (bytes) exactly as given."""
        if raw is None:
            raw = json.dumps({"version": 1, "updatedAt": NOW, "items": rows}).encode()
        (self.state / "open-items.json").write_bytes(raw)


class FleetView(FleetCase):
    def full_picture(self):
        prs = [pr_obj("o/r", 1600), pr_obj("o/r", 1590, "merged"), pr_obj("o/r", 1601)]
        self.add_thread("mcp:lead-a", "Garden dotfiles", "Planning the next slice. " + "x" * 300, openPullRequestCount=2, prs=prs)
        self.add_thread("mcp:lead-b", "Readarr [leftovers]", "Waiting on the import.", run_status="waiting", updated_at="2026-12-08T19:00:00Z")
        self.add_thread("mcp:lead-old", "Old upgrade", "never quoted", updated_at="2026-12-05T20:00:00Z")
        self.add_thread("mcp:lead-old-busy", "Old but building", "Run is going.", updated_at="2026-12-06T19:00:00Z")
        self.add_thread("mcp:lead-s", "Scratch lead", "Working.", project="scratch", run_status="running")
        self.add_thread("mcp:lead-done", "Decision inbox", "Merged and proven live.", settled_at="2026-12-08T10:00:00Z")
        self.add_thread("mcp:lead-long-done", "Closed last week", "old close", settled_at="2026-12-01T10:00:00Z")
        self.add_thread("mcp:child", "A helper", "helper words", parent="mcp:lead-a")
        self.add_thread("workflow:step", "steward-obligations", "steward words", created_by="system")
        self.add_thread("mcp:planner", "A planner", "planner words", parent="mcp:lead-a")
        self.add_run("r-lead", "change", "gard-close-cites", detail="agent implement", reports_to="mcp:lead-a", plane="AGENT-7")
        self.add_run("r-old", "change", "old-build", detail="agent verify", reports_to="mcp:lead-old-busy")
        self.add_run("r-coord", "change", "qmd-slim", detail="agent diff-review", reports_to=COORDINATOR, plane="AGENT-158")
        self.add_run("r-stuck", "change", "kernel-c", status="paused", detail="revise-plan-r1: the agent's turn was stopped", reports_to=COORDINATOR)
        self.add_run("r-else", "vouch", "bench", status="running", detail="reader facts", reports_to="mcp:planner")
        self.add_run("r-gate", "change", "ci-under-120", detail="repair-stop-gaps-r5", reports_to=COORDINATOR)
        self.add_run("r-dec", "decision", "proof-b")
        receipts = [json.dumps({"ts": "2026-12-08T1%d:00:00Z" % n, "action": "land", "stage": "result",
                                "outcome": "merged", "change_id": f"m{n}", "repo": "o/r", "prs": [160 + n], "merge_sha": SHA})
                    for n in range(7)]
        (self.dir / "actions.jsonl").write_text("\n".join(receipts) + "\n")
        for rid, status, outcome in (("built", "completed", "completed"), ("failed", "completed", "verify-failed"),
                                     ("cancelled", "cancelled", None)):
            self.add_run(rid, "change", rid, status=status, ended_at="2026-12-08T12:00:00Z", result={"outcome": outcome})
        questions = [
            {"runId": "r-gate", "name": "repair-stop-gaps-r5", "askedAt": "2026-12-08T17:00:00Z",
             "request": {"title": "The check-in still finds gaps after 4 fix rounds.", "links": [{"label": "Intent review", "url": "https://art.example/v/1"}]}},
            {"runId": "r-dec", "name": "decision", "askedAt": "2026-12-08T19:00:00Z",
             "request": {"title": "t", "kind": "decision", "data": {"decision": "Ship proof B?"}, "links": [{"label": "Pull [Request]", "url": "https://github.com/o/r/pull/9"}, {"label": "no url"}]}},
        ]
        self.add_questions(questions)
        # what open-items --json gives for the same two asks: the owner gate and the decision card, each once
        self.oi["json"] = {"exit": 0, "stdout": json.dumps([
            gate_entry("r-gate", "repair-stop-gaps-r5", "The check-in still finds gaps after 4 fix rounds.", links=["https://art.example/v/1"],
                       asked="2026-12-08T17:00:00Z"),
            card_entry("r-dec", "Ship proof B?", "item-dec", links=["https://github.com/o/r/pull/9"]),
        ])}
        self.oi["match"] = {"exit": 0, "stdout": json.dumps({"gate": None, "rule": None})}  # a card no gate folds onto

    def test_the_five_parts_come_in_order_and_each_shows_what_t3_holds(self):
        self.full_picture()
        done = self.view("--door", "main", "--all")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        out = done.stdout
        self.assertNotIn("…", out)
        heads = [line for line in out.splitlines() if line.startswith("**")]
        self.assertEqual([h.split("**")[1].split(" (")[0].rstrip(",") for h in heads],
                         ["What's moving", "Needs you", "Waiting", "Stuck", "Open", "Reporting to the Coordinator", "Reporting to another thread", "Closed, last 24 h"])
        self.assertTrue(heads[0].endswith("Tue 8 Dec, 20:00"), heads[0])

        # the owner gate and the decision card, each once; a paused run that reports to the Coordinator, two hours old, is waiting
        self.assertEqual(self.section(out, "Needs you"), [
            "**Needs you (2)**",
            "1. [r-gate:repair-stop-gaps-r5] The check-in still finds gaps after 4 fix rounds. — rec: none — https://art.example/v/1",
            "2. [card r-dec] Ship proof B? — rec: none — https://github.com/o/r/pull/9",
        ])
        self.assertEqual(self.section(out, "Waiting"), ["**Waiting (1)**", "- [r-stuck] waiting on Coordinator until Wed 9 Dec 06:00"])
        self.assertEqual(self.section(out, "Stuck"), ["**Stuck (0)**", "Nothing."])

        opened = self.section(out, "Open")
        self.assertEqual(opened[0], "**Open (5 leads, 4 active in the last day)**")
        # newest activity first; a lead and its link, its state, age and each open pull request as a link; the run that reports to it with its Plane key; its last words whole
        self.assertEqual(opened[1], "- [Garden dotfiles](t3-thread://v2/env-test/mcp:lead-a) — idle 5m, started 1d ago, "
                                    "open PRs [#1600](https://github.com/o/r/pull/1600), [#1601](https://github.com/o/r/pull/1601)")
        self.assertEqual(opened[2], "  ↳ gard-close-cites ([AGENT-7](https://plane.internal.cartwmic.com/personal/browse/AGENT-7/)): agent implement")
        self.assertEqual(opened[3], "  “Planning the next slice. " + "x" * 300 + "”")
        self.assertIn("- [Scratch lead](t3-thread://v2/env-test/mcp:lead-s) — working, started 1d ago", opened)
        # a title's square brackets cannot break the link
        self.assertIn("- [Readarr (leftovers)](t3-thread://v2/env-test/mcp:lead-b) — waiting, started 1d ago", opened)
        # a lead idle for over a day keeps its full entry while a run reports to it, and is one line when nothing does
        self.assertIn("  ↳ old-build: agent verify", opened)
        self.assertIn("  “Run is going.”", opened)
        self.assertEqual(opened[-1], "- [Old upgrade](t3-thread://v2/env-test/mcp:lead-old) — idle 3d — no idle reason given")
        self.assertNotIn("never quoted", out)
        # not workstreams: a helper thread, a workflow step's own thread, a planner subagent, a settled lead
        for absent in ("A helper", "steward-obligations", "- [A planner]", "- [Decision inbox] —"):
            self.assertNotIn(absent, "\n".join(opened))

        self.assertEqual(self.section(out, "Reporting to the Coordinator"), [
            "**Reporting to the Coordinator (3)**",
            "- qmd-slim ([AGENT-158](https://plane.internal.cartwmic.com/personal/browse/AGENT-158/)): agent diff-review",
            "- kernel-c: revise-plan-r1: the agent's turn was stopped",
            "- ci-under-120: repair-stop-gaps-r5",
        ])
        self.assertEqual(self.section(out, "Reporting to another thread"), ["**Reporting to another thread (1)**", "- bench: reader facts → [A planner](t3-thread://v2/env-test/mcp:planner)"])
        self.assertEqual(self.section(out, "Closed, last 24 h"), [
            "**Closed, last 24 h**",
            "1 lead closed · 7 merged · 0 refused · 1 built · 2 ended without finishing",
            "- [Decision inbox](t3-thread://v2/env-test/mcp:lead-done): “Merged and proven live.”",
            "- merged o/r [#166](https://github.com/o/r/pull/166) (`dddddddd`)",
            "- merged o/r [#165](https://github.com/o/r/pull/165) (`dddddddd`)",
            "- merged o/r [#164](https://github.com/o/r/pull/164) (`dddddddd`)",
            "- merged o/r [#163](https://github.com/o/r/pull/163) (`dddddddd`)",
            "- merged o/r [#162](https://github.com/o/r/pull/162) (`dddddddd`)",
        ])
        self.assertNotIn("Closed last week", out)

        (row,) = self.rows()
        self.assertEqual({k: row[k] for k in row if k not in ("utc", "id", "duration_ms", "db_ms", "card_item_duplicates") and not k.startswith("gate_")}, {
            "action": "fleet-view", "door": "main", "outcome": "ok", "source": "sqlite", "show_all": True, "needs_you": 2, "waiting": 1, "stuck": 0, "open": 5, "open_idle_48h": 2,
            "coordinator_runs": 3, "leads_outside_hq": 1, "parked_count": 1, "parked_oldest_s": 259200, "closed_24h": 1, "merged_24h": 7,
            "needs_you_above": False, "closed_ids": ["mcp:lead-done"],
            "open_ids": ["mcp:lead-a", "mcp:lead-s", "mcp:lead-b", "mcp:lead-old-busy", "mcp:lead-old"],
            "parked_ids": ["mcp:lead-old"], "refused_24h": 0, "ignored_24h": 0, "displayed_refusals": [],
            "displayed_merges": [{"change_id": f"m{n}", "run": "", "action": "land"} for n in (6, 5, 4, 3, 2)],
        })
        self.assertEqual((row["gate_missed"], row["gate_duplicates"], row["gate_duplicates_top_block"], row["gate_table_missing"], row["gate_fold_errors"]),
                         (0, 0, 0, False, 0))
        self.assertNotIn("open_items_unmatched_gates", row)
        self.assertRegex(row["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsInstance(row["duration_ms"], int)
        self.assertIsInstance(row["db_ms"], float)
        self.assertTrue(row["id"])
        # the log holds counts, never a title or a lead's words
        for text in ("Garden", "Planning", "proof-b", "qmd-slim"):
            self.assertNotIn(text, self.log.read_text(encoding="utf-8"))

    def test_open_leads_are_ordered_by_instant_across_offsets_and_fractional_seconds(self):
        self.add_thread("utc", "First update", "", updated_at="2026-12-08T14:00:00Z")
        self.add_thread("offset", "Next update", "", updated_at="2026-12-08T13:30:00-01:00")
        self.add_thread("micro", "Newest update", "", updated_at="2026-12-08T14:30:00.000001Z")
        opened = self.section(self.view().stdout, "Open")
        self.assertEqual([line.split("]")[0] for line in opened[1:]],
                         ["- [Newest update", "- [Next update", "- [First update"])
        self.assertEqual(self.rows()[0]["open_ids"], ["micro", "offset", "utc"])

    def test_view_leaves_its_inputs_unchanged(self):
        self.full_picture()
        self.env()
        paths = (self.db, self.dir / "actions.jsonl")
        before = [path.read_bytes() for path in paths]
        self.assertEqual(self.view().returncode, 0)
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertEqual(self.rows()[0]["door"], "cli")

    def test_an_empty_t3_prints_nothing_in_every_part(self):
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.count("Nothing."), 5)
        self.assertIn("**Open (0 leads, 0 active in the last day)**", done.stdout)
        self.assertIn("0 leads closed · 0 merged · 0 refused · 0 built · 0 ended without finishing", done.stdout)
        self.assertNotIn("Reporting to another thread", done.stdout)
        self.assertEqual(self.rows()[0]["outcome"], "ok")
        self.assertEqual((self.rows()[0]["parked_count"], self.rows()[0]["parked_oldest_s"]), (0, None))
        self.assertEqual(self.rows()[0]["parked_ids"], [])

    def test_non_object_change_result_cannot_count_as_built(self):
        self.add_run("array", "change", "bad result", status="completed", ended_at=NOW, result=[1])
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("0 built · 1 ended without finishing", done.stdout)

    def test_decisions_sent_to_main_while_the_inbox_was_off_get_a_notice_and_no_count(self):
        # decision.ts with the inbox off: the run sends Main a message and ends at once (`off`, or `off-undelivered` when the send failed); no card, nothing waiting
        for rid, outcome in (("d1", "off"), ("d2", "off-undelivered"), ("d3", "off-undelivered"),
                             ("d4", "answered"), ("last-week", "off")):
            end = "2026-12-01T19:00:00Z" if rid == "last-week" else "2026-12-08T19:00:00Z"
            self.add_run(rid, "decision", rid, status="completed", ended_at=end, result={"outcome": outcome})
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Needs you"), [
            "**Needs you (0)**",
            "Nothing.",
            "1 decision went to Main chat in the last 24 h while the inbox was off; check Main for any still open.",
            "2 decisions could not reach Main in the last 24 h while the inbox was off; check the Coordinator thread.",
        ])
        self.assertEqual(self.rows()[0]["needs_you"], 0)

    AT_AND_AFTER_NOW = (("at", NOW), ("after", "2026-12-08T20:00:00.000001Z"))

    def test_a_receipt_stamped_after_now_neither_counts_nor_clears_a_refusal_but_one_at_now_does(self):
        receipt = {"action": "land", "stage": "result", "repo": "o/r", "prs": [7], "change_id": "c", "run": "r"}
        refused = dict(receipt, ts="2026-12-08T19:00:00Z", outcome="refused", failed_stage="review", reason="proof is missing")
        self.add_thread("mcp:lead", "Lead", "words", prs=[pr_obj("o/r", 7)])
        # the merge is the same run's newer result in one case, and another run's in the other
        for run in ("r", "retry"):
            for name, stamp in self.AT_AND_AFTER_NOW:
                with self.subTest(run=run, merge=name):
                    merged = dict(receipt, ts=stamp, outcome="merged", run=run, merge_sha=SHA)
                    (self.dir / "actions.jsonl").write_text(json.dumps(refused) + "\n" + json.dumps(merged) + "\n", encoding="utf-8")
                    done = self.view()
                    self.assertEqual(done.returncode, 0, done.stderr)
                    row = self.rows()[-1]
                    self.assertEqual("land refused at review: proof is missing" in done.stdout, name == "after", done.stdout)
                    self.assertEqual((row["merged_24h"], len(row["displayed_refusals"])), (1, 0) if name == "at" else (0, 1))

    def test_a_lead_closed_after_now_is_not_closed_in_the_last_day_but_one_at_now_is(self):
        for name, stamp in self.AT_AND_AFTER_NOW:
            self.add_thread("mcp:closed-" + name, "Closed " + name, "Done.", settled_at=stamp)
        self.assertIn("1 lead closed", self.view().stdout)
        self.assertEqual(self.rows()[0]["closed_ids"], ["mcp:closed-at"])

    def test_a_run_ended_after_now_is_not_counted_in_the_last_day_but_one_at_now_is(self):
        for name, stamp in self.AT_AND_AFTER_NOW:
            self.add_run("built-" + name, "change", name, status="completed", ended_at=stamp, result={"outcome": "completed"})
            self.add_run("failed-" + name, "change", name, status="failed", ended_at=stamp)
        self.assertIn("1 built · 1 ended without finishing", self.view().stdout)

    def test_a_decision_sent_after_now_gives_no_notice_but_one_at_now_does(self):
        for name, stamp in self.AT_AND_AFTER_NOW:
            self.add_run("d-" + name, "decision", name, status="completed", ended_at=stamp, result={"outcome": "off"})
        self.assertIn("1 decision went to Main chat in the last 24 h", self.view().stdout)

    def test_a_waiting_decision_with_no_card_yet_is_not_listed_until_t3_has_its_card(self):
        # the top block reads open-items --json, which lists a decision only once T3 holds its question card
        self.add_run("r-dec", "decision", "seat-switch")
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Needs you"), ["**Needs you (0)**", "Nothing."])
        self.assertNotIn("seat-switch", done.stdout)
        self.assertNotIn("r-dec", done.stdout)

    def test_a_gate_question_is_its_first_line_cut_to_160_characters_and_a_card_shows_its_first_line_too(self):
        # the Needs you line holds the first line of the question, cut to 160 characters; later paragraphs are not on the line
        gaps = " ".join(["gap"] * 75)  # 299 characters, no sentence end
        self.oi["json"] = {"exit": 0, "stdout": json.dumps([
            gate_entry("r-gate", "ci-gate", "Approve the plan?\n\nRead the page first.", asked="2026-12-08T17:00:00Z"),
            card_entry("r-dec", "Merge PR 12 or hold it?\n\nChoices: merge, hold. Recommendation: merge.", "item-dec"),
            gate_entry("r-long", "gap-gate", gaps, asked="2026-12-08T16:00:00Z"),
        ])}
        self.assertEqual(self.section(self.view().stdout, "Needs you"), [
            "**Needs you (3)**",
            "1. [r-long:gap-gate] " + " ".join(["gap"] * 40) + "… — rec: none — no link",
            "2. [r-gate:ci-gate] Approve the plan? — rec: none — no link",
            "3. [card r-dec] Merge PR 12 or hold it? — rec: none — no link",
        ])

    def test_an_idle_reason_shows_on_the_header_in_full_and_is_not_printed_twice(self):
        reason = " ".join("step%02d" % n for n in range(40))  # over 160 characters: shown whole
        self.add_thread("mcp:fresh", "Fresh pause", "Did the slice.\nIdle: " + reason, updated_at="2026-12-08T06:00:00Z")
        self.add_thread("mcp:old", "Old pause", "Paused.\nidle: lowercase is not the line\nIdle: waiting on Kelsey", updated_at="2026-12-05T20:00:00Z")
        done = self.view("--all")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.section(done.stdout, "Open"), [
            "**Open (2 leads, 1 active in the last day)**",
            "- [Fresh pause](t3-thread://v2/env-test/mcp:fresh) — idle 14h — " + reason + ", started 1d ago",
            "  “Did the slice.”",
            "- [Old pause](t3-thread://v2/env-test/mcp:old) — idle 3d — waiting on Kelsey",
        ])
        self.assertNotIn("Idle:", done.stdout)
        self.assertEqual(done.stdout.count(reason), 1)
        self.assertNotIn(reason, self.log.read_text(encoding="utf-8"))

    def test_only_expanding_a_parked_lead_reads_its_message(self):
        self.add_thread("mcp:parked", "Idle lead", "old", updated_at="2026-12-05T20:00:00Z")
        self.con.execute("""UPDATE fixture_rows SET data = json_set(data, '$.payload_json', '{')
                            WHERE kind = 'message'""")
        folded = self.view()
        self.assertEqual(folded.returncode, 0, folded.stderr)
        self.assertIn("Parked (>24h idle): 1 lead", folded.stdout)
        expanded = self.view("--all")
        self.assertEqual(expanded.returncode, 1)
        self.assertIn("malformed JSON", expanded.stderr)

    def test_missing_messages_table_fails_even_when_expanding_parked_leads(self):
        self.add_thread("mcp:gone", "Unread lead", "x", updated_at="2026-12-05T20:00:00Z")
        self.con.execute("DROP VIEW orchestration_v2_projection_messages")
        done = self.view("--all")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("no such table: orchestration_v2_projection_messages", done.stderr)

    def test_an_active_run_whose_thread_t3_does_not_give_is_still_shown(self):
        self.add_run("r1", "change", "no-thread", status="running", detail="agent plan")
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Reporting to another thread"), ["**Reporting to another thread (1)**", "- no-thread: agent plan → (thread unknown)"])

    def test_an_active_run_that_reports_to_a_settled_lead_is_listed_under_another_thread(self):
        # a lead settles while its change run is still going: the run is not under an open lead, so it is listed, not dropped
        self.add_thread("mcp:lead-done", "Decision inbox", "Merged and proven live.", settled_at="2026-12-08T10:00:00Z")
        self.add_run("r-late", "change", "late-build", status="running", detail="merge wait", reports_to="mcp:lead-done")
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.section(done.stdout, "Open"), ["**Open (0 leads, 0 active in the last day)**", "Nothing."])
        self.assertEqual(self.section(done.stdout, "Reporting to another thread"), [
            "**Reporting to another thread (1)**",
            "- late-build: merge wait → [Decision inbox](t3-thread://v2/env-test/mcp:lead-done)",
        ])

    def test_active_decision_keeps_an_idle_lead_visible_without_a_run_line(self):
        self.add_thread("mcp:idle", "Idle lead", "Awaiting a choice.", updated_at="2026-12-05T20:00:00Z")
        self.add_run("r-choice", "decision", "pending-choice", reports_to="mcp:idle")
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("[Idle lead](t3-thread://v2/env-test/mcp:idle)", "\n".join(self.section(done.stdout, "Open")))
        self.assertNotIn("pending-choice", done.stdout)
        self.assertNotIn("↳", done.stdout)
        self.assertEqual(self.rows()[0]["parked_ids"], [])

    def test_run_links_to_a_lead_settled_three_days_ago_without_reopening_it(self):
        old = "2026-12-05T20:00:00Z"
        self.add_thread("mcp:done", "Old lead", "Old message.", updated_at=old, settled_at=old)
        self.add_run("r-late", "change", "late-build", status="running", reports_to="mcp:done")
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.section(done.stdout, "Reporting to another thread"), [
            "**Reporting to another thread (1)**",
            "- late-build: running → [Old lead](t3-thread://v2/env-test/mcp:done)",
        ])
        self.assertEqual(done.stdout.count("Old lead"), 1)
        self.assertNotIn("Old message.", done.stdout)

    def test_old_active_runs_are_still_listed(self):
        self.add_thread("mcp:lead-a", "Garden dotfiles", "words")
        old = "2026-12-06T10:00:00Z"
        self.add_run("r-old-run", "change", "old-build", status="running", detail="agent implement", started_at=old, reports_to="mcp:lead-a")
        self.add_run("r-old-dec", "decision", "old-choice", started_at=old)
        self.add_run("r-old-stuck", "change", "old-kernel", status="paused", detail="revise: stopped", started_at=old, reports_to=COORDINATOR)
        questions = [{"runId": "r-old-dec", "name": "decision", "askedAt": "2026-12-07T10:00:00Z",
                                               "request": {"title": "t", "kind": "decision", "data": {"decision": "Keep the old one?"}}}]
        self.add_questions(questions)
        self.oi["json"] = {"exit": 0, "stdout": json.dumps([card_entry("r-old-dec", "Keep the old one?", "item-old")])}
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.section(done.stdout, "Needs you"), ["**Needs you (1)**", "1. [card r-old-dec] Keep the old one? — rec: none — no link"])
        self.assertEqual(self.section(done.stdout, "Stuck"), ["**Stuck (1)**", "- [r-old-stuck] waiting on Coordinator — stuck, age 2d, over 12 h"])
        self.assertEqual(self.section(done.stdout, "Open"), [
            "**Open (1 leads, 1 active in the last day)**",
            "- [Garden dotfiles](t3-thread://v2/env-test/mcp:lead-a) — idle 5m, started 1d ago",
            "  ↳ old-build: agent implement",
            "  “words”",
        ])
        self.assertEqual(self.section(done.stdout, "Reporting to the Coordinator"), ["**Reporting to the Coordinator (1)**", "- old-kernel: revise: stopped"])

    def test_similarly_named_workspace_is_outside_hq(self):
        self.con.execute("INSERT INTO fixture_rows VALUES ('project', ?)", (json.dumps({
            "project_id": "p-old", "workspace_root": "/work/old-coordinator-workspace",
        }),))
        self.add_thread("home", "Home lead", "")
        self.add_thread("old", "Other lead", "", project="old")
        self.assertEqual(self.view().returncode, 0)
        self.assertEqual(self.rows()[0]["leads_outside_hq"], 1)

    def test_empty_home_does_not_miscount_leads_outside_it(self):
        self.add_thread("mcp:lead-s", "Scratch lead", "Working.", project="dot")
        self.assertEqual(self.view().returncode, 0)
        row = self.rows()[0]
        self.assertEqual((row["leads_outside_hq"], row["outcome"]), (1, "ok"))

    def test_with_no_folder_named_the_state_and_the_log_are_under_the_users_state_folder(self):
        for name, env_add, base in (("xdg", {"XDG_STATE_HOME": str(self.dir / "xdg")}, self.dir / "xdg"), ("home", {"HOME": str(self.dir / "home")}, self.dir / "home/.local/state")):
            with self.subTest(name):
                (base / "agent-ops").mkdir(parents=True)
                (base / "agent-ops/coordinator-thread-id").write_text(COORDINATOR + "\n", encoding="utf-8")
                env = self.env(**env_add)
                for gone in ("FLEET_VIEW_STATE", "FLEET_VIEW_LOG") + (("XDG_STATE_HOME",) if name == "home" else ()):
                    env.pop(gone, None)
                done = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, env=env, check=False, timeout=30)
                self.assertEqual(done.returncode, 0, done.stderr)
                (row,) = [json.loads(line) for line in (base / "agent-ops/fleet.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual(row["outcome"], "ok")

    def test_a_lead_without_a_project_row_is_shown_and_counted(self):
        self.add_thread("mcp:lead-far", "Lead in another project", "Building there.", project="elsewhere")
        self.add_run("r-far", "change", "far-build", detail="agent implement", reports_to="mcp:lead-far")
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Open"), [
            "**Open (1 leads, 1 active in the last day)**",
            "- [Lead in another project](t3-thread://v2/env-test/mcp:lead-far) — idle 5m, started 1d ago",
            "  ↳ far-build: agent implement",
            "  “Building there.”",
        ])
        self.assertEqual(self.rows()[0]["leads_outside_hq"], 1)
        self.assertEqual(self.section(done.stdout, "Reporting to the Coordinator")[1:], ["Nothing."])

    def test_old_waiting_lead_stays_visible_and_expanded_parked_lead_retains_status(self):
        old = "2026-12-05T20:00:00Z"
        self.add_thread("mcp:w", "Needs an answer", "", run_status="waiting", updated_at=old)
        self.add_thread("mcp:i", "Stopped", "", run_status="interrupted", updated_at=old)
        opened = self.section(self.view().stdout, "Open")
        self.assertIn("Needs an answer](t3-thread://v2/env-test/mcp:w) — waiting", opened[1])
        self.assertIn("Parked (>24h idle): 1 lead — oldest 3d", opened[2])
        self.assertIn("Stopped](t3-thread://v2/env-test/mcp:i) — interrupted, idle 3d", self.view("--all").stdout)

    def test_thread_states_say_what_the_lead_is_waiting_on(self):
        self.add_thread("mcp:a", "Helper out", "a", pendingBackgroundTasks=[{"taskId": "t", "kind": "agent"}])
        self.add_thread("mcp:b", "Command out", "b", pendingBackgroundTasks=[{"taskId": "t", "kind": "command"}], updated_at="2026-12-08T19:54:00Z")
        self.add_thread("mcp:c", "Cut off", "c", run_status="interrupted", updated_at="2026-12-08T17:53:00Z", openPullRequestCount=2)
        self.add_thread("mcp:d", "Blocked", "d", blockedOnThreadWait=True, updated_at="2026-12-08T17:52:00Z", created_at="2026-12-08T19:30:00Z")
        opened = "\n".join(self.section(self.view().stdout, "Open"))
        self.assertIn("Helper out](t3-thread://v2/env-test/mcp:a) — waiting on a helper, started 1d ago", opened)
        self.assertIn("Command out](t3-thread://v2/env-test/mcp:b) — waiting on a background command, started 1d ago", opened)
        self.assertIn("Cut off](t3-thread://v2/env-test/mcp:c) — interrupted, idle 2h — no idle reason given, started 1d ago, 2 open PRs", opened)
        self.assertIn("Blocked](t3-thread://v2/env-test/mcp:d) — waiting, started 30m ago", opened)

    def test_a_failed_database_read_prints_only_the_error_and_exits_1(self):
        self.con.execute("DROP VIEW orchestration_v2_projection_threads")
        done = self.view()
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("fleet-view: T3 could not be read: ", done.stderr)
        self.assertIn("statev2.sqlite", done.stderr)
        (row,) = self.rows()
        self.assertEqual((row["outcome"], row["action"], row["door"]), ("failed", "fleet-view", "cli"))
        self.assertIn("statev2.sqlite", row["error"])
        self.assertNotIn("open", row)

    def test_an_ignored_landing_is_said_under_closed_and_logged(self):
        landing = {"ts": "2026-12-08T19:00:00Z", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [7], "change_id": "m"}
        said = "landing results ignored: their evidence is missing in actions.jsonl"
        for name, rows, count in (("no hash", [landing, dict(landing, merge_sha="d" * 8)], 2), ("full hash", [dict(landing, merge_sha=SHA)], 0)):
            with self.subTest(name=name):
                (self.dir / "actions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                done = self.view()
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual("- 2 " + said in self.section(done.stdout, "Closed, last 24 h"), count == 2, done.stdout)
                self.assertEqual("ignored" in done.stdout, count == 2, done.stdout)
                row = self.rows()[-1]
                self.assertEqual((row["ignored_24h"], row["merged_24h"], row["outcome"]), (count, 0 if count else 1, "ok"))

    def test_failed_receipt_read_keeps_the_lead_and_marks_the_log_partial(self):
        self.add_thread("mcp:lead-a", "Garden dotfiles", "words")
        (self.dir / "actions.jsonl").mkdir()
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("- [Garden dotfiles](t3-thread://v2/env-test/mcp:lead-a) — idle 5m, started 1d ago\n", done.stdout)
        self.assertIn("actions.jsonl could not be read", done.stdout)
        self.assertIn("0 leads closed · unknown merged · unknown refused · 0 built", done.stdout)
        self.assertEqual(self.view("--gate-measures").returncode, 1)
        for row in self.rows():
            self.assertEqual((row["outcome"], row["merged_24h"], row["refused_24h"], row["ignored_24h"]), ("partial", None, None, None))
            self.assertIn("actions_error", row)
        self.assertEqual(len(self.rows()), 2)

    def test_a_damaged_change_runs_file_is_an_error_and_the_other_keys_still_show(self):
        self.add_run("r-good", "change", "good", reports_to=COORDINATOR, plane="AGENT-7")
        self.add_run("r-none", "change", "no-file", reports_to=COORDINATOR)
        self.add_run("r-bad", "change", "bad", reports_to=COORDINATOR)
        for name, raw in (("array", b"[]"), ("not JSON", b"{"), ("not UTF-8", b"\xff")):
            with self.subTest(name=name):
                (self.state / "change-runs/r-bad.json").write_bytes(raw)
                done = self.view()
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("browse/AGENT-7/", done.stdout)
                self.assertIn("(change-runs: could not read the file of r-bad. Plane keys may be missing.)", done.stdout)
                row = self.rows()[-1]
                self.assertEqual((row["outcome"], row["plane_keys_error"]), ("partial", "change-runs: could not read the file of r-bad"))

    def test_no_coordinator_thread_file_and_no_log_folder_do_not_stop_it(self):
        (self.state / "coordinator-thread-id").unlink()
        self.add_run("r1", "change", "build-one", detail="agent implement", reports_to=COORDINATOR)
        self.log = self.dir / "file-in-the-way" / "fleet.jsonl"
        (self.dir / "file-in-the-way").write_text("not a folder", encoding="utf-8")
        self.add_thread(COORDINATOR, "Coordinator", "x", created_by="user")
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("- build-one: agent implement → [Coordinator](t3-thread://v2/env-test/mcp:coordinator)", done.stdout)

    def test_bad_arguments_exit_2_and_read_nothing(self):
        done = self.view("--nope")
        self.assertEqual((done.returncode, done.stdout), (2, ""))
        self.assertTrue(done.stderr.startswith("usage: fleet-view [-h]"), done.stderr)
        self.assertTrue(done.stderr.endswith("\nfleet-view: error: unrecognized arguments: --nope\n"), done.stderr)
        self.assertFalse(self.oi_calls.exists())
        (row,) = self.rows()
        self.assertEqual({key: row[key] for key in row if key not in ("utc", "id", "duration_ms")}, {
            "action": "fleet-view", "door": None, "show_all": None, "outcome": "usage-error", "error": "unrecognized arguments"})
        self.assertRegex(row["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsInstance(row["duration_ms"], int)
        self.assertTrue(row["id"])

    def test_open_items_mark_finished_leads_and_age_a_paused_run_from_its_first_seen(self):
        self.full_picture()
        self.write_items(keyed(
            item("paused-run", "r-stuck:revise-plan-r1", "r-stuck", "2026-12-07T19:00:00Z", lastStep="12h", owner=COORDINATOR, carded=True),
            item("gate", "r-gate:repair-stop-gaps-r5", "r-gate", "2026-12-08T18:00:00Z", lastStep="1h", owner="mcp:lead-a"),
            item("finished-lead", "mcp:lead-a", None, "2026-12-08T19:00:00Z"),
            item("finished-lead", "mcp:lead-old", None, "2026-12-05T20:00:00Z", lastStep="day-3", carded=True),
        ))
        done = self.view("--door", "main", "--all")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        # the paused run ages from its first-seen (25h), so it is stuck; the owner gate is in Needs you, once
        self.assertEqual(self.section(done.stdout, "Stuck"), ["**Stuck (1)**", "- [r-stuck] waiting on Coordinator — stuck, age 1d, over 12 h"])
        self.assertEqual(self.section(done.stdout, "Needs you")[1],
                         "1. [r-gate:repair-stop-gaps-r5] The check-in still finds gaps after 4 fix rounds. — rec: none — https://art.example/v/1")
        self.assertNotIn("Open items", done.stdout)
        opened = self.section(done.stdout, "Open (")
        self.assertIn("- [Garden dotfiles](t3-thread://v2/env-test/mcp:lead-a) — idle 5m, started 1d ago, open PRs [#1600](https://github.com/o/r/pull/1600), "
                      "[#1601](https://github.com/o/r/pull/1601), finished, not closed", opened)
        self.assertEqual(opened[-1], "- [Old upgrade](t3-thread://v2/env-test/mcp:lead-old) — idle 3d — no idle reason given, finished, not closed")
        row = self.rows()[-1]
        self.assertEqual((row["outcome"], row["open_items"], row["open_items_unmatched_paused"], row["open_items_orphan"]), ("ok", 4, 0, 0))
        self.assertNotIn("open_items_unmatched_gates", row)
        self.assertNotIn("open_items_error", row)

    def test_with_no_open_items_file_the_list_and_the_log_have_no_open_item_parts(self):
        self.full_picture()
        done = self.view()
        self.assertNotIn("Open items", done.stdout)
        self.assertEqual(self.section(done.stdout, "Stuck"), ["**Stuck (0)**", "Nothing."])
        self.assertFalse([k for k in self.rows()[0] if k.startswith("open_items")])

    def test_a_blank_open_items_file_adds_nothing_and_logs_no_open_item_fields(self):
        self.full_picture()
        for name, raw in (("zero bytes", b""), ("whitespace only", b" \n\t\n")):
            with self.subTest(name):
                self.write_items(raw=raw)
                done = self.view()
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("Open items", done.stdout)
                self.assertNotIn("could not be read", done.stdout)
                self.assertEqual(self.section(done.stdout, "Stuck"), ["**Stuck (0)**", "Nothing."])
                row = self.rows()[-1]
                self.assertEqual(row["outcome"], "ok")
                self.assertFalse([k for k in row if k.startswith("open_items")])

    def test_a_clean_file_with_no_items_adds_no_section_and_counts_the_paused_run_with_no_item(self):
        self.full_picture()
        for name, doc in (("empty items", {"version": 1, "items": {}}), ("no items key", {"version": 1}), ("no version and no items", {})):
            with self.subTest(name):
                self.write_items(raw=json.dumps(doc).encode())
                done = self.view()
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("Open items", done.stdout)
                self.assertNotIn("could not be read", done.stdout)
                # the paused run on screen has no item: one unmatched; the owner gate is not a paused run, so it is not counted
                row = self.rows()[-1]
                self.assertEqual((row["outcome"], row["open_items"], row["open_items_unmatched_paused"], row["open_items_orphan"]), ("ok", 0, 1, 0))
                self.assertNotIn("open_items_error", row)
                self.assertNotIn("open_items_unmatched_gates", row)

    def test_a_malformed_open_items_file_is_rejected_whole_and_the_rest_still_prints(self):
        self.full_picture()
        bad = {
            "not JSON": b'{"version": 1,',
            "not UTF-8": b"\xff\xfe",
            "root is a list": b"[]",
            "version 2": b'{"version": 2, "items": {}}',
            "version true": b'{"version": true, "items": {}}',
            "items is a list": b'{"version": 1, "items": []}',
            "item is not an object": b'{"version": 1, "items": {"k": "x"}}',
            "blank kind": b'{"version": 1, "items": {"k": {"kind": " ", "key": "k"}}}',
            "key does not match": b'{"version": 1, "items": {"k": {"kind": "gate", "key": "other"}}}',
            "run id is a number": b'{"version": 1, "items": {"k": {"kind": "gate", "key": "k", "runId": 5}}}',
        }
        for name, raw in bad.items():
            with self.subTest(name):
                self.write_items(raw=raw)
                done = self.view()
                self.assertEqual(done.returncode, 0, done.stderr)
                lines = done.stdout.splitlines()
                notices = [line for line in lines if line.startswith("(open-items.json could not be read: ")]
                self.assertEqual(len(notices), 1)
                self.assertEqual(lines[-1], notices[0])
                self.assertIn("**What's moving**", done.stdout)
                self.assertNotIn("Open items", done.stdout)
                self.assertEqual(self.section(done.stdout, "Stuck"), ["**Stuck (0)**", "Nothing."])
                row = self.rows()[-1]
                self.assertEqual(row["outcome"], "partial")
                self.assertTrue(row["open_items_error"])
                self.assertFalse(set(row) & {"open_items", "open_items_unmatched_paused", "open_items_unmatched_gates", "open_items_orphan"})

    def test_an_open_items_path_that_cannot_be_read_is_reported_and_the_rest_still_prints(self):
        self.full_picture()
        (self.state / "open-items.json").mkdir()
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.splitlines()[-1].startswith("(open-items.json could not be read: IsADirectoryError"), done.stdout[-200:])
        self.assertEqual(self.rows()[-1]["outcome"], "partial")

    def test_several_items_for_one_run_give_the_age_of_the_oldest_first_seen(self):
        self.full_picture()
        self.write_items(keyed(
            item("paused-run", "r-stuck:a", "r-stuck", "not a time"),
            item("paused-run", "r-stuck:b", "r-stuck", "2026-12-08T17:00:00Z"),
            item("paused-run", "r-stuck:c", "r-stuck", "2026-12-08T10:00:00Z"),
            item("gate", "r-gate:new", "r-gate", "2026-12-08T19:00:00Z"),
            item("gate", "r-gate:old", "r-gate", "2026-12-08T15:00:00Z"),
        ))
        done = self.view()
        # the unreadable firstSeen loses to any readable one; the 10:00 item is the oldest readable, so the run waits until 22:00
        self.assertEqual(self.section(done.stdout, "Waiting"), ["**Waiting (1)**", "- [r-stuck] waiting on Coordinator until Tue 8 Dec 22:00"])
        self.assertEqual(self.section(done.stdout, "Stuck"), ["**Stuck (0)**", "Nothing."])
        self.assertEqual((self.rows()[-1]["open_items"], self.rows()[-1]["open_items_unmatched_paused"], self.rows()[-1]["open_items_orphan"]), (5, 0, 0))

    def test_a_paused_decision_run_waits_like_any_paused_run_and_is_not_counted_unmatched(self):
        self.full_picture()
        self.add_run("r-dec-p", "decision", "pick-one", status="paused", detail="answer stopped")
        self.write_items({})
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Waiting"), [
            "**Waiting (2)**",
            "- [r-dec-p] waiting on (thread unknown) until Wed 9 Dec 06:00",
            "- [r-stuck] waiting on Coordinator until Wed 9 Dec 06:00",
        ])
        # the paused decision run is never counted as unmatched; the paused run r-stuck has no item and is
        row = self.rows()[-1]
        self.assertEqual((row["open_items_unmatched_paused"], row["open_items_orphan"]), (1, 0))

    def test_a_gate_or_paused_run_with_no_item_keeps_its_askedAt_and_items_for_no_run_on_screen_are_orphans(self):
        self.full_picture()
        self.write_items(keyed(
            # a gate item on the paused run: the wrong kind for it, and no gate is open on that run
            item("gate", "r-stuck:step-a", "r-stuck", "2026-12-07T10:00:00Z"),
            item("paused-run", "r-gone:step-x", "r-gone", "2026-12-07T10:00:00Z"),
            item("finished-lead", "mcp:lead-done", None, "2026-12-07T10:00:00Z"),
        ))
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Waiting"), ["**Waiting (1)**", "- [r-stuck] waiting on Coordinator until Wed 9 Dec 06:00"])
        # the settled lead is not open, so it is not marked
        self.assertNotIn("finished, not closed", done.stdout)
        row = self.rows()[-1]
        # the finished lead is never an orphan; the gate item and the paused item each match no run on screen
        self.assertEqual((row["open_items"], row["open_items_unmatched_paused"], row["open_items_orphan"]), (3, 1, 2))

    def test_open_item_times_are_read_leniently_and_a_bad_gate_time_never_falls_back_to_askedAt(self):
        self.full_picture()
        self.write_items(keyed(
            item("paused-run", "r-stuck:revise-plan-r1", "r-stuck", "2026-12-07T19:00:00"),  # no zone: read as UTC, 25h
            item("gate", "r-gate:repair-stop-gaps-r5", "r-gate", "soon", lastStep=None, owner=None, carded="yes"),
            item("finished-lead", "mcp:lead-b", None, None),
        ))
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Stuck"), ["**Stuck (1)**", "- [r-stuck] waiting on Coordinator — stuck, age 1d, over 12 h"])
        self.assertIn("- [Readarr (leftovers)](t3-thread://v2/env-test/mcp:lead-b) — waiting, started 1d ago, finished, not closed", self.section(done.stdout, "Open ("))
        row = self.rows()[-1]
        self.assertEqual((row["open_items_unmatched_paused"], row["open_items_orphan"]), (0, 0))

    def test_an_owner_is_named_by_its_lead_or_shown_as_its_id(self):
        self.full_picture()
        self.add_thread("mcp:lead-far", "Lead in another project", "Building there.", project="elsewhere")
        self.add_run("r-far", "change", "far-build", detail="agent implement", reports_to="mcp:lead-far")
        self.write_items(keyed(
            item("paused-run", "r-stuck:revise-plan-r1", "r-stuck", "2026-12-08T10:00:00Z", owner="mcp:lead-far"),
            item("gate", "r-gate:repair-stop-gaps-r5", "r-gate", "2026-12-08T18:00:00Z", owner="mcp:not-scanned"),
        ))
        done = self.view()
        self.assertEqual(self.section(done.stdout, "Waiting"), [
            "**Waiting (1)**",
            "- [r-stuck] waiting on [Lead in another project](t3-thread://v2/env-test/mcp:lead-far) until Tue 8 Dec 22:00",
        ])
        self.write_items(keyed(item("paused-run", "r-stuck:x", "r-stuck", "2026-12-08T10:00:00Z", owner="mcp:not-scanned")))
        self.assertIn("waiting on mcp:not-scanned until", self.view().stdout)


class NeedsWaitingStuck(FleetCase):
    """The top block and the gate fields of fleet.jsonl."""

    def sections(self, out):
        return {name: self.section(out, name) for name in ("Needs you", "Waiting", "Stuck")}

    def test_each_row_lands_in_one_section_oldest_first_and_an_agent_gate_waits_then_gets_stuck(self):
        self.oi["json"]["stdout"] = json.dumps([
            gate_entry("r-new", "ask", "Newer owner question?", asked="2026-12-08T19:00:00Z", recommendation="A"),
            gate_entry("r-old", "ask", "Older owner question?", asked="2026-12-08T10:00:00Z"),
            gate_entry("r-agent", "agent-ask", "Agent question?", mover="agent", asked="2026-12-08T18:00:00Z"),
            gate_entry("r-stale", "agent-ask", "Old agent question?", mover="agent", asked="2026-12-08T10:00:00Z"),
        ])
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        parts = self.sections(done.stdout)
        self.assertEqual([l.split(" ")[1] for l in parts["Needs you"][1:]], ["[r-old:ask]", "[r-new:ask]"])
        self.assertEqual(parts["Waiting"][1], "- [r-agent:agent-ask] waiting on (thread unknown)")
        self.assertEqual(parts["Stuck"][1], "- [r-stale:agent-ask] waiting on (thread unknown) — age 10h, over 4 h")
        self.assertEqual(self.rows()[0]["needs_you"], 2)
        self.assertEqual(self.rows()[0]["waiting"], 1)
        self.assertEqual(self.rows()[0]["stuck"], 1)
        self.assertEqual(self.rows()[0]["gate_duplicates_top_block"], 0)
        self.assertNotIn("open_items_unmatched_gates", self.rows()[0])

    def test_a_card_folds_onto_its_owner_gate_through_match_and_shows_once(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "approve-plan", "Approve the plan?", links=["https://x/p"], recommendation="yes"),
                                                 card_entry("r-c", "Card for the plan", "r-g:approve-plan", links=["https://x/p"])])
        self.oi["match"] = {"exit": 0, "stdout": json.dumps({"gate": "r-g:approve-plan", "rule": "item"})}
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertEqual(len(parts["Needs you"]), 2)
        self.assertIn("(card r-c)", parts["Needs you"][1])
        self.assertNotIn("[card r-c]", done.stdout)
        self.assertEqual(self.rows()[0]["gate_fold_errors"], 0)
        self.assertEqual(self.rows()[0]["gate_duplicates_top_block"], 0)

    def test_a_card_matched_to_an_agent_gate_stays_under_needs_you_in_full(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "agent-ask", "Agent asks?", mover="agent"),
                                                 card_entry("r-c", "Card for the agent", "r-g:agent-ask", links=["https://x/a"], recommendation="go")])
        self.oi["match"] = {"exit": 0, "stdout": json.dumps({"gate": "r-g:agent-ask", "rule": "item"})}
        done = self.view()
        self.assertIn("1. [card r-c] Card for the agent — rec: go — https://x/a", done.stdout)

    def test_a_failed_match_leaves_the_card_unfolded_and_counts_one_fold_error(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "ask", "Owner?"), card_entry("r-c", "Card", "x")])
        self.oi["match"] = {"exit": 1, "stdout": ""}
        done = self.view()
        self.assertIn("[card r-c] Card", done.stdout)
        self.assertEqual(self.rows()[0]["gate_fold_errors"], 1)
        self.assertEqual(self.rows()[0]["outcome"], "partial")

    def test_a_paused_run_whose_gate_is_open_shows_once_under_needs_you(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-p", "approve", "Approve?")])
        self.add_run("r-p", "change", "x", status="paused", detail="stopped")
        done = self.view()
        self.assertEqual(done.stdout.count("[r-p:approve]"), 1)
        self.assertNotIn("[r-p] waiting", done.stdout)

    def test_gate_table_missing_skips_match_and_puts_the_gate_under_stuck_with_the_path(self):
        self.oi["json"] = {"exit": 2, "stdout": json.dumps([gate_entry("r-g", "repair-stop-gaps-r1", "Repair?", mover="unknown"),
                                                             card_entry("r-c", "Card", "r-g:repair-stop-gaps-r1")]),
                           "stderr": "open-items: Gate table missing: /x\n"}
        self.oi["match"] = {"exit": 0, "stdout": json.dumps({"gate": "r-g:repair-stop-gaps-r1", "rule": "item"})}
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.oi_calls_made(), [["--json"], ["--measures", "--json"]])
        parts = self.sections(done.stdout)
        self.assertIn("- [r-g:repair-stop-gaps-r1] Repair? — mover unknown", parts["Stuck"])
        self.assertIn("- Gate table missing: /x", parts["Stuck"])
        self.assertIn("1. [card r-c] Card — rec: none — no link", parts["Needs you"])
        self.assertTrue(self.rows()[0]["gate_table_missing"])

    def test_a_failed_open_items_json_lists_every_question_under_stuck_and_nulls_the_duplicates(self):
        self.oi["json"] = {"exit": 1, "stdout": "", "stderr": "boom"}
        self.oi["measures"] = {"exit": 0, "stdout": json.dumps({"primary": {"missed": [], "missed_count": 2, "max_age_h": 3.5, "no_row": 0, "table_missing": False,
                                                                           "status_unknown": 0}, "duplicates": 1,
                                                                 "unmapped": {"log_rows": 1, "open_gates_without_row": 1}})}
        questions = [{"runId": "r-g", "name": "ask", "askedAt": "2026-12-08T19:00:00Z", "request": {"title": "Owner?", "links": []}},
                                              {"runId": "r-c", "name": "card", "askedAt": "2026-12-08T19:00:00Z", "request": {"title": "Card?", "kind": "decision", "links": []}}]
        self.add_questions(questions)
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertIn("- Main's list failed: open-items --json exit 1: boom", parts["Stuck"])
        self.assertIn("- [r-g:ask] Owner? — rec: none — no link", parts["Stuck"])
        self.assertIn("- [card r-c] Card? — rec: none — no link", parts["Stuck"])
        row = self.rows()[0]
        self.assertEqual((row["outcome"], row["gate_duplicates"], row["gate_duplicates_top_block"]), ("partial", None, None))
        # the measures read worked, so its numbers are kept, not nulled
        self.assertEqual((row["gate_missed"], row["gate_missed_max_age_h"], row["gate_unmapped"], row["gate_table_missing"]), (2, 3.5, 2, False))

    def test_a_failed_measures_read_nulls_its_fields_and_keeps_the_top_block(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "ask", "Owner?")])
        self.oi["measures"] = {"exit": 1, "stdout": "", "stderr": "nope"}
        done = self.view()
        self.assertIn("[r-g:ask] Owner?", done.stdout)
        row = self.rows()[0]
        self.assertEqual((row["gate_missed"], row["gate_missed_max_age_h"], row["gate_unmapped"], row["gate_duplicates"]), (None, None, None, None))
        self.assertEqual(row["gate_duplicates_top_block"], 0)
        self.assertFalse(row["gate_table_missing"])
        self.assertIn("open-items --measures exit 1", row["gate_measures_error"])

    def test_needs_you_above_points_to_open_items_and_keeps_counts_and_waiting(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "ask", "Owner?"), gate_entry("r-u", "ask2", "Unknown?", mover="unknown")])
        plain = self.view()
        plain_counts = {k: self.rows()[0][k] for k in ("needs_you", "waiting", "stuck")}
        done = self.view("--needs-you-above")
        parts = self.sections(done.stdout)
        self.assertIs(self.rows()[1]["needs_you_above"], True)
        self.assertEqual(parts["Needs you"][1], "1 listed above by open-items.")
        self.assertIn("- 1 gate with mover unknown: listed above by open-items", parts["Stuck"])
        self.assertNotIn("[r-g:ask]", done.stdout)
        self.assertNotIn("[r-u:ask2]", done.stdout)
        self.assertEqual({k: self.rows()[1][k] for k in ("needs_you", "waiting", "stuck")}, plain_counts)

    def test_gate_measures_logs_both_failed_sources(self):
        self.write_items(raw=b"invalid")
        (self.dir / "actions.jsonl").mkdir()
        done = self.view("--gate-measures")
        self.assertEqual(done.returncode, 1)
        (row,) = self.rows()
        self.assertEqual(row["outcome"], "partial")
        self.assertIn("invalid JSON", row["open_items_error"])
        self.assertIn("actions.jsonl", row["actions_error"])

    def test_gate_measures_writes_one_row_with_its_door_and_makes_no_fourth_call(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "ask", "Owner?")])
        (self.dir / "actions.jsonl").write_text(json.dumps({
            "ts": NOW, "change_id": "m1", "action": "land", "stage": "result", "outcome": "merged", "merge_sha": SHA,
        }))
        done = self.view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Fleet view top block duplicates: 0", done.stdout)
        self.assertEqual(len(self.oi_calls_made()), 2)
        self.assertEqual(self.rows()[0]["door"], "gate-measures")
        self.assertEqual(self.rows()[0]["merged_24h"], 1)
        self.assertEqual(self.rows()[0]["displayed_merges"], [])
        self.assertEqual(len(self.rows()), 1)
        self.oi["measures"] = {"exit": 1, "stdout": ""}
        bad = self.view("--gate-measures")
        self.assertEqual(bad.returncode, 1)
        self.assertIsNone(self.rows()[-1]["gate_missed"])

    def test_open_cards_sharing_an_item_count_the_extra_cards_and_blank_or_missing_items_never_count(self):
        # two cards on "plan:x" (one spelled with spaces) give 1 extra card; the two cards with no item and the blank one give nothing
        self.oi["json"]["stdout"] = json.dumps([card_entry("r-1", "Same", "plan:x"), card_entry("r-2", "Same again", " plan:x "),
                                                 card_entry("r-3", "No item", None), card_entry("r-4", "No item too", None),
                                                 card_entry("r-5", "Blank", "   ")])
        # The card matches run concurrently and must have separate input and output streams.
        done = self.view("--gate-measures", env_extra={"INPROC_CHILDREN": "0"})
        self.assertIn("Open cards sharing an item (extra cards): 1", done.stdout, done.stderr)
        self.assertEqual(self.rows()[0]["card_item_duplicates"], 1)
        # the two cards on "plan:x" are two Needs-you lines that share an item: 2 lines; the no-item and blank cards share nothing
        self.assertEqual(self.rows()[0]["needs_you_dupes"], 2)
        self.oi["json"] = {"exit": 1, "stdout": "", "stderr": "boom"}
        failed = self.view("--gate-measures")
        self.assertIn("Open cards sharing an item (extra cards): unknown", failed.stdout)
        self.assertIsNone(self.rows()[-1]["card_item_duplicates"])
        self.assertIsNone(self.rows()[-1]["needs_you_dupes"])

    def test_gate_measures_counts_the_b2_and_b5_outcomes_of_the_last_24_hours_from_workflows_jsonl(self):
        rows = [{"utc": "2026-12-08T19:00:00.000000Z", "outcome": "dup-refused"},
                {"utc": "2026-12-08T19:30:00Z", "outcome": "card-superseded"},
                {"utc": "2026-12-08T19:31:00Z", "outcome": "gate-park-refused"},
                {"utc": "bad", "outcome": "dup-refused"},
                {"utc": "2026-12-06T19:00:00Z", "outcome": "dup-refused"},
                {"utc": "2026-12-08T19:32:00Z", "outcome": "watchdog-something-failed"},
                {"utc": "2026-12-08T19:33:00Z", "outcome": ["not", "a", "string"]}]
        (self.state / "workflows.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        done = self.view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        counts = self.rows()[0]["workflow_rows_24h"]
        self.assertEqual((counts["dup-refused"], counts["card-superseded"], counts["gate-park-refused"], counts["card-closed"]), (1, 1, 1, 0))
        self.assertNotIn("watchdog-something-failed", counts)
        self.assertIn("last 24 h: gate-park-refused 1, dup-refused 1, card-superseded 1", done.stdout)

    def test_gate_measures_counts_gates_cleared_from_open_items_in_24_hours_with_the_median_age(self):
        rows = [{"utc": "2026-12-08T19:00:00Z", "outcome": "open-cleared", "kind": "gate", "ageMs": 3600000},
                {"utc": "2026-12-08T19:10:00Z", "outcome": "open-cleared", "kind": "gate", "ageMs": 7200000},
                {"utc": "2026-12-08T19:20:00Z", "outcome": "open-cleared", "kind": "gate"},
                {"utc": "2026-12-08T19:30:00Z", "outcome": "open-cleared", "kind": "paused", "ageMs": 999999999},
                {"outcome": "open-cleared", "kind": "gate", "ageMs": 2},
                {"utc": "2026-12-06T19:00:00Z", "outcome": "open-cleared", "kind": "gate", "ageMs": 1}]
        (self.state / "workflows.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        done = self.view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        logged = self.rows()[0]
        self.assertEqual((logged["gates_cleared_24h"], logged["gates_cleared_median_age_ms"]), (3, 5400000))
        self.assertIn("Gates cleared from open-items, last 24 h: 3 (median age 1.5 h)", done.stdout)

    def test_gate_measures_leave_out_workflow_rows_stamped_after_now_but_count_one_at_now(self):
        stamps = (NOW, "2026-12-08T20:00:00.000001Z")
        for field, fields in (("workflow_rows_24h", {"outcome": "dup-refused"}),
                              ("gates_cleared_24h", {"outcome": "open-cleared", "kind": "gate", "ageMs": 1})):
            with self.subTest(field=field):
                (self.state / "workflows.jsonl").write_text("".join(json.dumps(dict(fields, utc=stamp)) + "\n" for stamp in stamps), encoding="utf-8")
                done = self.view("--gate-measures")
                self.assertEqual(done.returncode, 0, done.stderr)
                logged = self.rows()[-1][field]
                self.assertEqual(logged["dup-refused"] if field == "workflow_rows_24h" else logged, 1)

    def test_gate_measures_with_no_workflows_jsonl_counts_zero_rows_and_an_unreadable_one_is_unknown_and_partial(self):
        done = self.view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sum(self.rows()[0]["workflow_rows_24h"].values()), 0)
        self.assertIn("last 24 h: none", done.stdout)
        log = self.state / "workflows.jsonl"
        for name, damage in (("not UTF-8", lambda: log.write_bytes(b"\xff\n")), ("a folder", lambda: (log.unlink(), log.mkdir()))):
            with self.subTest(name=name):
                damage()
                bad = self.view("--gate-measures")
                self.assertEqual(bad.returncode, 1)
                self.assertIsNone(self.rows()[-1]["workflow_rows_24h"])
                self.assertEqual(self.rows()[-1]["outcome"], "partial")
                self.assertIn("workflows.jsonl", self.rows()[-1]["workflow_rows_error"])
                self.assertIn("last 24 h: unknown", bad.stdout)

    def test_a_card_folded_by_folded_cards_needs_no_match_call_and_shows_on_its_gate_line(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "approve-plan", "Approve the plan?", folded=["r-c"]),
                                                 card_entry("r-c", "Card for the plan", "r-g:approve-plan")])
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertEqual(len(parts["Needs you"]), 2)
        self.assertIn("(card r-c)", parts["Needs you"][1])
        self.assertNotIn("[card r-c]", done.stdout)
        self.assertEqual(self.oi_calls_made(), [["--json"], ["--measures", "--json"]])
        self.assertEqual(self.rows()[0]["gate_duplicates_top_block"], 0)

    def test_a_folded_card_with_no_top_level_card_entry_still_shows_on_its_gate_line(self):
        # open-items --json (step 3) leaves a folded card out of the top-level list: its gate's folded_cards is the only record.
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "approve-plan", "Approve the plan?", folded=["r-c"])])
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertEqual(len(parts["Needs you"]), 2)
        self.assertIn("(card r-c)", parts["Needs you"][1])
        self.assertNotIn("[card r-c]", done.stdout)
        self.assertEqual(self.oi_calls_made(), [["--json"], ["--measures", "--json"]])
        self.assertEqual(self.rows()[0]["gate_duplicates_top_block"], 0)

    def test_a_paused_run_item_with_no_key_field_still_joins_its_card_by_dict_key(self):
        self.add_run("r-p", "change", "stopped-build", status="paused", detail="stopped")
        self.oi["json"]["stdout"] = json.dumps([card_entry("r-p", "Stopped, what now?", "item-p")])
        self.write_items(raw=json.dumps({"version": 1, "items": {"item-p": {"kind": "paused-run", "runId": "r-p",
                                                                             "firstSeen": "2026-12-08T08:00:00Z"}}}).encode())
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertEqual(parts["Needs you"][1:], ["1. [card r-p] Stopped, what now? — rec: none — no link"])
        self.assertNotIn("[r-p] waiting", done.stdout)
        self.assertEqual(self.rows()[0]["open_items_orphan"], 0)

    def test_a_match_naming_a_gate_not_in_the_json_list_leaves_the_card_under_needs_you(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "ask", "Owner?"), card_entry("r-c", "Card?", "x")])
        self.oi["match"] = {"exit": 0, "stdout": json.dumps({"gate": "r-missing:ask", "rule": "item"})}
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertEqual(len(parts["Needs you"]), 3)
        self.assertIn("1. [card r-c] Card? — rec: none — no link", parts["Needs you"])
        self.assertEqual(self.rows()[0]["gate_fold_errors"], 0)

    def test_an_agent_gate_with_no_asked_at_is_stuck_and_sorts_first(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-a", "agent-ask", "Agent?", mover="agent", asked=None),
                                                 gate_entry("r-stale", "agent-ask", "Old agent?", mover="agent", asked="2026-12-08T10:00:00Z")])
        parts = self.sections(self.view().stdout)
        self.assertEqual(parts["Stuck"][1:], ["- [r-a:agent-ask] waiting on (thread unknown) — age unknown",
                                              "- [r-stale:agent-ask] waiting on (thread unknown) — age 10h, over 4 h"])

    def test_both_reads_failing_nulls_every_field_that_can_be_null(self):
        self.oi["json"] = {"exit": 1, "stdout": "", "stderr": "boom"}
        self.oi["measures"] = {"exit": 1, "stdout": "", "stderr": "nope"}
        done = self.view()
        self.assertEqual(done.returncode, 0, done.stderr)
        row = self.rows()[0]
        self.assertEqual(row["outcome"], "partial")
        for field in ("gate_missed", "gate_missed_max_age_h", "gate_unmapped", "gate_duplicates", "gate_duplicates_top_block", "gate_table_missing"):
            self.assertIsNone(row[field], field)
        self.assertIn("open-items --json exit 1: boom", row["gate_measures_error"])
        self.assertIn("open-items --measures exit 1: nope", row["gate_measures_error"])
        self.assertNotIn("open_items_unmatched_gates", row)

    def test_table_missing_keeps_the_counts_when_measures_exits_0_or_2(self):
        for code in (0, 2):
            with self.subTest(measures_exit=code):
                self.oi["json"] = {"exit": 2, "stdout": json.dumps([gate_entry("r-g", "ask", "Owner?", mover="unknown")]),
                                   "stderr": "open-items: Gate table missing: /x\n"}
                self.oi["measures"] = {"exit": code, "stdout": ZERO_MEASURES}
                done = self.view()
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("- Gate table missing: /x", self.sections(done.stdout)["Stuck"])
                row = self.rows()[-1]
                self.assertEqual((row["gate_table_missing"], row["gate_missed"], row["gate_unmapped"], row["outcome"]), (True, 0, 0, "ok"))

    def test_needs_you_above_with_a_failed_json_read_ignores_the_flag_and_lists_every_question(self):
        self.oi["json"] = {"exit": 1, "stdout": "", "stderr": "boom"}
        questions = [{"runId": "r-g", "name": "ask", "askedAt": "2026-12-08T19:00:00Z", "request": {"title": "Owner?", "links": []}}]
        self.add_questions(questions)
        done = self.view("--needs-you-above")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("listed above by open-items", done.stdout)
        self.assertIs(self.rows()[0]["needs_you_above"], False)
        self.assertIn("- [r-g:ask] Owner? — rec: none — no link", self.sections(done.stdout)["Stuck"])

    def test_a_paused_run_with_a_12_hour_ladder_card_shows_once_and_is_no_orphan(self):
        self.add_run("r-p", "change", "stopped-build", status="paused", detail="stopped")
        self.oi["json"]["stdout"] = json.dumps([card_entry("r-p", "Stopped, what now?", "item-p")])
        self.write_items(keyed(item("paused-run", "item-p", "r-p", "2026-12-08T08:00:00Z")))
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertEqual(parts["Needs you"][1:], ["1. [card r-p] Stopped, what now? — rec: none — no link"])
        self.assertEqual(parts["Waiting"], ["**Waiting (0)**", "Nothing."])
        self.assertEqual(parts["Stuck"], ["**Stuck (0)**", "Nothing."])
        row = self.rows()[0]
        self.assertEqual((row["open_items_orphan"], row["open_items_unmatched_paused"]), (0, 0))

    def test_a_page_backed_gate_with_no_link_says_page_not_given(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-p", "page-ask", "Read the page?", page=True)])
        done = self.view()
        self.assertIn("1. [r-p:page-ask] Read the page? — rec: none — page: not given", done.stdout)

    def test_a_needs_you_gate_line_shows_its_recommendation_also_and_link(self):
        gate = gate_entry("r-g", "ask", "Owner?", links=["https://x/p"], recommendation="A")
        gate["also_recommended"] = [{"text": "B"}]
        self.oi["json"]["stdout"] = json.dumps([gate])
        done = self.view()
        self.assertIn("1. [r-g:ask] Owner? — rec: A; also: B — https://x/p", done.stdout)

    def test_an_agent_gate_waits_at_3_hours_and_is_stuck_at_5(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-w", "agent-ask", "Wait?", mover="agent", asked="2026-12-08T17:00:00Z"),
                                                 gate_entry("r-s", "agent-ask", "Stuck?", mover="agent", asked="2026-12-08T15:00:00Z")])
        parts = self.sections(self.view().stdout)
        self.assertEqual(parts["Waiting"][1], "- [r-w:agent-ask] waiting on (thread unknown)")
        self.assertEqual(parts["Stuck"][1], "- [r-s:agent-ask] waiting on (thread unknown) — age 5h, over 4 h")

    def test_a_card_matched_to_an_unknown_mover_gate_stays_under_needs_you_in_full(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "repair", "Repair?", mover="unknown"),
                                                 card_entry("r-c", "Card for the repair", "r-g:repair", links=["https://x/c"], recommendation="go")])
        self.oi["match"] = {"exit": 0, "stdout": json.dumps({"gate": "r-g:repair", "rule": "item"})}
        done = self.view()
        parts = self.sections(done.stdout)
        self.assertIn("1. [card r-c] Card for the repair — rec: go — https://x/c", parts["Needs you"])
        self.assertIn("- [r-g:repair] Repair? — mover unknown", parts["Stuck"])
        self.assertEqual(self.rows()[0]["gate_duplicates_top_block"], 0)

    def test_needs_you_above_with_the_table_missing_and_the_real_open_items_shows_each_handle_once_across_both(self):
        """The general check-in: the real open-items text list, then fleet view with --needs-you-above, over the same questions. The
        stand-ins are only t3 (workflow questions and ended runs) and decision-answer (a one-card printer). Without the flag fleet view repeats the
        handles; with it, each handle is in exactly one of the two outputs."""
        self.add_run("r-c", "decision", "card", status="waiting")
        questions = [
            {"runId": "r-g", "name": "ask", "askedAt": "2026-12-08T18:00:00Z", "request": {"title": "Owner?", "links": []}},
            {"runId": "r-u", "name": "repair-stop-gaps-r1", "askedAt": "2026-12-08T17:00:00Z", "request": {"title": "Repair?", "links": []}},
            {"runId": "r-c", "name": "card", "askedAt": "2026-12-08T19:00:00Z", "request": {"title": "Card?", "kind": "decision", "links": []}},
        ]
        self.add_questions(questions)
        t3 = self.dir / "t3"
        (self.dir / "questions.json").write_text(json.dumps(questions))
        t3.write_text('#!/bin/sh\ncase "$1 $2" in\n  "workflow questions") cat "$QUESTIONS";;\n'
                      '  "workflow list") echo "[]";;\n  *) exit 1;;\nesac\n')
        t3.chmod(0o755)
        stub = self.dir / "decision-answer"
        stub.write_text("#!/bin/sh\nprintf '1. Card?\\n   runId: r-c   name: card\\n'\n", encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        real = {"FLEET_VIEW_OPEN_ITEMS": str(REAL_OPEN_ITEMS), "DECISION_T3_BIN": str(t3), "QUESTIONS": str(self.dir / "questions.json"), "OPEN_ITEMS_DECISION_ANSWER_BIN": str(stub),
                "DECISION_CLI_LOG": str(self.dir / "decision-cli.jsonl"), "XDG_STATE_HOME": str(self.dir / "xdg")}
        listed = subprocess.run([str(REAL_OPEN_ITEMS)], capture_output=True, text=True, env=self.env(**real), check=False, timeout=30)
        self.assertIn(listed.returncode, (0, 2), listed.stderr)
        self.assertIn("Gate table missing:", listed.stdout)
        gates = re.findall(r"^\d+\. \[([^\]]+)\]", listed.stdout, re.M)
        gate_runs = {g.split(":")[0] for g in gates}
        cards = ["card " + run_id for run_id in re.findall(r"^   runId: (\S+)", listed.stdout, re.M) if run_id not in gate_runs]  # a gate has a footer too
        self.assertEqual((gates, cards), (["r-g:ask", "r-u:repair-stop-gaps-r1"], ["card r-c"]))
        open_items_handles = gates + cards

        plain = self.view(env_extra=real)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("[r-g:ask]", plain.stdout)  # without the flag fleet view prints the same handles again
        self.assertIn("[card r-c]", plain.stdout)

        flagged = self.view("--needs-you-above", env_extra=real)
        self.assertEqual(flagged.returncode, 0, flagged.stderr)
        parts = self.sections(flagged.stdout)
        self.assertEqual(parts["Needs you"][1], "1 listed above by open-items.")
        self.assertIn("- 2 gates with mover unknown: listed above by open-items", parts["Stuck"])
        self.assertIn("- Gate table missing: %s" % (self.dir / "gate-movers.json"), parts["Stuck"])
        view_handles = re.findall(r"\[([^\]]+)\]", flagged.stdout)
        self.assertEqual(view_handles, [])
        self.assertEqual(sorted(open_items_handles), sorted(set(open_items_handles)))
        self.assertEqual(self.rows()[-1]["gate_duplicates_top_block"], 0)

if __name__ == "__main__":
    unittest.main()

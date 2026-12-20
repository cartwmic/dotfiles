"""Focused tests for workflow_clients/fleet_sources.py, SQLite fleet-view, and deterministic coordinator-digest."""
import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
WC = REPO / "dot_local/share/agent-harness/workflow_clients"
if str(WC) not in sys.path:
    sys.path.insert(0, str(WC))
import fleet_sources as fs  # noqa: E402

FLEET_VIEW = REPO / "dot_local/bin/executable_fleet-view"
DIGEST = REPO / "dot_local/bin/executable_coordinator-digest"
NOW = datetime.datetime(2026, 12, 20, 14, 0, 0, tzinfo=datetime.timezone.utc)
NOW_ISO = "2026-12-20T14:00:00Z"


def make_db(path):
    """Expose recorded-shape read-only views over the test's own fixture table."""
    con = sqlite3.connect(str(path))
    con.executescript("""
        CREATE TABLE fixture_rows (kind TEXT, data TEXT);
        CREATE VIEW projection_projects AS
            SELECT data->>'$.project_id' project_id,
                   data->>'$.workspace_root' workspace_root,
                   data->>'$.title' title,
                   data->>'$.deleted_at' deleted_at
            FROM fixture_rows WHERE kind = 'project';
        CREATE VIEW orchestration_v2_projection_threads AS
            SELECT data->>'$.thread_id' thread_id,
                   data->>'$.project_id' project_id,
                   data->>'$.title' title,
                   data->>'$.provider_instance_id' provider_instance_id,
                   data->>'$.created_at' created_at,
                   data->>'$.updated_at' updated_at,
                   data->>'$.archived_at' archived_at,
                   data->>'$.deleted_at' deleted_at,
                   data->>'$.payload_json' payload_json
            FROM fixture_rows WHERE kind = 'thread';
        CREATE VIEW orchestration_v2_projection_runs AS
            SELECT data->>'$.run_id' run_id,
                   data->>'$.thread_id' thread_id,
                   CAST(data->>'$.ordinal' AS INTEGER) ordinal,
                   data->>'$.status' status
            FROM fixture_rows WHERE kind = 'run';
        CREATE VIEW orchestration_v2_projection_messages AS
            SELECT data->>'$.message_id' message_id,
                   data->>'$.thread_id' thread_id,
                   data->>'$.role' role,
                   data->>'$.created_at' created_at,
                   data->>'$.payload_json' payload_json
            FROM fixture_rows WHERE kind = 'message';
        CREATE VIEW workflow_runs AS
            SELECT data->>'$.run_id' run_id,
                   data->>'$.workflow' workflow,
                   data->>'$.title' title,
                   data->>'$.status' status,
                   data->>'$.detail' detail,
                   data->>'$.result_json' result_json,
                   data->>'$.started_at' started_at,
                   data->>'$.ended_at' ended_at
            FROM fixture_rows WHERE kind = 'workflow_run';
        CREATE VIEW workflow_steps AS
            SELECT data->>'$.run_id' run_id,
                   data->>'$.name' name,
                   data->>'$.result_json' result_json
            FROM fixture_rows WHERE kind = 'workflow_step';
        CREATE VIEW workflow_waits AS
            SELECT data->>'$.run_id' run_id,
                   data->>'$.name' name,
                   data->>'$.workflow' workflow,
                   data->>'$.request_json' request_json,
                   data->>'$.opened_at' opened_at,
                   data->>'$.signalled_at' signalled_at
            FROM fixture_rows WHERE kind = 'workflow_wait';
    """)
    for proj in (
        {"project_id": "p-hq", "workspace_root": "/home/u/.local/share/coordinator-workspace", "title": "personal hq", "deleted_at": None},
        {"project_id": "p-dot", "workspace_root": "/home/u/.local/share/chezmoi", "title": "chezmoi", "deleted_at": None},
    ):
        con.execute("INSERT INTO fixture_rows VALUES ('project', ?)", (json.dumps(proj),))
    con.commit()
    return con


def add_thread(con, tid, project_id, title, prov, updated_at, *, created_by="agent", parent=None, settled_at=None, prs=(), msg=None, run_status="completed"):
    payload = {
        "createdBy": created_by,
        "lineage": {"parentThreadId": parent, "relationshipToParent": "subagent" if parent else None, "rootThreadId": parent or tid},
        "settledAt": settled_at,
        "pullRequests": list(prs),
    }
    con.execute(
        "INSERT INTO fixture_rows VALUES ('thread', ?)",
        (json.dumps({
            "thread_id": tid, "project_id": project_id, "title": title, "provider_instance_id": prov,
            "created_at": updated_at, "updated_at": updated_at, "archived_at": None, "deleted_at": None,
            "payload_json": json.dumps(payload),
        }),),
    )
    con.execute(
        "INSERT INTO fixture_rows VALUES ('run', ?)",
        (json.dumps({"run_id": "run-" + tid, "thread_id": tid, "ordinal": 1, "status": run_status}),),
    )
    if msg is not None:
        con.execute(
            "INSERT INTO fixture_rows VALUES ('message', ?)",
            (json.dumps({"message_id": "msg-" + tid, "thread_id": tid, "role": "assistant", "created_at": updated_at, "payload_json": json.dumps({"text": msg})}),),
        )


def pr_obj(repo, number, state="open", url=None):
    return {
        "host": "github.com",
        "repository": repo,
        "number": number,
        "url": url or f"https://github.com/{repo}/pull/{number}",
        "snapshot": {"state": state, "title": f"PR {number}"},
    }


class FleetSourcesPure(unittest.TestCase):
    def test_parse_since_accepts_expected_formats_and_rejects_garbage(self):
        self.assertEqual(fs.parse_since("24h", NOW), NOW - datetime.timedelta(hours=24))
        self.assertEqual(fs.parse_since("30m", NOW), NOW - datetime.timedelta(minutes=30))
        self.assertEqual(fs.parse_since("7d", NOW), NOW - datetime.timedelta(days=7))
        self.assertEqual(fs.parse_since("24 hours ago", NOW), NOW - datetime.timedelta(hours=24))
        self.assertEqual(fs.parse_since("2 days ago", NOW), NOW - datetime.timedelta(days=2))
        self.assertEqual(fs.parse_since("yesterday", NOW), datetime.datetime(2026, 12, 19, 0, 0, tzinfo=datetime.timezone.utc))
        self.assertEqual(fs.parse_since("yesterday 09:30", NOW), datetime.datetime(2026, 12, 19, 9, 30, tzinfo=datetime.timezone.utc))
        self.assertEqual(fs.parse_since("2026-12-20T10:00:00Z", NOW), datetime.datetime(2026, 12, 20, 10, 0, tzinfo=datetime.timezone.utc))
        self.assertEqual(fs.parse_since("2026-12-19", NOW), datetime.datetime(2026, 12, 19, 0, 0, tzinfo=datetime.timezone.utc))
        for bad in ("", "0h", "-5m", "1000000000d", "not-a-time", "yesterday 25:00"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fs.parse_since(bad, NOW)

    def test_is_lead_thread_is_purely_structural_and_filters_non_leads(self):
        ok = {"createdBy": "agent", "lineage": {"parentThreadId": None}}
        for tid in ("mcp:launch:ag", "mcp:codex-1", "thread:deadbeef", "thread:s1234"):
            self.assertTrue(fs.is_lead_thread(tid, ok, coordinator_id="coord-1", steward_ids=frozenset({"st-1"})))
        self.assertFalse(fs.is_lead_thread("coord-1", ok, coordinator_id="coord-1"))
        self.assertFalse(fs.is_lead_thread("st-1", ok, steward_ids=frozenset({"st-1"})))
        self.assertFalse(fs.is_lead_thread("wf-1", {"createdBy": "system", "lineage": {"parentThreadId": None}}))
        self.assertFalse(fs.is_lead_thread("mcp:user", {"createdBy": "user", "lineage": {"parentThreadId": None}}))
        self.assertFalse(fs.is_lead_thread("mcp:child", {"createdBy": "agent", "lineage": {"parentThreadId": "mcp:parent"}}))

    def test_is_parked_lead_keeps_active_running_open_pr_and_linked_run_leads_visible(self):
        old = "2026-12-17T10:00:00Z"
        self.assertTrue(fs.is_parked_lead({"updatedAt": old, "status": "completed", "pullRequests": []}, NOW))
        self.assertFalse(fs.is_parked_lead({"updatedAt": old, "status": "running", "pullRequests": []}, NOW))
        self.assertFalse(fs.is_parked_lead({"updatedAt": old, "status": "completed", "pullRequests": fs.normalize_prs([pr_obj("o/r", 1)])}, NOW))
        self.assertFalse(fs.is_parked_lead({"updatedAt": old, "status": "completed", "pullRequests": []}, NOW, has_active_run=True))
        self.assertFalse(fs.is_parked_lead({"updatedAt": "2026-12-20T13:00:00Z", "status": "completed", "pullRequests": []}, NOW))

    def test_actions_counts_land_and_override_receipts_and_clears_stale_refusal(self):
        cutoff = NOW - datetime.timedelta(hours=24)
        lines = [
            # Old merge outside window
            json.dumps({"ts": "2026-12-18T10:00:00Z", "change_id": "c0", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [1], "merge_sha": "a" * 40}),
            # Intermediate review row must not count as terminal
            json.dumps({"ts": "2026-12-20T10:00:00Z", "change_id": "c1", "action": "land", "stage": "review", "outcome": "refused", "repo": "o/r", "prs": [2], "reason": "step"}),
            # PR 2 refused then merged -> cleared from latest_refusal
            json.dumps({"ts": "2026-12-20T10:01:00Z", "change_id": "c1", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [2], "failed_stage": "review", "reason": "old failure"}),
            json.dumps({"ts": "2026-12-20T10:05:00Z", "change_id": "c2", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [2], "merge_sha": "b" * 40}),
            # Duplicate terminal record counted once; spaced JSON and malformed prs must not crash.
            json.dumps({"ts": "2026-12-20T10:05:00Z", "change_id": "c2", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [2], "merge_sha": "b" * 40}, indent=None),
            '{"ts": "2026-12-20T10:06:00Z", "change_id": "c-spaced", "action": "land", "stage" : "result", "outcome": "merged", "repo": "o/r", "prs": [5], "merge_sha": "' + "e" * 40 + '"}',
            json.dumps({"ts": "2026-12-20T10:07:00Z", "change_id": "c-bad-prs", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": 99, "failed_stage": "load", "reason": "bad shape"}),
            # Override receipt counts as landed
            json.dumps({"ts": "2026-12-20T11:00:00Z", "change_id": "c3", "action": "owner-override", "stage": "result", "outcome": "approved", "repo": "o/r", "prs": [3], "merge_sha": "c" * 40}),
            # PR 4 refused twice with mixed UTC offsets: +02:00 14:30 == 12:30Z (newer than 12:45+01:00 == 11:45Z).
            json.dumps({"ts": "2026-12-20T12:45:00+01:00", "change_id": "c4", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [4], "failed_stage": "ci", "reason": "first"}),
            json.dumps({"ts": "2026-12-20T14:30:00+02:00", "change_id": "c5", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [4], "failed_stage": "review", "reason": "second"}),
            # Older refusal appearing AFTER merge in file order must NOT restore stale refusal
            json.dumps({"ts": "2026-12-20T09:00:00Z", "change_id": "c6", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [2], "failed_stage": "review", "reason": "stale-after-merge"}),
        ]
        parsed = fs.parse_actions_lines(lines, cutoff)
        self.assertEqual(len(parsed["merged"]), 3)
        self.assertEqual(len(parsed["refused"]), 5)
        self.assertNotIn(("o/r", 2), parsed["latest_refusal"])
        self.assertNotIn(("other/repo", 4), parsed["latest_refusal"])
        self.assertEqual(parsed["latest_refusal"][("o/r", 4)]["reason"], "second")
        # Latest refusal must sort first by parsed UTC datetime, not raw timestamp string.
        self.assertEqual(parsed["refused"][0]["change_id"], "c5")

    def test_workflow_alerts_uses_explicit_outcomes_and_omits_non_alerts(self):
        cutoff = NOW - datetime.timedelta(hours=24)
        lines = [
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "quiet"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "healthy"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "no-alerts"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "steward-x-list", "outcome": "skipped-disabled"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "decision", "outcome": "timeout"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "alerted:ack", "detail": "2 faults"}),
        ]
        alerts = fs.parse_workflow_alerts(lines, cutoff)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["detail"], "2 faults")

    def test_format_digest_is_quiet_on_zero_signal_round_trips_header_and_notes_overflow(self):
        import re
        cutoff = NOW - datetime.timedelta(hours=24)
        quiet = fs.format_digest("24h", cutoff, NOW,
                                 landed=[], refused=[], closed_leads=[], decisions=[], alerts=[], fyis=[])
        self.assertEqual(quiet, "Nothing new since 24h.\n")
        fyis = fs.parse_unsent_fyis("# State\n## Unsent FYIs\n- First note\n- None.\n")
        self.assertEqual(len(fyis), 1)
        # Unchanged note older than the window must stay quiet when there is no other signal.
        older_mtime = (NOW - datetime.timedelta(hours=30)).timestamp()
        quiet_stale = fs.format_digest("24h", cutoff, NOW,
                                       landed=[], refused=[], closed_leads=[], decisions=[], alerts=[], fyis=fyis,
                                       state_mtime=older_mtime)
        self.assertEqual(quiet_stale, "Nothing new since 24h.\n")
        # Inside the requested window (14h ago inside 24h window): shown without arbitrary >12h flag, header round-trips parse_since.
        inside_mtime = (NOW - datetime.timedelta(hours=14)).timestamp()
        text = fs.format_digest("24h", cutoff, NOW,
                                landed=[], refused=[], closed_leads=[], decisions=[], alerts=[], fyis=fyis,
                                state_mtime=inside_mtime)
        self.assertNotIn("stale >12h", text)
        self.assertIn("unverified", text)
        self.assertIn(f"`[{fyis[0]['id']}]`", text)
        header_match = re.search(r"\((\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z)\)", text.splitlines()[0])
        self.assertIsNotNone(header_match)
        self.assertEqual(fs.parse_since(header_match.group(1), NOW), NOW)
        # Older note shown alongside other signal is marked "older than window".
        with_signal = fs.format_digest("24h", cutoff, NOW,
                                       landed=[], refused=[], closed_leads=[{"threadId": "t1", "title": "Lead"}],
                                       decisions=[], alerts=[], fyis=fyis, state_mtime=older_mtime)
        self.assertIn("older than window", with_signal)
        many = [{"runId": f"r{i}", "key": f"k{i}", "choice": "ok"} for i in range(12)]
        overflow = fs.format_digest("24h", cutoff, NOW,
                                    landed=[], refused=[], closed_leads=[], decisions=many, alerts=[], fyis=[])
        self.assertIn("**Decisions (12)**", overflow)
        self.assertIn("→ ok", overflow)
        self.assertIn("- k11 → ok", overflow)

    def test_fleet_view_format_refusal_note(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("fleet_view_mod", str(FLEET_VIEW))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        long_reason = "Address review findings for #2064: " + "x" * 90
        note = mod.format_refusal_note({"failed_stage": "review", "reason": long_reason})
        self.assertTrue(note.startswith(" (land refused at review: xxx"))
        self.assertTrue(note.endswith("…)"))
        self.assertLessEqual(len(note), len(" (land refused at review: )") + 60)
        self.assertEqual(mod.format_refusal_note({"failed_stage": "", "reason": ""}), " (land refused at land)")


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="fleet-sources-"))
        cls.db = cls.tmp / "statev2.sqlite"
        (cls.tmp / "environment-id").write_text("env-test\n", encoding="utf-8")
        cls.ops = cls.tmp / "state/agent-ops"
        cls.coord = cls.tmp / "state/coordinator"
        cls.ops.mkdir(parents=True)
        cls.coord.mkdir(parents=True)
        (cls.ops / "coordinator-thread-id").write_text("coord-1\n", encoding="utf-8")
        (cls.ops / "steward-threads.json").write_text(json.dumps({"s": "mcp:steward-1"}), encoding="utf-8")
        cls.state_md = cls.tmp / "STATE.md"
        cls.oi = cls.tmp / "open-items"
        cls.oi.write_text("#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps({'primary':{'missed_count':0,'max_age_h':0,'table_missing':False},'duplicates':0,'unmapped':{'log_rows':0,'open_gates_without_row':0}} if '--measures' in sys.argv else []))\n", encoding="utf-8")
        cls.oi.chmod(cls.oi.stat().st_mode | stat.S_IXUSR)

        con = make_db(cls.db)
        add_thread(con, "coord-1", "p-hq", "Coordinator", "antigravity", "2026-12-20T13:55:00Z")
        add_thread(con, "mcp:steward-1", "p-hq", "Steward", "antigravity", "2026-12-20T13:55:00Z")
        add_thread(con, "workflow:step-1", "p-dot", "Workflow step", "antigravity", "2026-12-20T13:55:00Z", created_by="system")
        add_thread(con, "thread:delegated-1", "p-dot", "Delegated", "codex", "2026-12-20T13:55:00Z", parent="mcp:ag-lead")
        add_thread(con, "mcp:child", "p-dot", "Child", "codex", "2026-12-20T13:55:00Z", parent="mcp:ag-lead")
        add_thread(con, "user-main", "p-hq", "Main", "antigravity", "2026-12-20T13:55:00Z", created_by="user")
        add_thread(con, "mcp:ag-lead", "p-dot", "Dotfiles active lead", "antigravity", "2026-12-20T13:50:00Z",
                   prs=[pr_obj("cartwmic/dotfiles", 2064)], msg="Waiting on review.", run_status="running")
        add_thread(con, "mcp:other-repo-lead", "p-dot", "Other repo lead", "codex", "2026-12-20T13:45:00Z",
                   prs=[pr_obj("cartwmic/other-repo", 2064)], msg="Same PR num.")
        add_thread(con, "mcp:old-pr-lead", "p-dot", "Old open PR lead", "codex", "2026-12-17T09:00:00Z",
                   prs=[pr_obj("cartwmic/dotfiles", 2099)], msg="Open PR keeps me visible.")
        add_thread(con, "mcp:codex-lead", "p-hq", "Codex active lead", "codex", "2026-12-20T13:00:00Z", msg="All good.")
        add_thread(con, "mcp:parked-lead", "p-hq", "Parked 3d lead", "seat-lead", "2026-12-17T10:00:00Z", msg="Parked.")
        add_thread(con, "mcp:run-lead", "p-hq", "Old linked run lead", "codex", "2026-12-17T08:00:00Z", msg="Waiting on run.")
        add_thread(con, "mcp:closed-lead", "p-hq", "Closed lead", "codex", "2026-12-20T12:00:00Z", settled_at="2026-12-20T12:00:00Z", msg="Done.")
        # Non-UTC offset: 2026-12-19T13:30:00-01:00 == 2026-12-19T14:30:00Z (inside 24h window from 2026-12-20T14:00:00Z).
        add_thread(con, "mcp:tz-closed-lead", "p-hq", "Offset closed lead", "codex", "2026-12-19T13:30:00-01:00", settled_at="2026-12-19T13:30:00-01:00", msg="TZ done.")
        con.execute("INSERT INTO fixture_rows VALUES ('workflow_run', ?)", (json.dumps({
            "run_id": "wf-active-1", "workflow": "vouch", "title": "vouch demo", "status": "running",
            "detail": "checking", "result_json": None, "started_at": "2026-12-20T13:00:00Z", "ended_at": None,
        }),))
        con.execute("INSERT INTO fixture_rows VALUES ('workflow_run', ?)", (json.dumps({
            "run_id": "wf-chg-ok", "workflow": "change", "title": "change ok", "status": "completed",
            "detail": None, "result_json": json.dumps({"outcome": "completed"}), "started_at": "2026-12-20T10:00:00Z", "ended_at": "2026-12-20T10:30:00Z",
        }),))
        con.execute("INSERT INTO fixture_rows VALUES ('workflow_run', ?)", (json.dumps({
            "run_id": "wf-chg-fail", "workflow": "change", "title": "change fail", "status": "failed",
            "detail": None, "result_json": json.dumps({"outcome": "failed"}), "started_at": "2026-12-20T09:00:00Z", "ended_at": "2026-12-20T09:30:00Z",
        }),))
        con.execute("INSERT INTO fixture_rows VALUES ('workflow_step', ?)", (json.dumps({
            "run_id": "wf-active-1", "name": "resolve-thread", "result_json": json.dumps({"threadId": "mcp:run-lead"}),
        }),))
        con.execute("INSERT INTO fixture_rows VALUES ('workflow_run', ?)", (json.dumps({
            "run_id": "dec-ended-1", "workflow": "decision", "title": "Ship it?", "status": "completed",
            "detail": None, "result_json": json.dumps({"key": "k-ship", "outcome": "answered", "choice": "approve"}),
            "started_at": "2026-12-20T11:00:00Z", "ended_at": "2026-12-20T11:30:00Z",
        }),))
        con.execute("INSERT INTO fixture_rows VALUES ('workflow_wait', ?)", (json.dumps({
            "run_id": "wf-wait-1", "name": "decision", "workflow": "decision",
            "request_json": json.dumps({"title": "Open card?"}), "opened_at": "2026-12-20T13:00:00Z", "signalled_at": None,
        }),))
        con.commit()
        con.close()

        (cls.coord / "actions.jsonl").write_text("\n".join([
            json.dumps({"ts": "2026-12-20T11:00:00Z", "change_id": "m1", "action": "land", "stage": "result", "outcome": "merged", "repo": "cartwmic/dotfiles", "prs": [2063], "merge_sha": "d" * 40}),
            json.dumps({"ts": "2026-12-20T12:00:00Z", "change_id": "r1", "action": "land", "stage": "result", "outcome": "refused", "repo": "cartwmic/dotfiles", "prs": [2064], "failed_stage": "review", "reason": "Address review findings for #2064: astra extras"}),
        ]) + "\n", encoding="utf-8")

        cls.env = {
            **os.environ,
            "XDG_STATE_HOME": str(cls.tmp / "state"),
            "FLEET_VIEW_T3_DB": str(cls.db),
            "FLEET_VIEW_STATE": str(cls.ops),
            "FLEET_VIEW_COORDINATOR_DIR": str(cls.coord),
            "FLEET_VIEW_OPEN_ITEMS": str(cls.oi),
            "FLEET_VIEW_LOG": str(cls.ops / "fleet.jsonl"),
            "FLEET_VIEW_NOW": NOW_ISO,
            "COORDINATOR_DIGEST_DB": str(cls.db),
            "COORDINATOR_DIGEST_STATE_MD": str(cls.state_md),
            "COORDINATOR_DIGEST_COORDINATOR_DIR": str(cls.coord),
            "COORDINATOR_DIGEST_NOW": NOW_ISO,
            "DECISION_CLI_LOG": str(cls.ops / "decision-cli.jsonl"),
        }

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        for p in (self.ops / "fleet.jsonl", self.ops / "decision-cli.jsonl", self.state_md):
            if p.exists():
                p.unlink()

    def test_connect_ro_refuses_writes(self):
        con = fs.connect_ro(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("CREATE TABLE should_fail (x INT)")
        finally:
            con.close()

    def test_fleet_view_sqlite_discovers_all_instances_counts_land_and_folds_parked(self):
        r = subprocess.run([sys.executable, str(FLEET_VIEW), "--door", "test"], env=self.env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn("[Dotfiles active lead](t3-thread://v2/env-test/mcp:ag-lead)", out)
        self.assertIn("Codex active lead", out)
        self.assertIn("Old open PR lead", out)
        self.assertIn("Old linked run lead", out)
        self.assertIn("demo: checking", out)
        self.assertIn("land refused at review: astra extras", out)
        # Same PR number in another repo must NOT inherit cartwmic/dotfiles#2064's refusal.
        other_line = next(line for line in out.splitlines() if "Other repo lead" in line)
        self.assertNotIn("astra extras", other_line)
        self.assertIn("2 leads closed · 1 merged · 1 refused · 1 built · 1 ended without finishing", out)
        self.assertIn("Parked (>24h idle): 1 lead", out)
        self.assertNotIn("Parked 3d lead", out)
        for absent in ("Workflow step", "Delegated", "Child", "Steward", "- Main —"):
            self.assertNotIn(absent, out)

        # --all expands parked leads
        r_all = subprocess.run([sys.executable, str(FLEET_VIEW), "--door", "test", "--all"], env=self.env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r_all.returncode, 0, r_all.stderr)
        self.assertIn("Parked 3d lead", r_all.stdout)
        self.assertNotIn("run `fleet-view --all` to list", r_all.stdout)

        rows = [json.loads(l) for l in (self.ops / "fleet.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual((rows[0]["outcome"], rows[0]["projects_unread"], rows[0]["open"], rows[0]["merged_24h"], rows[0]["refused_24h"], rows[0]["closed_24h"], rows[0]["show_all"], rows[0]["source"]), ("ok", 0, 6, 1, 1, 2, False, "sqlite"))
        self.assertEqual((rows[1]["show_all"], rows[1]["source"]), (True, "sqlite"))

    def test_coordinator_digest_is_deterministic_never_calls_t3_and_never_mutates_state_md(self):
        original = "# State\n\n## Unsent FYIs\n- Check backup job\n"
        self.state_md.write_text(original, encoding="utf-8")
        old_mtime = (NOW - datetime.timedelta(hours=2)).timestamp()
        os.utime(self.state_md, (old_mtime, old_mtime))
        before = self.state_md.stat().st_mtime_ns

        env = dict(self.env, DECISION_T3_BIN=str(self.tmp / "nonexistent-t3"))
        r = subprocess.run([sys.executable, str(DIGEST)], env=env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.state_md.read_text(encoding="utf-8"), original)
        self.assertEqual(self.state_md.stat().st_mtime_ns, before)
        self.assertIn("merged cartwmic/dotfiles #2063", r.stdout)
        self.assertIn("refused cartwmic/dotfiles #2064", r.stdout)
        self.assertIn("Closed lead", r.stdout)
        self.assertIn("Offset closed lead", r.stdout)
        self.assertIn("k-ship → approve", r.stdout)
        self.assertIn("Check backup job", r.stdout)
        self.assertIn("unverified", r.stdout)

        rec = json.loads((self.ops / "decision-cli.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((rec["mode"], rec["outcome"], rec["exit"], rec["since"], rec["source_errors"]), ("deterministic", "ok", 0, "24 hours ago", []))
        self.assertEqual(rec["counts"]["landed"], 1)
        self.assertEqual(rec["ids"]["landed"], ["m1"])
        self.assertEqual(rec["ids"]["decisions"], ["dec-ended-1"])
        self.assertEqual(rec["state_age_seconds"], 7200)
        self.assertFalse(rec["state_older_than_window"])
        self.assertIsNotNone(rec["state_mtime"])
        self.assertNotIn("Check backup job", json.dumps(rec))

    def test_fleet_view_warns_on_unreadable_actions_and_fails_closed_on_missing_default_db(self):
        bad_coord = self.tmp / "bad-coord"
        bad_coord.mkdir()
        (bad_coord / "actions.jsonl").mkdir()  # directory causes IsADirectoryError on read
        r_bad = subprocess.run([sys.executable, str(FLEET_VIEW), "--door", "test"],
                               env=dict(self.env, FLEET_VIEW_COORDINATOR_DIR=str(bad_coord)),
                               capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
        self.assertIn("actions.jsonl could not be read:", r_bad.stdout)
        row = json.loads((self.ops / "fleet.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["outcome"], "partial")
        self.assertIn("actions_error", row)

        # Without FLEET_VIEW_T3_DB or FLEET_VIEW_T3, missing default DB must fail closed (exit 1), never fall back to CLI.
        empty_home = self.tmp / "empty-home"
        empty_home.mkdir()
        env_no_db = {k: v for k, v in self.env.items() if k not in ("FLEET_VIEW_T3_DB", "FLEET_VIEW_T3")}
        env_no_db["HOME"] = str(empty_home)
        r_miss = subprocess.run([sys.executable, str(FLEET_VIEW), "--door", "test"],
                                env=env_no_db, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r_miss.returncode, 1)
        self.assertIn("missing", r_miss.stderr)

    def test_coordinator_digest_fails_closed_when_db_missing(self):
        env = dict(self.env, COORDINATOR_DIGEST_DB=str(self.tmp / "missing.sqlite"))
        r = subprocess.run([sys.executable, str(DIGEST)], env=env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Nothing new", r.stdout)
        rec = json.loads((self.ops / "decision-cli.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(rec["outcome"], "cli-error")
        self.assertTrue(rec["source_errors"])

    def test_coordinator_digest_rejects_invalid_since_with_exit_64(self):
        r = subprocess.run([sys.executable, str(DIGEST), "--since", "banana"], env=self.env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r.returncode, 64)
        self.assertIn("accepted:", r.stderr)
        env = dict(self.env, DECISION_T3_BIN=str(self.tmp / "nonexistent-t3"))
        r_llm = subprocess.run([sys.executable, str(DIGEST), "--ask-coordinator", "--since", "banana"], env=env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r_llm.returncode, 64)
        self.assertIn("accepted:", r_llm.stderr)


if __name__ == "__main__":
    unittest.main()

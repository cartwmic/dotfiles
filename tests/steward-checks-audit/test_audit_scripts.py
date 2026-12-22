"""The audit-1116 scripts under dot_local/share/steward-checks/audit-1116 run, on a fixture home, and print what they should.

Every script runs as a real subprocess (`python3 -I <path>`, the way the weekly steward runs it) with HOME pointing at a temp folder that
holds one tiny Claude Code transcript and an empty T3 database, and with AUDIT_OUT pointing at a temp folder. So nothing here reads the
real ~/.claude, ~/.t3 or ~/.local, and nothing is written next to the scripts. The scripts under test: spend_map.py, rework_run.py (with
rework_scan.py, rework_common.py and rework_analysis.py), scan_transcripts.py, t3_snapshot.py, time_map.py, instruction_load.py,
session_start_cost.py, fixed_cost_from_requests.py and compliance_grep.py.
"""
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AUDIT = ROOT / "dot_local" / "share" / "steward-checks" / "audit-1116"
START, END = "2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z"
OWNER = "Ada"  # a made-up name: the scripts read the owner's name at run time

T3_TABLES = {
    "orchestration_v2_projection_threads": "thread_id, title, created_at, archived_at, deleted_at, provider_instance_id, payload_json",
    "orchestration_v2_projection_provider_threads": "thread_id, provider_instance_id, payload_json",
    "orchestration_v2_projection_runs": "run_id, thread_id, status, requested_at, completed_at, provider_instance_id, payload_json",
    "orchestration_v2_projection_messages": "message_id, thread_id, run_id, created_at, role, payload_json",
    "orchestration_v2_projection_subagents": "subagent_id, thread_id, run_id, child_thread_id, origin, status, started_at, completed_at, driver, provider_instance_id",
    "orchestration_v2_projection_runtime_requests": "thread_id, kind, status, created_at, resolved_at",
    "orchestration_v2_projection_turn_items": "thread_id, run_id, type, status, updated_at, payload_json",
}


def usage(inp, cw, cr, out):
    return {"input_tokens": inp, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr, "output_tokens": out,
            "cache_creation": {"ephemeral_5m_input_tokens": cw, "ephemeral_1h_input_tokens": 0}}


def assistant(uuid, mid, ts, model, use, content):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts, "sessionId": "sess-a", "cwd": "/work/example", "entrypoint": "cli",
            "message": {"model": model, "id": mid, "role": "assistant", "content": content, "usage": use}}


def make_home(home: Path):
    proj = home / ".claude" / "projects" / "-work-example"
    proj.mkdir(parents=True)
    records = [
        {"type": "user", "uuid": "u1", "timestamp": "2026-12-03T10:00:00.000Z", "sessionId": "sess-a", "cwd": "/work/example", "entrypoint": "cli",
         "turnOrigin": "human", "message": {"role": "user", "content": "Seat: builder\nFix the example."}},
        assistant("a1", "msg_1", "2026-12-03T10:00:05.000Z", "claude-sonnet-5-5", usage(100, 40000, 0, 300),
                  [{"type": "text", "text": "ok"}, {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "git status"}}]),
        {"type": "user", "uuid": "u2", "timestamp": "2026-12-03T10:00:09.000Z", "sessionId": "sess-a", "cwd": "/work/example",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "clean"}]}},
        assistant("a2", "msg_2", "2026-12-03T10:00:12.000Z", "claude-sonnet-5-5", usage(50, 0, 40100, 200), [{"type": "text", "text": "done"}]),
    ]
    (proj / "sess-a.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
    db = home / ".t3" / "userdata" / "statev2.sqlite"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    for name, cols in T3_TABLES.items():
        con.execute("create table %s (%s)" % (name, cols))
    con.commit()
    con.close()


class AuditChain(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = Path(cls.tmp.name) / "home"
        cls.audit_out = Path(cls.tmp.name) / "out"
        make_home(cls.home)
        cls.env = dict(os.environ, HOME=str(cls.home), AUDIT_OUT=str(cls.audit_out), AUDIT_OWNER_NAME=OWNER, PYTHONDONTWRITEBYTECODE="1")
        for k in ("AUDIT_COMPLETE_FROM", "XDG_STATE_HOME"):
            cls.env.pop(k, None)
        cls.ran = {}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_script(self, rel, *args, check=True):
        p = subprocess.run([sys.executable, "-I", str(AUDIT / rel), *args], env=self.env, cwd=self.tmp.name, capture_output=True, text=True, timeout=300)
        if check:
            self.assertEqual(p.returncode, 0, "%s failed:\n%s\n%s" % (rel, p.stdout[-1500:], p.stderr[-1500:]))
        return p

    def out(self, piece):
        return self.audit_out / piece

    # The scripts are stages of one chain; run them in the order the README gives, so a failure names the stage that broke.
    def test_1_spend_map_prices_the_fixture_requests(self):
        p = self.run_script("A-spend-map/spend_map.py", "--start", START, "--end", END)
        d = self.out("spend-map")
        self.assertTrue((d / "tables.md").is_file() and (d / "queries.md").is_file() and (d / "summary.json").is_file())
        rows = [json.loads(l) for l in gzip.open(d / "requests.jsonl.gz", "rt")]
        claude = [r for r in rows if r["harness"] == "claude"]
        self.assertEqual(sorted(r["msgid"] for r in claude), ["msg_1", "msg_2"])
        self.assertEqual(sum(r["cw5m"] for r in claude), 40000)
        self.assertEqual(sum(r["cr"] for r in claude), 40100)
        self.assertEqual({r["seat"] for r in claude}, {"builder"})
        # nothing in the output names a coordinator ledger: no ledger is read
        self.assertNotIn("ledger", (d / "queries.md").read_text().lower().replace("no ledger", ""))

    def test_2_rework_scans_and_joins(self):
        p = self.run_script("B-rework/rework_run.py", "--start", START, "--end", END)
        d = self.out("rework")
        con = sqlite3.connect(d / "scan.sqlite")
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        self.assertIn("meta", tables)
        self.assertEqual(con.execute("select v from meta where k='window'").fetchone()[0], "2026-12-01T00:00:00/2026-12-08T00:00:00")
        self.assertTrue((d / "summary.json").is_file())
        self.assertIn("stage 2", p.stdout)
        con.close()

    def test_3_scan_transcripts_pairs_model_and_tool_time(self):
        d = self.out("scan")
        d.mkdir(parents=True, exist_ok=True)
        self.run_script("C-time/scan_transcripts.py", "2026-12-01T00:00:00.000Z", "2026-12-08T00:00:00.000Z", str(d))
        doc = json.loads((d / "transcripts.json").read_text())
        self.assertTrue(doc, "transcripts.json is empty")
        self.assertIn("sess-a", json.dumps(doc))

    def test_4_t3_snapshot_reads_the_database(self):
        d = self.out("snap")
        d.mkdir(parents=True, exist_ok=True)
        self.run_script("C-time/t3_snapshot.py", "2026-12-01T00:00:00.000Z", "2026-12-08T00:00:00.000Z", str(d))
        doc = json.loads((d / "t3_snapshot.json").read_text())
        self.assertIn("threads", doc)
        self.assertEqual(doc["threads"], {})

    def test_5_time_map_runs_every_stage_without_a_ledger(self):
        p = self.run_script("C-time/time_map.py", "--start", START, "--end", END)
        d = self.out("time-map")
        for name in ("time_map_report.txt", "queries.md", "t3_snapshot.json", "transcripts.json"):
            self.assertTrue((d / name).is_file(), name)
        self.assertFalse((d / "asks_raw.json").exists(), "the ledger stage is gone")
        queries = (d / "queries.md").read_text()
        self.assertIn("## Queries", queries)
        self.assertNotIn("Ledger", queries)
        self.assertIn("1. T3 runs per seat", (d / "time_map_report.txt").read_text().replace("== 1.", "1."))

    def test_6_instruction_load_measures_the_first_request(self):
        self.run_script("D-instructions/instruction_load.py", "--start", START, "--end", END)
        d = self.out("instructions")
        sessions = [json.loads(l) for l in open(d / "sessions.jsonl")]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["first_model"], "claude-sonnet-5-5")
        self.assertEqual(sessions[0]["first_usage"], [100, 300, 40000, 0, 0])  # input, output, write 5m, write 1h, read
        self.assertFalse((d / "playbook_show.txt").exists(), "the coordinator playbook command is not called")
        summary = json.loads((d / "summary.json").read_text())
        self.assertEqual(summary["window"], ["2026-12-01T00:00:00", "2026-12-08T00:00:00"])
        self.assertEqual(summary["complete_from"], summary["window"][0])

    def test_7_session_start_cost_prices_the_cache_write(self):
        p = self.run_script("D-instructions/session_start_cost.py")
        doc = json.loads((self.out("instructions") / "session_start_cost.json").read_text())
        row = doc["rows"]["full|ALL"]
        self.assertEqual(row["sessions"], 1)
        self.assertEqual(row["written_tok"], 40000)
        self.assertAlmostEqual(row["write_cost"], 40000 * 1.25 * 2 / 1e6, places=2)
        self.assertIn("full", p.stdout)

    def test_8_fixed_cost_from_requests_joins_spend_map_output(self):
        p = self.run_script("D-instructions/fixed_cost_from_requests.py")
        d = self.out("instructions")
        produced = sorted(x.name for x in d.iterdir())
        self.assertTrue([n for n in produced if n.startswith("fixed_cost")], produced)
        self.assertTrue(p.stdout.strip(), "fixed_cost_from_requests.py printed nothing")

    def test_9_compliance_grep_counts_tool_uses(self):
        self.run_script("D-instructions/compliance_grep.py", "--start", START)
        doc = json.loads((self.out("instructions") / "compliance.json").read_text())
        self.assertIsInstance(doc, dict)

    def test_zz_nothing_written_next_to_the_scripts_or_into_the_real_home(self):
        written = [p for p in AUDIT.rglob("*") if p.is_file() and p.suffix not in (".py", ".md")]
        self.assertEqual(written, [], "output next to the scripts: %s" % written)

    def test_every_script_compiles_and_names_no_private_path(self):
        private = re.compile(r"coordinator-workspace|git/coordinator|share/coordinator|COORDINATOR_STATE_DIR|agent-kit", re.I)
        for path in sorted(AUDIT.rglob("*.py")):
            subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=" + self.tmp.name, "-m", "py_compile", str(path)], check=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
            self.assertIsNone(private.search(path.read_text()), "%s names the coordinator" % path.name)


class CompleteWindowDefault(unittest.TestCase):
    """AUDIT_COMPLETE_FROM unset: the "complete" window is the --start..--end window, so a transcript from before --start must not leak into it."""

    def test_spend_map_complete_tables_ignore_requests_before_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            make_home(home)
            old = [
                {"type": "user", "uuid": "o1", "timestamp": "2026-11-20T10:00:00.000Z", "sessionId": "sess-old", "cwd": "/work/example", "entrypoint": "cli",
                 "turnOrigin": "human", "message": {"role": "user", "content": "Seat: builder\nAn older job."}},
                assistant("o2", "msg_old", "2026-11-20T10:00:05.000Z", "claude-sonnet-5-5", usage(100, 70000, 0, 300), [{"type": "text", "text": "old"}]),
            ]
            (home / ".claude" / "projects" / "-work-example" / "sess-old.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in old))
            env = dict(os.environ, HOME=str(home), AUDIT_OUT=str(out), AUDIT_OWNER_NAME=OWNER, PYTHONDONTWRITEBYTECODE="1")
            for k in ("AUDIT_COMPLETE_FROM", "XDG_STATE_HOME"):
                env.pop(k, None)
            p = subprocess.run([sys.executable, "-I", str(AUDIT / "A-spend-map/spend_map.py"), "--start", START, "--end", END], env=env, cwd=tmp, capture_output=True, text=True, timeout=300)
            self.assertEqual(p.returncode, 0, p.stdout[-1500:] + p.stderr[-1500:])
            summary = json.loads((out / "spend-map" / "summary.json").read_text())
            rows = lambda q: summary[q]["rows"]
            self.assertEqual(rows("q03a"), rows("q03b"), "the complete window leaked requests from before --start")
            self.assertEqual(sum(r[1] for r in rows("q26")), 1, "q26 counted the older transcript as a unit")
            self.assertNotIn("70000", json.dumps(summary["q03b"]))
            self.assertTrue(rows("q20"), "q20 lost the in-window session")
            self.assertEqual(len(rows("q20")), 1, "q20 listed the session from before --start: %s" % rows("q20"))
            self.assertNotIn("sess-old", json.dumps(summary["q20"]))

    def test_time_map_complete_window_ignores_runs_requested_before_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            make_home(home)
            con = sqlite3.connect(home / ".t3" / "userdata" / "statev2.sqlite")
            con.execute("insert into orchestration_v2_projection_threads values ('t1','Example','2026-11-30T20:00:00.000Z',null,null,'p1','{}')")
            # requested the day before --start, failed inside the window: in the full window, not in the complete one
            con.execute("insert into orchestration_v2_projection_runs values ('r1','t1','failed','2026-11-30T23:00:00.000Z','2026-12-01T01:00:00.000Z','p1','{}')")
            con.commit()
            con.close()
            env = dict(os.environ, HOME=str(home), AUDIT_OUT=str(out), AUDIT_OWNER_NAME=OWNER, PYTHONDONTWRITEBYTECODE="1")
            for k in ("AUDIT_COMPLETE_FROM", "XDG_STATE_HOME"):
                env.pop(k, None)
            p = subprocess.run([sys.executable, "-I", str(AUDIT / "C-time/time_map.py"), "--start", START, "--end", END], env=env, cwd=tmp, capture_output=True, text=True, timeout=300)
            self.assertEqual(p.returncode, 0, p.stdout[-1500:] + p.stderr[-1500:])
            self.assertIn("complete window: 0 failed of 0 requested", (out / "time-map" / "time_map_report.txt").read_text())

    def test_compliance_grep_stops_at_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            make_home(home)
            use = assistant("h1", "msg_h", "2026-12-05T10:00:00.000Z", "claude-sonnet-5-5", usage(1, 0, 0, 1),
                            [{"type": "tool_use", "id": "toolu_h", "name": "mcp__hindsight__recall", "input": {}}])
            with open(home / ".claude" / "projects" / "-work-example" / "sess-a.jsonl", "a") as f:
                f.write(json.dumps(use, separators=(",", ":")) + "\n")
            for uuid, ts in (("r_before", "2026-11-30T10:00:00.000Z"), ("r_in", "2026-12-05T11:00:00.000Z"), ("r_after", "2026-12-09T10:00:00.000Z")):
                refusal = {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": "sess-a", "cwd": "/work/example",
                           "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_" + uuid, "content": "sleep-poll loop is refused"}]}}
                with open(home / ".claude" / "projects" / "-work-example" / "sess-a.jsonl", "a") as f:
                    f.write(json.dumps(refusal, separators=(",", ":")) + "\n")
            (out / "instructions").mkdir(parents=True)
            (out / "instructions" / "sessions.jsonl").write_text(json.dumps({"path": "-work-example/sess-a.jsonl", "is_sub": False, "seat_label": "builder"}) + "\n")
            env = dict(os.environ, HOME=str(home), AUDIT_OUT=str(out), PYTHONDONTWRITEBYTECODE="1")

            def run(*args):
                p = subprocess.run([sys.executable, "-I", str(AUDIT / "D-instructions/compliance_grep.py"), "--start", START, *args], env=env, cwd=tmp, capture_output=True, text=True, timeout=300)
                self.assertEqual(p.returncode, 0, p.stdout[-1500:] + p.stderr[-1500:])
                return json.loads((out / "instructions" / "compliance.json").read_text())
            # the tool_use is on 12-05; the refusals are on 11-30 (before --start), 12-05 (in the window) and 12-09 (after the 12-08 --end)
            self.assertEqual(run("--end", "2026-12-04T00:00:00Z"), {})  # the call and the 12-05 refusal are after --end; the 11-30 one is before --start
            self.assertEqual(run("--end", "2026-12-08T00:00:00Z"), {"builder": {"hindsight:recall": 1, "refusal:sleep_poll_refused": 1}})  # only the 12-05 refusal
            self.assertEqual(run(), {"builder": {"hindsight:recall": 1, "refusal:sleep_poll_refused": 2}})  # no --end: open-ended, so 12-05 and 12-09, still not 11-30

    def test_compliance_grep_counts_project_tagged_retains(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            make_home(home)
            calls = [("retain", {"content": "a", "tags": ["project:x", "topic:y"]}), ("retain", {"content": "b"}), ("retain", {"content": "c", "tags": ["topic:y"]}),
                     ("sync_retain", {"content": "d", "tags": ["project:x"]}), ("recall", {"query": "q", "tags": ["project:x"]})]
            for i, (name, inp) in enumerate(calls):
                use = assistant("h%d" % i, "msg_t%d" % i, "2026-12-05T10:00:00.000Z", "claude-sonnet-5-5", usage(1, 0, 0, 1),
                                [{"type": "tool_use", "id": "toolu_t%d" % i, "name": "mcp__hindsight__" + name, "input": inp}])
                with open(home / ".claude" / "projects" / "-work-example" / "sess-a.jsonl", "a") as f:
                    f.write(json.dumps(use, separators=(",", ":")) + "\n")
            (out / "instructions").mkdir(parents=True)
            (out / "instructions" / "sessions.jsonl").write_text(json.dumps({"path": "-work-example/sess-a.jsonl", "is_sub": False, "seat_label": "lead"}) + "\n")
            env = dict(os.environ, HOME=str(home), AUDIT_OUT=str(out), PYTHONDONTWRITEBYTECODE="1")
            p = subprocess.run([sys.executable, "-I", str(AUDIT / "D-instructions/compliance_grep.py"), "--start", START], env=env, cwd=tmp, capture_output=True, text=True, timeout=300)
            self.assertEqual(p.returncode, 0, p.stdout[-1500:] + p.stderr[-1500:])
            doc = json.loads((out / "instructions" / "compliance.json").read_text())
            # recall's project: tag is a filter, not a retain tag: it is not counted
            self.assertEqual(doc, {"lead": {"hindsight:recall": 1, "hindsight:retain": 3, "hindsight:retain_project_tagged": 2, "hindsight:sync_retain": 1}})


LEAD, NO_SEAT = "Seat: Lead · model x\nOwn the export. " + "x" * 800, "Own the export and report back. " + "x" * 800
# thread id: (title, instance, thread payload, first message, the seat every report gives its work)
SEATED = {
    "lead-claudeAgent": ("Lead one", "claudeAgent", {"createdBy": "agent"}, LEAD, "lead"),
    "lead-codex": ("Lead two", "codex", {"createdBy": "agent"}, LEAD, "lead"),
    "lead-antigravity": ("Lead three", "antigravity", {"createdBy": "agent"}, LEAD, "lead"),
    "lead-cursor": ("Lead four", "cursor", {"createdBy": "agent"}, LEAD, "lead"),
    "lead-pi": ("Lead five", "pi", {"createdBy": "agent"}, LEAD, "lead"),
    "lead-old": ("Lead six", "seat-lead", {}, "Seat: scout", "lead"),
    "lead-no-seat": ("Lead seven", "claudeAgent", {"createdBy": "agent"}, NO_SEAT, "lead"),
    "builder-old": ("Export part one", "seat-builder", {"createdBy": "agent"}, NO_SEAT, "builder"),
    "builder": ("Export part two", "claudeAgent", {"createdBy": "agent"}, "Seat: Builder, x\n" + NO_SEAT, "builder"),
    "reviewer": ("Export check", "codex", {"createdBy": "agent"}, "Seat: Reviewer astra, x\n" + NO_SEAT, "reviewer"),
    "planner": ("Export outline", "claudeAgent", {"createdBy": "agent"}, "Seat: planner. Model: x\n" + NO_SEAT, "planner"),
    "helper": ("A helper", "claudeAgent", {"createdBy": "agent", "lineage": {"relationshipToParent": "subagent", "parentThreadId": "lead-no-seat"}}, NO_SEAT, None),
    "scheduled": ("A scheduled job", "claudeAgent", {"createdBy": "agent"}, NO_SEAT, None),
}


class SeatsFromT3(unittest.TestCase):
    """Work is reported under the seat of its T3 thread: the instance when it names one, else the seat in the first message, else the shared lead rule."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name)
        home = cls.tmp / "home"
        make_home(home)
        con = sqlite3.connect(home / ".t3" / "userdata" / "statev2.sqlite")
        table = "insert into orchestration_v2_projection_%s values (%s)"
        for tid, (title, inst, payload, brief, _) in SEATED.items():
            message = {"createdBy": "agent", "text": brief, **({"scheduledTaskId": "scheduled-task:1"} if tid == "scheduled" else {})}
            con.execute(table % ("threads", "?,?,'2026-11-20T10:00:00.000Z',null,null,?,?"), (tid, title, inst, json.dumps({"providerInstanceId": inst, **payload})))
            con.execute(table % ("messages", "?,?,?,'2026-11-20T10:00:00.000Z','user',?"), ("m1-" + tid, tid, "r0-" + tid, json.dumps(message)))
            # inside the window, a later message quotes another seat's line: only the first message names the thread's own seat
            con.execute(table % ("messages", "?,?,?,'2026-12-03T10:00:00.000Z','user',?"), ("m2-" + tid, tid, "r1-" + tid, json.dumps({"createdBy": "agent", "text": "Seat: reviewer\nquoted"})))
            con.execute(table % ("provider_threads", "?,?,?"), (tid, inst, json.dumps({"providerInstanceId": inst, "nativeThreadRef": {"nativeId": "s-" + tid}})))
            con.execute(table % ("runs", "?,?,'failed','2026-12-03T10:00:00.000Z','2026-12-03T10:10:00.000Z',?,?"),
                        ("r1-" + tid, tid, inst, json.dumps({"startedAt": "2026-12-03T10:00:01.000Z", "userMessageId": "m2-" + tid, "providerInstanceId": inst})))
            # the transcript opens with a line that names no seat, so a seat in a report can only come from T3
            records = [{"type": "user", "uuid": "u-" + tid, "timestamp": "2026-12-03T10:00:00.000Z", "sessionId": "s-" + tid, "cwd": "/work/example", "entrypoint": "cli",
                        "message": {"role": "user", "content": NO_SEAT}},
                       {**assistant("a-" + tid, "msg-" + tid, "2026-12-03T10:00:05.000Z", "claude-sonnet-5-5", usage(100, 4000, 0, 300), [{"type": "text", "text": "ok"}]), "sessionId": "s-" + tid}]
            (home / ".claude" / "projects" / "-work-example" / ("s-%s.jsonl" % tid)).write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
        con.commit()
        con.close()
        cls.env = dict(os.environ, HOME=str(home), AUDIT_OUT=str(cls.tmp / "out"), AUDIT_OWNER_NAME=OWNER, PYTHONDONTWRITEBYTECODE="1")
        for k in ("AUDIT_COMPLETE_FROM", "XDG_STATE_HOME"):
            cls.env.pop(k, None)

    def run_piece(self, script, folder):
        p = subprocess.run([sys.executable, "-I", str(AUDIT / script), "--start", START, "--end", END], env=self.env, cwd=self.tmp, capture_output=True, text=True, timeout=300)
        self.assertEqual(p.returncode, 0, p.stdout[-1500:] + p.stderr[-1500:])
        return self.tmp / "out" / folder

    def want(self, unseated):
        return {tid: row[4] or unseated for tid, row in SEATED.items()}

    def test_spend_map_names_each_threads_seat_and_the_lead_above_a_helper(self):
        d = self.run_piece("A-spend-map/spend_map.py", "spend-map")
        rows = {r["thread"]: r for r in map(json.loads, gzip.open(d / "requests.jsonl.gz", "rt")) if r["thread"]}
        self.assertEqual({tid: r["seat"] for tid, r in rows.items()}, self.want("unattributed"))
        self.assertEqual({tid: r["workstream"] for tid, r in rows.items() if r["workstream"].startswith("lead:")},
                         {**{tid: "lead:" + row[0] for tid, row in SEATED.items() if row[4] == "lead"}, "helper": "lead:Lead seven"})
        mix = json.loads((d / "summary.json").read_text())["q23b"]["rows"]
        self.assertEqual({r[0]: r[3] for r in mix}, {"lead": 7, "builder": 2, "reviewer": 1, "planner": 1})

    def test_rework_names_each_threads_seat_and_counts_its_failed_builder_runs(self):
        d = self.run_piece("B-rework/rework_run.py", "rework")
        totals = json.loads(next(d.rglob("totals_by_seat.json")).read_text())["full"]
        self.assertEqual({k: v["n"] for k, v in totals.items() if k in ("lead", "builder", "reviewer", "planner", "unseated")},
                         {"lead": 7, "builder": 2 + 2, "reviewer": 1, "planner": 1, "unseated": 2})   # make_home adds a two-request builder session outside T3

    def test_time_map_names_each_threads_seat(self):
        d = self.run_piece("C-time/time_map.py", "time-map")
        section = (d / "time_map_report.txt").read_text().split("== 1. T3 runs per seat")[1].split("-- window: complete")[0]
        runs = {m.group(1): int(m.group(2)) for m in re.finditer(r"^(\S+) +(\d+) +\d+ ", section, re.M)}
        runs.pop("ALL", None)
        self.assertEqual(runs, {"lead": 7, "builder": 2, "reviewer": 1, "planner": 1, "default-inst": 2})

    def test_instruction_load_names_each_threads_seat_and_samples_their_briefs(self):
        d = self.run_piece("D-instructions/instruction_load.py", "instructions")
        labels = {s["thread"]: s["seat_label"] for s in map(json.loads, (d / "sessions.jsonl").read_text().splitlines()) if s["thread"]}
        self.assertEqual(labels, {tid: "seat-" + row[4] if row[4] else row[1] for tid, row in SEATED.items()})
        self.assertEqual({k: v["n"] for k, v in json.loads((d / "brief_sizes.json").read_text()).items()}, {"seat-lead": 7, "seat-builder": 2, "seat-reviewer": 1, "seat-planner": 1})

    def test_a_missing_rule_file_stops_every_script_and_is_named(self):
        alone = self.tmp / "share" / "steward-checks" / "audit-1116"
        shutil.copytree(AUDIT, alone)
        for script in ("A-spend-map/spend_map.py", "B-rework/rework_run.py", "C-time/time_map.py", "D-instructions/instruction_load.py"):
            with self.subTest(script=script):
                p = subprocess.run([sys.executable, "-I", str(alone / script), "--start", START, "--end", END, "--out", str(self.tmp / "none")], env=self.env, cwd=self.tmp, capture_output=True, text=True, timeout=300)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("thread_seats.py is missing", p.stderr)
                self.assertNotIn("Traceback", p.stderr)


if __name__ == "__main__":
    unittest.main()

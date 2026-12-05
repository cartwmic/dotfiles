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


if __name__ == "__main__":
    unittest.main()

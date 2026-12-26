#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY_SCRIPT = REPO / "dot_local/share/agent-harness/workflow_clients/unread_results.py"
WRAPPER = REPO / "dot_local/bin/executable_unread-results"
BLOOD_EXEC = REPO / "dot_local/bin/executable_blood-exec"
FLEET_VIEW = REPO / "dot_local/bin/executable_fleet-view"
NOW = "2026-12-26T08:02:00Z"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UR = load_module("unread_results_mod", PY_SCRIPT)


def init_t3_db(db_path: Path, wal: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path))
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        """
        CREATE TABLE orchestration_v2_projection_messages (
            message_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            role TEXT NOT NULL,
            created_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    con.commit()
    return con


def add_msg(con: sqlite3.Connection, mid: str, tid: str, role: str, created_at: str, text: str, created_by: str | None = None) -> None:
    payload: dict[str, object] = {"text": text}
    if created_by is not None:
        payload["createdBy"] = created_by
    con.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?)",
        (mid, tid, role, created_at, json.dumps(payload)),
    )


class PureDomainTests(unittest.TestCase):
    def test_scrub_removes_secrets_private_terms_and_voice_sign_in(self):
        raw = (
            "token ghp_1234567890abcdefghij1234 key sk-abc1234567890abcdef "
            "ref " + "op:" + "//vault/item/pass bearer abcdef12345678901234 "
            "host acme-work-computer employer AcmeCorp "
            "id message:mcp:client%3A11111111-2222-3333-4444-555555555555:msg-1"
        )
        cleaned = UR.scrub_text(
            raw,
            "message:mcp:client%3A11111111-2222-3333-4444-555555555555:",
            ["acme-work-computer", "AcmeCorp"],
        )
        for secret in ("ghp_", "sk-abc", "op:" + "//", "abcdef123456", "acme", "AcmeCorp", "11111111-2222"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("[REDACTED_PRIVATE]", cleaned)
        self.assertIn("owner-voice:msg-1", cleaned)

    def test_render_splits_new_older_docs_folded_answers_and_backlog_line(self):
        store = UR.empty_store()
        store["backlog"] = {
            "label": "19 December backlog",
            "url": "https://shartifacts.example.invalid/view/bk1",
            "cutoff": "2026-12-25T00:00:00Z",
        }
        store["items"] = [
            {
                "id": "m-0001", "subject": "Reading reviews", "kind": "doc", "title": "AlphaSignal review",
                "request": "Is AlphaSignal worth it?", "result": "Not worth it; 0 of 10 saved posts.",
                "links": ["https://shartifacts.example.invalid/view/a1"],
                "asked_at": "2026-12-25T08:00:00Z", "updated_at": "2026-12-25T08:12:00Z",
                "in_backlog": False, "status": "unread",
            },
            {
                "id": "m-0002", "subject": "Homelab", "kind": "answer", "title": "Dell test speed",
                "request": "Why is Dell slower?", "result": "Dell took 286s vs 126s.",
                "links": [], "asked_at": "2026-12-25T07:00:00Z", "updated_at": "2026-12-25T07:10:00Z",
                "in_backlog": False, "status": "unread",
            },
            {
                "id": "m-0003", "subject": "Allowances", "kind": "answer", "title": "Codex pace",
                "request": "Will Codex last?", "result": "28% left by Saturday 4 pm.",
                "links": [], "asked_at": "2026-12-26T07:37:00Z", "updated_at": "2026-12-26T07:38:00Z",
                "in_backlog": False, "status": "unread",
            },
            {
                "id": "m-0004", "subject": "Board & backlog", "kind": "doc", "title": "Blood script list",
                "request": "List scripts", "result": "82 Python copies can go.",
                "links": ["https://shartifacts.example.invalid/view/b1"],
                "asked_at": "2026-12-24T05:00:00Z", "updated_at": "2026-12-24T05:10:00Z",
                "in_backlog": True, "status": "unread",
            },
        ]
        lines, shown = UR.render_catchup(store, "2026-12-26T06:29:00Z", "main")
        text = "\n".join(lines)
        self.assertIn("## New answers and results", text)
        self.assertIn("1. Codex pace — Will Codex last?", text)
        self.assertIn("## Older unread reports, pages and files", text)
        self.assertIn("2. AlphaSignal review — Not worth it; 0 of 10 saved posts. https://shartifacts.example.invalid/view/a1", text)
        self.assertIn('- Homelab, 1 unread, oldest 25 December; say "show Homelab"', text)
        self.assertIn("- 19 December backlog: 1 unread (1 pages/files/trials, 0 answers & results) — https://shartifacts.example.invalid/view/bk1", text)
        self.assertEqual(shown, ["m-0003", "m-0001"])

    def test_bounded_state_matches_spaced_seen_acknowledgements_beyond_recent_window(self):
        items = [
            {
                "id": "m-0001", "subject": "Reading reviews", "kind": "doc", "title": "AlphaSignal versus X",
                "request": "Review AlphaSignal", "result": "Not worth it.", "links": [],
                "updated_at": "2026-12-20T01:00:00Z", "status": "unread",
            },
            {
                "id": "m-0002", "subject": "Dogfooding", "kind": "doc", "title": "Shorter instructions and FreeHand",
                "request": "Test FreeHand", "result": "18% pricier.", "links": [],
                "updated_at": "2026-12-20T02:00:00Z", "status": "unread",
            },
        ]
        for i in range(3, 40):
            items.append({
                "id": f"m-{i:04d}", "subject": "General", "kind": "answer", "title": f"Unrelated item {i}",
                "request": f"Question {i}", "result": f"Answer {i}", "links": [],
                "updated_at": f"2026-12-25T{i % 24:02d}:00:00Z", "status": "unread",
            })
        chunk = [{"speaker": "OWNER", "text": "i've seen shorter instructions in free hand and alpha signal"}]
        state_text = UR.build_bounded_state(items, chunk)
        self.assertIn("[m-0001]", state_text)
        self.assertIn("[m-0002]", state_text)


class JourneyAndParityTests(unittest.TestCase):
    blood_bin: Path | None = None

    @classmethod
    def setUpClass(cls):
        blood = shutil.which("blood") or str(Path.home() / ".local/bin/blood")
        if Path(blood).is_file() and os.access(blood, os.X_OK):
            out = Path(tempfile.mkdtemp(prefix="ur-blood-bin-")) / "unread-results"
            done = subprocess.run(
                [blood, "build", "--release", "-o", str(out)],
                cwd=str(REPO / "blood/unread-results"),
                capture_output=True, text=True, timeout=180,
            )
            if done.returncode == 0 and out.is_file():
                cls.blood_bin = out
            elif os.environ.get("BLOOD_BIN"):
                raise AssertionError(f"blood build failed: {done.stderr}\n{done.stdout}")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ur-test-"))
        self.db = self.tmp / "statev2.sqlite"
        self.sign_in = self.tmp / "owner-sign-in"
        self.sign_in.write_text("voice-client-99\n", encoding="utf-8")
        self.con = init_t3_db(self.db, wal=True)
        add_msg(self.con, "owner-typed-1", "thread-main", "user", "2026-12-26T08:05:00Z", "seen all", "user")
        add_msg(self.con, "message:mcp:client%3Avoice-client-99:v1", "thread-main", "user", "2026-12-26T08:06:00Z", "seen Homelab", "agent")
        add_msg(self.con, "agent-msg-1", "thread-main", "user", "2026-12-26T08:07:00Z", "From Coordinator", "agent")
        self.con.commit()

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, runner: list[str], args: list[str], stdin_text: str | None = None, state: Path | None = None, log: Path | None = None):
        env = dict(
            os.environ,
            UNREAD_RESULTS_STATE=str(state or (self.tmp / "state.json")),
            UNREAD_RESULTS_LOG=str(log or (self.tmp / "log.jsonl")),
            UNREAD_RESULTS_NOW=NOW,
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_PY=str(PY_SCRIPT),
            T3CODE_THREAD_ID="thread-main",
        )
        return subprocess.run(runner + args, input=stdin_text, capture_output=True, text=True, env=env, timeout=30)

    def runners(self) -> list[tuple[str, list[str]]]:
        out = [("python", [sys.executable, "-I", str(PY_SCRIPT)])]
        if self.blood_bin is not None:
            out.append(("blood", [str(self.blood_bin)]))
        return out

    def test_full_journey_and_byte_for_byte_parity_including_wal_live_writer(self):
        ops = json.dumps({
            "adds": [
                {
                    "subject": "TextFold", "kind": "answer", "title": "What is TextFold",
                    "request": "What is TextFold?", "result": "Free tool that shrinks long papers into summaries.",
                    "links": [], "asked_at": "2026-12-25T08:05:00Z", "updated_at": "2026-12-25T08:08:00Z",
                    "asked_message_id": "ask-tf", "source_message_id": "ans-tf",
                },
                {
                    "subject": "Homelab", "kind": "doc", "title": "Homelab plan",
                    "request": "Share the homelab plan", "result": "Two Dell servers, $573.40 list.",
                    "links": ["https://shartifacts.example.invalid/a/plan1"],
                    "asked_at": "2026-12-25T09:00:00Z", "updated_at": "2026-12-25T09:05:00Z",
                    "asked_message_id": "ask-hl", "source_message_id": "ans-hl",
                },
                {
                    "subject": "Homelab", "kind": "answer", "title": "Dell test speed",
                    "request": "Why is Dell slower?", "result": "286s vs 126s on GitHub.",
                    "links": [], "asked_at": "2026-12-25T07:00:00Z", "updated_at": "2026-12-25T07:10:00Z",
                    "asked_message_id": "ask-d", "source_message_id": "ans-d",
                },
            ]
        })

        # Keep an open WAL write transaction with an uncheckpointed owner message to prove read-only WAL reads work!
        wal_writer = sqlite3.connect(str(self.db))
        try:
            add_msg(wal_writer, "owner-wal-live", "thread-main", "user", "2026-12-26T08:09:00Z", "seen 1", "user")
            wal_writer.commit()
            wal_writer.execute("BEGIN IMMEDIATE")
            add_msg(wal_writer, "owner-uncommitted", "thread-main", "user", "2026-12-26T08:10:00Z", "uncommitted", "user")

            outputs: dict[str, dict[str, tuple[int, str]]] = {}
            for name, runner in self.runners():
                st = self.tmp / f"state-{name}.json"
                lg = self.tmp / f"log-{name}.jsonl"
                rec: dict[str, tuple[int, str]] = {}

                r_help = self.run_cli(runner, ["--help"], state=st, log=lg)
                rec["help"] = (r_help.returncode, r_help.stdout)

                r_ops = self.run_cli(runner, ["apply-ops"], stdin_text=ops, state=st, log=lg)
                self.assertEqual(r_ops.returncode, 0, r_ops.stderr)
                rec["apply-ops"] = (r_ops.returncode, r_ops.stdout)
                self.assertEqual(stat.S_IMODE(st.stat().st_mode), 0o600)

                r_render = self.run_cli(runner, ["render", "--since", "2026-12-25T08:30:00Z", "--save-shown"], state=st, log=lg)
                self.assertEqual(r_render.returncode, 0, r_render.stderr)
                rec["render"] = (r_render.returncode, r_render.stdout)
                self.assertIn("1. Homelab plan", r_render.stdout)
                self.assertIn('- TextFold, 1 unread, oldest 25 December; say "show TextFold"', r_render.stdout)

                # Agent message MUST be refused for seen!
                r_bad = self.run_cli(runner, ["seen", "1", "--owner-message", "agent-msg-1"], state=st, log=lg)
                self.assertEqual(r_bad.returncode, 2)

                # Live WAL-committed owner message clears #1 from last_shown!
                r_seen1 = self.run_cli(runner, ["seen", "1", "--owner-message", "owner-wal-live"], state=st, log=lg)
                self.assertEqual(r_seen1.returncode, 0, r_seen1.stderr)
                rec["seen1"] = (r_seen1.returncode, r_seen1.stdout)

                # Show TextFold expands folded answer without clearing it, then voice assistant clears it
                r_show = self.run_cli(runner, ["show", "TextFold", "--save-shown"], state=st, log=lg)
                self.assertEqual(r_show.returncode, 0, r_show.stderr)
                rec["show"] = (r_show.returncode, r_show.stdout)
                self.assertIn("What is TextFold?", r_show.stdout)

                r_voice = self.run_cli(runner, ["seen", "all", "--owner-message", "message:mcp:client%3Avoice-client-99:v1"], state=st, log=lg)
                self.assertEqual(r_voice.returncode, 0, r_voice.stderr)
                rec["seen_voice"] = (r_voice.returncode, r_voice.stdout)

                # Bring back m-0001
                r_unseen = self.run_cli(runner, ["unseen", "m-0001"], state=st, log=lg)
                self.assertEqual(r_unseen.returncode, 0, r_unseen.stderr)
                rec["unseen"] = (r_unseen.returncode, r_unseen.stdout)

                # Update m-0002 with a second link reopens it and keeps both links!
                upd = json.dumps({
                    "updates": [{
                        "id": "m-0002",
                        "result": "Refreshed list $573.40.",
                        "links": ["https://shartifacts.example.invalid/view/shop1"],
                        "updated_at": "2026-12-26T03:40:00Z",
                        "source_message_id": "coord-2",
                    }]
                })
                r_upd = self.run_cli(runner, ["apply-ops"], stdin_text=upd, state=st, log=lg)
                self.assertEqual(r_upd.returncode, 0, r_upd.stderr)
                saved = json.loads(st.read_text(encoding="utf-8"))
                m2 = next(x for x in saved["items"] if x["id"] == "m-0002")
                self.assertEqual(m2["status"], "unread")
                self.assertEqual(len(m2["links"]), 2)

                # Backlog page render & set-url
                r_bp = self.run_cli(runner, ["backlog-page"], state=st, log=lg)
                self.assertEqual(r_bp.returncode, 0, r_bp.stderr)
                rec["backlog-page"] = (r_bp.returncode, r_bp.stdout)

                r_bp_set = self.run_cli(runner, ["backlog-page", "--set-url", "https://shartifacts.example.invalid/view/bk99"], state=st, log=lg)
                self.assertEqual(r_bp_set.returncode, 0, r_bp_set.stderr)
                rec["backlog-set"] = (r_bp_set.returncode, r_bp_set.stdout)

                # Verify JSONL action logs (§14)
                log_rows = [json.loads(l) for l in lg.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(r["action"] == "seen" and r["outcome"] == "usage-error" for r in log_rows))
                self.assertTrue(any(r["action"] == "seen" and r["outcome"] == "ok" for r in log_rows))
                self.assertNotIn("What is TextFold", lg.read_text(encoding="utf-8"))

                outputs[name] = rec
        finally:
            wal_writer.rollback()
            wal_writer.close()

        if "blood" in outputs:
            self.assertEqual(outputs["blood"], outputs["python"])

    def test_sync_with_scripted_model_scrubs_and_rescues_shartifacts(self):
        add_msg(self.con, "m-ask-1", "thread-sync", "user", "2026-12-26T07:00:00Z", "What is on acme-work-computer?", "user")
        add_msg(
            self.con, "m-ans-1", "thread-sync", "assistant", "2026-12-26T07:01:00Z",
            "Nothing from acme-work-computer changes. Report: https://shartifacts.example.invalid/view/rep99",
        )
        self.con.commit()
        scrub_file = self.tmp / "private-scrub-terms"
        scrub_file.write_text("acme-work-computer\nAcmeCorp\n", encoding="utf-8")

        prompt_capture = self.tmp / "captured_prompts.txt"
        fake_runner = self.tmp / "fake-model.py"
        fake_runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
with open({str(prompt_capture)!r}, "a", encoding="utf-8") as f:
    f.write(p + "\\n===END===\\n")
if "SAFETY CHECK" in p:
    print(json.dumps({{"adds": [{{"subject": "Work", "kind": "doc", "title": "Work report", "asked_message_id": "m-ask-1", "request": "What changes at work?", "result": "Nothing changes.", "links": ["https://shartifacts.example.invalid/view/rep99"], "source_message_id": "m-ans-1"}}], "cost_usd": 0.001}}))
else:
    print(json.dumps({{"adds": [], "updates": [], "clears": [], "cost_usd": 0.002}}))
""",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        st = self.tmp / "sync-state.json"
        lg = self.tmp / "sync-log.jsonl"
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fake_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            UNREAD_RESULTS_SCRUB_TERMS=str(scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_PY=str(PY_SCRIPT),
        )
        done = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-sync"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        captured = prompt_capture.read_text(encoding="utf-8")
        self.assertNotIn("acme", captured.lower())
        self.assertIn("[REDACTED_PRIVATE]", captured)
        saved = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["items"]), 1)
        self.assertEqual(saved["items"][0]["links"], ["https://shartifacts.example.invalid/view/rep99"])

    def test_sync_captures_omitted_agent_result_and_saved_notices_once(self):
        add_msg(
            self.con, "coord-two-results", "thread-sync2", "user", "2026-12-26T12:58:22Z",
            "Agent update: Your slow-starts report went to the makers on 24 December. Also the plan offers Opus 5.5, not 5.6.",
            "agent",
        )
        add_msg(
            self.con, "main-only-one", "thread-sync2", "assistant", "2026-12-26T12:58:26Z",
            "The plan offers Opus 5.5, not 5.6.",
        )
        self.con.commit()
        notices = self.tmp / "waiting-main.json"
        notices.write_text(json.dumps([
            {"id": "n-report", "at": 1798289900, "sender": "lead-a", "text": "Requested audit done: https://shartifacts.example.invalid/view/aud1", "routine": True},
            {"id": "n-chore", "at": 1798289910, "sender": "land", "text": "Merged routine chore PR.", "routine": True},
        ]), encoding="utf-8")

        fake_runner = self.tmp / "fake-model-2.py"
        fake_runner.write_text(
            """#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
adds = []
if "SAFETY CHECK" in p:
    if "POSSIBLY OMITTED AGENT RESULT" in p and "slow-starts report" in p:
        adds.append({
            "subject": "T3 reports", "kind": "answer", "title": "Slow starts report",
            "asked_message_id": "coord-two-results", "request": "Send slow-starts report",
            "result": "Sent to the makers on 24 December.", "links": [], "source_message_id": "coord-two-results",
        })
else:
    if "Opus 5.5" in p:
        adds.append({
            "subject": "Allowances", "kind": "answer", "title": "Plan Claude versions",
            "asked_message_id": "coord-two-results", "request": "Does the plan offer Opus 5.6?",
            "result": "Offers Opus 5.5, not 5.6.", "links": [], "source_message_id": "main-only-one",
        })
    if "notice:n-report" in p:
        adds.append({
            "subject": "Audits", "kind": "doc", "title": "Requested audit",
            "asked_message_id": "notice:n-report", "request": "Run audit",
            "result": "Audit finished.", "links": ["https://shartifacts.example.invalid/view/aud1"],
            "source_message_id": "notice:n-report",
        })
print(json.dumps({"adds": adds, "updates": [], "clears": [], "cost_usd": 0.001}))
""",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        st = self.tmp / "sync2-state.json"
        lg = self.tmp / "sync2-log.jsonl"
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fake_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_PY=str(PY_SCRIPT),
        )
        r1 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-sync2", "--notices-file", str(notices)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        saved = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["items"]), 3)
        self.assertTrue(saved["cursors"]["notice:n-report"]["message_id"])
        self.assertEqual(saved["cursors"]["notice:n-chore"]["message_id"], "")
        self.assertEqual(saved["cursors"]["thread-sync2"]["message_id"], "main-only-one")

        r2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-sync2", "--notices-file", str(notices)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["messages"], 0)

        notices.write_text("[]", encoding="utf-8")
        r3 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-sync2", "--notices-file", str(notices)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        saved3 = json.loads(st.read_text(encoding="utf-8"))
        self.assertNotIn("notice:n-report", saved3["cursors"])
        self.assertNotIn("notice:n-chore", saved3["cursors"])


if __name__ == "__main__":
    unittest.main()

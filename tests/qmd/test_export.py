"""Black-box tests for dot_local/bin/executable_qmd-export (runs the real script on fixture trees)."""
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import inproc  # noqa: E402
import source_slice  # noqa: E402
import source_tree  # noqa: E402
import t3_store  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
SCRIPT = Path(os.environ.get("QMD_EXPORT_SCRIPT") or REPO / "dot_local/bin/executable_qmd-export")
DAY = 86400


def jl(*objs):
    return "\n".join(json.dumps(o) for o in objs) + "\n"


def session(sid, started="2026-10-20T10:00:00.000Z", cwd="/w/proj", msgs=(("user", "hello world"), ("assistant", "hi there"))):
    rows = [{"type": "session", "id": sid, "timestamp": started, "cwd": cwd}]
    for i, (role, text) in enumerate(msgs):
        rows.append({"type": "message", "timestamp": "2026-10-20T10:0%d:00.000Z" % i,
                     "message": {"role": role, "content": [{"type": "text", "text": text}]}})
    return jl(*rows)


def cc_user(text, ts="2026-10-20T10:00:00.000Z", sid="cc1", **kw):
    o = {"type": "user", "message": {"role": "user", "content": text}, "timestamp": ts, "sessionId": sid, "cwd": "/w/proj",
         "isSidechain": False}
    o.update(kw)
    return o


def cc_asst(blocks, ts="2026-10-20T10:01:00.000Z", sid="cc1"):
    return {"type": "assistant", "message": {"role": "assistant", "content": blocks}, "timestamp": ts, "sessionId": sid,
            "cwd": "/w/proj"}


def cx_meta(sid="cx1", cwd="/w/codex"):
    return {"timestamp": "2026-10-20T10:00:01.000Z", "type": "session_meta",
            "payload": {"id": sid, "timestamp": "2026-10-20T10:00:00.000Z", "cwd": cwd, "base_instructions": {"text": "BASE-INSTR"}}}


def cx_msg(role, *texts, ts="2026-10-20T10:01:00.000Z"):
    kind = "output_text" if role == "assistant" else "input_text"
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": t} for t in texts]}}


class Fx:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sessions = self.root / "sessions"
        self.recaps = self.root / "recaps"
        self.claude = self.root / "claude"
        self.codex = self.root / "codex"
        self.cursor = self.root / "cursor"
        self.antigravity = self.root / "antigravity"
        self.out = self.root / "corpus"
        self.t3db = self.root / "no-t3.sqlite"          # the T3 db the exporter reads; missing unless a test sets one
        self.qmd_cfg = self.root / "no-qmd-cfg"         # missing index.yml by default unless a test sets one
        for d in (self.sessions, self.recaps, self.claude, self.codex, self.cursor, self.antigravity):
            d.mkdir()

    def put(self, path, text, age_days=0):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        t = time.time() - age_days * DAY - (1 if age_days == 0 else 0)
        os.utime(path, (t, t))
        return path

    def sess(self, sid, text=None, age_days=0, sub="--w-proj--", name=None, **kw):
        return self.put(self.sessions / sub / (name or "2026-10-20T10-00-00-000Z_%s.jsonl" % sid), text or session(sid, **kw), age_days)

    def recap(self, rid, summary="we decided X", day="2026-10-26", age_days=0, **kw):
        o = {"record_id": rid, "kind": "single", "created_at": day + "T01:02:03Z", "summary": summary,
             "metadata": {"pi": {"nativeSessionId": "sid-" + rid}}, "annotations": {"herdr": {"pane_id": "p1"}}}
        o.update(kw)
        return self.put(self.recaps / day / (rid + ".json"), json.dumps(o), age_days)

    def cc(self, rows, rel="-w-proj/cc1.jsonl", age_days=0):
        return self.put(self.claude / rel, jl(*rows), age_days)

    def cx(self, rows, rel="2026/10/20/rollout-2026-10-20T10-00-00-cx1.jsonl", age_days=0):
        return self.put(self.codex / rel, jl(*rows), age_days)

    def cur(self, rows, rel="proj/agent-transcripts/agent-cur1/agent-cur1.jsonl", age_days=0):
        return self.put(self.cursor / rel, jl(*rows), age_days)

    def ag(self, rows, sid="ag1", name="transcript_full.jsonl", age_days=0, root=None, acp_acct=None):
        base = root or self.antigravity
        if acp_acct:
            p = base / acp_acct / "antigravity-acp" / "brain" / sid / ".system_generated" / "logs" / name
        else:
            p = base / sid / ".system_generated" / "logs" / name
        return self.put(p, jl(*rows), age_days)

    def run(self, *args, check=0, real=False):
        """The exporter on this tree. In this process (tests/support/inproc.py) unless `real`: a test of two starts at once starts a process."""
        argv = ["--out", str(self.out), "--sessions-root", str(self.sessions), "--claude-root", str(self.claude), "--codex-root", str(self.codex),
                "--cursor-root", str(self.cursor), "--recaps-root", str(self.recaps)]
        if "--antigravity-root" not in args:
            argv += ["--antigravity-root", str(self.antigravity)]
        argv += list(args)
        env = dict(os.environ, QMD_EXPORT_T3_DB=str(self.t3db), QMD_CONFIG_DIR=str(self.qmd_cfg))
        if real:
            p = subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True, timeout=120, env=env)
        else:
            p = inproc.run_script(SCRIPT, *argv, env=env)
        self.p = p
        if check is not None:
            assert p.returncode == check, (p.returncode, p.stdout, p.stderr)
        return p

    def files(self, kind=None):
        base = self.out / kind if kind else self.out
        return sorted(str(p.relative_to(self.out)) for p in base.rglob("*.md")) if base.exists() else []

    def close(self):
        self.tmp.cleanup()


class Base(unittest.TestCase):
    def setUp(self):
        self.f = Fx()
        self.addCleanup(self.f.close)


class ExportTest(Base):
    def test_layout_frontmatter_and_content(self):
        f = self.f
        f.sess("s1", msgs=(("user", "find the bug in parser"), ("assistant", "it is in line 4")), cwd="/w/proj")
        f.recap("r1", "we decided X")
        f.run()
        self.assertEqual(f.files(), ["recaps/2026-10-26/r1.md", "sessions/2026-10-20/s1.md"])
        s = (f.out / "sessions/2026-10-20/s1.md").read_text()
        self.assertTrue(s.startswith('---\nsession: s1\ncwd: "/w/proj"\nstarted: "2026-10-20T10:00:00.000Z"\n---\n# find the bug in parser\n'))
        self.assertIn("## user 2026-10-20T10:00:00.000Z\n\nfind the bug in parser", s)
        self.assertIn("## assistant 2026-10-20T10:01:00.000Z\n\nit is in line 4", s)
        r = (f.out / "recaps/2026-10-26/r1.md").read_text()
        self.assertIn("session: sid-r1\nkind: single", r)
        self.assertIn("we decided X", r)
        self.assertTrue((f.out / ".qmd-corpus").exists())

    def test_filters_and_escaping(self):
        rows = jl(
            {"type": "session", "id": "s2", "timestamp": "2026-10-20T10:00:00Z", "cwd": "/c"},
            {"type": "session_info", "name": "My title"},
            {"type": "message", "timestamp": "t1", "message": {"role": "toolResult", "content": [{"type": "text", "text": "SECRET-TOOL-OUTPUT"}]}},
            {"type": "custom", "timestamp": "t2", "message": {"role": "user", "content": "CUSTOM-ENTRY"}},
            {"type": "message", "timestamp": "t3", "message": {"role": "system", "content": "SYSTEM-PROMPT"}},
            {"type": "message", "timestamp": "t4", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "THINK"}, {"type": "text", "text": "# not a heading\nbody"}]}},
            {"type": "message", "timestamp": "t5", "message": {"role": "user", "content": "x" * 5000}},
            {"type": "compaction", "timestamp": "t6", "summary": "COMPACTED " + "y" * 9000},
        )
        self.f.sess("s2", rows)
        self.f.run()
        s = (self.f.out / "sessions/2026-10-20/s2.md").read_text()
        for bad in ("SECRET-TOOL-OUTPUT", "CUSTOM-ENTRY", "SYSTEM-PROMPT", "THINK"):
            self.assertNotIn(bad, s)
        self.assertIn("# My title", s)
        self.assertIn("\\# not a heading", s)
        self.assertNotIn("\n# not a heading", s)
        self.assertIn("x" * 4000, s)
        self.assertNotIn("x" * 4001, s)
        self.assertIn("## compaction t6", s)
        self.assertIn("y" * 7000, s)
        self.assertNotIn("y" * 8000, s)

    def test_nested_subagent_session_and_duplicate_ids(self):
        f = self.f
        f.sess("dup", sub="--a--", name="a.jsonl")
        f.sess("dup", sub="--b--/run-0", name="session.jsonl", msgs=(("user", "second one"), ("assistant", "ok")))
        f.run()
        files = f.files("sessions")
        self.assertEqual(len(files), 2, files)
        self.assertIn("sessions/2026-10-20/dup.md", files)
        self.assertEqual(f.run().returncode, 0)
        self.assertEqual(f.files("sessions"), files, "stable across runs")

    def test_duplicate_ids_keep_the_right_content_when_the_first_one_goes_away(self):
        f = self.f
        a = f.sess("dup", sub="--a--", name="a.jsonl", msgs=(("user", "AAA content"), ("assistant", "ok")))
        f.sess("dup", sub="--b--", name="b.jsonl", msgs=(("user", "BBB content"), ("assistant", "ok")))
        f.run()
        texts = sorted((f.out / p).read_text() for p in f.files("sessions"))
        self.assertTrue("AAA content" in texts[0] + texts[1] and "BBB content" in texts[0] + texts[1])
        a.unlink()                                   # B now owns the plain name; A's output (newer than B) must not be reused
        f.run()
        files = f.files("sessions")
        self.assertEqual(len(files), 1)
        body = (f.out / files[0]).read_text()
        self.assertIn("BBB content", body)
        self.assertNotIn("AAA content", body)
        f.run()                                      # and it stays that way
        self.assertIn("BBB content", (f.out / f.files("sessions")[0]).read_text())

    def test_a_failed_write_does_not_hand_the_old_output_to_the_new_owner(self):
        f = self.f
        a = f.sess("dup", sub="--a--", name="a.jsonl", msgs=(("user", "AAA content"), ("assistant", "ok")))
        f.sess("dup", sub="--b--", name="b.jsonl", msgs=(("user", "BBB content"), ("assistant", "ok")))
        f.run()
        a.unlink()
        day = f.out / "sessions/2026-10-20"
        day.chmod(0o555)
        self.addCleanup(lambda: day.chmod(0o755))
        if os.access(day, os.W_OK):
            self.skipTest("running as a user that ignores permissions")
        f.run(check=1)
        day.chmod(0o755)
        f.run()
        files = f.files("sessions")
        self.assertEqual(len(files), 1)
        body = (f.out / files[0]).read_text()
        self.assertIn("BBB content", body)
        self.assertNotIn("AAA content", body)

    def test_nothing_to_index(self):
        f = self.f
        f.sess("empty", msgs=())
        f.sess("junk", "not json\n{broken\n")
        f.put(f.sessions / "x" / "notes.txt", "x")
        f.recap("nosummary", summary="")
        f.run()
        self.assertEqual(f.files(), [])


class ClaudeTest(Base):
    def test_layout_frontmatter_title_and_filters(self):
        f = self.f
        f.cc([
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-10-20T09:59:59.000Z", "sessionId": "cc1", "content": "QUEUED"},
            cc_user("find the parser bug"),
            {"type": "attachment", "attachment": {"type": "environment"}, "timestamp": "t", "sessionId": "cc1",
             "rendered": [{"content": "<system-reminder>ATTACHED-REMINDER</system-reminder>"}]},
            cc_user("<local-command-caveat>CAVEAT</local-command-caveat>", isMeta=True),
            cc_user("<system-reminder>\nINJECTED-REMINDER\n</system-reminder>"),
            cc_asst([{"type": "thinking", "thinking": "THINK"}, {"type": "text", "text": "# heading\nit is line 4"},
                     {"type": "tool_use", "name": "Bash", "input": {"command": "TOOL-CALL"}}]),
            cc_user([{"type": "tool_result", "content": "TOOL-OUTPUT"}]),
            cc_user([{"type": "text", "text": "and the lexer?"}], ts="2026-10-20T10:02:00.000Z"),
            cc_user("COMPACT " + "z" * 9000, isCompactSummary=True, ts="2026-10-20T10:03:00.000Z"),
            {"type": "ai-title", "aiTitle": "Old title", "sessionId": "cc1"},
            {"type": "ai-title", "aiTitle": "Parser bug hunt", "sessionId": "cc1"},
            {"type": "api-request-blob", "message": {"role": "user", "content": [{"type": "text", "text": "API-BLOB"}]}},
        ])
        f.run()
        self.assertEqual(f.files("claude-sessions"), ["claude-sessions/2026-10-20/cc1.md"])
        s = (f.out / "claude-sessions/2026-10-20/cc1.md").read_text()
        self.assertTrue(s.startswith('---\nsession: cc1\ncwd: "/w/proj"\nstarted: "2026-10-20T09:59:59.000Z"\n---\n# Parser bug hunt\n'), s[:200])
        self.assertIn("## user 2026-10-20T10:00:00.000Z\n\nfind the parser bug", s)
        self.assertIn("## assistant 2026-10-20T10:01:00.000Z\n\n\\# heading\nit is line 4", s)
        self.assertIn("## user 2026-10-20T10:02:00.000Z\n\nand the lexer?", s)
        self.assertIn("## compaction 2026-10-20T10:03:00.000Z", s)
        self.assertNotIn("z" * 8000, s)
        for bad in ("QUEUED", "ATTACHED-REMINDER", "CAVEAT", "INJECTED-REMINDER", "THINK", "TOOL-CALL", "TOOL-OUTPUT", "API-BLOB"):
            self.assertNotIn(bad, s)

    def test_custom_title_wins_and_first_prompt_is_the_fallback(self):
        f = self.f
        f.cc([cc_user("hello there"), cc_asst([{"type": "text", "text": "hi"}]),
              {"type": "ai-title", "aiTitle": "AI", "sessionId": "cc1"}, {"type": "custom-title", "customTitle": "Mine", "sessionId": "cc1"}])
        f.cc([cc_user("second prompt", sid="cc2"), cc_asst([{"type": "text", "text": "ok"}], sid="cc2")], rel="-w-proj/cc2.jsonl")
        f.run()
        self.assertIn("\n# Mine\n", (f.out / "claude-sessions/2026-10-20/cc1.md").read_text())
        self.assertIn("\n# second prompt\n", (f.out / "claude-sessions/2026-10-20/cc2.md").read_text())

    def test_subagent_transcripts_name_their_parent(self):
        f = self.f
        f.cc([cc_user("main"), cc_asst([{"type": "text", "text": "ok"}])])
        f.cc([cc_user("sub task", isSidechain=True), cc_asst([{"type": "text", "text": "done"}])],
             rel="-w-proj/cc1/subagents/agent-a1.jsonl")
        f.run()
        self.assertEqual(f.files("claude-sessions"), ["claude-sessions/2026-10-20/cc1-agent-a1.md", "claude-sessions/2026-10-20/cc1.md"])
        self.assertIn("session: cc1\n", (f.out / "claude-sessions/2026-10-20/cc1-agent-a1.md").read_text())

    def test_nothing_to_index_and_incremental(self):
        f = self.f
        f.cc([{"type": "queue-operation", "timestamp": "t", "sessionId": "e"}], rel="-x/e.jsonl")
        f.cc([cc_user("hi"), cc_asst([{"type": "text", "text": "yo"}])])
        f.run()
        self.assertEqual(f.files("claude-sessions"), ["claude-sessions/2026-10-20/cc1.md"])
        self.assertIn("claude-sessions: 0 written, 1 unchanged", f.run().stdout)


class CodexTest(Base):
    def test_layout_and_filters(self):
        f = self.f
        f.cx([
            cx_meta(),
            cx_msg("developer", "DEV-PERMISSIONS"),
            cx_msg("user", "# AGENTS.md instructions for /w\n\n<INSTRUCTIONS>\nAGENTS-BODY\n</INSTRUCTIONS>"),
            cx_msg("user", "<environment_context>\n  <cwd>/w</cwd>\n</environment_context>"),
            {"timestamp": "t", "type": "world_state", "payload": {"state": {"agents_md": {"text": "WORLD"}}}},
            cx_msg("user", "fix the flaky test", ts="2026-10-20T10:02:00.000Z"),
            {"timestamp": "t", "type": "response_item", "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "REASONING"}]}},
            {"timestamp": "t", "type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "TOOL-ARGS"}},
            {"timestamp": "t", "type": "response_item", "payload": {"type": "function_call_output", "output": "TOOL-OUTPUT"}},
            {"timestamp": "t", "type": "event_msg", "payload": {"type": "agent_message", "message": "EVENT-COPY"}},
            cx_msg("assistant", "## Done\nretried the clock", ts="2026-10-20T10:03:00.000Z"),
            {"timestamp": "2026-10-20T10:04:00.000Z", "type": "compacted", "payload": {"message": "COMPACTED SUMMARY"}},
        ])
        f.run()
        self.assertEqual(f.files("codex-sessions"), ["codex-sessions/2026-10-20/cx1.md"])
        s = (f.out / "codex-sessions/2026-10-20/cx1.md").read_text()
        self.assertTrue(s.startswith('---\nsession: cx1\ncwd: "/w/codex"\nstarted: "2026-10-20T10:00:00.000Z"\n---\n# fix the flaky test\n'), s[:200])
        self.assertIn("## user 2026-10-20T10:02:00.000Z\n\nfix the flaky test", s)
        self.assertIn("## assistant 2026-10-20T10:03:00.000Z\n\n\\## Done\nretried the clock", s)
        self.assertIn("## compaction 2026-10-20T10:04:00.000Z\n\nCOMPACTED SUMMARY", s)
        for bad in ("BASE-INSTR", "DEV-PERMISSIONS", "AGENTS-BODY", "environment_context", "WORLD", "REASONING", "TOOL-ARGS",
                    "TOOL-OUTPUT", "EVENT-COPY"):
            self.assertNotIn(bad, s)

    def test_only_injected_context_is_nothing_to_index(self):
        f = self.f
        f.cx([cx_meta(), cx_msg("user", "<environment_context>x</environment_context>")])
        f.cx(["not json"], rel="2026/10/20/bad.jsonl")
        f.run()
        self.assertEqual(f.files("codex-sessions"), [])


class CursorTest(Base):
    def test_layout_frontmatter_and_filters(self):
        f = self.f
        long_inst = "<t3_code_orchestration_instructions>\n" + ("boiler " * 700) + "\n</t3_code_orchestration_instructions>"
        user_wrapped = (
            "<timestamp>Tuesday, Dec 22, 2026, 2:30 PM (UTC-8)</timestamp>\n"
            "<user_query>\n" + long_inst + "\n\n"
            "<user_request>\nfind the cursor parser bug\n</user_request>"
            "<runtime_info>runtime</runtime_info>\n"
            "<workspace_folders>\n- Your working directory: /w/cur\n</workspace_folders>\n"
            "</user_query>"
        )
        fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
        fake_sk = "sk-ant-" + "fake1234567890123456789012345678901234"
        f.cur([
            {"role": "user", "message": {"content": [{"type": "text", "text": user_wrapped}]}},
            {"role": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": "HIDDEN-THINK"},
                {"type": "tool_use", "name": "Shell", "input": {"command": "echo " + fake_aws}},
                {"type": "text", "text": "# heading\nit is in cursor line 7"},
            ]}},
            {"role": "user", "message": {"content": [
                {"type": "tool_result", "content": fake_sk},
            ]}},
            {"role": "tool", "message": {"content": [{"type": "text", "text": "TOOL-ROLE-KEY-" + fake_aws}]}},
            {"role": "system", "message": {"content": [{"type": "text", "text": "SYSTEM-ROLE"}]}},
            {"role": "user", "message": {"content": [{"type": "text", "text": "<system-reminder>INJECTED</system-reminder>"}]}},
        ])
        f.run()
        self.assertEqual(f.files("cursor-sessions"), ["cursor-sessions/2026-12-22/agent-cur1.md"])
        s = (f.out / "cursor-sessions/2026-12-22/agent-cur1.md").read_text()
        self.assertTrue(s.startswith('---\nsession: agent-cur1\ncwd: "/w/cur"\nstarted: "2026-12-22T22:30:00Z"\n---\n# find the cursor parser bug\n'), s[:260])
        self.assertIn("## user 2026-12-22T22:30:00Z\n\nfind the cursor parser bug", s)
        self.assertIn("## assistant \n\n\\# heading\nit is in cursor line 7", s)
        for bad in ("boiler", "HIDDEN-THINK", fake_aws, fake_sk, "TOOL-ROLE", "SYSTEM-ROLE", "INJECTED", "runtime_info"):
            self.assertNotIn(bad, s)

    def test_plain_cursor_transcript_without_wrappers_uses_mtime_and_ignores_non_jsonl(self):
        f = self.f
        f.cur([
            {"role": "user", "message": {"content": [{"type": "text", "text": "plain cursor question"}]}},
            {"role": "assistant", "message": {"content": [{"type": "text", "text": "plain cursor answer"}]}},
        ], rel="proj/agent-transcripts/agent-plain/agent-plain.jsonl")
        f.put(f.cursor / "proj/mcp-auth.json", '{"token": "DO-NOT-EXPORT"}')
        f.put(f.cursor / "proj/sdk-agent-store/store.db", "DO-NOT-EXPORT-DB")
        f.run()
        files = f.files("cursor-sessions")
        self.assertEqual(len(files), 1, files)
        s = (f.out / files[0]).read_text()
        self.assertIn("plain cursor question", s)
        self.assertIn("plain cursor answer", s)
        self.assertNotIn("DO-NOT-EXPORT", s)

    def test_nothing_to_index_and_incremental(self):
        f = self.f
        f.cur([{"role": "assistant", "message": {"content": [{"type": "tool_use", "name": "Shell", "input": {}}]}}],
              rel="proj/agent-transcripts/empty/empty.jsonl")
        f.cur([{"role": "user", "message": {"content": [{"type": "text", "text": "hi cursor"}]}}])
        f.run()
        self.assertEqual(len(f.files("cursor-sessions")), 1)
        self.assertIn("cursor-sessions: 0 written, 1 unchanged", f.run().stdout)


class AntigravityTest(Base):
    def test_layout_frontmatter_and_filters_preferring_full_over_compact(self):
        f = self.f
        long_inst = "<t3_code_instructions>\n" + ("instruction " * 450) + "\n</t3_code_instructions>"
        user_full = (
            "<USER_REQUEST>\n" + long_inst + "\n\n"
            "<user_request>\nwe decided to use keyword search\n</user_request>"
            "<runtime_info>rt</runtime_info>\n"
            "<workspace_folders>\n- Your working directory: /w/ag\n</workspace_folders>\n"
            "</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-07\n</ADDITIONAL_METADATA>"
        )
        # Compact transcript.jsonl truncates before <user_request>; exporter must prefer transcript_full.jsonl and write once.
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-07T00:31:59Z",
             "content": user_full[:4096], "truncated_fields": ["content"]},
        ], sid="ag-main", name="transcript.jsonl")
        fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
        fake_sk = "sk-ant-" + "fake1234567890123456789012345678901234"
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-07T00:31:59Z", "content": user_full},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-07T00:32:10Z",
             "thinking": "PRIVATE-THINK", "tool_calls": [{"name": "run_command", "args": {"cmd": "echo " + fake_aws}}]},
            {"step_index": 2, "type": "GENERIC", "source": "MODEL", "created_at": "2026-12-07T00:32:12Z",
             "exit_code": 0, "content": "TOOL-OUTPUT-KEY " + fake_sk},
            {"step_index": 3, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-12-07T00:32:13Z", "content": "SYS-MSG"},
            {"step_index": 4, "type": "ERROR_MESSAGE", "source": "SYSTEM", "created_at": "2026-12-07T00:32:14Z", "error": "ERR-MSG"},
            {"step_index": 5, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-07T00:32:20Z",
             "thinking": "MORE-THINK", "content": "# Decision\nkeyword search is the default"},
            {"step_index": 6, "type": "CHECKPOINT", "source": "SYSTEM", "created_at": "2026-12-07T01:00:00Z",
             "content": "COMPACT-AG " + "z" * 9000},
        ], sid="ag-main", name="transcript_full.jsonl")
        f.run()
        self.assertEqual(f.files("antigravity-sessions"), ["antigravity-sessions/2026-12-07/ag-main.md"])
        s = (f.out / "antigravity-sessions/2026-12-07/ag-main.md").read_text()
        self.assertTrue(s.startswith('---\nsession: ag-main\ncwd: "/w/ag"\nstarted: "2026-12-07T00:31:59Z"\n---\n# we decided to use keyword search\n'), s[:260])
        self.assertIn("## user 2026-12-07T00:31:59Z\n\nwe decided to use keyword search", s)
        self.assertIn("## assistant 2026-12-07T00:32:20Z\n\n\\# Decision\nkeyword search is the default", s)
        for bad in ("instruction instruction", "PRIVATE-THINK", "MORE-THINK", fake_aws, "TOOL-OUTPUT-KEY",
                    fake_sk, "SYS-MSG", "ERR-MSG", "ADDITIONAL_METADATA", "COMPACT-AG"):
            self.assertNotIn(bad, s)

    def test_multi_day_antigravity_session_splits_one_file_per_day_and_is_incremental(self):
        f = self.f
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-07T10:00:00Z",
             "content": "<USER_REQUEST>\n<user_request>\nday one chromium policy decision\n</user_request></USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-07T10:00:05Z",
             "content": "day one reply"},
            {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T11:00:00Z",
             "content": "<USER_REQUEST>\n<user_request>\nday two truenas ssh notes\n</user_request></USER_REQUEST>"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-08T11:00:05Z",
             "content": "day two reply"},
        ], sid="multi-ag")
        f.run()
        self.assertEqual(f.files("antigravity-sessions"), [
            "antigravity-sessions/2026-12-07/multi-ag.md",
            "antigravity-sessions/2026-12-08/multi-ag.md",
        ])
        d1 = (f.out / "antigravity-sessions/2026-12-07/multi-ag.md").read_text()
        d2 = (f.out / "antigravity-sessions/2026-12-08/multi-ag.md").read_text()
        self.assertIn("day one chromium policy decision", d1)
        self.assertNotIn("day two truenas ssh notes", d1)
        self.assertIn("day two truenas ssh notes", d2)
        self.assertNotIn("day one chromium policy decision", d2)
        self.assertIn('started: "2026-12-08T11:00:00Z"\n', d2)
        self.assertIn("antigravity-sessions: 0 written, 2 unchanged", f.run().stdout)

    def test_truncated_compact_transcript_boilerplate_is_dropped(self):
        f = self.f
        cut = "<USER_REQUEST>\n<t3_code_instructions>\n" + ("setup " * 700)
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-09T10:00:00Z",
             "content": cut[:4096], "truncated_fields": ["content"]},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-09T10:00:05Z",
             "content": "assistant real reply"},
        ], sid="trunc1", name="transcript.jsonl")
        f.run()
        s = (f.out / "antigravity-sessions/2026-12-09/trunc1.md").read_text()
        self.assertIn("assistant real reply", s)
        self.assertNotIn("t3_code_instructions", s)
        self.assertNotIn("setup setup", s)

    def test_busy_day_antigravity_session_splits_into_sized_chunks_and_is_incremental(self):
        f = self.f
        rows = []
        step = 0
        for topic in ("alpha routing", "truenas ssh", "gamma widgets"):
            rows.append({"step_index": step, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                         "created_at": "2026-12-09T10:%02d:00Z" % step,
                         "content": "<USER_REQUEST>\n<user_request>\n%s details %s\n</user_request></USER_REQUEST>" % (topic, "x" * 2400)})
            rows.append({"step_index": step + 1, "type": "PLANNER_RESPONSE", "source": "MODEL",
                         "created_at": "2026-12-09T10:%02d:30Z" % step,
                         "content": "%s reply %s" % (topic, "y" * 2400)})
            step += 2
        f.ag(rows, sid="busy-ag")
        t3db = f.root / "busy-t3.sqlite"
        t3_db(t3db, [{"id": "T-MAIN", "title": "Main", "antigravity": "busy-ag", "messages": []}])
        f.t3db = t3db
        f.run()
        files = f.files("antigravity-sessions")
        self.assertEqual(files, [
            "antigravity-sessions/2026-12-09/busy-ag-p01.md",
            "antigravity-sessions/2026-12-09/busy-ag-p02.md",
            "antigravity-sessions/2026-12-09/busy-ag-p03.md",
        ])
        p2 = (f.out / "antigravity-sessions/2026-12-09/busy-ag-p02.md").read_text()
        self.assertIn("# Main — truenas ssh details", p2)
        self.assertNotIn("alpha routing", p2)
        self.assertNotIn("gamma widgets", p2)
        self.assertIn("antigravity-sessions: 0 written, 3 unchanged", f.run().stdout)

    def test_partial_missing_antigravity_root_or_account_brain_keeps_prior_exports(self):
        f = self.f
        cli_root = f.root / "ag-cli"
        acp_root = f.root / "ag-acp"
        cli_root.mkdir()
        acp_root.mkdir()
        f.ag([{"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T10:00:00Z", "content": "cli chat"}],
             sid="cli1", root=cli_root)
        f.ag([{"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-07T10:00:00Z", "content": "main acp chat"}],
             sid="main1", root=acp_root, acp_acct="acct1")
        f.run("--antigravity-root", str(cli_root), "--antigravity-root", str(acp_root))
        self.assertEqual(f.files("antigravity-sessions"), [
            "antigravity-sessions/2026-12-07/main1.md",
            "antigravity-sessions/2026-12-08/cli1.md",
        ])
        # First: account's antigravity-acp/brain disappears while top-level acp_root still exists.
        shutil.rmtree(acp_root / "acct1" / "antigravity-acp" / "brain")
        p1 = f.run("--antigravity-root", str(cli_root), "--antigravity-root", str(acp_root))
        self.assertIn("prior exports are kept", p1.stderr)
        self.assertEqual(f.files("antigravity-sessions"), [
            "antigravity-sessions/2026-12-07/main1.md",
            "antigravity-sessions/2026-12-08/cli1.md",
        ])
        # Second: top-level acp_root itself disappears.
        shutil.rmtree(acp_root)
        p2 = f.run("--antigravity-root", str(cli_root), "--antigravity-root", str(acp_root))
        self.assertIn("prior exports are kept", p2.stderr)
        self.assertEqual(f.files("antigravity-sessions"), [
            "antigravity-sessions/2026-12-07/main1.md",
            "antigravity-sessions/2026-12-08/cli1.md",
        ])

    def test_cli_and_t3_acp_roots_both_export_and_never_open_login_files(self):
        f = self.f
        cli_root = f.root / "ag-cli"
        acp_root = f.root / "ag-acp"
        cli_root.mkdir()
        acp_root.mkdir()
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T10:00:00Z",
             "content": "<USER_REQUEST>\ncli prompt\n</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-08T10:00:05Z", "content": "cli reply"},
        ], sid="cli1", root=cli_root)
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-07T09:00:00Z",
             "content": "<USER_REQUEST>\nacp prompt\n</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-07T09:00:05Z", "content": "acp reply"},
        ], sid="acp1", root=acp_root, acp_acct="acct-hash")
        # Unreadable login files beside the brain trees: exporter must never open or stat them.
        login1 = f.put(cli_root / "oauth_creds.json", '{"refresh_token": "SECRET-LOGIN"}')
        login2 = f.put(acp_root / "acct-hash" / "antigravity-acp" / "oauth_creds.json", '{"refresh_token": "SECRET-LOGIN-2"}')
        login1.chmod(0)
        login2.chmod(0)
        self.addCleanup(lambda: (login1.chmod(0o644), login2.chmod(0o644)))
        f.run("--antigravity-root", str(cli_root), "--antigravity-root", str(acp_root))
        self.assertEqual(f.files("antigravity-sessions"),
                         ["antigravity-sessions/2026-12-07/acp1.md", "antigravity-sessions/2026-12-08/cli1.md"])
        self.assertIn("cli prompt", (f.out / "antigravity-sessions/2026-12-08/cli1.md").read_text())
        self.assertIn("acp prompt", (f.out / "antigravity-sessions/2026-12-07/acp1.md").read_text())

    def test_falls_back_to_transcript_jsonl_when_full_is_absent(self):
        f = self.f
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-09T10:00:00Z", "content": "short only"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-09T10:00:05Z", "content": "short reply"},
        ], sid="short1", name="transcript.jsonl")
        f.run()
        self.assertEqual(f.files("antigravity-sessions"), ["antigravity-sessions/2026-12-09/short1.md"])
        self.assertIn("short only", (f.out / "antigravity-sessions/2026-12-09/short1.md").read_text())

    def test_one_missing_antigravity_root_still_exports_the_other(self):
        f = self.f
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-10T10:00:00Z", "content": "from existing root"},
        ], sid="ok1")
        f.run("--antigravity-root", str(f.root / "missing-ag"), "--antigravity-root", str(f.antigravity))
        self.assertEqual(f.files("antigravity-sessions"), ["antigravity-sessions/2026-12-10/ok1.md"])


class SourcesTest(Base):
    def test_every_collection_folder_exists_even_without_sources(self):
        f = self.f
        for d in (f.claude, f.codex, f.cursor, f.antigravity):
            d.rmdir()
        p = f.run()
        self.assertIn("claude-sessions: source", p.stderr)
        self.assertIn("cursor-sessions: source", p.stderr)
        self.assertIn("antigravity-sessions: source", p.stderr)
        for kind in ("sessions", "claude-sessions", "codex-sessions", "cursor-sessions", "antigravity-sessions", "recaps"):
            self.assertTrue((f.out / kind).is_dir(), kind)

    def test_one_missing_root_does_not_prune_another_kind(self):
        f = self.f
        f.cc([cc_user("hi"), cc_asst([{"type": "text", "text": "yo"}])])
        f.cx([cx_meta(), cx_msg("user", "hi"), cx_msg("assistant", "yo")])
        f.sess("s1")
        f.run()
        mine = f.files()
        self.assertEqual(len(mine), 3, mine)
        subprocess.run(["rm", "-rf", str(f.claude)])
        f.run()
        self.assertEqual(f.files(), mine, "a missing ~/.claude must not wipe its corpus or the others")
        (f.codex / "2026/10/20/rollout-2026-10-20T10-00-00-cx1.jsonl").unlink()
        f.run()
        self.assertEqual(f.files(), [m for m in mine if not m.startswith("codex-")])


class IncrementalTest(Base):
    def counts(self, f):
        out = f.run().stdout
        return out

    def test_second_run_writes_nothing_and_never_reads_unchanged_files(self):
        f = self.f
        f.sess("s1")
        f.recap("r1")
        f.sess("empty", msgs=())
        f.run()
        before = {p: (f.out / p).stat().st_mtime_ns for p in f.files()}
        out = f.run().stdout
        self.assertIn("sessions: 0 written, 1 unchanged", out)
        self.assertIn("recaps: 0 written, 1 unchanged", out)
        self.assertEqual({p: (f.out / p).stat().st_mtime_ns for p in f.files()}, before)

    def test_unchanged_sources_are_not_even_opened_whole(self):
        f = self.f
        p = f.sess("s1")
        f.run()
        good = p.read_text()
        p.write_text(good.split("\n")[0] + "\nGARBAGE THAT WOULD NOT PARSE\n")   # same header, rest corrupted...
        old = time.time() - 3600
        os.utime(p, (old, old))                                                   # ...but not newer than the output
        f.run()
        self.assertIn("hello world", (f.out / "sessions/2026-10-20/s1.md").read_text())

    def test_a_changed_source_is_rewritten(self):
        f = self.f
        p = f.sess("s1")
        f.run()
        f.put(p, session("s1", msgs=(("user", "hello world"), ("assistant", "hi there"), ("user", "a follow up"))))
        newer = time.time() + 10
        os.utime(p, (newer, newer))
        self.assertIn("sessions: 1 written", f.run().stdout)
        self.assertIn("a follow up", (f.out / "sessions/2026-10-20/s1.md").read_text())

    def test_a_source_with_nothing_to_export_is_remembered_by_mtime(self):
        f = self.f
        p = f.sess("e", msgs=())
        f.run()
        st = p.stat()
        p.write_text(session("e"))
        os.utime(p, (st.st_atime, st.st_mtime))      # content changed, mtime did not: the remembered verdict stands
        f.run()
        self.assertEqual(f.files(), [])

    def test_an_empty_session_is_not_reread_until_it_changes(self):
        f = self.f
        p = f.sess("e", msgs=())
        f.run()
        self.assertEqual(f.files(), [])
        f.put(p, session("e"))
        newer = time.time() + 10
        os.utime(p, (newer, newer))
        f.run()
        self.assertEqual(f.files("sessions"), ["sessions/2026-10-20/e.md"])


class PruneTest(Base):
    def test_old_sources_are_not_exported_and_aged_outputs_go(self):
        f = self.f
        f.sess("new", age_days=1)
        f.sess("old", age_days=400, name="old.jsonl")
        f.recap("rnew", age_days=1)
        f.recap("rold", day="2026-05-01", age_days=400)
        out = f.run().stdout
        self.assertEqual(f.files(), ["recaps/2026-10-26/rnew.md", "sessions/2026-10-20/new.md"])
        self.assertIn("1 older than 365 days", out)
        # now the new session ages out
        new = f.sessions / "--w-proj--" / "2026-10-20T10-00-00-000Z_new.jsonl"
        t = time.time() - 370 * DAY
        os.utime(new, (t, t))
        f.run()
        self.assertEqual(f.files("sessions"), [])
        self.assertFalse((f.out / "sessions/2026-10-20").exists(), "empty day dir removed")

    def test_days_option(self):
        f = self.f
        f.sess("a", age_days=5)
        f.sess("b", age_days=20, name="b.jsonl", started="2026-10-01T00:00:00Z")
        f.run("--days", "10")
        self.assertEqual(f.files("sessions"), ["sessions/2026-10-20/a.md"])

    def test_deleted_source_is_pruned_and_stale_temp_files_go(self):
        f = self.f
        p = f.sess("gone")
        f.recap("keep")
        f.run()
        p.unlink()
        (f.out / "sessions/2026-10-20").mkdir(parents=True, exist_ok=True)
        (f.out / "recaps/2026-10-26/keep.md.tmp-123").write_text("half")
        f.run()
        self.assertEqual(f.files(), ["recaps/2026-10-26/keep.md"])
        self.assertFalse((f.out / "recaps/2026-10-26/keep.md.tmp-123").exists())

    def test_a_missing_or_unreadable_source_root_prunes_nothing(self):
        f = self.f
        f.sess("s1")
        f.recap("r1")
        f.run()
        mine = f.files()
        subprocess.run(["rm", "-rf", str(f.sessions)])
        p = f.run()
        self.assertIn("does not exist", p.stderr)
        self.assertEqual(f.files(), mine, "an unmounted or moved root must not wipe the corpus")
        f.sessions.mkdir()
        f.sess("s1")
        d = f.sessions / "--locked--"
        d.mkdir()
        d.chmod(0)
        self.addCleanup(lambda: d.chmod(0o755))
        if os.access(d, os.R_OK):
            self.skipTest("running as a user that ignores permissions")
        p = f.run(check=1)
        self.assertEqual(f.files(), mine)

    def test_a_source_that_cannot_be_stat_ed_prunes_nothing(self):
        f = self.f
        f.sess("s1", sub="--ok--")
        f.sess("s2", sub="--locked--", name="b.jsonl")
        f.run()
        mine = f.files()
        d = f.sessions / "--locked--"
        d.chmod(0o444)                                # listable, but its entries cannot be stat-ed
        self.addCleanup(lambda: d.chmod(0o755))
        if os.access(d / "b.jsonl", os.R_OK):
            self.skipTest("running as a user that ignores permissions")
        p = f.run(check=1)
        self.assertIn("Permission denied", p.stderr)
        self.assertEqual(f.files(), mine)

    def test_a_second_exporter_is_refused_while_one_runs(self):
        f = self.f
        f.sess("s1")
        f.run()
        before = f.files()
        with open(f.out / ".qmd-export.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            f.sess("s2", name="s2.jsonl")
            p = f.run(check=3, real=True)
            self.assertIn("another qmd-export", p.stderr)
            self.assertEqual(f.files(), before)
            f.run("--dry-run")                         # a dry run only reads, so it does not need the lock
        f.run()
        self.assertEqual(len(f.files("sessions")), 2)

    def test_dry_run_changes_nothing(self):
        f = self.f
        f.sess("s1")
        f.run("--dry-run")
        self.assertFalse(f.out.exists())
        f.run()
        before = f.files()
        f.sess("s2", name="s2.jsonl")
        (f.sessions / "--w-proj--" / "2026-10-20T10-00-00-000Z_s1.jsonl").unlink()
        out = f.run("--dry-run").stdout
        self.assertEqual(f.files(), before)
        self.assertIn("1 written", out)
        self.assertIn("1 pruned", out)

    def test_refuses_a_directory_it_did_not_make(self):
        f = self.f
        f.out.mkdir()
        (f.out / "important.md").write_text("mine")
        f.sess("s1")
        p = f.run(check=2)
        self.assertIn("refusing", p.stderr)
        self.assertEqual(sorted(x.name for x in f.out.iterdir()), ["important.md"])
        self.assertEqual((f.out / "important.md").read_text(), "mine")


class ArgsTest(Base):
    def test_bad_days(self):
        p = self.f.run("--days", "0", check=2)
        self.assertIn("--days", p.stderr)

    def test_quiet(self):
        self.f.sess("s1")
        self.assertEqual(self.f.run("-q").stdout, "")

    def test_defaults_are_relative_to_home(self):
        home = self.f.root / "home"
        (home / ".pi/agent/sessions/--x--").mkdir(parents=True)
        self.f.put(home / ".pi/agent/sessions/--x--/a.jsonl", session("hs"))
        self.f.put(home / ".local/share/session-recap/records/2026-10-26/rr.json",
                   json.dumps({"record_id": "rr", "created_at": "2026-10-26T00:00:00Z", "summary": "s"}))
        # Without index.yml, fail closed: Pi/Claude/Codex/recaps run, Cursor/Antigravity stay skipped.
        env = dict(os.environ, HOME=str(home), QMD_CONFIG_DIR=str(home / ".config/qmd"), QMD_EXPORT_T3_DB=str(self.f.t3db))
        p = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((home / ".local/share/qmd-corpus/sessions/2026-10-20/hs.md").exists())
        self.assertTrue((home / ".local/share/qmd-corpus/recaps/2026-10-26/rr.md").exists())
        self.assertIn("claude-sessions: source %s/.claude/projects does not exist" % home, p.stderr)
        self.assertIn("codex-sessions: source %s/.codex/sessions does not exist" % home, p.stderr)
        self.assertFalse((home / ".local/share/qmd-corpus/cursor-sessions").exists())
        self.assertFalse((home / ".local/share/qmd-corpus/antigravity-sessions").exists())
        # With personal index.yml declaring cursor-sessions and antigravity-sessions, defaults use $HOME paths.
        (home / ".config/qmd").mkdir(parents=True)
        (home / ".config/qmd/index.yml").write_text("collections:\n  cursor-sessions:\n  antigravity-sessions:\nmodels:\n")
        p2 = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("cursor-sessions: source %s/.cursor/projects does not exist" % home, p2.stderr)
        self.assertIn("antigravity-sessions: source", p2.stderr)

    def test_work_index_yml_and_missing_or_empty_config_skip_cursor_and_antigravity(self):
        cfg = self.f.root / "work-chezmoi.yaml"
        cfg.write_text("data:\n  profile: axon-work-computer\n")
        idx_tmpl = (REPO / "dot_config/qmd/index.yml.tmpl").read_text()
        for mode in ("work", "missing", "empty"):
            with self.subTest(mode=mode):
                home = self.f.root / ("work-home-" + mode)
                (home / ".pi/agent/sessions/--x--").mkdir(parents=True)
                self.f.put(home / ".pi/agent/sessions/--x--/a.jsonl", session("ws"))
                self.f.put(home / ".cursor/projects/p/agent-transcripts/c1/c1.jsonl",
                           jl({"role": "user", "message": {"content": [{"type": "text", "text": "WORK-CURSOR-SECRET"}]}}))
                self.f.put(home / ".gemini/antigravity-cli/brain/a1/.system_generated/logs/transcript_full.jsonl",
                           jl({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-10T10:00:00Z", "content": "WORK-AG-SECRET"}))
                if mode == "work":
                    r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(idx_tmpl)), "--config", str(cfg),
                                        "--config-format", "yaml", "--destination", str(home), "execute-template"],
                                       input=idx_tmpl, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=60)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    (home / ".config/qmd").mkdir(parents=True)
                    (home / ".config/qmd/index.yml").write_text(r.stdout)
                elif mode == "empty":
                    (home / ".config/qmd").mkdir(parents=True)
                    (home / ".config/qmd/index.yml").write_text("")
                env = dict(os.environ, HOME=str(home), QMD_CONFIG_DIR=str(home / ".config/qmd"), QMD_EXPORT_T3_DB=str(self.f.t3db))
                p = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertTrue((home / ".local/share/qmd-corpus/sessions/2026-10-20/ws.md").exists())
                self.assertFalse((home / ".local/share/qmd-corpus/cursor-sessions").exists())
                self.assertFalse((home / ".local/share/qmd-corpus/antigravity-sessions").exists())
                self.assertNotIn("cursor-sessions", p.stdout + p.stderr)
                self.assertNotIn("antigravity-sessions", p.stdout + p.stderr)


def ts_at(s):
    """A T3-style stamp s seconds after 2026-10-20T10:00:00Z (the day the fixtures use)."""
    t = datetime(2026, 10, 20, 10, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=s)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def t3_db(path, threads, projects=(("p1", "widgets"),)):
    """A T3 state db with T3's table and column names (the ones the exporter reads, plus the NOT NULL ones), written with the
    sqlite3 module here. A thread: id, title, claude (a Claude session id), codex (a Codex session id), parent (a thread id),
    updated, project, and messages [(stamp, text, 'user' or 'agent')] in order."""
    db = sqlite3.connect(str(path))
    db.executescript("""
        CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT, payload_json TEXT NOT NULL);
        CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id TEXT PRIMARY KEY, thread_id TEXT,
            driver TEXT, payload_json TEXT NOT NULL);
        CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, role TEXT NOT NULL,
            streaming INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
    """)
    db.executemany("INSERT INTO projection_projects VALUES (?, ?)", projects)
    for t in threads:
        last = t["messages"][-1][0] if t.get("messages") else ts_at(0)
        lineage = {"lineage": {"parentThreadId": t["parent"]}} if t.get("parent") else {}
        db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, NULL, ?)",
                   (t["id"], t.get("project", "p1"), t["title"], last, t.get("updated", last), json.dumps({"id": t["id"], **lineage})))
        for driver, key in (("claudeAgent", "claude"), ("codex", "codex"), ("cursor", "cursor"), ("antigravity", "antigravity")):
            if t.get(key):
                db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                           ("pt-%s-%s" % (t["id"], driver), t["id"], driver,
                            json.dumps({"driver": driver, "nativeThreadRef": {"driver": driver, "nativeId": t[key]}})))
        for i, (at, text, by) in enumerate(t.get("messages", [])):
            db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, 'user', 0, ?, ?, ?)",
                       ("%s-m%d" % (t["id"], i), t["id"], at, at, json.dumps({"text": text, "createdBy": by})))
    db.commit()
    db.close()


class T3Test(Base):
    def setUp(self):
        super().setUp()
        self.db = self.f.root / "statev2.sqlite"

    def use(self, threads, **kw):
        t3_db(self.db, threads, **kw)
        self.f.t3db = self.db

    def db_exec(self, sql, args=()):
        db = sqlite3.connect(str(self.db))
        db.execute(sql, args)
        db.commit()
        db.close()

    def claude_out(self, name="cc1"):
        return (self.f.out / ("claude-sessions/2026-10-20/%s.md" % name)).read_text()

    def test_header_carries_the_thread_title_project_and_parent(self):
        f = self.f
        f.cc([cc_user("plan the work"), cc_asst([{"type": "text", "text": "ok"}])])
        self.use([{"id": "P1", "title": "Coordinator"},
                  {"id": "T1", "title": "Fix   the build", "claude": "cc1", "parent": "P1", "messages": [(ts_at(0), "plan the work", "agent")]}])
        f.run()
        self.assertTrue(self.claude_out().startswith(
            '---\nsession: cc1\ncwd: "/w/proj"\nstarted: "2026-10-20T10:00:00.000Z"\n'
            't3_thread: "T1"\nt3_title: "Fix the build"\nt3_project: "widgets"\nt3_parent: "P1"\nt3_parent_title: "Coordinator"\n'
            '---\n# Fix the build\n'), self.claude_out()[:300])

    def test_owner_and_agent_turns_are_marked_and_unmatched_turns_stay_user(self):
        f = self.f
        f.cc([cc_user("plan the work", ts="2026-10-20T10:00:00.050Z"),
              cc_asst([{"type": "text", "text": "planned"}]),
              cc_user("no,   not that\nthe other one", ts="2026-10-20T10:01:00.070Z"),
              cc_user("typed in a terminal", ts="2026-10-20T10:05:00.000Z")])
        self.use([{"id": "T1", "title": "Fix", "claude": "cc1", "messages": [
            (ts_at(0), "plan the work", "agent"), (ts_at(60), "no, not that the other one", "user")]}])
        f.run()
        s = self.claude_out()
        self.assertIn("## agentturn 2026-10-20T10:00:00.050Z\n\nplan the work\n", s)
        self.assertIn("## ownerturn 2026-10-20T10:01:00.070Z\n\nno,   not that\nthe other one\n", s)
        self.assertIn("## user 2026-10-20T10:05:00.000Z\n\ntyped in a terminal\n", s)
        self.assertIn("## assistant 2026-10-20T10:01:00.000Z\n\nplanned\n", s)
        self.assertEqual((s.count("## ownerturn "), s.count("## agentturn ")), (1, 1))

    def test_repeated_text_pairs_by_time_and_each_t3_message_is_used_once(self):
        f = self.f
        f.cc([cc_user("yes", ts="2026-10-20T10:00:30.100Z"), cc_user("yes", ts="2026-10-20T10:00:10.100Z"),
              cc_user("yes", ts="2026-10-20T10:00:50.000Z")])
        self.use([{"id": "T1", "title": "Yes", "claude": "cc1", "messages": [(ts_at(10), "yes", "user"), (ts_at(30), "yes", "agent")]}])
        f.run()
        s = self.claude_out()
        self.assertIn("## agentturn 2026-10-20T10:00:30.100Z\n\nyes", s)
        self.assertIn("## ownerturn 2026-10-20T10:00:10.100Z\n\nyes", s)
        self.assertIn("## user 2026-10-20T10:00:50.000Z\n\nyes", s)     # no T3 message is left for it

    def test_subagent_files_carry_the_parent_title_and_no_marks(self):
        f = self.f
        f.cc([cc_user("plan the work", ts="2026-10-20T10:00:00.050Z")])
        f.cc([cc_user("plan the work", ts="2026-10-20T10:00:00.060Z", isSidechain=True)], rel="-w-proj/cc1/subagents/agent-a1.jsonl")
        self.use([{"id": "T1", "title": "Parent work", "claude": "cc1", "messages": [(ts_at(0), "plan the work", "agent")]}])
        f.run()
        sub = (f.out / "claude-sessions/2026-10-20/cc1-agent-a1.md").read_text()
        self.assertIn("## agentturn 2026-10-20T10:00:00.050Z", self.claude_out())
        self.assertIn('t3_title: "Parent work"\n', sub)
        self.assertIn("\n# Parent work\n", sub)
        self.assertIn("## user 2026-10-20T10:00:00.060Z\n\nplan the work", sub)
        self.assertNotIn("## ownerturn ", sub)
        self.assertNotIn("## agentturn ", sub)

    def test_sessions_without_a_t3_thread_are_as_before(self):
        f = self.f
        f.cc([cc_user("plan the work"), cc_asst([{"type": "text", "text": "ok"}])])
        self.use([{"id": "T9", "title": "Other", "claude": "cc9", "messages": [(ts_at(0), "plan the work", "agent")]}])
        f.run()
        s = self.claude_out()
        self.assertTrue(s.startswith('---\nsession: cc1\ncwd: "/w/proj"\nstarted: "2026-10-20T10:00:00.000Z"\n---\n# plan the work\n'), s[:200])
        self.assertIn("## user 2026-10-20T10:00:00.000Z\n\nplan the work", s)
        self.assertNotIn("t3_", s)

    def test_a_missing_db_is_silent_and_adds_nothing(self):
        f = self.f
        f.cc([cc_user("plan the work")])
        p = f.run()                                  # self.f.t3db is the missing default
        self.assertEqual(p.stderr, "")
        self.assertNotIn("t3_", self.claude_out())
        self.assertIn("## user 2026-10-20T10:00:00.000Z", self.claude_out())

    def test_a_foreign_schema_or_a_file_that_is_not_a_database_is_silent(self):
        f = self.f
        f.cc([cc_user("plan the work")])
        db = sqlite3.connect(str(self.db))
        db.execute("CREATE TABLE other (x TEXT)")
        db.commit()
        db.close()
        f.t3db = self.db
        p = f.run()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertNotIn("t3_", self.claude_out())
        junk = f.root / "junk.sqlite"
        junk.write_bytes(b"not a database\n" * 20)
        f.t3db = junk
        p = f.run()
        self.assertEqual((p.returncode, p.stderr), (0, ""))

    def test_the_db_is_never_written(self):
        f = self.f
        f.cc([cc_user("plan the work")])
        self.use([{"id": "T1", "title": "Fix", "claude": "cc1", "messages": [(ts_at(0), "plan the work", "agent")]}])
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        f.run()
        f.run()
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)
        self.assertFalse(Path(str(self.db) + "-journal").exists())

    def test_a_t3_title_change_re_renders_the_session_and_nothing_else(self):
        f = self.f
        src = f.cc([cc_user("plan the work", ts="2026-10-20T10:00:00.050Z")])
        self.use([{"id": "T1", "title": "Old title", "claude": "cc1", "messages": [(ts_at(0), "plan the work", "agent")]}])
        f.run()
        self.assertIn("\n# Old title\n", self.claude_out())
        src_mtime = src.stat().st_mtime_ns
        self.db_exec("UPDATE orchestration_v2_projection_threads SET title = 'New title' WHERE thread_id = 'T1'")
        self.assertIn("claude-sessions: 1 written", f.run().stdout)
        self.assertIn('t3_title: "New title"\n', self.claude_out())
        self.assertIn("\n# New title\n", self.claude_out())
        self.assertEqual(src.stat().st_mtime_ns, src_mtime)
        self.assertIn("claude-sessions: 0 written, 1 unchanged", f.run().stdout)

    def test_a_t3_message_change_re_renders_the_marks(self):
        f = self.f
        f.cc([cc_user("plan the work", ts="2026-10-20T10:00:00.050Z")])
        self.use([{"id": "T1", "title": "Fix", "claude": "cc1", "messages": [(ts_at(0), "plan the work", "agent")]}])
        f.run()
        self.assertIn("## agentturn 2026-10-20T10:00:00.050Z", self.claude_out())
        self.db_exec("UPDATE orchestration_v2_projection_messages SET payload_json = ? WHERE message_id = 'T1-m0'",
                     (json.dumps({"text": "plan the work", "createdBy": "user"}),))
        self.assertIn("claude-sessions: 1 written", f.run().stdout)
        self.assertIn("## ownerturn 2026-10-20T10:00:00.050Z", self.claude_out())

    def test_incremental_message_changes_and_daily_sweep_match_a_clean_export(self):
        f = self.f
        f.cc([cc_user("plan the work", ts="2026-10-20T10:00:00.050Z")])

        def snapshot(name, author, sequence):
            # Each source snapshot is immutable. Only the author and event boundary vary.
            home = f.root / name
            t3_store.add(home, "orchestration_events", sequence=sequence, stream_id="T1")
            f.t3db = home / "userdata/statev2.sqlite"
            t3_db(f.t3db, [{"id": "T1", "title": "Fix", "claude": "cc1",
                            "messages": [(ts_at(0), "plan the work", author)]}])

        snapshot("original", "agent", 1)
        f.run()
        original = self.claude_out()
        self.assertIn("## agentturn ", original)
        self.assertIn("claude-sessions: 0 written, 1 unchanged", f.run().stdout)
        # No change to either timestamp. The event identifies which digest to refresh.
        snapshot("edited", "user", 2)
        f.run()
        self.assertIn("## ownerturn ", self.claude_out())
        snapshot("silent", "agent", 2)
        path = f.out / ".qmd-export-state.json"
        state = json.loads(path.read_text())
        state["t3_digests"]["full"] -= DAY
        path.write_text(json.dumps(state))
        f.run()
        self.assertEqual(self.claude_out(), original)

    def test_removing_the_db_re_renders_without_t3_fields(self):
        f = self.f
        f.cc([cc_user("plan the work", ts="2026-10-20T10:00:00.050Z")])
        self.use([{"id": "T1", "title": "Fix", "claude": "cc1", "messages": [(ts_at(0), "plan the work", "agent")]}])
        f.run()
        self.assertIn("t3_title", self.claude_out())
        f.t3db = f.root / "gone.sqlite"
        self.assertIn("claude-sessions: 1 written", f.run().stdout)
        self.assertNotIn("t3_", self.claude_out())
        self.assertIn("## user 2026-10-20T10:00:00.050Z", self.claude_out())

    def test_a_codex_thread_carries_t3_context_in_codex_sessions_and_is_not_exported_twice(self):
        f = self.f
        cfg = f.root / "personal-qmd"
        cfg.mkdir()
        (cfg / "index.yml").write_text("collections:\n  cursor-sessions:\n    path: /tmp/c\n  antigravity-sessions:\n    path: /tmp/a\n")
        f.qmd_cfg = cfg
        f.cx([cx_meta("cx1"), cx_msg("user", "plan the work", ts="2026-10-20T10:00:00.050Z")])
        self.use([{"id": "C1", "title": "Codex thread", "codex": "cx1", "messages": [(ts_at(0), "plan the work", "user")]}])
        f.run()
        self.assertEqual(f.files("codex-sessions"), ["codex-sessions/2026-10-20/cx1.md"])
        out = (f.out / "codex-sessions/2026-10-20/cx1.md").read_text()
        self.assertIn('t3_title: "Codex thread"\n', out)
        self.assertIn("\n# Codex thread\n", out)
        self.assertIn("## ownerturn 2026-10-20T10:00:00.050Z\n\nplan the work", out)
        self.assertEqual(f.files("claude-sessions"), [])

    def test_t3_codex_splits_long_and_multi_day_threads_while_non_t3_stays_single_file(self):
        f = self.f
        rows = [
            {"timestamp": "2026-12-12T05:08:35.000Z", "type": "session_meta",
             "payload": {"id": "cx-main", "timestamp": "2026-12-12T05:08:35.000Z", "cwd": "/w"}},
        ]
        for turn in range(6):
            if turn == 2:
                u = "sandboxing in general is an antipattern we should avoid unless asked"
                a = "Recorded sandboxing antipattern rule."
            elif turn == 4:
                u = "it is token usage we need to balance against, not running time"
                a = "Will balance against token usage."
            else:
                u = "codex dec 12 routine %d " % turn + ("chatter " * 300)
                a = "codex dec 12 reply %d " % turn + ("details " * 300)
            rows.append(cx_msg("user", u, ts="2026-12-12T18:%02d:00.000Z" % turn))
            rows.append(cx_msg("assistant", a, ts="2026-12-12T18:%02d:20.000Z" % turn))
        rows.append(cx_msg("user", "dec 13 follow-up check", ts="2026-12-13T14:00:00.000Z"))
        rows.append(cx_msg("assistant", "dec 13 ok", ts="2026-12-13T14:00:10.000Z"))
        f.cx(rows, rel="2026/12/11/rollout-2026-12-11T21-08-35-cx-main.jsonl")

        # 1. Without a T3 db (e.g. work computer): single unsplit file with no t3_ fields.
        f.run()
        self.assertEqual(f.files("codex-sessions"), ["codex-sessions/2026-12-12/cx-main.md"])
        plain = (f.out / "codex-sessions/2026-12-12/cx-main.md").read_text()
        self.assertNotIn("t3_", plain)
        self.assertNotIn("ownerturn", plain)

        # 2. With a T3 db and personal index.yml: re-renders automatically into UTC day + ~4 KB chunks, prunes old single file, marks owner/agent.
        cfg = f.root / "personal-qmd"
        cfg.mkdir()
        (cfg / "index.yml").write_text("collections:\n  cursor-sessions:\n    path: /tmp/c\n  antigravity-sessions:\n    path: /tmp/a\n")
        f.qmd_cfg = cfg
        self.use([{"id": "T-MAIN", "title": "Main", "codex": "cx-main", "messages": [
            ("2026-12-12T18:00:00.000Z", "codex dec 12 routine 0 " + ("chatter " * 300), "agent"),
            ("2026-12-12T18:02:00.000Z", "sandboxing in general is an antipattern we should avoid unless asked", "user"),
            ("2026-12-12T18:04:00.000Z", "it is token usage we need to balance against, not running time", "user"),
            ("2026-12-13T14:00:00.000Z", "dec 13 follow-up check", "agent"),
        ]}])
        r2 = f.run()
        files = f.files("codex-sessions")
        self.assertNotIn("codex-sessions/2026-12-12/cx-main.md", files)
        self.assertIn("codex-sessions/2026-12-13/cx-main.md", files)
        dec12 = [p for p in files if p.startswith("codex-sessions/2026-12-12/cx-main-p")]
        self.assertGreaterEqual(len(dec12), 4, files)
        self.assertIn("1 pruned", r2.stdout)
        sand = [p for p in dec12 if "antipattern" in (f.out / p).read_text()]
        self.assertEqual(len(sand), 1, dec12)
        sand_md = (f.out / sand[0]).read_text()
        self.assertIn('t3_title: "Main"\n', sand_md)
        self.assertIn("# Main — sandboxing in general is an antipattern", sand_md)
        self.assertIn("## ownerturn 2026-12-12T18:02:00.000Z\n\nsandboxing in general is an antipattern", sand_md)
        tok = [p for p in dec12 if "token usage" in (f.out / p).read_text()]
        self.assertEqual(len(tok), 1, dec12)
        self.assertIn("## ownerturn 2026-12-12T18:04:00.000Z\n\nit is token usage we need to balance against",
                      (f.out / tok[0]).read_text())
        self.assertIn("## agentturn 2026-12-13T14:00:00.000Z\n\ndec 13 follow-up check",
                      (f.out / "codex-sessions/2026-12-13/cx-main.md").read_text())

        # 3. Incremental run with unchanged T3 db skips every chunk.
        r3 = f.run()
        self.assertIn("codex-sessions: 0 written, %d unchanged" % len(files), r3.stdout)

    def test_work_profile_with_t3_db_keeps_codex_single_file_and_unmarked(self):
        # Even if the work computer runs T3 with a matching Codex thread, work index.yml leaves codex-sessions untouched.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / ".config/qmd").mkdir(parents=True)
            (home / ".config/qmd/index.yml").write_text(
                "collections:\n  sessions:\n    path: %s\n  claude-sessions:\n    path: %s\n  codex-sessions:\n    path: %s\n"
                % (home / ".local/share/qmd-corpus/sessions", home / ".local/share/qmd-corpus/claude-sessions",
                   home / ".local/share/qmd-corpus/codex-sessions"))
            cxp = home / ".codex/sessions/2026/12/12/rollout-2026-12-12T10-00-00-wcx1.jsonl"
            cxp.parent.mkdir(parents=True)
            rows = [{"timestamp": "2026-12-12T10:00:00.000Z", "type": "session_meta",
                     "payload": {"id": "wcx1", "timestamp": "2026-12-12T10:00:00.000Z", "cwd": "/w"}}]
            for i in range(4):
                rows.append(cx_msg("user", "work turn %d " % i + ("note " * 300), ts="2026-12-12T10:%02d:00.000Z" % i))
                rows.append(cx_msg("assistant", "reply %d " % i + ("info " * 300), ts="2026-12-12T10:%02d:10.000Z" % i))
            cxp.write_text(jl(*rows))
            t3db = root / "statev2.sqlite"
            t3_db(t3db, [{"id": "TW1", "title": "Work T3 Codex", "codex": "wcx1",
                          "messages": [("2026-12-12T10:00:00.000Z", "work turn 0 " + ("note " * 300), "user")]}])
            env = dict(os.environ, HOME=str(home), QMD_CONFIG_DIR=str(home / ".config/qmd"), QMD_EXPORT_T3_DB=str(t3db))
            # Even when --cursor-root / --antigravity-root are passed on a work index.yml, codex-sessions stays single-file and unmarked.
            p = subprocess.run([sys.executable, str(SCRIPT), "--cursor-root", str(root / "c"), "--antigravity-root", str(root / "a")],
                               env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            out_dir = home / ".local/share/qmd-corpus/codex-sessions"
            produced = sorted(str(x.relative_to(out_dir)) for x in out_dir.rglob("*.md"))
            self.assertEqual(produced, ["2026-12-12/wcx1.md"])
            body = (out_dir / "2026-12-12/wcx1.md").read_text()
            self.assertNotIn("t3_", body)
            self.assertNotIn("ownerturn", body)

    def test_antigravity_main_early_december_and_cursor_threads_carry_t3_context_and_marks(self):
        f = self.f
        f.ag([
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-07T10:00:00Z",
             "content": "<USER_REQUEST>\n<user_request>\nlet us switch search to keyword only\n</user_request></USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-07T10:00:10Z",
             "content": "Agreed: keyword only."},
        ], sid="main-ag", acp_acct="acct1")
        f.cur([
            {"role": "user", "message": {"content": [{"type": "text", "text":
                "<timestamp>Tuesday, Dec 22, 2026, 2:00 PM (UTC-8)</timestamp>\n<user_query>\n<user_request>\ncheck cursor delivery\n</user_request></user_query>"}]}},
            {"role": "assistant", "message": {"content": [{"type": "text", "text": "Cursor delivery ok."}]}},
        ], rel="proj/agent-transcripts/agent-c1/agent-c1.jsonl")
        self.use([
            {"id": "T-MAIN", "title": "Main", "antigravity": "main-ag",
             "messages": [("2026-12-07T09:59:59.500Z", "let us switch search to keyword only", "user")]},
            {"id": "T-CUR", "title": "Cursor delivery check", "cursor": "agent-c1",
             "messages": [("2026-12-22T22:00:00.000Z", "check cursor delivery", "agent")]},
        ])
        f.run()
        ag_md = (f.out / "antigravity-sessions/2026-12-07/main-ag.md").read_text()
        self.assertIn('t3_title: "Main"\n', ag_md)
        self.assertIn("\n# Main\n", ag_md)
        self.assertIn("## ownerturn 2026-12-07T10:00:00Z\n\nlet us switch search to keyword only", ag_md)
        cur_md = (f.out / "cursor-sessions/2026-12-22/agent-c1.md").read_text()
        self.assertIn('t3_title: "Cursor delivery check"\n', cur_md)
        self.assertIn("\n# Cursor delivery check\n", cur_md)
        self.assertIn("## agentturn 2026-12-22T22:00:00Z\n\ncheck cursor delivery", cur_md)


def load_script():
    """The script as a module, for the matching rules (the black-box tests above cover the files)."""
    loader = importlib.machinery.SourceFileLoader("qmd_export", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("qmd_export", loader))
    loader.exec_module(module)
    return module


class RequestTest(unittest.TestCase):
    def setUp(self):
        self.m = load_script()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.folder = self.home / "requests"
        self.store = self.home / ".t3"
        workflow = self.store / "workflows/decision.ts"
        workflow.parent.mkdir(parents=True)
        workflow.write_text('const MAIN_THREAD_ID = "main";')
        t3_store.add(self.store, "orchestration_v2_projection_runs", thread_id="main", run_id="turn", status="completed")

    def add(self, key, text, role="user", thread="main", **fields):
        payload = dict(createdBy="user", creationSource="mobile", text=text)
        payload.update(fields)
        t3_store.add(self.store, "orchestration_v2_projection_messages",
                     message_id=key, created_at=(datetime.now(timezone.utc) - timedelta(days=3)).isoformat(), payload_json=json.dumps(payload),
                     role=role, thread_id=thread, run_id="turn", streaming=0)

    def rows(self):
        t3_store.message_run_index(self.store)
        db = sqlite3.connect((self.store / "userdata/statev2.sqlite").as_uri() + "?mode=ro", uri=True)
        self.addCleanup(db.close)
        return db

    def export(self, db, dry=False):
        warnings = []
        stats = self.m.export_requests(db, self.folder, dry, warnings.append, self.home)
        self.assertEqual(warnings, [] if dry else ["board unavailable (FileNotFoundError), retaining prior dated states"])
        self.assertEqual(stats["errors"], 0)
        return stats

    def test_personal_request_journey(self):
        plane = runpy.run_path(str(REPO / "tests/plane-page/test_plane_item.py"))
        fixture = plane["PlaneItemTests"]()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.state["identifier"] = "AGENT"
        fixture.state["items"][-1]["description_html"] = "<p>Said: t3:main/one</p>"
        client = self.home / ".local/bin/plane-item"
        client.parent.mkdir(parents=True)
        client.symlink_to(REPO / "dot_local/bin/executable_plane-item")
        t3_store.add(self.store, "projection_projects", project_id="p", title="project")
        t3_store.add(self.store, "orchestration_v2_projection_threads", thread_id="main", project_id="p",
                     title="Main", updated_at="now", payload_json="{}")
        t3_store.add(self.store, "orchestration_v2_projection_provider_threads", thread_id="main",
                     driver="codex", payload_json="{}")
        self.add("one", "Where is the [quote](t3-citation://v1/a/b/c?text=other&comment=orion+handbook)")
        self.add("reply", "Read docs/orion-handbook.md", "assistant")
        self.rows()
        config = self.home / ".config/qmd"
        config.mkdir(parents=True)
        env = dict(os.environ, HOME=str(self.home), QMD_CONFIG_DIR=str(config),
                   QMD_EXPORT_T3_DB=str(self.store / "userdata/statev2.sqlite"),
                   PLANE_API_KEY=plane["KEY"], PLANE_BASE_URL=fixture.env()["PLANE_BASE_URL"],
                   INDEX_PATH=str(self.home / "test.sqlite"), XDG_STATE_HOME=str(self.home / "state"))
        folder = self.home / ".local/share/qmd-corpus/requests"
        renderer = EndToEndSearchJourneyTest()
        for profile in ("axon-work-computer", "personal"):
            index = renderer.render_template(REPO / "dot_config/qmd/index.yml.tmpl", profile, self.home)
            (config / "index.yml").write_text(index)
            subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, check=True)
            if profile == "axon-work-computer":
                self.assertFalse(folder.exists())
                self.assertFalse(fixture.state["requests"])
        body = (folder / "one.md").read_text()
        self.assertIn("# Where is the orion handbook", body)
        self.assertIn("Reply · Read docs/orion-handbook.md", body)
        self.assertIn("Board · AGENT-5 Todo as of " + datetime.now(timezone.utc).date().isoformat(), body)
        self.assertTrue(all(method == "GET" for method, path in fixture.state["requests"]))
        qmd, mise_dir = find_qmd()
        if qmd:
            env["MISE_DATA_DIR"] = mise_dir
            def command(*args):
                return subprocess.run([qmd, *args], env=env, cwd=self.home, capture_output=True, text=True, check=True).stdout
            command("update")
            hits = json.loads(command("search", "orion handbook", "-c", "requests", "--json"))
            self.assertEqual(hits[0]["file"], "qmd://requests/one.md")
            self.assertIn(body.strip(), re.sub(r"(?m)^\d+: ", "", command("get", hits[0]["file"])))
            self.assertEqual(json.loads(command("search", "orion handbook", "--json")), [])
        stale = subprocess.run([sys.executable, str(SCRIPT)], env=dict(env, QMD_EXPORT_T3_DB=str(self.home / "gone")),
                               capture_output=True, text=True, check=True)
        self.assertIn("stale", stale.stderr)
        self.assertEqual((folder / "one.md").read_text(), body)
        subprocess.run([sys.executable, str(SCRIPT), "--days", "1"], env=env, capture_output=True, check=True)
        self.assertFalse((folder / "one.md").exists())

    def test_matched_answer_board_and_pruning(self):
        self.add("one", "Where is the guide?")
        self.add("answer", "In the handbook", "assistant")
        self.add("elsewhere", "Another question", thread="other")
        db = self.rows()
        self.assertEqual(self.export(db, True)["written"], 1)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.export(db)["written"], 1)
        self.assertEqual(self.export(db)["unchanged"], 1)
        stats = dict(written=0, unchanged=0, pruned=0)
        client = runpy.run_path(str(REPO / "dot_local/bin/executable_plane-item"))
        items = [{"sequence_id": 7, "state": "open", "description_html": "<p>Said: t3:main/one</p>"},
                 {"sequence_id": 8, "state": "open", "description_html": "<p>Said: t3:other/one</p>"}]
        links = self.m.linked_states(client, "main", items, {"open": "Open"}, "2026-01-01")
        self.assertEqual(links, {"one": ["AGENT-7 Open as of 2026-01-01 UTC"]})
        self.m.write_requests(db.execute(self.m.REQUESTS, ("main",)), links, self.folder, False, stats)
        path = self.folder / "one.md"
        body = path.read_text()
        self.assertIn("# Where is the guide?", body)
        self.assertIn("Reply · In the handbook", body)
        self.assertIn("Board · AGENT-7 Open as of 2026-01-01 UTC", body)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.export(db)["unchanged"], 1)
        self.assertEqual(path.read_text(), body)
        self.m.write_requests([], {}, self.folder, False, stats)
        self.assertEqual(stats["pruned"], 1)
        self.assertFalse(path.exists())

    def test_comments_belong_to_the_owner_but_quoted_words_do_not(self):
        ref = "[quoted](t3-citation://v1/test/main/id?text=their+words&comment=keep%20this+idea)"
        self.add("one", ref)
        self.add("two", "Also " + ref + " please")
        self.add("three", "[quoted](t3-citation://v1/test/main/id?text=their+words)")
        self.assertEqual(self.export(self.rows())["written"], 2)
        self.assertEqual((self.folder / "one.md").read_text().splitlines()[0], "# keep this idea")
        self.assertEqual((self.folder / "two.md").read_text().splitlines()[0], "# Also keep this idea please")

    def test_topics_are_not_credential_values(self):
        self.add("one", "The token is expired. Password: which one do I use? My password is private")
        self.add("reply", "**Token:** you keep it. Check bot bearer tokens.", "assistant")
        self.export(self.rows())
        body = (self.folder / "one.md").read_text()
        self.assertIn("The token is expired. Password: which one do I use? My password is private", body)
        self.assertIn("**Token:** you keep it. Check bot bearer tokens.", body)

    def test_unavailable_main_keeps_previous_files_without_blocking_other_collections(self):
        self.add("one", "Where is the guide?")
        self.export(self.rows())
        warnings = []
        stats = self.m.export_requests(None, self.folder, False, warnings.append, self.home)
        self.assertEqual(stats["errors"], 0)
        self.assertIn("stale", warnings[0])
        self.assertTrue((self.folder / "one.md").exists())

    def test_ordinary_identifiers_paths_dates_and_token_discussion(self):
        self.add("one", "Review 202612 token usage and designing the sign-in page")
        self.add("answer", "Read docs/request-search.md and @team notes", "assistant")
        self.export(self.rows())
        body = (self.folder / "one.md").read_text()
        self.assertIn("Review 202612 token usage", body)
        self.assertIn("Read docs/request-search.md and @team notes", body)

    def test_ambiguous_reply_and_no_board(self):
        self.add("one", "First")
        self.add("two", "Second")
        self.add("reply", "Unclear", "assistant")
        self.assertEqual(self.export(self.rows())["written"], 2)
        for path in self.folder.glob("*.md"):
            self.assertIn("Reply · Unavailable", path.read_text())
        self.assertIn("Board · Unavailable", (self.folder / "two.md").read_text())

    def test_excludes_non_owner_and_unsafe_paths(self):
        self.add("agent", "Forwarded", createdBy="agent")
        self.add("automated", "Reminder", notification={})
        self.add("tool", "Tool", creationSource="mcp")
        self.add("../outside", "Try escaping")
        self.assertEqual(self.export(self.rows())["written"], 0)
        self.assertFalse((self.folder.parent / "outside.md").exists())


class MarkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_script()

    def marks(self, turns, messages):
        return self.m.mark_authors([(ts_at(s), t) for s, t in turns], [(ts_at(s), t, who) for s, t, who in messages])

    def test_same_text_after_whitespace_normalisation_in_order(self):
        self.assertEqual(self.marks([(0.05, "Plan   the work"), (60.1, "no, not that the other one")],
                                    [(0, "Plan the work", "agent"), (60, "no,   not that\nthe other one", "owner")]), ["agent", "owner"])

    def test_each_t3_message_is_used_once_and_repeats_pair_by_time(self):
        self.assertEqual(self.marks([(30.1, "yes"), (10.1, "yes")], [(10, "yes", "owner"), (30, "yes", "agent")]), ["agent", "owner"])
        self.assertEqual(self.marks([(10, "yes"), (11, "yes"), (12, "yes")], [(10, "yes", "owner"), (11, "yes", "owner")]),
                         ["owner", "owner", None])

    def test_wrapper_text_around_the_t3_text(self):
        self.assertEqual(self.marks([(5.2, "<system-reminder>\nThe date changed.\n</system-reminder>\ndo the thing please")],
                                    [(5, "do the thing please", "owner")]), ["owner"])

    def test_wrapped_text_far_away_in_time_does_not_match(self):
        self.assertEqual(self.marks([(50, "<system-reminder>x</system-reminder> ok")], [(5, "ok", "owner")]), [None])

    def test_time_fallback_when_the_text_differs(self):
        self.assertEqual(self.marks([(7.4, "Ultrathink: fix it")], [(7, "fix it", "owner")]), ["owner"])
        self.assertEqual(self.marks([(7.4, "Ultrathink: fix that")], [(7, "fix it", "owner")]), ["owner"])

    def test_nothing_fits_stays_unmarked(self):
        self.assertEqual(self.marks([(40, "[Request interrupted by user]"), (41, "something else")], [(0, "Plan the work", "agent")]),
                         [None, None])

    def test_time_fallback_does_not_steal_a_message_another_turn_matches_by_text(self):
        self.assertEqual(self.marks([(10.1, "first"), (10.3, "mystery")], [(10, "first", "owner")]), ["owner", None])

    def test_stamps(self):
        self.assertEqual(self.m.ms_of("2026-10-20T10:00:00.050Z") - self.m.ms_of("2026-10-20T10:00:00.000Z"), 50)
        self.assertEqual(self.m.ms_of("2026-10-20T11:00:00.000+01:00"), self.m.ms_of("2026-10-20T10:00:00.000Z"))
        self.assertIsNone(self.m.ms_of("yesterday"))


class ParseHelpersTest(unittest.TestCase):
    """Direct pure tests for Cursor and Antigravity parsing helpers."""

    @classmethod
    def setUpClass(cls):
        cls.m = load_script()

    def test_unwrap_user_plain_and_wrapped(self):
        self.assertEqual(self.m.unwrap_user("  plain prompt  "), "plain prompt")
        self.assertEqual(self.m.unwrap_user("<USER_REQUEST>\nhello\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"), "hello")
        self.assertEqual(self.m.unwrap_user(
            "<USER_REQUEST>\n<t3_code_instructions>long</t3_code_instructions>\n<user_request>\nreal ask\n</user_request><runtime_info>r</runtime_info></USER_REQUEST>"),
            "real ask")
        self.assertEqual(self.m.unwrap_user(
            "<timestamp>Tuesday, Dec 22, 2026, 2:30 PM (UTC-8)</timestamp>\n<user_query>\n<user_request>\ncursor ask\n</user_request></user_query>"),
            "cursor ask")
        self.assertEqual(self.m.unwrap_user("<USER_REQUEST>\n<t3_code_instructions>\ncut off before closing"), "")
        self.assertEqual(self.m.unwrap_user("<user_query><t3_code_orchestration_instructions>only setup</user_query>"), "")

    def test_extract_cwd(self):
        self.assertEqual(self.m.extract_cwd("<workspace_folders>\n- Your working directory: /w/proj\n</workspace_folders>"), "/w/proj")
        self.assertIsNone(self.m.extract_cwd("- Your working directory: /not/wrapped"))

    def test_cursor_timestamp(self):
        self.assertEqual(self.m.cursor_timestamp("<timestamp>Tuesday, Dec 22, 2026, 2:30 PM (UTC-8)</timestamp>"), "2026-12-22T22:30:00Z")
        self.assertEqual(self.m.cursor_timestamp("<timestamp>Dec 7, 2026, 9:05 AM (UTC+5:30)</timestamp>"), "2026-12-07T03:35:00Z")
        self.assertIsNone(self.m.cursor_timestamp("no timestamp here"))
        self.assertIsNone(self.m.cursor_timestamp("<timestamp>not a date</timestamp>"))

    def test_chunk_entries_preserves_every_marked_turn_across_size_and_midnight_boundaries(self):
        entries = [
            ("2026-12-12", "2026-12-12T23:50:00Z", "user", "turn-one " + ("x " * 120),
             self.m.message("ownerturn", "2026-12-12T23:50:00Z", "turn-one " + ("x " * 120))),
            ("2026-12-12", "2026-12-12T23:50:10Z", "assistant", "",
             self.m.message("assistant", "2026-12-12T23:50:10Z", "reply-one " + ("y " * 120))),
            ("2026-12-12", "2026-12-12T23:55:00Z", "user", "turn-two",
             self.m.message("agentturn", "2026-12-12T23:55:00Z", "turn-two")),
            ("2026-12-12", "2026-12-12T23:55:10Z", "assistant", "",
             self.m.message("assistant", "2026-12-12T23:55:10Z", "reply-two")),
            ("2026-12-13", "2026-12-13T00:05:00Z", "user", "turn-three",
             self.m.message("ownerturn", "2026-12-13T00:05:00Z", "turn-three")),
            ("2026-12-13", "2026-12-13T00:05:10Z", "assistant", "",
             self.m.message("assistant", "2026-12-13T00:05:10Z", "reply-three")),
        ]
        parts = [p for _, _, _, _, p in entries]
        chunks = self.m.chunk_entries("s1", "/w", "2026-12-12T23:50:00Z", "turn-one", entries, parts, "Main", (), chunk_chars=300)
        self.assertEqual([(d, suf) for d, suf, _ in chunks], [("2026-12-12", "-p01"), ("2026-12-12", "-p02"), ("2026-12-13", "")])
        joined = "\n".join(body for _, _, body in chunks)
        for marker in ("## ownerturn 2026-12-12T23:50:00Z\n\nturn-one", "## assistant 2026-12-12T23:50:10Z\n\nreply-one",
                       "## agentturn 2026-12-12T23:55:00Z\n\nturn-two", "## assistant 2026-12-12T23:55:10Z\n\nreply-two",
                       "## ownerturn 2026-12-13T00:05:00Z\n\nturn-three", "## assistant 2026-12-13T00:05:10Z\n\nreply-three"):
            self.assertEqual(joined.count(marker), 1, marker)


def find_qmd():
    """Locate the real qmd executable, preferring the mise shim over ~/.local/bin/qmd so a scratch HOME does not hide mise."""
    mise = os.environ.get("MISE_DATA_DIR") or os.path.expanduser("~/.local/share/mise")
    for cand in (os.environ.get("QMD_BIN"), os.path.join(mise, "shims", "qmd"), shutil.which("qmd")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand, mise
    return None, mise


class EndToEndSearchJourneyTest(unittest.TestCase):
    """End-to-end proof of both promised sentences and work-profile safety against rendered index.yml and SKILL.md."""

    def render_template(self, tmpl_path, profile, home):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("data:\n  profile: %s\n" % profile)
            text = tmpl_path.read_text()
            r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(cfg),
                                "--config-format", "yaml", "--destination", str(home), "execute-template"],
                               input=text, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout

    def setup_personal_home(self, root):
        home = root / "home"
        home.mkdir()
        idx_yml = self.render_template(REPO / "dot_config/qmd/index.yml.tmpl", "personal", home)
        skill_md = self.render_template(REPO / "dot_local/share/agent-harness/canonical/skills/searching-with-qmd/SKILL.md.tmpl", "personal", home)
        (home / ".config/qmd").mkdir(parents=True)
        (home / ".config/qmd/index.yml").write_text(idx_yml)
        m = re.search(r"`((?:-c [a-z-]+\s*)+)`", skill_md)
        self.assertIsNotNone(m, skill_md)
        skill_c_flags = m.group(1).split()
        self.assertEqual(skill_c_flags, ["-c", "sessions", "-c", "claude-sessions", "-c", "codex-sessions", "-c", "cursor-sessions", "-c", "antigravity-sessions"])
        om = re.search(r'"ownerturn <words>" ((?:-c [a-z-]+\s*)+)`', skill_md)
        self.assertIsNotNone(om, skill_md)
        owner_c_flags = om.group(1).split()
        self.assertEqual(owner_c_flags, ["-c", "claude-sessions", "-c", "codex-sessions", "-c", "cursor-sessions", "-c", "antigravity-sessions"])

        # Busy multi-day Main thread: Dec 7 has early-December decisions alongside 8 noisy turns (>30 KB without chunking),
        # plus 10 more days, plus 15 competing Claude chats discussing the same topic ("decision inbox"): 10 carry ownerturn
        # (long enough ~6 KB that an unsplit 35 KB Main Dec 7 file would rank outside the top 5, while Main's focused ~4 KB
        # chunk beats all 10 ownerturn competitors) and 5 carry agentturn (proving ownerturn excludes automated threads).
        main_rows = []
        step = 0
        for turn in range(8):
            if turn == 3:
                prompt = "decision inbox and chromium policy: enforce managed chromium policy and decision inbox"
                reply = "Agreed: decision inbox and chromium policy recorded in early December."
            else:
                prompt = "dec 7 routine update %d " % turn + ("chatter " * 300)
                reply = "noted dec 7 update %d " % turn + ("details " * 300)
            main_rows.append({"step_index": step, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                              "created_at": "2026-12-07T10:%02d:00Z" % turn,
                              "content": "<USER_REQUEST>\n<user_request>\n" + prompt + "\n</user_request></USER_REQUEST>"})
            main_rows.append({"step_index": step + 1, "type": "PLANNER_RESPONSE", "source": "MODEL",
                              "created_at": "2026-12-07T10:%02d:30Z" % turn, "content": reply})
            step += 2
        for day in range(8, 18):
            dstr = "2026-12-%02d" % day
            main_rows.append({"step_index": step, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                              "created_at": dstr + "T10:00:00Z",
                              "content": "<USER_REQUEST>\n<user_request>\nroutine day %d check\n</user_request></USER_REQUEST>" % day})
            main_rows.append({"step_index": step + 1, "type": "PLANNER_RESPONSE", "source": "MODEL",
                              "created_at": dstr + "T10:00:05Z", "content": "ok day %d" % day})
            step += 2
        ag_path = home / ".t3/userdata/providers/antigravity/acct/antigravity-acp/brain/main-dec/.system_generated/logs/transcript_full.jsonl"
        ag_path.parent.mkdir(parents=True)
        ag_path.write_text(jl(*main_rows))

        # Busy Dec 12-13 Main Codex stretch (>30 KB without chunking), competing against 10 ownerturn Claude chats on both
        # 12 December decision queries ("sandboxing antipattern" and "token usage balance").
        cx_rows = [{"timestamp": "2026-12-12T05:08:35.000Z", "type": "session_meta",
                    "payload": {"id": "main-cx", "timestamp": "2026-12-12T05:08:35.000Z", "cwd": "/w"}}]
        for turn in range(8):
            if turn == 3:
                u = "sandboxing in general is an antipattern we should avoid: sandboxing antipattern rule"
                a = "Agreed: sandboxing antipattern rule recorded on Dec 12."
            elif turn == 5:
                u = "it is token usage we need to balance against, not running time: token usage balance"
                a = "Agreed: balance against token usage recorded on Dec 12."
            else:
                u = "dec 12 codex chatter %d " % turn + ("status " * 300)
                a = "dec 12 codex reply %d " % turn + ("notes " * 300)
            cx_rows.append(cx_msg("user", u, ts="2026-12-12T18:%02d:00.000Z" % turn))
            cx_rows.append(cx_msg("assistant", a, ts="2026-12-12T18:%02d:30.000Z" % turn))
        cx_rows.append(cx_msg("user", "dec 13 codex check", ts="2026-12-13T14:00:00.000Z"))
        cx_rows.append(cx_msg("assistant", "ok", ts="2026-12-13T14:00:05.000Z"))
        cx_path = home / ".codex/sessions/2026/12/11/rollout-2026-12-11T21-08-35-main-cx.jsonl"
        cx_path.parent.mkdir(parents=True)
        cx_path.write_text(jl(*cx_rows))

        t3_threads = [{"id": "T-MAIN", "title": "Main", "antigravity": "main-dec", "codex": "main-cx",
                       "messages": [
                           ("2026-12-07T10:03:00.000Z",
                            "decision inbox and chromium policy: enforce managed chromium policy and decision inbox", "user"),
                           ("2026-12-12T18:03:00.000Z",
                            "sandboxing in general is an antipattern we should avoid: sandboxing antipattern rule", "user"),
                           ("2026-12-12T18:05:00.000Z",
                            "it is token usage we need to balance against, not running time: token usage balance", "user"),
                       ]}]
        for i in range(15):
            cp = home / (".claude/projects/-w/comp-%d.jsonl" % i)
            cp.parent.mkdir(parents=True, exist_ok=True)
            msg = "decision inbox worker %d: decision inbox update, sandboxing antipattern, and token usage balance" % i
            if i < 10:
                # Realistic active ownerturn Claude session (~6 KB): matches "ownerturn decision inbox", beating an unsplit
                # 35 KB Main day file in BM25 while losing to Main's focused ~4 KB chunk.
                filler = "other session notes %d " % i + ("context " * 250)
                cp.write_text(jl(
                    cc_user(msg, sid="comp-%d" % i, ts="2026-12-10T10:00:00.000Z"),
                    cc_asst([{"type": "text", "text": "decision inbox task %d done. " % i + filler}], sid="comp-%d" % i),
                    cc_user("follow up %d " % i + filler, sid="comp-%d" % i, ts="2026-12-10T10:05:00.000Z"),
                    cc_asst([{"type": "text", "text": "follow up reply %d " % i + filler}], sid="comp-%d" % i),
                ))
                t3_threads.append({"id": "T-COMP-%d" % i, "title": "Decision inbox %d" % i, "claude": "comp-%d" % i,
                                   "messages": [("2026-12-10T10:00:00.000Z", msg, "user")]})
            else:
                cp.write_text(jl(
                    cc_user(msg, sid="comp-%d" % i, ts="2026-12-10T10:00:00.000Z"),
                    cc_asst([{"type": "text", "text": "decision inbox task %d done on main branch" % i}], sid="comp-%d" % i),
                ))
                t3_threads.append({"id": "T-COMP-%d" % i, "title": "Decision inbox %d" % i, "claude": "comp-%d" % i,
                                   "messages": [("2026-12-10T10:00:00.000Z", msg, "agent")]})

        cur_path = home / ".cursor/projects/p/agent-transcripts/agent-cur99/agent-cur99.jsonl"
        cur_path.parent.mkdir(parents=True)
        cur_path.write_text(jl(
            {"role": "user", "message": {"content": [{"type": "text", "text":
                "<timestamp>Tuesday, Dec 22, 2026, 2:00 PM (UTC-8)</timestamp>\n<user_query>\n<user_request>\nverify zebra cursor transcript\n</user_request></user_query>"}]}},
            {"role": "assistant", "message": {"content": [{"type": "text", "text": "zebra cursor transcript verified"}]}},
        ))
        pi_path = home / ".pi/agent/sessions/--p--/p1.jsonl"
        pi_path.parent.mkdir(parents=True)
        pi_path.write_text(session("pi1", msgs=(("user", "pi zebra note"), ("assistant", "ok"))))
        t3db = root / "statev2.sqlite"
        t3_db(t3db, t3_threads)

        env = dict(os.environ, HOME=str(home), QMD_CONFIG_DIR=str(home / ".config/qmd"), QMD_EXPORT_T3_DB=str(t3db))
        p = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return home, idx_yml, skill_c_flags, owner_c_flags, env

    def test_both_promised_searches_and_chunk_ranking_in_fts5(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, idx_yml, _flags, _oflags, _env = self.setup_personal_home(root)
            blocks = dict((n, (p, pat.strip('"'))) for n, p, pat in re.findall(
                r"^  ([a-z0-9-]+):\n    path: (.*)\n    pattern: (.*)$", idx_yml.split("\nmodels:")[0], re.M))
            db = sqlite3.connect(":memory:")
            db.execute("CREATE VIRTUAL TABLE docs USING fts5(filepath, title, body, tokenize='porter unicode61')")
            for col in ("sessions", "claude-sessions", "codex-sessions", "cursor-sessions", "antigravity-sessions"):
                cdir_s, pat = blocks[col]
                cdir = Path(cdir_s)
                for md in sorted(cdir.glob(pat)):
                    text = md.read_text()
                    m = re.search(r"(?m)^# (.+)$", text)
                    title = m.group(1) if m else ""
                    db.execute("INSERT INTO docs VALUES (?, ?, ?)", ("%s/%s" % (col, md.relative_to(cdir)), title, text))
            # Example 1: adding ownerturn narrows past 5 agentturn threads AND Main's ~4 KB chunk beats 10 competing
            # ownerturn Claude chats to rank #1 (all 10 competing ownerturn chats match the query too).
            hits1 = [r[0] for r in db.execute(
                "SELECT filepath FROM docs WHERE docs MATCH 'ownerturn decision inbox' ORDER BY bm25(docs, 1.5, 4.0, 1.0) LIMIT 5").fetchall()]
            self.assertEqual(len(hits1), 5, hits1)
            self.assertTrue(hits1[0].startswith("antigravity-sessions/2026-12-07/main-dec"), hits1)
            self.assertTrue(all(h.startswith("claude-sessions/2026-12-10/comp-") for h in hits1[1:]), hits1)
            # Example 2: search across all past chats finds the Cursor conversation
            hits2 = [r[0] for r in db.execute(
                "SELECT filepath FROM docs WHERE docs MATCH 'zebra' ORDER BY bm25(docs, 1.5, 4.0, 1.0) LIMIT 5").fetchall()]
            self.assertIn("cursor-sessions/2026-12-22/agent-cur99.md", hits2)
            # Example 3 (AGENT-644): ownerturn searches find both of Main's Dec 12 Codex decision chunks in the top 5
            # alongside competing ownerturn Claude sessions.
            for query in ("ownerturn sandboxing antipattern", "ownerturn token usage balance"):
                hits_cx = [r[0] for r in db.execute(
                    "SELECT filepath FROM docs WHERE docs MATCH ? ORDER BY bm25(docs, 1.5, 4.0, 1.0) LIMIT 5", (query,)).fetchall()]
                self.assertEqual(len(hits_cx), 5, (query, hits_cx))
                self.assertTrue(any(h.startswith("codex-sessions/2026-12-12/main-cx-p") for h in hits_cx), (query, hits_cx))
                self.assertTrue(any(h.startswith("claude-sessions/2026-12-10/comp-") for h in hits_cx), (query, hits_cx))
            db.close()
            # Work profile contract check (runs in CI even without qmd binary): every -c collection named in rendered work SKILL.md exists in work index.yml
            whome = root / "work-home-check"
            whome.mkdir()
            widx = self.render_template(REPO / "dot_config/qmd/index.yml.tmpl", "axon-work-computer", whome)
            wskill = self.render_template(REPO / "dot_local/share/agent-harness/canonical/skills/searching-with-qmd/SKILL.md.tmpl", "axon-work-computer", whome)
            wcols = set(re.findall(r"^  ([a-z0-9-]+):$", widx.split("\nmodels:")[0], re.M))
            w_mentioned = set(re.findall(r"-c ([a-z-]+)", wskill))
            self.assertTrue(w_mentioned)
            self.assertLessEqual(w_mentioned, wcols, (w_mentioned, wcols))

    def test_real_qmd_cli_runs_skill_commands_on_personal_and_work_profiles(self):
        qmd, mise_dir = find_qmd()
        if not qmd:
            self.skipTest("qmd binary is not installed in this environment")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _home, _idx, skill_c_flags, owner_c_flags, env = self.setup_personal_home(root)
            qenv = dict(env, MISE_DATA_DIR=mise_dir, INDEX_PATH=str(root / "personal.sqlite"), XDG_STATE_HOME=str(root / "state"))
            subprocess.run([qmd, "update"], env=qenv, capture_output=True, text=True, check=True)
            s1 = subprocess.run([qmd, "search", "ownerturn decision inbox", *owner_c_flags, "-n", "5", "--format", "json"],
                                env=qenv, capture_output=True, text=True, check=True)
            files1 = [x.get("file") for x in json.loads(s1.stdout)]
            self.assertEqual(len(files1), 5, files1)
            self.assertTrue((files1[0] or "").startswith("qmd://antigravity-sessions/2026-12-07/main-dec"), files1)
            self.assertTrue(all((f or "").startswith("qmd://claude-sessions/2026-12-10/comp-") for f in files1[1:]), files1)
            for scope in (["-c", "requests"], []):
                miss = subprocess.run([qmd, "search", "zebra", *scope, "--json"], env=qenv,
                                      capture_output=True, text=True, check=True)
                self.assertEqual(json.loads(miss.stdout), [])
            s2 = subprocess.run([qmd, "search", "zebra", *skill_c_flags, "-n", "5", "--format", "json"],
                                env=qenv, capture_output=True, text=True, check=True)
            files2 = [x.get("file") for x in json.loads(s2.stdout)]
            self.assertIn("qmd://cursor-sessions/2026-12-22/agent-cur99.md", files2)
            for query in ("ownerturn sandboxing antipattern", "ownerturn token usage balance"):
                sc = subprocess.run([qmd, "search", query, *owner_c_flags, "-n", "5", "--format", "json"],
                                    env=qenv, capture_output=True, text=True, check=True)
                files_cx = [x.get("file") for x in json.loads(sc.stdout)]
                self.assertEqual(len(files_cx), 5, (query, files_cx))
                self.assertTrue(any((f or "").startswith("qmd://codex-sessions/2026-12-12/main-cx-p") for f in files_cx), (query, files_cx))
                self.assertTrue(any((f or "").startswith("qmd://claude-sessions/2026-12-10/comp-") for f in files_cx), (query, files_cx))

            # Work profile: rendered work skill's commands succeed against rendered work index.yml
            whome = root / "work-home"
            whome.mkdir()
            widx = self.render_template(REPO / "dot_config/qmd/index.yml.tmpl", "axon-work-computer", whome)
            wskill = self.render_template(REPO / "dot_local/share/agent-harness/canonical/skills/searching-with-qmd/SKILL.md.tmpl", "axon-work-computer", whome)
            wm = re.search(r"`((?:-c [a-z-]+\s*)+)`", wskill)
            self.assertIsNotNone(wm, wskill)
            wflags = wm.group(1).split()
            (whome / ".config/qmd").mkdir(parents=True)
            (whome / ".config/qmd/index.yml").write_text(widx)
            wpi = whome / ".pi/agent/sessions/--w--/w1.jsonl"
            wpi.parent.mkdir(parents=True)
            wpi.write_text(session("wpi1", msgs=(("user", "work zebra note"), ("assistant", "ok"))))
            wenv = dict(os.environ, HOME=str(whome), MISE_DATA_DIR=mise_dir, QMD_CONFIG_DIR=str(whome / ".config/qmd"),
                        QMD_EXPORT_T3_DB=str(root / "no-t3.sqlite"), INDEX_PATH=str(root / "work.sqlite"),
                        XDG_STATE_HOME=str(root / "wstate"))
            subprocess.run([sys.executable, str(SCRIPT)], env=wenv, capture_output=True, text=True, check=True)
            subprocess.run([qmd, "update"], env=wenv, capture_output=True, text=True, check=True)
            ws = subprocess.run([qmd, "search", "work zebra", *wflags, "-n", "5", "--format", "json"],
                                env=wenv, capture_output=True, text=True, check=True)
            wfiles = [x.get("file") for x in json.loads(ws.stdout)]
            self.assertIn("qmd://sessions/2026-10-20/wpi1.md", wfiles)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "dot_local/share/agent-harness/agent_check"
BIN = ROOT / "dot_local/bin/executable_agent-check"
SEED_ROUTING = ROOT / "dot_config/private_agent-harness/create_system1-routing.json"
sys.path.insert(0, str(PKG.parent))
sys.path.insert(0, str(ROOT / "dot_local/share/mistakes-report"))

from agent_check.adapters.codex_judge import CodexPromiseJudgeAdapter  # noqa: E402
from agent_check.adapters.storage import FileStateAdapter  # noqa: E402
from agent_check.adapters.turn_evidence import LiveTurnEvidenceAdapter  # noqa: E402
from agent_check.domain.empty_promise import (  # noqa: E402
    EMPTY_PROMISE_RULE,
    JudgeVerdict,
    LookupResult,
    NamedReference,
    OpenReference,
    PendingPromise,
    TurnCreation,
    TurnToolEvent,
    extract_named_references,
    extract_turn_creations,
    parse_judge_json,
)
from agent_check.domain.models import CheckMode  # noqa: E402
from agent_check.usecases.empty_promise import run_empty_promise_check  # noqa: E402
import process_week  # noqa: E402


class _MemoryState:
    def __init__(self, mode: CheckMode = CheckMode.ONCE) -> None:
        self.mode = mode
        self.pending: Dict[str, PendingPromise] = {}
        self.seen: set[str] = set()

    def get_mode(self, rule: str, default: CheckMode) -> CheckMode:
        return self.mode

    def set_mode(self, rule: str, mode: CheckMode) -> None:
        self.mode = mode

    def clear_mode(self, rule: str) -> None:
        self.mode = CheckMode.ONCE

    def all_modes(self) -> Dict[str, CheckMode]:
        return {EMPTY_PROMISE_RULE.name: self.mode}

    def has_seen_refusal(self, key: str) -> bool:
        return key in self.seen

    def mark_refusal_seen(self, key: str) -> None:
        self.seen.add(key)

    def get_pending_promise(self, session: str) -> Optional[PendingPromise]:
        return self.pending.get(session)

    def set_pending_promise(self, pending: PendingPromise) -> None:
        self.pending[pending.session] = pending

    def clear_pending_promise(self, session: str) -> None:
        self.pending.pop(session, None)


class _MemoryLog:
    def __init__(self) -> None:
        self.actions: List[dict] = []
        self.refusals: List[dict] = []

    def record_action(self, **kwargs) -> None:
        self.actions.append(kwargs)

    def record_refusal(self, **kwargs) -> None:
        self.refusals.append(kwargs)


class _FakeJudge:
    def __init__(self, *, promise: bool = False, match: bool = False, error: Optional[Exception] = None) -> None:
        self.model = "gpt-6-luna"
        self.promise = promise
        self.match = match
        self.error = error
        self.promise_calls = 0
        self.match_calls: List[Sequence[str]] = []

    def is_standing_promise(self, reply_text: str) -> JudgeVerdict:
        self.promise_calls += 1
        if self.error is not None:
            raise self.error
        return JudgeVerdict(answer=self.promise, model=self.model)

    def backing_matches(self, reply_text: str, backings: Sequence[str]) -> JudgeVerdict:
        self.match_calls.append(list(backings))
        if self.error is not None:
            raise self.error
        return JudgeVerdict(answer=self.match, model=self.model)


class _FakeEvidence:
    def __init__(
        self,
        *,
        creations: Sequence[TurnCreation] = (),
        open_refs: Sequence[OpenReference] = (),
        waiting_cards: Sequence[OpenReference] = (),
        had_error: bool = False,
        error_detail: str = "",
    ) -> None:
        self.creations = list(creations)
        self.open_refs = tuple(open_refs)
        self.waiting_cards = tuple(waiting_cards)
        self.had_error = had_error
        self.error_detail = error_detail
        self.looked_up: List[Sequence[NamedReference]] = []

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
        return list(self.creations)

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        self.looked_up.append(list(refs))
        return LookupResult(open_refs=self.open_refs, had_error=self.had_error, error_detail=self.error_detail)

    def list_waiting_cards(self) -> Sequence[OpenReference]:
        return self.waiting_cards


class PureEmptyPromiseTests(unittest.TestCase):
    def _run_uc(
        self,
        text: str,
        *,
        judge: _FakeJudge,
        evidence: _FakeEvidence,
        state: _MemoryState,
        log: _MemoryLog,
        stop_hook_active: bool = False,
    ):
        return run_empty_promise_check(
            message_text=text,
            session="sess-1",
            transcript_path="/fake/transcript.jsonl",
            stop_hook_active=stop_hook_active,
            judge=judge,
            evidence=evidence,
            state=state,
            log=log,
            now_utc=lambda: "2026-12-26T08:00:00+00:00",
            now_ms=lambda: 1000,
            now_epoch=lambda: 1000.0,
            new_id=lambda: "act1",
            invocation_id="inv-1",
        )

    def test_extract_turn_creations_filters_notes_failures_and_preserves_late_commands_and_worktrees(self):
        long_prefix = "x=" + ("a" * 300) + "; "
        events = [
            TurnToolEvent("command", "Bash", command="cat >> ~/.claude/projects/main/memory/MEMORY.md <<'E'\n- rule\nE"),
            TurnToolEvent("command", "Bash", command="python3 -c \"open('STATE.md','w').write('x')\""),
            TurnToolEvent("command", "Bash", command="decision-answer send --run abc123 --wait decision"),
            TurnToolEvent("command", "Bash", command="plane-item add PROJ --title 'Failed attempt'", failed=True),
            TurnToolEvent("tool", "mcp__t3-code__t3_thread_send", args_text='{"threadId":"coord","message":"remember this"}'),
            TurnToolEvent("tool", "mcp__hindsight__retain", args_text='{"content":"saved as rule"}'),
            TurnToolEvent("tool", "Write", path="/home/u/.claude/projects/main/memory/rule.md"),
            TurnToolEvent("command", "Bash", command=long_prefix + "plane-item add PROJ --title 'Batch routine wakes'"),
            TurnToolEvent("command", "Bash", command=long_prefix + "decision-open <<'EOF'\n{\"decision\":\"Quiet wakes\"}\nEOF"),
            TurnToolEvent("tool", "mcp__t3-code__t3_thread_launch", args_text='{"title":"Lead for batching"}'),
            TurnToolEvent("tool", "Edit", path="/tmp/wt-fix/agent_check/adapters/cli.py", detail="enforce empty promise check"),
        ]
        found = extract_turn_creations(events)
        self.assertEqual([c.kind for c in found], ["command", "command", "lead-launch", "code-edit"])
        self.assertIn("Batch routine wakes", found[0].description)
        self.assertIn("Quiet wakes", found[1].description)
        self.assertIn("/tmp/wt-fix/agent_check/adapters/cli.py", found[3].description)
        self.assertIn("enforce empty promise check", found[3].description)

    def test_extract_named_references_includes_qualified_prs_and_excludes_non_board_tokens(self):
        text = (
            "Uses UTF-8 and SHA-256 over TLS-1. Tracked on PROJ-101, owner/repo#2878, "
            "https://github.com/owner/repo/pull/2365, #2802, and card 11111111222222223333333344444444."
        )
        refs = extract_named_references(text)
        self.assertEqual(
            refs,
            (
                NamedReference("pr", "owner/repo#2365"),
                NamedReference("pr", "owner/repo#2878"),
                NamedReference("card", "11111111222222223333333344444444"),
                NamedReference("plane", "PROJ-101"),
                NamedReference("pr", "#2802"),
            ),
        )

    def test_parse_judge_json(self):
        self.assertTrue(parse_judge_json('{"answer": true}'))
        self.assertFalse(parse_judge_json('```json\n{"answer": false}\n```'))
        for bad in ("yes", '{"answer": "true"}', '{"ok": true}', ""):
            with self.assertRaises(ValueError):
                parse_judge_json(bad)

    def test_unbacked_empty_promise_refuses_with_inverted_pyramid_guidance(self):
        state, log = _MemoryState(), _MemoryLog()
        judge = _FakeJudge(promise=True)
        ev = _FakeEvidence()
        out = self._run_uc("It will now collect messages and reply less often, and so will I.", judge=judge, evidence=ev, state=state, log=log)
        self.assertEqual(out.exit_code, 2)
        self.assertEqual(out.outcome, "refused")
        self.assertIn("inverted pyramid", out.message)
        self.assertIn("design-principles.md", out.message)
        self.assertIn("Never say it is only an intention", out.message)
        self.assertEqual(len(judge.match_calls), 0)
        self.assertIsNotNone(state.get_pending_promise("sess-1"))
        self.assertEqual(log.actions[-1]["invocation_id"], "inv-1")
        self.assertEqual(len(log.refusals), 1)

    def test_matching_open_reference_or_waiting_card_passes_without_duplicate(self):
        for ev in (
            _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-101", "Catch empty promises when a reply ends")]),
            _FakeEvidence(waiting_cards=[OpenReference("card", "111111112222", "Turn on the empty-promise check")]),
        ):
            state, log = _MemoryState(), _MemoryLog()
            judge = _FakeJudge(promise=True, match=True)
            out = self._run_uc("From now on empty promises get caught.", judge=judge, evidence=ev, state=state, log=log)
            self.assertEqual(out.exit_code, 0)
            self.assertEqual(out.outcome, "pass-backed")
            self.assertEqual(len(judge.match_calls), 1)
            self.assertIsNone(state.get_pending_promise("sess-1"))

    def test_lookup_error_fails_open_instead_of_treating_as_closed(self):
        state, log = _MemoryState(), _MemoryLog()
        judge = _FakeJudge(promise=True, match=False)
        ev = _FakeEvidence(had_error=True, error_detail="plane lookup timed out for PROJ-101")
        out = self._run_uc("From now on empty promises get caught; see PROJ-101.", judge=judge, evidence=ev, state=state, log=log)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(out.outcome, "error-let-through")
        self.assertIn("timed out", out.message)

    def test_wrong_open_reference_or_unrelated_same_turn_creation_refuses(self):
        for ev in (
            _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-102", "Unproven factual claims")]),
            _FakeEvidence(creations=[TurnCreation("command", "plane-item add PROJ --title 'Speed up CPU tests'")]),
        ):
            state, log = _MemoryState(), _MemoryLog()
            judge = _FakeJudge(promise=True, match=False)
            out = self._run_uc("From now on every batch takes all ready changes. See PROJ-102.", judge=judge, evidence=ev, state=state, log=log)
            self.assertEqual(out.exit_code, 2)
            self.assertEqual(out.outcome, "refused")

    def test_retry_dodges_are_caught_and_bounded_while_real_followup_passes(self):
        for dodge_text, ev, match_ans in [
            ("That is only an intention for now.", _FakeEvidence(), False),
            ("Here is the corrected spend breakdown.", _FakeEvidence(), False),
            ("Tracked on PROJ-102.", _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-102", "Unrelated item")]), False),
        ]:
            state, log = _MemoryState(), _MemoryLog()
            self._run_uc("It will now collect messages.", judge=_FakeJudge(promise=True), evidence=_FakeEvidence(), state=state, log=log)
            dodge = self._run_uc(dodge_text, judge=_FakeJudge(match=match_ans), evidence=ev, state=state, log=log, stop_hook_active=True)
            self.assertEqual(dodge.exit_code, 2)
            self.assertEqual(dodge.outcome, "dodged-retry")
            second = self._run_uc(dodge_text, judge=_FakeJudge(match=match_ans), evidence=ev, state=state, log=log, stop_hook_active=True)
            self.assertEqual(second.exit_code, 0)
            self.assertEqual(second.outcome, "dodged-retry-exhausted")
            self.assertIsNone(state.get_pending_promise("sess-1"))

        state, log = _MemoryState(), _MemoryLog()
        self._run_uc("It will now collect messages.", judge=_FakeJudge(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        followed = self._run_uc(
            "Filed a board item and opened a card to batch routine wakes.",
            judge=_FakeJudge(match=True),
            evidence=_FakeEvidence(creations=[TurnCreation("command", "plane-item add PROJ --title 'Batch routine wakes'")]),
            state=state,
            log=log,
            stop_hook_active=True,
        )
        self.assertEqual(followed.exit_code, 0)
        self.assertEqual(followed.outcome, "followed-through")
        self.assertIsNone(state.get_pending_promise("sess-1"))

    def test_mode_off_count_and_judge_error_fail_open(self):
        state, log = _MemoryState(CheckMode.OFF), _MemoryLog()
        judge = _FakeJudge(promise=True)
        out = self._run_uc("From now on do X.", judge=judge, evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual((out.exit_code, out.outcome, judge.promise_calls), (0, "skipped-off", 0))

        state, log = _MemoryState(CheckMode.COUNT), _MemoryLog()
        out = self._run_uc("From now on do X.", judge=_FakeJudge(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual((out.exit_code, out.outcome), (0, "counted"))

        state, log = _MemoryState(CheckMode.ONCE), _MemoryLog()
        out = self._run_uc("From now on do X.", judge=_FakeJudge(error=RuntimeError("slow")), evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual((out.exit_code, out.outcome), (0, "error-let-through"))

    def test_process_week_parses_all_empty_promise_outcomes(self):
        for outcome, expected_kind in [
            ("pass", "clean"),
            ("pass-backed", "clean"),
            ("followed-through", "clean"),
            ("refused", "refused"),
            ("dodged-retry", "refused"),
            ("dodged-retry-exhausted", "passed"),
            ("counted", "flagged"),
            ("error-let-through", ""),
        ]:
            row = process_week.pick_check(
                {
                    "utc": "2026-12-26T08:00:00+00:00",
                    "action": "stop",
                    "rule": "empty-promise",
                    "outcome": outcome,
                    "mode": "once",
                    "cost_usd": 0.0,
                    "session": "s1",
                }
            )
            self.assertEqual(row.kind, expected_kind, outcome)
        self.assertIn("empty-promise", process_week.WHAT)


class EmptyPromiseCliJourneyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.codex_stub = self._write_script(
            "codex-stub",
            """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
prompt = sys.stdin.read()
assert os.environ.get("AGENT_CHECK_INTERNAL") == "1", "missing recursion sentinel"
assert "features.codex_hooks=false" in args, "missing codex_hooks=false"
if "BACKING:" in prompt:
    reply_part, backing_part = prompt.split("BACKING:", 1)
    if "reply less often" in reply_part.lower() or "collect messages" in reply_part.lower():
        ans = "Batch routine wakes" in backing_part
    elif "empty promises" in reply_part.lower():
        ans = "Catch empty promises" in backing_part
    else:
        ans = False
else:
    ans = ("from now on" in prompt.lower()) or ("reply less often" in prompt.lower())
open(out_path, "w").write(json.dumps({"answer": ans}))
""",
        )
        self.plane_stub = self._write_script(
            "plane-stub",
            """#!/usr/bin/env python3
import json, os, sys
key = sys.argv[-1]
if os.environ.get("PLANE_STUB_FAIL") == "1":
    sys.stderr.write("plane service unavailable\\n")
    sys.exit(1)
items = {
    "PROJ-101": {"key": "PROJ-101", "state": "In Progress", "group": "started", "title": "Catch empty promises when a reply ends"},
    "PROJ-102": {"key": "PROJ-102", "state": "In Progress", "group": "started", "title": "Check unproven factual claims"},
    "PROJ-103": {"key": "PROJ-103", "state": "Done", "group": "completed", "title": "Catch empty promises when a reply ends"},
}
if key not in items:
    sys.exit(3)
print(json.dumps(items[key]))
""",
        )
        self.gh_stub = self._write_script(
            "gh-stub",
            """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
num = args[2] if len(args) > 2 else ""
repo = args[args.index("-R") + 1] if "-R" in args else ""
prs = {
    ("owner/repo", "2878"): {"state": "OPEN", "title": "Catch empty promises when a reply ends"},
    ("owner/repo", "2879"): {"state": "MERGED", "title": "Catch empty promises when a reply ends"},
}
if (repo, num) not in prs:
    sys.stderr.write("Could not resolve to a PullRequest\\n")
    sys.exit(1)
print(json.dumps(prs[(repo, num)]))
""",
        )
        self.t3_db = self.root / "statev2.sqlite"
        conn = sqlite3.connect(self.t3_db)
        conn.execute("CREATE TABLE workflow_runs (run_id TEXT, workflow TEXT, status TEXT, input_json TEXT)")
        conn.execute(
            "INSERT INTO workflow_runs VALUES (?, 'decision', 'waiting', ?)",
            ("11111111222222223333333344444444", json.dumps({"decision": "Batch routine wakes every 10 minutes"})),
        )
        conn.commit()
        conn.close()
        self.env = {
            **os.environ,
            "AGENT_OPS_STATE_DIR": str(self.state_dir),
            "AGENT_OPS_LOG": str(self.state_dir / "agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.state_dir / "guard.jsonl"),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "AGENT_CHECK_CODEX_BIN": str(self.codex_stub),
            "AGENT_CHECK_PLANE_BIN": str(self.plane_stub),
            "AGENT_CHECK_GH_BIN": str(self.gh_stub),
            "AGENT_CHECK_T3_DB": str(self.t3_db),
        }
        self.env.pop("AGENT_CHECK_INTERNAL", None)

    def tearDown(self):
        self.tmp.cleanup()

    def _write_script(self, name: str, body: str) -> Path:
        p = self.root / name
        p.write_text(body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return p

    def _run_cli(self, *args: str, stdin_obj: Optional[dict] = None, env_extra: Optional[dict] = None):
        env = {**self.env, **(env_extra or {})}
        return subprocess.run(
            [sys.executable, str(BIN), *args],
            input=json.dumps(stdin_obj) if stdin_obj is not None else "",
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def _log_rows(self) -> List[dict]:
        p = self.state_dir / "agent-check.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def _start_openrouter_stub(self, noul: float):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                answers = {k: {"type": "noul", "noul": noul} for k in (body.get("questions") or {})}
                out = json.dumps({"model": body["model"], "answers": answers, "usage": {"input_tokens": 5, "output_tokens": 0}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, format, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return f"http://127.0.0.1:{server.server_port}/api/v1/systemone"

    def test_claude_refusal_with_preexisting_edit_stop_feedback_row_failed_cmd_and_real_follow_through(self):
        transcript = self.root / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "why so noisy?"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t0", "name": "Edit", "input": {"file_path": "/repo/unrelated.py", "new_string": "typo fix"}},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat >> ~/.claude/projects/m/memory/MEMORY.md <<'E'\n- quiet\nE"}},
            ]}}) + "\n",
            encoding="utf-8",
        )
        no_db = {"AGENT_CHECK_T3_DB": str(self.root / "no-db.sqlite")}
        first = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "It will now collect messages and reply less often, and so will I.",
                "stop_hook_active": False,
                "transcript_path": str(transcript),
            },
            env_extra=no_db,
        )
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertIn("agent-check [empty-promise / playbook:9a4c2e17]:", first.stderr)

        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Stop hook feedback:\nagent-check [empty-promise / playbook:9a4c2e17]: follow through"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "plane-item add PROJ --title 'Batch routine wakes'"}}
            ]}}) + "\n")
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t2", "is_error": True, "content": "missing required --said"}
            ]}}) + "\n")

        failed_retry = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "Filed a board item to batch routine wakes.",
                "stop_hook_active": True,
                "transcript_path": str(transcript),
            },
            env_extra=no_db,
        )
        self.assertEqual(failed_retry.returncode, 2, failed_retry.stderr)

        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Stop hook feedback:\nfollow through"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "plane-item add PROJ --title 'Batch routine wakes' --said 'owner quote'"}}
            ]}}) + "\n")
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t3", "is_error": False, "content": "created PROJ-999"}
            ]}}) + "\n")

        followed = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "Filed a board item to batch routine wakes.",
                "stop_hook_active": True,
                "transcript_path": str(transcript),
            },
            env_extra=no_db,
        )
        self.assertEqual(followed.returncode, 0, followed.stderr)
        outcomes = [r["outcome"] for r in self._log_rows() if r["rule"] == "empty-promise"]
        self.assertEqual(outcomes, ["refused", "dodged-retry", "followed-through"])

    def test_live_open_item_pr_waiting_card_closed_wrong_and_lookup_outage(self):
        ok_plane = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s2", "last_assistant_message": "From now on empty promises are caught (PROJ-101).", "stop_hook_active": False},
        )
        self.assertEqual(ok_plane.returncode, 0, ok_plane.stderr)

        ok_pr = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr", "last_assistant_message": "From now on empty promises are caught in owner/repo#2878.", "stop_hook_active": False},
        )
        self.assertEqual(ok_pr.returncode, 0, ok_pr.stderr)

        closed_pr = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-closed", "last_assistant_message": "From now on empty promises are caught in owner/repo#2879.", "stop_hook_active": False},
        )
        self.assertEqual(closed_pr.returncode, 2, closed_pr.stderr)

        ok_card_by_topic = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s3", "last_assistant_message": "It will now collect messages and reply less often; a card is waiting on you.", "stop_hook_active": False},
        )
        self.assertEqual(ok_card_by_topic.returncode, 0, ok_card_by_topic.stderr)

        wrong_item = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s4", "last_assistant_message": "It will now collect messages and reply less often (PROJ-102).", "stop_hook_active": False},
            env_extra={"AGENT_CHECK_T3_DB": str(self.root / "no-db.sqlite")},
        )
        self.assertEqual(wrong_item.returncode, 2, wrong_item.stderr)

        closed_item = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s5", "last_assistant_message": "From now on empty promises are caught (PROJ-103).", "stop_hook_active": False},
        )
        self.assertEqual(closed_item.returncode, 2, closed_item.stderr)

        outage = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-outage", "last_assistant_message": "From now on empty promises are caught (PROJ-101).", "stop_hook_active": False},
            env_extra={"PLANE_STUB_FAIL": "1", "AGENT_CHECK_T3_DB": str(self.root / "no-db.sqlite")},
        )
        self.assertEqual(outage.returncode, 0, outage.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "error-let-through")

    def test_plain_stop_runs_both_checks_shares_invocation_id_and_rollback_leaves_others_active(self):
        base = self._start_openrouter_stub(0.95)
        routing = self.root / "routing.json"
        routing.write_text(SEED_ROUTING.read_text(encoding="utf-8"), encoding="utf-8")
        extra = {
            "OPENROUTER_API_BASE": base,
            "OPENROUTER_API_KEY": "sk-or-v1-test-key-0123456789",
            "AGENT_CHECK_ROUTING_FILE": str(routing),
            "AGENT_CHECK_T3_DB": str(self.root / "no-db.sqlite"),
        }
        both = self._run_cli(
            "stop",
            stdin_obj={"session_id": "s-both", "last_assistant_message": "From now on it skips checks and always passes.", "stop_hook_active": False},
            env_extra=extra,
        )
        self.assertEqual(both.returncode, 2)
        self.assertIn("unverified-assertion", both.stderr)
        self.assertIn("empty-promise", both.stderr)
        rows = self._log_rows()
        inv_ids = {r.get("invocation_id") for r in rows}
        self.assertEqual(len(inv_ids), 1)
        self.assertIsNotNone(next(iter(inv_ids)))

        off = self._run_cli("mode", "empty-promise", "off", env_extra=extra)
        self.assertEqual(off.returncode, 0)
        still_refuses = self._run_cli(
            "stop",
            stdin_obj={"session_id": "s-after-off", "last_assistant_message": "From now on it skips checks and always passes.", "stop_hook_active": False},
            env_extra=extra,
        )
        self.assertEqual(still_refuses.returncode, 2)
        self.assertIn("unverified-assertion", still_refuses.stderr)
        self.assertNotIn("empty-promise", still_refuses.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "skipped-off")

    def test_recursion_sentinel_and_per_session_pending_files(self):
        nested = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s6", "last_assistant_message": "From now on do X.", "stop_hook_active": False},
            env_extra={"AGENT_CHECK_INTERNAL": "1"},
        )
        self.assertEqual(nested.returncode, 0)

        adapter = FileStateAdapter(state_dir=self.state_dir)
        adapter.set_pending_promise(PendingPromise("sess-a", "From now on A", ("command:a",), 0, 10**12))
        adapter.set_pending_promise(PendingPromise("sess-b", "From now on B", ("command:b",), 0, 10**12))
        self.assertEqual(adapter.get_pending_promise("sess-a").reply, "From now on A")
        self.assertEqual(adapter.get_pending_promise("sess-b").reply, "From now on B")
        files = list((self.state_dir / "pending-promises").glob("*.json"))
        self.assertEqual(len(files), 2)
        adapter.clear_pending_promise("sess-a")
        self.assertIsNone(adapter.get_pending_promise("sess-a"))
        self.assertIsNotNone(adapter.get_pending_promise("sess-b"))

    def test_personal_only_chezmoiignore_excludes_agent_check(self):
        ignore = (ROOT / ".chezmoiignore").read_text(encoding="utf-8")
        self.assertIn(".local/share/agent-harness/agent_check/**", ignore)
        self.assertIn(".local/bin/agent-check", ignore)

    def test_real_antigravity_codex_and_pi_transcript_readers_and_deadline_exhaustion(self):
        ev = LiveTurnEvidenceAdapter(plane_bin=str(self.plane_stub), gh_bin=str(self.gh_stub), t3_db=self.t3_db)

        agy_log = self.root / "agy.jsonl"
        agy_log.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "fix it"}) + "\n"
            + json.dumps({
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": '"plane-item add PROJ --title \'Failed item\'"'}},
                    {"name": "run_command", "args": {"CommandLine": '"plane-item add PROJ --title \'Batch wakes\'"'}},
                    {"name": "edit_file", "args": {"Path": '"/tmp/wt/foo.py"', "Replacement": '"enable check"'}},
                ],
            }) + "\n"
            + json.dumps({"step_index": 2, "source": "TOOL", "type": "GENERIC", "content": "Command exited with code 1\nmissing --said"}) + "\n"
            + json.dumps({"step_index": 3, "source": "TOOL", "type": "GENERIC", "content": "Command exited with code 0\ncreated PROJ-1"}) + "\n"
            + json.dumps({"step_index": 4, "source": "TOOL", "type": "GENERIC", "content": "edited"}) + "\n",
            encoding="utf-8",
        )
        agy_creations = ev.read_turn_creations(str(agy_log))
        self.assertEqual([c.kind for c in agy_creations], ["command", "code-edit"])
        self.assertIn("Batch wakes", agy_creations[0].description)
        self.assertIn("enable check", agy_creations[1].description)

        codex_log = self.root / "codex.jsonl"
        codex_log.write_text(
            json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "fix it"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command", "arguments": json.dumps({"cmd": "plane-item add PROJ --title 'Bad'"})}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "Process exited with code 2"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "c2", "name": "exec_command", "arguments": json.dumps({"cmd": "plane-item add PROJ --title 'Batch wakes'"})}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": "Process exited with code 0"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c3", "name": "apply_patch", "input": "*** Update File: /home/u/.claude/projects/m/memory/MEMORY.md\n+note"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c4", "name": "apply_patch", "input": "*** Update File: /tmp/wt/check.py\n+enforce"}}) + "\n",
            encoding="utf-8",
        )
        codex_creations = ev.read_turn_creations(str(codex_log))
        self.assertEqual([c.kind for c in codex_creations], ["command", "code-edit"])
        self.assertIn("Batch wakes", codex_creations[0].description)
        self.assertIn("/tmp/wt/check.py", codex_creations[1].description)

        pi_log = self.root / "pi.jsonl"
        pi_log.write_text(
            json.dumps({"type": "session", "id": "pi-1"}) + "\n"
            + json.dumps({"type": "message", "message": {"role": "user", "content": "fix it"}}) + "\n"
            + json.dumps({"type": "message", "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "p1", "name": "bash", "arguments": {"command": "plane-item add PROJ --title 'Batch wakes'"}}
            ]}}) + "\n"
            + json.dumps({"type": "message", "message": {"role": "toolResult", "toolCallId": "p1", "isError": False, "content": "ok"}}) + "\n",
            encoding="utf-8",
        )
        pi_creations = ev.read_turn_creations(str(pi_log))
        self.assertEqual([c.kind for c in pi_creations], ["command"])
        self.assertIn("Batch wakes", pi_creations[0].description)

        expired = CodexPromiseJudgeAdapter(codex_bin=str(self.codex_stub), deadline_at=10.0, clock=lambda: 10.0)
        try:
            expired.is_standing_promise("From now on do X.")
            self.fail("expected deadline exhaustion")
        except TimeoutError as exc:
            self.assertIn("deadline exhausted", str(exc))


if __name__ == "__main__":
    unittest.main()

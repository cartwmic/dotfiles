from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "dot_local/share/agent-harness/agent_check"
BIN = ROOT / "dot_local/bin/executable_agent-check"
sys.path.insert(0, str(PKG.parent))

from agent_check.adapters.codex_judge import CodexPromiseJudgeAdapter  # noqa: E402
from agent_check.adapters.turn_evidence import LiveTurnEvidenceAdapter  # noqa: E402
from agent_check.domain.empty_promise import (  # noqa: E402
    EMPTY_PROMISE_RULE,
    JudgeVerdict,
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
    ) -> None:
        self.creations = list(creations)
        self.open_refs = list(open_refs)
        self.looked_up: List[Sequence[NamedReference]] = []

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
        return list(self.creations)

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> Sequence[OpenReference]:
        self.looked_up.append(list(refs))
        return list(self.open_refs)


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
        )

    def test_extract_turn_creations_excludes_notes_answers_and_bare_sends(self):
        events = [
            TurnToolEvent("command", "Bash", command="cat >> ~/.claude/projects/main/memory/MEMORY.md <<'E'\n- rule\nE"),
            TurnToolEvent("command", "Bash", command="python3 -c \"open('STATE.md','w').write('x')\""),
            TurnToolEvent("command", "Bash", command="decision-answer send --run abc123 --wait decision"),
            TurnToolEvent("tool", "mcp__t3-code__t3_thread_send", args_text='{"threadId":"coord","message":"remember this"}'),
            TurnToolEvent("tool", "mcp__hindsight__retain", args_text='{"content":"saved as rule"}'),
            TurnToolEvent("tool", "Write", path="/home/u/.claude/projects/main/memory/rule.md"),
            TurnToolEvent("tool", "Write", path="/tmp/scratch.txt"),
            TurnToolEvent("command", "Bash", command="plane-item add AGENT --title 'Batch routine wakes'"),
            TurnToolEvent("command", "Bash", command="decision-open <<'EOF'\n{}\nEOF"),
            TurnToolEvent("tool", "mcp__t3-code__t3_thread_launch", args_text='{"title":"Lead for batching"}'),
            TurnToolEvent("tool", "Edit", path="/repo/dot_local/share/agent-harness/agent_check/adapters/cli.py"),
        ]
        found = extract_turn_creations(events)
        self.assertEqual([c.kind for c in found], ["command", "command", "lead-launch", "code-edit"])

    def test_extract_named_references(self):
        text = (
            "Tracked on PROJ-101 and https://github.com/owner/repo/pull/2365 "
            "plus #2802 and card 11111111222222223333333344444444."
        )
        refs = extract_named_references(text)
        self.assertEqual(
            refs,
            (
                NamedReference("plane", "PROJ-101"),
                NamedReference("pr", "owner/repo#2365"),
                NamedReference("pr", "#2802"),
                NamedReference("card", "11111111222222223333333344444444"),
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
        self.assertEqual(len(log.refusals), 1)

    def test_matching_open_reference_passes_without_duplicate(self):
        state, log = _MemoryState(), _MemoryLog()
        judge = _FakeJudge(promise=True, match=True)
        ev = _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-101", "Catch empty promises when a reply ends")])
        out = self._run_uc("From now on empty promises get caught; tracked on PROJ-101.", judge=judge, evidence=ev, state=state, log=log)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(out.outcome, "pass-backed")
        self.assertEqual(len(judge.match_calls), 1)
        self.assertIsNone(state.get_pending_promise("sess-1"))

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
            evidence=_FakeEvidence(creations=[TurnCreation("command", "plane-item add AGENT --title 'Batch routine wakes'")]),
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
        out = self._run_uc("From now on do X.", judge=_FakeJudge(error=TimeoutError("slow")), evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual((out.exit_code, out.outcome), (0, "error-let-through"))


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
    ans = ("Batch routine wakes" in prompt) or ("Catch empty promises" in prompt)
else:
    ans = ("from now on" in prompt.lower()) or ("reply less often" in prompt.lower())
open(out_path, "w").write(json.dumps({"answer": ans}))
""",
        )
        self.plane_stub = self._write_script(
            "plane-stub",
            """#!/usr/bin/env python3
import json, sys
key = sys.argv[-1]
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

    def test_end_to_end_refusal_dodge_and_real_follow_through(self):
        transcript = self.root / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "why so noisy?"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "cat >> ~/.claude/projects/m/memory/MEMORY.md <<'E'\n- quiet\nE"}}
            ]}}) + "\n",
            encoding="utf-8",
        )
        first = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "It will now collect messages and reply less often, and so will I.",
                "stop_hook_active": False,
                "transcript_path": str(transcript),
            },
        )
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertIn("agent-check [empty-promise / playbook:9a4c2e17]:", first.stderr)

        dodge = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "That is only an intention for now.",
                "stop_hook_active": True,
                "transcript_path": str(transcript),
            },
        )
        self.assertEqual(dodge.returncode, 2, dodge.stderr)

        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "plane-item add AGENT --title 'Batch routine wakes every 10 minutes'"}}
            ]}}) + "\n")

        followed = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "Filed a board item to batch routine wakes every 10 minutes.",
                "stop_hook_active": True,
                "transcript_path": str(transcript),
            },
        )
        self.assertEqual(followed.returncode, 0, followed.stderr)
        outcomes = [r["outcome"] for r in self._log_rows() if r["rule"] == "empty-promise"]
        self.assertEqual(outcomes, ["refused", "dodged-retry", "followed-through"])

    def test_live_open_item_card_closed_and_wrong_item(self):
        ok_plane = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s2", "last_assistant_message": "From now on empty promises are caught (PROJ-101).", "stop_hook_active": False},
        )
        self.assertEqual(ok_plane.returncode, 0, ok_plane.stderr)

        ok_card = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s3", "last_assistant_message": "It will now collect messages and reply less often; see card 11111111.", "stop_hook_active": False},
        )
        self.assertEqual(ok_card.returncode, 0, ok_card.stderr)

        wrong_item = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s4", "last_assistant_message": "It will now collect messages and reply less often (PROJ-102).", "stop_hook_active": False},
        )
        self.assertEqual(wrong_item.returncode, 2, wrong_item.stderr)

        closed_item = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s5", "last_assistant_message": "From now on empty promises are caught (PROJ-103).", "stop_hook_active": False},
        )
        self.assertEqual(closed_item.returncode, 2, closed_item.stderr)

    def test_recursion_sentinel_and_one_command_rollback(self):
        nested = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s6", "last_assistant_message": "From now on do X.", "stop_hook_active": False},
            env_extra={"AGENT_CHECK_INTERNAL": "1"},
        )
        self.assertEqual(nested.returncode, 0)

        off = self._run_cli("mode", "empty-promise", "off")
        self.assertEqual(off.returncode, 0)
        skipped = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s7", "last_assistant_message": "From now on do X.", "stop_hook_active": False},
        )
        self.assertEqual(skipped.returncode, 0)
        self.assertEqual(self._log_rows()[-1]["outcome"], "skipped-off")

    def test_personal_only_chezmoiignore_excludes_agent_check(self):
        ignore = (ROOT / ".chezmoiignore").read_text(encoding="utf-8")
        self.assertIn(".local/share/agent-harness/agent_check/**", ignore)
        self.assertIn(".local/bin/agent-check", ignore)

    def test_antigravity_transcript_creations_and_codex_deadline_exhaustion(self):
        agy_log = self.root / "agy.jsonl"
        agy_log.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "fix it"}) + "\n"
            + json.dumps({"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "command": "plane-item add PROJ --title 'Batch wakes'"}) + "\n",
            encoding="utf-8",
        )
        ev = LiveTurnEvidenceAdapter(plane_bin=str(self.plane_stub), t3_db=self.t3_db)
        creations = ev.read_turn_creations(str(agy_log))
        self.assertEqual(len(creations), 1)
        self.assertEqual(creations[0].kind, "command")

        expired = CodexPromiseJudgeAdapter(codex_bin=str(self.codex_stub), deadline_at=10.0, clock=lambda: 10.0)
        try:
            expired.is_standing_promise("From now on do X.")
            self.fail("expected deadline exhaustion")
        except TimeoutError as exc:
            self.assertIn("deadline exhausted", str(exc))


if __name__ == "__main__":
    unittest.main()

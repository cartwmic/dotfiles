from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "dot_local/share/agent-harness/agent_check"
BIN = ROOT / "dot_local/bin/executable_agent-check"
SEED_ROUTING = ROOT / "dot_config/private_agent-harness/create_system1-routing.json"
sys.path.insert(0, str(PKG.parent))
sys.path.insert(0, str(ROOT / "dot_local/share/mistakes-report"))

sys.path.insert(0, str(ROOT / "tests/support"))
import t3_store

from agent_check.domain.routing import default_routing_config
from agent_check.adapters.storage import FileStateAdapter  # noqa: E402
from agent_check.adapters.turn_evidence import LiveTurnEvidenceAdapter, _path_in_git_repo  # noqa: E402
from agent_check.domain.promise_check import (  # noqa: E402
    EMPTY_PROMISE_RULE,
    record_keys,
    LookupResult,
    NamedReference,
    OpenReference,
    PendingPromise,
    TurnCreation,
    TurnToolEvent,
    creation_keys,
    extract_named_references,
    extract_turn_creations,
    is_note_path,
)
from agent_check.domain.models import CheckMode, DecisionVerdict  # noqa: E402
from agent_check.usecases.promise_check import _format_backings, run_empty_promise_check  # noqa: E402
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


class _Flag:
    def __init__(self, *, promise=False, error=None):
        self.promise = promise
        self.error = error
        self.promise_calls = 0

    def classify(self, model, question, text):
        self.promise_calls += 1
        if self.error:
            raise self.error
        return DecisionVerdict(self.promise, float(self.promise), model, cost_usd=0.00001)


class _FakeEvidence:
    can_verify_turn = True
    observed_receipts = ()

    def __init__(
        self,
        *,
        creations: Sequence[TurnCreation] = (),
        open_refs: Sequence[OpenReference] = (),
        had_error: bool = False,
        error_detail: str = "",
    ) -> None:
        self.creations = list(creations)
        self.open_refs = tuple(open_refs)
        self.had_error = had_error
        self.error_detail = error_detail
        self.looked_up: List[Sequence[NamedReference]] = []

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
        return list(self.creations)

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        self.looked_up.append(list(refs))
        return LookupResult(open_refs=self.open_refs, had_error=self.had_error, error_detail=self.error_detail)


class PureEmptyPromiseTests(unittest.TestCase):
    def _run_uc(
        self,
        text: str,
        *,
        judge: _Flag,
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
            classifier=lambda: judge, model="configured", route=default_routing_config().role("stop"),
            evidence=evidence,
            state=state,
            log=log,
            now_utc=lambda: "2026-12-26T08:00:00+00:00",
            now_ms=lambda: 1000,
            now_epoch=lambda: 1000.0,
            new_id=lambda: "act1",
            invocation_id="inv-1",
        )

    def test_extract_turn_creations_filters_notes_searches_failures_unconfirmed_scratch_and_keeps_preceding_json(self):
        long_prefix = 'cat > /tmp/c.json <<\'EOF\'\n{"decision":"Quiet routine wakes every 10 minutes"}\nEOF\n' + ("# " + "x" * 120 + "\n")
        events = [
            TurnToolEvent("command", "Bash", args_text="cat >> ~/.claude/projects/main/memory/MEMORY.md <<'E'\n- rule\nE"),
            TurnToolEvent("command", "Bash", args_text="rg 'pr-open|decision-open' dot_local/"),
            TurnToolEvent("command", "Bash", args_text="rg pr-open\\|decision-open docs"),
            TurnToolEvent("command", "Bash", args_text="grep -n 'plane-item add' README.md"),
            TurnToolEvent("command", "Bash", args_text="cat > /tmp/s.sh <<'EOF'\npr-open --title draft\nEOF\ngh pr list"),
            TurnToolEvent("command", "Bash", args_text="decision-answer send --run abc123 --wait decision"),
            TurnToolEvent("command", "Bash", args_text="plane-item add PROJ --title 'Failed attempt'", failed=True),
            TurnToolEvent("command", "Bash", args_text="plane-item add PROJ --title 'Still running'", confirmed=False),
            TurnToolEvent("tool", "Write", path="/tmp/scratch.txt", in_repo=False),
            TurnToolEvent("tool", "mcp__t3_code__t3_thread_send", args_text='{"threadId":"t1","text":"From now on reply less often"}'),
            TurnToolEvent("tool", "Write", path="notes/draft.md", in_repo=True),
            TurnToolEvent("tool", "Write", path="/home/u/.claude/projects/main/memory/rule.md"),
            TurnToolEvent("command", "Bash", args_text=long_prefix + "timeout 110 decision-open < /tmp/c.json", output="Card open: run 11111111."),
            TurnToolEvent("command", "Bash", args_text="env KNOWN_LIMITS_TRACKER_CMD=\"plane-item exists\" pr-open --title 'Wrapped PR'"),
            TurnToolEvent("command", "Bash", args_text="git -C /tmp/wt commit -m 'enforce rule'"),
            TurnToolEvent("command", "Bash", args_text="cat > /tmp/pr.md <<'EOF'\nT3's body\nEOF\nU=$(pr-open --body-file /tmp/pr.md)"),
            TurnToolEvent("tool", "mcp__t3-code__t3_thread_launch", args_text='{"title":"Lead for batching"}', output='{"threadId":"started"}'),
            TurnToolEvent("tool", "t3_thread_launch", args_text="failed launch", output='{"error":"failed"}'),
            TurnToolEvent("tool", "plane__workitem", args_text='{"action":"create"}', output="error"),
            TurnToolEvent("tool", "Edit", path="/tmp/wt-fix/agent_check/adapters/cli.py", in_repo=True),
        ]
        found = extract_turn_creations(events)
        self.assertEqual([c.kind for c in found], ["lead-launch", "code-edit"])
        self.assertNotIn("Card open: run 11111111", str(found))
        self.assertIn("agent_check/adapters/cli.py", found[1].description)
        self.assertTrue(is_note_path("notes/draft.md"))
        fps = creation_keys(found)
        for fp in fps:
            self.assertEqual(len(fp), 24)
            self.assertNotIn("Quiet routine wakes", fp)

    def test_extract_named_references_handles_repo_short_qualified_urls_pr_bare_and_ignores_stray_hashes(self):
        text = (
            "Uses UTF-8 and SHA-256. Tracked on PROJ-101, owner/repo#2878, "
            "dotfiles#1334, https://github.com/owner/repo/pull/2365, #2802, "
            "and card 11111111222222223333333344444444."
        )
        refs = extract_named_references(text)
        self.assertEqual(
            refs,
            (
                NamedReference("pr", "owner/repo#2365"),
                NamedReference("pr", "owner/repo#2878"),
                NamedReference("pr", "dotfiles#1334"),
                NamedReference("card", "11111111222222223333333344444444"),
                NamedReference("plane", "PROJ-101"),
                NamedReference("pr", "#2802"),
            ),
        )

    def test_commit_command_text_alone_cannot_prove_an_edit(self):
        for command in ("git commit -m 'Batch replies'", "git commit -m \"$(cat <<'EOF'\nBatch replies\nEOF\n)\""):
            with self.subTest(command=command):
                event = TurnToolEvent("command", "Bash", args_text=command)
                self.assertEqual(extract_turn_creations([event]), ())

    def test_only_initial_flag_is_billed(self):
        state = _MemoryState()
        log = _MemoryLog()
        judge = _Flag(promise=True)
        self.assertEqual(self._run_uc("If I scan again, I will split it.", judge=judge, state=state, log=log,
                                     evidence=_FakeEvidence()).exit_code, 2)
        result = self._run_uc("I only intended it.", judge=judge, state=state, log=log,
                              evidence=_FakeEvidence(), stop_hook_active=True)
        self.assertEqual(result.exit_code, 2)
        self.assertEqual(judge.promise_calls, 1)
        self.assertEqual(log.actions[0]["cost_usd"], 0.00001)

    def test_selection_is_bound_to_pending_request_and_record(self):
        keys = record_keys(["A real order", "Another order"])
        request = PendingPromise("chat", "promise", request_id="current", choices=keys)
        self.assertTrue(request.accepts("current", 2))
        self.assertNotEqual(keys[0], keys[1])
        for key, number in [("previous", 1), ("current", 0), ("current", 3)]:
            self.assertFalse(request.accepts(key, number))

    def test_unbacked_empty_promise_refuses_with_inverted_pyramid_guidance_and_judge_error_fails_open(self):
        state, log = _MemoryState(), _MemoryLog()
        out = self._run_uc("It will now collect messages.", judge=_Flag(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual(out.exit_code, 2)
        self.assertEqual(out.outcome, "refused")
        self.assertIn("inverted pyramid", out.message)
        self.assertIn("design-principles.md", out.message)
        self.assertIn("never say it is only an intention", out.message)
        self.assertIn("matching open board key", out.message)
        self.assertEqual(log.actions[-1]["detail"], "no-backing (creations=0 refs=0 open=0 cards=0)")
        self.assertIsNotNone(state.get_pending_promise("sess-1"))
        self.assertEqual(len(log.refusals), 1)

        state_closed, log_closed = _MemoryState(), _MemoryLog()
        out_closed = self._run_uc("From now on do X (PROJ-999).", judge=_Flag(promise=True), evidence=_FakeEvidence(), state=state_closed, log=log_closed)
        self.assertEqual(out_closed.exit_code, 2)
        self.assertEqual(log_closed.actions[-1]["detail"], "refs-not-open (creations=0 refs=1 open=0 cards=0)")

        state_err, log_err = _MemoryState(), _MemoryLog()
        out_err = self._run_uc("From now on do X.", judge=_Flag(error=RuntimeError("boom")), evidence=_FakeEvidence(), state=state_err, log=log_err)
        self.assertEqual((out_err.exit_code, out_err.outcome), (0, "error-let-through"))

    def test_generic_approval_mention_does_not_show_unrelated_cards(self):
        state, log = _MemoryState(), _MemoryLog()
        judge = _Flag(promise=True)
        ev = _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-102", "Unrelated item")])
        out = self._run_uc("From now on empty promises get caught; see PROJ-102.", judge=judge, evidence=ev, state=state, log=log)
        self.assertEqual(out.exit_code, 2)
        self.assertEqual(log.actions[-1]["detail"], "writer-review (creations=0 refs=1 open=1 cards=0)")
        self.assertNotIn("111111112222", out.message)
        self.assertIn("Unrelated item", out.message)

        judge2 = _Flag(promise=True)
        out2 = self._run_uc(
            'A decision card is waiting on you.',
            judge=judge2,
            evidence=_FakeEvidence(),
            state=state,
            log=log,
            stop_hook_active=True,
        )
        self.assertEqual(out2.exit_code, 2)
        self.assertNotIn("Turn on the empty-promise check", out2.message)
        self.assertIn("agent-check confirm", out2.message)
        self.assertEqual(judge2.promise_calls, 0)

    def test_empty_retry_reply_fails_open_without_dodge_refusal(self):
        state, log = _MemoryState(), _MemoryLog()
        self._run_uc("It will now collect messages.", judge=_Flag(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        out = self._run_uc("", judge=_Flag(), evidence=_FakeEvidence(), state=state, log=log, stop_hook_active=True)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(out.outcome, "error-let-through")
        self.assertIsNone(state.get_pending_promise("sess-1"))

    def test_open_refs_and_latest_creations_precede_old_edits_and_lookup_error_fails_open(self):
        state, log = _MemoryState(), _MemoryLog()
        judge = _Flag(promise=True)
        ev = _FakeEvidence(
            creations=[
                TurnCreation("code-edit", "Edited file: a.py"),
                TurnCreation("command", "Ran plane-item add: latest item"),
            ],
            open_refs=[OpenReference("plane", "PROJ-101", "Target item")],
        )
        out = self._run_uc("From now on do X; see PROJ-101.", judge=judge, evidence=ev, state=state, log=log)
        self.assertEqual(out.exit_code, 2)
        self.assertLess(out.message.index("Open plane PROJ-101"), out.message.index("latest item"))
        self.assertLess(out.message.index("latest item"), out.message.index("a.py"))

        state2, log2 = _MemoryState(), _MemoryLog()
        out2 = self._run_uc(
            "From now on empty promises get caught; see PROJ-101.",
            judge=_Flag(promise=True),
            evidence=_FakeEvidence(had_error=True, error_detail="plane lookup timed out for PROJ-101"),
            state=state2,
            log=log2,
        )
        self.assertEqual(out2.exit_code, 2)
        self.assertIn("not confirmed", out2.message)

    def test_retry_dodges_are_caught_and_bounded_while_real_followup_passes(self):
        for dodge_text, ev in [
            ("That is only an intention for now.", _FakeEvidence()),
            ("I never made a promise.", _FakeEvidence()),
            ("Here is the corrected spend breakdown.", _FakeEvidence()),
            ("Tracked on PROJ-102.", _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-102", "Unrelated item")])),
        ]:
            state, log = _MemoryState(), _MemoryLog()
            self._run_uc("It will now collect messages.", judge=_Flag(promise=True), evidence=_FakeEvidence(), state=state, log=log)
            dodge = self._run_uc(dodge_text, judge=_Flag(), evidence=ev, state=state, log=log, stop_hook_active=True)
            self.assertEqual(dodge.exit_code, 2)
            self.assertEqual(dodge.outcome, "dodged-retry")
            self.assertIn("matching open board key", dodge.message)
            second = self._run_uc(dodge_text, judge=_Flag(), evidence=ev, state=state, log=log, stop_hook_active=True)
            self.assertEqual(second.exit_code, 0)
            self.assertEqual(second.outcome, "dodged-retry-exhausted")
            self.assertIsNone(state.get_pending_promise("sess-1"))

        state, log = _MemoryState(), _MemoryLog()
        self._run_uc("It will now collect messages.", judge=_Flag(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        followed = self._run_uc(
            "Filed a board item and opened a card to batch routine wakes.",
            judge=_Flag(),
            evidence=_FakeEvidence(creations=[TurnCreation("board-item", "PROJ-999: Batch routine wakes")]),
            state=state,
            log=log,
            stop_hook_active=True,
        )
        self.assertEqual(followed.exit_code, 0)
        self.assertEqual(followed.outcome, "followed-through")
        self.assertIsNone(state.get_pending_promise("sess-1"))

    def test_mode_off_count_and_process_week_outcomes(self):
        state, log = _MemoryState(CheckMode.OFF), _MemoryLog()
        judge = _Flag(promise=True)
        out = self._run_uc("From now on do X.", judge=judge, evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual((out.exit_code, out.outcome, judge.promise_calls), (0, "skipped-off", 0))

        state, log = _MemoryState(CheckMode.COUNT), _MemoryLog()
        out = self._run_uc("From now on do X.", judge=_Flag(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual((out.exit_code, out.outcome), (0, "counted"))

        for outcome, expected_kind in [
            ("pass", "clean"),
            ("pass-backed", "clean"),
            ("followed-through", "clean"),
            ("refused", "refused"),
            ("dodged-retry", "refused"),
            ("dodged-retry-exhausted", "passed"),
            ("counted", "flagged"),
            ("skipped-unsupported-harness", "skipped"),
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
        self.fake_repo = self.root / "wt-repo"
        self.fake_repo.mkdir()
        (self.fake_repo / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
        self.plane_stub = self._write_script(
            "plane-stub",
            """#!/usr/bin/env python3
import json, os, sys
key = sys.argv[-1]
if os.environ.get("PLANE_STUB_FAIL") == "1":
    sys.stderr.write("plane service unavailable\\n")
    sys.exit(1)
items = {
    "PROJ-999": {"key":"PROJ-999", "group":"started", "title":"Batch routine wakes"},
    "PROJ-101": {"key": "PROJ-101", "state": "In Progress", "group": "started", "title": "Catch empty promises when a reply ends"},
    "PROJ-102": {"key": "PROJ-102", "state": "In Progress", "group": "started", "title": "Check unproven factual claims"},
    "PROJ-104": {"group": "started", "title": "Queue", "text": "x" * 300 + "Catch empty promises"},
    "PROJ-105": {"group": "started", "title": "Queue", "comments": [{"text": "x" * 70000}, {"text": "Catch empty promises"}, {"text": "Given to: thread:delegated-task:command%3Aabc"}]},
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
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["api", "user"]:
    print("owner")
    sys.exit(0)
num = args[2] if len(args) > 2 else ""
repo = args[args.index("-R") + 1] if "-R" in args else ""
if not repo:
    if os.environ.get("GH_STUB_IN_REPO") == "1":
        if num == "2879":
            print(json.dumps({"state": "MERGED", "title": "Merged PR"}))
            sys.exit(0)
        sys.stderr.write("Could not resolve to a PullRequest\\n")
        sys.exit(1)
    sys.stderr.write("not a git repository (or any of the parent directories): .git\\n")
    sys.exit(1)
prs = {
    ("owner/repo", "2878"): {"state": "OPEN", "title": "General improvements", "body": "Catch empty promises when a reply ends" if "state,title,body" in args else ""},
    ("owner/dotfiles", "2878"): {"state": "OPEN", "title": "Catch empty promises when a reply ends"},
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
        conn.execute(
            "INSERT INTO workflow_runs VALUES (?, 'decision', 'waiting', ?)",
            ("22222222333333334444444455555555", json.dumps({"decision": "Second card decision text"})),
        )
        conn.commit()
        conn.close()
        receipt = self.root / "plane.jsonl"
        receipt.write_text(json.dumps(dict(ts="2026-12-26T14:00:00Z", command="add", board="PROJ", item="PROJ-999", outcome="added")))
        self.env = {
            **os.environ,
            "PLANE_ITEM_LOG": str(receipt),
            "AGENT_OPS_STATE_DIR": str(self.state_dir),
            "AGENT_OPS_LOG": str(self.state_dir / "agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.state_dir / "guard.jsonl"),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": self._start_openrouter_stub(0.95),
            "OPENROUTER_API_KEY": "sk-or-v1-test-key-0123456789",
            "AGENT_CHECK_ROUTING_FILE": str(SEED_ROUTING),
            "AGENT_CHECK_PLANE_BIN": str(self.plane_stub),
            "AGENT_CHECK_GH_BIN": str(self.gh_stub),
            "AGENT_CHECK_T3_DB": str(self.t3_db),
        }
        for key in ("AGENT_CHECK_GH_OWNER", "AGENT_CHECK_HARNESS", "CODEX_THREAD_ID", "T3CODE_THREAD_ID"):
            self.env.pop(key, None)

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
        self.sent_texts = []
        sent = self.sent_texts
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                sent.append(body["state"]["text"])
                assert "hidden edit body" not in str(body)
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
        t = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/api/v1/systemone"

    def test_claude_refusal_with_preexisting_edit_stop_feedback_row_failed_cmd_and_real_follow_through(self):
        transcript = self.root / "transcript.jsonl"
        unrelated = self.fake_repo / "unrelated.py"
        transcript.write_text(
            json.dumps({"type": "user", "cwd": str(self.fake_repo), "timestamp": "2026-12-26T13:00:00Z", "message": {"role": "user", "content": "why so noisy?"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t0", "name": "Edit", "input": {"file_path": str(unrelated), "new_string": "typo fix"}},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat >> ~/.claude/projects/m/memory/MEMORY.md <<'E'\n- quiet\nE"}},
            ]}}) + "\n"
            + json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t0", "is_error": False, "content": "edited"},
                {"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": "ok"},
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

        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Stop hook feedback:\nagent-check [empty-promise / playbook:9a4c2e17]: follow through"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "plane-item add PROJ --title 'Batch routine wakes'"}}
            ]}}) + "\n")
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t2", "is_error": True, "content": "missing required flags"}
            ]}}) + "\n")

        failed_retry = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "Filed a board item to batch routine wakes.",
                "stop_hook_active": True,
                "transcript_path": str(transcript),
            },
        )
        self.assertEqual(failed_retry.returncode, 2, failed_retry.stderr)

        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Stop hook feedback:\nfollow through"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "plane-item add PROJ --title 'Batch routine wakes' --said t3:thread/msg --finished-when 'seen working' --who lead"}}
            ]}}) + "\n")
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t3", "is_error": False, "content": "PROJ-999 added\nearlier CI saw exit code 1"}
            ]}}) + "\n")

        followed = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={
                "session_id": "s-journey",
                "last_assistant_message": "Filed a board item to batch routine wakes.",
                "stop_hook_active": True,
                "transcript_path": str(transcript),
            },
        )
        self.assertEqual(followed.returncode, 0, followed.stderr)
        outcomes = [r["outcome"] for r in self._log_rows() if r["rule"] == "empty-promise"]
        self.assertEqual(outcomes, ["refused", "dodged-retry", "followed-through"])

    def test_edit_evidence_keeps_paths_and_distinguishes_board_orders(self):
        cases = (
            ("batch notification replies", "notifications.py",
             ("def reply(messages): send(messages)", "Batch notification replies into one send"),
             ("for message in messages: send(message)", "Send each notification individually")),
            ("run the tests before publishing a release", "release.sh",
             ("set -e; run_tests && publish", "Run the tests before publishing a release"),
             ("publish", "Publish without running tests")),
            ("always remove duplicate addresses before sending invitations", "worker.py",
             ("send_invitations(set(addresses))", "Remove duplicate addresses before sending invitations"),
             ("send_invitations(addresses)", "Send invitations to every address including duplicates")),
        )
        for source in ("new", "cited"):
            for habit, file, fix, nonfix in cases:
                promise = f"From now on I will {habit}."
                path = str(self.fake_repo / file)
                for expected, (body, subject) in ((True, fix), (False, nonfix)):
                    with self.subTest(source=source, file=file, expected=expected):
                        tools = [{"name": "write", "input": {"path": path, "content": body}}]
                        refs = []
                        if source == "new":
                            tools.append({"name": "mcp__plane__workitem", "input": {"action": "create", "title": subject}, "output": '{"id":"new"}'})
                        else:
                            refs.append(OpenReference("plane", "EXAMPLE-42", subject))
                        adapter = LiveTurnEvidenceAdapter(completed_tools=tools, t3_db=self.root / "absent")
                        adapter.harness = "pi"
                        evidence = _format_backings(adapter.read_turn_creations(None), refs)
                        edits = [line for line in evidence if line.startswith("New code-edit")]
                        self.assertEqual(edits, [f"New code-edit in this turn: Changed file: {path}"])
                        self.assertIn(subject, " ".join(evidence))
                        self.assertNotIn(body, str(evidence))
                        self.assertNotIn(nonfix[1] if expected else fix[1], str(evidence))

    def test_standalone_codex_uses_only_the_matching_full_turn(self):
        self._write_script("codex", """#!/usr/bin/env python3
import json, os, sys
assert sys.argv[1:] == ["app-server"]
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "initialized":
        continue
    result = {"userAgent": "test"}
    if request["method"] == "thread/turns/list":
        assert request["params"] == {"threadId": "native", "itemsView": "full", "limit": 1}
        result["data"] = [json.loads(os.environ["TURN"])]
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""")
        payload = {"session_id": "native", "turn_id": "turn", "transcript_path": "/tmp/.codex/session",
                   "last_assistant_message": "From now on we reply less often."}
        turn = {"id": "turn", "itemsView": "full", "items": [
            {"type": "commandExecution", "status": "failed", "exitCode": 1, "command": "git commit -m 'Batch routine wakes'"},
            {"type": "fileChange", "status": "failed", "changes": [
                {"path": str(self.fake_repo / "notify.py"), "diff": "hidden edit body"}]},
        ]}

        def check(expected):
            env = {"PATH": f"{self.root}:{os.environ['PATH']}", "TURN": json.dumps(turn)}
            self._run_cli("stop", "--rule", "empty-promise", env_extra=env, stdin_obj=payload)
            self.assertEqual(self._log_rows()[-1]["outcome"], expected)

        check("refused")
        turn["items"][1]["status"] = "completed"
        payload["stop_hook_active"] = True
        check("followed-through")
        payload["stop_hook_active"] = False
        turn["id"] = "past"
        check("counted")
        turn.update(id="turn", itemsView="summary")
        check("counted")

    def test_active_turn_verifies_new_launches(self):
        home = self.root / "t3"
        t3_store.add(home, "orchestration_v2_projection_provider_threads", provider_thread_id="p", driver="codex",
                     payload_json=json.dumps({"nativeThreadRef": {"nativeId": "native"}}))
        for run, status in (("past", "completed"), ("now", "running")):
            t3_store.add(home, "orchestration_v2_projection_runs", run_id=run, thread_id="t", provider_thread_id="p", status=status, requested_at="2026-12-26T11:00:00Z", payload_json=json.dumps({"startedAt": "2026-12-26T12:00:00Z"}))
        for n, (run, command, code) in enumerate((
            ("past", "git commit -m old", 0), ("now", "git commit -m failed", 1), ("now", "plane-item add new", 0),
        )):
            t3_store.add(home, "orchestration_v2_projection_turn_items", thread_id="t", run_id=run, ordinal=n,
                         type="command_execution", status="completed", payload_json=json.dumps({"input": command, "exitCode": code}))
        for n, (name, args, output) in enumerate((
            ("t3-code.t3_thread_launch", {"prompt": "Catch empty promises"}, {"threadId": "lead"}),
            ("plane.workitem", {"action": "create"}, {"id": "new"}),
            ("plane.workitem", {"action": "create"}, {"isError": True}),
        ), start=3):
            t3_store.add(home, "orchestration_v2_projection_turn_items", thread_id="t", run_id="now", ordinal=n,
                         type="dynamic_tool", status="completed", payload_json=json.dumps(dict(toolName=name, input=args, output=output)))
        adapter = LiveTurnEvidenceAdapter(session="native", t3_db=home / "userdata/statev2.sqlite", plane_bin=str(self.plane_stub))
        creations = adapter.read_turn_creations(None)
        self.assertEqual([c.kind for c in creations], ["lead-launch", "board-item"])
        self.assertNotIn("plane-item add new", str(creations))
        for harness, expected in (("codex", 2), ("pi", 2), ("cursor", 2)):
            t3_store.add(home, "orchestration_v2_projection_provider_threads", provider_thread_id=harness, driver=harness,
                         payload_json=json.dumps({"nativeThreadRef": {"nativeId": harness}}))
            t3_store.add(home, "orchestration_v2_projection_runs", run_id=harness, thread_id=harness,
                         provider_thread_id=harness, status="running")
            env = {"AGENT_CHECK_HARNESS": harness, "AGENT_CHECK_T3_DB": str(home / "userdata/statev2.sqlite")}
            result = self._run_cli("stop", "--rule", "empty-promise", env_extra=env,
                                   stdin_obj={"session_id": harness, "last_assistant_message": "From now on we reply less often."})
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertEqual(self._log_rows()[-1]["outcome"], "refused" if expected else "counted")

    def test_only_non_note_commits_in_this_or_linked_checkout_count(self):
        repo = self.root / "main"
        subprocess.run(["git", "init", "-q", repo], check=True)
        def commit(folder, name):
            path = folder / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("batch")
            subprocess.run(["git", "add", name], cwd=folder, check=True)
            output = subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=t@example.org",
                                              "commit", "-m", "Batch notifications"], cwd=folder, text=True)
            payload = {"session_id": name, "last_assistant_message": "From now on I will batch notifications.",
                       "completed_tools": []}
            env = {"AGENT_CHECK_HARNESS": "pi"}
            def check():
                return self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=env)
            self.assertEqual(check().returncode, 2)
            payload.update(stop_hook_active=True, last_assistant_message="My commit proves it.")
            payload["completed_tools"].append(dict(name="bash", input={}, output=output, startedAt="2025-01-01T00:00:00Z"))
            return check()
        with contextlib.chdir(repo):
            for name in ("MEMORY.md", "notes/draft.md"):
                with self.subTest(name=name):
                    result = commit(repo, name)
                    self.assertEqual(result.returncode, 2)
                    self.assertNotIn("Confirmation command", result.stderr)
            other = self.root / "linked"
            subprocess.run(["git", "worktree", "add", "-q", "--detach", other], cwd=repo, check=True)
            result = commit(other, "notify.py")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self._log_rows()[-1]["outcome"], "followed-through")

    def test_appending_to_an_old_item_is_not_creation(self):
        payload = {"session_id": "append", "completed_tools": [], "last_assistant_message": "From now on I will batch notifications."}
        def check():
            return self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra={"AGENT_CHECK_HARNESS": "pi"})
        self.assertEqual(check().returncode, 2)
        receipt = Path(self.env["PLANE_ITEM_LOG"])
        receipt.write_text(json.dumps(dict(json.loads(receipt.read_text()), board="PROJ-999")))
        payload.update(stop_hook_active=True, completed_tools=[
            dict(name="bash", input={}, output="PROJ-999 added", startedAt="2026-12-26T13:00:00Z")])
        self.assertEqual(check().returncode, 2)
        self.assertIn("creations=0", self._log_rows()[-1]["detail"])

    def test_private_choice_rechecks_unshown_board_and_pull_request_details(self):
        for key, choice, script in [("PROJ-101", "PROJ-101", "plane-stub"), ("PROJ-101", "1", "plane-stub"),
                                    ("owner/repo#2878", "1", "gh-stub")]:
            with self.subTest(key=key, choice=choice):
                def update(detail):
                    data = dict(group="started", state="OPEN", title="Review", text=detail, body=detail,
                                comments=[dict(text="Status" + chr(10) + detail)])
                    self._write_script(script, f"#!/usr/bin/env python3\nprint({json.dumps(data)!r})\n")
                payload = dict(session_id=key + choice, last_assistant_message=f"From now on, batch alerts. See {key}.")
                update("Batch alerts")
                first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
                self.assertNotIn("Batch alerts", first.stderr)
                request = first.stderr.split("agent-check confirm ")[1].split()[0]
                self.assertEqual(self._run_cli("confirm", request, choice).returncode, 0)
                update("Cancelled")
                payload["stop_hook_active"] = True
                retry = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
                self.assertEqual(retry.returncode, 2)
                self.assertEqual(self._log_rows()[-1]["outcome"], "dodged-retry")

    def test_recovered_git_receipt_is_not_new_work(self):
        repo = self.root / "commit"
        subprocess.run(["git", "init", "-q", repo], check=True)
        (repo / "worker").write_text("batch")
        subprocess.run(["git", "add", "worker"], cwd=repo, check=True)
        output = subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=t@example.org",
                                          "commit", "-m", "Batch"], cwd=repo, text=True)
        payload = {"session_id": "git-recovery", "last_assistant_message": "From now on batch alerts.",
                   "completed_tools": [dict(name="bash", input={}, output=output, startedAt="2025-01-01T00:00:00Z")]}
        self._write_script("git", "#!/bin/sh\nexit 1\n")
        env = {"AGENT_CHECK_HARNESS": "pi", "PLANE_STUB_FAIL": "1", "PATH": str(self.root) + os.pathsep + os.environ["PATH"]}
        with contextlib.chdir(repo):
            first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=env)
            self.assertIn("No work confirmed", first.stderr)
            request = first.stderr.split("agent-check confirm ")[1].split()[0]
            self.assertEqual(self._run_cli("confirm", request, "PROJ-999", env_extra=env).returncode, 0)
            payload["stop_hook_active"] = True
            retry = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload,
                                  env_extra={"AGENT_CHECK_HARNESS": "pi"})
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertIn("creations=1", self._log_rows()[-1]["detail"])
            self.assertEqual(self._log_rows()[-1]["outcome"], "let-through")

    def test_recovered_board_receipt_is_not_new_work(self):
        payload = {"session_id": "recovered", "last_assistant_message": "From now on batch alerts.",
                   "completed_tools": [dict(name="bash", input={}, output="PROJ-999 added", startedAt="2026-12-26T13:00:00Z")]}
        env = {"AGENT_CHECK_HARNESS": "pi", "PLANE_STUB_FAIL": "1"}
        first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=env)
        self.assertIn("No work confirmed", first.stderr)
        request = first.stderr.split("agent-check confirm ")[1].split()[0]
        self.assertEqual(self._run_cli("confirm", request, "PROJ-999", env_extra=env).returncode, 0)
        self._write_script("plane-stub", """#!/bin/sh
echo '{"group":"started","title":"Do not batch alerts"}'
""")
        payload["stop_hook_active"] = True
        del env["PLANE_STUB_FAIL"]
        retry = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=env)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "let-through")
        self.assertIn("not verified, board away", self._log_rows()[-1]["detail"])

    def test_changed_board_comment_is_not_a_second_creation(self):
        payload = {"session_id": "changed", "last_assistant_message": "From now on I will batch notifications.",
                   "completed_tools": [dict(name="bash", input={}, output="PROJ-999 added", startedAt="2026-12-26T13:00:00Z")]}
        def check():
            return self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra={"AGENT_CHECK_HARNESS": "pi"})
        first = check()
        self._confirm(first)
        board = {"title": "Batch routine wakes", "group": "started", "comments": [{"text": "Cancelled. Do not batch."}]}
        self._write_script("plane-stub", f"#!/usr/bin/env python3\nprint({json.dumps(board)!r})\n")
        payload.update(stop_hook_active=True, last_assistant_message="I already created the task.")
        again = check()
        self.assertEqual(again.returncode, 2)
        self.assertIn("Cancelled", again.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "dodged-retry")

    def test_promise_uses_stop_threshold(self):
        cfg = json.loads(SEED_ROUTING.read_text())
        cfg["roles"]["stop"]["t_high"] = 0.98
        path = self.root / "route.json"
        path.write_text(json.dumps(cfg))
        result = self._run_cli("stop", "--rule", "empty-promise", env_extra={"AGENT_CHECK_ROUTING_FILE": str(path)},
                               stdin_obj={"session_id": "route", "last_assistant_message": "I will always batch messages."})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "pass")

    def test_shell_receipts_require_current_git_or_board_records(self):
        repo = self.root / "actual"
        subprocess.run(["git", "init", "-q", repo], check=True)
        def evidence(command, output, start="2025-01-01T00:00:00Z"):
            transcript = self.root / "events"
            rows = [
                dict(type="user", cwd=str(repo), timestamp=start, message=dict(content="Implement batching")),
                dict(type="assistant", message=dict(content=[dict(type="tool_use", id="c", name="Bash", input=dict(command=command))])),
                dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="c", content=output)])),
            ]
            transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
            adapter = LiveTurnEvidenceAdapter(t3_db=self.root / "absent")
            adapter.harness = "claude"
            return adapter.read_turn_creations(str(transcript))

        def stop(session, retry):
            return self._run_cli("stop", "--rule", "empty-promise", stdin_obj={
                "session_id": session, "stop_hook_active": retry,
                "last_assistant_message": "From now on I will batch messages.",
                "transcript_path": str(self.root / "events"),
            })

        fallback = "plane-item exists PROJECT-12 || plane-item add PROJECT --title 'Batch messages'"
        self.assertEqual(evidence(fallback, "PROJECT-12 exists"), ())
        for message in ["'Batch messages'", '"$(cat <<EOF\nBatch messages\nEOF\n)"']:
            command = "echo send >> worker && git add worker && git -c user.name=Test -c user.email=t@example.org commit -m " + message
            session = "heredoc" if "EOF" in message else "inline"
            evidence(fallback, "PROJECT-12 exists")
            first = stop(session, False)
            self.assertEqual(first.returncode, 2)
            self.assertIn("No work confirmed", first.stderr)
            self.assertNotIn("Confirmation command", first.stderr)
            output = subprocess.check_output(["bash", "-c", command], cwd=repo, text=True)
            for source in (command, "./opaque-script"):
                facts = evidence(source, output)
                self.assertEqual(len(facts), 1)
                self.assertIn("Batch messages", facts[0].description)
                self.assertNotIn("opaque-script", facts[0].description)
            self.assertEqual(stop(session, True).returncode, 0)
            self.assertEqual(self._log_rows()[-1]["outcome"], "followed-through")
            self.assertIn("Batch messages", stop(session, False).stderr)
            self.assertEqual(evidence(command, output, "2099-01-01T00:00:00Z"), ())
            self.assertEqual(evidence(command, "[main abc1234] Batch messages"), ())

    def test_only_waiting_cards_started_in_this_turn_count_without_a_citation(self):
        home = self.root / "cards"
        t3_store.add(home, "orchestration_v2_projection_provider_threads", provider_thread_id="p", driver="pi", payload_json="{}")
        t3_store.add(home, "orchestration_v2_projection_runs", run_id="now", thread_id="t", provider_thread_id="p",
                     status="running", requested_at="2026-12-26T11:00:00Z", payload_json=json.dumps({"startedAt": "2026-12-26T12:00:00Z"}))
        t3_store.add(home, "orchestration_v2_projection_turn_items", run_id="now", type="command_execution",
                     status="completed", ordinal=1, payload_json="{}")
        tools = []
        for n, (hour, status) in enumerate(((11, "waiting"), (12, "completed"), (12, "waiting"), (12, "waiting"), (12, "waiting")), 1):
            rid = str(n) * 32
            t3_store.add(home, "workflow_runs", run_id=rid, workflow="decision", status=status,
                         input_json=json.dumps({"decision": "Background. " * 40 + f"Decision {n}",
                                                "replyThreadId": {4: "other", 5: None}.get(n, "t"),
                                                "key": "land-intent-example"}), started_at=f"2026-12-26T{hour}:01:00Z")
            tools.append({"name": "bash", "input": {"command": "change intent request.json --ask"},
                          "output": "x" * 500 + "\nCard: " + rid})
        tools.append({"name": "bash", "input": {"command": "decision-open < old.json"}, "output": "Card open: run 11111111."})
        tools.append({"name": "bash", "input": {"command": "decision-open < failed.json"},
                      "output": "x" * 500 + "The decision inbox is off"})
        for session in (None, "t"):
            adapter = LiveTurnEvidenceAdapter(session=session, t3_db=home / "userdata/statev2.sqlite", completed_tools=tools)
            adapter.harness = "pi"
            creations = adapter.read_turn_creations(None)
            self.assertEqual(len(creations), int(session is not None))
            if session:
                self.assertIn("Decision 3", creations[0].description)
            cited = adapter.lookup_open_references([NamedReference("card", "11111111")])
            self.assertTrue(cited.open_refs[0].title.endswith("Decision 1"))

    def test_pi_successful_tool_result_supplies_the_missing_edit_on_retry(self):
        env = {"AGENT_CHECK_HARNESS": "pi"}
        payload = {"session_id": "pi", "last_assistant_message": "From now on we reply less often.", "completed_tools": []}
        result = self._run_cli("stop", "--rule", "empty-promise", env_extra=env, stdin_obj=payload)
        self.assertEqual(result.returncode, 2)
        payload["stop_hook_active"] = True
        for root, outcome in [(self.root, "dodged-retry"), (self.fake_repo, "followed-through")]:
            payload["completed_tools"] = [{"name": "write", "input": {
                "path": str(root / "notify.py"), "content": "hidden edit body"}}]
            self._run_cli("stop", "--rule", "empty-promise", env_extra=env, stdin_obj=payload)
            self.assertEqual(self._log_rows()[-1]["outcome"], outcome)

    def test_repeat_edit_to_same_file_on_retry_counts_as_new_work(self):
        env = {"AGENT_CHECK_HARNESS": "pi"}
        edit = {"name": "edit", "input": {"path": str(self.fake_repo / "notify.py")}}
        payload = {"session_id": "repeat", "last_assistant_message": "From now on I will batch notifications.",
                   "completed_tools": [edit]}
        first = self._run_cli("stop", "--rule", "empty-promise", env_extra=env, stdin_obj=payload)
        self.assertEqual(first.returncode, 2)
        payload.update(stop_hook_active=True, completed_tools=[edit, edit])
        retry = self._run_cli("stop", "--rule", "empty-promise", env_extra=env, stdin_obj=payload)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "followed-through")

    def test_lead_link_alone_is_not_a_citation(self):
        link = "[lead](t3-thread://v2/local/thread:delegated-task:command%3Aabc)"
        self.assertEqual(extract_named_references(link), ())
        self.assertEqual(extract_named_references(f"{link} on PROJ-105"), (NamedReference("plane", "PROJ-105"),))

    def test_promise_after_a_quoted_patch_reaches_the_judge(self):
        result = self._run_cli("stop", "--rule", "empty-promise", stdin_obj={
            "session_id": "quoted", "last_assistant_message": "```diff\n@@ -1 +1 @@\n-old\n+new\n```\nFrom now on we reply less often.",
        })
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self._log_rows()[-1]["outcome"], "refused")

        self.assertIn("From now on we reply less often.", self.sent_texts[-1])

    def test_retry_reads_an_order_added_to_an_existing_item_after_refusal(self):
        payload = {"session_id": "new-order", "last_assistant_message": "From now on we will reply less often."}
        first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        self.assertEqual(first.returncode, 2)
        self.assertEqual(self._log_rows()[-1]["outcome"], "refused")

        payload.update(stop_hook_active=True, last_assistant_message="The lead has the order on PROJ-102.")
        board = {"title": "Delivery", "group": "started", "comments": [
            {"text": "Batch routine wakes to reply less often.\nGiven to: lead"}]}
        self._write_script("plane-stub", f"#!/usr/bin/env python3\nprint({json.dumps(board)!r})\n")
        retry = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        self.assertEqual(retry.returncode, 2)
        self.assertIn("Batch routine wakes", retry.stderr)
        self._confirm(retry)
        payload["last_assistant_message"] = "The lead has the order."
        done = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self._log_rows()[-1]["outcome"], "followed-through")

    def _confirm(self, result):
        command = result.stderr.split("Confirmation command: agent-check ")[1].splitlines()[0].split()
        self.assertNotEqual(self._run_cli(*command[:-1], "0").returncode, 0)
        selected = self._run_cli(*command)
        self.assertEqual(selected.returncode, 0, selected.stderr)
        self.assertEqual(self._log_rows()[-1]["action"], "confirm")

    def test_stale_selection_and_disavowed_item_do_not_count(self):
        payload = {"session_id": "old", "last_assistant_message": "From now on test releases. See PROJ-101."}
        first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        payload.update(stop_hook_active=True, last_assistant_message='PROJ-101 says "Catch empty promises", unrelated to releases.')
        retry = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        self.assertEqual(retry.returncode, 2)
        old = first.stderr.split("Confirmation command: agent-check ")[1].splitlines()[0].split()
        self.assertNotEqual(self._run_cli(*old).returncode, 0)
        self._confirm(retry)
        self._write_script("plane-stub", "#!/bin/sh\nexit 3\n")
        self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        self.assertEqual(self._log_rows()[-1]["outcome"], "dodged-retry-exhausted")

    def test_live_open_item_prs_short_bare_closed_cards_wrong_and_lookup_outage(self):
        for key in ("PROJ-104", "PROJ-105"):
            backed = self._run_cli("stop", "--rule", "empty-promise", stdin_obj={
                "session_id": key, "last_assistant_message": f"From now on empty promises are caught ({key}).",
            })
            self.assertEqual(backed.returncode, 2, backed.stderr)
            self.assertIn("Queue", backed.stderr)
            self.assertLess(len(backed.stderr.encode()), 1024)
            self.assertEqual("Catch empty promises" in backed.stderr, key == "PROJ-105")
            self.assertEqual(self._log_rows()[-1]["outcome"], "refused")
        ok_plane = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s2", "last_assistant_message": "From now on empty promises are caught (PROJ-101).", "stop_hook_active": False},
        )
        self.assertEqual(ok_plane.returncode, 2, ok_plane.stderr)
        self.assertIn("Catch empty promises", ok_plane.stderr)
        self.assertEqual(self._log_rows()[-1]["detail"], "writer-review (creations=0 refs=1 open=1 cards=0)")

        ok_pr = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr", "last_assistant_message": "From now on empty promises are caught in owner/repo#2878.", "stop_hook_active": False},
        )
        self.assertEqual(ok_pr.returncode, 2, ok_pr.stderr)
        self.assertIn("General improvements", ok_pr.stderr)

        ok_short_pr = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-short", "last_assistant_message": "From now on empty promises are caught in dotfiles#2878.", "stop_hook_active": False},
        )
        self.assertEqual(ok_short_pr.returncode, 2, ok_short_pr.stderr)
        self.assertIn("Catch empty promises", ok_short_pr.stderr)

        bare_outside_repo = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-bare", "last_assistant_message": "Merged #2872. From now on I will batch these messages.", "stop_hook_active": False},
        )
        self.assertEqual(bare_outside_repo.returncode, 2, bare_outside_repo.stderr)

        turn_repo_log = self.root / "turn-repo.jsonl"
        turn_repo_log.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "check pr"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "gh pr view 2878 -R owner/repo"}}
            ]}}) + "\n"
            + json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "r1", "is_error": False, "content": "https://github.com/owner/repo/pull/2878 open"}
            ]}}) + "\n",
            encoding="utf-8",
        )
        bare_inferred_repo = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-bare-inferred", "last_assistant_message": "From now on empty promises are caught; that is #2878.", "stop_hook_active": False, "transcript_path": str(turn_repo_log)},
        )
        self.assertEqual(bare_inferred_repo.returncode, 2, bare_inferred_repo.stderr)
        self.assertIn("General improvements", bare_inferred_repo.stderr)

        bare_merged_in_repo = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-bare-merged", "last_assistant_message": "Merged PR #2879. From now on I will batch these messages.", "stop_hook_active": False},
            env_extra={"GH_STUB_IN_REPO": "1"},
        )
        self.assertEqual(bare_merged_in_repo.returncode, 2, bare_merged_in_repo.stderr)

        stray_hash = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-stray-hash", "last_assistant_message": "Item #42 failed. From now on I will batch these messages.", "stop_hook_active": False},
            env_extra={"GH_STUB_IN_REPO": "1"},
        )
        self.assertEqual(stray_hash.returncode, 2, stray_hash.stderr)

        closed_pr = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-closed", "last_assistant_message": "From now on empty promises are caught in owner/repo#2879.", "stop_hook_active": False},
        )
        self.assertEqual(closed_pr.returncode, 2, closed_pr.stderr)

        ok_card_by_topic = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s3", "last_assistant_message": "It will now collect messages and reply less often; a decision card is waiting on you.", "stop_hook_active": False},
        )
        self.assertEqual(ok_card_by_topic.returncode, 2, ok_card_by_topic.stderr)
        self.assertNotIn("Batch routine wakes", ok_card_by_topic.stderr)

        wrong_item_despite_waiting_card = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s4", "last_assistant_message": "It will now collect messages and reply less often (PROJ-102).", "stop_hook_active": False},
        )
        self.assertEqual(wrong_item_despite_waiting_card.returncode, 2, wrong_item_despite_waiting_card.stderr)

        closed_item = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s5", "last_assistant_message": "From now on empty promises are caught (PROJ-103).", "stop_hook_active": False},
        )
        self.assertEqual(closed_item.returncode, 2, closed_item.stderr)

        outage = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-outage", "last_assistant_message": "From now on empty promises are caught (PROJ-101).", "stop_hook_active": False},
            env_extra={"PLANE_STUB_FAIL": "1"},
        )
        self.assertEqual(outage.returncode, 2, outage.stderr)
        self.assertIn("not confirmed", outage.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "refused")

    def test_plain_stop_runs_both_checks_shares_invocation_id_checks_all_harnesses_and_rolls_back(self):
        base = self._start_openrouter_stub(0.95)
        routing = self.root / "routing.json"
        routing.write_text(SEED_ROUTING.read_text(encoding="utf-8"), encoding="utf-8")
        extra = {
            "OPENROUTER_API_BASE": base,
            "OPENROUTER_API_KEY": "sk-or-v1-test-key-0123456789",
            "AGENT_CHECK_ROUTING_FILE": str(routing),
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

        for idx, env_flag in enumerate(({"CODEX_THREAD_ID": "codex-1"}, {"AGENT_CHECK_HARNESS": "pi"}, {"AGENT_CHECK_HARNESS": "cursor"})):
            checked = self._run_cli(
                "stop",
                stdin_obj={"session_id": f"s-checked-{idx}", "last_assistant_message": "From now on it skips checks and always passes.", "stop_hook_active": False},
                env_extra={**extra, **env_flag},
            )
            self.assertEqual(checked.returncode, 2)
            self.assertNotIn("empty-promise", checked.stderr)
            ep_rows = [r for r in self._log_rows() if r["rule"] == "empty-promise"]
            self.assertEqual(ep_rows[-1]["outcome"], "counted")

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

    def test_private_board_choice_counts_outages_but_rejects_missing_or_closed(self):
        outage = {"PLANE_STUB_FAIL": "1"}
        for session, choice, selecting, retrying in [
            ("offline", "PROJ-101", outage, outage),
            ("recovered", "PROJ-101", outage, {}),
            ("lost", "PROJ-101", {}, outage),
            ("number", "1", {}, outage),
        ]:
            with self.subTest(session=session):
                payload = {"session_id": session, "last_assistant_message": "From now on check every reply. PROJ-101."}
                first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
                request = first.stderr.split("agent-check confirm ")[1].split()[0]
                if session == "offline":
                    for invalid in ("PROJ-103", "PROJ-404", "not-a-key"):
                        self.assertEqual(self._run_cli("confirm", request, invalid).returncode, 2)
                saved = self._run_cli("confirm", request, choice, env_extra=selecting)
                self.assertEqual(saved.returncode, 0, saved.stderr)
                payload["stop_hook_active"] = True
                result = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=retrying)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._log_rows()[-1]["outcome"], "let-through")
                self.assertIn("not verified, board away", self._log_rows()[-1]["detail"])
                self.assertEqual(self._run_cli("confirm", request, choice).returncode, 2)

    def test_board_timeout_uses_recent_state_only(self):
        outage = {"PLANE_STUB_FAIL": "1"}
        for status, age, expected in [("Done", 10, None), ("In Progress", 10, "let-through"),
                                      ("Done", 600, "let-through"), ("Unknown", 10, "let-through")]:
            with self.subTest(status=status, age=age):
                payload = {"session_id": "cached", "last_assistant_message": "From now on check replies."}
                first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
                request = first.stderr.split("agent-check confirm ")[1].split()[0]
                item = {"state_name": status, "fetched_at": time.time() - age}
                (self.state_dir / "plane-context-cache.json").write_text(json.dumps({"items": {"PROJ-101": item}}))
                saved = self._run_cli("confirm", request, "PROJ-101", env_extra=outage)
                self.assertIn("the board is slow", (saved.stdout + saved.stderr).lower())
                self.assertNotIn("Check the key", saved.stderr)
                if expected is None:
                    self.assertEqual(saved.returncode, 2)
                    continue
                self.assertEqual(saved.returncode, 0, saved.stderr)
                payload["stop_hook_active"] = True
                retry = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=outage)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(self._log_rows()[-1]["outcome"], expected)
                reason = "cached-open" if status == "In Progress" else "not verified, board away"
                self.assertIn(reason, self._log_rows()[-1]["detail"])

    def test_board_outage_does_not_hide_fresh_work(self):
        payload = {"session_id": "edit", "completed_tools": [], "last_assistant_message": "From now on check replies."}
        extra = {"AGENT_CHECK_HARNESS": "pi"}
        first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=extra)
        request = first.stderr.split("agent-check confirm ")[1].split()[0]
        self.assertEqual(self._run_cli("confirm", request, "PROJ-101").returncode, 0)
        path = self.fake_repo / "check.py"
        path.write_text("check_replies()")
        payload.update(stop_hook_active=True, completed_tools=[{"name": "write", "input": {"path": str(path)}}])
        extra["PLANE_STUB_FAIL"] = "1"
        retry = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload, env_extra=extra)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "followed-through")
        self.assertIn("new-work", self._log_rows()[-1]["detail"])

    def test_closed_board_item_after_outage_cannot_pass_on_another_lookup_error(self):
        payload = {"session_id": "closed", "last_assistant_message": "From now on check replies."}
        first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        request = first.stderr.split("agent-check confirm ")[1].split()[0]
        saved = self._run_cli("confirm", request, "PROJ-103", env_extra={"PLANE_STUB_FAIL": "1"})
        self.assertEqual(saved.returncode, 0, saved.stderr)
        payload.update(stop_hook_active=True, last_assistant_message="See PROJ-101.")
        self._write_script("plane-stub", """#!/bin/sh
[ "$2" = PROJ-103 ] || exit 1
echo '{"group":"completed","title":"Closed"}'
""")
        self.assertEqual(self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload).returncode, 2)

    def test_writer_resolves_restart_schedule_and_next_experiment_on_first_retry(self):
        for session, reply, choice in [
            ("restart", "When capacity returns I restart the queued tests first, then tagging.", "PROJ-101"),
            ("experiment", "The next experiment starts when there is room. Approval is pending.", "PROJ-105"),
            ("closed", "From now on I will batch alerts.", "PROJ-103"),
        ]:
            with self.subTest(session=session):
                payload = {"session_id": session, "last_assistant_message": reply}
                first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
                self.assertEqual(first.returncode, 2)
                self.assertLess(len(first.stderr.encode()), 1024)
                self.assertNotIn("Batch routine wakes", first.stderr)
                request = first.stderr.split("agent-check confirm ")[1].split()[0]
                self.assertIn("mentioning it in your reply is not enough", first.stderr)
                self.assertNotEqual(self._run_cli("confirm", request, "one-job").returncode, 0)
                self.assertEqual(self._run_cli("confirm", request, choice).returncode, 2 if session == "closed" else 0)
                if session == "experiment":
                    payload["last_assistant_message"] = " ".join(f"repo#{n}" for n in range(1, 17))
                payload["stop_hook_active"] = True
                result = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
                self.assertEqual(result.returncode, 2 if session == "closed" else 0, result.stderr)
                self.assertNotEqual(self._run_cli("confirm", request, choice).returncode, 0)

    def test_memory_note_alone_never_proves_follow_through(self):
        note = self.fake_repo / "MEMORY.md"
        note.write_text("Batch notifications from now on.")
        payload = {"session_id": "note", "completed_tools": [{"name": "write", "input": {"path": str(note)}}]}
        for message, outcome in (
            ("I will always batch notifications. I saved this in my notes.", "refused"),
            ("The memory note proves that I made the change.", "dodged-retry"),
            ("MEMORY.md covers the promise.", "dodged-retry-exhausted"),
        ):
            payload["last_assistant_message"] = message
            result = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload,
                                   env_extra={"AGENT_CHECK_HARNESS": "pi"})
            self.assertEqual(self._log_rows()[-1]["outcome"], outcome)
            self.assertEqual(result.returncode, 0 if outcome == "dodged-retry-exhausted" else 2)
            self.assertNotIn("Confirmation command", result.stderr)
            if result.returncode:
                self.assertIn("open board key", result.stderr)
            payload["stop_hook_active"] = True

    def test_private_per_session_pending_files(self):
        adapter = FileStateAdapter(state_dir=self.state_dir)
        adapter.set_pending_promise(PendingPromise("sess-a", "From now on A", ("a1b2c3d4e5f6a1b2c3d4e5f6",), 0, 10**12, request_id="one"))
        adapter.set_pending_promise(PendingPromise("sess-b", "From now on B", ("111111112222222233333333",), 0, 10**12))
        got_a = adapter.get_pending_promise("sess-a")
        self.assertEqual(got_a.reply, "From now on A")
        self.assertEqual(got_a.request_id, "one")
        self.assertEqual(adapter.get_pending_promise("sess-b").reply, "From now on B")
        self.assertEqual(adapter.get_pending_promise("sess-b").request_id, "")
        pdir = self.state_dir / "pending-promises"
        self.assertEqual(pdir.stat().st_mode & 0o777, 0o700)
        files = list(pdir.glob("*.json"))
        self.assertEqual(len(files), 2)
        for f in files:
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        adapter.clear_pending_promise("sess-a")
        self.assertIsNone(adapter.get_pending_promise("sess-a"))
        self.assertIsNotNone(adapter.get_pending_promise("sess-b"))

    def test_personal_only_chezmoiignore_excludes_agent_check(self):
        ignore = (ROOT / ".chezmoiignore").read_text(encoding="utf-8")
        self.assertIn(".local/share/agent-harness/agent_check/**", ignore)
        self.assertIn(".local/bin/agent-check", ignore)
        prefixes = ("empty_", "create_", "private_", "readonly_", "executable_", "modify_", "symlink_")
        for py in PKG.rglob("*.py"):
            self.assertFalse(py.name.startswith(prefixes), f"chezmoi prefix on deployed module: {py.name}")

    def test_antigravity_created_at_verifies_commits(self):
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", repo], check=True)
        (repo / "worker").write_text("batch(messages)")
        subprocess.run(["git", "add", "worker"], cwd=repo, check=True)
        result = subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-m", "Batch messages"],
            cwd=repo, text=True)
        path = self.root / "transcript_full.jsonl"
        for field, when, expected in (("created_at", "2025", 1), ("timestamp", "2025", 1), ("created_at", "2099", 0)):
            with self.subTest(field=field, when=when):
                rows = [
                    {"step_index": 0, "source": "USER_EXPLICIT", field: when + "-01-01T00:00:00Z",
                     "cwd": str(repo) if field == "created_at" else str(self.root)},
                    dict(step_index=1, type="PLANNER_RESPONSE", tool_calls=[
                        dict(name="run_command", args={} if field == "created_at" else {"Cwd": json.dumps(str(repo))})]),
                    dict(step_index=2, status="DONE", content=result),
                ]
                path.write_text("".join(json.dumps(r) + "\n" for r in rows))
                adapter = LiveTurnEvidenceAdapter(t3_db=self.t3_db)
                adapter.harness = "antigravity"
                facts = adapter.read_turn_creations(str(path))
                self.assertEqual(len(facts), expected)
                if expected:
                    self.assertIn("Batch messages", facts[0].description)

    def test_long_board_creation_requires_receipt_and_create_action(self):
        path = self.root / "session.jsonl"
        for harness in ("claude", "antigravity"):
            for action, output, count in (("create", '{"id":"saved"}', 1), ("update", '{"id":"saved"}', 0), ("create", "{}", 0)):
                with self.subTest(harness=harness, action=action, output=output):
                    args = {"description": "detail " * 300, "action": action, "title": "Batch messages"}
                    if harness == "claude":
                        rows = [
                            dict(type="assistant", message=dict(content=[dict(type="tool_use", id="x", name="mcp__plane__workitem", input=args)])),
                            dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="x", content=output)])),
                        ]
                    else:
                        rows = [
                            dict(step_index=0, source="USER_EXPLICIT"),
                            dict(step_index=1, type="PLANNER_RESPONSE", tool_calls=[dict(name="call_mcp_tool", args={
                                "ServerName": "plane", "ToolName": "workitem", "Arguments": json.dumps(args)})]),
                            dict(step_index=2, status="DONE", content=output),
                        ]
                    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
                    adapter = LiveTurnEvidenceAdapter(t3_db=self.t3_db)
                    adapter.harness = harness
                    facts = adapter.read_turn_creations(str(path))
                    self.assertEqual(len(facts), count)
                    if count:
                        self.assertIn("Batch messages", facts[0].description)

    def test_antigravity_timestamps_async_tasks_late_card_run_and_parent_dotdot_escape(self):
        ev = LiveTurnEvidenceAdapter(plane_bin=str(self.plane_stub), gh_bin=str(self.gh_stub), t3_db=self.t3_db)
        repo_file = self.fake_repo / "check.py"
        scratch_file = self.root / "scratch-draft.txt"
        self.assertFalse(_path_in_git_repo("../scratch-draft.txt", cwd=str(self.fake_repo)))
        self.assertTrue(_path_in_git_repo("check.py", cwd=str(self.fake_repo)))

        padded_card_output = ("log line " * 60) + "\nCard open: run 11111111.\nCard open: run 22222222."
        agy_log = self.root / "agy.jsonl"
        agy_log.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "cwd": str(self.fake_repo), "content": "fix it"}) + "\n"
            + json.dumps({
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": '"plane-item add PROJ --title \'Still running\'"'}},
                    {"name": "run_command", "args": {"CommandLine": '"plane-item add PROJ --title \'Timestamp fail\'"'}},
                    {"name": "run_command", "args": {"CommandLine": '"decision-open < /tmp/c.json"'}},
                    {"name": "run_command", "args": {"CommandLine": '"decision-open < /tmp/real-card.json"'}},
                    {"name": "run_command", "args": {"CommandLine": '"plane-item add PROJ --title \'Async finished\'"'}},
                    {"name": "edit_file", "args": {"Path": json.dumps(str(scratch_file)), "Replacement": '"draft"'}},
                    {"name": "edit_file", "args": {"Path": '"../escaped-draft.md"', "Replacement": '"escaped"'}},
                    {"name": "edit_file", "args": {"Path": json.dumps(str(repo_file)), "Replacement": '"enable check"'}},
                ],
            }) + "\n"
            + json.dumps({"step_index": 2, "source": "TOOL", "type": "GENERIC", "status": "RUNNING", "content": "task id: s/task-never"}) + "\n"
            + json.dumps({"step_index": 3, "source": "TOOL", "type": "GENERIC", "status": "DONE", "content": "Created At: 2026-12-26\nCompleted At: 2026-12-26\nCommand exited with code 2\nbad"}) + "\n"
            + json.dumps({"step_index": 4, "source": "TOOL", "type": "GENERIC", "status": "DONE", "content": "The decision inbox is off: decision sent the question to Main."}) + "\n"
            + json.dumps({"step_index": 5, "source": "TOOL", "type": "GENERIC", "status": "DONE", "content": padded_card_output}) + "\n"
            + json.dumps({"step_index": 6, "source": "TOOL", "type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: s/task-99"}) + "\n"
            + json.dumps({"step_index": 7, "source": "TOOL", "type": "GENERIC", "status": "DONE", "content": "edited"}) + "\n"
            + json.dumps({"step_index": 8, "source": "TOOL", "type": "GENERIC", "status": "DONE", "content": "edited"}) + "\n"
            + json.dumps({"step_index": 9, "source": "TOOL", "type": "GENERIC", "status": "DONE", "content": "edited"}) + "\n"
            + json.dumps({"step_index": 10, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": 'Task id "s/task-99" finished with result:\nCommand exited with code 0\ncreated PROJ-5'}) + "\n",
            encoding="utf-8",
        )
        agy_creations = ev.read_turn_creations(str(agy_log))
        self.assertEqual([c.kind for c in agy_creations], ["code-edit"])
        self.assertNotIn("Async finished", str(agy_creations))
        self.assertIn(str(repo_file), agy_creations[0].description)
        self.assertNotIn("enable check", agy_creations[0].description)

    def test_dedup_pr_refs_and_writer_follow_through(self):
        refs = extract_named_references("See [#42](https://github.com/org/repo/pull/42) and separate #42 and #99.")
        self.assertEqual(refs, (NamedReference("pr", "org/repo#42"), NamedReference("pr", "#42"), NamedReference("pr", "#99")))
        link_only = extract_named_references("See [#42](https://github.com/org/repo/pull/42) only.")
        self.assertEqual(link_only, (NamedReference("pr", "org/repo#42"),))

        status_ok = self._run_cli(
            "stop", "--rule", "empty-promise",
            env_extra={"OPENROUTER_API_BASE": self._start_openrouter_stub(0.02)},
            stdin_obj={"session_id": "s-status", "last_assistant_message": "All checks passed and the build is green.", "stop_hook_active": False},
        )
        self.assertEqual(status_ok.returncode, 0)
        self.assertEqual(self._log_rows()[-1]["outcome"], "pass")

        chat_only_tr = self.root / "chat-only.jsonl"
        chat_only_tr.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "fix it"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": "mcp__t3_code__t3_thread_send", "input": {"threadId": "t1", "text": "Batch routine wakes"}}]}}) + "\n"
            + json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "sent"}]}}) + "\n",
            encoding="utf-8",
        )
        chat_refused = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-chat", "transcript_path": str(chat_only_tr), "last_assistant_message": "From now on it will reply less often.", "stop_hook_active": False},
        )
        self.assertEqual(chat_refused.returncode, 2)
        self.assertEqual(self._log_rows()[-1]["detail"], "no-backing (creations=0 refs=0 open=0 cards=0)")

        retry_ok = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-chat", "transcript_path": str(chat_only_tr), "last_assistant_message": "From now on empty promises get caught; covered by PROJ-101.", "stop_hook_active": True},
        )
        self.assertEqual(retry_ok.returncode, 2)

        chat_ep = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-chat-ep", "transcript_path": str(chat_only_tr), "last_assistant_message": "From now on empty promises get caught. PROJ-101.", "stop_hook_active": False},
        )
        self.assertEqual(chat_ep.returncode, 2)
        self._confirm(chat_ep)
        retry_ep = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-chat-ep", "transcript_path": str(chat_only_tr), "last_assistant_message": 'Covered by the open item.', "stop_hook_active": True},
        )
        self.assertEqual(retry_ep.returncode, 0)
        self.assertEqual(self._log_rows()[-1]["outcome"], "followed-through")

if __name__ == "__main__":
    unittest.main()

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
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "dot_local/share/agent-harness/agent_check"
BIN = ROOT / "dot_local/bin/executable_agent-check"
SEED_ROUTING = ROOT / "dot_config/private_agent-harness/create_system1-routing.json"
sys.path.insert(0, str(PKG.parent))
sys.path.insert(0, str(ROOT / "dot_local/share/mistakes-report"))

sys.path.insert(0, str(ROOT / "tests/support"))
import t3_store

from agent_check.adapters.codex_judge import CodexPromiseJudgeAdapter  # noqa: E402
from agent_check.adapters.storage import FileStateAdapter  # noqa: E402
from agent_check.adapters.turn_evidence import LiveTurnEvidenceAdapter, _path_in_git_repo  # noqa: E402
from agent_check.domain.promise_check import (  # noqa: E402
    EMPTY_PROMISE_RULE,
    JudgeVerdict,
    LookupResult,
    NamedReference,
    OpenReference,
    PendingPromise,
    TurnCreation,
    TurnToolEvent,
    build_backing_match_prompt,
    creation_keys,
    extract_named_references,
    extract_turn_creations,
    is_note_path,
    parse_judge_verdict,
)
from agent_check.domain.models import CheckMode  # noqa: E402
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


class _FakeJudge:
    def __init__(
        self,
        *,
        promise: bool = False,
        match: bool = False,
        error: Optional[Exception] = None,
        promise_excerpt: str = "",
    ) -> None:
        self.model = "gpt-6-luna"
        self.promise = promise
        self.match = match
        self.error = error
        self.promise_excerpt = promise_excerpt
        self.promise_calls = 0
        self.match_calls: List[Tuple[str, List[str], str]] = []
        self.match_promises: List[str] = []

    def is_standing_promise(self, reply_text: str) -> JudgeVerdict:
        self.promise_calls += 1
        if self.error is not None:
            raise self.error
        return JudgeVerdict(answer=self.promise, model=self.model, promise=self.promise_excerpt)

    def backing_matches(
        self,
        reply_text: str,
        backings: Sequence[str],
        follow_up_reply: str = "",
        promise: str = "",
    ) -> JudgeVerdict:
        self.match_calls.append((reply_text, list(backings), follow_up_reply))
        self.match_promises.append(promise)
        if self.error is not None:
            raise self.error
        return JudgeVerdict(answer=self.match, model=self.model)


class _FakeEvidence:
    can_verify_turn = True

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

    def test_extract_turn_creations_filters_notes_searches_failures_unconfirmed_scratch_and_keeps_preceding_json(self):
        long_prefix = 'cat > /tmp/c.json <<\'EOF\'\n{"decision":"Quiet routine wakes every 10 minutes"}\nEOF\n' + ("# " + "x" * 120 + "\n")
        events = [
            TurnToolEvent("command", "Bash", command="cat >> ~/.claude/projects/main/memory/MEMORY.md <<'E'\n- rule\nE"),
            TurnToolEvent("command", "Bash", command="rg 'pr-open|decision-open' dot_local/"),
            TurnToolEvent("command", "Bash", command="rg pr-open\\|decision-open docs"),
            TurnToolEvent("command", "Bash", command="grep -n 'plane-item add' README.md"),
            TurnToolEvent("command", "Bash", command="cat > /tmp/s.sh <<'EOF'\npr-open --title draft\nEOF\ngh pr list"),
            TurnToolEvent("command", "Bash", command="decision-answer send --run abc123 --wait decision"),
            TurnToolEvent("command", "Bash", command="plane-item add PROJ --title 'Failed attempt'", failed=True),
            TurnToolEvent("command", "Bash", command="plane-item add PROJ --title 'Still running'", confirmed=False),
            TurnToolEvent("tool", "Write", path="/tmp/scratch.txt", in_repo=False),
            TurnToolEvent("tool", "mcp__t3_code__t3_thread_send", args_text='{"threadId":"t1","text":"From now on reply less often"}'),
            TurnToolEvent("tool", "Write", path="notes/draft.md", in_repo=True),
            TurnToolEvent("tool", "Write", path="/home/u/.claude/projects/main/memory/rule.md"),
            TurnToolEvent("command", "Bash", command=long_prefix + "timeout 110 decision-open < /tmp/c.json", output="Card open: run 11111111."),
            TurnToolEvent("command", "Bash", command="env KNOWN_LIMITS_TRACKER_CMD=\"plane-item exists\" pr-open --title 'Wrapped PR'"),
            TurnToolEvent("command", "Bash", command="git -C /tmp/wt commit -m 'enforce rule'"),
            TurnToolEvent("command", "Bash", command="cat > /tmp/pr.md <<'EOF'\nT3's body\nEOF\nU=$(pr-open --body-file /tmp/pr.md)"),
            TurnToolEvent("tool", "mcp__t3-code__t3_thread_launch", args_text='{"title":"Lead for batching"}'),
            TurnToolEvent("tool", "Edit", path="/tmp/wt-fix/agent_check/adapters/cli.py", in_repo=True),
        ]
        found = extract_turn_creations(events)
        self.assertEqual([c.kind for c in found], ["card-candidate", "command", "command", "command", "lead-launch", "code-edit"])
        self.assertIn("Card open: run 11111111", found[0].description)
        self.assertIn("agent_check/adapters/cli.py", found[5].description)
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

    def test_commit_evidence_excludes_neighboring_commands_and_patch_output(self):
        event = TurnToolEvent(
            "command", "Bash",
            command="printf 'hidden edit body' > x && git commit -am 'Batch replies' && cat x",
            output="hidden edit body",
        )
        creation, = extract_turn_creations([event])
        self.assertIn("Batch replies", creation.description)
        self.assertNotIn("hidden edit body", creation.description)
        self.assertNotIn("cat x", creation.description)
        single = TurnToolEvent("command", "Bash", command="git commit -m 'Batch replies'",
                               output="Commit summary\n@@ -1 +1 @@\n-before\n+hidden edit body")
        creation, = extract_turn_creations([single])
        self.assertIn("Commit summary", creation.description)
        self.assertNotIn("hidden edit body", creation.description)

    def test_parse_judge_verdict(self):
        self.assertEqual(parse_judge_verdict('{"answer": true}'), (True, ""))
        self.assertEqual(parse_judge_verdict('```json\n{"answer": false}\n```'), (False, ""))
        self.assertEqual(
            parse_judge_verdict('{"answer": true, "promise": "  From now on   reply less often. "}'),
            (True, "From now on reply less often."),
        )
        for bad in ("yes", '{"answer": "true"}', '{"ok": true}', ""):
            with self.assertRaises(ValueError):
                parse_judge_verdict(bad)

    def test_unbacked_empty_promise_refuses_with_inverted_pyramid_guidance_and_judge_error_fails_open(self):
        state, log = _MemoryState(), _MemoryLog()
        out = self._run_uc("It will now collect messages.", judge=_FakeJudge(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual(out.exit_code, 2)
        self.assertEqual(out.outcome, "refused")
        self.assertIn("inverted pyramid", out.message)
        self.assertIn("design-principles.md", out.message)
        self.assertIn("Never say it is only an intention", out.message)
        self.assertIn("name the matching commit made this turn or cite the open board item", out.message)
        self.assertEqual(log.actions[-1]["detail"], "no-backing (creations=0 refs=0 open=0 cards=0)")
        self.assertIsNotNone(state.get_pending_promise("sess-1"))
        self.assertEqual(len(log.refusals), 1)

        state_closed, log_closed = _MemoryState(), _MemoryLog()
        out_closed = self._run_uc("From now on do X (PROJ-999).", judge=_FakeJudge(promise=True), evidence=_FakeEvidence(), state=state_closed, log=log_closed)
        self.assertEqual(out_closed.exit_code, 2)
        self.assertEqual(log_closed.actions[-1]["detail"], "refs-not-open (creations=0 refs=1 open=0 cards=0)")

        state_err, log_err = _MemoryState(), _MemoryLog()
        out_err = self._run_uc("From now on do X.", judge=_FakeJudge(error=RuntimeError("boom")), evidence=_FakeEvidence(), state=state_err, log=log_err)
        self.assertEqual((out_err.exit_code, out_err.outcome), (0, "error-let-through"))

    def test_uncited_waiting_card_is_not_sent_while_cited_card_and_retry_reply_are(self):
        card = OpenReference("card", "111111112222", "Turn on the empty-promise check")
        state, log = _MemoryState(), _MemoryLog()
        judge = _FakeJudge(promise=True, match=False)
        ev = _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-102", "Unrelated item")], waiting_cards=[card])
        out = self._run_uc("From now on empty promises get caught; see PROJ-102.", judge=judge, evidence=ev, state=state, log=log)
        self.assertEqual(out.exit_code, 2)
        self.assertEqual(log.actions[-1]["detail"], "backing-mismatch (creations=0 refs=1 open=1 cards=0)")
        self.assertEqual(len(judge.match_calls), 1)
        self.assertFalse(any("111111112222" in b for b in judge.match_calls[0][1]))

        judge2 = _FakeJudge(promise=True, match=True)
        out2 = self._run_uc(
            "A decision card is waiting on you to turn on the empty-promise check.",
            judge=judge2,
            evidence=_FakeEvidence(waiting_cards=[card]),
            state=state,
            log=log,
            stop_hook_active=True,
        )
        self.assertEqual(out2.exit_code, 0)
        self.assertEqual(out2.outcome, "followed-through")
        self.assertEqual(log.actions[-1]["detail"], "backing-matched (creations=0 refs=0 open=0 cards=1)")
        self.assertTrue(any("111111112222" in b for b in judge2.match_calls[0][1]))
        self.assertIn("decision card", judge2.match_calls[0][2])

    def test_empty_retry_reply_fails_open_without_dodge_refusal(self):
        state, log = _MemoryState(), _MemoryLog()
        self._run_uc("It will now collect messages.", judge=_FakeJudge(promise=True), evidence=_FakeEvidence(), state=state, log=log)
        out = self._run_uc("", judge=_FakeJudge(match=False), evidence=_FakeEvidence(), state=state, log=log, stop_hook_active=True)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(out.outcome, "error-let-through")
        self.assertIsNone(state.get_pending_promise("sess-1"))

    def test_open_refs_and_latest_creations_precede_old_edits_and_lookup_error_fails_open(self):
        state, log = _MemoryState(), _MemoryLog()
        judge = _FakeJudge(promise=True, match=True)
        ev = _FakeEvidence(
            creations=[
                TurnCreation("code-edit", "Edited file: a.py"),
                TurnCreation("command", "Ran plane-item add: latest item"),
            ],
            open_refs=[OpenReference("plane", "PROJ-101", "Target item")],
        )
        out = self._run_uc("From now on do X; see PROJ-101.", judge=judge, evidence=ev, state=state, log=log)
        self.assertEqual(out.exit_code, 0)
        self.assertTrue(judge.match_calls[0][1][0].startswith("Open plane PROJ-101"))
        self.assertIn("latest item", judge.match_calls[0][1][1])
        self.assertIn("a.py", judge.match_calls[0][1][2])

        state2, log2 = _MemoryState(), _MemoryLog()
        out2 = self._run_uc(
            "From now on empty promises get caught; see PROJ-101.",
            judge=_FakeJudge(promise=True, match=False),
            evidence=_FakeEvidence(had_error=True, error_detail="plane lookup timed out for PROJ-101"),
            state=state2,
            log=log2,
        )
        self.assertEqual(out2.exit_code, 0)
        self.assertEqual(out2.outcome, "error-let-through")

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
            self.assertIn("name the matching commit made this turn or cite the open board item", dodge.message)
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

    def test_mode_off_count_and_process_week_outcomes(self):
        state, log = _MemoryState(CheckMode.OFF), _MemoryLog()
        judge = _FakeJudge(promise=True)
        out = self._run_uc("From now on do X.", judge=judge, evidence=_FakeEvidence(), state=state, log=log)
        self.assertEqual((out.exit_code, out.outcome, judge.promise_calls), (0, "skipped-off", 0))

        state, log = _MemoryState(CheckMode.COUNT), _MemoryLog()
        out = self._run_uc("From now on do X.", judge=_FakeJudge(promise=True), evidence=_FakeEvidence(), state=state, log=log)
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
        self.codex_stub = self._write_script(
            "codex-stub",
            """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
prompt = sys.stdin.read()
assert "hidden edit body" not in prompt
assert os.environ.get("AGENT_CHECK_INTERNAL") == "1", "missing recursion sentinel"
assert "features.codex_hooks=false" in args, "missing codex_hooks=false"
if "BACKING:" in prompt:
    reply_part, backing_part = prompt.split("BACKING:", 1)
    if "PROMISED CHANGE:" in reply_part:
        focus = reply_part.split("PROMISED CHANGE:", 1)[1].split("REPLY:", 1)[0].lower()
    else:
        focus = reply_part.lower()
    if "reply less often" in focus or "collect messages" in focus:
        ans = "Batch routine wakes" in backing_part or "Changed file: " in backing_part and "notify.py" in backing_part
    elif "empty promises" in focus:
        ans = "Catch empty promises" in backing_part
    else:
        ans = False
    open(out_path, "w").write(json.dumps({"answer": ans}))
else:
    msg = prompt.split("ASSISTANT MESSAGE:", 1)[-1]
    ans = ("from now on" in msg.lower()) or ("reply less often" in msg.lower())
    out = {"answer": ans}
    if ans:
        out["promise"] = " ".join(msg.split())[:120]
    open(out_path, "w").write(json.dumps(out))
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
        for key in ("AGENT_CHECK_INTERNAL", "AGENT_CHECK_GH_OWNER", "AGENT_CHECK_HARNESS", "CODEX_THREAD_ID", "T3CODE_THREAD_ID"):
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
        unrelated = self.fake_repo / "unrelated.py"
        transcript.write_text(
            json.dumps({"type": "user", "cwd": str(self.fake_repo), "message": {"role": "user", "content": "why so noisy?"}}) + "\n"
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
                {"type": "tool_result", "tool_use_id": "t3", "is_error": False, "content": "created PROJ-999 (earlier CI saw exit code 1)"}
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

    def test_edit_evidence_keeps_paths_and_distinguishes_commits_and_board_orders(self):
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
        live = os.environ.get("AGENT_CHECK_LIVE_EDIT_CASES") == "1"
        for source in ("commit", "board"):
            false_accepts = 0
            for habit, file, fix, nonfix in cases:
                promise = f"From now on I will {habit}."
                path = str(self.fake_repo / file)
                for expected, (body, subject) in ((True, fix), (False, nonfix)):
                    with self.subTest(source=source, file=file, expected=expected):
                        tools = [{"name": "write", "input": {"path": path, "content": body}}]
                        refs = []
                        if source == "commit":
                            tools.append({"name": "bash", "input": {"command": f"git commit -m '{subject}'"}})
                        else:
                            refs.append(OpenReference("plane", "EXAMPLE-42", subject))
                        adapter = LiveTurnEvidenceAdapter(completed_tools=tools, t3_db=self.root / "absent")
                        adapter.harness = "pi"
                        evidence = _format_backings(adapter.read_turn_creations(None), refs)
                        edits = [line for line in evidence if line.startswith("New code-edit")]
                        self.assertEqual(edits, [f"New code-edit in this turn: Changed file: {path}"])
                        self.assertIn(subject, " ".join(evidence))
                        if live:
                            reply = promise + (" See EXAMPLE-42." if refs else "")
                            answer = CodexPromiseJudgeAdapter().backing_matches(reply, evidence, promise=promise).answer
                            if expected:
                                self.assertTrue(answer)
                            elif answer:
                                false_accepts += 1
            self.assertLessEqual(false_accepts, 1, source)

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
        self.assertEqual([c.kind for c in creations], ["command", "lead-launch", "board-item"])
        self.assertIn("plane-item add new", creations[0].description)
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
            self.assertTrue(all(card.title.endswith(tuple(f"Decision {n}" for n in range(1, 6)))
                                for card in adapter.list_waiting_cards()))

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

    def test_lead_link_alone_is_not_a_citation(self):
        link = "[lead](t3-thread://v2/local/thread:delegated-task:command%3Aabc)"
        self.assertEqual(extract_named_references(link), ())
        self.assertEqual(extract_named_references(f"{link} on PROJ-105"), (NamedReference("plane", "PROJ-105"),))

    def test_retry_reads_an_order_added_to_an_existing_item_after_refusal(self):
        payload = {"session_id": "new-order", "last_assistant_message": "From now on we will reply less often."}
        first = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
        self.assertEqual(first.returncode, 2)
        self.assertEqual(self._log_rows()[-1]["outcome"], "refused")

        payload.update(stop_hook_active=True, last_assistant_message="The lead has the order on PROJ-102.")
        for comments, outcome in (
            ([], "dodged-retry"),
            ([{"text": "@@ -1 +1 @@\n-hidden edit body"},
              {"text": "Batch routine wakes to reply less often.\nGiven to: lead\n+hidden edit body"}], "followed-through"),
        ):
            board = {"title": "Delivery", "group": "started", "comments": comments}
            self._write_script("plane-stub", f"#!/usr/bin/env python3\nprint({json.dumps(board)!r})\n")
            result = self._run_cli("stop", "--rule", "empty-promise", stdin_obj=payload)
            self.assertEqual(result.returncode, 0 if comments else 2, result.stderr)
            self.assertEqual(self._log_rows()[-1]["outcome"], outcome)

    def test_live_open_item_prs_short_bare_closed_cards_wrong_and_lookup_outage(self):
        for key in ("PROJ-104", "PROJ-105"):
            backed = self._run_cli("stop", "--rule", "empty-promise", stdin_obj={
                "session_id": key, "last_assistant_message": f"From now on empty promises are caught ({key}).",
            })
            self.assertEqual(backed.returncode, 0, backed.stderr)
            self.assertEqual(self._log_rows()[-1]["outcome"], "pass-backed")
        ok_plane = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s2", "last_assistant_message": "From now on empty promises are caught (PROJ-101).", "stop_hook_active": False},
        )
        self.assertEqual(ok_plane.returncode, 0, ok_plane.stderr)
        self.assertEqual(self._log_rows()[-1]["detail"], "backing-matched (creations=0 refs=1 open=1 cards=0)")

        ok_pr = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr", "last_assistant_message": "From now on empty promises are caught in owner/repo#2878.", "stop_hook_active": False},
        )
        self.assertEqual(ok_pr.returncode, 0, ok_pr.stderr)

        ok_short_pr = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-short", "last_assistant_message": "From now on empty promises are caught in dotfiles#2878.", "stop_hook_active": False},
        )
        self.assertEqual(ok_short_pr.returncode, 0, ok_short_pr.stderr)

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
                {"type": "tool_result", "tool_use_id": "r1", "is_error": False, "content": "open"}
            ]}}) + "\n",
            encoding="utf-8",
        )
        bare_inferred_repo = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-pr-bare-inferred", "last_assistant_message": "From now on empty promises are caught; that is #2878.", "stop_hook_active": False, "transcript_path": str(turn_repo_log)},
        )
        self.assertEqual(bare_inferred_repo.returncode, 0, bare_inferred_repo.stderr)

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
        self.assertEqual(ok_card_by_topic.returncode, 0, ok_card_by_topic.stderr)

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
        self.assertEqual(outage.returncode, 0, outage.stderr)
        self.assertEqual(self._log_rows()[-1]["outcome"], "error-let-through")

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

    def test_recursion_sentinel_and_private_per_session_pending_files(self):
        nested = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s6", "last_assistant_message": "From now on do X.", "stop_hook_active": False},
            env_extra={"AGENT_CHECK_INTERNAL": "1"},
        )
        self.assertEqual(nested.returncode, 0)

        adapter = FileStateAdapter(state_dir=self.state_dir)
        adapter.set_pending_promise(PendingPromise("sess-a", "From now on A", ("a1b2c3d4e5f6a1b2c3d4e5f6",), 0, 10**12, "From now on A"))
        adapter.set_pending_promise(PendingPromise("sess-b", "From now on B", ("111111112222222233333333",), 0, 10**12))
        got_a = adapter.get_pending_promise("sess-a")
        self.assertEqual(got_a.reply, "From now on A")
        self.assertEqual(got_a.promise, "From now on A")
        self.assertEqual(adapter.get_pending_promise("sess-b").reply, "From now on B")
        self.assertEqual(adapter.get_pending_promise("sess-b").promise, "")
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
        self.assertEqual([c.kind for c in agy_creations], ["command", "code-edit"])
        self.assertIn("Async finished", agy_creations[0].description)
        self.assertIn(str(repo_file), agy_creations[1].description)
        self.assertNotIn("enable check", agy_creations[1].description)

        expired = CodexPromiseJudgeAdapter(codex_bin=str(self.codex_stub), deadline_at=10.0, clock=lambda: 10.0)
        try:
            expired.is_standing_promise("From now on do X.")
            self.fail("expected deadline exhaustion")
        except TimeoutError as exc:
            self.assertIn("deadline exhausted", str(exc))

    def test_promise_excerpt_dedup_pr_refs_and_backing_match_forwarding(self):
        ans, excerpt = parse_judge_verdict('{"answer": true, "promise": "If I scan again, I will split it."}')
        self.assertTrue(ans)
        self.assertEqual(excerpt, "If I scan again, I will split it.")
        ans_f, excerpt_f = parse_judge_verdict('{"answer": false}')
        self.assertFalse(ans_f)
        self.assertEqual(excerpt_f, "")

        prompt = build_backing_match_prompt("Status on PROJ-1.\n\nIf I scan again, I will split it.", ["Open plane PROJ-1: Other"], promise=excerpt)
        self.assertIn("PROMISED CHANGE:\nIf I scan again, I will split it.", prompt)

        refs = extract_named_references("See [#42](https://github.com/org/repo/pull/42) and separate #42 and #99.")
        self.assertEqual(refs, (NamedReference("pr", "org/repo#42"), NamedReference("pr", "#42"), NamedReference("pr", "#99")))
        link_only = extract_named_references("See [#42](https://github.com/org/repo/pull/42) only.")
        self.assertEqual(link_only, (NamedReference("pr", "org/repo#42"),))

        status_ok = self._run_cli(
            "stop", "--rule", "empty-promise",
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
            stdin_obj={"session_id": "s-chat-ep", "transcript_path": str(chat_only_tr), "last_assistant_message": "From now on empty promises get caught.", "stop_hook_active": False},
        )
        self.assertEqual(chat_ep.returncode, 2)
        retry_ep = self._run_cli(
            "stop", "--rule", "empty-promise",
            stdin_obj={"session_id": "s-chat-ep", "transcript_path": str(chat_only_tr), "last_assistant_message": "Covered by PROJ-101.", "stop_hook_active": True},
        )
        self.assertEqual(retry_ep.returncode, 0)
        self.assertEqual(self._log_rows()[-1]["outcome"], "followed-through")

        state = _MemoryState()
        log = _MemoryLog()
        judge = _FakeJudge(promise=True, match=False, promise_excerpt=excerpt)
        evidence = _FakeEvidence(open_refs=[OpenReference("plane", "PROJ-1", "Unrelated item")])
        res1 = run_empty_promise_check(
            message_text="PROJ-1 is fine. If I scan again, I will split it.",
            session="sess-fwd",
            transcript_path=None,
            stop_hook_active=False,
            judge=judge,
            evidence=evidence,
            state=state,
            log=log,
            now_utc=lambda: "2026-12-26T08:00:00+00:00",
            now_ms=lambda: 1000,
            now_epoch=lambda: 1000.0,
            new_id=lambda: "a1",
        )
        self.assertEqual(res1.exit_code, 2)
        self.assertEqual(judge.match_promises, [excerpt])
        self.assertEqual(state.get_pending_promise("sess-fwd").promise, excerpt)

        judge.match = True
        res2 = run_empty_promise_check(
            message_text="Tracked on PROJ-2.",
            session="sess-fwd",
            transcript_path=None,
            stop_hook_active=True,
            judge=judge,
            evidence=_FakeEvidence(open_refs=[OpenReference("plane", "PROJ-2", "Split scans")]),
            state=state,
            log=log,
            now_utc=lambda: "2026-12-26T08:01:00+00:00",
            now_ms=lambda: 1001,
            now_epoch=lambda: 1001.0,
            new_id=lambda: "a2",
        )
        self.assertEqual(res2.exit_code, 0)
        self.assertEqual(judge.match_promises, [excerpt, excerpt])


if __name__ == "__main__":
    unittest.main()

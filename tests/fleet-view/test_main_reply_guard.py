"""Tests for main_reply_guard.py and shared `agent-check stop` wiring (Claude Code, Antigravity, Codex, Cursor)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
CLIENTS = REPO / "dot_local/share/agent-harness/workflow_clients"
AGENT_CHECK = REPO / "dot_local/bin/executable_agent-check"
if str(CLIENTS) not in sys.path:
    sys.path.insert(0, str(CLIENTS))

import main_reply_guard as g  # noqa: E402


OPEN_CARDS = {
    1: {
        "title": "Restore the indoor freezer warning",
        "story": "The YoLink sensor should warn you if the indoor freezer warms up. It stopped reporting by December 2.",
        "choices": ["done", "cannot", "dismissed", "other"],
        "recommendation": "Change the battery and put the sensor back within range.",
    },
    95: {
        "title": "Must a home app get your yes before sending your text to a new company?",
        "story": "TextFold is an app on your home server. On 25 December, agents set it to use DeepSeek, a Chinese AI company.",
        "choices": ["block", "rule-only", "no"],
        "recommendation": "block",
    },
    96: {
        "title": "Keep nightly backup schedule at 5:15 am?",
        "story": "Nightly backup copies app data to S3 and collided with 2:25 am tests.",
        "choices": ["yes", "no"],
        "recommendation": "yes",
    },
    106: {
        "title": "May the brake pause more of the work you didn't order?",
        "story": "A small program is meant to pause agents when a Claude, Codex, or Google plan is used too fast. About 95% of Claude's use could never be paused.",
        "choices": ["yes", "no"],
        "recommendation": "yes",
    },
    107: {
        "title": "Can the repaired stop order go live with these two limits?",
        "story": "One order that stops every agent on a plan. Only stops agents on this computer and waiting messages are kept.",
        "choices": ["yes", "no", "one-of-two"],
        "recommendation": "yes",
    },
}


class MainReplyGuardPureTests(unittest.TestCase):
    def test_catches_bare_numbers_lists_and_multi_number_ranges_while_passing_ordinary_numbers(self):
        self.assertEqual(
            g.check_reply_against_open_cards("There's nothing to decide here. 95 and 106 are still waiting for you.", OPEN_CARDS),
            [95, 106],
        )
        # Multi-number range 95-97 expands interior number 96
        self.assertEqual(
            g.check_reply_against_open_cards("Please answer 95-97 when you have a minute.", OPEN_CARDS),
            [95, 96],
        )
        self.assertEqual(
            g.check_reply_against_open_cards("Please answer 95 to 97 when you have a minute.", OPEN_CARDS),
            [95, 96],
        )
        ordinary = (
            "At 8:01 am Claude was at 95% and Codex at 106.5 points. "
            "PR #107 and AGENT-106 finished in 95 minutes on 2026-12-30 (107 tickets checked, $106 spent, https://example.test/95)."
        )
        self.assertEqual(g.check_reply_against_open_cards(ordinary, OPEN_CARDS), [])

    def test_catches_missing_choice_unrelated_bullets_and_three_line_list_while_ignoring_prose_steps(self):
        # Missing choice 'one-of-two' on 107 MUST be caught even with >220 chars and Yes/No bullets (1-astra-1)
        missing_one_choice = """\
## 107. Can the repaired stop order go live with these two limits?

**What it is:** one order that stops every agent on a plan, for example when Claude is being used too fast.
1. **It only stops agents on this computer.**
2. **Waiting messages are kept, not deleted.**

**Your choices:**
- **Yes:** it's installed after the last review.
- **No:** it waits until both parts are added.

**My advice:** yes.
"""
        # Note: prose steps "1. " and "2. " must NOT falsely trigger open card 1!
        self.assertEqual(g.check_reply_against_open_cards(missing_one_choice, OPEN_CARDS), [107])

        # Complete 107 (including 'Only one of the two') + 3-line summary under 107 -> passes 107, catches [95, 106]
        under_107 = missing_one_choice.replace(
            "- **No:** it waits until both parts are added.",
            "- **No:** it waits until both parts are added.\n- **Only one of the two:** tell me which limit you accept.",
        ) + """
## Still waiting for you
- **95:** must home apps that read your papers, notes or messages get your yes before sending text to a new outside company? I advise yes, and block it.
- **106:** may the brake pause more of the work you didn't order? I advise yes.
"""
        self.assertEqual(g.check_reply_against_open_cards(under_107, OPEN_CARDS), [95, 106])

        # Unrelated status bullets + trailing bare mention without heading MUST be caught (1-neon-2)
        status_with_bare_mention = """\
Today's progress update on your home server and keyboard:
- **Backup check:** finished cleanly at 6:00 am with zero errors across all volumes.
- **Keyboard build:** version 15 is uploaded and ready for testing whenever you want.

Still waiting on you: 1 (indoor freezer sensor).
"""
        self.assertEqual(g.check_reply_against_open_cards(status_with_bare_mention, OPEN_CARDS), [1])

        # Full reply with all three cards (story + advice + all non-meta choices) -> passes
        full_three = under_107.split("## Still waiting for you")[0] + """\
## 95. Must a home app get your yes before sending your text to a new company?
**The story:** TextFold is an app on your home server. On 25 December, agents set it to use DeepSeek, a Chinese AI company.
- **Block:** agents ask you once per company, and your home server refuses unapproved companies.
- **Rule only:** agents must ask, but nothing enforces it.
- **No:** agents can switch and tell you afterwards.
**My advice:** block.

## 106. May the brake pause more of the work you didn't order?
**The story:** A small program is meant to pause agents when a Claude, Codex, or Google plan is used too fast. About 95% of Claude's use could never be paused.
- **Yes:** the brake pauses more unrequested work so plans last.
- **No:** the brake keeps skipping most work.
**My advice:** yes.
"""
        self.assertEqual(g.check_reply_against_open_cards(full_three, OPEN_CARDS), [])

    def test_passes_comma_heading_and_fallback_text_includes_choices(self):
        reply_comma = """\
## 95, from the beginning
TextFold is an app on your home server. On 25 December, agents set it to use DeepSeek, a Chinese AI company.
- **Yes, and block it:** agents ask you once per company, and your home server refuses unapproved companies.
- **Yes, but only as a rule:** agents must ask, but nothing enforces it.
- **No:** agents can switch and tell you afterwards.
**My advice:** yes, and block it.
"""
        self.assertEqual(g.check_reply_against_open_cards(reply_comma, OPEN_CARDS), [])
        fb = g._fallback_card_text(95, OPEN_CARDS[95])
        self.assertIn("Answers:", fb)
        self.assertIn("- block", fb)
        self.assertIn("→ block", fb)


class AgentCheckStopIntegrationTests(unittest.TestCase):
    def test_agent_check_stop_guards_main_cards_and_gates_across_harnesses_and_logs_retries_and_errors(self):
        tmp = Path(tempfile.mkdtemp(prefix="main-guard-ac-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        state = tmp / "agent-ops"
        state.mkdir(parents=True)
        (state / "main-thread-id").write_text("main-thread-1\n", encoding="utf-8")
        (state / "card-numbers.json").write_text(
            json.dumps({"next": 97, "by_run": {"run-95": 95, "run-gate": 96}}), encoding="utf-8"
        )
        (state / "card-paragraphs.json").write_text(
            json.dumps({"run-95": "TextFold privacy\n\nTextFold is an app on your home server."}), encoding="utf-8"
        )
        # Real open-items --json schema including BOTH a decision card (95) AND an owner gate (96)
        fake_oi = tmp / "open-items"
        fake_oi.write_text(
            "#!/bin/sh\ncat <<'EOF'\n" + json.dumps([
                {"kind": "card", "runId": "run-95", "question": "Must a home app get your yes?", "recommendation": "block",
                 "choices": [{"value": "block", "description": "Block new companies"}, {"value": "no", "description": "Allow"}]},
                {"kind": "gate", "mover": "owner", "runId": "run-gate", "question": "Approve live deploy?", "recommendation": "yes",
                 "choices": [{"value": "yes", "description": "Deploy"}, {"value": "no", "description": "Hold"}]},
            ]) + "\nEOF\n",
            encoding="utf-8",
        )
        fake_oi.chmod(0o755)
        fake_fv = tmp / "fleet-view"
        fake_fv.write_text("#!/bin/sh\nprintf '**%s. Question**\\n[VERBATIM]\\nFull story\\n→ advice\\nAnswers:\\n- yes\\n- no\\n' \"$2\"\n", encoding="utf-8")
        fake_fv.chmod(0o755)
        log_file = tmp / "guard.jsonl"
        ac_state = tmp / "ac-state"
        ac_state.mkdir()
        # Disable LLM rules in agent-check via off switch? No: pass --rule with no key or stub config so agent-check runs cleanly
        base_env = {
            **os.environ,
            "XDG_STATE_HOME": str(tmp),
            "FLEET_VIEW_STATE": str(state),
            "MAIN_REPLY_GUARD_OPEN_ITEMS_BIN": str(fake_oi),
            "MAIN_REPLY_GUARD_FLEET_VIEW_BIN": str(fake_fv),
            "MAIN_REPLY_GUARD_LOG": str(log_file),
            "AGENT_CHECK_STATE_DIR": str(ac_state),
            "AGENT_CHECK_OFF": "0",
        }
        # 1. Direct check_main_reply catches BOTH card 95 and owner gate 96 on Main
        reason = g.check_main_reply("95 and 96 are still waiting for you.", thread_id="main-thread-1", state_dir=state, session="s1")
        # Run with env set via subprocess through real `agent-check stop` (Claude Code / Antigravity / Codex / Cursor path)
        stop_payload = json.dumps({
            "hook_event_name": "Stop",
            "session_id": "s1",
            "last_assistant_message": "95 and 96 are still waiting for you.",
            "stop_hook_active": False,
        })
        r_main = subprocess.run(
            [sys.executable, "-IB", str(AGENT_CHECK), "stop"],
            input=stop_payload, capture_output=True, text=True,
            env={**base_env, "T3CODE_THREAD_ID": "main-thread-1"},
        )
        self.assertEqual(r_main.returncode, 2, r_main.stderr)
        self.assertIn("95, 96", r_main.stderr)
        self.assertIn("**95. Question**", r_main.stderr)
        self.assertIn("**96. Question**", r_main.stderr)

        # 2. Retry with still-missing reply returns 0 (no infinite loop) AND logs retry-still-missing
        retry_payload = json.dumps({
            "hook_event_name": "Stop",
            "session_id": "s1",
            "last_assistant_message": "95 is still waiting.",
            "stop_hook_active": True,
        })
        r_retry = subprocess.run(
            [sys.executable, "-IB", str(AGENT_CHECK), "stop"],
            input=retry_payload, capture_output=True, text=True,
            env={**base_env, "T3CODE_THREAD_ID": "main-thread-1"},
        )
        self.assertEqual(r_retry.returncode, 0, r_retry.stderr)

        # 3. Non-Main thread never triggers guard
        r_other = subprocess.run(
            [sys.executable, "-IB", str(AGENT_CHECK), "stop"],
            input=stop_payload, capture_output=True, text=True,
            env={**base_env, "T3CODE_THREAD_ID": "lead-thread-99"},
        )
        self.assertNotIn("open decision card(s)", r_other.stderr)

        # 4. Failing open-items logs error-open-items (never masked as skip-no-open-cards)
        bad_oi = tmp / "bad-open-items"
        bad_oi.write_text("#!/bin/sh\necho boom >&2; exit 1\n", encoding="utf-8")
        bad_oi.chmod(0o755)
        r_err = subprocess.run(
            [sys.executable, "-IB", str(AGENT_CHECK), "stop"],
            input=stop_payload, capture_output=True, text=True,
            env={**base_env, "T3CODE_THREAD_ID": "main-thread-1", "MAIN_REPLY_GUARD_OPEN_ITEMS_BIN": str(bad_oi)},
        )
        self.assertEqual(r_err.returncode, 0)

        rows = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        outcomes = [row["outcome"] for row in rows]
        self.assertIn("continue", outcomes)
        self.assertIn("retry-still-missing", outcomes)
        self.assertIn("error-open-items", outcomes)
        for row in rows:
            self.assertEqual(row["action"], "main-reply-guard")
            self.assertIn("id", row)
            self.assertIn("duration_ms", row)


if __name__ == "__main__":
    unittest.main()

"""Tests for main_reply_guard.py, Antigravity Stop-hook wiring, replyThreadId owner fallback, and --card N clean paste."""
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
HOOKS = REPO / "dot_local/share/agent-harness/hooks"
if str(CLIENTS) not in sys.path:
    sys.path.insert(0, str(CLIENTS))

import main_reply_guard as g  # noqa: E402


OPEN_CARDS = {
    95: {
        "title": "Must a home app get your yes before sending your text to a new company?",
        "story": "TextFold is an app on your home server. On 25 December, agents set it to use DeepSeek, a Chinese AI company. Block, rule only, or no.",
        "choices": ["block", "rule-only", "no"],
    },
    106: {
        "title": "May the brake pause more of the work you didn't order?",
        "story": "A small program is meant to pause agents when a Claude, Codex, or Google plan is used too fast. About 95% of Claude's use could never be paused.",
        "choices": ["yes", "no"],
    },
    107: {
        "title": "Can the repaired stop order go live with these two limits?",
        "story": "One order that stops every agent on a plan. Only stops agents on this computer and waiting messages are kept.",
        "choices": ["yes", "no", "one-of-two"],
    },
}


class MainReplyGuardPureTests(unittest.TestCase):
    def test_catches_bare_numbers_lists_and_ranges_while_passing_ordinary_numbers(self):
        # Must catch "95 and 106 are still waiting for you"
        self.assertEqual(
            g.check_reply_against_open_cards("There's nothing to decide here. 95 and 106 are still waiting for you.", OPEN_CARDS),
            [95, 106],
        )
        # Must catch ranges
        self.assertEqual(
            g.check_reply_against_open_cards("Please answer 106-107 when you have a minute.", OPEN_CARDS),
            [106, 107],
        )
        self.assertEqual(
            g.check_reply_against_open_cards("Please answer 106 to 107 when you have a minute.", OPEN_CARDS),
            [106, 107],
        )
        # Ordinary numbers (times, percentages, PRs, tickets, dates, durations, counts) must pass
        ordinary = (
            "At 8:01 am Claude was at 95% and Codex at 106.5 points. "
            "PR #107 and AGENT-106 finished in 95 minutes on 2026-12-30 (107 tickets checked, $106 spent, https://example.test/95)."
        )
        self.assertEqual(g.check_reply_against_open_cards(ordinary, OPEN_CARDS), [])

    def test_catches_three_line_list_under_full_107_and_passes_full_all_three(self):
        under_107 = """\
## 107. Can the repaired stop order go live with these two limits?

**What it is:** one order that stops every agent on a plan, for example when Claude is being used too fast. You asked for it on 28 December.
1. **It only stops agents on this computer.**
2. **Waiting messages are kept, not deleted.**

**Your choices:**
- **Yes:** it's installed after the last review.
- **No:** it waits until both parts are added.

## Still waiting for you
- **95:** must home apps that read your papers, notes or messages get your yes before sending text to a new outside company? I advise yes, and block it.
- **106:** may the brake pause more of the work you didn't order? I advise yes.

If you agree with all three, reply "95 block, 106 yes, 107 yes".
"""
        self.assertEqual(g.check_reply_against_open_cards(under_107, OPEN_CARDS), [95, 106])

        full_three = under_107.split("## Still waiting for you")[0] + """\
## 95. Must a home app get your yes before sending your text to a new company?
**The story:** TextFold is an app on your home server. On 25 December, agents set it to use DeepSeek, a Chinese AI company. You replied to use cli proxy.
- **Block:** agents ask you once per company, and your home server refuses unapproved companies.
- **Rule only:** agents must ask, but nothing enforces it.
- **No:** agents can switch and tell you afterwards.

## 106. May the brake pause more of the work you didn't order?
**The story:** A small program is meant to pause agents when a Claude, Codex, or Google plan is used too fast. About 95% of Claude's use could never be paused.
- **Yes:** the brake pauses more unrequested work so plans last.
- **No:** the brake keeps skipping most work.
"""
        self.assertEqual(g.check_reply_against_open_cards(full_three, OPEN_CARDS), [])

    def test_passes_comma_heading_and_detects_unnumbered_direct_question_without_choices(self):
        reply_comma = """\
You're right about 95. Here it is in full.

## 95, from the beginning
TextFold is an app on your home server. On 25 December, agents set it to use DeepSeek, a Chinese AI company, and told you only afterwards.
- **Yes, and block it:** agents ask you once per company, and your home server refuses unapproved companies.
- **Yes, but only as a rule:** agents must ask, but nothing enforces it.
- **No:** agents can switch and tell you afterwards.
"""
        self.assertEqual(g.check_reply_against_open_cards(reply_comma, OPEN_CARDS), [])
        unnum = g.detect_unnumbered_asks("Should we switch the backup window to 5 am?", OPEN_CARDS)
        self.assertEqual(len(unnum["direct_questions_missing_choices"]), 1)


class AntigravityStopHookIntegrationTests(unittest.TestCase):
    def test_stop_hook_continues_main_with_missing_card_text_and_skips_non_main_and_retries(self):
        tmp = Path(tempfile.mkdtemp(prefix="main-guard-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        state = tmp / "agent-ops"
        state.mkdir(parents=True)
        (state / "main-thread-id").write_text("main-thread-1\n", encoding="utf-8")
        (state / "card-numbers.json").write_text(json.dumps({"next": 96, "by_run": {"run-95": 95}}), encoding="utf-8")
        (state / "card-paragraphs.json").write_text(json.dumps({"run-95": "TextFold privacy\n\nTextFold is an app on your home server."}), encoding="utf-8")
        fake_t3 = tmp / "t3"
        fake_t3.write_text(
            "#!/bin/sh\nprintf '%s' '[{"
            "\"runId\":\"run-95\",\"title\":\"TextFold privacy\","
            "\"request\":{\"data\":{\"decision\":\"Must a home app get your yes?\",\"choices\":[\"block\",\"no\"]}}"
            "}]'\n",
            encoding="utf-8",
        )
        fake_t3.chmod(0o755)
        fake_fv = tmp / "fleet-view"
        fake_fv.write_text("#!/bin/sh\nprintf '**95. Question**\\n[VERBATIM]\\nTextFold privacy\\nAnswers:\\n- block\\n- no\\n'\n", encoding="utf-8")
        fake_fv.chmod(0o755)
        fake_ac = tmp / "agent-check"
        fake_ac.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ac.chmod(0o755)
        transcript = tmp / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"step_index": 1, "source": "USER_EXPLICIT", "content": "status?"}) + "\n"
            + json.dumps({"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "95 is still waiting for you."}) + "\n",
            encoding="utf-8",
        )
        log_file = tmp / "guard.jsonl"
        base_env = {
            **os.environ,
            "FLEET_VIEW_STATE": str(state),
            "MAIN_REPLY_GUARD_T3_BIN": str(fake_t3),
            "MAIN_REPLY_GUARD_FLEET_VIEW_BIN": str(fake_fv),
            "MAIN_REPLY_GUARD_LOG": str(log_file),
            "AGENT_CHECK_BIN": str(fake_ac),
        }
        payload = {
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
            "executionNum": 0,
            "conversationId": "c1",
            "transcriptPath": str(transcript),
        }
        hook_script = HOOKS / "executable_antigravity_agent_check.py"

        # 1. Main thread, first stop -> returns {"decision": "continue", "reason": ... with pasted card 95}
        r_main = subprocess.run(
            [sys.executable, "-IB", str(hook_script)],
            input=json.dumps(payload), capture_output=True, text=True,
            env={**base_env, "T3CODE_THREAD_ID": "main-thread-1"},
        )
        self.assertEqual(r_main.returncode, 0, r_main.stderr)
        ans = json.loads(r_main.stdout)
        self.assertEqual(ans.get("decision"), "continue", ans)
        self.assertIn("95", ans.get("reason", ""))
        self.assertIn("**95. Question**", ans.get("reason", ""))

        # 2. Retry (executionNum=1) -> does NOT loop
        r_retry = subprocess.run(
            [sys.executable, "-IB", str(hook_script)],
            input=json.dumps(dict(payload, executionNum=1)), capture_output=True, text=True,
            env={**base_env, "T3CODE_THREAD_ID": "main-thread-1"},
        )
        self.assertEqual(json.loads(r_retry.stdout), {})

        # 3. Non-Main thread -> never fires
        r_other = subprocess.run(
            [sys.executable, "-IB", str(hook_script)],
            input=json.dumps(payload), capture_output=True, text=True,
            env={**base_env, "T3CODE_THREAD_ID": "lead-thread-99"},
        )
        self.assertEqual(json.loads(r_other.stdout), {})

        # 4. Action log recorded the continue event
        rows = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(rows[0]["outcome"], "continue")
        self.assertEqual(rows[0]["missing_numbers"], [95])


if __name__ == "__main__":
    unittest.main()

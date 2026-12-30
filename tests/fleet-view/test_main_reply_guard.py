"""Tests for the AGENT-736 Part 2 plain-code Main reply guard (`main_reply_guard.py`) wired into `agent-check stop`."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness/workflow_clients"))
import main_reply_guard as g  # noqa: E402


CARD_95_RENDERED = """**95. Question, 2 days old**
[VERBATIM — copy word for word]
Must a home app get your yes before sending your text to a new company?

TextFold is an app on your home server. On 25 December, agents set it to use DeepSeek, a Chinese AI company, and told you only afterwards. Today only three published test papers were found in it, so nothing stops this from happening again.

→ Block. A wrong block is a quick repair, but sent text cannot be called back.
Opened: 28 Dec
After your answer: Home server app privacy (AGENT-610)

Answers:
- block: Require approval per company and block unapproved ones
- rule-only: Agents must ask, no enforcement
- no: Agents can switch and tell you afterwards
- dismissed: Set the card aside with no answer
- other: None of these: say what you want (needs a reason)
"""

CARD_107_RENDERED = """**107. Question, 4 hours old**
[VERBATIM — copy word for word]
Can the repaired stop order go live with two limits?

On 28 December you asked for one order that stops your agents. Two limits were changed without asking you:
1. It only stops agents on this computer.
2. Waiting messages are kept, not deleted.

→ Yes. Most agents run on this computer, and waiting messages can include your own orders.
Opened: 30 Dec
After your answer: Stop order repair (AGENT-701)

Answers:
- yes: Install after last review
- no: Wait until both parts are added
- only-one: Tell me which limit you accept
- dismissed: Set the card aside with no answer
- other: None of these: say what you want (needs a reason)
"""

CARD_1_RENDERED = """**1. Question, 6 days old**
[VERBATIM — copy word for word]
Restore the indoor freezer warning

The YoLink sensor stopped reporting by December 2.

→ Change the battery and put the sensor back within range.
Opened: 24 Dec
After your answer: Homelab lead

Answers:
- done: Battery changed
- cannot: Cannot get to it
"""


def _write_exe(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class MainReplyGuardPureTests(unittest.TestCase):
    def test_extract_numbers_lists_ranges_and_numbered_summaries(self) -> None:
        open_nums = {1, 2, 95, 96, 97, 106, 107}
        self.assertEqual(g.extract_referenced_open_numbers("95 and 106 are still waiting for you.", open_nums), [95, 106])
        self.assertEqual(g.extract_referenced_open_numbers("Items 95-97 need answers.", open_nums), [95, 96, 97])
        self.assertEqual(g.extract_referenced_open_numbers("Items 95 to 97 need answers.", open_nums), [95, 96, 97])
        # Numbered open-question summaries MUST be caught (2-neon-1)
        self.assertEqual(
            g.extract_referenced_open_numbers(
                "95. Must a home app get your yes? I advise block.\n1. Indoor freezer — battery dead.",
                open_nums,
            ),
            [1, 95],
        )
        # Ordinary numbers (times, percentages, PRs, tickets, dates, code spans, units) MUST pass
        self.assertEqual(
            g.extract_referenced_open_numbers(
                "At 10:06 am Claude was 95% used on PR #106 and AGENT-95 (`95` lines, 107 minutes, Dec 1).",
                open_nums,
            ),
            [],
        )

    def test_pasted_cards_pass_single_multiple_and_with_surrounding_prose(self) -> None:
        rendered_map = {1: CARD_1_RENDERED, 95: CARD_95_RENDERED, 107: CARD_107_RENDERED}
        render_fn = lambda n: (rendered_map[n], None) if n in rendered_map else ("", f"missing {n}")
        open_nums = {1, 2, 95, 107}

        # Single pasted card with Main's own words before and after
        single_reply = (
            "Here is the privacy question you asked about:\n\n"
            + CARD_95_RENDERED
            + "\nReply with `95 block` if you agree."
        )
        mentioned, missing, _, errs = g.find_missing_cards(single_reply, open_nums, render_fn)
        self.assertEqual(mentioned, [95])
        self.assertEqual(missing, [])
        self.assertEqual(errs, {})

        # Multiple pasted cards (including 107 which contains inline "1." and "2." steps!) must NOT trigger open card 1 or 2
        multi_reply = (
            "Two questions are waiting for you:\n\n"
            "## 95.\n"
            + g.owner_facing_card_text(CARD_95_RENDERED)
            + "\n\nAnd the stop order:\n\n"
            "## 107.\n"
            + g.owner_facing_card_text(CARD_107_RENDERED)
            + "\n\nLet me know your answers."
        )
        mentioned, missing, _, errs = g.find_missing_cards(multi_reply, open_nums, render_fn)
        self.assertEqual(mentioned, [95, 107])
        self.assertEqual(missing, [])
        self.assertEqual(errs, {})

    def test_truncated_or_altered_card_fails(self) -> None:
        render_fn = lambda n: (CARD_95_RENDERED, None) if n == 95 else ("", "missing")
        open_nums = {95}

        # Missing Opened: / After your answer:
        no_date = CARD_95_RENDERED.replace("Opened: 28 Dec\n", "")
        _, missing, _, _ = g.find_missing_cards(no_date, open_nums, render_fn)
        self.assertEqual(missing, [95])

        # Missing one choice
        no_choice = CARD_95_RENDERED.replace("- rule-only: Agents must ask, no enforcement\n", "")
        _, missing, _, _ = g.find_missing_cards(no_choice, open_nums, render_fn)
        self.assertEqual(missing, [95])

        # Altered recommendation
        altered_rec = CARD_95_RENDERED.replace("→ Block.", "→ No.")
        _, missing, _, _ = g.find_missing_cards(altered_rec, open_nums, render_fn)
        self.assertEqual(missing, [95])

        # Bare mention inside a long bulleted status reply
        status_reply = (
            "Three updates finished today:\n"
            "- **Brake redesign:** replayed 24 hours of usage.\n"
            "- **Review loop:** cut repeat full rereads.\n"
            "Still waiting on you: 95 (TextFold privacy)."
        )
        _, missing, _, _ = g.find_missing_cards(status_reply, open_nums, render_fn)
        self.assertEqual(missing, [95])


class AgentCheckStopIntegrationTests(unittest.TestCase):
    def _make_env(self, td: Path, *, open_items_exit: int = 0) -> tuple[dict[str, str], Path]:
        st = td / "state/agent-ops"
        st.mkdir(parents=True)
        (st / "main-thread-id").write_text("main-tid-123\n", encoding="utf-8")
        (st / "card-numbers.json").write_text(
            json.dumps({
                "next": 111,
                "by_run": {
                    "run-95": 95,
                    "run-folded-96": 96,
                    "run-gate-108": 108,
                    "run-gate-none-109": 109,
                    "run-gate-unknown-110": 110,
                },
            }),
            encoding="utf-8",
        )
        fake_oi = _write_exe(
            td / "open-items",
            f"""#!/usr/bin/env python3
import json, sys
if {open_items_exit} == 1:
    sys.stderr.write("open-items crashed\\n")
    sys.exit(1)
print(json.dumps([
    {{"kind": "card", "runId": "run-95", "question": "Must a home app get your yes?", "mover": "owner"}},
    {{"kind": "gate", "runId": "run-gate-108", "question": "Approve rollout", "mover": "owner", "folded_cards": [{{"runId": "run-folded-96"}}]}},
    {{"kind": "gate", "runId": "run-gate-none-109", "question": "Unmapped gate", "mover": None}},
    {{"kind": "gate", "runId": "run-gate-unknown-110", "question": "Unknown mover gate", "mover": "unknown"}},
]))
sys.exit({open_items_exit})
""",
        )
        fake_fv = _write_exe(
            td / "fleet-view",
            f"""#!/usr/bin/env python3
import sys
n = sys.argv[2] if len(sys.argv) > 2 else ""
if n == "95":
    print({CARD_95_RENDERED!r})
    sys.exit(0)
if n in ("96", "108", "109", "110"):
    print(f"**{{n}}. Request, 1 hour old**\\n[VERBATIM — copy word for word]\\nGate {{n}} title\\n\\nFull gate {{n}} story.\\n\\n→ Approve.\\nOpened: 30 Dec\\nAfter your answer: Lead\\n\\nAnswers:\\n- approve: Go ahead\\n- deny: Stop")
    sys.exit(0)
sys.stderr.write("card not found\\n")
sys.exit(1)
""",
        )
        log_path = td / "guard.jsonl"
        ac_state = td / "ac-state"
        ac_state.mkdir()
        env = dict(os.environ)
        env["XDG_STATE_HOME"] = str(td / "state")
        env["FLEET_VIEW_STATE"] = str(st)
        env["AGENT_OPS_STATE_DIR"] = str(st)
        env["AGENT_CHECK_STATE_DIR"] = str(ac_state)
        env["MAIN_REPLY_GUARD_OPEN_ITEMS_BIN"] = str(fake_oi)
        env["MAIN_REPLY_GUARD_FLEET_VIEW_BIN"] = str(fake_fv)
        env["MAIN_REPLY_GUARD_LOG"] = str(log_path)
        env["T3CODE_THREAD_ID"] = "main-tid-123"
        env["AGENT_CHECK_OFF"] = "0"
        return env, log_path

    def _run_agent_check_stop(self, env: dict[str, str], payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-IB", str(REPO / "dot_local/bin/executable_agent-check"), "stop"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )

    def test_agent_check_stop_guards_cards_gates_folded_and_exit2_and_matches_cursor_regex(self) -> None:
        # Load cursor_agent_check.REFUSAL_RE directly to prove Cursor accepts our refusal format (2-neon-4)
        spec = importlib.util.spec_from_file_location(
            "cursor_agent_check",
            REPO / "dot_local/share/agent-harness/hooks/executable_cursor_agent_check.py",
        )
        assert spec and spec.loader
        cursor_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cursor_mod)

        with tempfile.TemporaryDirectory() as raw:
            td = Path(raw)
            # Test with open-items exit 2 (missing gate-movers.json, valid JSON on stdout)
            env, log_path = self._make_env(td, open_items_exit=2)

            # 1. Incomplete mention of decision card 95, folded card 96, owner gate 108, mover=None 109, mover=unknown 110
            res = self._run_agent_check_stop(
                env,
                {"session_id": "s1", "last_assistant_message": "95, 96, 108, 109 and 110 are still waiting."},
            )
            self.assertEqual(res.returncode, 2, msg=res.stderr)
            self.assertIsNotNone(cursor_mod.REFUSAL_RE.search(res.stderr), msg=res.stderr)
            for num in ("95", "96", "108", "109", "110"):
                self.assertIn(f"## {num}.", res.stderr)

            # 2. Pasted finished text for 95 passes cleanly
            res_ok = self._run_agent_check_stop(
                env,
                {"session_id": "s1", "last_assistant_message": "Here is 95:\n\n" + CARD_95_RENDERED},
            )
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)

            # 3. Retry with still-missing card logs retry-still-missing and exits 0 (no infinite loop)
            res_retry = self._run_agent_check_stop(
                env,
                {"session_id": "s1", "stop_hook_active": True, "last_assistant_message": "Still 95."},
            )
            self.assertEqual(res_retry.returncode, 0)

            # 4. Non-Main thread skips completely
            env_other = dict(env, T3CODE_THREAD_ID="other-thread-999")
            res_other = self._run_agent_check_stop(
                env_other,
                {"session_id": "s2", "last_assistant_message": "95 is waiting."},
            )
            self.assertEqual(res_other.returncode, 0)

            events = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([e["outcome"] for e in events], ["continue", "pass", "retry-still-missing"])
            for e in events:
                self.assertEqual(e["action"], "main-reply-guard")
                self.assertTrue(e["id"])
                self.assertIn("duration_ms", e)

    def test_agent_check_stop_logs_open_items_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            td = Path(raw)
            env, log_path = self._make_env(td, open_items_exit=1)
            res = self._run_agent_check_stop(
                env,
                {"session_id": "s-err", "last_assistant_message": "95 is waiting."},
            )
            self.assertEqual(res.returncode, 0)
            events = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["outcome"], "error-open-items")
            self.assertIn("open-items exited 1", events[0]["error"])


if __name__ == "__main__":
    unittest.main()

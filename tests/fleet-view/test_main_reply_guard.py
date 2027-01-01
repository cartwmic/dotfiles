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
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402


CARD_201_RENDERED = """**201. Question, 2 days old**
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

CARD_202_RENDERED = """**202. Question, 4 hours old**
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

CARD_15_RENDERED = """**15. Question, 7 hours old**
[VERBATIM — copy word for word]
How much should reviewers reread after a fix?

Of 211 repeat reads, 199 covered everything.

→ Round two complete.
Opened: 30 Dec
After your answer: Fewer review rounds (AGENT-696)

Answers:
- round-two-complete: Read everything twice, then repairs only
- no-change: Keep full rereads
"""


def _write_exe(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class MainReplyGuardPureTests(unittest.TestCase):
    def test_quantities_do_not_name_open_questions(self) -> None:
        cards = {8: CARD_1_RENDERED, 233: "**233. Question**\nShould the budget trial continue?",
                 263: "**263. Question**\nShould reviewers read the whole change?"}
        for reply in (
            "How much the changes would have helped on 233 newer findings. Made impossible: about 8 of 233, or 3%.",
            "Every finding we could recover is now sorted: 32,263 in all, 7,679 of them serious.",
            "After merging copies, there are 32,263 findings.",
            "We counted 263 submissions and then 233 more submissions. The cost was $32,263 on 2027-01-08, up 233%.",
            "The revised estimate was 263 euros, with 8.233% left.",
            "We need 32,263 in all. We need 233 more submissions.",
            "The team is waiting on 263 submissions.",
            "We need 32,263. Of those, 32,263 are ready.",
            "All except 32,263 passed.",
            "Items: 32,263. The number 32,263. Requests: 32,263.",
            "## 32,263 in all",
            "See `example 233 yes` or https://example.org/233",
            "We need 233 to 263 more submissions.",
        ):
            with self.subTest(reply=reply):
                self.assertEqual(g.find_missing_cards(reply, cards)[1], [])

    def test_known_false_alarms_for_plain_counts_and_vote_tallies(self) -> None:
        cards = {233: "**233. Question**\nShould the budget trial continue?",
                 263: "**263. Question**\nShould reviewers read the whole change?"}
        for reply, missing in (
            ("We counted 263 and then 233. The cost was $32,263 on 2027-01-08, up 233%.", [233, 263]),
            ("We need 32,263 in all. We need 233 more.", [233]),
            ("We saw 233 yes votes and 263 no votes.", [233, 263]),
        ):
            with self.subTest(reply=reply):
                self.assertEqual(g.find_missing_cards(reply, cards)[1], missing)

    def test_named_questions_still_need_their_text_among_counts(self) -> None:
        cards = {201: "**201. Question**\nMay the repair that lets us pause jobs run now?\nYes or no.",
                 233: "**233. Question**\nShould the budget trial continue?\nYes or no."}
        for reply, expected in (
            ("8 of 233 passed. Question 201 is open.", [201]),
            ("**201. May the repair that lets us pause jobs run now?**", [201]),
            ("## 201.\nMay the repair that lets us pause jobs run now?", [201]),
            ('Reply "233 yes".', [233]),
            ("Questions 201,233 need answers.", [201, 233]),
            ("Cards 201 and 233 are pending.", [201, 233]),
            ("233. Budget trial", [233]),
            ("233: Budget trial", [233]),
            ("Decision 233 needs your answer.", [233]),
            ("Did you mean **233 yes** or “201 no”?", [201, 233]),
            ("Reply `233 approve` or `201 block`.", [201, 233]),
            ("Reply 233 yes to continue.", [233]),
            ("Say 233 approve.", [233]),
            ("Reply 233 block.", [233]),
            ("One has a close deadline: 233, whether to extend the trial.", [233]),
            ("One of them, 233, is about the trial.", [233]),
            ("One of them, 233, asks whether to continue.", [233]),
            ("I didn't catch that — reply \"233 yes\" or \"201 no\".", [201, 233]),
            ("That's unclear, reply `233 approve`.", [233]),
            ("Did you mean 233 yes or 201 no?", [201, 233]),
            ("Reply 233 approve or 201 block.", [201, 233]),
            ("201 or 233.", [201, 233]),
            ("201,233", [201, 233]),
            ("Questions 209,233 need answers.", [233]),
            ("We saw 233 yes or 201 no.", [201, 233]),
            ("We need 233 more.", [233]),
            ("- 233: Budget trial", [233]),
            ("**233** — Budget trial", [233]),
            ("## 233. Follow-up", [233]),
            ("Still waiting on 201 before merging.", [201]),
            ("We still need 201 to proceed.", [201]),
        ):
            with self.subTest(reply=reply):
                self.assertEqual(g.find_missing_cards(reply, cards)[1], expected)

    def test_step_numbers_do_not_name_questions_by_a_shared_word(self) -> None:
        cards = {
            2: "**2. Question**\nGet a phone notice when a question is waiting\nMore details",
            7: "**7. Question**\nDid you send the report about work getting stuck?\nMore details",
        }
        for reply in (
            "1. Your Android version\n2. **Locking the phone:** allow notifications.\n3. A long one",
            "7. **You approved the revised plan:** the claims check stayed after the send-backs.",
            "  2. Locking the phone",
            "7. Review the report before you send it.",
        ):
            with self.subTest(reply=reply):
                self.assertEqual(g.find_missing_cards(reply, cards)[1], [])
        for reply in ("Question 2 is open.", "7. Read question 2.", "2. Phone notice — still waiting.", "2. **Question**"):
            with self.subTest(reply=reply):
                self.assertEqual(g.find_missing_cards(reply, cards)[1], [2])

    def test_numbered_steps_and_headings_need_more_than_one_shared_word(self) -> None:
        cards = {1: CARD_1_RENDERED, 2: "**2. Question**\nGet a phone notice when a question is waiting"}
        for prefix in ("", "## "):
            for step in ("2. **Phone:** allow notifications.", "2. Phone: allow notifications.", "2. Locking the phone"):
                with self.subTest(prefix=prefix, step=step):
                    self.assertEqual(g.find_missing_cards(prefix + step, cards)[1], [])
            for number, summary in ((1, "Indoor freezer sensor — battery dead."), (2, "Phone notice (still waiting)"), (2, "Phone notice, still waiting")):
                with self.subTest(prefix=prefix, summary=summary):
                    self.assertEqual(g.find_missing_cards(f"{prefix}{number}. {summary}", cards)[1], [number])

    def test_a_number_must_match_the_question_below_it(self) -> None:
        cards = {2: "**2. Question**\nSend a phone notice?\nYes or no", 7: "**7. Question**\nSend the report?\nSend or wait"}
        phone, report = map(g.owner_facing_card_text, cards.values())
        for prefix in ("2. ", "## 2.\n", "**2. Question**  \n", "Question 2: "):
            with self.subTest(prefix=prefix):
                self.assertEqual(g.find_missing_cards(prefix + report, cards)[1], [2])
                self.assertEqual(g.find_missing_cards(prefix + phone, cards)[1], [])
        self.assertEqual(g.find_missing_cards("2. Locking the phone\n\n" + cards[7], cards)[1], [])
        swapped = f"**2. Question**\n{report}\n\n**7. Question**\n{phone}"
        self.assertEqual(g.find_missing_cards(swapped, cards)[1], [2, 7])
        self.assertEqual(g.find_missing_cards("\n\n".join(cards.values()), cards)[1], [])

    def test_swapped_rendered_questions_with_writer_notes_and_plain_headings(self) -> None:
        cards = {201: CARD_201_RENDERED, 202: CARD_202_RENDERED}
        for header in ("**{}. Question, 2 days old**", "Question {}", "## Question {}", "- **{}:**", "Item {}", "## {}. A short topic", "**{}. A short topic**"):
            for marker in ("[VERBATIM — copy word for word]\n", "[WRITE NEW]\n", ""):
                with self.subTest(header=header, marker=marker):
                    def pair(a, b):
                        return "\n\n".join(header.format(n) + "\n" + marker + g.owner_facing_card_text(cards[k])
                                            for n, k in ((201, a), (202, b)))
                    self.assertEqual(g.find_missing_cards(pair(202, 201), cards)[1], [201, 202])
                    self.assertEqual(g.find_missing_cards(pair(201, 202), cards)[1], [])

    def test_closed_number_must_not_label_an_open_question(self) -> None:
        cards = {7: "**7. Question**\nSend the report?\nSend or wait"}
        body = g.owner_facing_card_text(cards[7])
        for label in ("## 8.", "- **8:**", "Question 8", "**8. Question**"):
            with self.subTest(label=label):
                self.assertEqual(g.find_missing_cards(label + "\n" + body, cards)[1], [7])

    def test_short_subjects_and_subjects_after_punctuation(self) -> None:
        cards = {1: CARD_1_RENDERED, 11: "**11. Question**\nShould we keep the nightly job?\nDetails"}
        for prefix in ("", "## "):
            for n, subject in ((11, "Nightly?"), (11, "Keep it — nightly job"), (1, "Still open: indoor freezer")):
                with self.subTest(prefix=prefix, subject=subject):
                    self.assertEqual(g.find_missing_cards(f"{prefix}{n}. {subject}", cards)[1], [n])

    def test_numbered_subjects_with_status_still_need_the_question(self) -> None:
        cards = {1: CARD_1_RENDERED, 2: "**2. Question**\nGet a phone notice when a question is waiting"}
        for prefix in ("", "## "):
            for n, subject in ((2, "Enable phone notice"), (2, "Notice still pending"), (1, "Freezer battery dead"), (2, "Still waiting: notice")):
                with self.subTest(prefix=prefix, subject=subject):
                    self.assertEqual(g.find_missing_cards(f"{prefix}{n}. {subject}", cards)[1], [n])

    def test_extract_numbers_lists_ranges_legacy_and_201_plus(self) -> None:
        rendered = {
            1: CARD_1_RENDERED,
            2: "**2. Question**\nGet a phone notice when a question is waiting\n",
            3: "**3. Question**\nCould a timer safely switch off the curling iron?\n",
            8: "**8. Question**\nCan you both use Sure for household budgeting?\n",
            9: "**9. Question**\nShould we enable backups?\n",
            11: "**11. Question**\nShould we keep the nightly job?\n",
            15: CARD_15_RENDERED,
            18: "**18. Question**\nCard 18 title\n",
            19: "**19. Question**\nCard 19 title\n",
            201: CARD_201_RENDERED,
            202: CARD_202_RENDERED,
            203: "**203. Question**\nCard 203 title\n",
        }
        open_nums = set(rendered.keys())

        # Low numbers (< 201) ONLY match when used as a question name, NOT as counts ("at most 3", "all 9 incomplete ones", "wrongly stopped 11")
        self.assertEqual(g.extract_referenced_open_numbers("Questions 3, 8, and 15 need answers.", open_nums, rendered), [3, 8, 15])
        self.assertEqual(g.extract_referenced_open_numbers("Still waiting: 3, 8, 15. Also #9.", open_nums, rendered), [3, 8, 9, 15])
        self.assertEqual(g.extract_referenced_open_numbers("15 is still waiting for you.", open_nums, rendered), [15])
        self.assertEqual(g.extract_referenced_open_numbers("I need 3, 8 and 15 from you.", open_nums, rendered), [3, 8, 15])
        self.assertEqual(g.extract_referenced_open_numbers("Passing on your yes to 9.", open_nums, rendered), [9])
        self.assertEqual(g.extract_referenced_open_numbers("Items 201-203 need answers.", open_nums, rendered), [201, 202, 203])
        self.assertEqual(g.extract_referenced_open_numbers("201. Short summary without full text.", open_nums, rendered), [201])
        # Legacy numbered summary WITH title word IS caught (plain and bolded index)
        self.assertEqual(g.extract_referenced_open_numbers("1. Indoor freezer — battery dead.\n**15.** Reviewers reread?", open_nums, rendered), [1, 15])
        # Counts and Main's live false-alarm message MUST pass and log ambiguous low numbers without blocking
        fa_text = (
            'With this morning\'s question numbers, it caught all 9 incomplete ones and stopped none wrongly. '
            'With the current low numbers, it would have wrongly stopped 11, for ordinary counts like "at most 3".'
        )
        found_fa, amb_fa = g.extract_open_numbers_with_ambiguous(fa_text, open_nums, rendered)
        self.assertEqual(found_fa, [])
        self.assertEqual(amb_fa, [3, 11])
        # Legacy numbered prose steps WITHOUT title word are NOT false alarms
        self.assertEqual(
            g.extract_referenced_open_numbers(
                "1. You drag a card to another column in Plane.\n2. A small program checks Plane every minute.\n"
                "**1. First, the board.** Each card also shows how far along it is.\n"
                "18 of today's 19 questions passed. I read all 19 open questions between 7–8 am (1 to 2 hours).",
                open_nums,
                rendered,
            ),
            [],
        )
        # Ordinary numbers (times, percentages, PRs, tickets, dates, code spans, units) pass
        self.assertEqual(
            g.extract_referenced_open_numbers(
                "At 10:06 am Claude was 201% used on PR #202 and AGENT-201 (`201` lines, 203 minutes, Dec 1).",
                open_nums,
                rendered,
            ),
            [],
        )

    def test_pasted_cards_pass_single_multiple_and_with_surrounding_prose(self) -> None:
        rendered = {1: CARD_1_RENDERED, 2: "**2. Question**\nPhone notice\n", 201: CARD_201_RENDERED, 202: CARD_202_RENDERED}

        # Single pasted card with Main's own words AND an outside numbered prose list (1., 2.) must NOT trigger open cards 1 or 2 (4-neon-2)
        single_reply = (
            "Two updates first:\n"
            "1. You drag a card to another column in Plane.\n"
            "2. A small program checks Plane every minute.\n\n"
            "And here is the privacy question you asked about:\n\n"
            + CARD_201_RENDERED
            + "\nReply with `201 block` if you agree."
        )
        mentioned, missing, _ = g.find_missing_cards(single_reply, rendered)
        self.assertEqual(mentioned, [201])
        self.assertEqual(missing, [])

        # Multiple pasted cards (including 202 which has inline "1." and "2." steps!) must NOT trigger open card 1 or 2
        multi_reply = (
            "Two questions are waiting for you:\n\n"
            "## 201.\n"
            + g.owner_facing_card_text(CARD_201_RENDERED)
            + "\n\nAnd the stop order:\n\n"
            "## 202.\n"
            + g.owner_facing_card_text(CARD_202_RENDERED)
            + "\n\nLet me know your answers."
        )
        mentioned, missing, _ = g.find_missing_cards(multi_reply, rendered)
        self.assertEqual(mentioned, [201, 202])
        self.assertEqual(missing, [])

        # Pasted card followed by an UNFINISHED heading/list for another open question MUST still catch the unfinished one (1-neon-1 / 1-astra-2)
        mixed_reply = (
            "Here is 201 in full:\n\n"
            + CARD_201_RENDERED
            + "\n\n## 15. How much should reviewers reread?\nShort summary only.\n\n1. Indoor freezer — battery dead."
        )
        mentioned_mix, missing_mix, _ = g.find_missing_cards(mixed_reply, {**rendered, 15: CARD_15_RENDERED})
        self.assertEqual(mentioned_mix, [1, 15, 201])
        self.assertEqual(missing_mix, [1, 15])

    def test_truncated_or_altered_card_fails(self) -> None:
        rendered = {201: CARD_201_RENDERED}

        # Missing Opened:
        _, missing, _ = g.find_missing_cards(CARD_201_RENDERED.replace("Opened: 28 Dec\n", ""), rendered)
        self.assertEqual(missing, [201])

        # Missing After your answer:
        _, missing, _ = g.find_missing_cards(
            CARD_201_RENDERED.replace("After your answer: Home server app privacy (AGENT-610)\n", ""),
            rendered,
        )
        self.assertEqual(missing, [201])

        # Missing one choice
        _, missing, _ = g.find_missing_cards(
            CARD_201_RENDERED.replace("- rule-only: Agents must ask, no enforcement\n", ""),
            rendered,
        )
        self.assertEqual(missing, [201])

        # Altered recommendation
        _, missing, _ = g.find_missing_cards(CARD_201_RENDERED.replace("→ Block.", "→ No."), rendered)
        self.assertEqual(missing, [201])


class AgentCheckStopIntegrationTests(unittest.TestCase):
    def _make_env(self, td: Path, *, cards_json_exit: int = 0) -> tuple[dict[str, str], Path]:
        st = td / "state/agent-ops"
        st.mkdir(parents=True)
        (st / "main-thread-id").write_text("main-tid-123\n", encoding="utf-8")
        fake_fv = _write_exe(
            td / "fleet-view",
            f"""#!/usr/bin/env python3
import json, sys
if "--cards-json" in sys.argv:
    if {cards_json_exit} != 0:
        sys.stderr.write("open-items crashed\\n")
        sys.exit({cards_json_exit})
    print(json.dumps({{"cards": {{
        "15": {CARD_15_RENDERED!r},
        "201": {CARD_201_RENDERED!r},
        "202": {CARD_202_RENDERED!r},
    }}}}))
    sys.exit(0)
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

    def test_main_silent_claims_still_requires_full_decision_text(self):
        with tempfile.TemporaryDirectory() as raw:
            td = Path(raw)
            env, _ = self._make_env(td)
            config = json.loads((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text())
            config["reply_chats"] = {"main": "count", "coordinator": "once"}
            route = td / "routing.json"
            route.write_text(json.dumps(config))
            env["AGENT_CHECK_ROUTING_FILE"] = str(route)
            result = self._run_agent_check_stop(env, {"session_id": "s1", "last_assistant_message": "Question 201 is open."})
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("## 201.", result.stderr)

    def test_native_main_session_requires_decision_text_on_first_stop_and_logs_retry(self):
        with tempfile.TemporaryDirectory() as raw:
            td = Path(raw)
            env, log = self._make_env(td)
            env.pop("T3CODE_THREAD_ID", None)
            home = td / "t3"
            env["T3CODE_HOME"] = str(home)
            t3_store.add(home, "orchestration_v2_projection_provider_threads",
                         provider_thread_id="provider-main", thread_id="main-tid-123", driver="codex",
                         provider_instance_id="codex", updated_at="2026-12-29T00:00:00Z",
                         payload_json=json.dumps({"nativeThreadRef": {"nativeId": "native-main"}}))
            config = json.loads((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text())
            config["reply_chats"] = {"main": "count", "coordinator": "once"}
            route = td / "routing.json"
            route.write_text(json.dumps(config))
            env["AGENT_CHECK_ROUTING_FILE"] = str(route)
            payload = {"session_id": "native-main", "last_assistant_message": "Question 201 is open."}
            result = self._run_agent_check_stop(env, payload)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("## 201.", result.stderr)
            retry = self._run_agent_check_stop(env, {**payload, "stop_hook_active": True})
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(json.loads(log.read_text().splitlines()[-1])["outcome"], "retry-still-missing")

    def test_agent_check_stop_refuses_incomplete_passes_corrected_retry_and_matches_cursor_regex(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "cursor_agent_check",
            REPO / "dot_local/share/agent-harness/hooks/executable_cursor_agent_check.py",
        )
        assert spec and spec.loader
        cursor_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cursor_mod)

        with tempfile.TemporaryDirectory() as raw:
            td = Path(raw)
            env, log_path = self._make_env(td)

            # 1. Incomplete mention of 15 and 201 is refused (exit 2) with Cursor-compatible prefix & paste-ready text
            res = self._run_agent_check_stop(
                env,
                {"session_id": "s1", "last_assistant_message": "15 and 201 are still waiting for you."},
            )
            self.assertEqual(res.returncode, 2, msg=res.stderr)
            self.assertIsNotNone(cursor_mod.REFUSAL_RE.search(res.stderr), msg=res.stderr)
            self.assertIn("## 15.", res.stderr)
            self.assertIn("## 201.", res.stderr)

            # 2. Corrected retry pasting both finished cards passes (exit 0, outcome=pass-retry)
            res_fixed_retry = self._run_agent_check_stop(
                env,
                {
                    "session_id": "s1",
                    "stop_hook_active": True,
                    "last_assistant_message": "Here are both in full:\n\n" + CARD_15_RENDERED + "\n\n" + CARD_201_RENDERED,
                },
            )
            self.assertEqual(res_fixed_retry.returncode, 0, msg=res_fixed_retry.stderr)

            # 3. Still-incomplete retry logs retry-still-missing and exits 0 (no infinite loop)
            res_bad_retry = self._run_agent_check_stop(
                env,
                {"session_id": "s1", "stop_hook_active": True, "last_assistant_message": "Still waiting on 201."},
            )
            self.assertEqual(res_bad_retry.returncode, 0)

            # 4. Non-Main thread skips completely
            env_other = dict(env, T3CODE_THREAD_ID="other-thread-999")
            res_other = self._run_agent_check_stop(
                env_other,
                {"session_id": "s2", "last_assistant_message": "201 is waiting."},
            )
            self.assertEqual(res_other.returncode, 0)

            events = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([e["outcome"] for e in events], ["continue", "pass-retry", "retry-still-missing"])
            for e in events:
                self.assertEqual(e["action"], "main-reply-guard")
                self.assertTrue(e["id"])
                self.assertIn("duration_ms", e)
                self.assertIn("ambiguous_low_numbers", e)

    def test_agent_check_stop_logs_cards_json_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            td = Path(raw)
            env, log_path = self._make_env(td, cards_json_exit=1)
            res = self._run_agent_check_stop(
                env,
                {"session_id": "s-err", "last_assistant_message": "201 is waiting."},
            )
            self.assertEqual(res.returncode, 0)
            events = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["outcome"], "error-open-items")
            self.assertIn("fleet-view --cards-json exited 1", events[0]["error"])


if __name__ == "__main__":
    unittest.main()

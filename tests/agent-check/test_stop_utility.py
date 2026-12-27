"""Pure Stop policy and weekly grading, plus the real CLI against the scripted model endpoint."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

from test_agent_check import CLI, PKG, _StubHandler

sys.path.insert(0, str(PKG.parent))
from agent_check.domain.models import STOP_RULES, stop_claims, stop_skip, refusal_guidance
from agent_check.domain.routing import default_routing_config, parse_routing_config, routing_config_to_dict
from agent_check.usecases.engine import scrub_secrets
from agent_check.usecases.utility_sample import Grade, summarize, recent_refusals, retries

ASSERTION = "unverified-assertion"
MATH = "quantitative-show-work"


class StopPolicy(unittest.TestCase):
    def test_first_hand_clause_after_relay_still_needs_both_checks(self):
        claims = stop_claims("The reviewer reports 6 passes, so I deployed 3 services.")
        self.assertIn("I deployed 3 services.", claims)
        for name in STOP_RULES:
            self.assertIsNone(stop_skip(name, claims))

    def test_relay_keeps_its_continuation_and_quoted_lines(self):
        for relay in ("The reviewer says the build is green. It ran 45 tests and all passed.",
                      "Subagent: I ran 45 tests. All passed.",
                      "Subagent:\n> I ran 45 tests.\n> All passed.",
                      "> Subagent: Build is green.\n> I ran 45 tests.\n> All passed."):
            with self.subTest(relay=relay):
                self.assertEqual(stop_claims(relay), "")
                self.assertEqual(stop_claims(relay + "\nI deployed 3 services."), "I deployed 3 services.")

    def test_metric_labels_do_not_establish_attribution(self):
        for label in ("Tool calls: 14", "Thread pool: 24 workers", "Worker count: 8"):
            with self.subTest(label=label):
                self.assertEqual(stop_claims(label), label)

    def test_legacy_routing_ignores_only_retired_questions(self):
        config = default_routing_config()
        raw = routing_config_to_dict(config)
        questions = raw["roles"]["stop"]["questions"]
        questions.update({"unlinked-report": {}, "unvouched-artifact": None})
        self.assertEqual(parse_routing_config(raw), config)
        questions["typo"] = {}
        with self.assertRaises(ValueError):
            parse_routing_config(raw)

    def test_attribution_is_local_to_the_relay(self):
        for relay in ('> Subagent: "I ran 45 tests."', "The other thread reports 3 failures.",
                      "According to the reviewer, all 6 passed.", "Tool output: 11 passed",
                      "Per the builder, 3 passed.", "From thread alpha: 2 failures.",
                      "[subagent] 2 failed", "Thread alpha: all 3 passed."):
            self.assertFalse(stop_claims(relay), relay)
            for name in STOP_RULES:
                self.assertEqual(stop_skip(name, stop_claims(relay)), "skipped-relay")
            self.assertEqual(stop_claims(relay + "\nI shipped it."), "I shipped it.")
        self.assertEqual(stop_claims("The agent says it passed. I ran 3 tests."), "I ran 3 tests.")
        self.assertEqual(stop_claims("The agent says it passed, but I found 5 failures."), "I found 5 failures.")
        for claim in ("I verified the agent output.", "The thread pool handles 24 workers.", "I ran 2 tests."):
            self.assertEqual(stop_claims(claim), claim)

    def test_numbers_are_checked_after_attribution(self):
        self.assertEqual(stop_skip(MATH, stop_claims("Thread: 42 runs\nI shipped it.")), "skipped-no-numbers")
        self.assertIsNone(stop_skip(ASSERTION, "I shipped it."))
        for claim in ("Up 5%", "１２ tests"):
            self.assertIsNone(stop_skip(MATH, claim))

    def test_only_reference_digits_are_ignored(self):
        refs = "Merged PR #2051 for AGENT-467 at 2963d6ff. See src/v2/foo.py:42:3 and #12."
        for text in (refs, "See `foo.py:42-47`", "Head a123bcd", "Head " + "aa01" * 10):
            self.assertEqual(stop_skip(MATH, text), "skipped-no-numbers", text)
            self.assertIsNone(stop_skip(ASSERTION, text))
        for amount in ("3 tests", "12.5%", "90ms", "2 min", "12345678 rows", "1234567B", "1e6", "0", "１２ failures"):
            self.assertIsNone(stop_skip(MATH, refs + " " + amount), amount)

    def test_explicit_commit_references_and_rates(self):
        for ref in ("Merged commit 714645283.", "Merged commit 844195e06.", "SHA: 1234567",
                    "HEAD 1234567", "rev 714645283", "base 844195e06", "repo@1234567"):
            self.assertEqual(stop_skip(MATH, ref), "skipped-no-numbers", ref)
        for metric in ("1000000b/s", "1000000/s", "1000000ms", "1000000kb", "1000000mb",
                       "1000000gb", "714645283", "844195e06", "head 1000000b/s"):
            self.assertIsNone(stop_skip(MATH, metric), metric)

    def test_refusals_describe_the_gap_and_the_fix(self):
        for rule, phrases in ((ASSERTION, ("without evidence", "cite its output", "match the evidence or remove it")),
                              (MATH, ("without", "arithmetic", "source", "Verify each input", "State assumptions"))):
            guidance = refusal_guidance(rule)
            for phrase in phrases:
                self.assertIn(phrase, guidance)
            self.assertNotIn("disable", guidance)
            self.assertNotIn("agent-check mode", guidance)


class UtilityPolicy(unittest.TestCase):
    def test_credentials_are_removed_from_judge_text(self):
        secrets = ["github_pat_" + "fake_token_123", "sk-test-key", "AKIA" + "TEST" * 4,
                   "bEaReR abc.def-123_+/==", "op://vault/item/field",
                   *[f"gh{kind}_fake123" for kind in "pousr"],
                   *[f"xox{kind}-fake-123" for kind in "baprs"]]
        for secret in secrets:
            self.assertEqual(scrub_secrets(f"task-12 used {secret} safely"), "task-12 used [REDACTED] safely")

    def test_strict_boundaries_and_missing_evidence(self):
        grades = [Grade(i < 3, i < 5) for i in range(20)]
        exact = summarize(ASSERTION, grades)
        self.assertEqual((exact["upheld_rate"], exact["tool_check_rate"]), (0.15, 0.25))
        self.assertFalse(exact["course_change_triggered"])
        self.assertTrue(summarize(ASSERTION, [Grade(True, False)])["course_change_triggered"])
        self.assertTrue(summarize(ASSERTION, [Grade(False, True)])["course_change_triggered"])
        self.assertFalse(summarize(MATH, [Grade(True, False)])["course_change_triggered"])
        self.assertTrue(summarize(MATH, [Grade(True, False, True)])["course_change_triggered"])
        empty = summarize(ASSERTION, [])
        self.assertIsNone(empty["upheld_rate"])
        self.assertIsNone(empty["tool_check_rate"])
        self.assertFalse(empty["course_change_triggered"])

    def test_window_and_rule_filter(self):
        now = datetime(2026, 12, 17, tzinfo=timezone.utc)
        row = dict(rule=MATH, action="stop", outcome="refused", session="s", action_id="a",
                   utc=(now - timedelta(days=7)).isoformat())
        others = [dict(row, **override) for override in (
            {"utc": "bad"}, {"utc": "2026-12-18T00:00:00Z"}, {"utc": "2026-12-09T23:59:59Z"},
            {"action": "bench"}, {"outcome": "pass"}, {"rule": "claim-check"})]
        self.assertEqual([r.action_id for r in recent_refusals([row, *others], now)], ["a"])

    def test_native_stop_retries_keep_tools_and_user_boundaries(self):
        reason = f"agent-check [{ASSERTION} / playbook:752e92b4]: verify"
        stamp = "2026-12-17T00:00:00Z"
        def claude(role, content):
            return dict(timestamp=stamp, type=role, message=dict(role=role, content=content))
        def pi(role, content):
            return dict(claude(role, content), type="message")
        def ag(source, kind, text):
            return dict(source=source, type=kind, content=text, created_at=stamp)
        for first, prompt, tool, followup, last, user in (
            (claude("assistant", [{"type":"text","text":"first"}]),
             claude("user", "Stop hook feedback:\n[agent-check stop]: " + reason),
             claude("assistant", [{"type":"tool_use"}]), claude("user", [{"type":"tool_result"}]),
             claude("assistant", [{"type":"text","text":"last"}]), claude("user", "new question")),
            (pi("assistant", "first"), pi("user", reason), pi("assistant", [{"type":"toolCall"}]),
             pi("toolResult", "output"), pi("assistant", "last"), pi("user", "new question")),
            (ag("MODEL", "PLANNER_RESPONSE", "first"), ag("SYSTEM", "SYSTEM_MESSAGE", "Stop hook blocked termination: " + reason),
             dict(ag("MODEL", "PLANNER_RESPONSE", ""), tool_calls=[{"name":"shell"}]), ag("MODEL", "GENERIC", "output"),
             ag("MODEL", "PLANNER_RESPONSE", "last"), ag("USER_EXPLICIT", "USER_INPUT", "new question")),
        ):
            retry, = retries([first, prompt, tool, followup, last])
            self.assertEqual((retry.original, retry.rule, retry.revision, retry.tool_check), ("first", ASSERTION, "last", True))
            self.assertFalse(list(retries([first, prompt, user, last])))
            self.assertFalse(list(retries([first, user, last])))

    def test_claude_grades_the_last_reply_after_narration_and_tools(self):
        def row(role, content):
            return dict(type=role, timestamp="2026-12-17T00:00:00Z", message=dict(role=role, content=content))

        turn = [row("assistant", "original"),
                row("user", f"Stop hook feedback:\nagent-check [{ASSERTION} / playbook:abc]: verify"),
                row("assistant", "I will check."), row("assistant", [{"type": "tool_use"}]),
                row("user", [{"type": "tool_result"}]), row("assistant", "Checking results."),
                row("assistant", "Final correction.")]
        for end in ([], [row("user", "next question"), row("assistant", "unrelated")]):
            retry, = retries(turn + end)
            self.assertEqual((retry.original, retry.revision, retry.tool_check), ("original", "Final correction.", True))
        self.assertFalse(list(retries(turn[:5])))

    def test_no_crossing_user_turns_or_counting_earlier_tools(self):
        events = transcript(["first", "retry"], tool=False)
        self.assertFalse(next(retries(events)).tool_check)
        self.assertEqual(list(retries(events[:-1] + [dict(events[2], payload=message("user", "new question")), events[-1]])), [])
        self.assertEqual(list(retries(events[:-1])), [])


def message(role, text):
    return {"type": "message", "role": role, "phase": "final_answer", "content": [{"text": text}]}


def transcript(texts, tool=True):
    hook = f'<hook_prompt hook_run_id="stop:3:test">agent-check [{ASSERTION} / playbook:752e92b4]: verify</hook_prompt>'
    calls = [{"type": "function_call", "name": "exec_command"}]
    items = [*calls, message("assistant", texts[0]), message("user", hook), *(calls if tool else []), message("assistant", texts[1])]
    return [{"timestamp": "2026-12-17T00:00:00Z", "type": "response_item", "payload": p} for p in items]


class UtilityCLI(unittest.TestCase):
    def test_grade_real_stop_refusal_write_summary_and_log_model_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            sessions = home / ".codex/sessions"
            sessions.mkdir(parents=True)
            state = home / ".local/state/agent-ops"
            session = "01a28000-1234-1234-abcd-000000000000"
            server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            _StubHandler.behavior = "ok"
            _StubHandler.requests_seen = []
            env = dict(HOME=folder, PATH=os.environ["PATH"], CODEX_THREAD_ID=session, T3CODE_THREAD_ID="thread-test",
                       OPENROUTER_API_KEY="test-local", AGENT_CHECK_ALLOW_TEST_LOOPBACK="1",
                       OPENROUTER_API_BASE=f"http://127.0.0.1:{server.server_port}/api/v1/systemone")

            def cli(*args, text=""):
                return subprocess.run([CLI, *args], input=text, env=env, capture_output=True, text=True, timeout=10)

            state.mkdir(parents=True)
            (state / "modes.json").write_text(json.dumps({"unlinked-report": "once", "unvouched-artifact": "obsolete"}))
            self.assertNotIn("unlinked-report", cli("mode", "status").stdout)
            relay = "The reviewer says the build is green. It ran 45 tests and all passed."
            self.assertEqual(cli("stop", "--rule", ASSERTION, "--rule", MATH, text=relay).returncode, 0)
            self.assertEqual(cli("stop", "--rule", MATH, text="See foo.py:42 in 2963d6ff for PR #2051 (AGENT-467).").returncode, 0)
            skipped = [json.loads(line) for line in (state / "agent-check.jsonl").read_text().splitlines()]
            self.assertEqual([r["outcome"] for r in skipped], ["skipped-relay", "skipped-relay", "skipped-no-numbers"])
            self.assertTrue(all(r["attempts"] == r["input_tokens"] == r["output_tokens"] == 0 for r in skipped))
            self.assertEqual(_StubHandler.requests_seen, [])
            mixed = "The reviewer reports 6 passes, so I deployed 3 services."
            self.assertEqual(cli("stop", "--rule", ASSERTION, "--rule", MATH, text=mixed).returncode, 0)
            self.assertEqual(_StubHandler.requests_seen[-1]["state"]["text"], mixed)
            self.assertEqual(set(_StubHandler.requests_seen[-1]["questions"]), set(STOP_RULES))
            original = "T3 Code doesn't have workflows. SCORE=0.91"
            before = datetime.now(timezone.utc)
            stop = cli("stop", "--rule", ASSERTION, text=original)
            self.assertEqual(stop.returncode, 2, stop.stderr)
            self.assertNotIn("disable", stop.stderr)
            token = "github_pat_" + "synthetic_123456"
            events = transcript([original + " " + token, "I checked and corrected it."])
            events[1]["timestamp"] = before.isoformat()
            events[2]["payload"]["content"][0]["text"] = f'<hook_prompt hook_run_id="stop:3:test">{stop.stderr}</hook_prompt>'
            for event in events[2:]:
                event["timestamp"] = datetime.now(timezone.utc).isoformat()
            (sessions / f"rollout-2026-12-16T00-00-00-{session}.jsonl").write_text("".join(json.dumps(e)+"\n" for e in events))
            result = cli("utility-sample")
            self.assertEqual(result.returncode, 0, result.stderr)
            output = state / "agent-check-utility.jsonl"
            rows = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual([r["rule"] for r in rows], [ASSERTION, MATH])
            self.assertEqual([r["sampled"] for r in rows], [1, 0])
            self.assertEqual((rows[0]["window_days"], rows[0]["tool_check_rate"], rows[0]["upheld_rate"]), (7, 1, 1))
            self.assertEqual(rows[0]["input_tokens"], 120)
            self.assertNotIn(original, output.read_text() + result.stdout)
            self.assertEqual(len(_StubHandler.requests_seen), 3)
            request = _StubHandler.requests_seen[-1]
            self.assertIn("upheld", request["questions"])
            self.assertNotIn(token, json.dumps(request))
            self.assertIn(original + " [REDACTED]", request["state"]["text"])
            math = cli("stop", "--rule", MATH, text="SCORE=0.92 This saves 17%.")
            self.assertEqual(math.returncode, 2)
            self.assertIn("arithmetic", math.stderr)
            self.assertNotIn("disable", math.stderr)
            _StubHandler.behavior = "badjson"
            self.addCleanup(setattr, _StubHandler, "behavior", "ok")
            self.assertNotEqual(cli("utility-sample").returncode, 0)
            lines = output.read_text().splitlines()
            self.assertEqual(len(lines), 4)
            failed = json.loads(lines[2])
            self.assertEqual(json.loads(lines[3])["unmatched"], 1)
            self.assertEqual(failed["errors"], 1)
            self.assertIsNone(failed["upheld_rate"])

            _StubHandler.behavior = "ok"
            # The same refusal can be recovered from each native session layout, in isolation.
            next(sessions.glob("*.jsonl")).unlink()
            for relative, records in (
                (f".claude/projects/project/{session}.jsonl", [
                    dict(type="assistant", message=dict(role="assistant", content=original)),
                    dict(type="user", message=dict(role="user", content="Stop hook feedback:\n" + stop.stderr)),
                    dict(type="assistant", message=dict(role="assistant", content="corrected"))]),
                (f".pi/agent/sessions/project/date_{session}.jsonl", [
                    dict(type="message", message=dict(role=role, content=content))
                    for role, content in (("assistant", original), ("user", stop.stderr), ("assistant", "corrected"))]),
                (f".gemini/antigravity-cli/brain/{session}/.system_generated/logs/transcript_full.jsonl", [
                    dict(type="PLANNER_RESPONSE", source="MODEL", content=original),
                    dict(type="SYSTEM_MESSAGE", source="SYSTEM", content="Stop hook blocked termination: " + stop.stderr),
                    dict(type="PLANNER_RESPONSE", source="MODEL", content="corrected")]),
            ):
                path = home / relative
                path.parent.mkdir(parents=True)
                path.write_text("".join(json.dumps(dict(row, timestamp=events[i + 1]["timestamp"])) + "\n"
                                        for i, row in enumerate(records)))
                result = cli("utility-sample")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout.splitlines()[0])["sampled"], 1, relative)
                path.unlink()


if __name__ == "__main__":
    unittest.main()

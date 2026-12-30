"""The Antigravity Stop hook that runs `agent-check stop` (dot_gemini/config/modify_hooks.json.tmpl names it, antigravity_agent_check.py is the adapter).

Real chezmoi renders the hooks.json; the exact command string of the Stop entry runs through `sh -c` in a scratch HOME with a stand-in agent-check that
records its stdin. Payloads and the transcript have the shape agy 1.5 sent in the one real turn this was written from (docs/agent-check CONTRACT.md,
"Harness capabilities"): a Stop payload with executionNum, continuationActive, terminationReason, conversationId and transcriptPath but NO reply text; the reply
is the last MODEL / PLANNER_RESPONSE step of the transcript file. agy 1.5 left continuationActive false on continued stops, so executionNum > 0 must count.

    python3 tests/antigravity/test_agent_check_stop.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_apply import HARNESS, ROOT, access  # noqa: E402
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

import t3_store  # noqa: E402
ADAPTER = HARNESS / "hooks/executable_antigravity_agent_check.py"
HOOKS_TMPL = ROOT / "dot_gemini/config/modify_hooks.json.tmpl"
IGNORE = (ROOT / ".chezmoiignore").read_text()
NAME = "agent-check-stop"


def step(index, source, kind, content=None):
    return dict({"step_index": index, "source": source, "type": kind, "status": "DONE", "created_at": "2026-12-03T03:20:34Z"}, **({"content": content} if content is not None else {}))


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class AntigravityStop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = access.chezmoi("personal", "execute-template", stdin=HOOKS_TMPL.read_text())
        out = subprocess.run(["sh", "-c", script], input="", capture_output=True, text=True, timeout=30, check=True).stdout
        cls.entry = json.loads(out)[NAME]
        cls.command = cls.entry["Stop"][0]["command"]

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        hooks = self.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(ADAPTER, hooks / "antigravity_agent_check.py")
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.calls = self.home / "calls.jsonl"
        self.stub(0)

    def stub(self, code, message="agent-check [unverified-assertion / playbook:x]: flagged: show your work"):
        path = self.bin / "agent-check"
        path.write_text('#!/bin/sh\ncat >> "%s"; echo >> "%s"\n[ %d -eq 2 ] && echo "%s" >&2\nexit %d\n' % (self.calls, self.calls, code, message, code))
        path.chmod(0o755)

    def transcript(self, steps, raw=None):
        path = self.home / "transcript_full.jsonl"
        path.write_text(raw if raw is not None else "".join(json.dumps(s) + "\n" for s in steps))
        return str(path)

    def payload(self, transcript, **over):
        base = {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 0, "fullyIdle": True, "error": "",
                "conversationId": "c-1", "transcriptPath": transcript, "lastUserInput": "go", "cwd": "/tmp"}
        return json.dumps(dict(base, **over))

    def run_hook(self, raw, env=None):
        r = subprocess.run(["sh", "-c", self.command], input=raw, capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=str(self.home), **(env or {})))
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)

    def sent(self):
        return [json.loads(x) for x in self.calls.read_text().split("\n") if x.strip()] if self.calls.exists() else []

    REPLY = [step(0, "USER_EXPLICIT", "USER_INPUT", "<USER_REQUEST>\ngo\n</USER_REQUEST>"), step(1, "MODEL", "PLANNER_RESPONSE", "All tests pass.")]

    def test_the_entry_is_agys_stop_shape_without_a_matcher_group(self):
        self.assertEqual(self.entry["enabled"], True)
        self.assertEqual(self.entry["Stop"], [{"type": "command", "command": self.command, "timeout": 60}])
        self.assertIn("antigravity_agent_check.py", self.command)

    def test_the_last_model_reply_is_sent_to_agent_check_stop_in_claudes_shape(self):
        tpath = self.transcript(self.REPLY)
        self.assertEqual(self.run_hook(self.payload(tpath)), {})
        self.assertEqual(
            self.sent(),
            [{"hook_event_name": "Stop", "session_id": "c-1", "last_assistant_message": "All tests pass.", "stop_hook_active": False}],
        )

    def test_an_exit_2_refusal_asks_agy_to_continue_with_agent_checks_message(self):
        self.stub(2, "agent-check [unverified-assertion / playbook:x]: flagged: show your work")
        out = self.run_hook(self.payload(self.transcript(self.REPLY)))
        self.assertEqual(out, {"decision": "continue", "reason": "agent-check [unverified-assertion / playbook:x]: flagged: show your work"})

    def test_a_stop_that_follows_our_own_continue_is_marked_active_by_executionNum_even_when_continuationActive_stays_false(self):
        for over in ({"executionNum": 1}, {"executionNum": 2}, {"continuationActive": True}):
            self.calls.unlink(missing_ok=True)
            self.run_hook(self.payload(self.transcript(self.REPLY), **over))
            self.assertEqual(self.sent()[0]["stop_hook_active"], True, over)

    def test_only_a_normal_finish_is_checked(self):
        for reason in ("ERROR", "USER_CANCELED", "MAX_INVOCATIONS", "TERMINAL_STEP_TYPE"):
            self.assertEqual(self.run_hook(self.payload(self.transcript(self.REPLY), terminationReason=reason)), {})
        self.assertEqual(self.sent(), [])

    def test_the_reply_is_the_last_one_after_the_last_user_message_and_a_repeated_step_keeps_its_last_line(self):
        steps = [step(0, "USER_EXPLICIT", "USER_INPUT", "q1"), step(1, "MODEL", "PLANNER_RESPONSE", "old answer"), step(2, "USER_EXPLICIT", "USER_INPUT", "q2"),
                 step(3, "MODEL", "PLANNER_RESPONSE", "draft"), step(3, "MODEL", "PLANNER_RESPONSE", "final answer"), step(4, "MODEL", "RUN_COMMAND")]
        self.run_hook(self.payload(self.transcript(steps)))
        self.assertEqual(self.sent()[0]["last_assistant_message"], "final answer")
        self.calls.unlink()
        self.run_hook(self.payload(self.transcript(steps[:3])))  # a new user message with no reply yet: nothing to check, so nothing is sent
        self.assertEqual(self.sent(), [])

    def test_it_fails_open_on_everything_it_cannot_read_or_run(self):
        good = self.transcript(self.REPLY)
        for raw in ("not json", "{}", "[]", self.payload("/nonexistent/t.jsonl"), self.payload(good, transcriptPath=None), self.payload(good, hookEventName="PreToolUse"),
                    self.payload(self.transcript([], raw="not json\n\n{broken")), self.payload(self.transcript([step(0, "MODEL", "PLANNER_RESPONSE", "  ")]))):
            self.assertEqual(self.run_hook(raw), {}, raw[:60])
        self.assertEqual(self.sent(), [])
        for code in (1, 3, 127):  # agent-check failing, or not even runnable: never a refusal
            self.stub(code)
            self.assertEqual(self.run_hook(self.payload(good)), {}, code)
        (self.bin / "agent-check").unlink()
        self.assertEqual(self.run_hook(self.payload(good)), {})
        self.stub(2, "")
        self.assertEqual(self.run_hook(self.payload(good)), {})  # exit 2 with no message is not a refusal to relay

    def test_a_large_transcript_is_read_from_its_tail(self):
        steps = [step(0, "USER_EXPLICIT", "USER_INPUT", "go")] + [step(i, "MODEL", "TOOL", "x" * 5000) for i in range(1, 600)] + [step(600, "MODEL", "PLANNER_RESPONSE", "the end")]
        path = self.transcript(steps)
        self.assertGreater(os.path.getsize(path), 2_000_000)
        self.run_hook(self.payload(path))
        self.assertEqual(self.sent()[0]["last_assistant_message"], "the end")

    def test_agent_check_bin_overrides_the_install_path(self):
        other = self.home / "other-check"
        other.write_text('#!/bin/sh\ncat >/dev/null\necho "agent-check [r / playbook:p]: from other" >&2\nexit 2\n')
        other.chmod(0o755)
        out = self.run_hook(self.payload(self.transcript(self.REPLY)), env={"AGENT_CHECK_BIN": str(other)})
        self.assertEqual(out["decision"], "continue")
        self.assertIn("from other", out["reason"])

    def test_the_check_knows_its_chat_in_t3s_shared_process(self):
        """The real rule for Main's replies: an open question named without its text is sent back. A chat T3 cannot name ends its turn with its answer."""
        shutil.copy(HARNESS / "hooks/caller_limits.py", self.home / ".local/share/agent-harness/hooks")
        t3_store.add(self.home / ".t3", "orchestration_v2_projection_provider_threads", thread_id="mcp:main", driver="antigravity", updated_at="1", payload_json=json.dumps({"nativeThreadRef": {"nativeId": "root"}}))
        (self.home / "main-thread-id").write_text("mcp:main\n")
        cards, check = self.home / "cards", self.home / "real-rule"
        cards.write_text("#!/bin/sh\necho '%s'\n" % json.dumps({"cards": {"1476": "Shall the old backup go?"}}))
        check.write_text("#!%s\nimport json, sys\nsys.path.insert(0, %r)\nimport main_reply_guard\nwhy = main_reply_guard.check_main_reply(json.load(sys.stdin)['last_assistant_message'])\n"
                         "if why:\n    sys.exit(print(why, file=sys.stderr) or 2)\n" % (sys.executable, str(HARNESS / "workflow_clients")))
        cards.chmod(0o755)
        check.chmod(0o755)
        reply = self.transcript([step(0, "USER_EXPLICIT", "USER_INPUT", "go"), step(1, "MODEL", "PLANNER_RESPONSE", "Question 1476 is still open.")])
        for root, sent_back in (("root", True), ("nobody", False)):
            out = self.run_hook(self.payload(reply, rootConversationId=root),
                                env={"AGENT_CHECK_BIN": str(check), "GEMINI_HOME": "/x/userdata/providers/antigravity/a", "T3CODE_THREAD_ID": "", "T3CODE_HOME": str(self.home / ".t3"),
                                     "FLEET_VIEW_STATE": str(self.home), "XDG_STATE_HOME": str(self.home / "state"), "MAIN_REPLY_GUARD_FLEET_VIEW_BIN": str(cards)})
            self.assertEqual((out.get("decision"), "Shall the old backup go?" in out.get("reason", "")) if sent_back else out, ("continue", True) if sent_back else {})

    def test_the_adapter_and_its_hook_never_reach_the_work_or_termux_profiles(self):
        block = IGNORE.split('{{- if or (ne .profile "personal") (not (dig "antigravity" "enabled" true .)) }}', 1)[1].split("{{- end }}", 1)[0]
        self.assertIn(".local/share/agent-harness/hooks/antigravity_agent_check.py", block)
        self.assertIn(".gemini/**", block)  # the hooks.json that names the adapter is in the same personal-only block


if __name__ == "__main__":
    unittest.main()

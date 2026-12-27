#!/usr/bin/env python3
"""Tests for the Cursor agent-check relay (dot_local/share/agent-harness/hooks/executable_cursor_agent_check.py, deployed as cursor_agent_check.py).

`afterAgentResponse` saves the reply, `stop` reads it and runs `agent-check stop`. The tests run the real relay as `python3 -I`, as the hook entry does, with a
stub `agent-check` (AGENT_CHECK_BIN) that records its argv and stdin. The payload fields are the ones read from the installed cursor-agent bundle.

    python3 tests/cursor/test_cursor_agent_check.py -v
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
from fake_clock import Hold  # noqa: E402
import inproc  # noqa: E402
import old_suite  # noqa: E402
import t3_store  # noqa: E402

RELAY = REPO / "dot_local/share/agent-harness/hooks/executable_cursor_agent_check.py"
STORAGE_PKG = REPO / "dot_local/share/agent-harness"
_RELAY_CONTRACT_RAN = False

STUB = """#!/usr/bin/env python3
import json, os, signal, sys
stdin = sys.stdin.read()
with open(os.environ["STUB_RECORD"], "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "stdin": json.loads(stdin) if stdin else None}) + "\\n")
mode = os.environ.get("STUB_MODE", "pass")
if mode == "refuse":
    sys.stderr.write("agent-check [unverified-assertion / playbook:752e92b4]: Check the claim or omit it.\\n")
    sys.exit(2)
if mode == "refuse-promise":
    sys.stderr.write("agent-check [empty-promise / playbook:9a4c2e17]: follow through now")
    sys.exit(2)
if mode == "refuse-quantitative":
    sys.stderr.write("agent-check [quantitative-show-work / playbook:8c62d5fa]: The figure lacks a source. Show the arithmetic.\\n")
    sys.exit(2)
if mode == "usage":  # an old binary that rejects --deadline: argparse usage, exit 2, no rule line
    sys.stderr.write("usage: agent-check stop [-h]\\nagent-check stop: error: unrecognized arguments: --deadline 20\\n")
    sys.exit(2)
if mode == "mentions-rule":  # exit 2 that only mentions a rule id: not a refusal
    sys.stderr.write("trouble with unverified-assertion\\n")
    sys.exit(2)
if mode == "refuse-exit1":  # the refusal line, but exit 1: not a refusal
    sys.stderr.write("agent-check [unverified-assertion / playbook:752e92b4]: flagged\\n")
    sys.exit(1)
if mode == "hang":
    signal.alarm(60); signal.pause()
sys.exit(1 if mode == "exit1" else 0)
"""

REPLY = "SECRET-REPLY-BODY: T3 Code has no workflows."


def load_relay():
    spec = importlib.util.spec_from_file_location("cursor_agent_check", RELAY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.stub = self.root / "agent-check-stub"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.record = self.root / "stub-record.jsonl"
        self.env = {**os.environ, "AGENT_OPS_STATE_DIR": str(self.state), "AGENT_CHECK_BIN": str(self.stub), "STUB_RECORD": str(self.record),
                    "CURSOR_AGENT_CHECK_WAIT_S": "0.5", "HOME": str(self.root)}
        for key in ("STUB_MODE", "CURSOR_AGENT_CHECK_DEADLINE_S", "XDG_STATE_HOME"):
            self.env.pop(key, None)

    def stop_with_clock(self, payload, seconds="5"):
        relay = load_relay()
        clock = mock.Mock(wraps=time)
        clock.monotonic.side_effect = lambda: sum(c.args[0] for c in clock.sleep.call_args_list)
        clock.sleep.return_value = None
        with mock.patch.dict(os.environ, {**self.env, "CURSOR_AGENT_CHECK_WAIT_S": seconds}), mock.patch.object(relay, "time", clock):
            output = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), mock.patch.object(sys, "stdout", output):
                self.assertEqual(relay.main([str(RELAY), "stop"]), 0)
            self.assertEqual(output.getvalue().count("\n"), 1, "exactly one JSON line")
            return json.loads(output.getvalue()), clock.sleep

    def tearDown(self):
        self.tmp.cleanup()

    def relay(self, event, payload=None, raw=None, **env):
        global _RELAY_CONTRACT_RAN
        t0 = time.monotonic()
        text_in = raw if raw is not None else json.dumps(payload)
        run_env = {**self.env, **env}
        if old_suite.OLD or not _RELAY_CONTRACT_RAN or threading.current_thread() is not threading.main_thread():
            _RELAY_CONTRACT_RAN = True
            done = subprocess.run([sys.executable, "-I", str(RELAY), event], input=text_in, capture_output=True,
                                  text=True, timeout=60, env=run_env)
        else:
            done = inproc.run_script(RELAY, event, input=text_in, env=run_env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.count("\n"), 1, "exactly one JSON line")
        return json.loads(done.stdout), time.monotonic() - t0

    def after(self, conv="conv-1", gen="gen-1", text=REPLY):
        out, _ = self.relay("after-response", {"conversation_id": conv, "generation_id": gen, "model": "m", "text": text})
        self.assertEqual(out, {})

    def stop_payload(self, conv="conv-1", gen="gen-1", status="completed", loop_count=0):
        return {"conversation_id": conv, "generation_id": gen, "model": "m", "status": status, "loop_count": loop_count}

    def calls(self):
        return [json.loads(x) for x in self.record.read_text().splitlines()] if self.record.exists() else []

    def adapter_rows(self):
        p = self.state / "agent-check-adapter.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def assert_reply_in_no_log(self):
        for p in self.state.rglob("*.jsonl"):
            self.assertNotIn("SECRET-REPLY-BODY", p.read_text(), p.name)

    def test_completed_edits_are_private_and_consumed_once_by_the_matching_turn(self):
        repo = self.root / "project"
        (repo / ".git").mkdir(parents=True)
        data = {"conversation_id": "conv-1", "generation_id": "gen-1", "file_path": str(repo / "app.py"),
                "edits": [{"old_string": "removed text", "new_string": "batch(messages)"}]}
        self.relay("after-edit", data)
        edit, = (self.state / "cursor-reply").glob("*.edit")
        self.assertEqual(edit.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("removed text", edit.read_text())
        for gen in ("other", "gen-1", "gen-1"):
            self.after(gen=gen)
            self.relay("stop", self.stop_payload(gen=gen))
        other, current, later = [call["stdin"]["completed_tools"] for call in self.calls()]
        self.assertEqual((other, later), ([], []))
        self.assertIn("Added: batch(messages)", current[0]["input"]["new_string"])
        self.assertFalse(edit.exists())
        self.relay("after-edit", data)
        self.relay("stop", self.stop_payload(status="aborted"))
        self.assertFalse(list((self.state / "cursor-reply").glob("*.edit")))

    def test_incomplete_child_evidence_and_missing_generation_are_not_empty_turns(self):
        self.relay("child-stop", {"generation_id": "gen-1", "child_conversation_id": "child",
                                  "status": "completed", "modified_files": ["app.py"]})
        for generation in ("gen-1", ""):
            self.after(gen=generation)
            self.relay("stop", self.stop_payload(gen=generation))
            self.assertIsNone(self.calls()[-1]["stdin"]["completed_tools"])
        self.assertIn("missing-child-edit", [row["reason"] for row in self.adapter_rows()])

    def test_cancelled_child_work_cannot_back_a_parent_or_later_reply(self):
        self.relay("post-tool", {"generation_id": "child", "tool_name": "Shell",
                                 "tool_input": {"command": "git commit -m batch"}, "tool_output": '{"exitCode":0}'})
        self.relay("child-stop", {"generation_id": "gen-1", "child_conversation_id": "child", "status": "aborted"})
        for generation in ("gen-1", "child"):
            self.after(gen=generation)
            self.relay("stop", self.stop_payload(gen=generation))
            self.assertEqual(self.calls()[-1]["stdin"]["completed_tools"], [])

    def test_missing_file_uses_only_a_finished_reply_at_the_end_of_the_live_cursor_run(self):
        home = self.root / "t3"
        self.env.update(T3CODE_HOME=str(home), CURSOR_AGENT_CHECK_WAIT_S="0")
        t3_store.add(home, "orchestration_v2_projection_provider_threads", provider_thread_id="p", driver="cursor",
                     payload_json=json.dumps({"nativeThreadRef": {"nativeId": "conv-1"}}))
        for run, status in (("past", "completed"), ("now", "running")):
            t3_store.add(home, "orchestration_v2_projection_runs", run_id=run, thread_id="t", provider_thread_id="p", status=status, payload_json=json.dumps({"startedAt": "2026-12-26T12:00:00Z"}))

        def item(run, index, kind, text):
            t3_store.add(home, "orchestration_v2_projection_turn_items", run_id=run, ordinal=index, type=kind,
                         status="completed", payload_json=json.dumps({"text": text}))

        item("past", 1, "assistant_message", "old")
        item("now", 2, "assistant_message", "progress")
        item("now", 3, "file_change", "")
        self.relay("stop", self.stop_payload())
        self.assertEqual(self.calls(), [])
        item("now", 4, "assistant_message", REPLY)
        self.relay("stop", self.stop_payload(conv="another"))
        self.assertEqual(self.calls(), [])
        out, _ = self.relay("stop", self.stop_payload(), STUB_MODE="refuse-promise")
        self.assertIn("followup_message", out)
        self.assertEqual(self.calls()[0]["stdin"]["last_assistant_message"], REPLY)
        self.assert_reply_in_no_log()

    def test_a_refusal_comes_back_as_a_followup_message_with_the_deadline_and_a_claude_shaped_payload(self):
        self.after()
        out, _ = self.relay("stop", self.stop_payload(), STUB_MODE="refuse")
        self.assertEqual(list(out), ["followup_message"])
        self.assertIn("agent-check [unverified-assertion / playbook:752e92b4]", out["followup_message"])
        (call,) = self.calls()
        self.assertEqual(call["argv"], ["stop", "--deadline", "20"])
        self.assertEqual(call["stdin"]["last_assistant_message"], REPLY)
        self.assertEqual((call["stdin"]["session_id"], call["stdin"]["turn_id"], call["stdin"]["stop_hook_active"]), ("conv-1", "gen-1", False))
        self.assertEqual(list((self.state / "cursor-reply").glob("*.txt")), [], "the reply file is consumed")
        self.assertEqual(self.adapter_rows(), [])
        self.assert_reply_in_no_log()

    def test_a_quantitative_refusal_is_relayed_as_a_followup_message(self):
        """The relay keys on the rule names it knows: a refusal from a rule it does not list would be a bad-exit miss and the owner would never see it."""
        self.after()
        out, _ = self.relay("stop", self.stop_payload(), STUB_MODE="refuse-quantitative")
        self.assertEqual(list(out), ["followup_message"])
        self.assertIn("agent-check [quantitative-show-work / playbook:8c62d5fa]", out["followup_message"])
        self.assertEqual(self.adapter_rows(), [])

    def test_a_pass_is_an_empty_answer(self):
        self.after()
        out, _ = self.relay("stop", self.stop_payload())
        self.assertEqual(out, {})
        self.assertEqual(len(self.calls()), 1)

    def test_promise_refusal_reaches_cursor(self):
        self.after()
        out, _ = self.relay("stop", self.stop_payload(), STUB_MODE="refuse-promise")
        self.assertIn("follow through now", out["followup_message"])

    def test_a_second_loop_checks_available_reply_without_waiting(self):
        self.after()
        out, pause = self.stop_with_clock(self.stop_payload(loop_count=1))
        self.assertEqual(out, {})
        pause.assert_not_called()
        (call,) = self.calls()
        self.assertTrue(call["stdin"]["stop_hook_active"])
        self.assertEqual(call["stdin"]["last_assistant_message"], REPLY)
        self.assertEqual(list((self.state / "cursor-reply").glob("*.txt")), [], "a stale reply file is removed")
        out, pause = self.stop_with_clock(self.stop_payload(conv="c2", loop_count=2))
        self.assertEqual(out, {})
        pause.assert_called()
        self.assertEqual(self.adapter_rows()[0]["reason"], "no-reply-file")
        self.assertEqual(len(self.calls()), 1)

    def test_an_aborted_or_errored_turn_is_not_checked_does_not_wait_and_is_logged_as_not_completed(self):
        self.after()
        for status in ("aborted", "error"):
            out, pause = self.stop_with_clock(self.stop_payload(status=status))
            self.assertEqual(out, {})
            pause.assert_not_called()
        self.assertEqual(self.calls(), [])
        self.assertEqual([r["reason"] for r in self.adapter_rows()], ["not-completed", "not-completed"])
        self.assertEqual(list((self.state / "cursor-reply").glob("*.txt")), [])

    def test_no_reply_file_waits_then_logs_no_reply_file(self):
        out, pause = self.stop_with_clock(self.stop_payload(), "0.6")
        self.assertEqual(out, {})
        self.assertGreaterEqual(sum(c.args[0] for c in pause.call_args_list), 0.5)
        (row,) = self.adapter_rows()
        self.assertEqual((row["adapter"], row["event"], row["reason"], row["conversation_id"]), ("cursor", "stop", "no-reply-file", "conv-1"))
        self.assertEqual(self.calls(), [])

    def test_a_reply_file_that_appears_after_stop_started_is_still_found(self):
        self.check_delayed_reply(0)

    def test_a_late_followup_is_checked_as_a_retry(self):
        self.check_delayed_reply(1)

    def check_delayed_reply(self, loop):
        # Run the real stop entry point in a child. At its first poll, tell the
        # writer that the reply was missing and block until publication.
        reader = """
import os, runpy, sys, time
original_sleep = time.sleep
def poll(seconds):
    # Only gate the first missing reply. Popen.wait also sleeps while reaping the checker.
    time.sleep = original_sleep
    print("waiting", flush=True)
    with open(os.environ["RELEASE"]) as gate:
        gate.readline()
time.sleep = poll
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        gate = Hold(self.root / "published")
        self.addCleanup(gate.close)
        with subprocess.Popen([sys.executable, "-I", "-c", reader, str(RELAY), "stop"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                              env={**self.env, "RELEASE": str(gate.path), "STUB_MODE": "refuse", "CURSOR_AGENT_CHECK_WAIT_S": "30"}) as proc:
            try:
                proc.stdin.write(json.dumps(self.stop_payload(loop_count=loop)))
                proc.stdin.close()
                proc.stdin = None
                self.assertTrue(select.select([proc.stdout], [], [], 30)[0], "stop did not poll")
                self.assertEqual(proc.stdout.readline(), "waiting\n")
                self.after()
                gate.release()
                out = json.loads(proc.communicate(timeout=30)[0])
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertIn("followup_message", out)
        self.assertEqual(self.calls()[0]["stdin"]["stop_hook_active"], bool(loop))
        self.assertEqual(self.calls()[0]["stdin"]["last_assistant_message"], REPLY)

    def test_after_response_writes_atomically_a_reader_never_sees_a_partial_file(self):
        relay = load_relay()
        seen = {}

        def observe_fsync(fd):
            # The writer has written the text and is still before the rename: only a temp name exists, and `stop` would not find the reply.
            names = sorted(p.name for p in (self.state / "cursor-reply").iterdir())
            seen["names"] = names
            seen["final_exists"] = relay.reply_path("conv-1", "gen-1").exists()
            return real_fsync(fd)

        real_fsync = os.fsync
        with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": str(self.state)}), mock.patch.object(relay.os, "fsync", observe_fsync):
            relay.after_response({"conversation_id": "conv-1", "generation_id": "gen-1", "text": REPLY})
            final = relay.reply_path("conv-1", "gen-1")
        self.assertFalse(seen["final_exists"])
        self.assertEqual(len(seen["names"]), 1)
        self.assertTrue(seen["names"][0].startswith(".tmp-"))
        self.assertEqual(final.read_text(), REPLY)
        # And `stop` ignores a leftover temp file: nothing under the final name means no reply.
        (self.state / "cursor-reply" / "conv-1--gen-9.txt").unlink(missing_ok=True)
        (self.state / "cursor-reply" / ".tmp-stalled.part").write_text("half")
        final.unlink()
        out, _ = self.relay("stop", self.stop_payload(), CURSOR_AGENT_CHECK_WAIT_S="0.3")
        self.assertEqual(out, {})
        self.assertEqual([r["reason"] for r in self.adapter_rows()], ["no-reply-file"])

    def test_ids_with_odd_characters_a_long_id_and_an_empty_generation_id_name_the_same_file_in_both_hooks(self):
        for conv, gen in (("conv/with:odd chars", "gen:1"), ("c" * 200, "g" * 200), ("conv-empty-gen", "")):
            with self.subTest(conv=conv[:20], gen=gen[:5]):
                self.calls_before = len(self.calls())
                self.after(conv=conv, gen=gen)
                out, _ = self.relay("stop", self.stop_payload(conv=conv, gen=gen))
                self.assertEqual(out, {})
                self.assertEqual(len(self.calls()), self.calls_before + 1, "stop found the reply file written for the same ids")
                self.assertEqual([r for r in self.adapter_rows() if r["reason"] in ("no-reply-file", "generation-mismatch")], [])
                self.assertEqual(list((self.state / "cursor-reply").glob("*.txt")), [])

    def test_a_reply_file_of_another_generation_is_ignored_and_the_miss_says_so(self):
        self.after(gen="gen-OTHER")
        out, _ = self.relay("stop", self.stop_payload(gen="gen-1"), STUB_MODE="refuse")
        self.assertEqual(out, {})
        self.assertEqual(self.calls(), [])
        (row,) = self.adapter_rows()
        self.assertEqual((row["reason"], row["other_files"]), ("generation-mismatch", 1))
        self.assertEqual(len(list((self.state / "cursor-reply").glob("*.txt"))), 1, "the other file is left")

    def test_an_old_binary_that_rejects_deadline_never_becomes_a_followup(self):
        self.after()
        for mode in ("usage", "mentions-rule", "refuse-exit1", "exit1"):
            self.after()
            out, _ = self.relay("stop", self.stop_payload(), STUB_MODE=mode)
            self.assertEqual(out, {}, mode)
        rows = self.adapter_rows()
        self.assertEqual([r["reason"] for r in rows], ["bad-exit"] * 4)
        self.assertEqual([r["exit"] for r in rows], [2, 2, 1, 1])
        self.assertIn("unrecognized arguments", rows[0]["stderr_head"])
        self.assertLessEqual(len(rows[0]["stderr_head"]), 80)
        self.assert_reply_in_no_log()

    def test_a_missing_agent_check_binary_is_a_bad_exit_miss(self):
        self.after()
        out, _ = self.relay("stop", self.stop_payload(), AGENT_CHECK_BIN=str(self.root / "nowhere"))
        self.assertEqual(out, {})
        (row,) = self.adapter_rows()
        self.assertEqual(row["reason"], "bad-exit")

    def test_bad_json_and_an_unknown_event_print_an_empty_answer(self):
        out, _ = self.relay("stop", raw="{not json")
        self.assertEqual(out, {})
        out, _ = self.relay("after-response", raw="[1,2]")
        self.assertEqual(out, {})
        out, _ = self.relay("sessionStart", {"conversation_id": "c"})
        self.assertEqual(out, {})
        out, _ = self.relay("after-response", {"conversation_id": "c", "generation_id": "g"})  # no text
        self.assertEqual(out, {})
        self.assertEqual([r["reason"] for r in self.adapter_rows()], ["bad-json", "bad-json", "bad-json"])
        self.assertEqual(self.calls(), [])

    def test_a_hung_agent_check_is_killed_at_the_deadline_plus_slack_and_logged(self):
        self.after()
        out, took = self.relay("stop", self.stop_payload(), STUB_MODE="hang", CURSOR_AGENT_CHECK_DEADLINE_S="1")
        self.assertEqual(out, {})
        # real-clock: the subprocess deadline must include only the configured kill slack
        self.assertLess(took, 8.0)
        (call,) = self.calls()
        self.assertEqual(call["argv"], ["stop", "--deadline", "1"])
        (row,) = self.adapter_rows()
        self.assertEqual(row["reason"], "subprocess-timeout")

    def test_the_state_dir_follows_storage_py_under_every_env_combination(self):
        sys.path.insert(0, str(STORAGE_PKG))
        try:
            from agent_check.adapters.storage import _default_state_dir
        finally:
            sys.path.pop(0)
        relay = load_relay()
        home = str(self.root / "home")
        cases = [
            {"AGENT_OPS_STATE_DIR": "/x/ops"},
            {"AGENT_OPS_STATE_DIR": "/x/ops", "XDG_STATE_HOME": "/x/xdg"},
            {"XDG_STATE_HOME": "/x/xdg"},
            {},
        ]
        for case in cases:
            with self.subTest(case=case), mock.patch.dict(os.environ, {"HOME": home}):
                for key in ("AGENT_OPS_STATE_DIR", "XDG_STATE_HOME"):
                    os.environ.pop(key, None)
                os.environ.update(case)
                self.assertEqual(relay.state_dir(), _default_state_dir())

    def test_the_reply_file_is_private_and_ids_cannot_escape_the_directory(self):
        self.after(conv="../../etc/x", gen="g/../1")
        directory = self.state / "cursor-reply"
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        (path,) = list(directory.glob("*.txt"))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent, directory)
        self.assertNotIn("/", path.name)
        self.assertEqual(path.read_text(), REPLY)

    def test_files_older_than_a_day_are_pruned_with_stray_temp_files(self):
        self.after(conv="old")
        directory = self.state / "cursor-reply"
        stray = directory / ".tmp-stray.part"
        stray.write_text("x")
        old = time.time() - 2 * 24 * 3600
        for p in directory.iterdir():
            os.utime(p, (old, old))
        self.after(conv="new")
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["new--gen-1.txt"])


if __name__ == "__main__":
    unittest.main()

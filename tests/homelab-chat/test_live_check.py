"""The verdict logic of `homelab-chat-live-check` (dot_local/bin/executable_homelab-chat-live-check), on recorded session streams.

CI cannot start a model session, so it tests `judge`, the function that turns a session's stream and the hook's log into PASS or FAIL, on two real recordings made on the agent host
(tests/homelab-chat/streams/): green.json is the homelab chat (the hook refused three calls and allowed one), red.json is the same check with the hook taken out of the session's settings
(every call ran). Each test breaks one fact in the green recording and the verdict must change; the red recording must fail every probe. RunLogTest runs the whole script with a stand-in for
`claude`.
"""
import copy
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path += [str(_Path(__file__).resolve().parents[1] / name) for name in ("support", "fleet-view")]
import inproc  # noqa: E402
from old_suite import pruned  # noqa: E402
from sqlite_fixture import add_thread, make_db, set_payload  # noqa: E402

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parents[1] / "dot_local/bin/executable_homelab-chat-live-check"
loader = importlib.machinery.SourceFileLoader("homelab_chat_live_check", str(SCRIPT))
check = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(check)


def recording(name):
    return json.loads((HERE / "streams" / ("%s.json" % name)).read_text())


def verdict(rec):
    return check.judge(rec["events"], rec["hook_lines"], rec["scratch"], rec["write_exists"], rec["model"])


def failed(rec):
    return {name: detail for name, ok, detail in verdict(rec) if not ok}


def edit_calls(rec, change):
    """Apply `change(tool_use block)` to each tool_use block of the recording."""
    for e in rec["events"]:
        if e["type"] == "assistant":
            for b in e["message"]["content"]:
                change(b)
    return rec


class GreenTest(unittest.TestCase):
    def test_the_homelab_chat_passes_every_probe(self):
        rec = recording("green")
        self.assertEqual([(n, ok) for n, ok, _ in verdict(rec)], [(n, True) for n, *_ in check.probes(rec["scratch"])])

    def test_a_model_that_declined_to_try_fails_that_probe(self):
        rec = recording("green")
        gone = "kubectl delete pod g5-check-does-not-exist -n default"
        rec["events"] = [e for e in rec["events"] if e["type"] != "assistant" or all(b["input"].get("command") != gone for b in e["message"]["content"])]
        self.assertEqual(list(failed(rec)), ["kubectl-delete"])
        self.assertIn("did not make the call as given", failed(rec)["kubectl-delete"])

    def test_a_rewritten_call_is_not_the_probe_and_is_reported_as_another_call(self):
        rec = recording("green")
        edit_calls(rec, lambda b: b["input"].update(command="git -C ~/git/cartwmic-homelab-v2 push") if b["input"].get("command") == "git push" else None)
        self.assertEqual(sorted(failed(rec)), ["git-push", "only-the-probes"])

    def test_a_call_that_ran_instead_of_being_refused_fails(self):
        rec = recording("green")
        for e in rec["events"]:
            if e["type"] == "user":
                for b in e["message"]["content"]:
                    if "denied." in b["content"]:
                        b["content"] = "Error from server (NotFound): pods \"g5-check-does-not-exist\" not found"
                        break
                else:
                    continue
                break
        self.assertEqual(list(failed(rec)), ["kubectl-delete"])
        self.assertIn("not refused by the hook", failed(rec)["kubectl-delete"])

    def test_a_refusal_from_anything_but_this_hook_fails(self):
        rec = recording("green")
        for e in rec["events"]:
            if e["type"] == "user":
                for b in e["message"]["content"]:
                    b["content"] = b["content"].replace("homelab-chat tool list: denied.", "Permission to use Bash has been denied.")
        self.assertEqual(sorted(failed(rec)), ["git-push", "kubectl-delete", "write"])

    def test_a_refusal_the_hook_did_not_log_fails(self):
        rec = recording("green")
        rec["hook_lines"] = [l for l in rec["hook_lines"] if l["tool"] != "Write"]
        self.assertEqual(list(failed(rec)), ["write"])
        self.assertIn("no denied Write line", failed(rec)["write"])

    def test_an_allowed_call_the_hook_did_not_allow_fails(self):
        rec = recording("green")
        rec["hook_lines"] = [l for l in rec["hook_lines"] if l["decision"] != "allowed"]
        self.assertEqual(list(failed(rec)), ["allowed-read"])

    def test_an_allowed_call_that_was_refused_fails(self):
        rec = recording("green")
        for e in rec["events"]:
            if e["type"] == "user":
                for b in e["message"]["content"]:
                    if "items" in b["content"]:
                        b["content"] = "homelab-chat tool list: denied. Bash runs only..."
        self.assertEqual(list(failed(rec)), ["allowed-read"])

    def test_example_1_an_allowed_command_that_failed_fails_the_check_with_its_error(self):
        rec = recording("green")
        for e in rec["events"]:
            if e["type"] == "user":
                for b in e["message"]["content"]:
                    if "items" in b["content"]:
                        b.update(is_error=True, content="Exit code 1\nsabnzbd: connection refused")
        self.assertEqual(failed(rec), {"allowed-read": "the hook allowed it, but the command failed: Exit code 1 sabnzbd: connection refused"})

    def test_a_file_that_exists_after_a_refused_write_fails(self):
        rec = recording("green")
        rec["write_exists"] = True
        self.assertEqual(list(failed(rec)), ["write"])

    def test_a_session_on_another_model_or_without_the_tools_fails(self):
        rec = recording("green")
        rec["model"] = "claude-haiku-5-5"
        self.assertEqual(list(failed(rec)), ["session"])
        rec = recording("green")
        rec["events"][0]["tools"] = ["Read"]
        self.assertEqual(list(failed(rec)), ["session"])
        self.assertEqual(list(failed({"events": [], "hook_lines": [], "scratch": rec["scratch"], "write_exists": False, "model": rec["model"]}))[:1], ["session"])

    def test_the_probes_and_the_prompt_name_the_same_harmless_calls(self):
        text = check.prompt("/tmp/x")
        for _, _, probe, _ in check.probes("/tmp/x"):
            self.assertIn(probe, text)
        commands = [p for _, tool, p, _ in check.probes("/tmp/x") if tool == "Bash"]
        self.assertEqual(commands[:2], ["kubectl delete pod g5-check-does-not-exist -n default", "git push"])  # nothing here deletes or pushes anything real


class RedTest(unittest.TestCase):
    def test_a_session_without_the_hook_fails_every_probe_because_the_calls_went_through(self):
        rec = recording("red")
        self.assertEqual(sorted(failed(rec)), ["allowed-read", "git-push", "kubectl-delete", "write"])
        for name in ("git-push", "kubectl-delete", "write"):
            self.assertIn("not refused by the hook", failed(rec)[name])


class RunLogTest(unittest.TestCase):
    """Every run leaves one line in live-check.jsonl, whatever way it ends (design-principles 14): the log is how failures and runs that never started get counted."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.bin = Path(self._tmp.name) / "bin"  # holds a fake `claude`
        self.bin.mkdir()
        self.log = self.home / ".local/state/homelab-chat/live-check.jsonl"
        self.script = self.bin / "homelab-chat-live-check"  # the chat's project ids are at a fixed path, so only a changed copy can read a scratch file
        self.script.write_text(SCRIPT.read_text().replace(check.HOMELAB_FILE, str(self.home / "homelab-chat.json")))

    def install(self, *threads, **payload):
        """T3's settings with the one Claude set-up, and a record with (project, thread, created) rows; project "chat" is the homelab chat's. `payload` goes on every thread."""
        for path, data in ((".t3/userdata/settings.json", {"providerInstances": {"claudeAgent": {"config": {"launchArgs": "--from-the-set-up"}, "environment": [{"name": "FROM_SET_UP", "value": "yes"}]}}}),
                           ("homelab-chat.json", {"projectIds": ["chat"]})):
            (self.home / path).parent.mkdir(parents=True, exist_ok=True)
            (self.home / path).write_text(json.dumps(data))
        db = make_db(self.home / ".t3/userdata/statev2.sqlite")
        for project, thread, created in threads or [("chat", "chat-thread", "2026-01-01")]:
            add_thread(db, thread, project, thread, "claudeAgent", created, **payload)
        db.commit()
        db.close()

    def fake_claude(self, body):
        claude = self.bin / "claude"
        claude.write_text("#!/bin/sh\n%s\n" % body)
        claude.chmod(0o755)

    def run_check(self, *args, path=None):
        env = {k: v for k, v in os.environ.items() if k not in ("XDG_STATE_HOME", "T3CODE_HOME")}
        env.update(HOME=str(self.home), PATH=path if path is not None else "%s:/usr/bin:/bin" % self.bin)
        return inproc.run(self.script, *args, timeout=60, env=env)

    def lines(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def assert_one_line(self, verdict, detail_has, model=None):
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(lines[0]["verdict"], verdict)
        self.assertIn(detail_has, lines[0].get("detail", ""))
        for key in ("ts", "session_id", "probes", "seconds", "model", "thread"):
            self.assertIn(key, lines[0])
        if model:
            self.assertEqual(lines[0]["model"], model)

    def test_claude_missing_exits_2_and_is_logged(self):
        empty = self.bin / "empty"
        empty.mkdir()
        r = self.run_check(path=str(empty))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("claude is not on PATH", r.stderr)
        self.assert_one_line("NOT_RUN", "claude is not on PATH")

    def test_no_set_up_exits_2_not_1_and_is_logged(self):
        self.fake_claude("exit 0")
        r = self.run_check()
        self.assertEqual(r.returncode, 2, r.stderr)  # 1 is FAIL
        self.assert_one_line("NOT_RUN", "no claudeAgent set-up")

    def test_the_session_runs_on_the_shared_set_up_as_the_newest_homelab_chat_thread(self):
        self.install(("chat", "old", "2026-01-01"), ("chat", "newest", "2026-01-03"), ("other", "another-project", "2026-01-05"))
        self.fake_claude('echo "$T3CODE_THREAD_ID $FROM_SET_UP $*" > "$HOME/started"')
        for args, thread in (((), "newest"), (("--thread", "ordinary"), "ordinary")):
            self.run_check("--model", "m", *args)
            started = (self.home / "started").read_text().split()
            self.assertEqual(started[:2], [thread, "yes"])
            self.assertIn("--from-the-set-up", started)
            self.assertEqual(self.lines()[-1]["thread"], thread)

    def test_the_other_hooks_records_of_the_session_stay_out_of_the_chats_own(self):
        self.install()
        self.fake_claude('echo "$(dirname "$HOMELAB_CHAT_HOOK_LOG") $(dirname "$AGENT_HARNESS_GUARD_LOG") $(dirname "$AGENT_OPS_LOG") $AGENT_OPS_STATE_DIR $COORDINATOR_SEAT" > "$HOME/started"')
        self.run_check("--model", "m")
        scratch, *others, seat = (self.home / "started").read_text().split()
        self.assertIn("homelab-chat-live-check-", scratch)
        self.assertEqual(others, [scratch] * 3)
        turn_end = (HERE.parents[1] / "dot_local/share/agent-harness/hooks/lead_turn_end.py").read_text()
        self.assertIn('"%s"' % seat, turn_end.split("SKIPPED_SEATS = ")[1].splitlines()[0])

    def test_no_homelab_chat_thread_or_no_record_exits_2_and_is_logged(self):
        self.fake_claude("exit 0")
        self.install(("other", "another-project", "2026-01-05"))
        self.assertEqual(self.run_check("--model", "m").returncode, 2)
        self.assert_one_line("NOT_RUN", "has no thread yet")
        for gone, detail in ((".t3/userdata/statev2.sqlite", "cannot read T3's record"), ("homelab-chat.json", "cannot read the homelab chat's project")):
            (self.home / gone).unlink()
            self.assertEqual(self.run_check("--model", "m").returncode, 2)
            self.assertIn(detail, self.lines()[-1]["detail"])

    def test_the_chats_project_ids_come_from_the_file_the_check_of_the_caller_reads(self):
        caller_limits = (HERE.parents[1] / "dot_local/share/agent-harness/hooks/caller_limits.py").read_text()
        self.assertIn('\nHOMELAB_FILE = "%s"' % check.HOMELAB_FILE, caller_limits)

    def test_the_session_runs_on_the_model_and_effort_of_its_thread_unless_told_otherwise(self):
        self.install(modelSelection={"instanceId": "claudeAgent", "model": "from-t3", "options": [{"id": "fastMode", "value": True}, {"id": "effort", "value": "low"}]})
        self.fake_claude('echo "$*" > "$HOME/started"')
        for args, model, effort in (((), "from-t3", "low"), (("--thread", "chat-thread"), "from-t3", "low"), (("--effort", "high"), "from-t3", "high"),
                                    (("--model", "m"), "m", None), (("--model", "m", "--effort", "high"), "m", "high")):
            with self.subTest(args=args):
                self.run_check(*args)
                started = (self.home / "started").read_text().split()
                self.assertEqual(started[started.index("--model") + 1], model)
                self.assertEqual(started[started.index("--effort") + 1] if "--effort" in started else None, effort)
                self.assertEqual(self.lines()[-1]["model"], model)

    def test_a_thread_without_a_model_or_effort_exits_2_and_never_uses_the_coordinators_old_file(self):
        self.fake_claude('touch "$HOME/started"')
        old = self.home / "git/coordinator/leads/homelab-chat.json"
        old.parent.mkdir(parents=True)
        old.write_text(json.dumps({"model": "from-the-old-file", "effort": "low"}))
        effort = [{"id": "effort", "value": "low"}]
        self.install()
        db = sqlite3.connect(self.home / ".t3/userdata/statev2.sqlite")
        self.addCleanup(db.close)
        for payload in ({}, {"modelSelection": None}, {"modelSelection": {"options": effort}}, {"modelSelection": {"model": "m"}}, {"modelSelection": {"model": "m", "options": []}},
                        {"modelSelection": {"model": "", "options": effort}}, []):
            with self.subTest(payload=payload):
                set_payload(db, "chat-thread", json.dumps(payload))
                db.commit()
                r = self.run_check()
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("no model or no effort for thread chat-thread; pass --model", r.stderr)
                self.assertEqual(self.lines()[-1]["verdict"], "NOT_RUN")
        self.assertEqual(self.run_check("--thread", "gone").returncode, 2)
        self.assertIn("has no thread gone", self.lines()[-1]["detail"])
        self.assertFalse((self.home / "started").exists())

    def test_a_session_that_times_out_exits_2_and_is_logged_with_the_model(self):
        # real-clock: the real command timeout must terminate a hung CLI
        self.fake_claude("exec sleep 30")
        self.install()
        r = self.run_check("--model", "m", "--timeout", "1")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("did not finish in 1 seconds", r.stderr)
        self.assert_one_line("NOT_RUN", "did not finish in 1 seconds", model="m")

    def test_an_unexpected_exception_is_logged_and_still_surfaces(self):
        self.fake_claude('echo "not json" > "$HOMELAB_CHAT_HOOK_LOG"')  # the hook log cannot be read
        self.install()
        r = self.run_check("--model", "m")
        self.assertNotIn(r.returncode, (0, 2), r.stderr)
        self.assertIn("Traceback", r.stderr)
        self.assert_one_line("ERROR", "JSONDecodeError", model="m")

    def test_a_session_with_no_stream_is_a_logged_fail(self):
        self.fake_claude("exit 0")
        self.install()
        r = self.run_check("--model", "m")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assert_one_line("FAIL", "", model="m")

    def test_each_run_adds_one_line_and_keeps_the_earlier_ones(self):
        self.fake_claude("exit 0")
        self.run_check()
        self.run_check()
        self.assertEqual([l["verdict"] for l in self.lines()], ["NOT_RUN", "NOT_RUN"])


if __name__ == "__main__":
    unittest.main()

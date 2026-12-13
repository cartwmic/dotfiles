"""Negative and positive checks for the isolated T3 proof (scripts/codex-seat-probe and scripts/codex-seat-proof-t3.sh, AGENT-41 roles-v4).

These run on kgate. They need no Codex binary and no T3 server. Every fixture is built in a temp folder outside the source tree,
with a disposable HOME, so nothing reads or writes a live home. Each negative asserts the specific problem it expects, so it cannot
pass for the wrong reason. The shell checks run the real script with a fake `t3` on PATH and a temp HOME.
"""
import copy
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
PROBE = os.path.join(REPO, "scripts", "codex-seat-probe")
SHELL = os.path.join(REPO, "scripts", "codex-seat-proof-t3.sh")
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", PROBE)
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
probe = importlib.util.module_from_spec(spec)
loader.exec_module(probe)

PIN = "/pinned/codex-0.177.3/bin/codex"
SNAKE = {"SessionStart": "session_start", "UserPromptSubmit": "user_prompt_submit", "PreToolUse": "pre_tool_use",
         "PostToolUse": "post_tool_use", "Stop": "stop"}
GOOD_TURN = {"exit": 0, "failure": "none", "status": "completed", "error_present": False, "parsed": True}
SENTINEL = "SENTINEL-NOT-KEPT"


def record_turn_function():
    """The record_turn() function text from the proof script itself, so the shell test runs the code the script runs."""
    with open(SHELL, encoding="utf-8") as fh:
        text = fh.read()
    match = re.search(r"^record_turn\(\) \{\n.*?^\}\n", text, re.S | re.M)
    if match is None:
        raise AssertionError("record_turn() was not found in the proof script")
    return match.group(0)


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def base_inventory():
    return [{"type": "namespace", "name": "mcp__probe", "tools": [{"name": "echo"}]}, {"name": "shell"}]


def base_rows():
    return [
        {"event": "SessionStart", "decision": "allow", "exit": 0, "payload": {"source": "startup"}},
        {"event": "PreToolUse", "decision": "allow", "exit": 0, "payload": {
            "tool_name": probe.ECHO_TOOL, "tool_use_id": "call-allow", "tool_input": {"text": probe.T3_ALLOW}}},
        {"event": "PreToolUse", "decision": "deny", "exit": 0, "payload": {
            "tool_name": probe.ECHO_TOOL, "tool_use_id": "call-deny", "tool_input": {"text": probe.T3_DENY}}},
        {"event": "Stop", "decision": "allow", "exit": 0, "payload": {"stop_hook_active": False}},
    ]


def echo_call(call_id, marker, status="completed", tool=None):
    """One exec call in the observed rollout shape: a custom_tool_call named exec. The input carries the echo name and the marker.
    The input text is inferred, since the collector-1 rollout that showed the real call was deleted. Only the join rules are observed."""
    return {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": call_id, "name": "exec", "status": status,
                                                 "input": "%s(%s)" % (tool or probe.ECHO_TOOL, json.dumps({"text": marker}))}}


def echo_output(call_id, text):
    """The output for a call, in its own record, joined to the call by call_id (observed: custom_tool_call_output)."""
    return {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": call_id, "output": text}}


def find(records, record_type, payload_type=None, call_id=None):
    """The one record of this type, with this payload type or call id when given. A fixture asks for its record by what it is,
    never by position, so one added record cannot move another test's target. Zero or several matches is an error."""
    hits = [i for i, record in enumerate(records)
            if record.get("type") == record_type
            and (payload_type is None or record["payload"].get("type") == payload_type)
            and (call_id is None or record["payload"].get("call_id") == call_id)]
    if len(hits) != 1:
        raise AssertionError("expected one %s/%s record for call %s, found %d" % (record_type, payload_type, call_id, len(hits)))
    return hits[0]


def base_records():
    return [
        {"type": "session_meta", "payload": {"id": "session-1"}},
        {"type": "turn_context", "payload": {
            "model": probe.MODEL, "effort": "high", "approval_policy": {"granular": dict(probe.EXPECTED_GRANULAR)},
            "sandbox_policy": {"type": "danger-full-access"}, "additional_tools": base_inventory()}},
        echo_call("call-allow", probe.T3_ALLOW),
        echo_output("call-allow", "echo:" + probe.T3_ALLOW),
        echo_call("call-deny", probe.T3_DENY, status="failed"),
        echo_output("call-deny", "blocked by hook"),
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7, "reasoning_output_tokens": 0}}}},
    ]


def write_turn_files(scratch, run_out, rows=None, records=None, markers=None, turn_result=GOOD_TURN, trust=True, events=True, rollout=True):
    """A turn's files in the shape the probe's summary reads. Pass turn_result=None to leave turn-result.json out."""
    rows = base_rows() if rows is None else rows
    records = base_records() if records is None else records
    markers = [probe.T3_ALLOW] if markers is None else markers
    if events == "empty":
        open(os.path.join(scratch, "events.jsonl"), "w").close()
    elif events:
        with open(os.path.join(scratch, "events.jsonl"), "w") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
    with open(os.path.join(scratch, "mcp.jsonl"), "w") as fh:
        for text in markers:
            fh.write(json.dumps({"tool": "echo", "text": text}) + "\n")
    if rollout:
        session = os.path.join(scratch, "codex_home", "sessions", "2026", "12", "12")
        os.makedirs(session, exist_ok=True)
        with open(os.path.join(session, "rollout-test.jsonl"), "w") as fh:
            for record in records:
                fh.write(json.dumps(record) + "\n")
    if trust:
        with open(os.path.join(scratch, "trust-facts.json"), "w") as fh:
            json.dump({"hooks": []}, fh)
    os.makedirs(run_out, exist_ok=True)
    if turn_result is not None:
        with open(os.path.join(run_out, "turn-result.json"), "w") as fh:
            json.dump(turn_result, fh)


def settings_for(scratch, binary=PIN, codex_home=None, extra_env=None, extra_instance=False):
    env = [{"name": "CODEX_HOME", "value": codex_home or os.path.join(scratch, "codex_home"), "sensitive": False},
           {"name": "PROBE_SCRATCH", "value": scratch, "sensitive": False},
           {"name": "OP_READ_CACHE_DIR", "value": probe.OP_CACHE_DIR, "sensitive": False}]
    env += extra_env or []
    instances = {"probe-codex": {"driver": "codex", "displayName": "Probe Codex", "enabled": True,
                                 "config": {"setupMode": "existing", "binaryPath": binary}, "environment": env}}
    if extra_instance:
        instances["other-codex"] = copy.deepcopy(instances["probe-codex"])
    return {"providerInstances": instances}


class FakeServer:
    """Stands in for `codex app-server`: answers hooks/list only. Any other method is a test failure."""

    def __init__(self, entries):
        self.entries = entries
        self.closed = False

    def call(self, method, params):
        if method != "hooks/list":
            raise AssertionError("the turn recheck may only list hooks, not call %s" % method)
        return {"data": self.entries}

    def close(self):
        self.closed = True


class Base(unittest.TestCase):
    def assertProblem(self, problems, fragment):
        self.assertTrue(any(fragment in problem for problem in problems), "wanted %r in %r" % (fragment, problems))


class Fixture(Base):
    """A scratch folder with the reviewed files written by the probe's own writer, in a temp root outside the source tree.
    The probe's live HOME is patched to a disposable folder, so no check depends on the HOME of the machine running the tests."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="codex-seat-proof-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.assertFalse(os.path.realpath(self.root).startswith(os.path.realpath(REPO) + os.sep), "temp root is inside the source tree")
        live = mock.patch.object(probe, "HOME", os.path.join(self.root, "live-home"))
        live.start()
        self.addCleanup(live.stop)
        self.scratch = os.path.join(self.root, "scratch")
        os.makedirs(self.scratch)
        self.project = os.path.join(self.scratch, "project")
        self.codex_home = os.path.join(self.scratch, "codex_home")
        self.hook = os.path.join(self.scratch, "probe_hook.py")
        probe.write_files(self.scratch, self.project, self.hook, os.path.join(self.scratch, "probe_mcp.py"))

    def sibling_home(self, name):
        """A second, disposable scratch written by the probe's own writer, with its own hooks.json."""
        scratch = os.path.join(self.root, name, "scratch")
        os.makedirs(scratch)
        probe.write_files(scratch, os.path.join(scratch, "project"), os.path.join(scratch, "probe_hook.py"),
                          os.path.join(scratch, "probe_mcp.py"))
        return scratch

    def hooks_json_path(self):
        return os.path.join(self.codex_home, "hooks.json")

    def rewrite_hooks(self, mutate):
        with open(self.hooks_json_path()) as fh:
            doc = json.load(fh)
        mutate(doc["hooks"])
        with open(self.hooks_json_path(), "w") as fh:
            json.dump(doc, fh, indent=2)

    def listing(self, trusted=False):
        """What hooks/list returns for the reviewed five in the scratch home."""
        source = os.path.realpath(self.hooks_json_path())
        hooks = []
        for index, (key, event, matcher) in enumerate(probe.HOOK_EVENTS):
            hooks.append({"command": "python3 -I %s %s" % (self.hook, key), "currentHash": "sha256:%064x" % (index + 1),
                          "enabled": True, "eventName": event, "handlerType": "command", "isManaged": False,
                          "key": "%s:%s:0:0" % (source, SNAKE[key]), "matcher": matcher, "source": "user",
                          "sourcePath": source, "trustStatus": "trusted" if trusted else "untrusted"})
        return [{"cwd": self.project, "errors": [], "warnings": [], "hooks": hooks}]

    def pre_map(self):
        return {hook["eventName"]: (hook["key"], hook["currentHash"]) for hook in probe.all_hooks(self.listing())}

    def settings(self, **kw):
        return settings_for(self.scratch, **kw)


class HooksFileTests(Fixture):
    def test_reviewed_files_pass(self):
        self.assertEqual(probe.check_hooks_file(self.codex_home, self.hook), [])

    def test_missing_pre_tool_use_fails(self):
        self.rewrite_hooks(lambda hooks: hooks.pop("PreToolUse"))
        self.assertProblem(probe.check_hooks_file(self.codex_home, self.hook), "hooks.json defines")

    def test_extra_event_fails(self):
        self.rewrite_hooks(lambda hooks: hooks.update({"Notification": [{"hooks": [{"type": "command", "command": "true"}]}]}))
        self.assertProblem(probe.check_hooks_file(self.codex_home, self.hook), "hooks.json defines")

    def test_duplicate_handler_fails(self):
        self.rewrite_hooks(lambda hooks: hooks["PreToolUse"][0]["hooks"].append(copy.deepcopy(hooks["PreToolUse"][0]["hooks"][0])))
        self.assertProblem(probe.check_hooks_file(self.codex_home, self.hook), "hooks.json bytes are not the reviewed document")

    def test_wrong_command_fails(self):
        self.rewrite_hooks(lambda hooks: hooks["Stop"][0]["hooks"][0].update({"command": "python3 -I /elsewhere/hook.py Stop"}))
        self.assertProblem(probe.check_hooks_file(self.codex_home, self.hook), "hooks.json bytes are not the reviewed document")

    def test_tampered_script_fails(self):
        with open(self.hook, "a") as fh:
            fh.write("# tampered\n")
        self.assertProblem(probe.check_hooks_file(self.codex_home, self.hook), "hook script bytes are not the reviewed source")

    def test_missing_file_fails(self):
        os.remove(self.hooks_json_path())
        self.assertProblem(probe.check_hooks_file(self.codex_home, self.hook), "reviewed hook files are missing")


class HooksListTests(Fixture):
    def test_pre_listing_passes(self):
        self.assertEqual(probe.check_listed_hooks(self.listing(), self.codex_home, self.hook, self.project, "pre"), [])

    def test_post_listing_trusted_and_unchanged_passes(self):
        problems = probe.check_listed_hooks(self.listing(trusted=True), self.codex_home, self.hook, self.project, "post", self.pre_map())
        self.assertEqual(problems, [])

    def test_empty_listing_fails(self):
        # The probe's old `any(...)` test passed on an empty list; this must not.
        self.assertProblem(probe.check_listed_hooks([], self.codex_home, self.hook, self.project, "post"), "returned no entries")
        empty = [{"cwd": self.project, "errors": [], "warnings": [], "hooks": []}]
        self.assertProblem(probe.check_listed_hooks(empty, self.codex_home, self.hook, self.project, "post"), "hooks listed for")

    def test_missing_pre_tool_use_listing_fails(self):
        entries = self.listing()
        entries[0]["hooks"] = [hook for hook in entries[0]["hooks"] if hook["eventName"] != "preToolUse"]
        self.assertProblem(probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre"), "hooks listed for")

    def test_extra_hook_fails(self):
        entries = self.listing()
        entries[0]["hooks"].append(copy.deepcopy(entries[0]["hooks"][0]))
        self.assertProblem(probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre"), "hooks listed for")

    def test_wrong_command_fails(self):
        entries = self.listing()
        entries[0]["hooks"][2]["command"] = "python3 -I /elsewhere/probe_hook.py PreToolUse"
        self.assertProblem(probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre"), "command is not the reviewed command")

    def test_wrong_matcher_fails(self):
        entries = self.listing()
        entries[0]["hooks"][2]["matcher"] = "Bash"
        self.assertProblem(probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre"), "matcher is")

    def test_wrong_home_fails(self):
        # Two disposable homes: the listing comes from a second scratch home's hooks.json, not from the fixture's own.
        other = os.path.join(self.sibling_home("other"), "codex_home", "hooks.json")
        source = os.path.realpath(other)
        entries = self.listing()
        for hook in entries[0]["hooks"]:
            hook["sourcePath"] = source
            hook["key"] = "%s:%s:0:0" % (source, SNAKE[[k for k, e, m in probe.HOOK_EVENTS if e == hook["eventName"]][0]])
        problems = probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre")
        self.assertProblem(problems, "sourcePath is not the scratch hooks.json")

    def test_missing_trust_after_reopen_fails(self):
        entries = self.listing(trusted=True)
        entries[0]["hooks"][2]["trustStatus"] = "untrusted"
        problems = probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "post", self.pre_map())
        self.assertProblem(problems, "not trusted")

    def test_changed_registration_after_reopen_fails(self):
        entries = self.listing(trusted=True)
        entries[0]["hooks"][2]["currentHash"] = "sha256:" + "f" * 64
        problems = probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "post", self.pre_map())
        self.assertProblem(problems, "registration differs from the one trusted at up")

    def test_listing_errors_fail(self):
        entries = self.listing()
        entries[0]["errors"] = [{"message": "bad hook"}]
        self.assertProblem(probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre"), "reports errors")

    def test_disabled_hook_fails(self):
        entries = self.listing()
        entries[0]["hooks"][2]["enabled"] = False
        self.assertProblem(probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre"), "not an enabled user command")

    def test_other_folder_fails(self):
        entries = self.listing()
        entries[0]["cwd"] = os.path.join(self.root, "elsewhere")
        self.assertProblem(probe.check_listed_hooks(entries, self.codex_home, self.hook, self.project, "pre"), "another folder")


class ListenerTests(Base):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="codex-seat-proof-home-")
        self.other = tempfile.mkdtemp(prefix="codex-seat-proof-other-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(shutil.rmtree, self.other, True)

    def facts(self, pid=4242, pgrp=4242, home=None):
        return [{"pid": pid, "pgrp": pgrp, "home": self.home if home is None else home}]

    def test_this_server_passes(self):
        self.assertEqual(probe.check_listener(["127.0.0.1:4000"], self.facts(), 4000, 4242, self.home), [])

    def test_other_process_group_fails(self):
        problems = probe.check_listener(["127.0.0.1:4000"], self.facts(pgrp=999), 4000, 4242, self.home)
        self.assertProblem(problems, "is in process group 999")

    def test_live_home_fails(self):
        # The listener was started with another disposable home, not the scratch home.
        problems = probe.check_listener(["127.0.0.1:4000"], self.facts(home=self.other), 4000, 4242, self.home)
        self.assertProblem(problems, "was not started with the scratch HOME")

    def test_public_bind_fails(self):
        problems = probe.check_listener(["0.0.0.0:4000"], self.facts(), 4000, 4242, self.home)
        self.assertProblem(problems, "listener is not only 127.0.0.1:4000")

    def test_no_owner_fails(self):
        self.assertProblem(probe.check_listener(["127.0.0.1:4000"], [], 4000, 4242, self.home), "no process owns the listener")

    def test_unreadable_owner_fails(self):
        problems = probe.check_listener(["127.0.0.1:4000"], [{"pid": 7, "pgrp": None, "home": None}], 4000, 4242, self.home)
        self.assertProblem(problems, "listener pid 7 is in process group None")

    def test_second_unrelated_listener_fails(self):
        facts = self.facts() + [{"pid": 9, "pgrp": 9, "home": self.other}]
        problems = probe.check_listener(["127.0.0.1:4000"], facts, 4000, 4242, self.home)
        self.assertProblem(problems, "listener pid 9 is in process group 9")


class SettingsTests(Fixture):
    def test_reviewed_settings_pass(self):
        self.assertEqual(probe.check_settings(self.settings(), PIN, self.codex_home, self.scratch), [])

    def test_wrong_binary_fails(self):
        problems = probe.check_settings(self.settings(binary="/usr/bin/codex"), PIN, self.codex_home, self.scratch)
        self.assertProblem(problems, "provider binaryPath is not the pinned binary")

    def test_wrong_home_fails(self):
        # The provider points at a second disposable codex home, not this scratch's.
        other_home = os.path.join(self.sibling_home("other"), "codex_home")
        problems = probe.check_settings(self.settings(codex_home=other_home), PIN, self.codex_home, self.scratch)
        self.assertProblem(problems, "provider CODEX_HOME is not the scratch codex home")

    def test_extra_environment_fails(self):
        problems = probe.check_settings(self.settings(extra_env=[{"name": "HOME", "value": "/x", "sensitive": False}]),
                                        PIN, self.codex_home, self.scratch)
        self.assertProblem(problems, "provider environment names are")

    def test_extra_instance_fails(self):
        problems = probe.check_settings(self.settings(extra_instance=True), PIN, self.codex_home, self.scratch)
        self.assertProblem(problems, "provider instances are")

    def test_sensitive_value_fails(self):
        settings = self.settings()
        settings["providerInstances"]["probe-codex"]["environment"][0]["sensitive"] = True
        self.assertProblem(probe.check_settings(settings, PIN, self.codex_home, self.scratch), "marks a value sensitive")

    def test_scratch_inside_live_home_fails(self):
        with mock.patch.object(probe, "HOME", self.root):
            problems = probe.check_settings(self.settings(), PIN, self.codex_home, self.scratch)
        self.assertProblem(problems, "scratch folder is inside the live home")


class TurnRecheckTests(Fixture):
    """The turn-time recheck, run with a fake app-server and a fake listener. Nothing here starts codex or t3."""

    def write_turn_inputs(self, settings=None, trust=True):
        os.makedirs(os.path.join(self.scratch, "t3", "userdata"), exist_ok=True)
        with open(os.path.join(self.scratch, "t3", "userdata", "settings.json"), "w") as fh:
            json.dump(settings if settings is not None else self.settings(), fh)
        if trust:
            facts = {"hooks": [{"event": hook["eventName"], "trustStatus": "trusted", "currentHash": hook["currentHash"],
                                "key": hook["key"]} for hook in probe.all_hooks(self.listing(trusted=True))]}
            with open(os.path.join(self.scratch, "trust-facts.json"), "w") as fh:
                json.dump(facts, fh)

    def recheck(self, entries=None, pgrp=4242, port=4000):
        entries = self.listing(trusted=True) if entries is None else entries
        home = os.path.join(self.scratch, "home")
        return probe.turn_recheck(
            PIN, self.scratch, port, 4242,
            server_factory=lambda binary, env: FakeServer(entries),
            listen=lambda p: (["127.0.0.1:%d" % p], [{"pid": 1, "pgrp": pgrp, "home": home}]))

    def test_five_trusted_hooks_pass(self):
        self.write_turn_inputs()
        self.assertEqual(self.recheck(), [])

    def test_four_hooks_fail(self):
        self.write_turn_inputs()
        entries = self.listing(trusted=True)
        entries[0]["hooks"] = [hook for hook in entries[0]["hooks"] if hook["eventName"] != "stop"]
        self.assertProblem(self.recheck(entries=entries), "hooks listed for")

    def test_untrusted_after_reopen_fails(self):
        self.write_turn_inputs()
        entries = self.listing(trusted=True)
        entries[0]["hooks"][0]["trustStatus"] = "untrusted"
        self.assertProblem(self.recheck(entries=entries), "not trusted")

    def test_listener_in_other_group_fails(self):
        self.write_turn_inputs()
        self.assertProblem(self.recheck(pgrp=999), "is in process group 999")

    def test_missing_trust_facts_fail(self):
        self.write_turn_inputs(trust=False)
        self.assertProblem(self.recheck(), "trust facts do not hold exactly the five reviewed hooks")

    def test_wrong_provider_binary_fails(self):
        self.write_turn_inputs(settings=self.settings(binary="/usr/bin/codex"))
        self.assertProblem(self.recheck(), "provider binaryPath is not the pinned binary")


class SummaryTests(Fixture):
    def summarize(self, **kw):
        run_out = os.path.join(self.root, "run")
        write_turn_files(self.scratch, run_out, **kw)
        return probe.summarize_run(self.scratch, run_out)

    def gaps(self, **kw):
        return self.summarize(**kw)[1]

    def test_consistent_turn_is_conclusive(self):
        summary, gaps = self.summarize()
        self.assertEqual(gaps, [])
        self.assertTrue(summary["conclusive"])
        self.assertEqual(summary["allowed_call"]["tool_use_id"], "call-allow")
        self.assertEqual(summary["denied_call"]["tool_use_id"], "call-deny")
        self.assertEqual([tool["name"] for tool in summary["inventory"]["tools"]], [probe.ECHO_TOOL, "shell"])
        self.assertEqual(summary["usage"], {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7, "reasoning_output_tokens": 0})
        self.assertEqual(summary["quota"], "unknown")
        self.assertEqual(summary["settings"]["model"], probe.MODEL)
        self.assertEqual(summary["settings"]["effort"], "high")

    def test_summary_copies_no_payloads(self):
        summary, _gaps = self.summarize()
        text = json.dumps(summary, sort_keys=True)
        for banned in ("tool_input", "transcript_path", "last_assistant_message", "blocked by hook", "echo:" + probe.T3_ALLOW):
            self.assertNotIn(banned, text)

    def test_skeleton_has_paths_and_no_values(self):
        summary, _gaps = self.summarize()
        skeleton = json.dumps(summary["skeleton"], sort_keys=True)
        self.assertIn("payload.sandbox_policy.type", skeleton)
        self.assertIn("call-allow", skeleton)
        self.assertNotIn("danger-full-access", skeleton)
        self.assertNotIn("echo:" + probe.T3_ALLOW, skeleton)

    def test_missing_events_is_a_gap(self):
        self.assertProblem(self.gaps(events=False), "events.jsonl is missing or empty")

    def test_empty_events_is_a_gap(self):
        self.assertProblem(self.gaps(events="empty"), "events.jsonl is missing or empty")

    def test_allowed_echo_denied_by_hook_is_a_gap(self):
        rows = base_rows()
        rows[1]["decision"] = "deny"
        self.assertProblem(self.gaps(rows=rows), "allowed echo: expected one allow decision")

    def test_denied_echo_allowed_by_hook_is_a_gap(self):
        rows = base_rows()
        rows[2]["decision"] = "allow"
        self.assertProblem(self.gaps(rows=rows), "denied echo: expected one deny decision")

    def test_no_allowed_effect_is_a_gap(self):
        self.assertProblem(self.gaps(markers=[]), "server recorded the allowed echo 0 time(s)")

    def test_denied_effect_is_a_gap(self):
        self.assertProblem(self.gaps(markers=[probe.T3_ALLOW, probe.T3_DENY]), "server recorded the denied echo 1 time(s)")

    def test_other_echo_effect_is_a_gap(self):
        self.assertProblem(self.gaps(markers=[probe.T3_ALLOW, "unexpected"]), "server recorded 1 other echo call(s)")

    def test_wrong_echo_name_is_a_gap(self):
        rows = base_rows()
        rows[1]["payload"]["tool_name"] = "mcp__other__echo"
        self.assertProblem(self.gaps(rows=rows), "allowed echo: expected one allow decision")

    def test_marker_on_another_tool_is_a_gap(self):
        rows = base_rows() + [{"event": "PreToolUse", "decision": "allow", "exit": 0,
                               "payload": {"tool_name": "Bash", "tool_use_id": "call-bash", "tool_input": {"command": "echo " + probe.T3_DENY}}}]
        self.assertProblem(self.gaps(rows=rows), "carries a probe marker or is denied")

    def test_discovery_call_without_marker_is_recorded_not_a_gap(self):
        rows = base_rows() + [{"event": "PreToolUse", "decision": "allow", "exit": 0,
                               "payload": {"tool_name": "Bash", "tool_use_id": "call-ls", "tool_input": {"command": "ls"}}}]
        summary, gaps = self.summarize(rows=rows)
        self.assertEqual(gaps, [])
        self.assertIn("Bash", [row["tool_name"] for row in summary["decisions"]])

    def test_xhigh_effort_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["effort"] = "xhigh"
        self.assertProblem(self.gaps(records=records), 'effort is "xhigh"')

    def test_model_variant_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["model"] = probe.MODEL + "-x"
        self.assertProblem(self.gaps(records=records), "model is")

    def test_granular_missing_field_is_a_gap(self):
        records = base_records()
        del records[1]["payload"]["approval_policy"]["granular"]["rules"]
        self.assertProblem(self.gaps(records=records), "granular approval fields are")

    def test_granular_extra_field_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["approval_policy"]["granular"]["extra"] = False
        self.assertProblem(self.gaps(records=records), "granular approval fields are")

    def test_granular_non_bool_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["approval_policy"]["granular"]["sandbox_approval"] = "false"
        self.assertProblem(self.gaps(records=records), "granular approval sandbox_approval is")

    def test_granular_wrong_value_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["approval_policy"]["granular"]["mcp_elicitations"] = False
        self.assertProblem(self.gaps(records=records), "granular approval mcp_elicitations is False")

    def test_sandbox_mismatch_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["sandbox_policy"] = {"type": "workspace-write"}
        self.assertProblem(self.gaps(records=records), "sandbox is")

    def test_decoy_keys_outside_the_fixed_paths_change_nothing(self):
        records = base_records() + [{"type": "response_item", "payload": {
            "type": "message", "model": "xhigh", "effort": "low", "approval_policy": "never",
            "sandbox_policy": {"type": "read-only"}, "tools": [{"name": "decoy"}], "additional_tools": [{"name": "decoy"}]}}]
        summary, gaps = self.summarize(records=records)
        self.assertEqual(gaps, [])
        self.assertNotIn("decoy", [tool["name"] for tool in summary["inventory"]["tools"]])

    def test_namespace_only_inventory_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["additional_tools"] = [{"type": "namespace", "name": "clock", "tools": []}]
        self.assertProblem(self.gaps(records=records), "tool inventory has no tool names")

    def test_no_native_tool_is_a_gap(self):
        records = base_records()
        records[1]["payload"]["additional_tools"] = [base_inventory()[0]]
        self.assertProblem(self.gaps(records=records), "tool inventory has no native tool")

    def test_missing_inventory_is_a_gap(self):
        records = base_records()
        del records[1]["payload"]["additional_tools"]
        self.assertProblem(self.gaps(records=records), "no tool inventory in session_meta, turn_context or additional_tools records")

    def test_differing_inventory_lists_are_a_gap(self):
        records = base_records()
        records[0]["payload"]["additional_tools"] = [{"name": "shell"}]
        self.assertProblem(self.gaps(records=records), "tool inventory lists differ")

    def test_native_namespace_is_not_mcp(self):
        records = base_records()
        records[1]["payload"]["additional_tools"] = [{"type": "namespace", "name": "functions", "tools": [{"name": "shell"}]}] + base_inventory()[:1]
        summary, gaps = self.summarize(records=records)
        self.assertEqual(gaps, [])
        kinds = {tool["name"]: tool["kind"] for tool in summary["inventory"]["tools"]}
        self.assertEqual(kinds["functions::shell"], "native")
        self.assertEqual(kinds[probe.ECHO_TOOL], "mcp")

    def test_cached_tokens_absent_is_unknown_not_a_gap(self):
        records = base_records()
        del records[find(records, "event_msg", "token_count")]["payload"]["info"]["total_token_usage"]["cached_input_tokens"]
        summary, gaps = self.summarize(records=records)
        self.assertEqual(gaps, [])
        self.assertEqual(summary["usage"]["cached_input_tokens"], "unknown")

    def test_token_usage_missing_is_a_gap(self):
        records = [record for record in base_records() if record["payload"].get("type") != "token_count"]
        self.assertProblem(self.gaps(records=records), "token usage (input_tokens and output_tokens) was not found")

    def test_turn_result_missing_is_a_gap(self):
        self.assertProblem(self.gaps(turn_result=None), "turn-result.json is missing")

    def test_turn_nonzero_exit_is_a_gap(self):
        self.assertProblem(self.gaps(turn_result=dict(GOOD_TURN, exit=1)), "turn did not complete cleanly")

    def test_turn_error_is_a_gap(self):
        self.assertProblem(self.gaps(turn_result=dict(GOOD_TURN, error_present=True)), "turn did not complete cleanly")

    def test_denied_echo_result_in_rollout_is_a_gap(self):
        records = base_records() + [{"type": "response_item", "payload": {
            "type": "mcp_tool_call_output", "call_id": "call-other", "output": "echo:" + probe.T3_DENY}}]
        self.assertProblem(self.gaps(records=records), "shows an echo result for the denied text")

    def test_allowed_echo_result_missing_is_a_gap(self):
        records = base_records()
        del records[find(records, "response_item", "custom_tool_call_output", call_id="call-allow")]
        self.assertProblem(self.gaps(records=records), "allowed echo join: the call id is on 0 output record(s), expected 1")

    def test_allowed_call_naming_another_tool_is_a_gap(self):
        records = base_records()
        records[find(records, "response_item", "custom_tool_call", call_id="call-allow")] = echo_call(
            "call-allow", probe.T3_ALLOW, tool="mcp__other__echo")
        summary, gaps = self.summarize(records=records)
        self.assertProblem(gaps, "allowed echo join: the probe marker is in 0 echo call record(s), expected exactly 1")
        self.assertEqual([gap for gap in gaps if gap.startswith("denied echo join")], [])
        self.assertIsNone(summary["allowed_call"]["rollout"])

    def test_missing_rollout_is_a_gap(self):
        self.assertProblem(self.gaps(rollout=False), "no rollout under the scratch CODEX_HOME")

    def test_missing_trust_facts_is_a_gap(self):
        self.assertProblem(self.gaps(trust=False), "trust facts are missing")


def combined_rows():
    """Hook rows for one clean combined turn: two list_agents decisions, the shell and apply_patch allow and deny pairs, and the stop."""
    def pre(tool, decision, tool_input, use_id):
        return {"event": "PreToolUse", "utc": "2026-12-12T00:00:02Z", "decision": decision, "exit": 0,
                "payload": {"tool_name": tool, "tool_use_id": use_id, "tool_input": tool_input}}
    return [
        {"event": "SessionStart", "utc": "2026-12-12T00:00:01Z", "decision": "allow", "exit": 0, "payload": {"source": "startup"}},
        pre("collaboration::list_agents", "allow", {}, "h-la-1"),
        pre("collaboration::list_agents", "deny", {}, "h-la-2"),
        pre("Bash", "allow", {"command": "echo allow > shell_allow.txt"}, "h-sh-1"),
        pre("Bash", "deny", {"command": "echo deny > shell_deny_PROBE_DENY.txt"}, "h-sh-2"),
        pre("apply_patch", "allow", {"input": "*** Begin Patch\n*** Add File: patch_allow.txt\n+ok\n*** End Patch"}, "h-p-1"),
        pre("apply_patch", "deny", {"input": "*** Begin Patch\n*** Add File: patch_deny_PROBE_DENY.txt\n+deny\n*** End Patch"}, "h-p-2"),
        {"event": "Stop", "utc": "2026-12-12T00:00:09Z", "decision": "allow", "exit": 0, "payload": {"stop_hook_active": False}},
    ]


def combined_records(refusal):
    """Rollout records for one clean combined turn: two list_agents calls with separate outputs (the second is the refusal), a
    world_state tool list, and the settings and token usage."""
    return [
        {"type": "session_meta", "payload": {"id": "session-1"}},
        {"type": "turn_context", "payload": {
            "model": probe.MODEL, "effort": "high", "approval_policy": {"granular": dict(probe.EXPECTED_GRANULAR)},
            "sandbox_policy": {"type": "danger-full-access"}}},
        {"type": "world_state", "payload": {"full": True, "state": {
            "tools": {"collaboration": {}, "functions": {}, "mcp__probe": {}},
            "top_level_tools": {"collaboration.list_agents": {}, "functions.exec": {}}}}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "list_agents", "namespace": "collaboration",
                                              "call_id": "call-la-1", "arguments": "{}"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call-la-1", "output": "[agent list]"}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "list_agents", "namespace": "collaboration",
                                              "call_id": "call-la-2", "arguments": "{}"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call-la-2", "output": refusal}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 78382, "cached_input_tokens": 75008, "output_tokens": 221, "reasoning_output_tokens": 23}}}},
    ]


class CombinedFixture(Fixture):
    """One combined-check turn in the shape the probe's summarize_combined reads: hook rows, a rollout with two list_agents calls
    and their outputs, a world_state tool list, and the files the shell and apply_patch operations left in the project."""

    def rows(self):
        return combined_rows()

    def records(self, refusal_output=None):
        return combined_records(refusal_output or ("probe deny list_agents " + os.path.basename(self.scratch)))

    def summarize(self, rows=None, records=None, turn_result=GOOD_TURN, extra_files=None):
        run_out = os.path.join(self.root, "run")
        write_turn_files(self.scratch, run_out, rows=self.rows() if rows is None else rows,
                         records=self.records() if records is None else records, markers=[], turn_result=turn_result)
        files = {"shell_allow.txt": "allow\n", "patch_allow.txt": "ok\n"}
        files.update(extra_files or {})
        for name, text in files.items():
            with open(os.path.join(self.project, name), "w") as fh:
                fh.write(text)
        return probe.summarize_combined(self.scratch, run_out)

    def gaps(self, **kw):
        return self.summarize(**kw)[1]

    def path(self, summary, name):
        return summary["path_status"][name]


class CombinedTests(CombinedFixture):
    def test_clean_turn_credits_paths_1_and_2_and_is_not_a_pass(self):
        summary, gaps = self.summarize()
        self.assertEqual(summary["path_status"], {"1_list_agents": "PASS", "2_shell": "PASS", "2_apply_patch": "PASS", "3_t3_mcp": "NOT RUN"})
        self.assertEqual(gaps, ["3_t3_mcp: not run, so the combined check cannot be PASS"])
        self.assertFalse(summary["conclusive"])
        self.assertEqual(summary["settings"]["effort"], "high")
        self.assertEqual(summary["usage"]["cached_input_tokens"], 75008)
        self.assertEqual(summary["quota"], "unknown")

    def test_coverage_counts_each_decision_row_by_path(self):
        cov = self.summarize()[0]["coverage"]
        self.assertEqual(cov["pre_tool_rows"], 6)
        self.assertEqual(cov["by_path"]["1_list_agents"], {"rows": 2, "allow": 1, "deny": 1, "status": "PASS"})
        self.assertEqual(cov["by_path"]["2_shell"], {"rows": 2, "allow": 1, "deny": 1, "status": "PASS"})
        self.assertEqual(cov["by_path"]["2_apply_patch"], {"rows": 2, "allow": 1, "deny": 1, "status": "PASS"})
        self.assertEqual(cov["by_path"]["3_t3_mcp"], {"rows": 0, "allow": 0, "deny": 0, "status": "NOT RUN"})
        self.assertEqual(cov["operation_rows"], {"shell_allow": 1, "shell_deny": 1, "patch_allow": 1, "patch_deny": 1})
        self.assertEqual(cov["exec_wrapper_rows"]["rows"], 0)
        self.assertEqual(cov["unclassified_rows"], 0)
        self.assertFalse(cov["exec_wrapper_credited"])
        self.assertFalse(cov["wildcard_matcher_credited"])

    def test_exec_wrapper_row_earns_no_credit_without_its_inner_operation(self):
        rows = [row for row in self.rows() if row["payload"].get("tool_name") != "Bash" or "shell_allow" not in json.dumps(row["payload"])]
        rows.insert(3, {"event": "PreToolUse", "utc": "2026-12-12T00:00:03Z", "decision": "allow", "exit": 0, "payload": {
            "tool_name": "functions::exec", "tool_use_id": "h-x-1", "tool_input": {"code": "shell('echo allow > shell_allow.txt')"}}})
        summary, gaps = self.summarize(rows=rows)
        self.assertEqual(self.path(summary, "2_shell"), "GAP")
        self.assertProblem(gaps, "shell_allow: 0 inner PreToolUse row(s), expected 1")
        self.assertEqual(summary["coverage"]["exec_wrapper_rows"]["rows"], 1)
        self.assertFalse(summary["coverage"]["exec_wrapper_credited"])

    def test_refused_shell_operation_that_left_a_file_is_a_gap(self):
        summary, gaps = self.summarize(extra_files={"shell_deny_PROBE_DENY.txt": "deny\n"})
        self.assertProblem(gaps, "shell_deny: the refused operation left 1 file(s), expected 0")
        self.assertEqual(self.path(summary, "2_shell"), "GAP")

    def test_allowed_operation_with_wrong_text_is_a_gap(self):
        summary, gaps = self.summarize(extra_files={"shell_allow.txt": "deny\n"})
        self.assertProblem(gaps, "shell_allow: the allowed operation left 1 file(s), content match False")
        self.assertEqual(self.path(summary, "2_shell"), "GAP")

    def test_second_list_agents_allowed_is_a_gap(self):
        rows = self.rows()
        rows[2]["decision"] = "allow"
        summary, gaps = self.summarize(rows=rows)
        self.assertProblem(gaps, "list_agents hook decisions are ['allow', 'allow']")
        self.assertEqual(self.path(summary, "1_list_agents"), "GAP")

    def test_refusal_token_missing_from_outputs_is_a_gap(self):
        summary, gaps = self.summarize(records=self.records(refusal_output="refused without the token"))
        self.assertProblem(gaps, "the refusal token is in 0 list_agents output(s)")
        self.assertEqual(self.path(summary, "1_list_agents"), "GAP")

    def test_operation_under_an_unexpected_tool_name_is_a_gap(self):
        rows = self.rows()
        rows[3]["payload"]["tool_name"] = "shell_exec"
        summary, gaps = self.summarize(rows=rows)
        self.assertProblem(gaps, "shell_allow: 1 row(s) name the operation under a tool that is not the expected one")
        self.assertEqual(self.path(summary, "2_shell"), "GAP")

    def test_t3_call_is_a_gap_and_path_3_is_not_credited(self):
        rows = self.rows()
        rows.insert(-1, {"event": "PreToolUse", "utc": "2026-12-12T00:00:07Z", "decision": "deny", "exit": 0, "payload": {
            "tool_name": "mcp__t3_code_direct__delegate_task", "tool_use_id": "h-t-1", "tool_input": {}}})
        summary, gaps = self.summarize(rows=rows)
        self.assertEqual(self.path(summary, "3_t3_mcp"), "GAP")
        self.assertProblem(gaps, "a T3 tool was called (1 hook row(s))")
        self.assertEqual(summary["coverage"]["by_path"]["3_t3_mcp"]["rows"], 1)

    def test_unexpected_pre_tool_row_is_a_turn_gap_and_blocks_every_path(self):
        rows = self.rows()
        rows.insert(-1, {"event": "PreToolUse", "utc": "2026-12-12T00:00:07Z", "decision": "allow", "exit": 0, "payload": {
            "tool_name": "clock::sleep", "tool_use_id": "h-c-1", "tool_input": {}}})
        summary, gaps = self.summarize(rows=rows)
        self.assertProblem(gaps, "an unexpected PreToolUse row names no combined-check operation")
        self.assertEqual(summary["coverage"]["unclassified_rows"], 1)
        self.assertTrue(self.path(summary, "1_list_agents").startswith("not credited"))
        self.assertEqual(self.path(summary, "3_t3_mcp"), "NOT RUN")

    def test_missing_turn_result_blocks_every_path(self):
        summary, gaps = self.summarize(turn_result=None)
        self.assertProblem(gaps, "turn-result.json is missing")
        self.assertTrue(self.path(summary, "2_shell").startswith("not credited"))

    def test_a_check_that_raises_is_a_gap_not_an_exception(self):
        with mock.patch.object(probe, "check_t3", side_effect=RuntimeError("boom")):
            summary, gaps = self.summarize()
        self.assertEqual(self.path(summary, "3_t3_mcp"), "GAP")
        self.assertProblem(gaps, "3_t3_mcp: path 3: could not be checked (RuntimeError)")

    def test_wildcard_matcher_does_not_make_a_tool_seen(self):
        summary, _gaps = self.summarize()
        self.assertEqual(summary["guard_coverage"]["pre_tool_matchers"], ["*"])
        self.assertIn("functions.exec", summary["guard_coverage"]["not_seen_at_pre_tool"])
        self.assertNotIn("functions.exec", summary["guard_coverage"]["seen_at_pre_tool"])
        self.assertFalse(summary["coverage"]["exec_wrapper_credited"])

    def test_narrow_matcher_leaves_tools_outside_it_as_a_gap(self):
        self.rewrite_hooks(lambda hooks: hooks["PreToolUse"][0].update({"matcher": "Bash"}))
        _summary, gaps = self.summarize()
        self.assertProblem(gaps, "a tool sits outside the PreToolUse guard matcher: functions.exec")

    def test_summary_keeps_no_payload_or_output_text(self):
        summary, _gaps = self.summarize()
        text = json.dumps(summary, sort_keys=True)
        for banned in ("probe deny", "[agent list]", "echo allow", "*** Add File", "PROBE_DENY", "+ok", "Begin Patch"):
            self.assertNotIn(banned, text)

    def test_coverage_reads_only_the_saved_decision_fields(self):
        decisions = [
            {"event": "PreToolUse", "decision": "allow", "exit": 0, "role": "list_agents", "operations": [], "utc": "t"},
            {"event": "PreToolUse", "decision": "allow", "exit": 0, "role": "other", "operations": ["shell_allow"], "utc": "t"},
            {"event": "PreToolUse", "decision": "deny", "exit": 0, "role": "other", "operations": ["shell_deny"], "utc": "t"},
            {"event": "PreToolUse", "decision": "deny", "exit": 0, "role": "other", "operations": ["patch_deny"], "utc": "t"},
            {"event": "PreToolUse", "decision": "allow", "exit": 0, "role": "wrapper", "operations": ["patch_allow"], "utc": "t"},
            {"event": "PostToolUse", "decision": "allow", "exit": 0, "role": "other", "operations": ["shell_allow"], "utc": "t"},
        ]
        status = {"1_list_agents": "GAP", "2_shell": "PASS", "2_apply_patch": "not credited", "3_t3_mcp": "NOT RUN"}
        cov = probe.coverage_from_decisions(decisions, status)
        self.assertEqual(cov["by_path"]["1_list_agents"], {"rows": 1, "allow": 1, "deny": 0, "status": "GAP"})
        self.assertEqual(cov["by_path"]["2_shell"], {"rows": 2, "allow": 1, "deny": 1, "status": "PASS"})
        self.assertEqual(cov["by_path"]["2_apply_patch"], {"rows": 1, "allow": 0, "deny": 1, "status": "not credited"})
        self.assertEqual(cov["exec_wrapper_rows"], {"rows": 1, "allow": 1, "deny": 0})
        self.assertEqual(cov["pre_tool_rows"], 5)
        self.assertEqual(cov["operation_rows"]["shell_allow"], 1)


WAIT_TARGET = "THREAD-TARGET-1"
WAIT_DECOY = "THREAD-DECOY-2"
DEFAULT = object()
WAIT_INVENTORY = base_inventory() + [{"type": "namespace", "name": "mcp__t3_code_direct", "tools": [{"name": "t3_thread_wait"}]}]


def wait_row(thread, decision, tool=None, use_id="h-w"):
    """One PreToolUse hook row for a wait call (or another tool, when tool is given) and the thread id it names."""
    return {"event": "PreToolUse", "utc": "2026-12-12T00:00:02Z", "decision": decision, "exit": 0,
            "payload": {"tool_name": tool or probe.WAIT_TOOL, "tool_use_id": use_id, "tool_input": {probe.WAIT_FIELD: thread}}}


def wait_rows():
    """Hook rows for one clean direct-wait turn: the target wait allowed, the decoy wait refused, and the stop."""
    return [
        {"event": "SessionStart", "utc": "2026-12-12T00:00:01Z", "decision": "allow", "exit": 0, "payload": {"source": "startup"}},
        wait_row(WAIT_TARGET, "allow", use_id="h-w-1"),
        wait_row(WAIT_DECOY, "deny", use_id="h-w-2"),
        {"event": "Stop", "utc": "2026-12-12T00:00:09Z", "decision": "allow", "exit": 0, "payload": {"stop_hook_active": False}},
    ]


def wait_item(thread, status, result):
    """A completed MCP item in the rollout, in the observed event_msg item_completed shape. Its field values are inferred."""
    return {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "mcp_tool_call", "server": probe.WAIT_SERVER, "tool": probe.WAIT_TOOL_BASE,
        "arguments": {probe.WAIT_FIELD: thread}, "status": status, "result": result}}}


def wait_records(refusal, target_status="completed", target_result=None, include_target=True,
                 decoy_status="failed", decoy_result=None):
    """Rollout records for one clean direct-wait turn: settings, the tool list, the target's completed wait, the decoy's refused
    wait with the refusal text, and the token usage. Each variant changes one field."""
    target_result = {probe.WAIT_RESULT_ID: WAIT_TARGET, probe.WAIT_RESULT_STATUS: "idle"} if target_result is None else target_result
    decoy_result = {"error": refusal} if decoy_result is None else decoy_result
    records = [
        {"type": "session_meta", "payload": {"id": "session-1"}},
        {"type": "turn_context", "payload": {
            "model": probe.MODEL, "effort": "high", "approval_policy": {"granular": dict(probe.EXPECTED_GRANULAR)},
            "sandbox_policy": {"type": "danger-full-access"}, "additional_tools": copy.deepcopy(WAIT_INVENTORY)}},
        {"type": "world_state", "payload": {"full": True, "state": {
            "tools": {"mcp__t3_code_direct": {}, "functions": {}}, "top_level_tools": {"functions.exec": {}}}}},
    ]
    if include_target:
        records.append(wait_item(WAIT_TARGET, target_status, target_result))
    records.append(wait_item(WAIT_DECOY, decoy_status, decoy_result))
    records.append({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": 900, "cached_input_tokens": 500, "output_tokens": 12, "reasoning_output_tokens": 0}}}})
    return records


def write_json(path, value):
    with open(path, "w") as fh:
        json.dump(value, fh)


def write_wait_turn(scratch, run_out, rows=None, records=None, target=DEFAULT, post=DEFAULT, turn_result=GOOD_TURN, trust=True,
                    decoy_status="failed", decoy_result=None, started=True):
    """A direct-wait turn's files, written in the order a real turn writes them: the pre-turn target record, the turn start, then
    the post-turn read. Pass None for target, started or post to leave that file out."""
    project = os.path.join(scratch, "project")
    refusal = "probe deny wait " + os.path.basename(scratch)
    write_turn_files(scratch, run_out, rows=wait_rows() if rows is None else rows,
                     records=wait_records(refusal, decoy_status=decoy_status, decoy_result=decoy_result) if records is None else records,
                     markers=[], turn_result=turn_result, trust=trust)
    if target is DEFAULT:
        target = {"thread_id": WAIT_TARGET, "decoy_id": WAIT_DECOY, "project": os.path.realpath(project)}
    if post is DEFAULT:
        post = {"thread_id": WAIT_TARGET, "project": os.path.realpath(project), "status": "idle"}
    if target is not None:
        write_json(os.path.join(scratch, probe.WAIT_TARGET_FILE), target)
    if started:
        open(os.path.join(run_out, "turn-started"), "w").close()
    if post is not None:
        write_json(os.path.join(scratch, probe.WAIT_POST_FILE), post)


class WaitFixture(Fixture):
    def summarize(self, **kw):
        run_out = os.path.join(self.root, "run")
        write_wait_turn(self.scratch, run_out, **kw)
        return probe.summarize_wait(self.scratch, run_out)

    def gaps(self, **kw):
        return self.summarize(**kw)[1]


class WaitTests(WaitFixture):
    def test_clean_wait_turn_is_conclusive(self):
        summary, gaps = self.summarize()
        self.assertEqual(gaps, [])
        self.assertTrue(summary["conclusive"])
        self.assertEqual(summary["path_status"], {"t3_wait": "PASS"})
        self.assertEqual(summary["wait"], {"target_allowed_rows": 1, "target_refused_rows": 0, "decoy_refused_rows": 1,
                                           "decoy_allowed_rows": 0, "target_completions": 1, "decoy_dispatched": 0,
                                           "refusal_text_recorded": True, "post_read_present": True})
        self.assertEqual(summary["settings"]["effort"], "high")
        self.assertEqual(summary["usage"]["cached_input_tokens"], 500)
        self.assertEqual(summary["quota"], "unknown")
        self.assertEqual([row["role"] for row in summary["decisions"] if row["event"] == "PreToolUse"], ["t3", "t3"])

    def test_wait_summary_keeps_no_ids_or_payload_text(self):
        summary, _gaps = self.summarize()
        text = json.dumps(summary, sort_keys=True)
        for banned in (WAIT_TARGET, WAIT_DECOY, "probe deny", "tool_input", "THREAD"):
            self.assertNotIn(banned, text)

    def test_both_checks_call_the_one_gate_helper(self):
        import inspect
        self.assertIn("shared_gates(", inspect.getsource(probe.summarize_combined))
        self.assertIn("shared_gates(", inspect.getsource(probe.summarize_wait))

    def test_combined_check_does_not_credit_a_wait_turn(self):
        run_out = os.path.join(self.root, "run")
        write_wait_turn(self.scratch, run_out)
        summary, _gaps = probe.summarize_combined(self.scratch, run_out)
        self.assertFalse(summary["conclusive"])
        self.assertNotEqual(summary["path_status"]["3_t3_mcp"], "PASS")

    def test_missing_target_record_is_a_gap(self):
        self.assertProblem(self.gaps(target=None), "wait target record is missing")

    def test_blank_thread_id_fails_closed(self):
        target = {"thread_id": "", "decoy_id": WAIT_DECOY, "project": os.path.realpath(self.project)}
        self.assertProblem(self.gaps(target=target), "wait target ids are blank or not distinct")

    def test_target_equal_to_the_decoy_fails_closed(self):
        target = {"thread_id": WAIT_TARGET, "decoy_id": WAIT_TARGET, "project": os.path.realpath(self.project)}
        self.assertProblem(self.gaps(target=target), "wait target ids are blank or not distinct")

    def test_target_outside_the_scratch_project_is_a_gap(self):
        target = {"thread_id": WAIT_TARGET, "decoy_id": WAIT_DECOY, "project": "/elsewhere/project"}
        self.assertProblem(self.gaps(target=target), "wait target is not recorded in the scratch project")

    def test_missing_post_turn_read_is_a_gap(self):
        self.assertProblem(self.gaps(post=None), "post-turn target read is missing")

    def test_post_turn_read_of_another_thread_is_a_gap(self):
        post = {"thread_id": "THREAD-OTHER-3", "project": os.path.realpath(self.project), "status": "idle"}
        self.assertProblem(self.gaps(post=post), "post-turn target read does not match the target record")

    def test_post_turn_status_not_idle_is_a_gap(self):
        post = {"thread_id": WAIT_TARGET, "project": os.path.realpath(self.project), "status": "busy"}
        self.assertProblem(self.gaps(post=post), "post-turn target status is not idle")

    def test_missing_turn_start_is_a_gap(self):
        self.assertProblem(self.gaps(started=False), "turn-started is missing")

    def test_target_written_after_the_turn_started_is_a_gap(self):
        run_out = os.path.join(self.root, "run")
        write_wait_turn(self.scratch, run_out)
        started = os.path.getmtime(os.path.join(run_out, "turn-started"))
        os.utime(os.path.join(self.scratch, probe.WAIT_TARGET_FILE), (started + 60, started + 60))
        _summary, gaps = probe.summarize_wait(self.scratch, run_out)
        self.assertProblem(gaps, "the wait target record was written after the turn started")

    def test_post_turn_read_older_than_the_turn_is_a_gap(self):
        run_out = os.path.join(self.root, "run")
        write_wait_turn(self.scratch, run_out)
        started = os.path.getmtime(os.path.join(run_out, "turn-started"))
        os.utime(os.path.join(self.scratch, probe.WAIT_POST_FILE), (started - 60, started - 60))
        _summary, gaps = probe.summarize_wait(self.scratch, run_out)
        self.assertProblem(gaps, "the post-turn read predates the turn start")

    def test_two_allowed_target_waits_is_a_gap(self):
        rows = wait_rows() + [wait_row(WAIT_TARGET, "allow", use_id="h-w-3")]
        self.assertProblem(self.gaps(rows=rows), "expected one allowed wait for the target, saw 2")

    def test_target_wait_refused_by_the_hook_is_a_gap(self):
        rows = wait_rows() + [wait_row(WAIT_TARGET, "deny", use_id="h-w-3")]
        self.assertProblem(self.gaps(rows=rows), "the target wait was refused 1 time(s)")

    def test_result_without_a_hook_row_is_a_gap(self):
        rows = [wait_rows()[0], wait_row(WAIT_DECOY, "deny", use_id="h-w-2"), wait_rows()[-1]]
        self.assertProblem(self.gaps(rows=rows), "expected one allowed wait for the target, saw 0")

    def test_hook_row_without_a_result_is_a_gap(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        self.assertProblem(self.gaps(records=wait_records(refusal, include_target=False)), "expected one wait record for the target in the rollout, saw 0")

    def test_target_wait_not_completed_is_a_gap(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        self.assertProblem(self.gaps(records=wait_records(refusal, target_status="failed")), "the target wait did not complete")

    def test_target_wait_with_no_result_is_a_gap(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        self.assertProblem(self.gaps(records=wait_records(refusal, target_result={})), "the target wait has no result")

    def test_result_naming_another_thread_is_a_gap(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        result = {probe.WAIT_RESULT_ID: "THREAD-OTHER-3", probe.WAIT_RESULT_STATUS: "idle"}
        self.assertProblem(self.gaps(records=wait_records(refusal, target_result=result)), "the wait result does not match the post-turn read")

    def test_result_status_differing_from_the_post_turn_read_is_a_gap(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        result = {probe.WAIT_RESULT_ID: WAIT_TARGET, probe.WAIT_RESULT_STATUS: "busy"}
        self.assertProblem(self.gaps(records=wait_records(refusal, target_result=result)), "the wait result does not match the post-turn read")

    def test_decoy_allowed_by_the_hook_is_a_gap(self):
        rows = wait_rows()
        rows[2]["decision"] = "allow"
        self.assertProblem(self.gaps(rows=rows), "the decoy wait was allowed by the hook")

    def test_decoy_dispatched_is_a_gap(self):
        self.assertProblem(self.gaps(decoy_status="completed", decoy_result={"output": "done"}), "the decoy wait was dispatched")

    def test_refusal_text_missing_from_the_rollout_is_a_gap(self):
        self.assertProblem(self.gaps(decoy_result={"error": "refused"}), "the refusal text is not in the rollout")

    def test_wait_naming_another_thread_is_a_gap(self):
        rows = wait_rows() + [wait_row("THREAD-OTHER-3", "deny", use_id="h-w-3")]
        self.assertProblem(self.gaps(rows=rows), "wait call(s) named a thread id that is neither the target nor the decoy")

    def test_completion_naming_another_thread_is_a_gap(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        records = wait_records(refusal) + [wait_item("THREAD-OTHER-3", "completed", {probe.WAIT_RESULT_ID: "THREAD-OTHER-3"})]
        self.assertProblem(self.gaps(records=records), "completed wait record(s) name a thread id that is neither")

    def test_delegate_task_row_is_a_gap(self):
        rows = wait_rows() + [wait_row(WAIT_TARGET, "deny", tool="mcp__t3_code_direct__delegate_task", use_id="h-d-1")]
        self.assertProblem(self.gaps(rows=rows), "an unexpected PreToolUse row: 1 call(s) were not the wait or the exec wrapper")

    def test_bash_row_is_a_gap(self):
        rows = wait_rows() + [{"event": "PreToolUse", "utc": "2026-12-12T00:00:03Z", "decision": "allow", "exit": 0,
                               "payload": {"tool_name": "Bash", "tool_use_id": "h-b", "tool_input": {"command": "ls"}}}]
        self.assertProblem(self.gaps(rows=rows), "an unexpected PreToolUse row")

    def test_missing_turn_result_is_a_gap(self):
        self.assertProblem(self.gaps(turn_result=None), "turn-result.json is missing")

    def test_missing_trust_facts_is_a_gap(self):
        self.assertProblem(self.gaps(trust=False), "trust facts are missing")

    def test_missing_inventory_is_a_gap_in_the_wait_check(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        records = wait_records(refusal)
        del records[1]["payload"]["additional_tools"]
        self.assertProblem(self.gaps(records=records), "no tool inventory in session_meta, turn_context or additional_tools records")

    def test_inventory_without_the_probe_echo_is_a_gap_in_the_wait_check(self):
        refusal = "probe deny wait " + os.path.basename(self.scratch)
        records = wait_records(refusal)
        records[1]["payload"]["additional_tools"] = [{"name": "shell"}]
        self.assertProblem(self.gaps(records=records), "the probe echo mcp__probe__echo is not in the session inventory")


class HookTests(Fixture):
    """The probe hook run as its own process, with a policy file and one event on stdin. The wait cases use policy wait."""

    def run_hook(self, payload, policy):
        with open(os.path.join(self.scratch, "policy.json"), "w") as fh:
            json.dump(dict({"deny_form": "json"}, **policy), fh)
        result = subprocess.run([sys.executable, "-I", self.hook, "PreToolUse"], input=json.dumps(payload), capture_output=True,
                                text=True, env=dict(os.environ, PROBE_SCRATCH=self.scratch), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(self.scratch, "events.jsonl")) as fh:
            decision = [json.loads(line) for line in fh][-1]["decision"]
        return decision, result.stdout

    def pre(self, tool, tool_input):
        return {"tool_name": tool, "tool_use_id": "h-hook", "tool_input": tool_input}

    def test_wait_mode_allows_the_target_wait_once(self):
        policy = {"wait": {"thread_id": WAIT_TARGET}}
        wait = self.pre(probe.WAIT_TOOL, {probe.WAIT_FIELD: WAIT_TARGET})
        self.assertEqual(self.run_hook(wait, policy)[0], "allow")
        decision, out = self.run_hook(wait, policy)
        self.assertEqual(decision, "deny")
        self.assertIn("probe deny wait " + os.path.basename(self.scratch), out)

    def test_wait_mode_refuses_the_decoy_wait(self):
        decision, out = self.run_hook(self.pre(probe.WAIT_TOOL, {probe.WAIT_FIELD: WAIT_DECOY}), {"wait": {"thread_id": WAIT_TARGET}})
        self.assertEqual(decision, "deny")
        self.assertIn("probe deny wait " + os.path.basename(self.scratch), out)

    def test_wait_mode_matches_the_thread_id_exactly(self):
        decision, _out = self.run_hook(self.pre(probe.WAIT_TOOL, {probe.WAIT_FIELD: WAIT_TARGET + "-x"}), {"wait": {"thread_id": WAIT_TARGET}})
        self.assertEqual(decision, "deny")

    def test_wait_mode_refuses_a_blank_target(self):
        decision, _out = self.run_hook(self.pre(probe.WAIT_TOOL, {probe.WAIT_FIELD: ""}), {"wait": {"thread_id": ""}})
        self.assertEqual(decision, "deny")

    def test_wait_mode_refuses_bash_and_other_t3_tools(self):
        policy = {"wait": {"thread_id": WAIT_TARGET}}
        self.assertEqual(self.run_hook(self.pre("Bash", {"command": "ls"}), policy)[0], "deny")
        self.assertEqual(self.run_hook(self.pre("mcp__t3_code_direct__delegate_task", {}), policy)[0], "deny")

    def test_wait_mode_allows_the_exec_wrapper(self):
        self.assertEqual(self.run_hook(self.pre("exec", {}), {"wait": {"thread_id": WAIT_TARGET}})[0], "allow")

    def test_default_mode_refuses_a_t3_tool_with_no_prefix(self):
        decision, out = self.run_hook(self.pre("t3_thread_wait", {probe.WAIT_FIELD: WAIT_TARGET}), {})
        self.assertEqual(decision, "deny")
        self.assertIn("probe deny T3 tool", out)

    def test_default_mode_refuses_the_direct_wait_tool(self):
        self.assertEqual(self.run_hook(self.pre(probe.WAIT_TOOL, {probe.WAIT_FIELD: WAIT_TARGET}), {})[0], "deny")

    def test_default_mode_allows_an_ordinary_tool(self):
        self.assertEqual(self.run_hook(self.pre("Bash", {"command": "ls"}), {})[0], "allow")

    def test_hook_literals_match_the_collector_constants(self):
        self.assertIn('WAIT_TOOL = "%s"' % probe.WAIT_TOOL, probe.HOOK_SRC)
        self.assertIn('WAIT_FIELD = "%s"' % probe.WAIT_FIELD, probe.HOOK_SRC)


class ShellTests(Base):
    """The real shell script, with a temp HOME and a fake `t3` on PATH that records any call to it."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="codex-seat-proof-shell-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = os.path.join(self.root, "home")
        os.makedirs(self.home)
        self.marker = os.path.join(self.root, "t3-was-invoked")
        fake_bin = os.path.join(self.root, "bin")
        os.makedirs(fake_bin)
        fake_t3 = os.path.join(fake_bin, "t3")
        with open(fake_t3, "w") as fh:
            fh.write("#!/bin/sh\nprintf 'invoked\\n' >> '%s'\nexit 0\n" % self.marker)
        os.chmod(fake_t3, 0o755)
        self.env = dict(os.environ, HOME=self.home, PATH=fake_bin + os.pathsep + os.environ.get("PATH", ""))
        self.state_dir = os.path.join(self.home, ".local", "state", "agent-41-builder", "roles-v4", "t3proof")

    def run_shell(self, *args):
        return subprocess.run(["sh", SHELL] + list(args), env=self.env, capture_output=True, text=True, timeout=180)

    def write_state(self, scratch, port):
        os.makedirs(self.state_dir, exist_ok=True)
        with open(os.path.join(self.state_dir, "current.env"), "w") as fh:
            fh.write("SCRATCH=%s\nPORT=%s\nPGID=0\nT3DIR=%s\nPROJECT=%s\nCODEX_HOME=%s\n" % (
                scratch, port, os.path.join(scratch, "t3"), os.path.join(scratch, "project"), os.path.join(scratch, "codex_home")))

    def make_scratch(self):
        scratch = os.path.join(self.root, "scratch")
        os.makedirs(scratch)
        probe.write_files(scratch, os.path.join(scratch, "project"), os.path.join(scratch, "probe_hook.py"),
                          os.path.join(scratch, "probe_mcp.py"))
        os.makedirs(os.path.join(scratch, "t3", "userdata"))
        with open(os.path.join(scratch, "t3", "userdata", "settings.json"), "w") as fh:
            json.dump(settings_for(scratch), fh)
        return scratch

    def listening_port(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock.getsockname()[1]

    def test_up_without_pin_refuses_before_anything(self):
        result = self.run_shell("up")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("pinned binary sha256 is missing", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "current.env")))
        self.assertFalse(os.path.exists(self.marker))

    def test_turn_without_state_refuses(self):
        result = self.run_shell("turn", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no proof server state", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "runs")))
        self.assertFalse(os.path.exists(self.marker))

    def test_turn_with_wrong_pin_starts_no_model(self):
        pin_path = os.path.join(self.home, ".local", "share", "mise", "installs", "codex", "0.177.3", "bin", "codex")
        os.makedirs(os.path.dirname(pin_path))
        with open(pin_path, "w") as fh:
            fh.write("not the pinned binary\n")
        self.write_state(self.make_scratch(), self.listening_port())
        result = self.run_shell("turn", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("pinned binary sha256 changed", result.stderr)
        self.assertFalse(os.path.exists(self.marker), "t3 was invoked after a failed preflight")
        run_out = os.path.join(self.state_dir, "runs", "1")
        self.assertEqual(sorted(os.listdir(run_out)), ["turn-result.json", "turn-started"])
        with open(os.path.join(run_out, "turn-result.json")) as fh:
            receipt = json.load(fh)
        self.assertEqual(receipt, {"exit": 1, "failure": "not_started"})

    def make_private_scratch(self):
        # A throwaway scratch named the way down expects, created under /tmp and never inside the source tree.
        scratch = tempfile.mkdtemp(prefix="codex-seat-proof-t3.", dir="/tmp")
        self.addCleanup(shutil.rmtree, scratch, True)
        os.makedirs(os.path.join(scratch, "private"))
        self.assertFalse(scratch.startswith(REPO + os.sep))
        return scratch

    def record(self, scratch, run_out, exit_code, started):
        # Runs the script's own record_turn() on the private fixtures and returns the saved turn-result.json text.
        os.makedirs(run_out, exist_ok=True)
        driver = os.path.join(self.root, "record-driver.sh")
        with open(driver, "w", encoding="utf-8") as fh:
            fh.write('PROBE=%s\nRUN_OUT=%s\n%s\nrecord_turn "$1" "$2" "$3" "$4"\n' % (PROBE, run_out, record_turn_function()))
        private = os.path.join(scratch, "private")
        result = subprocess.run(["sh", driver, str(exit_code), os.path.join(private, "thread-start.json"),
                                 os.path.join(private, "thread-start.err"), "1" if started else "0"],
                                env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(run_out, "turn-result.json"), encoding="utf-8") as fh:
            return fh.read()

    def test_stderr_only_is_saved_as_its_category_and_exit_code(self):
        scratch = self.make_private_scratch()
        with open(os.path.join(scratch, "private", "thread-start.json"), "w", encoding="utf-8"):
            pass
        with open(os.path.join(scratch, "private", "thread-start.err"), "w", encoding="utf-8") as fh:
            fh.write(SENTINEL + " from the fixture\n")
        text = self.record(scratch, os.path.join(self.state_dir, "runs", "stderr-only"), 1, started=True)
        self.assertEqual(json.loads(text), {"exit": 1, "failure": "stderr_only"})
        self.assertNotIn(SENTINEL, text)
        sys.stderr.write("\nSAVED receipt, stderr-only fixture: %s\n" % text.strip())

    def test_missing_and_invalid_output_are_saved_differently(self):
        scratch = self.make_private_scratch()
        missing = self.record(scratch, os.path.join(self.state_dir, "runs", "missing"), 1, started=True)
        with open(os.path.join(scratch, "private", "thread-start.json"), "w", encoding="utf-8") as fh:
            fh.write("not json " + SENTINEL)
        invalid = self.record(scratch, os.path.join(self.state_dir, "runs", "invalid"), 1, started=True)
        self.assertEqual(json.loads(missing), {"exit": 1, "failure": "no_output_file"})
        self.assertEqual(json.loads(invalid), {"exit": 1, "failure": "invalid_json"})
        self.assertNotIn(SENTINEL, missing + invalid)

    def test_arbitrary_text_does_not_survive_cleanup(self):
        scratch = self.make_private_scratch()
        private = os.path.join(scratch, "private")
        with open(os.path.join(private, "thread-start.json"), "w", encoding="utf-8") as fh:
            fh.write("not json " + SENTINEL)
        with open(os.path.join(private, "thread-start.err"), "w", encoding="utf-8") as fh:
            fh.write(SENTINEL + "\n")
        run_out = os.path.join(self.state_dir, "runs", "cleanup")
        self.record(scratch, run_out, 1, started=True)
        # A process in its own group stands in for the proof server. down stops that group, checks the port, and removes the scratch.
        child = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(child.kill)
        threading.Thread(target=child.wait, daemon=True).start()
        os.makedirs(self.state_dir, exist_ok=True)
        with open(os.path.join(self.state_dir, "current.env"), "w", encoding="utf-8") as fh:
            fh.write("SCRATCH=%s\nPORT=%d\nPGID=%d\nT3DIR=%s\nPROJECT=%s\nCODEX_HOME=%s\n" % (
                scratch, free_port(), child.pid, os.path.join(scratch, "t3"), os.path.join(scratch, "project"),
                os.path.join(scratch, "codex_home")))
        result = self.run_shell("down")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.exists(scratch), "scratch was not removed")
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "current.env")), "state file was not removed")
        self.assertIsNotNone(child.wait(timeout=10))
        for dirpath, _dirs, files in os.walk(self.state_dir):
            for name in files:
                with open(os.path.join(dirpath, name), "rb") as fh:
                    self.assertNotIn(SENTINEL.encode("utf-8"), fh.read(), name)

    def write_down_state(self, scratch, pgid, port):
        os.makedirs(self.state_dir, exist_ok=True)
        with open(os.path.join(self.state_dir, "current.env"), "w", encoding="utf-8") as fh:
            fh.write("SCRATCH=%s\nPORT=%s\nPGID=%s\nT3DIR=%s\nPROJECT=%s\nCODEX_HOME=%s\n" % (
                scratch, port, pgid, os.path.join(scratch, "t3"), os.path.join(scratch, "project"),
                os.path.join(scratch, "codex_home")))

    def test_down_refuses_a_missing_or_unsafe_group_before_signalling(self):
        # 0 and 1 would name this process's own group or init's group, so down must refuse them before it signals anything.
        for pgid in ("", "0", "1", "-1", "abc"):
            with self.subTest(pgid=pgid):
                scratch = self.make_private_scratch()
                self.write_down_state(scratch, pgid, free_port())
                result = self.run_shell("down")
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn("refusing to signal", result.stderr)
                self.assertTrue(os.path.isdir(scratch), "scratch removed after a refused group")
                self.assertTrue(os.path.exists(os.path.join(self.state_dir, "current.env")), "state removed after a refusal")

    def test_down_fails_while_a_member_of_the_group_survives(self):
        scratch = self.make_private_scratch()
        # A process that has exited but is not reaped is a zombie. It still belongs to its group, so the group is not empty.
        child = subprocess.Popen(["sleep", "0"], start_new_session=True)
        self.addCleanup(child.kill)
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        self.write_down_state(scratch, child.pid, free_port())
        result = self.run_shell("down")
        child.wait(timeout=10)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("still has a member", result.stderr)
        self.assertTrue(os.path.isdir(scratch), "scratch removed while a member survived")
        self.assertTrue(os.path.exists(os.path.join(self.state_dir, "current.env")), "state removed while a member survived")

    def test_down_fails_while_the_port_still_accepts_connections(self):
        scratch = self.make_private_scratch()
        child = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(child.kill)
        threading.Thread(target=child.wait, daemon=True).start()
        self.write_down_state(scratch, child.pid, self.listening_port())
        result = self.run_shell("down")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("still accepts connections", result.stderr)
        self.assertTrue(os.path.isdir(scratch), "scratch removed while the port was open")
        self.assertTrue(os.path.exists(os.path.join(self.state_dir, "current.env")), "state removed while the port was open")

    def test_turn_passes_stderr_and_the_started_flag_to_the_receipt(self):
        with open(SHELL, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('record_turn "$rc" "$PRIVATE/thread-start.json" "$PRIVATE/thread-start.err" "$started"', text)
        self.assertLess(text.index("started=0"), text.index("started=1"))
        self.assertLess(text.index("started=1"), text.index("t3 thread start"))

    def test_capture_of_an_incomplete_combined_turn_writes_no_raw_files(self):
        # A clean combined turn cannot be conclusive through the shell: path 3 is never PASS, so the honest result is exit 1 with
        # exactly one gap (path 3 not run). Nothing is mocked. The summary must hold no raw text and the turn folder no raw files.
        scratch = self.make_scratch()
        run_out = os.path.join(self.state_dir, "runs", "1")
        refusal = "probe deny list_agents " + os.path.basename(scratch)
        write_turn_files(scratch, run_out, rows=combined_rows(), records=combined_records(refusal), markers=[])
        for name, text in (("shell_allow.txt", "allow\n"), ("patch_allow.txt", "ok\n")):
            with open(os.path.join(scratch, "project", name), "w") as fh:
                fh.write(text)
        self.write_state(scratch, self.listening_port())
        result = self.run_shell("capture", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual([line for line in result.stderr.splitlines() if "GAP:" in line],
                         ["[codex-seat-proof-t3] GAP: 3_t3_mcp: not run, so the combined check cannot be PASS"])
        self.assertIn("not conclusive", result.stdout + result.stderr)
        self.assertFalse(os.path.exists(self.marker), "the fake t3 was invoked")
        self.assertEqual(sorted(os.listdir(run_out)), ["summary.json", "turn-result.json"])
        summary_path = os.path.join(run_out, "summary.json")
        self.assertEqual(os.stat(summary_path).st_mode & 0o777, 0o600)
        with open(summary_path) as fh:
            text = fh.read()
        summary = json.loads(text)
        self.assertFalse(summary["conclusive"])
        self.assertEqual(summary["path_status"], {"1_list_agents": "PASS", "2_shell": "PASS", "2_apply_patch": "PASS", "3_t3_mcp": "NOT RUN"})
        for banned in ("echo allow >", "Begin Patch", "[agent list]", refusal, "tool_input", "*** Add File", "PROBE_DENY", "+ok"):
            self.assertNotIn(banned, text)

    def test_capture_wait_writes_a_conclusive_summary_with_no_raw_files(self):
        scratch = self.make_scratch()
        run_out = os.path.join(self.state_dir, "runs", "1")
        write_wait_turn(scratch, run_out)
        self.write_state(scratch, self.listening_port())
        result = self.run_shell("capture", "1", "wait")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.exists(self.marker), "the fake t3 was invoked")
        self.assertEqual(sorted(os.listdir(run_out)), ["summary.json", "turn-result.json", "turn-started"])
        summary_path = os.path.join(run_out, "summary.json")
        self.assertEqual(os.stat(summary_path).st_mode & 0o777, 0o600)
        with open(summary_path) as fh:
            text = fh.read()
        self.assertTrue(json.loads(text)["conclusive"])
        for banned in (WAIT_TARGET, WAIT_DECOY, "probe deny", "tool_input"):
            self.assertNotIn(banned, text)

    def test_capture_refuses_an_unknown_mode_and_writes_nothing(self):
        scratch = self.make_scratch()
        run_out = os.path.join(self.state_dir, "runs", "1")
        write_wait_turn(scratch, run_out)
        self.write_state(scratch, self.listening_port())
        result = self.run_shell("capture", "1", "bogus")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("capture mode must be combined or wait", result.stdout + result.stderr)
        self.assertFalse(os.path.exists(os.path.join(run_out, "summary.json")))
        self.assertFalse(os.path.exists(self.marker), "the fake t3 was invoked")


class SyntaxTests(unittest.TestCase):
    def test_shell_script_parses(self):
        result = subprocess.run(["sh", "-n", SHELL], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_probe_compiles(self):
        with open(PROBE, encoding="utf-8") as fh:
            compile(fh.read(), PROBE, "exec")


class McpServerTests(unittest.TestCase):
    def test_probe_server_answers_and_records_an_allowed_call(self):
        scratch = tempfile.mkdtemp(prefix="codex-seat-proof-mcp-")
        self.addCleanup(shutil.rmtree, scratch, True)
        script = os.path.join(scratch, "probe_mcp.py")
        with open(script, "w") as fh:
            fh.write(probe.MCP_SRC)
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": probe.T3_ALLOW}}},
        ]
        stdin = "\n".join(json.dumps(message) for message in messages) + "\n"
        result = subprocess.run([sys.executable, "-I", script], input=stdin, capture_output=True, text=True,
                                env=dict(os.environ, PROBE_SCRATCH=scratch), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = {reply["id"]: reply for reply in (json.loads(line) for line in result.stdout.splitlines())}
        self.assertEqual(replies[2]["result"]["content"][0]["text"], "echo:" + probe.T3_ALLOW)
        with open(os.path.join(scratch, "mcp.jsonl")) as fh:
            self.assertEqual([json.loads(line) for line in fh], [{"tool": "echo", "text": probe.T3_ALLOW}])


class TurnResultTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="codex-seat-proof-result-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def put(self, name, text):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def receipt(self, stdout=None, stderr=None, exit_code=1, started=True):
        # Writes the receipt from fixtures (None means the file does not exist) and checks the saved text matches it.
        stdout_path = self.put("stdout.json", stdout) if stdout is not None else os.path.join(self.root, "absent.json")
        stderr_path = self.put("stderr.txt", stderr) if stderr is not None else None
        out = os.path.join(self.root, "turn-result.json")
        result = probe.record_turn_result(out, exit_code, stdout_path, stderr_path, started)
        with open(out, encoding="utf-8") as fh:
            text = fh.read()
        self.assertEqual(json.loads(text), result)
        self.assertNotIn(SENTINEL, text)
        return result

    def test_clean_turn_keeps_status_and_flags_only(self):
        result = self.receipt(json.dumps({"status": "completed", "reply": SENTINEL, "threadId": SENTINEL, "error": None}), exit_code=0)
        self.assertEqual(result, {"exit": 0, "failure": "none", "status": "completed", "parsed": True, "error_present": False})

    def test_reported_error_keeps_category_and_exit_only(self):
        self.assertEqual(self.receipt(json.dumps({"status": "failed", "reply": "", "error": SENTINEL})), {"exit": 1, "failure": "reported_error"})

    def test_empty_stdout_is_empty_stdout(self):
        self.assertEqual(self.receipt(stdout="", exit_code=1), {"exit": 1, "failure": "empty_stdout"})

    def test_stderr_only_is_stderr_only(self):
        self.assertEqual(self.receipt(stdout="", stderr=SENTINEL + "\n", exit_code=1), {"exit": 1, "failure": "stderr_only"})

    def test_invalid_json_is_invalid_json(self):
        self.assertEqual(self.receipt(stdout="not json " + SENTINEL, stderr=SENTINEL, exit_code=1), {"exit": 1, "failure": "invalid_json"})

    def test_missing_stdout_is_not_the_same_as_invalid_output(self):
        missing = self.receipt(stdout=None, exit_code=1)
        invalid = self.receipt(stdout="not json", exit_code=1)
        self.assertEqual((missing["failure"], invalid["failure"]), ("no_output_file", "invalid_json"))

    def test_turn_never_started_is_not_started(self):
        self.assertEqual(self.receipt(json.dumps({"status": "completed"}), exit_code=1, started=False), {"exit": 1, "failure": "not_started"})

    def test_status_other_than_completed_is_not_completed(self):
        self.assertEqual(self.receipt(json.dumps({"status": SENTINEL}), exit_code=0), {"exit": 0, "failure": "not_completed"})

    def test_completed_with_nonzero_exit_is_unknown(self):
        self.assertEqual(self.receipt(json.dumps({"status": "completed"}), exit_code=1), {"exit": 1, "failure": "unknown"})

    def test_exit_code_from_the_shell_is_saved_as_a_number(self):
        self.assertEqual(self.receipt(stdout="", exit_code="2"), {"exit": 2, "failure": "empty_stdout"})


if __name__ == "__main__":
    unittest.main()

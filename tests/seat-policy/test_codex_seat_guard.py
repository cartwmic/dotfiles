"""AGENT-41 run 4: the seat guard's Codex branch, the Codex wrapper's one-line protocol, and the protect hook's guard-log line. Each program runs
from an installed layout in a scratch home (its seats and hooks folders copied there, HOME set to that home). Offline: no provider, no
probe, no live Codex. Covers the literal seat binding (both seat variables), the no-owner rule, the refusal of unclassified names, the
scoped MCP and T3 rights, the wrapper's fixed refusals (a malformed, duplicate or hung guard is never forwarded, and a hung guard is killed
inside the hook budget), and that a protect line is logged without its path and cannot be replayed.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SUPPORT = REPO / "tests/support"
if str(SUPPORT) not in sys.path:
    sys.path.insert(0, str(SUPPORT))
import inproc  # noqa: E402
SHARE = REPO / "dot_local/share/agent-harness"
GUARD_CMD = (REPO / ".chezmoitemplates/codex_seat_guard_command").read_text(encoding="utf-8")
GUARD_DENY = "the seat guard could not run, so the call is refused"
HOOK_BUDGET_SECONDS = 20  # the Codex hooks.json timeout for the guard (codex_seat_hooks, PreToolUse)


def payload(tool_name, tool_input=None):
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input or {}, "cwd": "/tmp"})


class Installed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        shared_root = Path(tmp.name).resolve()
        cls.shared_home = shared_root / "home"
        share = cls.shared_home / ".local/share/agent-harness"
        for part in ("seats", "hooks"):
            shutil.copytree(SHARE / part, share / part, ignore=shutil.ignore_patterns("__pycache__"))
        cls.shared_seats = share / "seats"
        cls.shared_hooks = share / "hooks"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.shared_home
        self.seats = self.shared_seats
        self.hooks = self.shared_hooks
        self.log = self.root / "guard.jsonl"
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SEAT_GUARD_LOG": str(self.log)}

    def _private_install(self):
        self.home = self.root / "home"
        share = self.home / ".local/share/agent-harness"
        for part in ("seats", "hooks"):
            shutil.copytree(SHARE / part, share / part, ignore=shutil.ignore_patterns("__pycache__"))
        self.seats = share / "seats"
        self.hooks = share / "hooks"
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SEAT_GUARD_LOG": str(self.log)}

    def env_with(self, env_seat, t3_seat="same"):
        """COORDINATOR_SEAT is env_seat (absent when None). T3_SEAT is the same value unless t3_seat is given (absent when None)."""
        env = dict(self.env)
        if env_seat is not None:
            env["COORDINATOR_SEAT"] = env_seat
        if t3_seat == "same":
            t3_seat = env_seat
        if t3_seat is not None:
            env["T3_SEAT"] = t3_seat
        return env

    def log_lines(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def protocol(self, out):
        """(decision, rule) for the guard's one-line answer: the allow marker alone, or the deny marker and one fixed rule token."""
        if out == "seat-guard:allow\n":
            return "allow", None
        self.assertIsNotNone(re.fullmatch(r"seat-guard:deny [a-z_]{1,40}\n", out), out)
        return "deny", out[len("seat-guard:deny "):].strip()


class GuardCalls(Installed):
    """Runs the installed guard for one Codex call. It has no tests of its own; the classes below inherit it."""
    def run_guard(self, seat_flag, env_seat, tool_name, t3_seat="same", real=False):
        args = ["--harness", "codex"]
        if seat_flag is not None:
            args += ["--seat", seat_flag]
        script = self.seats / "seat_guard.py"
        env = self.env_with(env_seat, t3_seat)
        if real:
            proc = subprocess.run(["python3", "-I", "-X", "pycache_prefix=/var/empty", str(script), *args],
                                  input=payload(tool_name), capture_output=True, text=True, timeout=120, env=env)
        else:
            proc = inproc.run_script(script, *args, input=payload(tool_name), env=env, isolated=False, bytecode=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return self.protocol(proc.stdout)


class SeatGuardForCodex(GuardCalls):
    def test_a_seat_the_home_is_not_built_for_is_denied(self):
        decision, reason = self.run_guard("lead", "builder", "Read")
        self.assertEqual(decision, "deny")
        self.assertIn("seat_mismatch", reason)

    def test_a_literal_seat_with_no_environment_seat_is_denied(self):
        decision, reason = self.run_guard("lead", None, "Read")
        self.assertEqual((decision, reason.split(":")[0]), ("deny", "seat_mismatch"))

    def test_a_literal_seat_with_no_t3_seat_is_denied(self):
        decision, reason = self.run_guard("lead", "lead", "Read", t3_seat=None)
        self.assertEqual((decision, reason.split(":")[0]), ("deny", "seat_mismatch"))

    def test_a_t3_seat_that_differs_is_denied(self):
        decision, reason = self.run_guard("lead", "lead", "Read", t3_seat="builder")
        self.assertEqual((decision, reason.split(":")[0]), ("deny", "seat_mismatch"))

    def test_there_is_never_an_owner_answer_for_codex(self):
        for seat_flag, env_seat in ((None, None), (None, "lead"), ("", "")):
            with self.subTest(seat_flag=seat_flag, env_seat=env_seat):
                decision, _ = self.run_guard(seat_flag, env_seat, "Read")
                self.assertEqual(decision, "deny")

    def test_a_payload_that_is_not_json_is_a_refusal_from_the_crash_path(self):
        proc = subprocess.run(["python3", "-I", "-X", "pycache_prefix=/var/empty", str(self.seats / "seat_guard.py"), "--harness", "codex",
                               "--seat", "lead"], input="not json", capture_output=True, text=True, timeout=120,
                              env=self.env_with("lead"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        decision, reason = self.protocol(proc.stdout)
        self.assertEqual((decision, reason.split(":")[0]), ("deny", "crash"))

    def test_a_read_is_allowed_for_the_literal_seat(self):
        self.assertEqual(self.run_guard("lead", "lead", "Read", real=True), ("allow", None))

    def test_an_unclassified_tool_is_refused_and_logged(self):
        decision, reason = self.run_guard("lead", "lead", "mystery_tool_zz")
        self.assertEqual(decision, "deny")
        self.assertTrue(reason.startswith("codex_unknown_tool"), reason)
        last = self.log_lines()[-1]
        self.assertEqual((last["kind"], last["seat"], last["harness"], last["rule"], last["outcome"]),
                         ("tool", "lead", "codex", "codex_unknown_tool", "deny"))

    def test_an_empty_mapper_result_with_a_deny_decision_is_still_a_refusal(self):
        # The mapper's own output never sets the answer. A mapper that returns no name gives a deny, never an empty (allow) answer.
        self._private_install()
        (self.seats / "mappers" / "codex.py").write_text("def read(payload):\n    return '', ''\n", encoding="utf-8")
        decision, _ = self.run_guard("lead", "lead", "Read")
        self.assertEqual(decision, "deny")

    def test_scoped_mcp_calls_in_the_standard_scope_are_allowed(self):
        for name in ("mcp__hindsight__recall", "mcp__shartifacts__create_artifact", "mcp__plane__page"):
            with self.subTest(name=name):
                self.assertEqual(self.run_guard("builder", "builder", name), ("allow", None))

    def test_an_mcp_server_outside_the_scope_is_refused(self):
        decision, reason = self.run_guard("lead", "lead", "mcp__mystery__run")
        self.assertEqual(decision, "deny")
        self.assertTrue(reason.startswith("codex_unknown_tool"), reason)

    def test_t3_waits_stay_allowed_for_both_roles(self):
        for seat in ("lead", "builder"):
            with self.subTest(seat=seat):
                self.assertEqual(self.run_guard(seat, seat, "mcp__t3-code__t3_thread_wait"), ("allow", None))

    def test_the_child_listing_is_denied_for_both_roles_through_its_class(self):
        for seat in ("lead", "builder"):
            with self.subTest(seat=seat):
                decision, reason = self.run_guard(seat, seat, "collaboration::list_agents")
                self.assertEqual(decision, "deny")
                self.assertTrue(reason.startswith("deny_class"), reason)

    def test_an_unmapped_child_operation_is_refused(self):
        decision, reason = self.run_guard("lead", "lead", "collaboration::fork_agent")
        self.assertEqual(decision, "deny")
        self.assertTrue(reason.startswith("codex_unknown_tool"), reason)

    def test_a_logged_refusal_replays_to_the_same_decision(self):
        self.run_guard("lead", "lead", "mystery_tool_zz", real=True)
        rid = self.log_lines()[-1]["id"]
        replay = subprocess.run(["python3", "-I", str(self.seats / "seat_guard.py"), "--replay", rid], capture_output=True, text=True,
                                timeout=120, env=self.env)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertIn("replayed: deny (codex_unknown_tool)", replay.stdout)


class SeatGuardWrapper(Installed):
    def setUp(self):
        super().setUp()
        self._private_install()

    def run_wrapper(self, seat, env_seat, tool_name, t3_seat="same", timeout=120):
        command = GUARD_CMD.replace("{{ .seat }}", seat)
        proc = subprocess.run(["/bin/sh", "-c", command], input=payload(tool_name), capture_output=True, text=True, timeout=timeout,
                              env=self.env_with(env_seat, t3_seat))
        return proc.returncode, proc.stdout, proc.stderr

    def native_reason(self, out):
        body = json.loads(out)["hookSpecificOutput"]
        self.assertEqual((body["hookEventName"], body["permissionDecision"]), ("PreToolUse", "deny"))
        return body["permissionDecisionReason"]

    def stub(self, body):
        (self.seats / "seat_guard.py").write_text(body, encoding="utf-8")

    def test_an_allow_passes_through_as_silence(self):
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, out), (0, ""), err)

    def test_an_allow_marker_alone_is_an_allow(self):
        self.stub("print('seat-guard:allow')\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, out), (0, ""), err)

    def test_a_refusal_is_written_as_the_native_deny_with_its_rule_token(self):
        code, out, err = self.run_wrapper("lead", "lead", "mystery_tool_zz")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.native_reason(out), "the seat guard refused this call: codex_unknown_tool")

    def test_a_literal_seat_mismatch_is_refused_natively(self):
        code, out, err = self.run_wrapper("lead", "builder", "Read")
        self.assertEqual(code, 0, err)
        self.assertIn("seat_mismatch", self.native_reason(out))

    def test_the_wrapper_denies_natively_when_the_guard_is_missing(self):
        os.remove(self.seats / "seat_guard.py")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_an_empty_answer_is_a_refusal_not_an_allow(self):
        self.stub("import sys\nraise SystemExit(0)\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_arbitrary_text_is_a_refusal(self):
        self.stub("print('hello')\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_the_allow_marker_with_a_second_line_is_a_refusal(self):
        self.stub("print('seat-guard:allow')\nprint('seat-guard:allow')\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_the_allow_marker_with_a_non_zero_exit_is_a_refusal(self):
        self.stub("print('seat-guard:allow')\nraise SystemExit(3)\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_two_deny_lines_are_a_refusal(self):
        self.stub("print('seat-guard:deny codex_unknown_tool')\nprint('seat-guard:deny codex_unknown_tool')\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_a_deny_line_of_the_wrong_shape_is_a_refusal(self):
        self.stub("print('seat-guard:deny {\"x\": 1}')\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_a_deny_line_carrying_duplicate_deny_json_is_refused_and_not_forwarded(self):
        bad = '{"hookSpecificOutput": {"permissionDecision": "allow", "permissionDecision": "deny"}}'
        self.stub("print(%r)\n" % ("seat-guard:deny " + bad))
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)
        self.assertNotIn("allow", out)

    def test_a_deny_token_with_a_quote_is_refused_and_not_forwarded(self):
        self.stub("print('seat-guard:deny x\"y')\n")
        code, out, err = self.run_wrapper("lead", "lead", "Read")
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)

    def test_a_hung_guard_is_killed_inside_the_hook_budget(self):
        # The guard ignores SIGTERM, so only the kill after the grace period can stop it. Its pid is recorded to prove it is gone. The
        # wrapper gets a real subprocess timeout of the hook budget: a wrapper that runs longer raises TimeoutExpired and fails the test.
        # The guard's own alarm limits its lifetime if the wrapper fails to kill it.
        pid_file = self.root / "guard.pid"
        self.stub("import os, signal\n"
                  "with open(%r, 'w') as f:\n"
                  "    f.write(str(os.getpid()))\n"
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  "signal.alarm(60)\n"
                  "signal.pause()\n" % str(pid_file))
        code, out, err = self.run_wrapper("lead", "lead", "Read", timeout=HOOK_BUDGET_SECONDS)
        self.assertEqual((code, self.native_reason(out)), (0, GUARD_DENY), err)
        pid = int(pid_file.read_text(encoding="utf-8"))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class CodexConformanceCells(GuardCalls):
    """AGENT-41 run 4 conformance cells: the same decision for both literal seats, through the installed guard. Each row is a tool name as the
    Codex payload sends it, the expected decision, and the rule token that leads the reason for a refusal. The four open checks (tool classes,
    server scope, skills, effort) are not proven by these cells; they are proven only by a running session (codex-capabilities.json)."""
    CELLS = (
        ("Read", "allow", None), ("Grep", "allow", None), ("Glob", "allow", None), ("WebFetch", "allow", None),
        ("mcp__hindsight__recall", "allow", None), ("mcp__shartifacts__create_artifact", "allow", None), ("mcp__plane__page", "allow", None),
        ("mcp__t3-code__t3_thread_wait", "allow", None), ("mcp__t3_code_direct__t3_thread_wait", "allow", None),
        ("mystery_tool_zz", "deny", "codex_unknown_tool"), ("mcp__browse__navigate", "deny", "codex_unknown_tool"),
        ("mcp__mystery__run", "deny", "codex_unknown_tool"), ("collaboration::spawn_agent", "allow", None), ("collaboration::wait_agent", "allow", None),
        ("collaboration::send_input", "allow", None), ("collaboration::resume_agent", "allow", None), ("collaboration::close_agent", "allow", None),
        ("collaboration::fork_agent", "deny", "codex_unknown_tool"),
        ("collaboration::list_agents", "deny", "deny_class"), ("ReportFindings", "deny", "deny_class"),
        ("ScheduleWakeup", "deny", "deny_class"), ("Workflow", "deny", "deny_class"), ("Artifact", "deny", "deny_class"),
    )

    def test_every_cell_gives_the_same_decision_for_both_literal_seats(self):
        for seat in ("lead", "builder"):
            for name, expected, rule in self.CELLS:
                with self.subTest(seat=seat, tool=name):
                    decision, reason = self.run_guard(seat, seat, name)
                    self.assertEqual(decision, expected, reason)
                    if rule is not None:
                        self.assertTrue(reason.startswith(rule), reason)

    def test_a_logged_decision_is_well_inside_the_hook_budget(self):
        self.run_guard("lead", "lead", "Read", real=True)
        self.assertLess(self.log_lines()[-1]["duration_ms"], HOOK_BUDGET_SECONDS * 1000)


class ProtectLogsAPlainLine(Installed):
    def run_protect(self, tool_name, tool_input, seat="lead"):
        body = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input, "cwd": "/tmp"})
        args = ["python3", "-I", "-X", "pycache_prefix=/var/empty", str(self.hooks / "codex_seat_protect.py")]
        proc = subprocess.run(args, input=body, capture_output=True, text=True, timeout=120, env=self.env_with(seat))
        return proc.returncode, proc.stdout, proc.stderr

    def test_a_protected_write_is_logged_without_its_path_and_cannot_be_replayed(self):
        target = str(self.home / ".config/agent-harness/seat-models.json")
        code, out, err = self.run_protect("Write", {"file_path": target})
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        record = lines[0]
        self.assertEqual((record["kind"], record["seat"], record["outcome"], record["replayable"]), ("protect", "lead", "deny", False))
        text = self.log.read_text(encoding="utf-8")
        self.assertNotIn("seat-models", text)
        self.assertNotIn(str(self.home), text)
        replay = subprocess.run(["python3", "-I", str(self.seats / "seat_guard.py"), "--replay", record["id"]], capture_output=True, text=True,
                                timeout=120, env=self.env)
        self.assertEqual(replay.returncode, 4, replay.stderr)
        self.assertIn("not replayable", replay.stderr)

    def test_an_allowed_command_is_logged_as_an_allow(self):
        code, out, err = self.run_protect("Bash", {"command": "echo hi"})
        self.assertEqual((code, out), (0, ""), err)
        self.assertEqual(self.log_lines()[-1]["outcome"], "allow")


if __name__ == "__main__":
    unittest.main()

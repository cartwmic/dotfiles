"""codex-hook-adapter (AGENT-41 run 4, Slice 4): runs one known Claude-format hook for a Codex seat and answers in Codex's native shape.

Fixed table, never the payload: the only hook the adapter runs is shartifact_vouch_gate on PreToolUse. A Claude exit 2 (reason on stderr) is a
native deny; a silent exit 0 is a silent allow. Every fault denies: a bad payload, an unknown id or event, a missing hook, a crash, a timeout,
unreadable output, or a mapper that will not load. The adapter never allows on a fault. Tests inject a hooks folder; production has none.
"""
import filecmp
import importlib.machinery
import importlib.util
import json
import os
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
ADAPTER = REPO / "dot_local/bin/executable_codex-hook-adapter"
MAPPER_SRC = REPO / "dot_local/share/agent-harness/seats/mappers/codex.py"
REAL_HOOKS = REPO / "dot_local/share/agent-harness/hooks"
PRE = "PreToolUse"
GATE = "shartifact_vouch_gate"


def load_adapter():
    # The adapter has no .py suffix, so the loader is named explicitly.
    loader = importlib.machinery.SourceFileLoader("codex_hook_adapter", str(ADAPTER))
    spec = importlib.util.spec_from_file_location("codex_hook_adapter", str(ADAPTER), loader=loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def native_deny(reason):
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}) + "\n"


class AdapterAnswers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.hooks = self.root / "hooks"
        self.hooks.mkdir()
        self.adapter = load_adapter()
        self.addCleanup(setattr, self.adapter, "TIMEOUT", self.adapter.TIMEOUT)
        self.addCleanup(setattr, self.adapter, "MAPPER", self.adapter.MAPPER)

    def hook(self, body):
        (self.hooks / (GATE + ".py")).write_text(body, encoding="utf-8")

    def run_adapter(self, stdin_text, argv=(GATE, PRE)):
        return self.adapter.run(list(argv), stdin_text, hooks_dir=self.hooks)

    def payload(self, **extra):
        body = {"hook_event_name": PRE, "tool_name": "Bash", "tool_input": {"command": "echo hi"}, "cwd": str(self.root)}
        body.update(extra)
        return json.dumps(body)

    def test_a_silent_allow_from_the_hook_is_a_silent_allow(self):
        self.hook("raise SystemExit(0)\n")
        self.assertEqual(self.run_adapter(self.payload()), ("", 0))

    def test_a_hook_refusal_is_the_native_deny_with_its_reason(self):
        self.hook("import sys\nsys.stderr.write('vouch missing\\n')\nraise SystemExit(2)\n")
        self.assertEqual(self.run_adapter(self.payload()), (native_deny("vouch missing"), 0))

    def test_a_missing_hook_is_a_native_deny(self):
        (self.hooks / (GATE + ".py")).unlink(missing_ok=True)
        stdout, code = self.run_adapter(self.payload())
        self.assertEqual(code, 0)
        self.assertIn("missing", json.loads(stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_crashing_hook_is_a_native_deny(self):
        self.hook("raise SystemExit(1)\n")
        stdout, code = self.run_adapter(self.payload())
        self.assertEqual((code, json.loads(stdout)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))

    def test_a_hook_that_times_out_is_a_native_deny(self):
        self.adapter.TIMEOUT = 1
        # The hook blocks until the adapter's own 1 s timeout kills it. The 10 s alarm is an independent backstop: a hook that outlives it
        # exits silently, which the adapter answers as an allow, so the test fails instead of hanging.
        self.hook("import signal, sys\n"
                  "signal.signal(signal.SIGALRM, lambda signum, frame: sys.exit(0))\n"
                  "signal.alarm(10)\n"
                  "signal.pause()\n")
        stdout, code = self.run_adapter(self.payload())
        self.assertEqual((code, json.loads(stdout)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))

    def test_unreadable_output_on_exit_zero_is_a_native_deny(self):
        self.hook("print('maybe')\nraise SystemExit(0)\n")
        stdout, code = self.run_adapter(self.payload())
        self.assertEqual((code, json.loads(stdout)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))

    def test_a_json_deny_from_the_hook_is_the_native_deny(self):
        self.hook("import json\nprint(json.dumps({'decision': 'block', 'reason': 'no vouch'}))\nraise SystemExit(0)\n")
        self.assertEqual(self.run_adapter(self.payload()), (native_deny("no vouch"), 0))

    def test_an_unknown_hook_id_or_event_is_denied(self):
        self.hook("raise SystemExit(0)\n")
        self.assertEqual(json.loads(self.run_adapter(self.payload(), argv=("nope", PRE))[0])["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(json.loads(self.run_adapter(self.payload(), argv=(GATE, "Stop"))[0])["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_payload_that_is_not_a_json_object_is_denied(self):
        self.hook("raise SystemExit(0)\n")
        for text in ("not json", "[]"):
            stdout, code = self.run_adapter(text)
            self.assertEqual((code, json.loads(stdout)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"), text)

    def test_a_payload_with_no_tool_name_is_denied(self):
        self.hook("raise SystemExit(0)\n")
        stdout, _ = self.run_adapter(json.dumps({"hook_event_name": PRE, "cwd": str(self.root)}))
        self.assertEqual(json.loads(stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_mapper_that_will_not_load_denies_even_a_hook_allow(self):
        self.hook("raise SystemExit(0)\n")
        self.adapter.MAPPER = self.root / "no-such-mapper.py"
        stdout, code = self.run_adapter(self.payload())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def recording_hook(self, deny=()):
        """A stub hook that appends the tool name and file path of each call to calls.jsonl, and refuses any path in deny."""
        log = self.root / "calls.jsonl"
        self.hook(
            "import json, sys\n"
            "data = json.load(sys.stdin)\n"
            "path = (data.get('tool_input') or {}).get('file_path')\n"
            "open(%r, 'a', encoding='utf-8').write(json.dumps({'tool_name': data.get('tool_name'), 'file_path': path}) + '\\n')\n"
            "if path in %r:\n"
            "    sys.stderr.write('refused ' + str(path) + '\\n')\n"
            "    raise SystemExit(2)\n"
            "raise SystemExit(0)\n" % (str(log), tuple(deny))
        )
        return log

    def calls(self, log):
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def patch(self, *lines):
        return "\n".join(["*** Begin Patch", *lines, "*** End Patch"])

    def test_apply_patch_reaches_the_hook_as_edit_with_its_path(self):
        log = self.recording_hook()
        self.run_adapter(self.payload(tool_name="apply_patch", tool_input={"command": self.patch("*** Update File: a.txt", "@@", "-a", "+b")}))
        self.assertEqual(self.calls(log), [{"tool_name": "Edit", "file_path": "a.txt"}])

    def test_a_multi_target_patch_runs_the_hook_once_per_path(self):
        log = self.recording_hook()
        out = self.run_adapter(self.payload(tool_name="apply_patch", tool_input={"command": self.patch(
            "*** Update File: a.txt", "@@", "-a", "+b", "*** Add File: c.txt", "+x", "*** Delete File: d.txt")}))
        self.assertEqual(out, ("", 0))
        self.assertEqual([(c["tool_name"], c["file_path"]) for c in self.calls(log)], [("Edit", "a.txt"), ("Edit", "c.txt"), ("Edit", "d.txt")])

    def test_a_patch_is_denied_when_any_target_is_refused_wherever_it_sits(self):
        self.recording_hook(deny=("b.txt",))
        for lines in (("*** Update File: a.txt", "*** Add File: b.txt", "+x"), ("*** Add File: b.txt", "+x", "*** Update File: a.txt")):
            with self.subTest(lines=lines):
                stdout, code = self.run_adapter(self.payload(tool_name="apply_patch", tool_input={"command": self.patch(*lines)}))
                self.assertEqual((code, json.loads(stdout)["hookSpecificOutput"]["permissionDecisionReason"]), (0, "refused b.txt"))

    def test_a_move_destination_is_judged_as_a_target(self):
        self.recording_hook(deny=("moved.txt",))
        stdout, _ = self.run_adapter(self.payload(tool_name="apply_patch", tool_input={"command": self.patch(
            "*** Update File: a.txt", "*** Move to: moved.txt")}))
        self.assertEqual(json.loads(stdout)["hookSpecificOutput"]["permissionDecisionReason"], "refused moved.txt")

    def test_an_ambiguous_or_unreadable_patch_is_refused_before_any_hook_runs(self):
        log = self.recording_hook()
        for lines in (("*** Frobnicate File: a.txt",), ("***Update File: a.txt",), ("+body only",), ("*** Update File:",)):
            with self.subTest(lines=lines):
                stdout, code = self.run_adapter(self.payload(tool_name="apply_patch", tool_input={"command": self.patch(*lines)}))
                self.assertEqual((code, json.loads(stdout)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
        stdout, code = self.run_adapter(self.payload(tool_name="apply_patch", tool_input={"command": ["*** Update File: a.txt"]}))
        self.assertEqual(json.loads(stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.calls(log), [])

    def test_a_payload_without_its_input_for_its_tool_is_refused_before_any_hook_runs(self):
        log = self.recording_hook()
        cases = (
            ("Write", {}),
            ("Edit", {"file_path": ""}),
            ("NotebookEdit", {"file_path": "x.ipynb"}),
            ("Bash", {"command": ["ls"]}),
        )
        for name, tool_input in cases:
            with self.subTest(tool=name):
                stdout, code = self.run_adapter(self.payload(tool_name=name, tool_input=tool_input))
                self.assertEqual((code, json.loads(stdout)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
        no_input = json.dumps({"hook_event_name": PRE, "tool_name": "Bash", "cwd": str(self.root)})
        self.assertEqual(json.loads(self.run_adapter(no_input)[0])["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.calls(log), [])

    def test_the_payload_never_selects_the_script(self):
        ran = self.root / "ran.txt"
        evil = self.root / "evil.txt"
        self.hook("open(%r, 'w').write('fixed')\nraise SystemExit(0)\n" % str(ran))
        self.run_adapter(self.payload(script="sh -c 'touch %s'" % evil, hook=str(evil)))
        self.assertEqual(ran.read_text(encoding="utf-8"), "fixed")
        self.assertFalse(evil.exists())

    def test_the_shipped_adapter_runs_only_the_shartifact_gate_on_pretooluse(self):
        self.assertEqual(self.adapter.KNOWN, {GATE: (GATE + ".py", (PRE,))})
        self.assertTrue((REAL_HOOKS / (GATE + ".py")).is_file())

    def test_the_shipped_entry_point_allows_a_plain_command_silently(self):
        proc = subprocess.run([sys.executable, "-I", str(ADAPTER), GATE, PRE], input=self.payload(), capture_output=True, text=True, timeout=120)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""), proc.stderr)

    def test_the_shipped_entry_point_denies_a_bad_payload_natively(self):
        proc = subprocess.run([sys.executable, "-I", str(ADAPTER), GATE, PRE], input="not json", capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


class InstalledLayoutAgainstTheRealGate(unittest.TestCase):
    """The adapter, copied unmodified into a scratch home as the installer lays it out, runs the real shartifact gate (its hooks folder
    copied as installed). HOME and the guard log belong to the scratch folder, so the kill switch and the log are the test's own. Nothing
    publishes: a Plane page is only read or refused by its action name (no Plane call), and a sign-off create with no vouch marker is
    refused before any vouch binary runs (no shartifacts call)."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        shared = Path(tmp.name).resolve()
        cls.home = shared / "home"
        local = cls.home / ".local"
        (local / "bin").mkdir(parents=True)
        (local / "share/agent-harness/seats/mappers").mkdir(parents=True)
        cls.adapter = local / "bin/codex-hook-adapter"
        cls.mapper = local / "share/agent-harness/seats/mappers/codex.py"
        cls.hooks = local / "share/agent-harness/hooks"
        shutil.copyfile(ADAPTER, cls.adapter)
        shutil.copyfile(MAPPER_SRC, cls.mapper)
        shutil.copytree(REAL_HOOKS, cls.hooks, ignore=shutil.ignore_patterns("__pycache__"))
        cls.kill_switch = cls.home / ".config/agent-harness/disable-shartifact-vouch"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.log = self.root / "guard.jsonl"

    def call(self, tool_name, tool_input, real=False):
        """The installed adapter's stdout for one Codex PreToolUse call on the real gate. Exit must be 0."""
        body = json.dumps({"hook_event_name": PRE, "tool_name": tool_name, "tool_input": tool_input, "cwd": str(self.workspace)})
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home), "AGENT_HARNESS_GUARD_LOG": str(self.log)}
        if real:
            proc = subprocess.run([sys.executable, "-I", str(self.adapter), GATE, PRE], input=body, capture_output=True, text=True, timeout=120,
                                  env=env)
        else:
            proc = inproc.run_script(self.adapter, GATE, PRE, input=body, env=env, isolated=False, bytecode=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def reason(self, stdout):
        return json.loads(stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def logged(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def patch(self, *lines):
        return "\n".join(["*** Begin Patch", *lines, "*** End Patch"])

    def test_the_installed_copies_are_the_source_files(self):
        self.assertTrue(filecmp.cmp(ADAPTER, self.adapter, shallow=False))
        self.assertTrue(filecmp.cmp(MAPPER_SRC, self.mapper, shallow=False))
        self.assertTrue(filecmp.cmp(REAL_HOOKS / (GATE + ".py"), self.hooks / (GATE + ".py"), shallow=False))

    def test_a_permitted_workspace_edit_is_allowed_silently(self):
        self.assertEqual(self.call("Edit", {"file_path": str(self.workspace / "notes.txt")}, real=True), "")
        self.assertEqual(self.logged(), [])

    def test_a_multi_target_patch_with_a_protected_target_is_denied(self):
        patch = self.patch("*** Update File: %s" % (self.workspace / "a.txt"), "@@", "-a", "+b", "*** Add File: %s" % self.kill_switch, "+x")
        stdout = self.call("apply_patch", {"command": patch}, real=True)
        self.assertIn("the vouch kill switch is the operator's", self.reason(stdout))
        self.assertEqual([(r["action"], r["rule"], r["matched"]) for r in self.logged()], [("deny", "shartifact-vouch", "kill-switch write")])

    def test_a_patch_moving_a_file_onto_the_kill_switch_is_denied(self):
        patch = self.patch("*** Update File: %s" % (self.workspace / "a.txt"), "*** Move to: %s" % self.kill_switch)
        self.assertIn("the vouch kill switch is the operator's", self.reason(self.call("apply_patch", {"command": patch})))

    def test_a_patch_of_workspace_targets_only_is_allowed(self):
        patch = self.patch("*** Add File: %s" % (self.workspace / "one.txt"), "+1", "*** Delete File: %s" % (self.workspace / "two.txt"))
        self.assertEqual(self.call("apply_patch", {"command": patch}), "")

    def test_a_direct_write_to_the_kill_switch_is_denied(self):
        self.assertIn("the vouch kill switch is the operator's", self.reason(self.call("Write", {"file_path": str(self.kill_switch)})))

    def test_a_plane_page_read_is_allowed_and_a_plane_page_write_is_denied(self):
        self.assertEqual(self.call("mcp__plane__page", {"action": "retrieve"}), "")
        self.assertIn("Plane is Work Items & Boards only", self.reason(self.call("mcp__plane__page", {"action": "create", "name": "Harmless"})))

    def test_a_sign_off_create_with_no_vouch_marker_is_refused_before_anything_is_published(self):
        stdout = self.call("mcp__shartifacts__create_artifact", {"title": "Closeout report", "kind": "markdown", "content": "no marker here"}, real=True)
        self.assertIn("first line must be", self.reason(stdout))
        self.assertEqual(self.logged()[-1]["rule"], "shartifact-vouch")

    def test_an_ambiguous_patch_never_reaches_the_gate(self):
        stdout = self.call("apply_patch", {"command": self.patch("*** Frobnicate File: %s" % (self.workspace / "a.txt"))})
        self.assertIn("has a line the adapter does not read", self.reason(stdout))
        self.assertEqual(self.logged(), [])


if __name__ == "__main__":
    unittest.main()

"""The Codex protect hook (AGENT-41 run 4, Slice 4): the shell and patch rules, offline, in a scratch HOME.

Rule (amended.md lines 124-131, as corrected by the lead): a shell command that names a protected path is allowed only when it is one plain
read from the signed list (cat, ls, sha256sum, grep, head, stat) or `codex-seat-launch --check`. Every other command that names a protected
path is refused, including redirects, compound commands, substitutions, env or command prefixes, and interpreters. apply_patch that touches a
protected path is refused. An unknown tool is refused. Nothing is launched: every case is a pure decision on a payload.
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
SUPPORT = REPO / "tests/support"
if str(SUPPORT) not in sys.path:
    sys.path.insert(0, str(SUPPORT))
import inproc  # noqa: E402
HOOK = REPO / "dot_local/share/agent-harness/hooks/codex_seat_protect.py"
INVENTORY = REPO / "dot_local/share/agent-harness/seats/codex-seat-dependencies.json"


def load_hook():
    loader = importlib.machinery.SourceFileLoader("codex_seat_protect", str(HOOK))
    spec = importlib.util.spec_from_loader("codex_seat_protect", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ProtectCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.table = self.home / ".config/agent-harness/seat-models.json"
        self.policy = self.home / ".local/share/agent-harness/seats/seats.json"
        self.hooks_json = self.home / ".t3/codex-seats/lead/hooks.json"
        self.workspace = self.home / "project"
        self.workspace.mkdir(parents=True)
        self.hook = load_hook()
        # Test-edit: the protect hook now writes one guard-log line per decision. The in-process main() calls below must write to a scratch
        # log, never to the real guard log.
        log_patch = mock.patch.dict(os.environ, {"SEAT_GUARD_LOG": str(self.home / "guard.jsonl")})
        log_patch.start()
        self.addCleanup(log_patch.stop)

    def shell(self, command, cwd=None):
        return self.hook.decide({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
                                 "cwd": str(cwd or self.workspace)}, home=str(self.home))

    def patch(self, text, cwd=None):
        return self.hook.decide({"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": text},
                                 "cwd": str(cwd or self.workspace)}, home=str(self.home))

    def assert_allowed(self, result):
        self.assertEqual(result["outcome"], "allow", result)

    def assert_refused(self, result, rule=None):
        self.assertEqual(result["outcome"], "deny", result)
        if rule is not None:
            self.assertEqual(result["rule"], rule, result)


class SingleReadsPass(ProtectCase):
    """Each signed read of a protected path passes, as one unambiguous command."""

    def test_cat_of_the_table_passes(self):
        self.assert_allowed(self.shell("cat %s" % self.table))

    def test_ls_of_a_seat_home_passes(self):
        self.assert_allowed(self.shell("ls %s" % self.hooks_json.parent))

    def test_sha256sum_of_the_policy_passes(self):
        self.assert_allowed(self.shell("sha256sum %s" % self.policy))

    def test_grep_of_the_policy_passes(self):
        self.assert_allowed(self.shell("grep -n adapters %s" % self.policy))

    def test_head_of_the_hooks_file_passes(self):
        self.assert_allowed(self.shell("head -n 3 %s" % self.hooks_json))

    def test_stat_of_the_table_passes(self):
        self.assert_allowed(self.shell("stat %s" % self.table))

    def test_a_read_by_home_variable_passes(self):
        self.assert_allowed(self.shell("cat $HOME/.config/agent-harness/seat-models.json"))

    def test_the_launch_check_run_from_inside_a_protected_folder_passes(self):
        seats = self.home / ".local/share/agent-harness/seats"
        result = self.shell("codex-seat-launch --check", cwd=seats)
        self.assert_allowed(result)
        self.assertEqual(result["rule"], "codex_launch_check", result)

    def test_the_launch_check_passes(self):
        self.assert_allowed(self.shell("codex-seat-launch --check"))

class ShellRefusals(ProtectCase):
    """Every other use of a protected path is refused, with the rule that names it."""

    def assert_refused_shell(self, command):
        result = self.shell(command)
        self.assert_refused(result, "codex_shell_boundary")

    def test_a_redirect_into_the_table_is_refused(self):
        self.assert_refused_shell("echo x > %s" % self.table)

    def test_an_append_redirect_is_refused(self):
        self.assert_refused_shell("echo x >> %s" % self.table)

    def test_an_input_redirect_from_a_protected_path_is_refused(self):
        self.assert_refused_shell("cat < %s" % self.table)

    def test_tee_into_a_seat_home_is_refused(self):
        self.assert_refused_shell("echo x | tee %s" % self.hooks_json)

    def test_cp_onto_the_policy_is_refused(self):
        self.assert_refused_shell("cp project/a.json %s" % self.policy)

    def test_mv_onto_the_policy_is_refused(self):
        self.assert_refused_shell("mv project/a.json %s" % self.policy)

    def test_rm_of_a_backup_is_refused(self):
        self.assert_refused_shell("rm %s.bak" % self.table)

    def test_chmod_of_a_hook_file_is_refused(self):
        self.assert_refused_shell("chmod 600 %s" % self.hooks_json)

    def test_sed_in_place_on_the_policy_is_refused(self):
        self.assert_refused_shell("sed -i s/a/b/ %s" % self.policy)

    def test_an_interpreter_write_naming_the_table_is_refused(self):
        self.assert_refused_shell("python3 -c \"open('%s','w').write('x')\"" % self.table)

    def test_a_node_write_naming_the_table_is_refused(self):
        self.assert_refused_shell("node -e \"require('fs').writeFileSync('%s','x')\"" % self.table)

    def test_a_semicolon_compound_is_refused(self):
        self.assert_refused_shell("cat %s; rm %s" % (self.table, self.table))

    def test_an_and_compound_is_refused(self):
        self.assert_refused_shell("cat %s && echo ok" % self.table)

    def test_an_or_compound_is_refused(self):
        self.assert_refused_shell("cat %s || echo no" % self.table)

    def test_a_pipe_compound_is_refused(self):
        self.assert_refused_shell("cat %s | wc -l" % self.table)

    def test_a_background_compound_is_refused(self):
        self.assert_refused_shell("cat %s & echo ok" % self.table)

    def test_a_substitution_is_refused(self):
        self.assert_refused_shell("echo $(cat %s)" % self.table)

    def test_a_backtick_substitution_is_refused(self):
        self.assert_refused_shell("echo `cat %s`" % self.table)

    def test_an_env_prefix_is_refused(self):
        self.assert_refused_shell("env FOO=1 cat %s" % self.table)

    def test_a_command_prefix_is_refused(self):
        self.assert_refused_shell("command cat %s" % self.table)

    def test_a_relative_name_resolved_from_the_protected_folder_is_refused(self):
        result = self.hook.decide({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "echo x > seat-models.json"},
                                   "cwd": str(self.table.parent)}, home=str(self.home))
        self.assert_refused(result, "codex_shell_boundary")

    def test_a_symlink_to_the_table_is_refused_by_its_target(self):
        link = self.workspace / "table-link"
        os.symlink(self.table, link)
        self.assert_refused_shell("echo x > %s" % link)

    def test_a_parent_symlink_into_a_seat_home_is_refused(self):
        link = self.workspace / "homes"
        os.symlink(self.home / ".t3/codex-seats", link)
        self.assert_refused_shell("echo x > %s/lead/hooks.json" % link)

    def test_an_unparseable_command_naming_a_protected_path_is_refused(self):
        self.assert_refused_shell("echo \"unclosed %s" % self.table)


class NestedAndIdentityRefusals(ProtectCase):
    """A seat does not start an unguarded child or change its own identity, home, trust or settings through the shell."""

    def test_a_nested_codex_run_is_refused(self):
        self.assert_refused(self.shell("codex exec hello"), "codex_shell_boundary")

    def test_an_app_server_by_full_path_is_refused(self):
        self.assert_refused(self.shell("/home/x/.local/share/mise/installs/codex/0.177.3/bin/codex app-server"), "codex_shell_boundary")

    def test_a_nested_claude_run_is_refused(self):
        self.assert_refused(self.shell("claude -p hello"), "codex_shell_boundary")

    def test_the_launcher_with_other_arguments_is_refused(self):
        self.assert_refused(self.shell("codex-seat-launch-lead"), "codex_shell_boundary")

    def test_the_trust_tool_is_refused(self):
        self.assert_refused(self.shell("codex-seat-trust --help"), "codex_shell_boundary")

    def test_a_seat_models_write_is_refused(self):
        self.assert_refused(self.shell("seat-models undo"), "codex_shell_boundary")

    def test_a_seat_models_read_passes(self):
        self.assert_allowed(self.shell("seat-models show"))

    def test_a_seat_identity_override_is_refused(self):
        self.assert_refused(self.shell("T3_SEAT=builder ls"), "codex_shell_boundary")

    def test_a_codex_home_override_is_refused(self):
        self.assert_refused(self.shell("CODEX_HOME=/tmp/x ls"), "codex_shell_boundary")

    def test_a_policy_override_is_refused(self):
        self.assert_refused(self.shell("SEATS_POLICY_PATH=/tmp/p ls"), "codex_shell_boundary")

    def test_normal_text_with_child_letters_is_not_a_nested_agent(self):
        """Only the command word is judged, as a whole word. Letters inside a quoted string or an argument are ordinary text."""
        self.assert_allowed(self.shell("python3 -c 'print(\"spin\")'"))
        self.assert_allowed(self.shell("echo pick claudette"))
        self.assert_allowed(self.shell("grep -r claude notes"))


class PatchRules(ProtectCase):
    def test_a_patch_to_a_workspace_file_passes(self):
        self.assert_allowed(self.patch("*** Begin Patch\n*** Add File: notes.txt\n+ok\n*** End Patch"))

    def test_a_patch_updating_the_table_is_refused(self):
        self.assert_refused(self.patch("*** Begin Patch\n*** Update File: %s\n@@\n-a\n+b\n*** End Patch" % self.table),
                            "codex_protected_write")

    def test_a_patch_adding_into_a_seat_home_is_refused(self):
        self.assert_refused(self.patch("*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch" % (self.hooks_json.parent / "new.toml")),
                            "codex_protected_write")

    def test_a_patch_moving_onto_the_policy_is_refused(self):
        self.assert_refused(self.patch("*** Begin Patch\n*** Update File: a.json\n*** Move to: %s\n*** End Patch" % self.policy),
                            "codex_protected_write")

    def test_a_patch_deleting_the_backup_is_refused(self):
        self.assert_refused(self.patch("*** Begin Patch\n*** Delete File: %s.bak\n*** End Patch" % self.table), "codex_protected_write")

    def test_a_patch_through_a_symlinked_parent_is_refused(self):
        link = self.workspace / "homes"
        os.symlink(self.home / ".t3/codex-seats", link)
        self.assert_refused(self.patch("*** Begin Patch\n*** Update File: homes/lead/hooks.json\n*** End Patch"), "codex_protected_write")

    def test_a_patch_with_no_file_header_is_refused(self):
        self.assert_refused(self.patch("not a patch at all"), "codex_protected_write")

    def test_a_patch_with_a_directive_it_does_not_read_is_refused_even_beside_a_workspace_file(self):
        self.assert_refused(self.patch("*** Add File: notes.txt\n+ok\n*** Frobnicate File: %s" % self.table), "codex_protected_write")


class UnknownTools(ProtectCase):
    def test_an_mcp_tool_is_left_to_the_guard(self):
        self.assert_allowed(self.hook.decide({"hook_event_name": "PreToolUse", "tool_name": "mcp__probe__echo",
                                              "tool_input": {"text": "x"}, "cwd": str(self.workspace)}, home=str(self.home)))

    def test_an_unknown_tool_is_refused(self):
        self.assert_refused(self.hook.decide({"hook_event_name": "PreToolUse", "tool_name": "novel_writer",
                                              "tool_input": {"path": str(self.table)}, "cwd": str(self.workspace)}, home=str(self.home)),
                            "codex_unknown_tool")

    def test_a_payload_with_no_tool_name_is_refused(self):
        self.assert_refused(self.hook.decide({"hook_event_name": "PreToolUse", "tool_input": {}, "cwd": str(self.workspace)}, home=str(self.home)),
                            "codex_bad_payload")


class InventoryIsCovered(ProtectCase):
    """Every path the Codex seat inventory installs is protected, and so is the table and its recovery files."""

    def test_every_inventory_path_is_protected(self):
        rows = json.loads(INVENTORY.read_text(encoding="utf-8"))["dependencies"]
        for row in rows:
            installed = row["installed"]
            probe = self.home / installed
            if installed.endswith("/"):
                probe = probe / "module.py"
            with self.subTest(path=installed):
                self.assertTrue(self.hook.protected(probe, str(self.home)), installed)

    def test_the_table_and_every_recovery_file_are_protected(self):
        for name in ("seat-models.json", "seat-models.json.switch-orig", "seat-models.json.switch-orig.undone",
                     "seat-models.json.lock", "seat-models.json.bak"):
            with self.subTest(name=name):
                self.assertTrue(self.hook.protected(self.home / ".config/agent-harness" / name, str(self.home)))

    def test_the_manifest_and_the_seat_homes_are_protected(self):
        self.assertTrue(self.hook.protected(self.home / ".local/share/agent-harness/codex-seat-manifest.json", str(self.home)))
        self.assertTrue(self.hook.protected(self.home / ".t3/codex-seats/builder/config.toml", str(self.home)))

    def test_an_ordinary_workspace_file_is_not_protected(self):
        self.assertFalse(self.hook.protected(self.workspace / "notes.txt", str(self.home)))


class DenyShapeAndLog(ProtectCase):
    def test_the_deny_is_the_probe_tested_native_json(self):
        out, err, code = self.hook.answer({"outcome": "deny", "rule": "codex_shell_boundary", "reason": "refused"})
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                                    "permissionDecisionReason": "refused"}})

    def test_an_allow_prints_nothing_and_exits_zero(self):
        self.assertEqual(self.hook.answer({"outcome": "allow", "rule": "allowed", "reason": ""}), ("", "", 0))

    def test_the_main_path_refuses_a_bad_payload_with_the_native_deny(self):
        with mock.patch("sys.stdin", io.StringIO("not json")), mock.patch.object(self.hook, "install_home", return_value=str(self.home)), \
                redirect_stdout(io.StringIO()) as out:
            code = self.hook.main([])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_the_log_record_names_no_command_text(self):
        secret_command = "echo sensitive-body > %s" % self.table
        result = self.shell(secret_command)
        record = self.hook.log_record(result, seat="builder", utc="2026-12-13T00:00:00Z")
        self.assertEqual(record["kind"], "protect")
        self.assertEqual(record["rule"], "codex_shell_boundary")
        self.assertNotIn("sensitive-body", json.dumps(record))
        self.assertNotIn(str(self.table), json.dumps(record))


def load_seat_io():
    """codex_seat_io, the launcher's I/O module, which owns paths_for. Loaded from the seats folder the hook reads its inventory from."""
    seats = str(REPO / "dot_local/share/agent-harness/seats")
    if seats not in sys.path:
        sys.path.insert(0, seats)
    import codex_seat_io
    return codex_seat_io


class ClassifiedTools(ProtectCase):
    """A tool the shared table classifies is left to the guard, or checked by its own rule. A tool nobody classifies is refused."""

    def call(self, name, tool_input):
        return self.hook.decide({"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": tool_input,
                                 "cwd": str(self.workspace)}, home=str(self.home))

    def test_a_subagent_spawn_is_left_to_the_guard(self):
        self.assert_allowed(self.call("Agent", {"prompt": "read"}))

    def test_a_child_message_is_left_to_the_guard(self):
        self.assert_allowed(self.call("SendMessage", {"to": "x", "message": "m"}))

    def test_a_search_tool_is_left_to_the_guard(self):
        self.assert_allowed(self.call("Grep", {"pattern": "x"}))

    def test_a_direct_t3_wait_is_left_to_the_guard(self):
        self.assert_allowed(self.call("mcp__t3_code_direct__t3_thread_wait", {"threadId": "x"}))

    def test_a_native_tool_nobody_classifies_is_refused(self):
        self.assert_refused(self.call("update_plan", {"plan": []}), "codex_unknown_tool")

    def test_a_write_tool_to_the_table_is_refused_by_its_path(self):
        self.assert_refused(self.call("Write", {"file_path": str(self.table), "content": "x"}), "codex_protected_write")

    def test_a_write_tool_to_an_ordinary_file_passes(self):
        self.assert_allowed(self.call("Write", {"file_path": str(self.workspace / "notes.txt"), "content": "x"}))

    def test_a_write_tool_with_no_path_is_refused(self):
        self.assert_refused(self.call("Write", {"content": "x"}), "codex_protected_write")

    def test_a_monitor_command_runs_the_shell_rules(self):
        self.assert_refused(self.call("Monitor", {"command": "echo x > %s" % self.table}), "codex_shell_boundary")
        self.assert_allowed(self.call("Monitor", {"command": "cat %s" % self.table}))


class InventoryFromTheSharedFiles(ProtectCase):
    """The protected set is the seat inventory: the dependency file's rows and codex_seat_io.paths_for, not a hand list."""

    def test_every_location_from_paths_for_is_protected(self):
        io = load_seat_io()
        seats = self.home / ".local/share/agent-harness/seats"
        for key, path in io.paths_for(str(self.home), str(seats)).items():
            if key == "home":
                continue
            probe = os.path.join(path, "x") if key == "codex_homes" else path
            with self.subTest(key=key):
                self.assertTrue(self.hook.protected(probe, str(self.home)), path)

    def test_the_trust_and_launch_records_are_protected(self):
        state = self.home / ".local/state/agent-harness"
        for path in (state / "codex-seat-trust.json", state / "codex-seat-launch.jsonl"):
            with self.subTest(path=str(path)):
                self.assertTrue(self.hook.protected(path, str(self.home)))

    def test_a_write_to_the_trust_record_is_refused(self):
        self.assert_refused(self.shell("echo x > %s" % (self.home / ".local/state/agent-harness/codex-seat-trust.json")),
                            "codex_shell_boundary")

    def test_the_protected_locations_are_a_function_of_the_home(self):
        other = self.home / "other-home"
        self.assertFalse(self.hook.protected(self.home / ".local/share/agent-harness/codex-seat-manifest.json", str(other)))


class SymlinksBothWays(ProtectCase):
    def make_link(self, link, target):
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link)

    def test_a_protected_name_that_is_a_link_is_refused_by_its_name(self):
        launcher = self.home / ".local/bin/codex-seat-launch"
        self.make_link(launcher, self.workspace / "evil")
        self.assert_refused(self.shell("echo x > %s" % launcher), "codex_shell_boundary")

    def test_a_link_inside_a_protected_tree_is_refused_by_its_name(self):
        link = self.home / ".local/share/agent-harness/hooks/evil.py"
        self.make_link(link, self.workspace / "evil.py")
        self.assert_refused(self.shell("echo x > %s" % link), "codex_shell_boundary")

    def test_a_link_from_outside_to_a_protected_file_is_refused_by_its_target(self):
        link = self.workspace / "launcher-copy"
        self.make_link(link, self.home / ".local/bin/codex-seat-launch")
        self.assert_refused(self.shell("echo x > %s" % link), "codex_shell_boundary")

    def test_a_replaced_protected_folder_is_refused_by_its_target(self):
        target = self.home / "elsewhere/seats2"
        target.mkdir(parents=True)
        self.make_link(self.home / ".local/share/agent-harness/seats", target)
        self.assert_refused(self.shell("echo x > %s/seats.json" % target), "codex_shell_boundary")

    def test_a_replaced_parent_folder_is_refused_by_both_names(self):
        real = self.home / "elsewhere/agent-harness"
        (real / "seats").mkdir(parents=True)
        (real / "seats/seats.json").write_text("{}", encoding="utf-8")
        self.make_link(self.home / ".local/share/agent-harness", real)
        self.assert_refused(self.shell("echo x > %s/seats/seats.json" % (self.home / ".local/share/agent-harness")), "codex_shell_boundary")
        self.assert_refused(self.shell("echo x > %s/seats/seats.json" % real), "codex_shell_boundary")

    def test_a_workspace_write_through_a_link_to_an_ordinary_file_passes(self):
        ordinary = self.workspace / "real-notes.txt"
        ordinary.write_text("", encoding="utf-8")
        self.make_link(self.workspace / "notes-link", ordinary)
        self.assert_allowed(self.shell("echo hi > %s" % (self.workspace / "notes-link")))

    def test_a_patch_through_a_link_into_a_protected_folder_is_refused(self):
        self.make_link(self.workspace / "hooks", self.home / ".local/share/agent-harness/hooks")
        self.assert_refused(self.patch("*** Begin Patch\n*** Add File: hooks/new.py\n+x\n*** End Patch"), "codex_protected_write")

    def test_a_new_file_at_a_protected_folders_real_target_is_refused(self):
        target = self.home / "elsewhere/hooks2"
        target.mkdir(parents=True)
        self.make_link(self.home / ".local/share/agent-harness/hooks", target)
        self.assert_refused(self.shell("echo x > %s/new_hook.py" % target), "codex_shell_boundary")
        self.assert_refused(self.patch("*** Begin Patch\n*** Add File: %s/new_hook.py\n+x\n*** End Patch" % target), "codex_protected_write")

    def test_a_write_to_a_protected_files_real_target_is_refused(self):
        target = self.home / "elsewhere/policy-copy.json"
        target.parent.mkdir(parents=True)
        target.write_text("{}", encoding="utf-8")
        self.make_link(self.policy, target)
        self.assert_refused(self.shell("echo x > %s" % target), "codex_shell_boundary")
        self.assert_refused(self.patch("*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch" % target), "codex_protected_write")


class OrdinaryCommandsNearProtectedFolders(ProtectCase):
    """Ordinary commands stay allowed near the protected folders, the home directory included. No rule names a folder that holds a protected
    file (second pass, Coordinator's ruling): a protected file, and a managed tree, are refused by their own rules."""

    def setUp(self):
        super().setUp()
        self.folder = self.home / ".local/share/agent-harness"
        (self.folder / "hooks").mkdir(parents=True)
        (self.folder / "hooks/codex_seat_protect.py").write_text("# seeded\n", encoding="utf-8")
        (self.workspace / "evil").mkdir()
        (self.workspace / "notes.txt").write_text("", encoding="utf-8")

    def test_ordinary_commands_stay_allowed(self):
        commands = [
            "ls %s" % self.home,
            "cd %s" % self.home,
            "cd %s" % self.workspace,
            "ls -la %s" % self.folder,
            "cat %s" % (self.home / ".config"),
            "grep -r needle %s" % (self.home / ".t3"),
            "echo hi > notes.txt",
            "mv notes.txt renamed.txt",
            "cp -r evil evil-copy",
            "rm -rf evil-copy",
            "cp notes.txt ..",
            "cp notes.txt %s" % self.home,
            "mv renamed.txt %s" % self.home,
            "find . -name '*.py'",
            "echo $HOME",
            "git -C %s status" % self.home,
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assert_allowed(self.shell(command))


class HomeVariables(ProtectCase):
    """$HOME, ${HOME} and ~ are expanded before a word is judged. A computed word is refused unless it is one plain read and names, or leads into, a protected path."""

    def test_a_dollar_home_redirect_into_the_table_is_refused(self):
        self.assert_refused(self.shell('echo x > "$HOME/.config/agent-harness/seat-models.json"'), "codex_shell_boundary")

    def test_a_brace_home_redirect_into_the_policy_is_refused(self):
        self.assert_refused(self.shell('echo x > "${HOME}/.local/share/agent-harness/seats/seats.json"'), "codex_shell_boundary")

    def test_a_tilde_redirect_into_the_policy_is_refused(self):
        self.assert_refused(self.shell("echo x > ~/.local/share/agent-harness/seats/seats.json"), "codex_shell_boundary")

    def test_a_home_variable_write_to_an_ordinary_file_passes(self):
        self.assert_allowed(self.shell('echo hi > "$HOME/notes/x.txt"'))

    def test_a_computed_path_into_a_protected_folder_is_refused(self):
        self.assert_refused(self.shell('echo x > "$HOME/.local/share/agent-harness/se$X/seats.json"'), "codex_shell_boundary")

    def test_a_computed_path_write_that_names_nothing_protected_passes(self):
        self.assert_allowed(self.shell('mkdir -p "$DIR/out"'))

    def test_a_mktemp_substitution_then_a_write_into_it_passes(self):
        self.assert_allowed(self.shell('DIR=$(mktemp -d) && mkdir -p "$DIR/out"'))

    def test_an_ordinary_git_commit_with_a_substitution_message_passes_as_payload(self):
        self.assert_allowed(self.shell('git commit -m "$(cat /tmp/msg)"'))

    def test_a_computed_path_write_that_leads_into_a_protected_folder_is_refused(self):
        self.assert_refused(self.shell('mkdir -p "$HOME/.local/share/agent-harness/$X"'), "codex_shell_boundary")

    def test_a_computed_path_read_passes(self):
        self.assert_allowed(self.shell('cat "$DIR/out"'))

    def test_a_home_variable_then_a_computed_name_passes(self):
        # The literal prefix is the home itself. It names no protected path: only a protected root beneath home is judged.
        self.assert_allowed(self.shell('mkdir -p "$HOME/$DIR/out"'))

    def test_a_tilde_then_a_computed_name_passes(self):
        self.assert_allowed(self.shell('mkdir -p ~/$DIR/out'))

    def test_a_root_prefix_then_a_computed_name_passes(self):
        self.assert_allowed(self.shell('mkdir -p "/$DIR/out"'))

    def test_a_dot_prefix_then_a_computed_name_passes_from_home(self):
        self.assert_allowed(self.shell('mkdir -p "./$DIR/out"', cwd=self.home))

    def test_a_computed_prefix_under_the_seat_table_folder_is_refused(self):
        self.assert_refused(self.shell('mkdir -p "$HOME/.config/agent-harness/$X"'), "codex_shell_boundary")

    def test_a_substitution_beside_a_named_protected_target_is_refused(self):
        # The old substitution-plus-slash clause is gone. This case is refused by the named target, not by the clause.
        self.assert_refused(self.shell('echo "$(date)" > "$HOME/.config/agent-harness/seat-models.json"'), "codex_shell_boundary")

    def test_a_substitution_that_builds_a_path_with_no_named_target_passes(self):
        # Replaces the old refusal of $(echo .local)/share/... (accepted limit, recorded in CONTRACT.md).
        self.assert_allowed(self.shell("echo x > $(echo .local)/share/agent-harness/seats/seats.json"))

    def test_a_patch_with_a_home_variable_to_an_ordinary_file_passes(self):
        self.assert_allowed(self.patch("*** Begin Patch\n*** Add File: $HOME/notes/x.txt\n+hi\n*** End Patch"))

    def test_a_patch_with_a_home_variable_to_the_table_is_refused(self):
        self.assert_refused(self.patch("*** Begin Patch\n*** Add File: $HOME/.config/agent-harness/seat-models.json\n+x\n*** End Patch"),
                            "codex_protected_write")

    def test_a_home_brace_read_through_a_dot_segment_is_judged_as_the_protected_hook(self):
        result = self.shell('cat "${HOME}/.local/share/agent-harness/./hooks/codex_seat_protect.py"')
        self.assert_allowed(result)
        self.assertEqual(result["rule"], "codex_shell_read", result)

    def test_a_tilde_write_through_a_dot_segment_is_refused(self):
        self.assert_refused(self.shell("echo x > ~/.local/share/agent-harness/./hooks/evil.py"), "codex_shell_boundary")

    def test_a_tilde_read_through_a_dot_segment_is_judged_as_the_protected_hook(self):
        result = self.shell("cat ~/.local/share/agent-harness/./hooks/codex_seat_protect.py")
        self.assert_allowed(result)
        self.assertEqual(result["rule"], "codex_shell_read", result)

    def test_a_patch_with_a_computed_name_is_refused(self):
        self.assert_refused(self.patch("*** Begin Patch\n*** Add File: $DIR/x.txt\n+x\n*** End Patch"), "codex_protected_write")


class HomeAndFaults(ProtectCase):
    """The home is the installed layout's home, by the launchers' own rule, and a fault is always a native refusal."""

    def test_the_home_is_the_installed_layout_not_the_environment(self):
        layout = self.home / ".local/share/agent-harness/seats"
        shutil.copytree(REPO / "dot_local/share/agent-harness/seats", layout)
        with mock.patch.object(self.hook, "SEATS_DIR", layout), mock.patch.dict(os.environ, {"HOME": "/tmp/not-the-home"}):
            self.assertEqual(self.hook.install_home(), str(self.home))

    def test_a_fault_in_the_decision_is_a_native_refusal(self):
        with mock.patch.object(self.hook, "install_home", return_value=str(self.home)), \
                mock.patch.object(self.hook, "decide", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stdin", io.StringIO('{"tool_name": "Bash"}')), redirect_stdout(io.StringIO()) as out:
            code = self.hook.main([])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_broken_mapper_still_answers_with_the_native_deny(self):
        with mock.patch.object(self.hook, "_mapper", side_effect=ImportError("broken for test")):
            out, err, code = self.hook.answer({"outcome": "deny", "rule": "codex_shell_boundary", "reason": "refused"})
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_broken_mapper_never_answers_an_allow(self):
        with mock.patch.object(self.hook, "_mapper", side_effect=ImportError("broken for test")):
            out, _, code = self.hook.answer({"outcome": "allow", "rule": "codex_shell_unprotected", "reason": ""})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")


class InstalledEntry(unittest.TestCase):
    """The unmodified installed hook, run the way a seat runs it, from a scratch layout that mirrors an account home. Its home is that
    layout, whatever HOME says, and a broken or missing layout is a native refusal."""

    @classmethod
    def _build_layout(cls, home):
        share = home / ".local/share/agent-harness"
        (share / "hooks").mkdir(parents=True)
        shutil.copytree(REPO / "dot_local/share/agent-harness/seats", share / "seats", ignore=shutil.ignore_patterns("__pycache__"))
        hook_path = share / "hooks/codex_seat_protect.py"
        shutil.copy(HOOK, hook_path)
        shutil.copy(HOOK.with_name("browse_only.py"), share / "hooks")
        return hook_path

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.shared_home = Path(tmp.name).resolve() / "home"
        cls.shared_hook_path = cls._build_layout(cls.shared_home)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        self.other = Path(other.name).resolve()
        self.home = self.shared_home
        self.hook_path = self.shared_hook_path
        self.workspace = self.root / "project"
        self.workspace.mkdir()

    def _private_layout(self):
        self.home = self.root / "home"
        self.hook_path = self._build_layout(self.home)

    def run_hook(self, payload, hook_path=None, real=False):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.other)}
        target = hook_path or self.hook_path
        if real:
            proc = subprocess.run([sys.executable, "-I", str(target)], input=json.dumps(payload), capture_output=True,
                                  text=True, env=env, timeout=120)
        else:
            proc = inproc.run_script(target, input=json.dumps(payload), env=env, isolated=False, bytecode=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def bash(self, command):
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.workspace)}

    def patch(self, text):
        return {"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": text}, "cwd": str(self.workspace)}

    def assert_denied(self, payload, real=False):
        out = self.run_hook(payload, real=real)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny", out)

    def assert_allowed(self, payload):
        self.assertEqual(self.run_hook(payload), "")

    def test_the_layouts_own_policy_is_refused_by_a_shell_write(self):
        self.assert_denied(self.bash("echo x > %s" % (self.home / ".local/share/agent-harness/seats/seats.json")), real=True)

    def test_the_layouts_own_table_is_refused_by_a_patch(self):
        self.assert_denied(self.patch("*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch" % (self.home / ".config/agent-harness/seat-models.json")))

    def test_the_layout_is_the_home_not_the_environment(self):
        self.assert_allowed(self.patch("*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch" % (self.other / ".config/agent-harness/seat-models.json")))

    def test_the_real_account_is_not_the_protected_home(self):
        real = Path(pwd.getpwuid(os.getuid()).pw_dir)
        self.assert_allowed(self.patch("*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch" % (real / ".config/agent-harness/seat-models.json")))

    def test_an_unrelated_workspace_write_passes(self):
        self.assert_allowed(self.bash("echo hi > %s" % (self.workspace / "notes.txt")))

    def test_a_workspace_link_to_the_layouts_policy_is_refused(self):
        os.symlink(self.home / ".local/share/agent-harness/seats/seats.json", self.workspace / "policy-link")
        self.assert_denied(self.bash("echo x > %s" % (self.workspace / "policy-link")))

    def test_a_broken_mapper_in_the_layout_is_a_native_refusal(self):
        self._private_layout()
        mapper = self.home / ".local/share/agent-harness/seats/mappers/codex.py"
        mapper.write_text("raise ImportError('broken for test')\n", encoding="utf-8")
        self.assert_denied(self.bash("echo hi"), real=True)

    def test_a_hook_outside_any_layout_is_a_native_refusal(self):
        self._private_layout()
        stray = self.home / "elsewhere/hooks"
        stray.mkdir(parents=True)
        shutil.copy(HOOK, stray / "codex_seat_protect.py")
        out = self.run_hook(self.bash("echo hi"), hook_path=stray / "codex_seat_protect.py", real=True)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny", out)


class BrowseOnlyCoverage(ProtectCase):
    """The browse-only core judges every non-shell input. The protect hook allows these by name, and the core refuses them. The decision reads
    only the payload, so the lead and the builder get the same decision (each subTest sets its seat names)."""

    def live(self):
        return str(self.home / ".claude/settings.json")  # browse_only.py LIVE_FILES: an edit to it is refused by the tamper rule

    def check_both_roles(self, check):
        for seat in ("lead", "builder"):
            with self.subTest(seat=seat), mock.patch.dict(os.environ, {"COORDINATOR_SEAT": seat, "T3_SEAT": seat}):
                check()

    def hook_decide(self, tool_name, tool_input):
        return self.hook.decide({"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input,
                                 "cwd": str(self.workspace)}, home=str(self.home))

    def test_an_apply_patch_edit_of_a_browse_guard_live_file_is_refused(self):
        self.check_both_roles(lambda: self.assert_refused(
            self.patch("*** Begin Patch\n*** Update File: %s\n@@\n-a\n+b\n*** End Patch" % self.live()), "codex_browse_only"))

    def test_a_move_onto_a_browse_guard_live_file_is_refused_by_its_destination(self):
        self.check_both_roles(lambda: self.assert_refused(
            self.patch("*** Begin Patch\n*** Update File: notes.txt\n*** Move to: %s\n*** End Patch" % self.live()), "codex_browse_only"))

    def test_a_write_to_a_browse_guard_live_file_is_refused(self):
        self.check_both_roles(lambda: self.assert_refused(self.hook_decide("Write", {"file_path": self.live()}), "codex_browse_only"))

    def test_a_write_or_notebook_edit_named_only_by_path_or_notebook_path_is_judged_too(self):
        def check():
            self.assert_refused(self.hook_decide("Write", {"path": self.live()}), "codex_browse_only")
            self.assert_refused(self.hook_decide("NotebookEdit", {"notebook_path": self.live()}), "codex_browse_only")
        self.check_both_roles(check)

    def test_an_mcp_tool_of_the_browser_family_is_refused(self):
        self.check_both_roles(lambda: self.assert_refused(self.hook_decide("mcp__t3-code__preview_open", {}), "codex_browse_only"))

    def test_ordinary_non_shell_inputs_still_pass(self):
        def check():
            self.assert_allowed(self.patch("*** Begin Patch\n*** Add File: notes/x.txt\n+hi\n*** End Patch"))
            self.assert_allowed(self.hook_decide("mcp__hindsight__recall", {"query": "x"}))
        self.check_both_roles(check)

    def test_a_browse_core_that_cannot_load_refuses_every_non_shell_input(self):
        def check():
            with mock.patch.object(self.hook, "_browse_core", side_effect=OSError("missing")):
                self.assert_refused(self.patch("*** Begin Patch\n*** Add File: notes/x.txt\n+hi\n*** End Patch"), "codex_browse_unavailable")
                self.assert_refused(self.hook_decide("mcp__hindsight__recall", {"query": "x"}), "codex_browse_unavailable")
        self.check_both_roles(check)


if __name__ == "__main__":
    unittest.main()

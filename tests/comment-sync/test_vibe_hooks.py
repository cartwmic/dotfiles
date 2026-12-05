"""dot_vibe/modify_hooks.toml.tmpl installs the comment-sync and shartifacts vouch adapter in ~/.vibe/hooks.toml (personal profile only).

The modify script runs under sh the way chezmoi runs it: the existing file on stdin, the new file on stdout. The tests check that the two hooks of ours are written once,
that a second run changes nothing, that a stale entry of ours is replaced, that a hand-written hook and the text before the first `[[hooks]]` survive byte for byte, and that
`.vibe/hooks.toml` is ignored on the work and termux profiles (tests/plane-page/test_work_isolation.py holds the same row). The TOML is parsed with tomllib.

    python3 tests/comment-sync/test_vibe_hooks.py -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_vibe/modify_hooks.toml.tmpl"
NAMES = ["agent-harness-comment-sync-gate", "agent-harness-comment-sync-inject"]
FOREIGN = '''# my vibe hooks
[[hooks]]
name = "deny-rm-rf"
type = "pre_tool"
match = "re:bash"
command = "/opt/team/guard.sh"
'''


def run(existing):
    done = subprocess.run(["sh", str(SCRIPT)], input=existing, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


def hooks(text):
    return tomllib.loads(text).get("hooks", [])


class VibeHooks(unittest.TestCase):
    def test_with_no_python3_the_file_is_passed_through_with_a_warning(self):
        """A fresh pod's first apply has no python3 on its PATH: the modify script must not fail the apply (exit 127 did, in tests/container-mode)."""
        bare = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bare, True)
        for tool in ("sh", "cat"):
            (bare / tool).symlink_to(shutil.which(tool))
        done = subprocess.run([shutil.which("sh"), str(SCRIPT)], input=FOREIGN, capture_output=True, text=True, timeout=30, env={"PATH": str(bare)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, FOREIGN)
        self.assertIn("python3 not found", done.stderr)

    def test_a_missing_file_gets_the_two_hooks_with_the_adapter_commands(self):
        got = hooks(run(""))
        self.assertEqual([h["name"] for h in got], NAMES)
        gate, inject = got
        self.assertEqual((gate["type"], inject["type"]), ("pre_tool", "pre_agent"))
        self.assertEqual(gate["command"], 'python3 -I "$HOME/.local/share/agent-harness/hooks/comment_sync_adapter.py" --harness vibe')
        self.assertEqual(inject["command"], 'python3 -I "$HOME/.local/share/agent-harness/hooks/comment_sync_adapter.py" --harness vibe --event inject')
        self.assertNotIn("strict", gate)  # a hook crash must not block every tool: the adapter decides, and fails closed itself on a shartifacts publish

    def test_the_gate_matcher_names_the_tools_the_adapter_reads(self):
        match = hooks(run(""))[0]["match"]
        for tool in ("bash", "process_start", "write_file", "search_replace", "create_artifact", "update_artifact", "page"):
            self.assertIn(tool, match)

    def test_a_second_run_changes_nothing(self):
        once = run("")
        self.assertEqual(run(once), once)
        self.assertEqual(run(run(FOREIGN)), run(FOREIGN))

    def test_a_hand_written_hook_and_the_text_before_it_survive_byte_for_byte(self):
        out = run(FOREIGN)
        self.assertTrue(out.startswith(FOREIGN))
        self.assertEqual([h["name"] for h in hooks(out)], ["deny-rm-rf"] + NAMES)

    def test_a_stale_hook_of_ours_is_replaced_not_duplicated(self):
        stale = FOREIGN + '\n[[hooks]]\nname = "agent-harness-comment-sync-gate"\ntype = "pre_tool"\ncommand = "old"\n'
        got = hooks(run(stale))
        self.assertEqual([h["name"] for h in got], ["deny-rm-rf"] + NAMES)
        self.assertNotIn("old", [h["command"] for h in got])

    def test_a_foreign_hook_after_ours_is_kept(self):
        ours_then_foreign = run("") + '\n[[hooks]]\nname = "later"\ntype = "post_agent"\ncommand = "echo hi"\n'
        self.assertEqual([h["name"] for h in hooks(run(ours_then_foreign))], ["later"] + NAMES)  # ours are stripped and appended last

    def test_the_adapter_reads_vibe_process_start_and_mcp_names(self):
        sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/hooks"))
        import importlib.util
        spec = importlib.util.spec_from_file_location("comment_sync_adapter", ROOT / "dot_local/share/agent-harness/hooks/executable_comment_sync_adapter.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        shaped = mod.claude_shaped("vibe", {"tool_name": "file_system.process_start", "tool_input": {"command": "gh pr merge 1"}, "cwd": "/tmp"})
        self.assertEqual(shaped["tool_name"], "Bash")
        shaped = mod.claude_shaped("vibe", {"tool_name": "mcp_shartifacts.create_artifact", "tool_input": {"title": "x"}, "cwd": "/tmp"})
        self.assertEqual(shaped["tool_name"], "mcp__shartifacts__create_artifact")


if __name__ == "__main__":
    unittest.main()

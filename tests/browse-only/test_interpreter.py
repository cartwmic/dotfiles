"""Every command that runs the browse-only guard names the system interpreter by absolute path.

A bare `python3` is looked up on PATH, and an agent can write to folders that come before /usr/bin
(~/.bun/bin, ~/.gvm/bin, mise shims). `ln -s /usr/bin/true ~/.bun/bin/python3` would then make the
hook exit 0 for every call in every harness, silently.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BARE = re.compile(r"(?<![/\w.-])python3\b")

# (file, regex selecting the lines that run the browse-only guard)
LINES = [
    ("dot_claude/modify_settings.json.tmpl", r"browse_only_hook\.py"),
    ("dot_cursor/modify_hooks.json.tmpl", r"browse_only_guard\.py"),
    ("dot_gemini/config/modify_hooks.json.tmpl", r"browse_only_antigravity\.py"),
    (".chezmoitemplates/caller_limits_command", r"browse_only_antigravity\.py"),
    (".chezmoitemplates/codex_guard_command", r"--harness codex"),
]


class InterpreterIsAbsolute(unittest.TestCase):
    def test_guard_commands_do_not_look_python3_up_on_path(self):
        for rel, selector in LINES:
            text = (ROOT / rel).read_text()
            if rel.endswith("codex_guard_command"):
                text = text[text.index('if [ -r "$b" ]'):]  # the browse-only call; the kill guard's call before it is not ours
            lines = [l for l in text.splitlines() if re.search(selector, l) and "python3" in l and not l.lstrip().startswith("#")]
            self.assertTrue(lines, f"{rel}: no line runs the guard through python3")
            for line in lines:
                self.assertFalse(BARE.search(line), f"{rel}: bare python3 on a guard line: {line[:160]}")
                self.assertIn("/usr/bin/python3", line, f"{rel}: guard line without /usr/bin/python3")
                if "browse_only_hook" in line or rel.endswith("codex_guard_command") or rel.endswith("modify_settings.json.tmpl"):
                    # these run the CLI directly; -I -B isolates the interpreter and skips writing bytecode
                    self.assertIn("-I -B", line, f"{rel}: guard line must pass -I -B")
                    self.assertNotIn("pycache_prefix=/var/empty", line, f"{rel}: pycache_prefix=/var/empty forces stdlib recompilation")

    def test_codex_command_reads_its_payload_with_an_absolute_cat(self):
        # `cat` is not a shell builtin: a fake one earlier on PATH leaves the payload empty and the guard allows.
        text = (ROOT / ".chezmoitemplates/codex_guard_command").read_text()
        self.assertNotRegex(text, r"\$\(cat\b")
        self.assertIn("$(/bin/cat;", text)

    def test_adapters_and_hooks_use_isolated_flags(self):
        # Adapters and hooks use -I -B without mutating sys.path.
        for rel in ("dot_local/share/agent-harness/hooks/browse_only_hook.py",
                    "dot_local/share/agent-harness/hooks/refuse_pattern_kill.py",
                    "dot_local/share/agent-harness/hooks/shartifact_vouch_gate.py",
                    "dot_local/share/agent-harness/hooks/executable_vouch_adapter.py",
                    "dot_local/share/agent-harness/hooks/executable_browse_only_antigravity.py",
                    "dot_cursor/hooks/executable_browse_only_guard.py"):
            text = (ROOT / rel).read_text()
            self.assertNotIn("sys.path.insert", text, rel)
            self.assertNotIn("pycache_prefix=/var/empty", text, rel)
        pi_text = (ROOT / "dot_pi/private_agent/extensions/browse-only/index.ts").read_text()
        self.assertRegex(pi_text, r'"-I",\s*"-B"', "dot_pi/private_agent/extensions/browse-only/index.ts")
        self.assertNotIn("pycache_prefix=/var/empty", pi_text)

    def test_pi_extension_uses_the_absolute_interpreter(self):
        text = (ROOT / "dot_pi/private_agent/extensions/browse-only/index.ts").read_text()
        self.assertIn('PYTHON = "/usr/bin/python3"', text)
        self.assertNotIn('spawnSync("python3"', text)


if __name__ == "__main__":
    unittest.main()

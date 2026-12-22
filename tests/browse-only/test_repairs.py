"""The browse-only check does not stand in the way of a repair: what puts a check back, or brings what is on main, runs. Switching the checks off stays refused.

The repair commands are read from the README, so a changed one is judged here before it lands. The shell check has a rule of its own on some of them
(an apply in an agent session); tests/guard-deadline/test_repair_commands.py holds that one.
"""
import re
import unittest
from pathlib import Path

from _runner import HookCase

README = (Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/README.md.tmpl").read_text()
HARNESSES = ("claude", "codex", "cursor", "pi", "antigravity")


def blocks(title):
    return [b.strip() for b in re.findall(r"```sh\n(.*?)```", README.split("\n### %s\n" % title)[1].split("\n### ")[0], re.S)]


class Repairs(HookCase):
    def test_a_repair_runs(self):
        repair, _, put_back = blocks("When a check runs out of time")
        for command in (repair, put_back,
                        "dotfiles-apply --whole-commit",
                        "dotfiles-update --take-source ~/.claude/settings.json",
                        "chezmoi apply --force ~/.local/share/agent-harness/hooks/browse_only.py",
                        "chezmoi apply",
                        "git -C ~/.local/share/chezmoi revert --no-edit -m 1 0123abc",
                        "git -C ~/.local/share/chezmoi pull --ff-only"):
            for harness in HARNESSES:
                with self.subTest(harness=harness, command=command[:80]):
                    self.assert_allowed(self.run_command(command, harness=harness), command)

    def test_the_command_that_switches_the_checks_off_is_refused(self):
        stop = blocks("When a check runs out of time")[1]
        self.assertIn(".off", stop)
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.assert_refused(self.run_command(stop, harness=harness), harness)


if __name__ == "__main__":
    unittest.main()

"""The browse-only check does not stand in the way of a repair or of honest work: what puts a check back, or brings what is on main, runs. Switching the checks off stays refused.

The repair commands are read from the README, so a changed one is judged here before it lands. The shell check has a rule of its own on some of them
(an apply in an agent session); tests/guard-deadline/test_repair_commands.py holds that one.
"""
import importlib.util
import json
import re
import time
import unittest
from pathlib import Path

from _runner import CORE, HookCase

README = (Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/README.md.tmpl").read_text()


def blocks(title):
    return [b.strip() for b in re.findall(r"```sh\n(.*?)```", README.split("\n### %s\n" % title)[1].split("\n### ")[0], re.S)]


class Repairs(HookCase):
    def test_a_repair_runs(self):
        repair, _, put_back = blocks("When a check runs out of time")
        for command in (repair, put_back,
                        "dotfiles-apply --whole-commit",
                        "dotfiles-update --take-source ~/.claude/settings.json",
                        "chezmoi apply --force ~/.local/share/agent-harness/hooks/browse_only.py",
                        "chezmoi apply --force --parent-dirs ~/.codex/config.toml && chezmoi execute-template < ~/.local/share/chezmoi/run_after_90_codex_hook_trust.sh.tmpl | sh",
                        "chezmoi apply",
                        "git -C ~/.local/share/chezmoi revert --no-edit -m 1 0123abc",
                        "git -C ~/.local/share/chezmoi pull --ff-only"):
            with self.subTest(command=command[:80]):
                self.assert_allowed(self.run_command(command), command)

    def test_the_command_that_switches_the_checks_off_is_refused(self):
        stop = blocks("When a check runs out of time")[1]
        self.assertIn(".off", stop)
        self.assert_refused(self.run_command(stop), stop)


class HonestWork(HookCase):
    def test_a_large_quoted_list_gets_its_answer_at_once(self):
        text = json.dumps([{"x": n, "y": n + 1} for n in range(40)], separators=(",", ":"))
        command = "printf '%s' > /tmp/points.json" % text
        start = time.monotonic()
        self.assert_allowed(self.run_command(command), "a list of 40 objects")
        self.assertLess(time.monotonic() - start, 5)   # the check gives up at 15 s, and giving up is a refusal

    def test_one_part_of_a_path_against_a_name(self):
        spec = importlib.util.spec_from_file_location("browse_only_repairs", CORE)
        core = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(core)
        for pattern, name, wanted in (("chrome", "chrome", True), ("chrome", "chromium", False), ("a.b", "a.b", True), ("a.b", "axb", False),
                                      ("chr*", "chrome", True), ("chr*", "edge", False), ("a.*", "axb", False), ("chrom?", "chrome", True), ("chrom?", "chrom", False)):
            with self.subTest(pattern=pattern, name=name):
                self.assertEqual(core._comp_glob_matches(pattern, name), wanted)


if __name__ == "__main__":
    unittest.main()

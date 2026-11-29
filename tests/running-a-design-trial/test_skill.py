"""The skill folder as a caller meets it: a valid SKILL.md whose links resolve, and scripts that print help with their exit codes and refuse empty input
with a log line in the skill's own log.

Run: python3 -m unittest discover -s tests/running-a-design-trial -p 'test_skill.py'
"""
import support  # first: keeps the run out of the real logs
import re
import unittest

SKILL, SCRIPTS = support.SKILL, support.SCRIPTS
MD = (SKILL / "SKILL.md").read_text()
CLI = sorted(p.name for p in SCRIPTS.glob("*.py") if '__name__ == "__main__"' in p.read_text())


class SkillFolderTest(unittest.TestCase):
    def test_skill_md_is_valid_and_every_link_resolves_and_every_reference_and_cli_script_is_linked(self):
        front = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", MD)
        self.assertTrue(front)
        name, description = front.groups()
        self.assertEqual(name, SKILL.name)
        self.assertTrue(description.startswith("Use when") and len(description) <= 1024)
        self.assertLess(len(MD.splitlines()), 500)
        linked = set(re.findall(r"\]\(([^)#]+)\)", MD))
        for target in linked:
            self.assertTrue((SKILL / target).is_file(), target)
        shipped = {f"references/{p.name}" for p in (SKILL / "references").iterdir()}
        self.assertEqual(shipped - linked, set())
        for script in CLI:
            self.assertIn(f"scripts/{script}", MD)

    def test_every_cli_script_prints_help_with_its_exit_codes_and_refuses_no_arguments_with_exit_2_and_a_log_line_in_its_own_log(self):
        self.assertEqual(CLI, ["check_design.py", "log_trial.py", "pick_skills.py", "shoot.py"])
        for name in CLI:
            with self.subTest(name):
                h = support.run(name, "--help")
                self.assertEqual(h.returncode, 0, h.stderr)
                self.assertIn("Exit codes", h.stdout)
                before = len(support.log_lines())
                r = support.run(name, env={"PATH": "/nonexistent", "SHOOT_BROWSER": ""})
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertEqual([(l["script"], l["outcome"]) for l in support.log_lines()[before:]], [(name, "refused")])

    def test_an_option_the_script_refuses_has_a_reason_in_its_log_line(self):
        for name in CLI:
            with self.subTest(name):
                before = len(support.log_lines())
                r = support.run(name, "--no-such-option")
                self.assertEqual(r.returncode, 2, r.stdout)
                line = support.log_lines()[before:][0]
                self.assertEqual(line["outcome"], "refused")
                self.assertTrue(line["reason"])


if __name__ == "__main__":
    unittest.main()

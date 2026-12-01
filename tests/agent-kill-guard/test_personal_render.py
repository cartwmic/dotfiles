"""bash_rules.py is a template: the personal profile's render leaves out the dead bash-engine rule (a hand-typed `loop-engine` write), every other profile's render keeps it.

The work profile's render must stay byte-identical to the file before it became a template (the pull request that made it one shows the comparison).
    python3 -m unittest discover -s tests/agent-kill-guard -p 'test_personal_render.py'
"""
import py_compile
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import hooks_render  # noqa: E402

DEAD = re.compile(r"bash_engine_rule|BASH_ENGINE|bash-engine|ENGINE_OVERRIDE|ENGINE_WRITES|ENGINE_FIX|ENGINE_NOT_BUILT|_engine_write|loop-engine")


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class PersonalRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.personal = hooks_render.render("personal")
        cls.work = hooks_render.render("axon-work-computer")

    def test_the_personal_render_has_none_of_the_dead_rule(self):
        self.assertIsNone(DEAD.search(self.personal), DEAD.search(self.personal))

    def test_the_work_profiles_keep_it(self):
        for profile in ("axon-work-computer", "work", "termux"):
            with self.subTest(profile=profile):
                text = hooks_render.render(profile)
                self.assertIn("def bash_engine_rule", text)
                self.assertRegex(text, r"credential_rule, bash_engine_rule, apply_rule")
        self.assertEqual(hooks_render.render("work"), self.work)

    def test_the_personal_render_compiles_and_keeps_every_other_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bash_rules.py"
            path.write_text(self.personal)
            py_compile.compile(str(path), cfile=str(Path(tmp) / "x.pyc"), doraise=True)
        rules = re.search(r"^RULES = \((.*)\)$", self.personal, re.M).group(1)
        self.assertEqual(rules, re.search(r"^RULES = \((.*)\)$", self.work, re.M).group(1).replace("bash_engine_rule, ", ""))

    def test_every_line_of_the_personal_render_is_in_the_work_render(self):
        """The personal render only leaves lines out (the dead rule, its header entry, its flag row, its name in RULES and the count in the first line)."""
        work = set(self.work.splitlines())
        self.assertEqual([l for l in self.personal.splitlines() if l not in work and not l.startswith(("RULES = (", '"""Twelve refusals'))], [])


if __name__ == "__main__":
    unittest.main()

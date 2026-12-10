"""bash_rules.py is a template: the personal profile's render leaves out the dead bash-engine rule (a hand-typed `loop-engine` write), every other profile's render keeps it.

The work profile's render must stay byte-identical to the file before it became a template (the pull request that made it one shows the comparison).
    python3 tests/agent-kill-guard/test_personal_render.py
"""
import concurrent.futures
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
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
        self.assertEqual(rules.replace("shartifact_switch_rule, ", ""), re.search(r"^RULES = \((.*)\)$", self.work, re.M).group(1).replace("bash_engine_rule, ", ""))

    def test_every_line_of_the_personal_render_is_in_the_work_render(self):
        """The personal render only leaves lines out (the dead rule, its header entry, its flag row, its name in RULES and the count in the first line)."""
        work = set(self.work.splitlines())
        self.assertEqual([l for l in self.strip_switch(self.personal).splitlines() if l not in work and not l.startswith(("RULES = (", '"""Fourteen refusals', '"""Thirteen refusals'))], [])

    @staticmethod
    def strip_switch(text):
        """The one thing the personal render adds: the shartifact-switch rule (the Bash side of the vouch kill-switch guard), its two header lines and its place in RULES."""
        text = re.sub(r"# --- shartifact-switch: personal only \(begin\) ---.*?# --- shartifact-switch: personal only \(end\) ---\n", "", text, flags=re.S)
        text = re.sub(r"  shartifact-switch \(personal only\).*\n.*\n", "", text)
        return text.replace("shartifact_switch_rule, ", "")

    def test_the_personal_render_adds_only_the_shartifact_switch_rule(self):
        self.assertIn("def shartifact_switch_rule", self.personal)
        self.assertNotIn("shartifact_switch_rule", self.work)
        self.assertNotIn("disable-shartifact-vouch", self.work, "the work render names nothing of the personal kill switch")


    # Test files of the rules that are on every profile. Run on the personal render they fail when any of those rules, or a constant they read, is gone from it.
    SHARED_RULE_TESTS = ["tests/agent-kill-guard/test_bash_rules.py", "tests/agent-kill-guard/test_dotfiles_apply_rule.py", "tests/agent-kill-guard/test_gh_surface.py",
                         "tests/agent-kill-guard/test_merge_gate_pr_binding.py", "tests/antigravity/test_guard.py", "tests/cursor/test_shell_guard.py"]

    def test_every_other_rule_still_passes_its_own_tests_on_the_personal_render(self):
        """The six test files run side by side (the slowest two, tests/antigravity/test_guard.py and tests/cursor/test_shell_guard.py, take about 12 s each
        alone): the wall time is the slowest one's, not their sum. Each file keeps its own subTest and its own verdict."""
        root = Path(__file__).resolve().parents[2]
        env = {**os.environ, "HOOKS_RENDER_PROFILE": "personal"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(self.SHARED_RULE_TESTS)) as pool:
            runs = [(test, pool.submit(subprocess.run, [sys.executable, str(root / test)], capture_output=True, text=True, cwd=root, timeout=300, env=env))
                    for test in self.SHARED_RULE_TESTS]
            for test, future in runs:
                with self.subTest(test=test):
                    run = future.result()
                    self.assertEqual(run.returncode, 0, run.stderr[-1500:])


if __name__ == "__main__":
    unittest.main()

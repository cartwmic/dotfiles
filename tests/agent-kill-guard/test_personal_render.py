"""bash_rules.py is a template: the personal profile's render leaves out the dead bash-engine rule (a hand-typed `loop-engine` write), every other profile's render keeps it.

The work profile's render must stay byte-identical to the file before it became a template (the pull request that made it one shows the comparison).
    python3 tests/agent-kill-guard/test_personal_render.py
"""
import functools
import importlib
import io
import json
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

ROOT = Path(__file__).resolve().parents[2]
render = functools.cache(hooks_render.render)   # the same render is asked for several times below; one chezmoi start for each profile
DEAD = re.compile(r"bash_engine_rule|BASH_ENGINE|bash-engine|ENGINE_OVERRIDE|ENGINE_WRITES|ENGINE_FIX|ENGINE_NOT_BUILT|_engine_write|loop-engine")


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class PersonalRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.personal = render("personal")
        cls.work = render("axon-work-computer")

    def test_the_personal_render_has_none_of_the_dead_rule(self):
        self.assertIsNone(DEAD.search(self.personal), DEAD.search(self.personal))

    def test_the_work_profiles_keep_it(self):
        for profile in ("axon-work-computer", "work", "termux"):
            with self.subTest(profile=profile):
                text = render(profile)
                self.assertIn("def bash_engine_rule", text)
                self.assertRegex(text, r"credential_rule, bash_engine_rule, apply_rule")
        self.assertEqual(render("work"), self.work)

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
        """The six files run in one new process (so one interpreter, one chezmoi render and one import of the rules for all of them, as the files of this suite share them
        under `discover`), on the personal render. Each file is its own subtest: its tests ran in a new process with HOOKS_RENDER_PROFILE=personal and passed."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "results.json"
            run = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--run-group", str(out), *self.SHARED_RULE_TESTS], capture_output=True, text=True, cwd=ROOT,
                                 timeout=900, env={**os.environ, "HOOKS_RENDER_PROFILE": "personal"})
            self.assertTrue(out.exists(), "the group run wrote no result: " + run.stderr[-1500:])
            results = json.loads(out.read_text())
        self.assertEqual(sorted(results), sorted(self.SHARED_RULE_TESTS), run.stderr[-1500:])
        for test in self.SHARED_RULE_TESTS:
            with self.subTest(test=test):
                self.assertEqual(results[test]["returncode"], 0, results[test]["output"][-1500:])


def run_group(out, files):
    """Run the tests of each file, in this process, the way `python3 FILE` runs them (the file's folder first on sys.path, its tests in the file, imported test classes too).
    Writes {file: {"returncode": 0 | 1, "output": text}} to `out`. Exit 0 when every file's tests passed."""
    results = {}
    for rel in files:
        path = ROOT / rel
        if str(path.parent) not in sys.path:
            sys.path.insert(0, str(path.parent))
        stream = io.StringIO()
        try:
            suite = unittest.defaultTestLoader.loadTestsFromModule(importlib.import_module(path.stem))
            ok = unittest.TextTestRunner(stream=stream, verbosity=1).run(suite).wasSuccessful()
        except BaseException as e:   # a file that cannot be imported fails its own entry, not the others
            stream.write("%s: %s\n" % (type(e).__name__, e))
            ok = False
        results[rel] = {"returncode": 0 if ok else 1, "output": stream.getvalue()}
    Path(out).write_text(json.dumps(results))
    return 0 if all(r["returncode"] == 0 for r in results.values()) else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--run-group"]:
        sys.exit(run_group(sys.argv[2], sys.argv[3:]))
    unittest.main()

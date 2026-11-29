"""scripts/ci-scope.py: the rule table maps changed files to the suites they can affect, and anything unknown selects the whole suite."""
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCOPE = REPO / "scripts" / "ci-scope.py"
SKILLS = "dot_local/share/agent-harness/canonical/skills/"
spec = importlib.util.spec_from_file_location("ci_scope", SCOPE)
ci_scope = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_scope)
RULES = tomllib.loads((REPO / "scripts" / "ci-scope-rules.toml").read_text())
ALWAYS = set(RULES["always"]["suites"])
WALKERS = set(RULES["skill_walkers"]["suites"])
CODE = set(RULES["skill_code"]["suites"])


def picked(*diff):
    chosen, _ = ci_scope.select(RULES, list(diff))
    return chosen


class SelectTest(unittest.TestCase):
    def test_each_kind_of_change_selects_what_the_table_says(self):
        hill = set(RULES["skills"]["hill-climb"]["suites"])
        cases = {
            "skill text": ([("M", SKILLS + "hill-climb/SKILL.md")], ALWAYS | WALKERS | hill),
            "a reference page of a skill": ([("M", SKILLS + "hill-climb/references/notes.md")], ALWAYS | WALKERS | hill),
            "skill script": ([("M", SKILLS + "hill-climb/scripts/run.py")], ALWAYS | WALKERS | hill | CODE),
            "two skills": ([("M", SKILLS + "hill-climb/SKILL.md"), ("M", SKILLS + "status-page/SKILL.md")],
                           ALWAYS | WALKERS | hill | set(RULES["skills"]["status-page"]["suites"])),
        }
        for name, (diff, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(picked(*diff), want)

    def test_a_skill_text_edit_selects_the_suites_that_scan_every_file_of_the_harness(self):
        self.assertLessEqual({"tests/profiles", "tests/design-principles"}, picked(("M", SKILLS + "hill-climb/SKILL.md")))

    def test_everything_else_selects_the_whole_suite(self):
        cases = {
            "a path no row lists": [("M", "dot_zshenv")],
            "a skill the table does not know": [("M", SKILLS + "a-new-skill/SKILL.md")],
            "a skill file that is not text or code": [("M", SKILLS + "hill-climb/SKILL.md.tmpl")],
            "a new skill file": [("A", SKILLS + "hill-climb/extra.md")],
            "a deleted skill file": [("D", SKILLS + "hill-climb/SKILL.md")],
            "a skill change next to an unlisted path": [("M", SKILLS + "hill-climb/SKILL.md"), ("M", "dot_zshenv")],
            "the workflow": [("M", ".github/workflows/ci.yml")],
            "the selector": [("M", "scripts/ci-scope.py")],
            "the rule table": [("M", "scripts/ci-scope-rules.toml")],
            "the gate": [("M", "dot_local/bin/executable_ci-main-status")],
            "the apply tool": [("M", "dot_local/bin/executable_dotfiles-apply")],
            "a shared test helper": [("M", "tests/support/source_tree.py")],
            "an empty diff": [],
        }
        for name, diff in cases.items():
            with self.subTest(name):
                self.assertIsNone(picked(*diff))

    def test_every_suite_the_table_names_is_one_the_runner_runs(self):
        known = set(ci_scope.universe(REPO))
        named = set(ALWAYS | WALKERS | CODE)
        for skill in RULES["skills"].values():
            named |= set(skill["suites"])
        self.assertEqual(sorted(s for s in named if s.split("#")[0] not in known), [])


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.out = Path(self.tmp.name) / "out"
        self.out.mkdir()
        (self.repo / "scripts").mkdir(parents=True)
        for name in ("ci-scope.py", "ci-scope-rules.toml", "ci-linux.sh"):
            shutil.copy(REPO / "scripts" / name, self.repo / "scripts" / name)
        skill = self.repo / SKILLS / "hill-climb"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("one\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.commit("base")
        self.base = self.git("rev-parse", "HEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-q", "-m", message)

    def scope(self, *args):
        out = self.out / "selection.txt"
        gh = self.out / "github-output.txt"
        gh.unlink(missing_ok=True)
        r = subprocess.run([sys.executable, str(self.repo / "scripts" / "ci-scope.py"), *args, "--out", str(out), "--github-output", str(gh)],
                           capture_output=True, text=True, cwd=self.repo)
        return r, out.read_text().split(), gh.read_text().strip()

    def test_a_text_edit_to_one_skill_selects_the_same_suites_on_every_push(self):
        skill = self.repo / SKILLS / "hill-climb" / "SKILL.md"
        skill.write_text("two\n")
        self.commit("first push")
        first = self.scope("--base", self.base)
        skill.write_text("three\n")
        self.commit("a later push of text only")
        later = self.scope("--base", self.base)
        want = sorted(ALWAYS | WALKERS | set(RULES["skills"]["hill-climb"]["suites"]))
        self.assertEqual(first[1], want)
        self.assertEqual(first[1:], later[1:])
        self.assertEqual(first[2], "macos=skip")
        self.assertIn("skipped:", first[0].stdout)

    def test_a_selector_that_cannot_answer_selects_the_whole_suite(self):
        (self.repo / SKILLS / "hill-climb" / "SKILL.md").write_text("two\n")
        self.commit("text")
        cases = {
            "no base": ("--base", ""),
            "a base that is not a commit": ("--base", "0" * 40),
        }
        for name, args in cases.items():
            with self.subTest(name):
                r, selection, github = self.scope(*args)
                self.assertEqual((r.returncode, selection, github), (0, ["*"], "macos=run"), r.stdout)
        with self.subTest("an unreadable rule table"):
            (self.repo / "scripts" / "ci-scope-rules.toml").write_text("not [toml")
            r, selection, github = self.scope("--base", self.base)
            self.assertEqual((r.returncode, selection, github), (0, ["*"], "macos=run"), r.stdout)


if __name__ == "__main__":
    unittest.main()

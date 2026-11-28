"""The skill folder as a caller meets it: a valid SKILL.md whose links resolve, scripts that print help and refuse empty input with a log line in the
skill's own log, scripts that write only where they are told, and page rules that equal what page_check.py enforces.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_skill.py'
"""
import support  # first: keeps the run out of the real logs
import importlib.util
import re
import unittest
from pathlib import Path

import test_ledger_window as ledger
import test_live_state as live
import test_window as window

SKILL, SCRIPTS = support.SKILL, support.SCRIPTS
MD = (SKILL / "SKILL.md").read_text()
CLI = sorted(p.name for p in SCRIPTS.glob("*.py") if '__name__ == "__main__"' in p.read_text())


def tree(root):
    return {str(p.relative_to(root)): p.stat().st_mtime_ns for p in Path(root).rglob("*") if p.is_file()}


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
        shipped = {f"references/{p.name}" for p in (SKILL / "references").glob("*.md")} | {f"scripts/{n}" for n in CLI}
        self.assertEqual(shipped - linked, set())

    def test_every_cli_script_prints_help_with_its_exit_codes_and_refuses_no_arguments_with_exit_2_and_a_log_line_in_its_own_log(self):
        self.assertEqual(CLI, sorted(["apply_repairs.py", "ledger_window.py", "live_state.py", "page_check.py", "publish.py", "window.py"]))
        for name in CLI:
            with self.subTest(name):
                h = support.run(name, "--help")
                self.assertEqual(h.returncode, 0, h.stderr)
                self.assertIn("Exit codes", h.stdout)
                before = len(support.log_lines())
                r = support.run(name)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertEqual([(l["script"], l["outcome"]) for l in support.log_lines()[before:]], [(name, "refused")])

    def test_the_page_rules_say_what_page_check_enforces(self):
        spec = importlib.util.spec_from_file_location("page_check", SCRIPTS / "page_check.py")
        page_check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(page_check)
        rules = (SKILL / "references/page.md").read_text()
        self.assertIn(f"At most {page_check.MAX_WORDS} words", rules)
        self.assertIn(f"At most {page_check.MAX_SENTENCE} words in a sentence", rules)
        self.assertIn(", ".join(page_check.SECTIONS), rules)

    def test_the_shared_log_modules_are_the_audit_skills_own(self):
        for name in ("runlog.py", "logged.py"):
            self.assertEqual((SCRIPTS / name).read_text(), (support.AUDIT_SCRIPTS / name).read_text(), name)

    def test_scripts_write_only_into_the_folder_they_are_given_and_the_log(self):
        sandbox = support.scratch_dir()
        work, out = sandbox / "work", sandbox / "out"
        work.mkdir()
        record = window.mixed(sandbox / "record.jsonl")
        (sandbox / "chunks").mkdir()
        (sandbox / "chunks" / "lead-001.md").write_text(live.CHUNK)
        gh = support.fake_executable(sandbox / "fake-gh", live.FAKE_GH)
        saved = ledger.saved_ledger()
        steps = [
            ("window.py", [record, "--before", "2030-01-01T10:30:00Z", "--out", out]),
            ("ledger_window.py", ["--ledger-dir", saved, "--workstream", ledger.WS, "--from", "2030-01-01T10:00:00Z", "--to", "2030-01-01T11:00:00Z", "--out", out / "rows.tsv"]),
            ("live_state.py", [sandbox / "chunks", "--out", out / "live.tsv", "--gh", gh, "--default-owner", "acme"]),
        ]
        before = tree(sandbox)
        for script, args in steps:
            r = support.run(script, *args, cwd=work)
            self.assertEqual(r.returncode, 0, r.stderr)
        changed = {k for k, v in tree(sandbox).items() if before.get(k) != v and k != "calls"}
        self.assertTrue(all(k.startswith("out/") for k in changed), changed)
        self.assertEqual(list(work.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

"""The skill folder as a caller meets it: a valid SKILL.md whose links all resolve, scripts that print help and refuse with exit 2 and a log line,
a register reference that says what the script enforces, and scripts that write only where they are told.

Run: python3 -m unittest discover -s tests/auditing-dropped-asks -p 'test_skill.py'
"""
import support  # first: keeps the run out of the real log
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

import test_count_register as reg
import test_ledger_join as joinfix

SKILL, SCRIPTS = support.SKILL, support.SCRIPTS
MD = (SKILL / "SKILL.md").read_text()
CLI = sorted(p.name for p in SCRIPTS.glob("*.py") if '__name__ == "__main__"' in p.read_text())


def links():
    return re.findall(r"\]\(([^)#]+)\)", MD)


def tree(root):
    return {str(p.relative_to(root)): p.stat().st_mtime_ns for p in Path(root).rglob("*") if p.is_file()}


class SkillFolderTest(unittest.TestCase):
    def test_skill_md_is_valid_and_every_link_resolves_and_every_reference_and_cli_script_is_linked(self):
        front = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", MD)
        self.assertTrue(front)
        name, description = front.groups()
        self.assertEqual(name, SKILL.name)
        self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertTrue(description.startswith("Use when") and len(description) <= 1024)
        self.assertLess(len(MD.splitlines()), 500)
        linked = set(links())
        for target in linked:
            self.assertTrue((SKILL / target).is_file(), target)
        shipped = {f"references/{p.name}" for p in (SKILL / "references").glob("*.md")} | {f"scripts/{n}" for n in CLI}
        self.assertEqual(shipped - linked, set())

    def test_sources_the_reference_names_every_kind_the_code_reads_and_skill_md_links_it_and_no_longer_says_only_claude_code(self):
        import sys
        sys.path.insert(0, str(SCRIPTS))
        import readers
        sources = (SKILL / "references/sources.md").read_text()
        self.assertIn("references/sources.md", links())
        self.assertNotIn("Only Claude Code records are read", MD)
        rows = {m.group(1): m.group(0) for m in re.finditer(r"^\| `(\w+)` \|.*$", sources, re.M)}
        self.assertEqual(sorted(rows), sorted(readers.KINDS))
        for kind, row in rows.items():
            cells = [c.strip() for c in row.strip("|").split("|")]
            self.assertEqual(len(cells), 4, kind)
            self.assertTrue(all(cells), kind)
            self.assertRegex(cells[3], r"^(fixture only|real sessions)", kind)
        for word in ("T3", "t3 thread show", "t3_thread_read", "--whole-session", "REFUSED.tsv"):
            self.assertIn(word, sources + MD)

    def test_modules_every_reader_module_is_named_by_the_readers_test_and_is_in_the_registry(self):
        import sys
        sys.path.insert(0, str(SCRIPTS))
        import readers
        test = (Path(__file__).resolve().parent / "test_readers.py").read_text()
        stems = {p.stem for p in (SCRIPTS / "readers").glob("*.py")}
        self.assertEqual(stems - {"__init__", "shape"}, set(readers.KINDS))
        for stem in stems - {"__init__"}:
            self.assertRegex(test, rf"\b{stem}\b")

    def test_every_cli_script_prints_help_with_its_exit_codes_and_refuses_no_arguments_with_exit_2_and_a_log_line(self):
        self.assertTrue(CLI)
        for name in CLI:
            with self.subTest(name):
                h = support.run(name, "--help")
                self.assertEqual(h.returncode, 0, h.stderr)
                self.assertIn("Exit codes", h.stdout)
                before = len(support.log_lines())
                r = support.run(name)
                self.assertEqual(r.returncode, 2, r.stdout)
                lines = support.log_lines()[before:]
                self.assertEqual([(l["script"], l["outcome"]) for l in lines], [(name, "refused")])

    def test_the_register_reference_states_the_columns_and_verdicts_the_script_enforces(self):
        text = (SKILL / "references/register.md").read_text()

        def listed(label):
            m = re.search(rf"^{label}: (.+)$", text, re.M)
            self.assertTrue(m, label)
            return re.findall(r"`([^`]+)`", m.group(1))

        import importlib.util
        spec = importlib.util.spec_from_file_location("register", SCRIPTS / "register.py")
        register = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(register)
        self.assertEqual(listed("Columns"), register.COLUMNS)
        self.assertEqual(listed("Owner verdicts"), register.VERDICTS["owner"])
        self.assertEqual(listed("Agent verdicts"), register.VERDICTS["agent"])
        self.assertEqual(set(listed("Needs attention, owner")), register.ATTENTION["owner"])
        self.assertEqual(set(listed("Needs attention, agent")), register.ATTENTION["agent"])
        self.assertEqual(listed("Caught by"), register.CAUGHT_BY)

    def test_scripts_write_only_into_the_folder_they_are_given_and_the_log(self):
        sandbox = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        work, out = sandbox / "work", sandbox / "out"
        work.mkdir()
        record = support.session_record(sandbox / "record.jsonl")
        ledger = support.fake_executable(sandbox / "fake-ledger", joinfix.FAKE_LEDGER)
        d = reg.make()
        steps = [
            ("cut_window.py", [record, out / "chunks", "--hours", "2", "--end", "2030-01-01T12:00Z"]),
            ("ledger_join.py", ["dump", out / "ledger", "--ledger", ledger]),
            ("ledger_join.py", ["join", "--statements", out / "chunks/STATEMENTS.jsonl", "--ledger-dir", out / "ledger", "--out", out]),
            ("count_register.py", [d / "REGISTER.tsv", "--join", out / "JOIN.tsv"]),
        ]
        before = tree(sandbox)
        for script, args in steps:
            r = support.run(script, *args, cwd=work)
            self.assertEqual(r.returncode, 0, r.stderr)
        changed = {k for k, v in tree(sandbox).items() if before.get(k) != v}
        self.assertTrue(all(k.startswith("out/") for k in changed), changed)
        self.assertEqual(os.listdir(work), [])


if __name__ == "__main__":
    unittest.main()

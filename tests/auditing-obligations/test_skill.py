"""The skill folder as a caller meets it: a valid SKILL.md whose links all resolve, scripts that print help and refuse with exit 2 and a log line, a reference that says
what the scripts enforce, no ledger left in the scripts, and the whole path (adapt, merge, shard, probe, check) run once on made-up inputs.

Run: python3 tests/auditing-obligations/test_skill.py
"""
import support  # first: keeps the run out of the real log
import importlib.util
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

import obligfix as fx

SKILL, SCRIPTS = support.SKILL, support.SCRIPTS
MD = support.source("SKILL.md").read_text()
CLI = sorted(p.name for p in SCRIPTS.glob("*.py") if '__name__ == "__main__"' in p.read_text())
FIX = Path(__file__).resolve().parent / "fixtures" / "inputs"


def links():
    return re.findall(r"\]\(([^)#]+)\)", MD)


def tree(root):
    return {str(p.relative_to(root)): p.stat().st_mtime_ns for p in Path(root).rglob("*") if p.is_file()}


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPTS))
    spec.loader.exec_module(mod)
    return mod


class SkillFolderTest(unittest.TestCase):
    def test_skill_md_is_valid_and_every_link_resolves_and_every_reference_and_cli_script_is_linked(self):
        front = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", MD)
        self.assertTrue(front)
        name, description = front.groups()
        self.assertEqual(name, SKILL.name)
        self.assertEqual(name, "auditing-obligations")
        self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertTrue(description.startswith("Use when") and len(description) <= 1024)
        self.assertLess(len(MD.splitlines()), 500)
        linked = set(links())
        for target in linked:
            self.assertTrue(support.source(target).is_file(), target)
        shipped = {f"references/{p.name}".removesuffix(".tmpl") for p in (SKILL / "references").iterdir()} | {f"scripts/{n}" for n in CLI}
        self.assertEqual(shipped - linked, set())
        self.assertEqual(CLI, ["adapt_inputs.py", "check_coverage.py", "cut_window.py", "merge_obligations.py", "shard_obligations.py", "standing.py"])

    def test_the_personal_text_names_every_reviewer_and_blocks_on_no_note(self):
        """The work computer keeps the two-reader text, so each place that differs is a template branch."""
        personal = "".join(re.sub(r'{{ if eq \.profile "personal" -?}}(.*?){{-? else -?}}.*?{{-? end }}', r"\1", support.source(name).read_text(), flags=re.S)
                           for name in ("SKILL.md", "references/checks.md", "references/repair.md"))
        self.assertNotIn("{{", personal)
        self.assertIn("Every configured reviewer returns findings to you", personal)
        self.assertIn("correct the report by cutting or correcting the sentence; add one only if the reader needs something that is missing.", personal)
        self.assertNotRegex(personal, r"(?i)two (independent|read-only)|both (readers|reviewers|sets)|resolve all findings|addresses findings")

    def test_work_audit_has_no_board_client_or_board_verdict(self):
        template = support.source("scripts/standing.py").read_text()
        work = re.sub(r'{{ if eq \.profile "personal" }}(.*?)(?:{{ else }}(.*?))?{{ end }}', r"\2", template, flags=re.S)
        self.assertNotIn("{{", work)
        compile(work, "standing.py", "exec")
        for needle in ("plane-item", "On the board:"):
            self.assertFalse(needle in work, needle)
            self.assertIn(needle, (SCRIPTS / "standing.py").read_text())

    def test_the_standing_check_asks_one_question_and_a_green_test_does_not_answer_it(self):
        def text(profile):
            branch = r"\1" if profile == "personal" else r"\2"
            md = re.sub(r'{{-? if eq \.profile "personal" -?}}(.*?){{-? else -?}}(.*?){{-? end }}', branch, MD, flags=re.S)
            return md.split("## Standing audits", 1)[1]
        personal, work = text("personal"), text("work")
        self.assertIn("> For every row ask one thing: is it answered, live, or on the board? One yes is `DONE`. A passed test, a green check or a merge is none of the three.", personal)
        self.assertIn("an open item of the AGENT project in Plane", personal)
        self.assertIn("a copy of a GitHub issue does not count", personal)
        self.assertIn("> For every row ask one thing: is it answered or live? One yes is `DONE`. A passed test, a green check or a merge is neither.", work)
        self.assertNotRegex(work, r"on the board|plane-item|AGENT")
        for each in (personal, work):
            self.assertIn("`end` is the time of the run", each)
            self.assertRegex(each, "`GATED` when somebody is still working (on it at this moment|at this moment on every part that is missing)")
            self.assertIn("write no script of your own that joins", each)

    def test_an_explanation_does_not_answer_a_complaint_and_a_study_of_the_subject_does_not_hold_it(self):
        """A request was lost because the reasons he was given counted as the answer, and an item that studied the subject as its place on the board."""
        personal = MD.split("**The question.**", 1)[1].split("{{ else }}", 1)[0]
        self.assertIn("has only two ways to a yes, unless the owner took it back: an open item that quotes it and whose \"Finished when\" covers it, or live. Reasons, figures or a plan are no answer to it.", personal)
        self.assertIn("With no yes, a complaint is `PARTIAL` or `DROPPED`, never `GATED`", personal)
        self.assertIn("one that leaves a part out, only studies the subject, or holds another request about it, is no yes.", personal)
        self.assertIn("a study of the subject is neither", personal)

    def test_the_requests_are_the_owners_and_what_was_promised_to_them(self):
        """One hour gave 101 rows, most of them plans and explanations from the answers."""
        rule = MD.split("**What is a request.**", 1)[1].split("**The question.**", 1)[0]
        self.assertIn("The rows are what the owner asked for and what was promised to the owner. Nothing else in the file is a row.", rule)
        self.assertIn("one row, `promise`, for each thing the writer says they will still do for the owner or tell them", rule)
        self.assertIn("No row for the rest of an answer: explanations, results, plans", rule)

    def test_an_item_holds_a_request_only_as_far_as_its_finish_line_covers_it(self):
        """A request for several things was lost, because an item quoted all of it and was finished when one of them was done."""
        personal = MD.split("**The question.**", 1)[1].split("{{ else }}", 1)[0]
        self.assertIn("One thing missing in an item that quotes them: `PARTIAL`", personal)
        self.assertIn("Words that ask to do, try or change something are not answered by telling", personal)
        self.assertIn("when a completed one is about the same subject, name it in the evidence, so that it can be opened again", personal)

    def test_a_finished_result_counts_only_when_it_was_named_to_the_owner(self):
        """Four trials were finished and on a page; the answer in chat named two, and an open item held the whole request."""
        personal = MD.split("**The question.**", 1)[1].split("{{ else }}", 1)[0]
        self.assertIn("Then find for each one the sentence in an answer to the owner that says what came out of it; a few words are enough.", personal)
        self.assertIn("A page is not an answer to the owner: a link, a sentence on what a page is about, or a plan to do it later tells nothing of what came out.", personal)
        self.assertIn("A list, an opinion, advice, a plan or a look that found nothing new is neither", personal)
        example = re.search(r"such as `(On the board: [^`]+)`", personal).group(1)
        self.assertEqual(load("standing").COVERED_BY.match(example).group(1), "AGENT-12, AGENT-15", "the ledger finds the items in the evidence that the question asks for")

    def test_a_request_that_stands_on_the_board_is_not_raised_because_its_work_is_not_finished(self):
        personal = MD.split("**The question.**", 1)[1].split("{{ else }}", 1)[0]
        self.assertIn("stop at the first yes. The row is then `DONE`, also when the work has not begun or is not finished.", personal)

    def test_the_old_skill_is_gone_and_no_script_or_reference_depends_on_the_retired_ledger(self):
        self.assertFalse((SKILL.parent / "auditing-dropped-asks").exists())
        for p in list(SCRIPTS.rglob("*.py")) + list((SKILL / "references").iterdir()) + [support.source("SKILL.md")]:
            text = p.read_text()
            self.assertNotRegex(text, r"ledger_join|ledger_dump|\bledger (decide|open|owe|list)\b", p.name)
            self.assertNotIn("auditing-dropped-asks", text, p.name)
        for name in ("cut_window.py", "authors.py"):
            self.assertNotIn("ledger", (SCRIPTS / name).read_text().lower(), name)

    def test_sources_the_reference_names_every_kind_the_code_reads_and_skill_md_links_it(self):
        sys.path.insert(0, str(SCRIPTS))
        import readers
        sources = (SKILL / "references/sources.md").read_text()
        self.assertIn("references/sources.md", links())
        rows = {m.group(1): m.group(0) for m in re.finditer(r"^\| `(\w+)` \|.*$", sources, re.M)}
        self.assertEqual(sorted(rows), sorted(readers.KINDS))
        for kind, row in rows.items():
            cells = [c.strip() for c in row.strip("|").split("|")]
            self.assertEqual(len(cells), 4, kind)
            self.assertTrue(all(cells), kind)
            self.assertRegex(cells[3], r"^(fixture only|real sessions)", kind)
        for word in ("T3", "t3 thread show", "t3_thread_read", "--whole-session", "REFUSED.tsv"):
            self.assertIn(word, sources + MD)

    def test_modules_every_reader_module_is_in_the_registry_and_every_adapter_is_in_inputs_md(self):
        sys.path.insert(0, str(SCRIPTS))
        import adapters
        import readers
        stems = {p.stem for p in (SCRIPTS / "readers").glob("*.py")}
        self.assertEqual(stems - {"__init__", "shape"}, set(readers.KINDS))
        self.assertEqual({p.stem for p in (SCRIPTS / "adapters").glob("*.py")} - {"__init__"}, set(adapters.ADAPTERS))
        inputs = (SKILL / "references/inputs.md").read_text()
        rows = {m.group(1): m.group(0) for m in re.finditer(r"^\| `(\w+)` \|.*$", inputs, re.M)}
        self.assertEqual(sorted(rows), sorted(adapters.ADAPTERS))
        for kind, row in rows.items():
            self.assertRegex(row, r"(fixture|real)", kind)  # each says what it was proven on

    def test_every_cli_script_prints_help_with_its_exit_codes_and_refuses_no_arguments_with_exit_2_and_a_log_line(self):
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

    def test_the_obligations_reference_states_the_columns_types_and_verdicts_the_script_enforces(self):
        text = (SKILL / "references/obligations.md").read_text()

        def listed(label):
            m = re.search(rf"^{label}: (.+)$", text, re.M)
            self.assertTrue(m, label)
            return re.findall(r"`([^`]+)`", m.group(1))

        mod = load("obligations")
        self.assertEqual(listed("Columns"), mod.COLUMNS)
        self.assertEqual(mod.COLUMNS, fx.COLUMNS)
        self.assertEqual(mod.VERDICT_COLUMNS, fx.VERDICT_COLUMNS)
        for t in mod.TYPES + mod.VERDICTS:
            self.assertIn(f"`{t}`", text)
        self.assertEqual(re.findall(r"^- `verdict`: (.+)$", text, re.M)[0].split(".")[0].replace("`", "").split(", "), mod.VERDICTS)
        self.assertEqual(re.search(r"`Counts: (.+?)`", text).group(1), "total=N DONE=a PARTIAL=b GATED=c DROPPED=d UNVERIFIED=e")
        self.assertEqual(mod.count_line(7, {v: 1 for v in mod.VERDICTS}), "Counts: total=7 DONE=1 PARTIAL=1 GATED=1 DROPPED=1 UNVERIFIED=1")
        # the register names no domain: `target` is free text, and no list of categories sits in the script
        self.assertFalse(hasattr(mod, "TARGETS") or hasattr(mod, "CATEGORIES"))
        self.assertNotRegex((SCRIPTS / "obligations.py").read_text().split('"""', 2)[2], r"\b(repo|host|pod|artifact)\b")

    def test_the_whole_path_runs_on_made_up_inputs_and_writes_only_into_the_folder_it_is_given(self):
        sandbox = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        work, out = sandbox / "work", sandbox / "out"
        work.mkdir()
        record = support.session_record(sandbox / "record.jsonl")
        rows = [fx.ob("O1", "the nightly export job"), fx.ob("O2", "dotfiles PR 1380", "promise"), fx.ob("O3", "the Nightly export job", "expectation", "implicit")]
        verdicts = [fx.verdict("O1", "DONE"), fx.verdict("O2", "GATED", probe="", at="", evidence="waits on review"), fx.verdict("O3", "UNVERIFIED", probe="", at="", evidence="no read access")]
        (sandbox / "extract").mkdir()
        fx.tsv(sandbox / "extract" / "a.tsv", fx.COLUMNS, [[""] + r[1:] for r in rows])
        fx.tsv(sandbox / "VERDICTS.tsv", fx.VERDICT_COLUMNS, verdicts)
        (sandbox / "REPORT.md").write_text(fx.report_for(rows, verdicts))
        steps = [
            ("cut_window.py", [record, out / "cut", "--hours", "2", "--end", "2030-01-01T12:00Z"]),
            ("adapt_inputs.py", [out, "--intent", FIX / "intent.md", "--shartifact", FIX / "shartifact_export.json", "--workitem", FIX / "gh_issue_real.json", "--transcript", out / "cut"]),
            ("merge_obligations.py", [sandbox / "extract" / "a.tsv", "--out", out / "OBLIGATIONS.tsv"]),
            ("shard_obligations.py", [out / "OBLIGATIONS.tsv", "--out", out / "shards"]),
            ("check_coverage.py", [out / "OBLIGATIONS.tsv", sandbox / "VERDICTS.tsv", "--report", sandbox / "REPORT.md", "--shards", out / "shards"]),
        ]
        before = tree(sandbox)
        for script, args in steps:
            r = support.run(script, *args, cwd=work)
            self.assertEqual(r.returncode, 0, (script, r.stdout, r.stderr))
        changed = {k for k, v in tree(sandbox).items() if before.get(k) != v}
        self.assertTrue(all(k.startswith("out/") for k in changed), changed)
        self.assertEqual(os.listdir(work), [])
        self.assertTrue(all(s in {l["script"] for l in support.log_lines()} for s, _ in steps))
        # the merge numbered the rows and the slices grouped the two spellings of one target, so the verdicts above (written for O1..O3) cover the register
        self.assertEqual(len((out / "OBLIGATIONS.tsv").read_text().splitlines()), 4)
        self.assertEqual(len(list((out / "shards").glob("shard-*.tsv"))), 1)


if __name__ == "__main__":
    unittest.main()

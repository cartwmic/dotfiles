"""Step 7b of the general skill: the coverage list. coverage.py reads the lister's facts and the grader's grades, routes each missed fact to the appendix
section that cites its file (else More surfaces, else a new section), keeps it inside the coverage budget and the Part 1 room, and writes the to-do.
Run: python3 tests/deriving-readable-docs/test_coverage.py"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "dot_local/share/agent-harness/canonical/skills/deriving-readable-docs/scripts"
SKILL_DIR = SCRIPTS.parent
sys.path.insert(0, str(HERE.parents[0] / "support"))
sys.path.insert(0, str(SCRIPTS))
sys.dont_write_bytecode = True
import inproc  # noqa: E402
import claims  # noqa: E402
import lint_brief  # noqa: E402


def read(path):
    with open(path) as f:
        return f.read()


def load_json(path):
    with open(path) as f:
        return json.load(f)


def load(name):
    spec = importlib.util.spec_from_file_location(name, str(SCRIPTS / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


coverage = load("coverage")
stamp = load("stamp")

GUIDE = """# Fixture

## Part 1 Plain guide
Plain text about the tool.

## Part 2 Appendix

## A1 Surfaces
The tool runs from `src/a.py:2`. [A1.aaaa]
Input comes from `src/b.py:3`. [A1.bbbb]

## A4 Engine
The limit is five `src/a.py:5`. [A4.cccc]
Reset is at `src/a.py:8`. [A4.dddd]
The engine reads input `src/b.py:1`. [A4.eeee]

## A5 More surfaces
The docs say `docs/readme.md:1`. [A5.ffff]

## A-last Not read
none
"""

FILES = {"src/a.py": "".join("line %d\n" % i for i in range(1, 11)), "src/b.py": "one\ntwo\nthree\n", "src/c.py": "x\ny\nz\n",
         "docs/readme.md": "# Readme\nSee the docs.\nMore.\n"}

FACTS = ("F1 | core | limit | the limit is five | src/a.py:5\n"
         "F2 | detail | run | the engine reads input | src/b.py:1\n"
         "F3 | core | purpose | the docs describe the tool | docs/readme.md:1\n"
         "F4 | detail | flow | the uncited module | src/c.py:1\n")
GRADES = ("F1 | MISSING | -\nF2 | PARTIAL | \"The engine reads input\"\nF3 | COVERED | \"The docs say\"\nF4 | MISSING | -\n")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="coverage-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.state  # runlog writes here, never to the real log
        self.addCleanup(self.restore_state)
        self.repo = os.path.join(self.tmp, "repo")
        for rel, body in FILES.items():
            os.makedirs(os.path.dirname(os.path.join(self.repo, rel)), exist_ok=True)
            with open(os.path.join(self.repo, rel), "w") as f:
                f.write(body)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.write("facts.txt", FACTS)
        self.write("grades.md", GRADES)
        self.write("GUIDE.md", GUIDE)

    def restore_state(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state

    def write(self, name, text, folder=None):
        path = os.path.join(folder or self.work, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def path(self, name):
        return os.path.join(self.work, name)

    def log(self):
        path = os.path.join(self.state, "deriving-readable-docs", "log.jsonl")
        if not os.path.isfile(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f if line.strip()]

    def grade(self, *extra, label="first", facts=None, grades=None, guide=None):
        argv = ["coverage.py", facts or self.path("facts.txt"), grades or self.path("grades.md"), guide or self.path("GUIDE.md"), self.repo,
                "--label", label, "--work", self.work, *extra]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = coverage.main(argv)
        return code, out.getvalue()

    def build_for(self, guide, part1_budget=1000):
        facts = coverage.read_facts(self.path("facts.txt"), self.repo)
        return coverage.build(facts, coverage.read_grades(self.path("grades.md"), facts), guide, self.repo, 1000, part1_budget)

    def todo(self, label="first"):
        with open(self.path("coverage-%s.todo.md" % label)) as f:
            return f.read()


class RowParsingTest(Fixture):
    def facts_of(self, text):
        return coverage.read_facts(self.write("f.txt", text), self.repo)

    def test_a_well_formed_row_gives_id_core_kind_fact_and_cite(self):
        self.assertEqual(self.facts_of(FACTS)[0], ("F1", True, "limit", "the limit is five", "src/a.py:5"))

    def test_a_malformed_row_is_refused(self):
        with self.assertRaisesRegex(coverage.CoverageError, "not a fact row"):
            self.facts_of("F1 core limit the limit is five src/a.py:5\n")

    def test_a_repeated_id_is_refused(self):
        with self.assertRaisesRegex(coverage.CoverageError, "on two rows"):
            self.facts_of(FACTS + "F1 | core | limit | again | src/a.py:5\n")

    def test_a_cite_past_the_end_of_the_file_is_refused(self):
        with self.assertRaisesRegex(coverage.CoverageError, "not a line of the repo"):
            self.facts_of("F1 | core | limit | too far | src/b.py:9\n")

    def test_a_range_is_accepted(self):
        self.assertEqual(self.facts_of("F1 | detail | setting | a span | src/a.py:2-4\n")[0][4], "src/a.py:2-4")


class GroupingTest(Fixture):
    def test_the_section_citing_the_file_most_wins(self):
        by_file = coverage.sections(GUIDE, self.repo)
        self.assertEqual(coverage.suggest("src/a.py:5", by_file, "A5"), "A4")  # A4 cites src/a.py twice, A1 once

    def test_a_tie_goes_to_the_lowest_section_number(self):
        by_file = coverage.sections(GUIDE, self.repo)
        self.assertEqual(coverage.suggest("src/b.py:1", by_file, "A5"), "A1")  # one citation each

    def test_a_file_no_section_cites_goes_to_the_more_surfaces_section(self):
        by_file = coverage.sections(GUIDE, self.repo)
        self.assertEqual(coverage.suggest("src/c.py:1", by_file, coverage.more_key(GUIDE)), "A5")


class UncitedRoutingTest(Fixture):
    def test_with_a_more_surfaces_section_its_number_is_used(self):
        self.assertEqual(coverage.more_key(GUIDE), "A5")
        self.assertIsNone(coverage.section_numbers(GUIDE.replace("## A5 More surfaces", "## A5 Other"))[1])

    def test_with_no_more_surfaces_section_the_next_number_after_the_last_is_used(self):
        guide = GUIDE.replace("## A5 More surfaces", "## A5 Other")
        self.assertEqual(coverage.more_key(guide), "A6")

    def test_the_a_last_heading_is_not_a_number(self):
        guide = "## A1 Surfaces\nx\n## A-last Not read\nnone\n"
        self.assertEqual(coverage.more_key(guide), "A2")

    def test_with_no_numbered_section_the_first_is_A1(self):
        self.assertEqual(coverage.more_key("## A-last Not read\nnone\n"), "A1")

    def test_a_new_section_is_marked_new_and_its_heading_is_the_more_surfaces_one(self):
        guide = GUIDE.replace("## A5 More surfaces", "## A5 Other")
        rec = self.build_for(guide)
        self.assertEqual(rec["more"], "A6")  # the uncited file's fact goes to a new A6
        text = coverage.todo_text("first", {**rec, "guide": guide})
        self.assertIn("## A6 More surfaces (new)\nBudget: 25 words\nFiles: src/c.py\n", text)
        self.assertNotIn("## A5 More surfaces", text)

    def test_the_sections_sort_by_number_so_a_two_digit_section_does_not_crash(self):
        guide = GUIDE.replace("## A5 More surfaces", "## A10 More surfaces")
        rec = self.build_for(guide)
        text = coverage.todo_text("first", {**rec, "guide": guide})
        self.assertEqual(rec["more"], "A10")
        self.assertLess(text.index("## A4\n"), text.index("## A10 More surfaces"))


class BudgetAndLayoutTest(Fixture):
    def test_each_section_budget_is_25_words_for_each_kept_fact(self):
        self.assertEqual(self.grade("--budget", "1000", "--part1-budget", "1000")[0], 0)
        text = self.todo()
        # F2 is PARTIAL and its quote sits in A4's line [A4.eeee], so it is routed there (not to A1): A4 keeps F1 and F2
        self.assertIn("## A4\nBudget: 50 words", text)
        self.assertIn("## A5 More surfaces\nBudget: 25 words", text)
        self.assertNotIn("## A1\n", text)

    def test_core_facts_are_kept_first_and_the_rest_go_over_budget(self):
        self.grade("--budget", "25", "--part1-budget", "1000")
        text = self.todo()
        kept = text.split("## Over budget (not added)")[0]
        self.assertIn("- F1 MISSING core", kept)
        self.assertIn("## Over budget (not added)", text)
        self.assertIn("- F2 PARTIAL detail", text.split("## Over budget (not added)")[1])
        self.assertIn("- F4 MISSING detail", text.split("## Over budget (not added)")[1])

    def test_a_budget_of_500_keeps_every_fact_that_fits(self):
        self.assertEqual(self.grade("--budget", "500", "--part1-budget", "500")[0], 0)
        self.assertNotIn("## Over budget", self.todo())
        record = load_json(self.path("coverage-first.json"))
        self.assertEqual((record["budget"], record["part1_budget"], record["todo"], record["over_budget"]), (500, 500, 3, 0))

    def test_the_section_budget_and_files_lines_count_only_kept_facts(self):
        self.grade("--budget", "50", "--part1-budget", "1000")  # two facts fit: F1 (core), then F2; F4 is over
        text = self.todo()
        self.assertIn("## A4\nBudget: 50 words", text)  # F1 and F2 (routed to A4 by its quote), so 50 words
        self.assertNotIn("## A5 More surfaces\nBudget:", text)
        self.assertIn("- F4 MISSING detail", text.split("## Over budget (not added)")[1])

    def test_the_to_do_section_layout_is_read_by_lint_brief_as_its_cited_files_only(self):
        self.grade("--budget", "1000", "--part1-budget", "1000")
        text = self.todo()
        sections = re.split(r"(?m)^(?=## )", text)
        seen = 0
        for part in sections:
            if "Files:" not in part:
                continue
            seen += 1
            listed = [p for _, p in lint_brief.listed_paths(part)]
            cited = sorted({m.group(1) for m in re.finditer(r"code: `([^`:]+):\d+", part)})
            self.assertEqual(sorted(set(listed)), cited, part[:200])
        self.assertGreaterEqual(seen, 2)

    def test_bad_budget_values_are_usage_errors(self):
        for bad in (["--budget", "0"], ["--budget", "x"], ["--part1-budget", "-1"], ["--budget"]):
            self.assertEqual(self.grade(*bad)[0], 2, bad)

    def test_a_core_fact_with_no_room_is_marked_appendix_only(self):
        rec = self.build_for(GUIDE, part1_budget=3)  # Part 1 already has more words than 3: no room
        self.assertEqual((rec["part1_cap"], rec["part1_candidates"]), (0, 0))
        part1 = coverage.todo_text("first", {**rec, "guide": GUIDE}).split("## Part 1 (core facts)")[1]
        self.assertIn("- F1 | the limit is five | appendix only", part1)

    def test_core_facts_get_a_part_1_sentence_only_up_to_the_cap(self):
        words = self.build_for(GUIDE)["part1_words"]
        rec = self.build_for(GUIDE, part1_budget=words + 18)  # room for exactly one 18-word sentence
        self.assertEqual((rec["part1_room"], rec["part1_cap"], rec["part1_candidates"]), (18, 1, 1))
        part1 = coverage.todo_text("first", {**rec, "guide": GUIDE}).split("## Part 1 (core facts)")[1]
        self.assertIn("- F1 | the limit is five\n", part1)

    def test_the_cap_is_zero_with_negative_room_and_not_a_negative_slice(self):
        rec = self.build_for(GUIDE, part1_budget=1)
        self.assertEqual((rec["part1_room"] < 0, rec["part1_cap"], rec["part1_candidates"]), (True, 0, 0))


class ReasonedRefusalTest(Fixture):
    def test_a_repeated_label_is_refused_and_the_earlier_record_is_kept(self):
        self.assertEqual(self.grade()[0], 0)
        before = read(self.path("coverage-first.json"))
        self.assertEqual(self.grade()[0], 1)
        self.assertEqual(read(self.path("coverage-first.json")), before)
        self.assertEqual(self.log()[-1]["outcome"], "refused")

    def test_a_grader_that_skips_a_fact_is_refused(self):
        grades = self.write("short.md", "F1 | MISSING | -\n")
        code, _ = self.grade(grades=grades)
        self.assertEqual(code, 1)
        self.assertIn("has no row for", self.log()[-1]["reason"])


class RunlogTest(Fixture):
    def test_facts_mode_logs_ok_and_refused(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(coverage.main(["coverage.py", "--facts", self.path("facts.txt"), self.repo]), 0)
        bad = self.write("bad.txt", "not a row\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(coverage.main(["coverage.py", "--facts", bad, self.repo]), 1)
        actions = [(r["action"], r["outcome"]) for r in self.log()]
        self.assertEqual(actions, [("coverage-facts", "ok"), ("coverage-facts", "refused")])
        self.assertEqual(self.log()[0]["facts"], 4)

    def test_grading_logs_ok_with_the_counts(self):
        self.grade()
        row = self.log()[-1]
        self.assertEqual((row["action"], row["outcome"], row["facts"], row["covered"], row["partial"], row["missing"]), ("coverage", "ok", 4, 1, 1, 2))
        self.assertEqual((row["todo"], row["over_budget"]), (3, 0))

    def test_a_min_that_is_not_met_logs_failed_and_exits_1(self):
        self.assertEqual(self.grade("--min", "90")[0], 1)
        row = self.log()[-1]
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "below --min"))

    def test_a_label_already_recorded_logs_refused_with_the_reason(self):
        self.grade()
        self.grade()
        self.assertIn("already recorded", self.log()[-1]["reason"])


class MainTest(Fixture):
    def test_a_grade_run_exits_0_and_prints_one_line(self):
        code, out = self.grade()
        self.assertEqual(code, 0)
        self.assertIn("first: 4 facts, covered 1, partial 1, missing 2", out)

    def test_bad_usage_exits_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(coverage.main(["coverage.py", "a", "b"]), 2)

    def test_a_label_other_than_first_or_final_is_refused_with_usage(self):
        for label in ("repair", "x"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(coverage.main(["coverage.py", self.path("facts.txt"), self.path("grades.md"), self.path("GUIDE.md"), self.repo,
                                                "--label", label, "--work", self.work]), 2)
            self.assertIn("usage:", err.getvalue())
            self.assertEqual((self.log()[-1]["action"], self.log()[-1]["outcome"], self.log()[-1]["reason"]), ("coverage", "refused", "bad label"))

    def test_final_is_an_accepted_label(self):
        self.assertEqual(self.grade(label="final")[0], 0)
        self.assertTrue(os.path.isfile(self.path("coverage-final.json")))

    def test_help_and_dash_h_print_the_usage_and_exit_0_without_repair_or_A3(self):
        for flag in ("--help", "-h"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(coverage.main(["coverage.py", flag]), 0)
            text = out.getvalue()
            self.assertIn("usage:", text)
            self.assertNotIn("repair", text)
            self.assertNotRegex(text, r"\bA3\b")

    def test_the_module_docstring_has_no_repair_and_no_A3_fallback(self):
        self.assertNotIn("repair", coverage.__doc__)
        self.assertNotRegex(coverage.__doc__, r"\bA3\b")


class VerifyTest(Fixture):
    def test_a_covered_or_partial_row_with_no_quote_counts_as_missing(self):
        for state in ("COVERED", "PARTIAL"):
            grade_state, _, _, why = self.verified({"F1": (state, "-")})["F1"]
            self.assertEqual(grade_state, "MISSING")
            self.assertIn("no quote", why)

    def test_a_quote_that_is_not_in_the_guide_counts_as_missing(self):
        state, quote, _, why = self.verified({"F1": ("PARTIAL", "A line the guide never wrote")})["F1"]
        self.assertEqual(state, "MISSING")
        self.assertIn("not in the guide", why)

    def test_a_quote_that_skips_a_citation_inside_the_guide_line_still_matches(self):
        guide = "## A4 Engine\nThe limit `src/a.py:5` is five. [A4.cccc]\n"
        state, _, _, why = coverage.verify({"F1": ("PARTIAL", "The limit is five.")}, guide)["F1"]
        self.assertEqual((state, why), ("PARTIAL", ""))

    def test_a_grade_note_after_the_closing_quote_is_not_part_of_the_quote(self):
        grades = self.write("noted.md", 'F1 | PARTIAL | "The limit is five" (the value differs: 60)\nF2 | MISSING | -\nF3 | MISSING | -\nF4 | MISSING | -\n')
        self.assertEqual(coverage.read_grades(grades, coverage.read_facts(self.path("facts.txt"), self.repo))["F1"], ("PARTIAL", "The limit is five"))

    def verified(self, grades):
        return coverage.verify(grades, GUIDE)


class UsageTest(Fixture):
    def test_facts_mode_with_the_wrong_arguments_is_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(coverage.main(["coverage.py", "--facts", self.path("facts.txt")]), 2)

    def test_running_the_script_as_a_program_prints_its_help(self):
        result = inproc.run(str(SCRIPTS / "coverage.py"), "--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("usage:", result.stdout)


class AvoidTest(unittest.TestCase):
    TEXT = "## A4 Engine\nThe limit is five `src/a.py:5`.\nReset is at `src/a.py:8`.\n"

    def test_a_forced_collision_gives_a_different_id(self):
        plain, _ = claims.stamp_text(self.TEXT)
        first = re.search(r"\[A4\.\w+\]", plain.split("\n")[1]).group(0)
        forced, _ = claims.stamp_text(self.TEXT, avoid={first})
        self.assertNotIn(first, forced)
        self.assertRegex(forced, r"\[A4\.\w+\]")

    def test_no_new_id_is_one_in_avoid(self):
        avoid = {"[A4.0000]", "[A4.1111]", "[A4.2222]"}
        new, stamped = claims.stamp_text(self.TEXT, avoid=avoid)
        self.assertEqual(stamped, 2)
        for tag in avoid:
            self.assertNotIn(tag, new)

    def test_with_no_avoid_the_output_is_the_same_as_before(self):
        self.assertEqual(claims.stamp_text(self.TEXT), claims.stamp_text(self.TEXT, ()))


class StampAvoidFileTest(Fixture):
    def setUp(self):
        super().setUp()
        self.a4 = self.write("A4.md", "## A4 Engine\nThe limit is five `src/a.py:5`. [A4.cccc]\nReset is at `src/a.py:8`. [A4.dddd]\n")
        self.cov = self.write("cov-A4.md", "## A4 Engine\nThe limit is five `src/a.py:5`, and a changed line. [A4.cccc]\nA new line about input `src/b.py:1`.\n")

    def stamp(self, *args):
        return inproc.run(str(SCRIPTS / "stamp.py"), *args)

    def test_a_partial_line_keeps_its_id_and_a_new_line_gets_one_not_in_A4(self):
        self.assertEqual(self.stamp("--avoid", self.a4, self.cov).returncode, 0)
        cov = read(self.cov)
        self.assertIn("changed line. [A4.cccc]", cov)
        new = re.findall(r"\[A4\.\w+\]", cov.split("\n")[2])
        self.assertEqual(len(new), 1)
        self.assertNotIn(new[0], read(self.a4))

    def test_the_merged_section_has_no_duplicate_id_and_stamp_finds_nothing_to_stamp(self):
        self.stamp("--avoid", self.a4, self.cov)
        partial = read(self.cov).split("\n")
        merged = read(self.a4).split("\n")
        merged = [partial[0]] + [partial[1] if "[A4.cccc]" in l else l for l in merged[1:] if l] + [partial[2]]
        text = "\n".join(merged) + "\n"
        self.assertEqual(claims.appendix_problems(text, self.repo), ([], []))
        self.write("merged.md", text)
        out = self.stamp(os.path.join(self.work, "merged.md"))
        self.assertIn("0 lines stamped", out.stdout)

    def test_a_missing_avoid_file_is_bad_usage(self):
        self.assertEqual(self.stamp("--avoid", os.path.join(self.work, "nope.md"), self.cov).returncode, 2)
        self.assertEqual(self.stamp("--avoid").returncode, 2)


GUARD_REPO = "def write(data):\n    if len(data) > 100:\n        return 0\n    return store(data)\n\n\ndef limit():\n    return 100\n"
GUARD_A4 = "## A4 Storage\n\nA write is kept as is. `src/store.py:4` [A4.aaaa]\nThe limit is 100. `src/store.py:7-8` [A4.bbbb]\n"
GUARD_COV = ("## A4 Storage\n\nThe limit is 100, and `limit()` returns it. `src/store.py:7-8` [A4.bbbb]\n"
             "#### @after A4.aaaa\n"
             "A write over 100 bytes returns 0 and is not kept. `src/store.py:2-4`\n")
GUARD_AUDIT = ('3 | assert: src/store.py:8 "return 100" | exits: none listed | callers: none found | found: nothing | result: HOLDS\n'
               '5 | assert: src/store.py:3 "return 0" | exits: src/store.py:2 off the path: data is 100 bytes or less | callers: none found | found: nothing | result: HOLDS\n')
GUARD_EVIDENCE = ('`src/store.py:8` | "return 100" | the limit value\n`src/store.py:3` | "return 0" | the size exit\n'
                  '`src/store.py:2` | "if len(data) > 100:" | the size test\n`src/store.py:4` | "return store(data)" | the kept path\n')


class GuardFlowTest(unittest.TestCase):
    """Step 7b's writer path: a coverage line whose cited code has an early exit above it is stamped before the audit (stamp.py --avoid), its guard is
    marked with that line's id, the --audit passes, and after the merge the same sheet still passes guard_fails on A4.md."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = os.path.join(self.tmp.name, "state")  # runlog writes here, never to the real log
        self.addCleanup(self.restore_state)
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src/store.py").write_text(GUARD_REPO)
        self.folder = root / "work"
        (self.folder / "cov-A4").mkdir(parents=True)
        self.a4 = self.folder / "A4.md"
        self.a4.write_text(GUARD_A4)
        self.cov = self.folder / "cov-A4.md"
        self.cov.write_text(GUARD_COV)

    def restore_state(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state

    def script(self, name, *args):
        return inproc.run(str(SCRIPTS / name), *args)

    def test_the_marked_guard_passes_the_audit_and_still_passes_on_the_merged_section(self):
        stamped = self.script("stamp.py", "--avoid", str(self.a4), str(self.cov))
        self.assertEqual(stamped.returncode, 0, stamped.stdout)
        cov_lines = read(self.cov).split("\n")
        new_id = re.search(r"\[A4\.\w+\]", cov_lines[4]).group(0)  # the MISSING line: its marker is line 4, the line itself line 5
        self.assertNotIn(new_id, read(self.a4))  # an id the section does not use: the audit can rely on it
        sheet = self.script("check_citations.py", str(self.cov), str(self.repo), "--guards")
        self.assertEqual(sheet.returncode, 0, sheet.stdout)
        marked = re.sub(r"(?m)^(guard \|.*\|\s*covered:)\s*$", lambda m: m.group(1) + " " + new_id, sheet.stdout)
        self.assertEqual(marked.count("covered: " + new_id), 1, marked)
        guards = self.folder / "cov-A4" / "guards.md"
        guards.write_text(marked)
        (self.folder / "cov-A4" / "audit.md").write_text(GUARD_AUDIT)
        (self.folder / "cov-A4" / "evidence.md").write_text(GUARD_EVIDENCE)
        (self.folder / "cov-A4" / "choice.md").write_text("- the limit of 100 bytes and the early return above the cited code\n")
        audit = self.script("check_citations.py", str(self.cov), str(self.repo), "--max-words", "100", "--max-sentence-words", "18",
                            "--audit", str(self.folder / "cov-A4" / "audit.md"))
        self.assertEqual(audit.returncode, 0, audit.stdout)
        # the real merge: the new line goes after its anchor aaaa, the PARTIAL bbbb line is edited in place, the marker and the heading are not kept
        todo = self.folder / "coverage-first.json"
        todo.write_text(json.dumps({"rows": [
            {"id": "F1", "kept": True, "section": "A4", "op": "new", "anchor": "A4.aaaa", "state": "MISSING"},
            {"id": "F2", "kept": True, "section": "A4", "op": "edit", "anchor": "A4.bbbb", "state": "PARTIAL"}]}))
        merge = self.script("coverage.py", "--merge", str(self.a4), str(self.cov), "--todo", str(todo), "--repo", str(self.repo))
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        merged = read(self.a4)
        lines = merged.split("\n")
        self.assertEqual(lines[2:5], [a4_line for a4_line in ("A write is kept as is. `src/store.py:4` [A4.aaaa]", cov_lines[4], cov_lines[2])])
        self.assertNotIn("@after", merged)
        self.assertEqual(self.script("stamp.py", str(self.a4)).stdout.count("0 lines stamped"), 1)
        self.assertEqual(claims.appendix_problems(merged, str(self.repo)), ([], []))
        check_citations = load("check_citations")
        self.assertEqual(check_citations.guard_fails(merged, os.path.realpath(self.repo), read(guards), str(guards)), [])


class GatheredRoutingTest(Fixture):
    """assemble.py gathers the table rows of every section file into sections of their own, numbered after the last file. Table rows carry no id and are
    not appendix lines, so the gathered rows never steer a fact, and the gathered section's number is never a route."""
    GATHERED = """# Fixture

## Part 1 Plain guide
Plain text about the tool.

## Part 2 Appendix

## A1 Surfaces
The tool runs from `src/a.py:2`. [A1.aaaa]

## A4 Engine
The engine reads input `src/b.py:1`. [A4.eeee]
The sync interval is 30. `src/net.py:5` [A4.dd01]

## A5 Defaults and limits

| Setting or behaviour | Value | Unit | Cited |
|---|---|---|---|
| retry count | 3 | times | `src/net.py:7` [A4.dd02] |
| note size | 1 | MB | `src/net.py:9` [A3.dd03] |

## A-last Not read
none
"""

    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.repo, "src"), exist_ok=True)
        with open(os.path.join(self.repo, "src/net.py"), "w") as f:
            f.write("".join("net %d\n" % i for i in range(1, 12)))

    def test_the_gathered_rows_do_not_count_toward_a_section(self):
        by_file = coverage.sections(self.GATHERED, self.repo)
        self.assertEqual(by_file["src/net.py"], {"4": 1})  # the prose line in A4 only; the two table rows citing net.py add nothing
        self.assertNotIn("5", by_file["src/net.py"])
        self.assertEqual(coverage.suggest("src/net.py:11", by_file, coverage.more_key(self.GATHERED)), "A4")

    def test_a_file_no_section_cites_is_not_routed_to_the_gathered_number(self):
        self.assertEqual(coverage.more_key(self.GATHERED), "A6")  # A5 is taken by the gathered section, so a new section is A6
        self.assertEqual(coverage.suggest("src/c.py:1", coverage.sections(self.GATHERED, self.repo), "A6"), "A6")

    def test_the_to_do_names_only_the_sections_that_cite_the_file(self):
        self.write("facts-net.txt", "F1 | core | limit | the sync interval is 30 | src/net.py:5\nF2 | detail | limit | the note size is 1 | src/net.py:9\n")
        self.write("grades-net.md", "F1 | MISSING | -\nF2 | MISSING | -\n")
        facts = coverage.read_facts(self.path("facts-net.txt"), self.repo)
        rec = coverage.build(facts, coverage.read_grades(self.path("grades-net.md"), facts), self.GATHERED, self.repo)
        self.assertEqual({r["section"] for r in rec["rows"]}, {"A4"})


class OverBudgetCoreTest(Fixture):
    """A core fact the budget drops is under Over budget, and it is not in the Part 1 list at all: only kept core facts get a Part 1 sentence."""

    def test_an_over_budget_core_fact_is_absent_from_the_part_1_list(self):
        grades = self.write("grades-two-core.md", 'F1 | MISSING | -\nF2 | PARTIAL | "The engine reads input"\nF3 | MISSING | -\nF4 | MISSING | -\n')
        self.assertEqual(self.grade("--budget", "25", "--part1-budget", "1000", grades=grades)[0], 0)
        text = self.todo()
        over = text.split("## Over budget (not added)")[1].split("## Part 1 (core facts)")[0]
        part1 = text.split("## Part 1 (core facts)")[1]
        self.assertIn("- F3 MISSING core", over)
        self.assertNotIn("F3", part1)
        self.assertIn("- F1 | the limit is five", part1)


class SkillWiringTest(unittest.TestCase):
    def test_the_check_brief_file_is_the_one_on_main(self):
        data = (SKILL_DIR / "references/check-brief.md").read_bytes()
        digest = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        self.assertEqual(digest, "3988a5dd9d57008d632d8c81d283b932e2ebcfb1")

    def test_the_lister_and_grader_briefs_are_the_old_climbs_bytes(self):
        self.assertTrue((SKILL_DIR / "references/coverage-lister.md").read_text().startswith("Seat: lister, Opus."))
        self.assertTrue((SKILL_DIR / "references/coverage-grader.md").read_text().startswith("Seat: grader, Opus."))


if __name__ == "__main__":
    unittest.main()

"""page_check.py on made-up pages: each rule fails the page that breaks it, and a good page passes.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_page_check.py'
"""
import support  # first: keeps the run out of the real logs
import json
import unittest

GOOD = """As at 2030-01-02 10:00 UTC, since his message at 2030-01-01 09:00 UTC.

## Needs you
- Nothing

## You should know
- The export now runs first. Details: https://pages.example.test/a/notes.md

## Decided without you
- The report colours stay muted.

## Done
- The export change is merged.

## Running now
- One builder is checking the report job.

## Waiting
- The release waits on a green main.
"""
MESSAGES = [{"id": "S1", "line": 3, "time": "2030-01-01T09:00:00Z", "text": "move the export first"}, {"id": "S2", "line": 9, "time": "2030-01-01T09:30:00Z", "text": "keep the colours muted"}]
OUTCOMES = "S1\tThe export now runs first\nS2\tthe report colours stay muted\n"


def with_text(old, new):
    return GOOD.replace(old, new)


# name, page, outcomes file text, expected exit, the problem kind that must be named
CASES = [
    ("a good page", GOOD, OUTCOMES, 0, None),
    ("over 700 words", with_text("- Nothing", "- " + "one two three four five six seven eight nine ten. " * 71), OUTCOMES, 1, "words"),
    ("a backtick", with_text("- Nothing", "- Run `this`."), OUTCOMES, 1, "backtick"),
    ("a file name", with_text("- Nothing", "- See plan.md for it."), OUTCOMES, 1, "file name"),
    ("a missing section", with_text("## Waiting\n- The release waits on a green main.\n", ""), OUTCOMES, 1, "sections"),
    ("sections out of order", with_text("## Done", "## Running now").replace("## Running now\n- One builder", "## Done\n- One builder"), OUTCOMES, 1, "sections"),
    ("a sentence over 30 words", with_text("- Nothing", "- " + "long " * 31 + "end."), OUTCOMES, 1, "sentence"),
    ("a message with no outcome", GOOD, "S1\tThe export now runs first\n", 1, "outcome: message S2"),
    ("words for an outcome that are not on the page", GOOD, "S1\tThe export now runs first\nS2\tthe colours were repainted\n", 1, "outcome: the words given for message S2"),
]


class PageCheckTest(unittest.TestCase):
    def test_each_rule_fails_the_page_that_breaks_it_and_a_good_page_passes(self):
        work = support.scratch_dir()
        (work / "messages.jsonl").write_text("".join(json.dumps(m) + "\n" for m in MESSAGES))
        for name, page, outcomes, code, kind in CASES:
            with self.subTest(name):
                (work / "page.md").write_text(page)
                (work / "outcomes.tsv").write_text(outcomes)
                r = support.run("page_check.py", work / "page.md", "--messages", work / "messages.jsonl", "--outcomes", work / "outcomes.tsv")
                self.assertEqual(r.returncode, code, r.stdout)
                fails = [l for l in r.stdout.splitlines() if l.startswith("FAIL")]
                self.assertEqual(len(fails), 0 if kind is None else 1, r.stdout)
                if kind:
                    self.assertTrue(fails[0].startswith("FAIL " + kind), fails)

    def test_the_outcome_check_needs_both_files_or_neither(self):
        work = support.scratch_dir()
        (work / "page.md").write_text(GOOD)
        (work / "messages.jsonl").write_text("")
        self.assertEqual(support.run("page_check.py", work / "page.md").returncode, 0)
        self.assertEqual(support.run("page_check.py", work / "page.md", "--messages", work / "messages.jsonl").returncode, 2)


if __name__ == "__main__":
    unittest.main()

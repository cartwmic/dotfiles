"""pick_skills.py as a caller meets it: it picks skills from the list, refuses any that is not vetted, and checks the list file.

Run: python3 -m unittest discover -s tests/running-a-design-trial -p 'test_pick_skills.py'
"""
import support  # first: keeps the run out of the real logs
import json
import unittest

COMMIT = "a" * 40


def row(name, vetted="yes", **extra):
    base = {"name": name, "repository": f"owner/{name}", "path": f"skills/{name}/SKILL.md", "commit": COMMIT,
            "measures": {"read": "2026-01-01", "stars": 5, "installs": None}, "licence": "MIT", "teaches": f"{name} teaches things.",
            "read": ["SKILL.md"], "skip": [f"{name}-script"], "outside_assets": "no", "vetted": vetted, "vetted_on": "2026-01-01", "note": "n"}
    base.update(extra)
    return base


def listing(*rows):
    path = support.scratch_dir() / "skills.json"
    path.write_text(json.dumps({"skills": list(rows)}), encoding="utf-8")
    return path


def pick(*args):
    return support.run("pick_skills.py", *args)


class PickSkillsTest(unittest.TestCase):
    def test_the_shipped_list_is_valid_and_its_first_five_are_usable_as_they_are(self):
        r = pick("--list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreaterEqual(len(r.stdout.splitlines()), 5)
        r = pick("--count", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("   repository: "), 5)

    def test_count_takes_the_first_rows_in_the_lists_order_and_prints_what_a_trial_needs_for_each(self):
        path = listing(row("alpha", ref="main", skill_name="alpha-real"), row("beta"), row("gamma"))
        r = pick("--count", "2", "--file", path)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(r.stdout.index("1. alpha"), r.stdout.index("2. beta"))
        self.assertNotIn("gamma", r.stdout)
        for text in (f"owner/alpha (branch main) at {COMMIT}", "skill file: skills/alpha/SKILL.md", "designer reads: SKILL.md",
                     "designer runs none of: alpha-script", "stars 5", "(read 2026-01-01)", "skill name alpha-real"):
            self.assertIn(text, r.stdout)
        self.assertNotIn("installs", r.stdout)

    def test_named_skills_come_out_in_the_order_the_caller_gave(self):
        path = listing(row("alpha"), row("beta"), row("gamma"))
        r = pick("--skill", "gamma", "--skill", "alpha", "--file", path)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(r.stdout.index("1. gamma"), r.stdout.index("2. alpha"))
        self.assertNotIn("beta", r.stdout)

    def test_a_skill_that_is_not_vetted_is_refused_by_name_whether_counted_or_named_and_the_refusal_is_logged(self):
        path = listing(row("alpha"), row("beta", vetted="no"), row("gamma"))
        for args in (("--count", "2"), ("--skill", "gamma", "--skill", "beta")):
            with self.subTest(args):
                before = len(support.log_lines())
                r = pick(*args, "--file", path)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertEqual(r.stdout, "")
                self.assertIn("beta", r.stderr)
                line = support.log_lines()[before:][0]
                self.assertEqual((line["outcome"], line["unvetted"]), ("refused", ["beta"]))
        r = pick("--skill", "alpha", "--skill", "gamma", "--file", path)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_asks_that_cannot_be_met_are_refused_and_logged(self):
        path = listing(row("alpha"), row("beta"))
        for name, args in [("nothing asked", ()), ("count zero", ("--count", "0")), ("count past the end", ("--count", "3")),
                           ("unknown skill", ("--skill", "nope"))]:
            with self.subTest(name):
                before = len(support.log_lines())
                r = pick(*args, "--file", path)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertEqual([l["outcome"] for l in support.log_lines()[before:]], ["refused"])

    def test_a_bad_list_file_is_refused_with_the_reason_and_what_it_names(self):
        base = row("alpha")
        no_field = {k: v for k, v in base.items() if k != "teaches"}
        cases = [("a missing field", [no_field], "teaches"), ("a vetted row with a short commit", [row("alpha", commit="abc123")], "commit"),
                 ("the same name twice", [row("alpha"), row("alpha")], "twice"), ("a vetted value that is not yes or no", [row("alpha", vetted="maybe")], "vetted"),
                 ("read as text", [row("alpha", read="SKILL.md")], "read"), ("measures without a date", [row("alpha", measures={"stars": 1})], "measures")]
        for name, rows, word in cases:
            with self.subTest(name):
                r = pick("--list", "--file", listing(*rows))
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn(word, r.stderr)
        broken = support.scratch_dir() / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        self.assertEqual(pick("--list", "--file", broken).returncode, 2)
        self.assertEqual(pick("--list", "--file", support.scratch_dir() / "missing.json").returncode, 2)

    def test_an_unvetted_row_may_have_any_commit_text_but_stays_in_the_listing(self):
        path = listing(row("alpha"), row("beta", vetted="no", commit="not yet pinned"))
        r = pick("--list", "--file", path)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("2. beta  vetted: no", r.stdout)

    def test_a_run_leaves_one_line_with_what_was_chosen(self):
        path = listing(row("alpha"), row("beta"))
        before = len(support.log_lines())
        pick("--skill", "beta", "--file", path)
        line = support.log_lines()[before:][0]
        self.assertEqual((line["action"], line["outcome"], line["chosen"], line["listed"]), ("pick-skills", "ok", ["beta"], 2))


if __name__ == "__main__":
    unittest.main()

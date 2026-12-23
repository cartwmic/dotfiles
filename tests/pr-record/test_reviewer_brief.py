"""The reviewer brief and the findings contract reach both desktop profiles, and both have `pr-record` and the coordinator `pr-body-check`.

The agent-record rule applies on personal and on work: the `Decisions:` line is in the PR's agent record, never in the PR description (the hook that
refuses a description or a merge runs on both: tests/agent-kill-guard/test_bash_rules.py). Only a machine with no `pr-record`, which neither desktop
profile is (Termux), keeps the line in the handoff. A text that tells a work lead the opposite fails a PR at merge, after review passed it.
"""

import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness"


class WorkProfileTextTests(unittest.TestCase):
    def test_the_brief_applies_the_record_rule_on_both_desktop_profiles(self):
        brief = (HARNESS / "reviewer-brief.md.tmpl").read_text(encoding="utf-8")
        self.assertIn("applies on both desktop profiles, personal and work, where `pr-record` is installed", brief)
        self.assertIn("(or has no record, where the machine has `pr-record`: both desktop profiles; elsewhere, a handoff with none)", brief)
        self.assertIn("On both desktop profiles a `Decisions:` line in the description is a finding", brief)

    def test_no_text_puts_the_work_profile_outside_the_record_rule(self):
        for name in ("reviewer-brief.md.tmpl", "findings-contract.md"):
            text = (HARNESS / name).read_text(encoding="utf-8")
            for stale in ("(the work profile)", "the work profile has none", "stays in the handoff or the PR description", "the personal profile). Where it does not"):
                self.assertNotIn(stale, text, name)

    def test_the_contract_says_neither_desktop_profile_lacks_pr_record(self):
        contract = (HARNESS / "findings-contract.md").read_text(encoding="utf-8")
        self.assertIn("on a machine with no `pr-record`, which neither desktop profile is, the `Decisions:` line stays in the handoff", contract)


class ClaimsSentenceTests(unittest.TestCase):
    """The one judgment the claims tool leaves to the reviewer, on the work computer (personal has no claims tool): whether a claim's record supports it, and which true statements carry no claim."""

    def test_the_brief_asks_whether_each_claims_record_supports_it(self):
        brief = (HARNESS / "reviewer-brief.md.tmpl").read_text(encoding="utf-8")
        self.assertIn("for each claim, does its record support it; list true statements that have none.", brief)


class NoteFixDecisionTests(unittest.TestCase):
    """A fix made for a review finding or note that changes a design choice is itself a choice, and is logged."""

    def test_the_brief_makes_a_missing_record_for_a_choice_changing_fix_a_finding(self):
        brief = (HARNESS / "reviewer-brief.md.tmpl").read_text(encoding="utf-8")
        self.assertIn("A fix for an earlier finding or note is a choice too when it changes a design choice", brief)
        self.assertIn("A fix that changed a choice and has no record is a blocking finding with the `decision log:` prefix, not a silent pass", brief)
        self.assertIn("A pure wording or mechanical fix is not a choice and needs none", brief)

    def test_the_contract_names_the_decision_id_on_a_fixed_disposition_that_changed_a_choice(self):
        contract = (HARNESS / "findings-contract.md").read_text(encoding="utf-8")
        self.assertIn("A `fixed` disposition whose fix changed a design choice also names that choice's decision id", contract)


class DogfoodFindingTests(unittest.TestCase):
    """A plan that gates a change on a trial is a blocking finding with the `dogfood:` prefix; a staged build order and a sentence that rejects a trial are not."""

    def test_the_brief_makes_a_trial_gate_blocking_and_names_both_sides(self):
        brief = (HARNESS / "reviewer-brief.md.tmpl").read_text(encoding="utf-8")
        self.assertIn("A plan, design or brief that gates a change on a trial, a pilot or a phased enrolment, or that switches a change on with no measures named, is a blocking finding", brief)
        self.assertIn("so is a pull request description that gates its own change on a trial (a description owes no measures, only the plan, design or brief does)", brief)
        self.assertIn("a wait for an approval is not", brief)
        self.assertIn("starts with the literal prefix `dogfood:`", brief)
        self.assertIn("Blocking: a path whose step is", brief)
        self.assertIn("Not blocking: a build order of small steps", brief)
        self.assertIn("a sentence that quotes or rejects the idea", brief)
        self.assertIn("Judge the step's shape, not its wording.", brief)

    def test_the_contract_names_the_prefix(self):
        contract = (HARNESS / "findings-contract.md").read_text(encoding="utf-8")
        self.assertIn("has an `obligation` that starts with the literal prefix `dogfood:`", contract)
        self.assertIn("a plan, design or brief gates a change on a trial", contract)  # the same documents as the rule's "plan, design and brief"


class DeletedChecksReviewerBriefTests(unittest.TestCase):
    """A change that deletes or replaces a check must name the rule the check held and the test that now holds it; a "nothing weakened" claim is read against the removed text."""

    BRIEF = (HARNESS / "reviewer-brief.md.tmpl").read_text(encoding="utf-8")

    def test_rule_and_replacement_named_or_blocking(self):
        self.assertIn("For each check (test, assertion or guard) the diff deletes or replaces, quote the rule that check enforced and name the test that now enforces it.", self.BRIEF)
        self.assertIn("If you cannot name both (the rule, and the test that now enforces it), that is a blocking finding", self.BRIEF)
        self.assertNotIn("name neither", self.BRIEF)  # "neither" lets a reviewer who names the rule but finds no replacement test raise nothing
        self.assertIn("the rule can now break with every test green", self.BRIEF)

    def test_claim_checked_against_removed_text(self):
        self.assertIn('Check any "nothing weakened" or similar claim against the removed test text itself (the diff\'s removed lines), not the author\'s summary.', self.BRIEF)

    def test_design_note_clause(self):
        self.assertIn("In a design or plan review, the same holds for each check the note says it deletes or replaces.", self.BRIEF)


class DeletedChecksPlanReviewTests(unittest.TestCase):
    """The plan-review skill (the design-review brief) asks the same in Pass 1, which always applies."""

    SKILL = (HARNESS / "canonical/skills/review-plans/SKILL.md").read_text(encoding="utf-8")

    def test_rule_and_replacement_named_or_p1(self):
        self.assertIn("For each check (test, assertion or guard) the plan deletes or replaces, quote the rule that check enforced and name the test that now enforces it;", self.SKILL)
        self.assertIn("if you cannot name both, that is a P1 finding and the verdict is `needs revision`.", self.SKILL)
        self.assertNotIn("name neither", self.SKILL)
        pass1 = self.SKILL.split("- Pass 1:")[1].split("- Pass 2:")[0]
        self.assertIn("name the test that now enforces it", pass1)  # in Pass 1, which always applies, not in a skippable checklist section

    def test_claim_checked_against_removed_text(self):
        self.assertIn('Check any "nothing weakened" or similar claim against the removed test text itself, not the author\'s summary.', self.SKILL)


class PersonalDecisionTextTests(unittest.TestCase):
    """The personal profile has no ledger, so the brief says what a decision record is there and scopes the ledger lookup to the work profile."""

    def test_personal_decision_record_is_the_words_in_the_pr_record(self):
        text = (HARNESS / "reviewer-brief.md.tmpl").read_text(encoding="utf-8")
        self.assertIn("On the personal profile there is no ledger", text)
        self.assertIn("Decisions in words", text)
        self.assertIn("On the personal profile there is no id to look up: read the words against the diff.", text)
        self.assertNotIn("on the personal machine", text)

    def test_the_ledger_lookup_is_scoped_to_the_work_profile(self):
        text = (HARNESS / "reviewer-brief.md.tmpl").read_text(encoding="utf-8")
        lookup = text.index("pane-bin/ledger show decision")
        self.assertIn("On the work profile, look each id up with", text[lookup - 120:lookup])


if __name__ == "__main__":
    unittest.main()

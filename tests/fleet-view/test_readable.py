"""The same decision travels from the author to the card, catch-up and reply."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/workflow_clients"))
import card_story
import main_reply_guard as guard

QUESTION = "If the workshop safeguards fail again, should sessions lose tools?"
CONTEXT = "An update broke the checks that keep read-only agents from changing files. They also keep paused sessions stopped. They work again. You can undo this choice."
YES = "Add a switch you can turn off. Block edits in one unidentified session. If the tool check fails, block every tool in the workshop. All sessions can answer, but work and reviews may stall."
NO = "Keep working. The lead gets an alert within ten minutes on two computers. The third sends none. Until repairs finish, a read-only agent could edit files."
ADVICE = "I’d choose no. One workshop session in twenty was read-only. Nobody reported harm in this incident."
RECORD = "https://example.org/view/record"
BODY = f"""{CONTEXT}

**{QUESTION}**

- **Yes:** {YES}
- **No:** {NO}
- **Advice:** {ADVICE}

[Full record]({RECORD})"""


class Readable(unittest.TestCase):
    def test_safeguards(self):
        payload = dict(decision=QUESTION, digest=dict(context=CONTEXT), recommendation=ADVICE,
                       choices=[dict(value="no", description=NO), dict(value="yes", description=YES)])
        self.assertEqual(card_story.with_record(card_story.reader_text(payload), RECORD), BODY)

    def test_story_what_comes_first_without_repeating_duplicates(self):
        payload = dict(
            decision="Should the check for forgotten requests read once a day?",
            story=dict(
                what="This check makes sure nothing you asked for is forgotten. A second sentence stays in the record.",
                happened="2027-01-01 We compared both schedules.",
                his_words="he has not said anything on this, looked in Main chat",
                today="The old check runs hourly.",
            ),
            digest=dict(context="This check makes sure nothing you asked for is forgotten. One full reading a day costs 9 points, hourly costs 60 points."),
            recommendation="Yes. It costs a sixth as much.",
            choices=[dict(value="yes", description="Run once a day."), dict(value="no", description="Keep hourly.")],
        )
        out = card_story.reader_text(payload)
        self.assertTrue(out.startswith("This check makes sure nothing you asked for is forgotten. One full reading a day costs 9 points, hourly costs 60 points.\n\n**Should the check for forgotten requests read once a day?**"))
        self.assertEqual(out.count("makes sure nothing you asked for is forgotten"), 1)
        self.assertNotIn("A second sentence stays in the record.", out)

    def test_story_what_splits_before_dates_and_after_inc_or_plan_letter(self):
        for what_text, expected_first, hidden_second in [
            ("The check protects backups. 2027-01-02 was the last inspection.", "The check protects backups.", "2027-01-02 was the last inspection."),
            ("The tool connects to Acme Inc. It checks backups.", "The tool connects to Acme Inc.", "It checks backups."),
            ("This is Plan A. 2027-01-02 was the last inspection.", "This is Plan A.", "2027-01-02 was the last inspection."),
            ("This compares Claude vs. Gemini for reviews. Second sentence.", "This compares Claude vs. Gemini for reviews.", "Second sentence."),
            ("Check No. 5 protects backups. 2027-01-02 failed.", "Check No. 5 protects backups.", "2027-01-02 failed."),
            ("The nightly check starts at 5 a.m. Pacific and stops your backups while it runs. Second sentence.", "The nightly check starts at 5 a.m. Pacific and stops your backups while it runs.", "Second sentence."),
            ("The U.S. mirror runs at 6 p.m. Pacific every day. Extra detail.", "The U.S. mirror runs at 6 p.m. Pacific every day.", "Extra detail."),
        ]:
            payload = dict(
                decision="Keep the schedule?",
                story=dict(what=what_text),
                digest=dict(context="Both options are ready."),
                recommendation="Yes. Clear schedule.",
                choices=[dict(value="yes", description="Keep it."), dict(value="no", description="Pause it.")],
            )
            out = card_story.reader_text(payload)
            self.assertTrue(out.startswith(expected_first + " Both options are ready."), (what_text, out))
            self.assertNotIn(hidden_second, out)

    def test_steps_in_heading_move_to_action_choice_and_heading_stays_one_sentence(self):
        payload = dict(
            decision="Swipe 30 words on your phone and share your score. Steps: 1. Open the app. 2. Tap Start practice. 3. Open Settings. Tap Save.",
            story=dict(what="Fold Keyboard is your Android keyboard with a 30-word swipe practice page."),
            digest=dict(context="Fold Keyboard is your Android keyboard with a 30-word swipe practice page. Version 17 is out."),
            recommendation="Do it once before the next change.",
            choices=[dict(value="later", description="Wait until tomorrow."), dict(value="done", description="I did it.", requireReason=True), dict(value="skip", description="Skip for now.")],
        )
        out = card_story.reader_text(payload)
        self.assertIn("\n\n**Swipe 30 words on your phone and share your score.**\n\n", out)
        self.assertIn("- **Later:** Wait until tomorrow.\n", out)
        self.assertIn("- **Done:** I did it. Give a reason. Steps: 1. Open the app. 2. Tap Start practice. 3. Open Settings. Tap Save.", out)
        self.assertNotIn("Tap Save.", out.split("\n\n")[0])

    def test_steps_without_affirmative_choice_stay_in_background(self):
        payload = dict(
            decision="Try the new mode? Steps: 1. Open settings. 2. Pick fast.",
            digest=dict(context="Fast mode is ready."),
            recommendation="Wait if unsure.",
            choices=[dict(value="later", description="Wait."), dict(value="cannot", description="Cannot test.")],
        )
        out = card_story.reader_text(payload)
        self.assertIn("Steps: 1. Open settings. 2. Pick fast.\n\n**Try the new mode?**", out)
        self.assertIn("- **Later:** Wait.\n", out)

    def test_numbered_alternatives_without_steps_label_never_attach_to_yes(self):
        payload = dict(
            decision="Which plan should we use? 1. Keep the old plan. 2. Switch plans.",
            digest=dict(context="Both plans are ready."),
            recommendation="Pick one.",
            choices=[dict(value="yes", description="Switch now."), dict(value="no", description="Keep old.")],
        )
        out = card_story.reader_text(payload)
        self.assertIn("1. Keep the old plan. 2. Switch plans.", out.split("\n\n**Which plan should we use?**")[0])
        self.assertIn("- **Yes:** Switch now.\n", out)
        self.assertNotIn("Steps:", out)

    def test_exact_dedup_keeps_currency_numeric_punctuation_unicode_and_writer_prose(self):
        payload = dict(
            decision="Approve the budget?",
            story=dict(what="Ask the owner of the building before the owner was asked."),
            digest=dict(context="Cost: $5. Cost: €5. Change: 5%. Change: -5%. Rate: 5 Mbps. Rate: 5 MBps. Size: 1,500 GB. Size: 1.500 GB. Ratio: .5. Ratio: 5. 日本語の文。 Reviewer finding: The owner approves this."),
            recommendation="Yes. Clear pricing.",
            choices=[dict(value="approve", description="Approve it. I advise this."), dict(value="reject", description="Keep waiting.")],
        )
        out = card_story.reader_text(payload)
        self.assertIn("Ask the owner of the building before the owner was asked.", out)
        self.assertIn("Cost: $5.", out)
        self.assertIn("Cost: €5.", out)
        self.assertIn("Change: 5%.", out)
        self.assertIn("Change: -5%.", out)
        self.assertIn("Rate: 5 Mbps.", out)
        self.assertIn("Rate: 5 MBps.", out)
        self.assertIn("Size: 1,500 GB.", out)
        self.assertIn("Size: 1.500 GB.", out)
        self.assertIn("Ratio: .5.", out)
        self.assertIn("Ratio: 5.", out)
        self.assertIn("日本語の文。", out)
        self.assertIn("Reviewer finding: The owner approves this.", out)
        self.assertNotIn("I advise this.", out)

    def test_heading_and_what_keep_abbreviations_whole(self):
        abbr = dict(
            decision="Should we renew Acme Inc. Support? Extra context follows.",
            story=dict(what="This compares Claude vs. Gemini for reviews."),
            digest=dict(context="Both models are available."),
            recommendation="Use both.",
            choices=[dict(value="yes", description="Use both."), dict(value="no", description="Use one.")],
        )
        out = card_story.reader_text(abbr)
        self.assertTrue(out.startswith("This compares Claude vs. Gemini for reviews. Extra context follows."))
        self.assertIn("\n\n**Should we renew Acme Inc. Support?**\n\n", out)

    def test_context_reason_is_kept_when_choice_uses_similar_words(self):
        payload = dict(
            decision="Leave this risk for a follow-up?",
            story=dict(what="Order search keeps spaces across both files."),
            digest=dict(context="Three searches were delayed. Fix it next week."),
            recommendation="Approve only if you accept this risk.",
            choices=[dict(value="approve", description="Merge now and fix next week"), dict(value="reject", description="Hold until fixed")],
        )
        out = card_story.reader_text(payload)
        self.assertIn("Fix it next week.", out.split("\n\n")[0])

    def test_only_word_for_word_repeats_are_dropped_not_related_sentences(self):
        # Card #282: keeps distinct explanation sentence, drops only exact repeat of story.what.
        card_282 = dict(
            decision="May a stopped chat answer one word when its own background work wakes it?",
            story=dict(what="A full stop saves the rest of its allowance: no chat may start work until you release it."),
            digest=dict(
                context=(
                    "A full stop saves the rest of its allowance: no chat may start work until you release it. "
                    "A stopped chat can still have a test running, and the runner wakes the chat when that ends. "
                    "The runner wakes the chat again at once while the notice of the finished work is unread, and only a model call reads it. "
                    "Every refusal without a call repeated."
                )
            ),
            recommendation="Yes. One short answer per woken chat.",
            choices=[dict(value="yes", description="Reply held once."), dict(value="no", description="Keep refusing.")],
        )
        out_282 = card_story.reader_text(card_282)
        self.assertEqual(out_282.count("A full stop saves the rest of its allowance"), 1)
        self.assertIn("The runner wakes the chat again at once while the notice of the finished work is unread, and only a model call reads it.", out_282)
        self.assertIn("Every refusal without a call repeated.", out_282)

        # Card #288: keeps short distinct constraint sentence even when words overlap earlier sentences.
        card_288 = dict(
            decision="Should the check for forgotten requests read everything once a day?",
            story=dict(what="This check makes sure nothing you asked for is forgotten."),
            digest=dict(
                context=(
                    "One full reading a day costs 9 of 100 points. "
                    "A cheap check every hour plus one full reading a day costs 60 of 100. "
                    "Reading everything every hour is not possible."
                )
            ),
            recommendation="Yes. It costs a sixth as much.",
            choices=[dict(value="yes", description="Run once a day."), dict(value="no", description="Keep hourly.")],
        )
        out_288 = card_story.reader_text(card_288)
        self.assertIn("Reading everything every hour is not possible.", out_288)

        # Repeated sentence inside writer's own context, case-sensitive names, and leading dots stay intact.
        repeated_cost = dict(
            decision="Pick option A or B?",
            story=dict(what="Keep .env."),
            digest=dict(context="Keep env. Keep Work. Keep work. Option A runs nightly. It costs $5. Option B runs hourly. It costs $5."),
            recommendation="Pick Option A.",
            choices=[dict(value="a", description="Nightly."), dict(value="b", description="Hourly.")],
        )
        out_cost = card_story.reader_text(repeated_cost)
        self.assertIn("Keep .env. Keep env. Keep Work. Keep work.", out_cost)
        self.assertEqual(out_cost.count("It costs $5."), 2)

    def test_require_reason_is_always_visible_and_never_doubled(self):
        payload = dict(
            decision="Share your score?",
            digest=dict(context="Version 17 is ready."),
            recommendation="Do it once.",
            choices=[
                dict(value="done", description="I did it. My score out of 30 is in the note.", requireReason=True),
                dict(value="later", description="Send a note to the team.", requireReason=True),
                dict(value="keep", description="Keep the old wording in the note.", requireReason=True),
                dict(value="stop", description="Stop it. Give a reason.", requireReason=True),
            ],
        )
        out = card_story.reader_text(payload)
        self.assertIn("- **Done:** I did it. My score out of 30 is in the note. Give a reason.\n", out)
        self.assertIn("- **Keep:** Keep the old wording in the note. Give a reason.\n", out)
        self.assertIn("- **Stop:** Stop it. Give a reason.\n", out)
        self.assertIn("- **Later:** Send a note to the team. Give a reason.\n", out)

    def test_correction_note_respects_original_and_record_presence(self):
        self.assertEqual(card_story.correction_note("Old question.", has_record=True), card_story.CORRECTION_NOTE)
        self.assertEqual(card_story.correction_note("Old question.", has_record=False), "Correction. Original: Old question.")
        self.assertEqual(card_story.correction_note("", has_record=True), "Correction (original not given).")
        self.assertEqual(card_story.correction_note(None, has_record=False), "Correction (original not given).")

    def test_shared_release_title_is_not_a_request_for_every_release(self):
        other = BODY.replace(CONTEXT, "Another release is paused.").replace(RECORD, RECORD + "2")
        self.assertEqual(guard.find_missing_cards(BODY, {209: BODY, 211: other})[:2], ([209], []))
        self.assertEqual(guard.find_missing_cards(BODY + "\n" + other.replace(NO, "Changed"), {209: BODY, 211: other})[1], [211])

    def test_second_named_card_still_needs_all_choices(self):
        second = BODY.replace(QUESTION, "Keep waiting?")
        reply = BODY + "\n\n" + second.replace(NO, "Changed")
        self.assertEqual(guard.find_missing_cards(reply, {209: BODY, 211: second})[1], [211])

    def test_import_with_topic_or_question_as_heading(self):
        old_body = f"**{QUESTION}**\n\n{CONTEXT}\n\n- **Yes:** {YES}\n- **No:** {NO}\n- **Advice:** {ADVICE}\n\n[Full record]({RECORD})"
        for title, body, expected in [
            ("Topic", BODY, BODY),
            ("Topic", old_body, old_body),
            ("Topic", f"Topic\n\n{old_body}", old_body),
            (old_body.splitlines()[0], old_body.split("\n\n", 1)[1], old_body),
        ]:
            mapping, errors = card_story.resolve_story_imports(f"### {title} <!-- abcdef12 -->\n{body}", ["abcdef1234"])
            self.assertEqual(errors, [])
            self.assertEqual(mapping["abcdef1234"], expected)

    def test_section_numbers_are_not_card_references(self):
        cards = {1: "Change the battery?", 2: "Subscribe to notices?", 209: BODY}
        reply = "## 1. Decisions\n\n**Safeguards**\n" + BODY + "\n\n## 2. Progress"
        self.assertEqual(guard.find_missing_cards(reply, cards)[1], [])
        self.assertEqual(guard.find_missing_cards("Question 209\n" + BODY.replace(NO, "Continue"), cards)[1], [209])


if __name__ == "__main__":
    unittest.main()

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
BODY = f"""**{QUESTION}**

{CONTEXT}

- **Yes:** {YES}
- **No:** {NO}
- **Advice:** {ADVICE}

[Full record]({RECORD})"""


class Readable(unittest.TestCase):
    def test_safeguards(self):
        payload = dict(decision=QUESTION, digest=dict(context=CONTEXT), recommendation=ADVICE,
                       choices=[dict(value="no", description=NO), dict(value="yes", description=YES)])
        self.assertEqual(card_story.with_record(card_story.reader_text(payload), RECORD), BODY)

    def test_shared_release_title_is_not_a_request_for_every_release(self):
        other = BODY.replace(CONTEXT, "Another release is paused.").replace(RECORD, RECORD + "2")
        self.assertEqual(guard.find_missing_cards(BODY, {209: BODY, 211: other})[:2], ([209], []))
        self.assertEqual(guard.find_missing_cards(BODY + "\n" + other.replace(NO, "Changed"), {209: BODY, 211: other})[1], [211])

    def test_second_named_card_still_needs_all_choices(self):
        second = BODY.replace(QUESTION, "Keep waiting?")
        reply = BODY + "\n\n" + second.replace(NO, "Changed")
        self.assertEqual(guard.find_missing_cards(reply, {209: BODY, 211: second})[1], [211])

    def test_import_with_topic_or_question_as_heading(self):
        for title, body in [("Topic", BODY), (BODY.splitlines()[0], BODY.split("\n\n", 1)[1])]:
            mapping, errors = card_story.resolve_story_imports(f"### {title} <!-- abcdef12 -->\n{body}", ["abcdef1234"])
            self.assertEqual(errors, [])
            self.assertEqual(mapping["abcdef1234"], BODY)

    def test_section_numbers_are_not_card_references(self):
        cards = {1: "Change the battery?", 2: "Subscribe to notices?", 209: BODY}
        reply = "## 1. Decisions\n\n**Safeguards**\n" + BODY + "\n\n## 2. Progress"
        self.assertEqual(guard.find_missing_cards(reply, cards)[1], [])
        self.assertEqual(guard.find_missing_cards("Question 209\n" + BODY.replace(NO, "Continue"), cards)[1], [209])


if __name__ == "__main__":
    unittest.main()

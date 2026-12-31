"""The same decision travels from the author to the card, catch-up and reply."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/workflow_clients"))
import card_story
import main_reply_guard as guard

QUESTION = "If the safeguards fail again, should chats lose tools?"
CONTEXT = "An update broke the checks that keep read-only agents from changing files. They work again."
YES = "Block tools until repaired. Chats can answer, but work and reviews may stall."
NO = "Keep working. The lead gets an alert, but a read-only agent could edit files."
ADVICE = "No. About one chat in twenty was read-only, and no harm was reported."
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
        self.assertEqual(card_story.reader_text(payload, RECORD), BODY)

    def test_section_numbers_are_not_card_references(self):
        cards = {1: "Change the battery?", 2: "Subscribe to notices?", 209: BODY}
        reply = "## 1. Decisions\n\n**Safeguards**\n" + BODY + "\n\n## 2. Progress"
        self.assertEqual(guard.find_missing_cards(reply, cards)[1], [])
        self.assertEqual(guard.find_missing_cards("Question 209\n" + BODY.replace(NO, "Continue"), cards)[1], [209])


if __name__ == "__main__":
    unittest.main()

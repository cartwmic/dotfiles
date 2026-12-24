"""The rule for the first sentence the owner reads exists in Python (the check-in, decision-open) and in TypeScript (change intent --ask).
One table of examples holds the two together."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

HARNESS = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness"
sys.path.insert(0, str(HARNESS / "workflow_clients"))
from plain_sentence import LONGEST, first_sentence, is_plain  # noqa: E402

ROWS = (
    ("Move the photos?", "Move the photos?"),
    ("Move the photos? They fit on the new disk.", "Move the photos?"),
    ("1. Keep it small. Then stop.", "Keep it small."),
    ("  12.  Keep\n it\tsmall!  Then stop.", "Keep it small!"),
    ("1.Keep it small.", "Keep it small."),
    ("1.5 hours are kept.", "1.5 hours are kept."),
    ("Version 2.5 is out. Install it?", "Version 2.5 is out."),
    ("Use shop.example. or not", "Use shop.example. or not"),              # a small letter does not start a sentence
    ("Open the shop at 9. 10 is late.", "Open the shop at 9. 10 is late."),  # nor does a digit
    ('Say yes. "No" is fine too.', "Say yes."),
    ("Say yes. 'No' is fine too.", "Say yes."),
    ("Say yes. (No is fine too.)", "Say yes."),
    ("Say yes. `no` is fine too.", "Say yes."),
    ("Say yes.No space here", "Say yes.No space here"),
    ("No full stop at all", "No full stop at all"),
    ("Café 🎉 opens. Come in.", "Café 🎉 opens."),
    ("x" * 300, "x" * 300),
    ("1. ", ""),
    ("", ""),
)
SCRIPT = """const { firstSentence, LONGEST } = require(process.argv[1]);
const texts = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
console.log(JSON.stringify([LONGEST, texts.map(firstSentence)]));"""

# The question a merge asks when two reviewers say the change does not fit. Their words, and the lead's, hold what the check-in never shows.
FITS = """const { fitsQuestion } = require(process.argv[1]);
const names = ["astra", "neon"], breaks = "the change `drops` line 2 of #7, and " + "more ".repeat(60) + "text.";
const { decision, recommendation } = fitsQuestion({ repo: "owner/shop", pr: 123456,
  rounds: [{ intent: "t", reviewers: names.map(name => ({ name, fits: false })) }],
  findings: names.map(name => ({ id: "1-" + name + "-fits", reviewer: name, round: 1, breaks })),
  marks: Object.fromEntries(names.map(name => ["1-" + name + "-fits", { mark: "declined", reason: breaks }])) });
console.log(JSON.stringify([decision, recommendation]));"""


class FirstSentence(unittest.TestCase):
    def test_python_and_typescript_find_the_same_first_sentence(self):
        texts, expected = [text for text, _ in ROWS], [sentence for _, sentence in ROWS]
        self.assertEqual([first_sentence(text) for text in texts], expected)
        r = subprocess.run(["node", "-e", SCRIPT, str(HARNESS / "change/intent.ts")], input=json.dumps(texts), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [LONGEST, expected])

    def test_the_question_whether_an_unfit_change_may_merge_can_be_shown(self):
        r = subprocess.run(["node", "-e", FITS, str(HARNESS / "change/review.ts")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        question, advice = map(first_sentence, json.loads(r.stdout))
        self.assertEqual(question, "Merge change 123456 although a reviewer says it does not fit what you approved?")
        self.assertEqual(advice, "The lead would merge it.")
        self.assertTrue(is_plain(question) and is_plain(advice))


if __name__ == "__main__":
    unittest.main()

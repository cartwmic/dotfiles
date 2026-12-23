"""The rule for the first sentence the owner reads exists in Python (the check-in, decision-open) and in TypeScript (change intent --ask).
One table of examples holds the two together."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

HARNESS = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness"
sys.path.insert(0, str(HARNESS / "workflow_clients"))
from plain_sentence import LONGEST, first_sentence  # noqa: E402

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


class FirstSentence(unittest.TestCase):
    def test_python_and_typescript_find_the_same_first_sentence(self):
        texts, expected = [text for text, _ in ROWS], [sentence for _, sentence in ROWS]
        self.assertEqual([first_sentence(text) for text in texts], expected)
        r = subprocess.run(["node", "-e", SCRIPT, str(HARNESS / "change/intent.ts")], input=json.dumps(texts), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [LONGEST, expected])


if __name__ == "__main__":
    unittest.main()

"""The one test for a sentence the owner reads on a phone. Pure.

fleet-view shows a sentence only when it passes `is_plain`; decision-open refuses a question whose first sentence is too long. Both use
`first_sentence`, so what is refused is what would not be shown. change/intent.ts has the same rule for requests, and
tests/fleet-view/test_plain_sentence.py holds the two to one table of examples.
"""
import re

LONGEST = 120  # characters
SENTENCE_END = re.compile(
    r"(?<!\b[A-Z]\.)(?<!\bvs\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\betc\.)"
    r"(?<!\bInc\.)(?<!\bLtd\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bNo\.)"
    r"(?<=[.!?])\s+(?=[A-Z\"'`(])"
)

# What makes a sentence unreadable for somebody who was not there.
NOT_PLAIN = re.compile("|".join((
    r"#\d", r"\b[A-Z]{2,}-\d", r"\b[0-9a-f]{8,}\b",        # a pull request, work item, hash or run
    r"[`{}_|<>]", r"\w/\w", r"\s--?\w",                    # code, a path, an option
    r"^(?!(?:Yes|No):)[\w().-]+(?: [\w-]+)?:",             # "fix(tests):" or "Seat models:" in front
    r"^(?:Add|Stop|Copy) \S*[./]\w",                         # "Add tests.yml ..."
    r"\b[Yy]ou can now\b",                                 # merged is not installed, so nobody can promise "now"
)))


def first_sentence(text):
    """The first sentence, on one line, without the "1. " of a numbered line."""
    flat = re.sub(r"^\d+\.(?!\d)\s*", "", " ".join(str(text or "").split()))
    return SENTENCE_END.split(flat)[0]


def is_plain(sentence):
    return bool(sentence) and len(sentence) <= LONGEST and not NOT_PLAIN.search(sentence)

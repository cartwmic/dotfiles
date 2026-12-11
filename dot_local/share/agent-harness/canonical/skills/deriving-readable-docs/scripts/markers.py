"""The placement markers of a coverage file, shared by coverage.py (which merges them) and check_citations.py (which must not count them).

A marker is a heading line directly above a new coverage line: `#### @after A4.3f9a` names the anchor line the new line goes after, and
`#### @end` puts it at the end of the section. Being a heading, it is never stamped by stamp.py and never a prose line.
check_citations.py empties each marker line (it does not delete it), so line numbers stay the same and a marker counts as no word. Stdlib only.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I leaves the script's folder off the path
sys.dont_write_bytecode = True  # the skill folder is deployed; leave no __pycache__ in it
from claims import ID  # noqa: E402

MARKER = re.compile(r"^#### @(?:after (%s)|end)\s*$" % ID)


def blank_markers(text):
    """The text with each marker line made empty: the same number of lines, and no words."""
    return "\n".join("" if MARKER.match(line) else line for line in text.split("\n"))

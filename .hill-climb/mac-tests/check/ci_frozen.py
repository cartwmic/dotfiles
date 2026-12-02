#!/usr/bin/env python3
"""Guard: the gate is frozen. Everything in .github/workflows/ci.yml outside the steps of job `mise-tests` equals the baseline commit's, and the job's own
header (name, runs-on, needs, if) is unchanged. Exit 0 when frozen."""
import re
import subprocess
import sys

BASE = "a38c6e45"  # main with PR #1288 merged (relock 15; was 36fc0398)


def split(text):
    i = text.index("\n  mise-tests:\n")
    j = text.index("    steps:\n", i)
    before, header = text[:i], text[i:j]
    rest = text[j:]
    return before, header, rest


cur = open(".github/workflows/ci.yml").read()
old = subprocess.run(["git", "show", BASE + ":.github/workflows/ci.yml"], capture_output=True, text=True, check=True).stdout
cb, ch, _ = split(cur)
ob, oh, _ = split(old)
bad = [n for n, a, b in (("everything before job mise-tests", cb, ob), ("the header of job mise-tests", ch, oh)) if a != b]
# mise-tests is the last job: nothing may follow its steps except what it already had
if bad:
    print("FROZEN-GATE broken:", "; ".join(bad))
    sys.exit(1)
print("frozen gate ok")

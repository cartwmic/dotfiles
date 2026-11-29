#!/usr/bin/env python3
"""Check a catch-up page against the owner's rules for it. Counts and orders; judges nothing about meaning.

Usage: page_check.py PAGE.md [--messages OWNER-MESSAGES.jsonl --outcomes OUTCOMES.tsv]
Fails the page when it:
  - has more than 700 words (a word is a piece of text split on spaces that holds a letter or digit; a link is one word);
  - holds a backtick, or a file name (a word ending in .md .py .json .jsonl .tsv .toml .sh .yml .yaml .html .txt or .log; links are not read for this);
  - lacks one of these six `##` sections, or has them in another order: Needs you, You should know, Decided without you, Done, Running now, Waiting;
  - has a sentence of more than 30 words (a sentence ends at . ! or ? followed by a space, or at the end of a line; links are not counted).
With `--messages` and `--outcomes` it also fails when one of the owner's messages in the window has no outcome on the page. `--messages` is the
`OWNER-MESSAGES.jsonl` that window.py wrote. `--outcomes` is a tab-separated file the page's writer makes, one line per message: the message's id, then the exact
words of the page that give its outcome. A message with no line fails, and so does a line whose words (case and spacing ignored) are not on the page.
Prints one `FAIL` line per problem and one summary line.
Exit codes: 0 the page passes; 1 it fails at least one check; 2 bad input (an unreadable file, or only one of `--messages` and `--outcomes`).
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

MAX_WORDS = 700
MAX_SENTENCE = 30
SECTIONS = ["Needs you", "You should know", "Decided without you", "Done", "Running now", "Waiting"]
LINK = re.compile(r"https?://\S+")
FILE_NAME = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:md|py|jsonl?|tsv|toml|sh|ya?ml|html|txt|log)\b", re.I)


def words(text):
    return [w for w in text.split() if re.search(r"[A-Za-z0-9]", w)]


def squash(text):
    return " ".join(text.lower().split())


def problems(page, messages, outcomes):
    out = []
    n = len(words(page))
    if n > MAX_WORDS:
        out.append(f"words: {n} words, the limit is {MAX_WORDS}")
    if "`" in page:
        out.append("backtick: the page holds a backtick")
    for m in sorted(set(FILE_NAME.findall(LINK.sub(" ", page)))):
        out.append(f"file name: {m}")
    headings = re.findall(r"^## (.+?)\s*$", page, re.M)
    if headings != SECTIONS:
        out.append(f"sections: found {headings}, wanted {SECTIONS}")
    for line in LINK.sub(" ", page).splitlines():
        if line.startswith("#"):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            if len(words(sentence)) > MAX_SENTENCE:
                out.append(f"sentence: {len(words(sentence))} words, the limit is {MAX_SENTENCE}: {' '.join(sentence.split()[:8])} ...")
    if messages is not None:
        flat = squash(page)
        for m in messages:
            said = outcomes.get(m["id"], "")
            if not said:
                out.append(f"outcome: message {m['id']} has no outcome on the page")
            elif squash(said) not in flat:
                out.append(f"outcome: the words given for message {m['id']} are not on the page")
    return out


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="page_check.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("page")
    ap.add_argument("--messages")
    ap.add_argument("--outcomes")
    a = ap.parse_args(argv)
    stats["folder"] = os.path.dirname(os.path.abspath(a.page))
    if bool(a.messages) != bool(a.outcomes):
        stats["reason"] = "one of messages and outcomes"
        print("page_check.py: give --messages and --outcomes together or not at all", file=sys.stderr)
        return 2
    try:
        page = open(a.page, encoding="utf-8").read()
        messages = outcomes = None
        if a.messages:
            messages = [json.loads(l) for l in open(a.messages, encoding="utf-8") if l.strip()]
            outcomes = dict(l.rstrip("\n").split("\t", 1) for l in open(a.outcomes, encoding="utf-8") if "\t" in l)
    except (OSError, ValueError) as e:
        stats["reason"] = "unreadable input"
        print(f"page_check.py: {e}", file=sys.stderr)
        return 2
    found = problems(page, messages, outcomes)
    stats.update(words=len(words(page)), problems=len(found))
    for p in found:
        print("FAIL " + p)
    print(f"page-check: {'ok' if not found else str(len(found)) + ' problems'} ({len(words(page))} words)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(logged("page_check.py", "page-check", cli, sys.argv[1:]))

"""A session transcript, as the folder `cut_window.py` wrote (user-NNN.md, lead-NNN.md, sent-NNN.md chunk files).

The record itself is cut first, by `cut_window.py` (Claude Code, Codex, Pi, Cursor, Antigravity: references/sources.md), so every kind of record reaches the workers in the same shape. This adapter
passes each chunk file through as it is (its `[written by: ...]` lines and `## line N at TIME` headings are what the workers quote). WINDOW.json, STATEMENTS.jsonl, INDEX.tsv and REFUSED.tsv stay
where they are; a non-empty REFUSED.tsv is named in the index so the audit says what it could not read.
"""
import os
import re

from . import Document, Unit

KIND = "transcript"
DESCRIBE = "a session record cut by cut_window.py (the folder it wrote)"
CHUNK = re.compile(r"^(user|lead|sent)-\d{3,}\.md$")


def read(path):
    if not os.path.isdir(path):
        raise ValueError(f"{path}: not a folder; run cut_window.py on the record first and pass its output folder")
    names = sorted(n for n in os.listdir(path) if CHUNK.match(n))
    if not names:
        raise ValueError(f"{path}: no user-NNN.md, lead-NNN.md or sent-NNN.md chunk files (an empty window?)")
    units = [Unit(n, "see headings", CHUNK.match(n).group(1), open(os.path.join(path, n), encoding="utf-8").read()) for n in names]
    return Document(KIND, path, units, True)

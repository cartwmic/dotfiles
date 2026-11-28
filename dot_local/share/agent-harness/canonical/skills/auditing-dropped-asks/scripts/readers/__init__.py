"""The readers of the audit skill's cutter, one module per source, and the detector that picks one.

Add a source: write a `Reader` subclass (see shape.py), append an instance to READERS. The conformance test runs over this list.
"""
import json
import os

from .antigravity import Antigravity
from .claude import Claude
from .codex import Codex
from .cursor import Cursor
from .pi import Pi
from .shape import Entry, Reader, Refuse, make  # noqa: F401

READERS = [Claude(), Codex(), Pi(), Cursor(), Antigravity()]
KINDS = [r.kind for r in READERS]
SNIFF = 40
REFUSED_SUFFIX = {".zst": "a compressed Codex rollout (.jsonl.zst): decompress it first with `zstd -d`",
                  ".pb": "an Antigravity conversation file (.pb): it is encrypted protobuf; point at brain/<id>/.system_generated/logs/transcript.jsonl instead"}


class Unclassified(Exception):
    """No reader can be picked for a file; the message says why."""


def by_kind(kind):
    for r in READERS:
        if r.kind == kind:
            return r
    raise Unclassified(f"unknown kind {kind!r}")


def detect(path):
    """The one reader whose `claims` holds for the first parsed lines of the file. Raises Unclassified for no reader, two readers, or a file named as unreadable."""
    suffix = os.path.splitext(path)[1]
    if suffix in REFUSED_SUFFIX:
        raise Unclassified(f"{path} is {REFUSED_SUFFIX[suffix]}")
    objs = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if len(objs) >= SNIFF:
                break
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                objs.append(obj)
    claimed = [r.kind for r in READERS if r.claims(objs)]
    if len(claimed) == 1:
        return by_kind(claimed[0])
    if not claimed:
        raise Unclassified(f"{path} is of no known kind: none of the readers claims its first lines")
    raise Unclassified(f"{path} is claimed by more than one reader ({', '.join(claimed)}); name one with --kind")

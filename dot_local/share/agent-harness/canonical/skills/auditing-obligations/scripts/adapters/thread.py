"""One T3 thread as `standing.py inputs` wrote it: JSON with `messages`, each a `ref`, `time`, `author` (the owner, or an answer to the owner) and `text`. One unit per message."""
import json

from . import Document, Unit

KIND = "thread"
DESCRIBE = "the owner's messages of one T3 thread and the answers to them (JSON written by standing.py inputs)"


def read(path):
    with open(path, encoding="utf-8") as f:
        messages = json.load(f)["messages"]
    return Document(KIND, path, [Unit(m["ref"], m["time"], m["author"], m["text"]) for m in messages], None)

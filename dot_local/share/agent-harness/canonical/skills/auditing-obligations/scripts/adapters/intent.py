"""An approved intent or spec, as a Markdown file: one unit per block, each with the headings it sits under."""
import os
import re

from . import Document, Unit, blocks

KIND = "intent"
DESCRIBE = "an approved intent or spec Markdown file"


def read(path):
    text = open(path, encoding="utf-8").read()
    text = re.sub(r"\A[ \t]*<!--\s*vouched-file:[^>]*-->[ \t]*\n", "\n", text)  # the marker `shartifact-publish --sign-off` puts on the first line; its line stays, blank, so line numbers are the file's
    name = os.path.basename(path)
    return Document(KIND, path, [Unit(ref, "no time", "document", body) for ref, body in blocks(text, name)], None)

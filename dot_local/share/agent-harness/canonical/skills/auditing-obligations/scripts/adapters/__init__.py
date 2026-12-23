"""The input adapters: one small module each, turning one kind of input into readable units for the extraction workers.

An adapter module has `KIND` (its name on the command line), `DESCRIBE` (one line) and `read(path)`, which returns a `Document`. Register a new kind by adding its module
to ADAPTERS below; adapt_inputs.py and the tests find it there and nowhere else. Stdlib only; an adapter reads a file already saved (an export, a cut folder) and never
calls the network, so a run is repeatable and its input can be kept with the audit.
"""
import html
import re
from collections import namedtuple

Unit = namedtuple("Unit", "ref time author text")
Document = namedtuple("Document", "kind origin units verbatim")  # verbatim: a file text to copy as it is, in place of units


def strip_html(value):
    """Plain text of a small HTML fragment (a Plane description or comment): block ends become newlines, tags go, entities are decoded."""
    text = re.sub(r"(?i)<\s*(br|/p|/div|/li|/h[1-6])\s*/?>", "\n", value or "")
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(text)).strip()


def blocks(text, label):
    """Split Markdown into blocks at blank lines (a block of headings only is not a block). Each block is a Unit with ref `label:L<first line>`, and the headings it sits under are kept in its text."""
    out, stack, buf, start = [], [], [], 0

    def flush():
        if buf:
            under = " > ".join(t for _, t in stack)
            body = "\n".join(buf).strip()
            if all(re.match(r"^#{1,6}\s", l) for l in buf):  # a heading alone says nothing to check; it is kept as the `under:` context of what follows
                buf.clear()
                return
            out.append(("%s:L%d" % (label, start), (f"(under: {under})\n" if under and not body.lstrip().startswith("#") else "") + body))
            buf.clear()

    in_fence = False
    for n, line in enumerate(text.splitlines(), 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and not line.strip():
            flush()
            continue
        m = re.match(r"^(#{1,6})\s+(.*\S)\s*$", line) if not in_fence else None
        if m:
            flush()
            level = len(m.group(1))
            stack[:] = [s for s in stack if s[0] < level] + [(level, m.group(2))]
        if not buf:
            start = n
        buf.append(line)
    flush()
    return out


from . import intent, shartifact, thread, transcript, workitem  # noqa: E402

ADAPTERS = {m.KIND: m for m in (intent, shartifact, workitem, transcript, thread)}

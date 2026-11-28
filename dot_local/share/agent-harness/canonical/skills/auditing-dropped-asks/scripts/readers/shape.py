"""The contract between the cutter and a reader, and the helpers every reader shares. Stdlib only; a reader imports this and nothing else of ours.

A reader turns one session file of one harness into `Entry` values, one or more per line, in file order. It decides nothing about windows, streams,
chunks or whose words are whose beyond what the format itself says. The cutter does the rest and never learns the format.

A reader is a subclass of `Reader` with a `kind`, `claims(objs)` and `entries(n, obj)`. `entries` yields `Entry` values for line `n` and raises `Refuse(reason)`
for a line whose shape the reader does not know: the line is then reported as refused (by line and reason) and the next one is read. It must never guess
and never drop text without a label: a line it leaves out on purpose is yielded as `other(n, label)` so the cutter can count it.

Entry kinds:
  user      text a person or another agent sent to this agent (`marked` is true when the format itself says it is not the owner's, as `origin` does)
  agent     text the agent wrote to the owner
  tool      a tool call the agent made: `name` and `args`. A reader maps its shell tool to name `shell` (args `command`: one string) and its helper-start tool to `helper`
            (args `description`, `prompt`); every other tool keeps the name the harness gives it, so a thread message sent through a T3 tool is found by its ending
  injected  text the harness added (a meta turn, a compaction summary, a reminder); counted in the window as `excluded`
  other     a line with no conversation in it (internal state, tool output, usage); counted by `label` over the whole file
  refused   a line the reader could not read; `text` is the reason
`time` is a UTC datetime, or None when the format gives no time for the entry.
"""
import datetime
import json
from collections import namedtuple

Entry = namedtuple("Entry", "line time kind text name args marked label")


def make(line, time, kind, text="", name="", args=None, marked=False, label=""):
    return Entry(line, time, kind, text, name, args if args is not None else {}, marked, label)


def other(line, label):
    return make(line, None, "other", label=label)


class Refuse(Exception):
    """Raised by a reader for a line it does not know how to read. The reason is shown with the line number."""


def parse_time(value):
    """ISO 8601 text (any common spelling; no zone means UTC) or epoch milliseconds, as a UTC datetime. Raises ValueError on anything else."""
    if isinstance(value, bool):
        raise ValueError("a boolean is not a time")
    if isinstance(value, int) and value >= 10**11:
        return datetime.datetime.fromtimestamp(value / 1000, datetime.timezone.utc)
    if not isinstance(value, str):
        raise ValueError(f"not a time: {value!r}"[:80])
    s = value.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def required_time(obj, key="timestamp"):
    try:
        return parse_time(obj.get(key))
    except ValueError as e:
        raise Refuse(f"no readable time in {key!r} ({e})")


def text_blocks(content, kinds=("text",)):
    """The text of a content value that is a string or a list of blocks; blocks of other kinds give nothing."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") in kinds and isinstance(b.get("text", ""), str)]
    return []


def command_text(value):
    """A shell command given as a string or a list of words, as one string."""
    if isinstance(value, list):
        return " ".join(str(w) for w in value)
    return value if isinstance(value, str) else ""


class Reader:
    kind = ""        # the name used by --kind and in the log
    source = ""      # what the format was written from, shown by the skill's sources reference

    def claims(self, objs):
        """True when the first parsed objects of a file look like this format. Must not raise."""
        raise NotImplementedError

    def entries(self, n, obj):
        """Yield Entry values for the parsed JSON object on line n, or raise Refuse."""
        raise NotImplementedError

    def parse(self, path):
        """Yield (line number, object) for each JSON object line, and (line number, refusal Entry) for a line that is not one."""
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    yield n, make(n, None, "refused", "not JSON")
                    continue
                yield n, obj if isinstance(obj, dict) else make(n, None, "refused", "not a JSON object")

    def read(self, path):
        for n, obj in self.parse(path):
            if isinstance(obj, Entry):
                yield obj
            else:
                yield from self.guarded(n, obj)

    def guarded(self, n, obj):
        try:
            yield from list(self.entries(n, obj))
        except Refuse as e:
            yield make(n, None, "refused", str(e))
        except (KeyError, TypeError, AttributeError, IndexError, ValueError) as e:
            yield make(n, None, "refused", f"unexpected shape ({type(e).__name__})")

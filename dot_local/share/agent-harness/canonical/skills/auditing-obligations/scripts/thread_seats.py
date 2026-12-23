"""What a T3 thread's first message says of it: the seat it names, and whether a schedule sent it. The one place this rule is written.

Used by hooks/caller_limits.py, which decides what a thread may use.
"""
import collections
import json
import re

SEAT_WORDS = {"lead": "lead", "builder": "builder", "build": "builder", "implementation": "builder", "reviewer": "reviewer", "review": "reviewer",
              "planner": "planner", "plan": "planner", "coordinator": "coordinator"}
SEAT_LINE = re.compile(r"[\s#*_-]*seat\s*:[\s*_]*([a-z][a-z /-]*)", re.I)
NAME_ENDS = re.compile(r"\s-\s|\s(?:for|to|on|of|at|via|with|from|model|under|by|in|and)\s", re.I)

Thread = collections.namedtuple("Thread", "scheduled brief")


def named_seat(brief):
    """The seat a first message names in a `Seat:` line, or ''. Only its first three lines with text count: further down, a brief quotes other seats' lines."""
    lines = [line for line in (brief or "").splitlines() if line.strip()][:3]
    match = next(filter(None, map(SEAT_LINE.match, lines)), None)
    if not match:
        return ""
    name = NAME_ENDS.split(match.group(1).strip() + " ")[0].strip().lower()
    known = [SEAT_WORDS[word] for word in re.split(r"[ /-]+", name) if word in SEAT_WORDS]
    return "lead" if "lead" in known else known[0] if known else name


class Seats:
    """The rule applied to the threads of an open T3 database. It only reads, one thread at a time and once each: a brief can be long and there are many threads."""

    def __init__(self, db):
        self.db, self.threads = db, {}

    def thread(self, thread_id):
        if thread_id not in self.threads:
            self.threads[thread_id] = self._read(thread_id)
        return self.threads[thread_id]

    def _read(self, thread_id):
        row = self.db.execute("SELECT payload_json FROM orchestration_v2_projection_messages WHERE thread_id = ? AND role = 'user' ORDER BY created_at, message_id LIMIT 1", (thread_id,)).fetchone()
        first = json.loads(row[0]) if row else {}
        return Thread(bool(first.get("scheduledTaskId")), first.get("text") or "")

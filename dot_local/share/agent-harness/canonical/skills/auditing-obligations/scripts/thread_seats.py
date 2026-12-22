"""Which T3 threads are leads, and the seat a thread's work is reported under. The one place this rule is written.

Used by standing.py (the daily check) and by the token audit scripts in ~/.local/share/steward-checks/audit-1116/, which load it from here.

A lead is a top-level thread that an agent started, unless its first message names another seat, a schedule started it, or it runs on an instance kept
for another job. A thread on the old `seat-lead` instance always counts. A thread that says nothing about its seat counts: one extra thread to read is
better than a dropped ask.
"""
import collections
import json
import re

# An instance that says the seat by itself. The `seat-` ones are how threads were started before they moved to the default instances.
INSTANCE_SEAT = {"seat-lead": "lead", "pi-lead": "lead", "seat-builder": "builder", "seat-reviewer": "reviewer", "seat-planner": "planner", "coordinator": "coordinator"}
# Instances kept for a job that is not leading.
NOT_LEAD_INSTANCES = {"seat-builder", "seat-reviewer", "seat-planner", "seat-computer", "seat-scout", "claude-judge", "seat-homelab-chat", "coordinator"}
SEAT_WORDS = {"lead": "lead", "builder": "builder", "build": "builder", "implementation": "builder", "reviewer": "reviewer", "review": "reviewer",
              "planner": "planner", "plan": "planner", "coordinator": "coordinator"}
SEAT_LINE = re.compile(r"[\s#*_-]*seat\s*:[\s*_]*([a-z][a-z /-]*)", re.I)
NAME_ENDS = re.compile(r"\s-\s|\s(?:for|to|on|of|at|via|with|from|model|under|by|in|and)\s", re.I)

Thread = collections.namedtuple("Thread", "instance by_agent top_level scheduled brief")
UNKNOWN = Thread("", False, False, False, "")


def named_seat(brief):
    """The seat a first message names in a `Seat:` line, or ''. Only its first three lines with text count: further down, a brief quotes other seats' lines."""
    lines = [line for line in (brief or "").splitlines() if line.strip()][:3]
    match = next(filter(None, map(SEAT_LINE.match, lines)), None)
    if not match:
        return ""
    name = NAME_ENDS.split(match.group(1).strip() + " ")[0].strip().lower()
    known = [SEAT_WORDS[word] for word in re.split(r"[ /-]+", name) if word in SEAT_WORDS]
    return "lead" if "lead" in known else known[0] if known else name


def is_lead(thread):
    if INSTANCE_SEAT.get(thread.instance) == "lead":
        return True
    return thread.by_agent and thread.top_level and not thread.scheduled and thread.instance not in NOT_LEAD_INSTANCES and named_seat(thread.brief) in ("", "lead")


def seat_of(thread, session_instance=None):
    """lead, builder, reviewer, planner or coordinator; '' when the thread has none of these seats. The instance says it, else the lead rule, else the first message.
    A first message cannot make a lead of a helper or an automatic run.
    `session_instance` is where one session of the thread ran: a thread can move, and its older sessions keep the seat they ran under."""
    by_instance = INSTANCE_SEAT.get(session_instance) or INSTANCE_SEAT.get(thread.instance)
    if by_instance or is_lead(thread):
        return by_instance or "lead"
    named = named_seat(thread.brief)
    return named if named in SEAT_WORDS and named != "lead" else ""


def as_thread(instance, payload, first_message):
    """The Thread a stored thread row and the payload of its first user message describe. `first_message` is {} when it has none."""
    helper = (payload.get("lineage") or {}).get("relationshipToParent") or payload.get("delegatedFrom")
    return Thread(instance or payload.get("providerInstanceId") or "", payload.get("createdBy") == "agent", not helper, bool(first_message.get("scheduledTaskId")), first_message.get("text") or "")


class Seats:
    """The rule applied to the threads of an open T3 database. It only reads, one thread at a time and once each: a brief can be long and there are many threads."""

    def __init__(self, db):
        self.db, self.threads = db, {}

    def thread(self, thread_id):
        if thread_id not in self.threads:
            self.threads[thread_id] = self._read(thread_id)
        return self.threads[thread_id]

    def _read(self, thread_id):
        row = self.db.execute("SELECT provider_instance_id, payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", (thread_id,)).fetchone()
        if row is None:
            return UNKNOWN
        first = self.db.execute("SELECT payload_json FROM orchestration_v2_projection_messages WHERE thread_id = ? AND role = 'user' ORDER BY created_at, message_id LIMIT 1", (thread_id,)).fetchone()
        return as_thread(row[0], json.loads(row[1]), json.loads(first[0]) if first else {})

    def is_lead(self, thread_id):
        return is_lead(self.thread(thread_id))

    def seat_of(self, thread_id, session_instance=None):
        return seat_of(self.thread(thread_id), session_instance)

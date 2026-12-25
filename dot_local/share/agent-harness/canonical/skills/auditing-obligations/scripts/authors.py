"""Who wrote a user turn: `owner`, `agent` or `cannot_tell`.

A session record cannot say it for a session an agent host drives: the owner's turn and an agent's report carry the same fields. The only source today is
T3's own store, which keeps `createdBy` for every message of a thread. `read_t3` is the one place that knows its table and field names.

`Attribution(messages).who(text, time)` matches a turn to a message by exact text after `normal`. A message is used once. A turn takes a message created
at or before its own time. When the unused messages with that text disagree on the author, or there is none, the turn is `cannot_tell`: nothing is guessed.
"""
import collections
import datetime
import json
import os
import re
import sqlite3
import time

OWNER, AGENT, CANNOT_TELL = "owner", "agent", "cannot_tell"
CITATION_TAIL = re.compile(r"\n*<assistant_citations>.*", re.S)
CITATION_MARK = re.compile(r"\[assistant-quote-\d+\]|\[[^\]\n]*\]\(t3-citation://[^)\n]*\)")
STORE = ("userdata", "statev2.sqlite")
SQL = "select created_at, payload_json from orchestration_v2_projection_messages where thread_id = ? and role = 'user' order by created_at"
MSG_SQL = "select thread_id, role, created_at, payload_json from orchestration_v2_projection_messages where message_id = ?"
PREV_SQL = "select role, created_at, payload_json from orchestration_v2_projection_messages where thread_id = ? and created_at < ? order by created_at desc limit 1"
WHO = {"user": OWNER, "agent": AGENT}


class Unavailable(Exception):
    pass


def normal(text):
    return " ".join(CITATION_MARK.sub("", CITATION_TAIL.sub("", text)).split())


def parse(value):
    when = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return when.replace(tzinfo=datetime.timezone.utc) if when.tzinfo is None else when.astimezone(datetime.timezone.utc)


def t3_home(given=None):
    return os.path.expanduser(given or os.environ.get("T3CODE_HOME") or "~/.t3")


def read_t3(thread, home, limit):
    path = os.path.join(t3_home(home), *STORE)
    if not os.path.isfile(path):
        raise Unavailable(f"no T3 store at {path}")
    deadline = time.monotonic() + limit
    started = time.monotonic()
    db = None
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=min(limit, 2))
        db.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100)
        rows = db.execute(SQL, (thread,)).fetchall()
    except sqlite3.OperationalError as e:
        why = "the query ran past the time limit of %g s" % limit if "interrupt" in str(e) else str(e)
        raise Unavailable(f"the T3 store {path} could not be read: {why}")
    except sqlite3.DatabaseError as e:
        raise Unavailable(f"the T3 store {path} could not be read: {e}")
    finally:
        if db is not None:
            db.close()
    messages = []
    for created, payload in rows:
        try:
            p = json.loads(payload)
            if not isinstance(p["text"], str):
                raise TypeError("text")
            if not isinstance(created, str):
                raise TypeError("created_at")
            messages.append((parse(created), WHO.get(p["createdBy"], CANNOT_TELL), p["text"]))
        except (ValueError, KeyError, TypeError) as e:
            raise Unavailable(f"a message of thread {thread} in the T3 store has no readable {e!r} (T3's layout may have changed)")
    if not messages:
        raise Unavailable(f"the T3 store {path} holds no user messages for thread {thread}")
    return messages, round(time.monotonic() - started, 3)


def read_t3_messages(pointers, home=None, limit=60):
    """Fetch exact owner messages by (thread_id, message_id) pointers from T3's store, each with at most one immediately preceding message for context.

    Fails closed (Unavailable) when the store is missing or unreadable, any pointer is not found, belongs to a different thread, is not a user message,
    or was written by an agent (`createdBy == 'agent'`). Messages with no `createdBy` are kept as `cannot_tell`.
    """
    if not pointers:
        raise Unavailable("no T3 message pointers were given")
    path = os.path.join(t3_home(home), *STORE)
    if not os.path.isfile(path):
        raise Unavailable(f"no T3 store at {path}")
    deadline = time.monotonic() + limit
    started = time.monotonic()
    db = None
    found = []
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=min(limit, 2))
        db.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100)
        for thread_id, message_id in pointers:
            row = db.execute(MSG_SQL, (message_id,)).fetchone()
            if row is None:
                raise Unavailable(f"the T3 store {path} holds no message {thread_id}/{message_id}")
            row_thread, role, created, payload = row
            if row_thread != thread_id:
                raise Unavailable(f"message {message_id} belongs to thread {row_thread}, not {thread_id}")
            if role != "user":
                raise Unavailable(f"message {thread_id}/{message_id} has role {role!r}, not 'user'")
            try:
                p = json.loads(payload)
                if not isinstance(p, dict) or not isinstance(p.get("text"), str):
                    raise TypeError("text")
                if not isinstance(created, str):
                    raise TypeError("created_at")
                at = parse(created)
            except (ValueError, KeyError, TypeError) as e:
                raise Unavailable(f"message {thread_id}/{message_id} in the T3 store has no readable {e!r} (T3's layout may have changed)")
            created_by = p.get("createdBy")
            if created_by == "agent":
                raise Unavailable(f"message {thread_id}/{message_id} was written by an agent, not the owner")
            who = OWNER if created_by == "user" else CANNOT_TELL
            context = None
            prev = db.execute(PREV_SQL, (thread_id, created)).fetchone()
            if prev is not None:
                prev_role, prev_created, prev_payload = prev
                try:
                    prev_p = json.loads(prev_payload)
                    if isinstance(prev_p, dict) and isinstance(prev_p.get("text"), str) and isinstance(prev_created, str):
                        prev_who = AGENT if prev_role != "user" else WHO.get(prev_p.get("createdBy"), CANNOT_TELL)
                        context = {"at": parse(prev_created), "role": prev_role, "who": prev_who, "text": prev_p["text"]}
                except (ValueError, KeyError, TypeError):
                    context = None
            found.append({"thread_id": thread_id, "message_id": message_id, "at": at, "who": who, "text": p["text"], "context": context})
    except sqlite3.OperationalError as e:
        why = "the query ran past the time limit of %g s" % limit if "interrupt" in str(e) else str(e)
        raise Unavailable(f"the T3 store {path} could not be read: {why}")
    except sqlite3.DatabaseError as e:
        raise Unavailable(f"the T3 store {path} could not be read: {e}")
    finally:
        if db is not None:
            db.close()
    return found, round(time.monotonic() - started, 3)


class Attribution:
    def __init__(self, messages):
        self.unused = collections.defaultdict(list)
        for at, author, text in messages:
            self.unused[normal(text)].append((at, author))

    def who(self, text, at):
        pool = [m for m in self.unused.get(normal(text), []) if at is None or m[0] <= at]
        if not pool or len({author for _, author in pool}) != 1:
            return CANNOT_TELL
        self.unused[normal(text)].remove(pool[-1])
        return pool[-1][1]

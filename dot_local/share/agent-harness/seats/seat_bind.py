#!/usr/bin/env python3
"""PR create and merge guard for T3 threads (AGENT-312 PR 1). Standalone: nothing registers or calls this file yet, so no live behaviour changes.

Hook use: python3 -I -B seat_bind.py [--state DIR], with the PreToolUse payload (JSON) on stdin. Only --state is read; other arguments are ignored.

Output and exit: exit 0 allows the call. Exit 2 refuses it and writes one fixed line to stderr (message A or B below). Stdout is always empty.
No ids, paths or exception text are printed.

Protected calls are direct and deferred pull_request_create and pull_request_merge, under either T3 prefix, in any letter case. A deferred call is
tool_call with tool_input.name. A protected or unresolved call (malformed payload, a deferred name that is not a plain identifier, a nested tool_call)
is checked, and then:
- COORDINATOR_SEAT lead or coordinator, a thread that matches the Coordinator record, or a ledger row for the thread: refuse A;
- the ledger cannot answer (busy, locked, unreadable, missing, not a regular file, no table), or the thread id is malformed: refuse B;
- another seat, no seat and no thread, no state dir configured (not set up), or no row for the thread: allow.
Every other call is allowed at once. The ledger is opened once, read-only, with a zero timeout, so the check never waits.
"""
import os
import sys

PREFIXES = ("mcp__t3-code__", "mcp__t3_code_direct__")
PR_NAMES = ("pull_request_create", "pull_request_merge")
PR_FULL = frozenset(prefix + name for prefix in PREFIXES for name in PR_NAMES)
DISPATCH = frozenset(prefix + "tool_call" for prefix in PREFIXES)
SEATS_OTHER = frozenset(["planner", "builder", "builder_small", "reviewer", "computer", "scout", "homelab-chat"])
SAFE_ID = r"[A-Za-z0-9._:-]{1,200}"
MSG_A = "seat guard: PR create and merge go through pr-open or the merge gate; do not bypass this.\n"
MSG_B = "seat guard: role check unavailable; create and merge PRs through pr-open or the merge gate, or retry shortly.\n"
RESULT = {"allow": (0, ""), "bound": (2, MSG_A), "error": (2, MSG_B)}


def read_payload():
    """The parsed payload, or None when the text is not valid JSON. A failure to read stdin is not caught here: main() answers it."""
    import json
    raw = sys.stdin.buffer.read()
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def classify(payload):
    """"allow" for a call that cannot be protected; "check" for a protected or unresolved call."""
    import re
    if not isinstance(payload, dict) or not isinstance(payload.get("tool_name"), str):
        return "check"
    low = payload["tool_name"].casefold()
    if low in PR_FULL:
        return "check"
    if low not in DISPATCH:
        return "allow"
    tool_input = payload.get("tool_input")
    name = tool_input.get("name") if isinstance(tool_input, dict) else None
    if not isinstance(name, str) or not re.fullmatch(SAFE_ID, name):
        return "check"
    folded = name.casefold()
    if folded in PR_NAMES or folded in PR_FULL or folded == "tool_call" or folded in DISPATCH:
        return "check"
    return "allow"


def coordinator_record(env):
    """The Coordinator thread id as ask-owner.ts reads it (env first, then the state file), or None."""
    import re
    raw = env.get("AGENT_COORDINATOR_THREAD_ID", "").strip()
    if re.fullmatch(SAFE_ID, raw):
        return raw
    try:
        base = env.get("XDG_STATE_HOME", "") or os.path.join(os.path.expanduser("~"), ".local/state")
        with open(os.path.join(base, "agent-ops", "coordinator-thread-id"), encoding="utf-8") as handle:
            found = handle.read().strip()
    except Exception:
        return None
    return found if re.fullmatch(SAFE_ID, found) else None


def lookup(state, bare):
    """"bound" when the ledger has a lead workstream for t3:<bare>; "allow" on a confirmed miss; "error" when the ledger cannot answer."""
    import sqlite3
    import stat
    import urllib.parse
    row = None
    try:
        path = os.path.join(state, "ledger.sqlite")
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return "error"
        db = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True, timeout=0)
        try:
            row = db.execute("SELECT 1 FROM workstreams WHERE conversation = ? LIMIT 1", ("t3:" + bare,)).fetchone()
        finally:
            db.close()
    except Exception:
        return "error"
    return "bound" if row is not None else "allow"


def judge(env, state_arg):
    """"bound" (refuse A), "error" (refuse B) or "allow" for a call that classify() sent here."""
    import re
    seat = env.get("COORDINATOR_SEAT", "").strip()
    if seat in ("lead", "coordinator"):
        return "bound"
    if seat in SEATS_OTHER:
        return "allow"
    thread = env.get("T3CODE_THREAD_ID", "").strip()
    if not thread:
        return "allow"
    if not re.fullmatch(SAFE_ID, thread):
        return "error"
    bare = thread[3:] if thread.startswith("t3:") else thread
    record = coordinator_record(env)
    if record is not None and (record[3:] if record.startswith("t3:") else record) == bare:
        return "bound"
    state = env.get("COORDINATOR_STATE_DIR", "") or state_arg
    if not state:
        return "allow"
    return lookup(state, bare)


def role(env, state_arg):
    """The verdict judge() gives for a caller with this environment: "bound" (refuse A), "error" (refuse B) or "allow". The gh wrapper's role gate
    (scripts/gh-wrapper-lib/role_gate.py, AGENT-312 PR 2a) calls this one name; judge() itself is unchanged."""
    return judge(env, state_arg)


def _state_arg(argv):
    for index in range(len(argv) - 1):
        if argv[index] == "--state":
            return argv[index + 1]
    return ""


def _fault_verdict():
    """After a fault: allow only another seat, or no seat and no thread. An explicit lead or coordinator never fails open."""
    try:
        seat = os.environ.get("COORDINATOR_SEAT", "").strip()
        thread = os.environ.get("T3CODE_THREAD_ID", "").strip()
        if seat in SEATS_OTHER or (seat not in ("lead", "coordinator") and not thread):
            return "allow"
    except BaseException:
        pass
    return "error"


def main(argv):
    """(exit code, stderr text) for this call. A fault once the call is classified as protected or unresolved takes _fault_verdict()."""
    classified = None
    try:
        classified = classify(read_payload())
        if classified == "allow":
            return RESULT["allow"]
        return RESULT[judge(os.environ, _state_arg(argv))]
    except BaseException:
        if classified == "allow":
            return RESULT["allow"]
        return RESULT[_fault_verdict()]


if __name__ == "__main__":
    code, text = main(sys.argv)
    if text:
        try:
            os.write(2, text.encode("utf-8"))
        except Exception:
            pass
    sys.exit(code)

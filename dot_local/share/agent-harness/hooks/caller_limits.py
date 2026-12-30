"""Which T3 thread makes this tool call, and what that thread may use. One check for every Claude and Antigravity session on a personal machine.

    caller_limits.py --harness claude|antigravity   before every tool call (PreToolUse); the call is on stdin
    caller_limits.py --remind                       after a thread's history was shortened (SessionStart, `compact`): prints its role lines
    caller_limits.py --check-record                 can this T3 version's record still be read? Exit 1 and the reason when not. By hand after a T3 update:
                                                    python3 -I ~/.local/share/agent-harness/hooks/caller_limits.py --check-record

T3 puts the thread's id in T3CODE_THREAD_ID; a helper inside the session and a `claude -p` it starts carry the same id, so they have the same limits.
A session T3 did not start is not limited. The callers:
  homelab-chat  a thread of the homelab chat's own T3 project. It may make the calls homelab_chat_allowlist.py allows. Its project ids are in HOMELAB_FILE, on the
                machine that runs the chat. T3 runs these threads in approval-required mode, so a call that passes is answered with an explicit allow.
  read-only     a scheduled job (`run-steward` of stewards.ts) that is not in `lead_jobs` of seats.json; a thread a T3 schedule opened, whatever its brief says (a thread that
                only gets a scheduled message later is not one); a thread whose brief says `Seat: Scout`; a thread an agent or a workflow made that runs the model of
                reading helpers (`scout` in seat-models.json) and has no other `Seat:` line. It may use READ_ONLY_TOOLS. The shell is one of them, so this stops the
                writing tools, not every write.
  normal        everybody else. Only Antigravity's own `schedule` is refused. A helper T3 shows as a thread of its own has its parent's answer. The notice relay (RELAY_FILE,
                docs/container-mode.md) is normal by its id alone, read at every call, so that notices still go out when the record cannot be read.
  unknown       the record cannot say, on the machine that runs the homelab chat. Every call is refused.
The answer is fixed at the thread's first call and saved in ~/.local/state/agent-harness/callers. It is looked up again when HOMELAB_FILE or seats.json (`lead_jobs`) is newer
than it. When that fails, the saved answer stands, with a line in guard.jsonl.
With no saved answer and no readable record, a thread a workflow started is read-only and any other is normal (unknown on the homelab chat's machine). Each such call
leaves a line in guard.jsonl and a failure row in workflows.jsonl. The watchdog tells the Coordinator, once for as long as it lasts.
A check that hangs is refused (guard_deadline.py). When this file is missing or crashes, the command that runs it decides (.chezmoitemplates/caller_limits_command).
"""
import os
import re
import signal
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
CONFIG = os.path.expanduser("~/.config/agent-harness")
STATE = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
SEATS_FILE = os.path.join(HARNESS, "seats/seats.json")
HOMELAB_FILE = "/etc/agent-harness/homelab-chat.json"  # {"projectIds": ["..."]}. A fixed path, the same one as in caller_limits_command: nothing a thread can set changes which file is read
RELAY_FILE = os.path.join(STATE, "agent-ops/coordinator-relay-thread-id")  # the relay's thread id, then an environment id
DEADLINE_S = 15
HOMELAB, READ_ONLY, NORMAL, UNKNOWN = "homelab-chat", "read-only", "normal", "unknown"
READ_ONLY_TOOLS = frozenset("Agent Bash Glob Grep Monitor Read Skill Task ToolSearch WebFetch WebSearch mcp__t3-code__t3_submit_output".split())
# Antigravity's names for the same tools, where antigravity_payload.py has no mapping. T3's tool_search only finds a tool's name; a job there needs it to hand in its result.
ANTIGRAVITY_TOOLS = {"view_file": "Read", "list_dir": "Glob", "find_by_name": "Glob", "file_search": "Grep", "grep_search": "Grep", "search_web": "WebSearch",
                     "read_url_content": "WebFetch", "manage_task": "Monitor", "invoke_subagent": "Agent", "mcp__t3-code__tool_search": "ToolSearch"}
SCOUT = re.compile(r"seat\s*:[\s*_`]*scout", re.I)
BRIEF_TOP = 600  # T3 can put words of its own before a brief
MORE_SEATS = {"computer", "main", "reviewers"}  # seats thread_seats.py has no word for
FIX = "If this thread has to change things, start a new one whose brief says what it is on the first line, for example `Seat: Builder`."


def load(name, folder=HERE):
    """A module compiled from its file, so that no planted module or cached copy of that name can stand in for it."""
    path = os.path.join(folder, name + ".py")
    module = types.ModuleType(name)
    module.__file__ = path
    with open(path, "rb") as handle:
        exec(compile(handle.read(), path, "exec"), module.__dict__)
    return module


def read_json(path):
    import json
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def field(path, key):
    """One key of a JSON file. The error names the file: an install that is one file behind has to be readable in the log."""
    try:
        return read_json(path)[key]
    except (KeyError, TypeError):
        raise LookupError("%s has no %s" % (path, key)) from None


def append(path, row):
    import json
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError:
        pass  # the answer stands without its log line


def log(action, conversation=None, **more):
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    append(os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(STATE, "agent-harness/guard.jsonl"), {"ts": now, "action": action, "rule": "caller-limits", **more})
    if action == "record-unreadable":
        row = {"utc": now, "workflow": "caller-limits", "action": "read-t3-record", "outcome": "record-read-failed", "detail": "T3's record did not say which thread made a tool call; guard.jsonl has the reason"}
        if conversation is not None:  # the same row as in blood/pace-check: one break, one message
            row.update(detail="T3's record does not name a Google chat", conversation=conversation)
        append(os.path.join(STATE, "agent-ops/workflows.jsonl"), row)


def open_record():
    import sqlite3  # here: a call with a saved answer does not need it
    from urllib.parse import quote
    path = os.path.join(os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3"), "userdata/statev2.sqlite")
    return sqlite3.connect("file:%s?mode=ro" % quote(path), uri=True, timeout=1)


def seat_reader():
    return load("thread_seats", os.path.join(HARNESS, "canonical/skills/auditing-obligations/scripts"))


def seat_in(brief, seats):
    """`scout`, another seat's name, or '' when the top of a first message names no seat this machine knows."""
    top = brief[:BRIEF_TOP]
    line = next(filter(seats.named_seat, top.splitlines()), "")
    name = seats.named_seat(line)
    if not SCOUT.search(line) and (name in seats.SEAT_WORDS or MORE_SEATS & set(re.split(r"[ /-]+", name))):
        return name
    return "scout" if SCOUT.search(top) else ""


def classify(db, thread_id):
    """The caller T3's record describes. Raises when the record does not hold what this needs: a T3 update may have changed its shape."""
    import json
    thread = json.loads(db.execute("SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", (thread_id,)).fetchone()[0])
    if os.path.exists(HOMELAB_FILE) and thread["projectId"] in field(HOMELAB_FILE, "projectIds"):
        return HOMELAB
    if thread_id.startswith("thread:subagent:"):  # T3's own row for a helper: its parent's limits, whatever model it runs
        parent = thread["lineage"]["parentThreadId"]
        kind, current = saved_answer(parent)
        return kind if current else classify(db, parent)
    run = thread.get("workflowRun")
    if run or thread_id.startswith("workflow:"):
        if run["step"].startswith("run-steward"):
            if run["workflow"] not in field(SEATS_FILE, "lead_jobs"):
                return READ_ONLY
            if thread_id.startswith("workflow:"):  # the job itself, whatever its first message says. The helpers it starts carry its name too: their own brief decides
                return NORMAL
    seats = seat_reader()
    first = seats.Seats(db).thread(thread_id)
    if not first.brief.strip():
        raise LookupError("the thread has no first message")
    seat = seat_in(first.brief, seats)
    if seat == "scout" or first.scheduled:
        return READ_ONLY
    made_by, model = thread["createdBy"], thread["modelSelection"]["model"]
    if seat or made_by == "user" or model != field(os.path.join(CONFIG, "seat-models.json"), "scout")["model"]:
        return NORMAL
    return READ_ONLY


def answer_file(thread_id):
    import hashlib
    return os.path.join(STATE, "agent-harness/callers", hashlib.sha256(thread_id.encode()).hexdigest())


def saved_answer(thread_id):
    """(the kind or None, is it newer than the files it came from)"""
    path = answer_file(thread_id)
    try:
        with open(path) as handle:
            kind = handle.read()
        if kind in (HOMELAB, READ_ONLY, NORMAL):
            saved = os.path.getmtime(path)
            return kind, not any(os.path.exists(file) and os.path.getmtime(file) > saved for file in (HOMELAB_FILE, SEATS_FILE))
    except OSError:
        pass
    return None, False


def save_answer(thread_id, kind):
    path = answer_file(thread_id)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open("%s.%d" % (path, os.getpid()), "w") as handle:
            handle.write(kind)
        os.replace(handle.name, path)
    except OSError:
        pass  # the next call reads the record again


def without_record(thread_id):
    if os.path.exists(HOMELAB_FILE):
        return UNKNOWN
    return READ_ONLY if not thread_id or thread_id.startswith("workflow:") else NORMAL  # a thread without a name may be a read-only job


def is_relay(thread_id):
    """RELAY_FILE names this thread. As in readRelay of ask-owner.ts, a file without exactly two lines counts as no file."""
    try:
        with open(RELAY_FILE, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except (OSError, ValueError):
        return False
    return len(lines) == 2 and all(lines) and lines[0] == thread_id


def caller(thread_id, conversation=None):
    if is_relay(thread_id):
        return NORMAL
    saved, current = saved_answer(thread_id)
    kind = saved
    if not current:
        try:
            db = open_record()
            try:
                kind = classify(db, thread_id)
            finally:
                db.close()
            save_answer(thread_id, kind)
        except Exception as err:
            kind = saved or without_record(thread_id)
            log("saved-answer-kept" if saved else "record-unreadable", conversation, thread=thread_id, caller=kind, reason=("%s: %s" % (type(err).__name__, err))[:200])
    return kind


def claude_call(harness, data):
    """The call as {tool_name, tool_input}, in Claude's names."""
    if harness != "antigravity":
        return data
    call = data["toolCall"]
    mapped = load("antigravity_payload").core_payload(call["name"], call.get("args"), data.get("cwd")) or {"tool_name": call["name"], "tool_input": call.get("args")}
    return dict(mapped, tool_name=ANTIGRAVITY_TOOLS.get(mapped["tool_name"], mapped["tool_name"]))


def refusal(kind, call, harness="claude"):
    """Why this caller may not make this call ({tool_name, tool_input}, in Claude's names), or None. Its answer comes from its arguments alone: no record, no log."""
    tool = call["tool_name"]
    # Remove when T3 closes the turn itself (https://github.com/pingdotgg/t3code/issues/41467) or Antigravity can disable schedule.
    if kind in (NORMAL, READ_ONLY) and harness == "antigravity" and tool == "schedule":
        return "Antigravity's schedule holds the T3 turn open. Use `run-and-wake -- sleep SECONDS` and end your turn."
    if kind == NORMAL:
        return None
    if kind == UNKNOWN:
        return ("T3's record does not say which thread this is, so no tool runs on this machine until it does. Stop and tell your lead: "
                "the reason is in ~/.local/state/agent-harness/guard.jsonl (record-unreadable).")
    if kind == READ_ONLY:
        return None if tool in READ_ONLY_TOOLS else "%s is not on the list of a read-only thread (a reading helper, or a scheduled job that reads). Put what you found in your last message. %s" % (tool, FIX)
    chat = load("homelab_chat_allowlist")
    try:
        chat.decide(call)
    except chat.Deny as err:
        return "homelab-chat tool list: denied. %s." % err
    return None


def judge(kind, harness, raw):
    import json
    try:
        call = claude_call(harness, json.loads(raw))
        tool, why = call["tool_name"], refusal(kind, call, harness)
    except Exception as err:  # a limited thread's call that cannot be read does not run
        if kind == NORMAL:
            return None
        tool, why = "?", "this call could not be checked (%s)." % type(err).__name__
    if kind == HOMELAB:
        load("homelab_chat_allowlist").log(tool, "denied" if why else "allowed", why or "on the list")
    if why:
        log("refuse", caller=kind, tool=str(tool)[:80], thread=os.environ.get("T3CODE_THREAD_ID", ""))
    return why and "Refused: " + why


def answer(harness, kind, why, raw):
    """What to print, in the harness's own form. Only the homelab chat gets an explicit allow; for the rest a pass leaves the harness's own rules in charge."""
    allow = kind == HOMELAB and not why
    if harness == "antigravity":
        import json
        if why:
            return json.dumps({"decision": "deny", "reason": why})
        if allow:
            return json.dumps({"decision": "allow"})
        return json.dumps(load("antigravity_payload").pass_answer(raw))
    if not why and not allow:
        return ""
    import json
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny" if why else "allow", "permissionDecisionReason": why or "on the homelab chat's list"}})


def codex_thread_id(raw):
    """Resolve a Codex hook's stdin `session_id` to its T3 thread id (Codex runs a shared app-server so hooks inherit no T3CODE_THREAD_ID)."""
    import json
    try:
        session_id = json.loads(raw).get("session_id") if raw.strip() else ""
    except (ValueError, AttributeError):
        return ""
    if not isinstance(session_id, str) or not session_id:
        return ""
    db = open_record()
    try:
        indexed = ("SELECT thread_id FROM orchestration_v2_projection_provider_threads "
                   "WHERE driver = ? AND provider_instance_id = ? "
                   "AND (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END) = ? LIMIT 1")
        row = db.execute(indexed, ("codex", "codex", session_id)).fetchone()
        if row:
            return row[0]
        fallback = ("SELECT thread_id FROM orchestration_v2_projection_provider_threads "
                    "WHERE driver = 'codex' AND (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END) = ? "
                    "ORDER BY updated_at DESC LIMIT 1")
        row = db.execute(fallback, (session_id,)).fetchone()
        if row:
            return row[0]
        log("no-reminder", reason="codex-session-unmatched", session=session_id)
        return ""
    finally:
        db.close()


def in_t3_antigravity(harness):
    """T3 started this Antigravity: it runs in one of T3's own profile folders. One started by hand has no T3 thread to find."""
    return harness == "antigravity" and "/userdata/providers/antigravity/" in os.environ.get("GEMINI_HOME", "")


def adopt_antigravity_thread(raw):
    """Puts the T3 thread of an Antigravity hook in T3CODE_THREAD_ID, for this hook and all it starts. Since 30 December 2026 T3 runs all Antigravity chats in one process, which cannot carry
    one chat's id. The hook's stdin names the program's main conversation, also in a helper, and T3's record says which thread that is. When it does not, nothing is guessed: the id stays empty. Returns that conversation."""
    import json
    if os.environ.get("T3CODE_THREAD_ID") or not in_t3_antigravity("antigravity"):
        return ""
    root = ""
    try:
        root = json.loads(raw).get("rootConversationId")
        db = open_record()
        try:
            row = isinstance(root, str) and root and db.execute(
                "SELECT thread_id FROM orchestration_v2_projection_provider_threads WHERE driver = 'antigravity' "
                "AND (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END) = ? ORDER BY updated_at DESC LIMIT 1", (root,)).fetchone()
        finally:
            db.close()
        if row and row[0]:
            os.environ["T3CODE_THREAD_ID"] = row[0]
    except Exception:
        pass  # main() gives an unknown thread the limits of a read-only job and raises the alert
    return root if isinstance(root, str) else ""


def restart_messages(db, thread_id):
    """The first message after each time the thread started again with an empty history (T3's `freshContext`), the newest first."""
    import json
    rows = db.execute("SELECT m.payload_json FROM orchestration_v2_projection_runs AS r JOIN orchestration_v2_projection_messages AS m ON m.message_id = json_extract(r.payload_json, '$.userMessageId') "
                      "WHERE r.thread_id = ? AND json_extract(r.payload_json, '$.freshContext') = 1 AND json_extract(r.payload_json, '$.startedAt') IS NOT NULL ORDER BY r.ordinal DESC", (thread_id,)).fetchall()
    return [text for (raw,) in rows if (text := json.loads(raw).get("text"))]


def remind(thread_id):
    """The top of the message the thread's present history starts with, which names its seat and its files. When a restart names no seat, as the Coordinator's does not, the thread keeps the last one
    named before it. Main's messages name no seat, so its thread id tells. '' for any other thread that names none."""
    seats = seat_reader()
    db = open_record()
    try:
        starts = [*restart_messages(db, thread_id), seats.Seats(db).thread(thread_id).brief]
    finally:
        db.close()
    brief, name = starts[0], next(filter(None, map(seats.named_seat, starts)), "")
    if not name:
        if thread_id != load("land-evidence", os.path.join(HARNESS, "workflow_clients")).main_thread_id():
            return ""
        return "Your history was just shortened. You are Main. Before you do anything else, read again, in full: %s." % os.path.join(HARNESS, "seats/main.md")
    lines = [line.strip()[:BRIEF_TOP] for line in brief.splitlines() if line.strip()][:3]
    playbook = os.path.join(HARNESS, "seats", re.split(r"[ /-]+", name)[0] + ".md")
    files = "every file named there" + (", and " + playbook if os.path.exists(playbook) else "") + (", and ~/.local/share/coordinator-workspace/STATE.md" if name == "coordinator" else "")
    return "Your history was just shortened. Your first message began:\n\n%s\n\nThat is still your role. Before you do anything else, read again, in full: %s." % ("\n".join(lines), files)


def check_record():
    """Raises when the newest threads of each kind cannot be told apart any more."""
    import json
    db = open_record()
    try:
        newest = ("SELECT thread_id FROM orchestration_v2_projection_threads AS t WHERE thread_id LIKE ? AND EXISTS "
                  "(SELECT 1 FROM orchestration_v2_projection_messages WHERE thread_id = t.thread_id AND role = 'user') ORDER BY created_at DESC LIMIT 5")
        for like in ("workflow:%", "%"):
            for (thread_id,) in db.execute(newest, (like,)).fetchall():
                classify(db, thread_id)
        for (raw,) in db.execute("SELECT payload_json FROM orchestration_v2_projection_provider_threads WHERE driver = 'codex' ORDER BY updated_at DESC LIMIT 5").fetchall():
            payload = json.loads(raw)
            if payload.get("status") == "not_loaded" and payload.get("nativeThreadRef") is None:
                continue
            native_id = payload["nativeThreadRef"]["nativeId"]
            if not isinstance(native_id, str) or not native_id:
                raise ValueError("codex provider thread has no nativeThreadRef.nativeId")
    finally:
        db.close()


def main(argv):
    if argv == ["--check-record"]:
        try:
            check_record()
        except Exception as err:
            print("caller_limits.py cannot read T3's record: %s: %s" % (type(err).__name__, err), file=sys.stderr)
            return 1
        return 0
    thread_id = os.environ.get("T3CODE_THREAD_ID", "")
    if argv == ["--remind"]:
        try:
            if not thread_id and not sys.stdin.isatty():
                thread_id = codex_thread_id(sys.stdin.read())
            if thread_id:
                text = remind(thread_id)
                if text:
                    print(text)
        except Exception as err:
            log("no-reminder", thread=thread_id, reason=type(err).__name__)
        return 0
    harness = argv[1]
    load("guard_deadline").arm("caller check", DEADLINE_S)
    raw = sys.stdin.read()
    if harness == "antigravity":
        conversation = adopt_antigravity_thread(raw)
        thread_id = os.environ.get("T3CODE_THREAD_ID", "")
    unknown = in_t3_antigravity(harness) and not thread_id
    kind = NORMAL
    if thread_id or unknown or os.path.exists(HOMELAB_FILE) and any(name.startswith("T3CODE_") for name in os.environ):
        kind = caller(thread_id, conversation if unknown else None)
    why = judge(kind, harness, raw) if kind != NORMAL or (thread_id and harness == "antigravity") else None
    if why and unknown:
        why += " T3's record does not say which chat this is, so it has the limits of a read-only job until it does. Try once more, then stop and tell your lead."
    signal.setitimer(signal.ITIMER_REAL, 0)
    out = answer(harness, kind, why, raw)
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

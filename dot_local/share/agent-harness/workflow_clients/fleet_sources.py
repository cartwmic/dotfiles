"""Read-only sources of the owner's check-in (fleet-view). mistakes-report also counts land's results with it.

Reads T3's statev2.sqlite strictly read-only (?mode=ro, PRAGMA query_only=1,
150 ms busy timeout), coordinator/actions.jsonl, agent-ops/workflows.jsonl, and
coordinator-workspace/STATE.md. Never mutates any file or database.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import unquote_plus

DEFAULT_DB = Path.home() / ".t3/userdata/statev2.sqlite"
DEFAULT_HQ_ROOT = Path.home() / ".local/share/coordinator-workspace"
DEFAULT_STATE_MD = DEFAULT_HQ_ROOT / "STATE.md"
THREAD_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")
WORKING_STATUSES = frozenset({"running", "starting", "preparing", "queued"})
IDLE_FOLD = timedelta(hours=24)
# The outcomes of watchdog and steward rows that the check-in leaves out. Every other outcome is shown, a new or unknown one too.
# A word belongs here only when nobody needs to act on it: nothing was wrong, or the run goes on and any finding has its own row.
# tests/fleet-view/test_fleet_sources.py reads the code that writes these rows and fails on a word nobody has sorted yet.
ROUTINE_OUTCOMES = frozenset({
    # Nothing found, or nothing to do this time.
    "ok", "healthy", "quiet", "proof", "precheck-quiet",
    "skipped-concurrent", "skipped-disabled", "skipped-interval", "skipped-transient", "skipped-weekday",
    # Found, and followed by a row of its own, an open card or a message to the Coordinator.
    "candidates", "info-logged", "seen", "told", "reminded", "told-coordinator", "suppressed", "carded",
    "ask-notified", "ask-answered", "ask-timeout", "open-carded", "warned",
    # Over, delivered or saved.
    "cleared", "open-cleared", "sent", "delivered", "run-end-notified", "relay-confirmed", "thread-saved",
    # Which model a run took and what it cost: for whoever looks it up.
    "model-chosen", "run-cost",
    # The watchdog wrote these until 24 December 2026, one for nearly every message. They stay here until those rows are older than a check-in looks back.
    "confirmed", "superseded", "judged", "left", "skipped",
    # A lookup failed and the step went on without it: the gate is still tracked.
    "owner-lookup-error",
    # Somebody switched the allowance warning off.
    "off",
    # The relay's reply could not be read this time: the next scan reads again, and the watchdog reports the fault itself when it lasts.
    "relay-read-error",
    # The relay had not answered in time. The watchdog settles the notice later: a lost one then gets its own row, which is shown.
    "relay-queued-timeout",
})
ALERT_DETAIL_MAX = 240  # characters of a row's text that an alert shows
EMPTY_STATE = ["# Coordinator State", "None."]  # STATE.md with nothing to say: these two lines and no others


# ---- pure parsers and classifiers (no I/O) ----------------------------------


def parse_time(text):
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def in_window(when, cutoff=None, until=None):
    """Half-open: cutoff <= when < until, so a window can end where the next one starts. A bound of None is open."""
    return (cutoff is None or when >= cutoff) and (until is None or when < until)


def utc_stamp(when):
    """The full-precision UTC text of an instant. parse_time reads it back unchanged."""
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def coordinator_dir(env_var):
    """Resolve the coordinator state directory from env_var or $XDG_STATE_HOME/coordinator."""
    given = os.environ.get(env_var)
    if given:
        return Path(given)
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "coordinator"


def is_lead_thread(thread_id, payload, *, coordinator_id=None, steward_ids=frozenset()):
    """Discover workstream lead threads purely by structure, never by id prefix or provider instance.

    Coordinator decision 6329 (2026-12-20, two-way): keeps `createdBy == 'agent'` only,
    excluding system workflow steps, person-started threads (Main and others), threads with
    a parent in lineage, the pinned Coordinator, and registered steward threads.
    """
    if not isinstance(thread_id, str) or not thread_id:
        return False
    if coordinator_id and thread_id == coordinator_id:
        return False
    if thread_id in steward_ids:
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("createdBy") != "agent":
        return False
    lineage = payload.get("lineage")
    if isinstance(lineage, dict) and lineage.get("parentThreadId"):
        return False
    return True


def is_idle_thread(thread):
    """A thread is idle only when no work or wait is pending."""
    status = thread.get("status")
    return not (status in WORKING_STATUSES or status == "waiting"
                or thread.get("pendingBackgroundTasks") or thread.get("blockedOnThreadWait"))


def normalize_prs(raw_prs):
    """Normalize payload.pullRequests into one list of small records."""
    if not isinstance(raw_prs, list):
        return []
    out = []
    for pr in raw_prs:
        if not isinstance(pr, dict):
            continue
        num = pr.get("number")
        if type(num) is not int or num <= 0:
            continue
        snap = pr.get("snapshot") if isinstance(pr.get("snapshot"), dict) else {}
        state = snap.get("state")
        if state is not None:
            state = str(state).lower()
        out.append({
            "repository": str(pr.get("repository") or ""),
            "number": num,
            "url": pr.get("url") or "",
            "state": state,
            "host": pr.get("host") or "",
            "title": str(snap.get("title") or ""),
        })
    return out


def normalize_background_tasks(raw):
    return [task for task in raw if isinstance(task, dict)] if isinstance(raw, list) else []


def normalize_open_pr_count(prs, raw_count):
    count = raw_count if type(raw_count) is int and raw_count >= 0 else 0
    return max(count, sum(1 for pr in prs if pr["state"] == "open"))


def json_object(raw_json):
    """The JSON object in this text, or an empty one."""
    try:
        found = json.loads(raw_json) if raw_json else None
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


FYI_SECTION = re.compile(r"^##\s+Unsent\s+FYIs\b[^\n]*(?:\n|\Z)(.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL | re.IGNORECASE)


NOTE_BULLET = re.compile(r"^\s*[-*+](?:\s+(.*))?$")
NOTE_SUBHEADING = re.compile(r"^ {0,3}#{1,6}\s")


def parse_unsent_fyis(state_md_text):
    """Every note under `## Unsent FYIs` in STATE.md, whole and in file order, without mutating the file.

    The heading may have words after it, such as `(not shown yet)`. A bullet, a paragraph and a sub-heading line are each one note.
    An indented paragraph after a blank line is part of the note before it. A note that is only "None", "Nothing" or "n/a" is left out.

    Returns each note on one line.
    """
    if not isinstance(state_md_text, str) or not state_md_text.strip():
        return []
    match = FYI_SECTION.search(state_md_text)
    if not match:
        return []
    items = []
    current = []
    after_blank = False

    def flush():
        if not current:
            return
        body = " ".join(" ".join(current).split()).strip()
        current.clear()
        if not body or body.lower().rstrip(".") in ("none", "nothing", "n/a"):
            return
        items.append(body)

    for line in match.group(1).splitlines():
        bullet = NOTE_BULLET.match(line)
        if bullet:
            flush()
            current.append(bullet.group(1) or "")
        elif NOTE_SUBHEADING.match(line):
            flush()
            current.append(line.strip())
            flush()
        elif line.strip():
            if after_blank and not line[0].isspace():
                flush()
            current.append(line.strip())
        after_blank = not line.strip()
    flush()
    return items


def is_terminal_result(row):
    """A result that ends a land or override: a refusal, or a landing with or without its evidence."""
    return (row.get("action"), row.get("outcome")) in (("land", "refused"), ("land", "merged"), ("owner-override", "approved"))


def has_evidence(row):
    """Whether a landing has what change/CONTRACT.md requires: the full merge hash, and for an override its card and reason. A refusal needs none."""
    if row["outcome"] == "refused":
        return True
    needed = ("card", "reason") if row["action"] == "owner-override" else ()
    return (re.fullmatch(r"[0-9a-f]{40}", str(row.get("merge_sha") or "")) is not None
            and all(isinstance(row.get(key), str) and row[key].strip() for key in needed))


def parse_actions_lines(lines, cutoff=None, *, until=None):
    """The newest valid result per receipt (see receipt_ids) with cutoff <= time < until, as {"merged": [...], "refused": [...]}, newest first.

    A merge wins a tie with a refusal. A landing without its evidence is in neither list.
    """
    newest = {}
    for line in lines:
        if not isinstance(line, str) or '"result"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("stage") != "result" or not is_terminal_result(row):
            continue
        outcome = row["outcome"]
        ts = parse_time(row.get("ts"))
        # The window applies before the newest result is picked: a later one must not hide the one that belongs to this window.
        if ts is None or not in_window(ts, cutoff, until) or not has_evidence(row):
            continue
        prs = row.get("prs")
        rec = {
            "dt": ts, "change_id": str(row.get("change_id") or ""), "run": str(row.get("run") or ""),
            "action": row["action"], "outcome": outcome, "repo": str(row.get("repo") or ""),
            "prs": [p for p in prs if type(p) is int] if isinstance(prs, list) else [],
            "merge_sha": str(row.get("merge_sha") or ""),
            "failed_stage": str(row.get("failed_stage") or ""),
            "reason": str(row.get("reason") or ""),
        }
        key = json.dumps(receipt_ids(rec))
        prev = newest.get(key)
        if not prev or (prev["dt"], prev["outcome"] != "refused") < (ts, outcome != "refused"):
            newest[key] = rec
    recent = sorted(newest.values(), key=lambda r: (r["dt"], r["outcome"] != "refused"), reverse=True)
    return {"merged": [r for r in recent if r["outcome"] != "refused"], "refused": [r for r in recent if r["outcome"] == "refused"]}


ALERT_WORKFLOWS = ("watchdog", "steward")
WORKFLOW_FIELD = re.compile(r'"workflow"\s*:\s*"(?:%s)' % "|".join(ALERT_WORKFLOWS))
OUTCOME_FIELD = re.compile(r'"outcome"\s*:\s*"([^"]*)"')


def is_routine_outcome(outcome):
    return outcome.lower() in ROUTINE_OUTCOMES


def may_hold_alert(line):
    """Cheap check before JSON parsing: parsing every record of this growing log is slow.

    It drops a watchdog or steward line only when every outcome on it is routine. A line whose outcome it cannot find goes on to the parser.
    """
    if ('"watchdog' not in line and '"steward' not in line) or not WORKFLOW_FIELD.search(line):
        return False
    outcomes = OUTCOME_FIELD.findall(line)
    return not outcomes or not all(map(is_routine_outcome, outcomes))


def parse_workflow_alerts(lines, cutoff=None, until=None):
    """The watchdog and steward rows in the window whose outcome is not routine, newest first. A detail is cut to ALERT_DETAIL_MAX: a `flagged` row holds a whole report."""
    alerts = []
    for line in lines:
        if not isinstance(line, str) or not may_hold_alert(line):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        workflow = str(row.get("workflow") or "")
        if not workflow.startswith(ALERT_WORKFLOWS):
            continue
        ts = row.get("utc") or row.get("ts")
        dt = parse_time(ts)
        if dt is None or not in_window(dt, cutoff, until):
            continue
        outcome = str(row.get("outcome") or "no outcome")
        if is_routine_outcome(outcome):
            continue
        alerts.append({
            "ts": ts, "dt": dt,
            "workflow": workflow,
            "action": str(row.get("action") or row.get("stage") or ""),
            "outcome": outcome,
            "detail": " ".join(str(row.get("detail") or row.get("reason") or row.get("summary") or "").split())[:ALERT_DETAIL_MAX],
        })
    alerts.sort(key=lambda r: r["dt"], reverse=True)
    return alerts


def unreadable_threads_error(thread_ids):
    """One source error naming the thread rows whose payload is not a JSON object, or None. IDs only, never a title."""
    if not thread_ids:
        return None
    shown = ", ".join(thread_ids[:3])
    more = " and %d more" % (len(thread_ids) - 3) if len(thread_ids) > 3 else ""
    return "statev2.sqlite: %d thread%s could not be decoded: %s%s" % (len(thread_ids), "" if len(thread_ids) == 1 else "s", shown, more)


def receipt_ids(rec):
    """Which receipt this is, for choosing the newest result. Without a run or change ID, its own details name it."""
    ids = {"change_id": rec["change_id"], "run": rec["run"], "action": rec["action"]}
    if not (rec["change_id"] or rec["run"]):
        ids.update(repo=rec["repo"], prs=rec["prs"], ts=utc_stamp(rec["dt"]), outcome=rec["outcome"], merge_sha=rec["merge_sha"],
                   failed_stage=rec["failed_stage"], reason_sha256=hashlib.sha256(rec["reason"].encode("utf-8", "replace")).hexdigest()[:16])
    return ids


# ---- thin read-only adapters ------------------------------------------------


def connect_ro(db_path):
    """Open T3 SQLite strictly read-only with query_only=1 and 150 ms busy timeout."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=0.15)
    con.execute("PRAGMA query_only=1")
    con.execute("PRAGMA busy_timeout=150")
    return con


def coordinator_thread_id(agent_ops_dir):
    """(ID, error): a valid Coordinator override, then the agent-ops file, or an empty ID. A missing file is no error; a damaged one is."""
    env = os.environ.get("AGENT_COORDINATOR_THREAD_ID", "").strip()
    if THREAD_ID.fullmatch(env):
        return env, None
    try:
        found = (Path(agent_ops_dir) / "coordinator-thread-id").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "", None
    except (OSError, UnicodeDecodeError) as error:
        return "", "coordinator-thread-id: %s" % error
    return (found, None) if THREAD_ID.fullmatch(found) else ("", "coordinator-thread-id: holds no valid thread ID")


def load_steward_ids(agent_ops_dir):
    """(IDs, error). A missing file is no error. With a damaged entry, the usable IDs are kept and the error says so."""
    path = Path(agent_ops_dir) / "steward-threads.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset(), None
    except (OSError, ValueError) as error:
        return frozenset(), "steward-threads.json: %s" % error
    if not isinstance(data, dict):
        return frozenset(), "steward-threads.json: expected an object"
    ids = [v for v in data.values() if isinstance(v, str) and v]
    bad = len(data) - len(ids)
    return frozenset(ids), "steward-threads.json: %d of %d entries hold no thread ID" % (bad, len(data)) if bad else None


def _last_message_text(con, thread_id):
    """The newest assistant message. julianday() handles offsets but stops at milliseconds, so ties go to the finer fraction, then the ID."""
    row = con.execute(
        """
        SELECT json_extract(payload_json, '$.text')
        FROM orchestration_v2_projection_messages
        WHERE thread_id = ? AND role = 'assistant'
        ORDER BY julianday(created_at) DESC, CAST('0' || substr(created_at, 20) AS REAL) DESC, message_id DESC
        LIMIT 1
        """,
        (thread_id,),
    ).fetchone()
    return str(row[0] or "") if row and row[0] is not None else ""


def _unreadable_thread_ids(con):
    """Live threads whose payload is not a JSON object, settled or not: the settledAt filter reads such a row as never settled.

    A readable thread has a root ID, so T3's root-thread index leaves only bad rows to check and no payload is decoded.
    The result is the same without that index, only slower. Both conditions hold for every bad row.
    """
    return [tid for tid, in con.execute(
        """
        SELECT t.thread_id
        FROM orchestration_v2_projection_threads t
        WHERE t.deleted_at IS NULL AND t.archived_at IS NULL
          AND (CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.lineage.rootThreadId') END) IS NULL
          AND (CASE WHEN json_valid(t.payload_json) THEN json_type(t.payload_json) END) IS NOT 'object'
        ORDER BY t.thread_id
        """
    )]


def _latest_run_status(con, thread_id):
    row = con.execute(
        """
        SELECT status
        FROM orchestration_v2_projection_runs
        WHERE thread_id = ?
        ORDER BY ordinal DESC
        LIMIT 1
        """,
        (thread_id,),
    ).fetchone()
    return str(row[0]) if row and row[0] else "completed"


def _environment_id(db_path):
    """Read T3's sibling environment-id file for clickable t3-thread://v2 links, or '' if absent."""
    env_file = Path(db_path).resolve().parent / "environment-id"
    try:
        value = env_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    return value if re.fullmatch(r"[A-Za-z0-9._:-]+", value) else ""


def _thread_link(env_id, thread_id):
    return "t3-thread://v2/%s/%s" % (env_id, thread_id) if env_id else ""


def _thread_dict(thread_id, title, updated_at, payload, workspace_root, status, env_id):
    prs = normalize_prs(payload.get("pullRequests"))
    return {
        "threadId": thread_id,
        "title": title or payload.get("title") or thread_id,
        "settledAt": payload.get("settledAt"),
        "updatedAt": updated_at or payload.get("updatedAt"),
        "workspaceRoot": workspace_root or "",
        "link": _thread_link(env_id, thread_id),
        "status": status or "completed",
        "pullRequests": prs,
        "openPullRequestCount": normalize_open_pr_count(prs, payload.get("openPullRequestCount")),
        "pendingBackgroundTasks": normalize_background_tasks(payload.get("pendingBackgroundTasks")),
        "blockedOnThreadWait": bool(payload.get("blockedOnThreadWait")),
    }


LAND_INTENT = re.compile(r"land-intent-([0-9a-f]{64})")


def read_threads_db(db_path, now, cutoff=None, *, coordinator_id=None, steward_ids=frozenset(), until=None, connect=connect_ro):
    """Read leads, runs and answered decisions from statev2.sqlite in read-only mode.

    Closed leads and ended decisions are those with cutoff <= time < until; without `until` there is no upper bound.
    `approved_intents` holds the sha256 of every request whose card ended with "approve", whenever that was.
    `last_messages` holds the last message of each open lead.
    An ended decision holds in `asked` what it was opened with: the question, its recommendation, choices and links, and the thread that asked.
    `unreadable_thread_ids` lists every live thread whose data could not be decoded, for the log; they are in no other list.
    `threads_error` is one short line about them, or None.
    A missing table raises sqlite3.OperationalError even when there are no rows.
    """
    t0 = time.monotonic()
    if cutoff is None:
        cutoff = now - IDLE_FOLD
    env_id = _environment_id(db_path)
    con = connect(db_path)
    try:
        con.execute("BEGIN")
        # These reads are skipped when there are no leads, so a missing table must be found here.
        for table in ("orchestration_v2_projection_runs", "orchestration_v2_projection_messages"):
            con.execute("SELECT 1 FROM %s LIMIT 0" % table)

        # Match T3's active-shell expression index so SQLite can filter on settledAt without decoding every thread payload.
        settled_at = "CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.settledAt') END"
        thread_query = """
            SELECT t.thread_id, t.title, t.updated_at, t.payload_json, p.workspace_root
            FROM orchestration_v2_projection_threads t
            LEFT JOIN projection_projects p ON p.project_id = t.project_id
            WHERE t.deleted_at IS NULL AND t.archived_at IS NULL
        """
        cutoff_iso = cutoff.astimezone(timezone.utc).isoformat()
        unsettled_rows = con.execute(f"{thread_query} AND ({settled_at}) IS NULL").fetchall()
        settled_rows = con.execute(
            f"{thread_query} AND julianday({settled_at}) >= julianday(?) ORDER BY julianday({settled_at}) DESC", (cutoff_iso,)
        ).fetchall()
        unreadable = set(_unreadable_thread_ids(con))

        def leads(rows, is_open):
            found = []
            for tid, title, updated_at, raw, root in rows:
                try:
                    payload = json.loads(raw or "")
                except ValueError:
                    unreadable.add(tid)
                    continue
                if is_lead_thread(tid, payload, coordinator_id=coordinator_id, steward_ids=steward_ids):
                    status = _latest_run_status(con, tid) if is_open else "completed"
                    found.append(_thread_dict(tid, title, updated_at, payload, root, status, env_id))
            return found

        threads = leads(unsettled_rows, True)
        # SQLite's dates stop at milliseconds: filter again on the exact time.
        closed_leads = [t for t in leads(settled_rows, False)
                        if (dt := parse_time(t["settledAt"])) is not None and in_window(dt, cutoff, until)]

        active_runs = [
            {"runId": rid, "workflow": wf, "title": title or rid, "status": status, "detail": detail, "startedAt": started_at}
            for rid, wf, title, status, detail, started_at in con.execute(
                """
                SELECT run_id, workflow, title, status, detail, started_at
                FROM workflow_runs
                WHERE status IN ('running', 'waiting', 'paused') AND ended_at IS NULL
                ORDER BY started_at DESC
                """)
        ]
        answered_steps = {}
        if con.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = 'workflow_steps'").fetchone():
            for srid, s_ended in con.execute(
                """
                SELECT run_id, ended_at
                FROM workflow_steps
                WHERE name = 'decision' AND kind = 'ask' AND ended_at IS NOT NULL
                """
            ):
                answered_steps[srid] = s_ended

        decisions_ended, approved_intents = [], set()
        for rid, title, status, input_json, result_json, ended_at in con.execute(
            """
            SELECT run_id, title, status, input_json, result_json, ended_at
            FROM workflow_runs
            WHERE workflow = 'decision' AND ended_at IS NOT NULL
            ORDER BY julianday(ended_at) DESC
            """
        ):
            res = json_object(result_json)
            key, outcome, choice = (value if isinstance(value, str) else "" for value in map(res.get, ("key", "outcome", "choice")))
            intent = LAND_INTENT.match(key)
            if intent and choice == "approve":
                approved_intents.add(intent.group(1))
            ended = parse_time(ended_at)
            if ended is not None and in_window(ended, cutoff, until):
                decisions_ended.append({"runId": rid, "title": title or rid, "status": status, "key": key, "outcome": outcome,
                                        "choice": choice, "endedAt": ended_at, "answeredAt": answered_steps.get(rid) or ended_at,
                                        "asked": json_object(input_json)})

        last_messages = {thread["threadId"]: _last_message_text(con, thread["threadId"]) for thread in threads}

        unreadable_ids = sorted(unreadable)
        return {
            "threads": threads,
            "threads_error": unreadable_threads_error(unreadable_ids),
            "unreadable_thread_ids": unreadable_ids,
            "closed_leads": closed_leads,
            "active_runs": active_runs,
            "decisions_ended": decisions_ended,
            "approved_intents": approved_intents,
            "last_messages": last_messages,
            "elapsed_ms": (time.monotonic() - t0) * 1000.0,
        }
    finally:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        con.close()


CATCH_UP = re.compile(r"\bcatch\s+me\s+up\b", re.I)
CHECK_IN_ONLY = re.compile(
    r"^(?:catch\s+me\s+up(?:\s+please)?|what'?s\s+(?:up|open|happened|moving|currently\s+moving)|anything\s+new|status|"
    r"how\s+are\s+things|what\s+did\s+i\s+miss|what\s+needs\s+my\s+focus|"
    r"more(?:\s+(?:\d+|waiting|stuck|merged|needs|open|all))?)\s*[?.!]*$",
    re.I,
)
IMPLICIT_QUESTION = re.compile(
    r"^(?:(?:what|why|how|where|when|who|which)\s+(?:is|are|was|were|do|does|did|can|could|would|should|will|happened|about)\b|"
    r"(?:what|why|how|where|who)'s\b|explain\b|clarify\b|need\s+more\s+context\b|dumb\s+this\b)",
    re.I,
)
SAME_MOMENT = timedelta(minutes=15)
ANSWER_WINDOW = timedelta(minutes=5)
QUESTION_WINDOW = timedelta(hours=24)
QUOTE = re.compile(r"\[Assistant quote\]\(t3-citation://[^)\s]*?[?&]text=([^&)\s]*)[^)\s]*\)")
CITE_FULL = re.compile(r"\[Assistant quote\]\(t3-citation://v1/[^/\s]+/[^/\s]+/([^?\s)]+)([^)]*)\)")
CITE_TEXT = re.compile(r"[?&]text=([^&)\s]*)")
URL_RE = re.compile(r"https?://\S+", re.I)
WORD_TOKENS = re.compile(r"[a-z0-9]+")
TOPIC_STOPWORDS = frozenset({
    "about", "after", "again", "also", "because", "before", "being", "between", "both", "could", "does", "done",
    "each", "from", "have", "here", "into", "just", "keep", "like", "make", "more", "most", "much", "need", "next",
    "none", "only", "other", "over", "same", "should", "some", "still", "such", "than", "that", "their", "them",
    "then", "there", "these", "they", "thing", "things", "this", "those", "through", "under", "very", "want",
    "were", "what", "when", "where", "which", "while", "will", "with", "would", "your",
})


def owner_message_prefix():
    """How a message id of the owner's outside sign-in starts (the rule is in change/CONTRACT.md), or None without the private file."""
    try:
        sign_in = (Path.home() / ".config/agent-harness/owner-sign-in").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return "message:mcp:client%%3A%s:" % sign_in if sign_in else None


def is_check_in_only(raw_text):
    own = QUOTE.sub("", raw_text).strip()
    return bool(own) and CHECK_IN_ONLY.fullmatch(own) is not None


def _own_text(raw_text):
    return URL_RE.sub("", QUOTE.sub("", raw_text)).strip()


def has_direct_question(raw_text):
    own = _own_text(raw_text)
    if not own or is_check_in_only(raw_text):
        return False
    return "?" in own or IMPLICIT_QUESTION.match(own) is not None


def format_quotes(raw_text):
    return QUOTE.sub(lambda m: "“%s”" % unquote_plus(m.group(1)), raw_text).strip()


def extract_question_blocks(raw_text):
    blocks = []
    for para in re.split(r"\n\s*\n", raw_text):
        lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
        if not lines:
            continue
        q_indices = [i for i, ln in enumerate(lines) if has_direct_question(ln)]
        if not q_indices:
            continue
        if len(q_indices) == 1:
            start = 0 if not _own_text(lines[0]) else q_indices[0]
            block = format_quotes("\n".join(lines[start:]))
            if block:
                blocks.append(block)
            continue
        pending = []
        for ln in lines:
            if not _own_text(ln):
                pending.append(ln)
                continue
            if has_direct_question(ln):
                block = format_quotes("\n".join(pending + [ln]))
                if block:
                    blocks.append(block)
            pending = []
    return blocks


def cited_quotes(raw_text):
    out = []
    for msg_id, query in CITE_FULL.findall(raw_text):
        text_match = CITE_TEXT.search(query)
        quoted = unquote_plus(text_match.group(1)).strip() if text_match else ""
        out.append((unquote_plus(msg_id), quoted))
    return out


def _topic_tokens(text):
    return {tok for tok in WORD_TOKENS.findall(text.lower()) if len(tok) >= 4 and tok not in TOPIC_STOPWORDS}


def _quote_reacts_to_question(cite_id, cite_text, answers, question_text, sibling_texts):
    ans = next((a for a in answers if a.get("id") == cite_id), None)
    if ans is None:
        return False
    paras = [p.strip() for p in re.split(r"\n\s*\n", ans["text"]) if p.strip()]
    if len(sibling_texts) == 1 and len(paras) <= 1:
        return True
    if not cite_text:
        return False
    cite_norm = " ".join(cite_text.lower().split())
    matched_paras = [p for p in paras if cite_norm in " ".join(p.lower().split())]
    scope = matched_paras[0] if len(matched_paras) == 1 else cite_text
    scope_toks = _topic_tokens(scope)
    overlap = len(scope_toks & _topic_tokens(question_text))
    if overlap == 0:
        return False
    for sibling in sibling_texts:
        if sibling != question_text and len(scope_toks & _topic_tokens(sibling)) >= overlap:
            return False
    return True


def _answers_for_message(in_scope, idx, burst_end):
    msg = in_scope[idx]
    run_id = msg.get("run_id")
    if run_id:
        return [m for m in in_scope[idx + 1 :] if m["role"] == "assistant" and m.get("run_id") == run_id and m["text"]]
    answers = []
    for later in in_scope[burst_end + 1 :]:
        if later["role"] != "assistant":
            break
        if answers and later["at"] - answers[0]["at"] > ANSWER_WINDOW:
            break
        if later["text"]:
            answers.append(later)
    return answers


def extract_unreacted_questions(chronological, exclude_id=None):
    in_scope = [m for m in chronological if exclude_id is None or m.get("id") != exclude_id]
    owner_cites = [(m["at"], cited_quotes(m["raw"])) for m in in_scope if m["owner"] and CITE_FULL.search(m["raw"])]
    out, dropped_quote = [], 0
    for idx, msg in enumerate(in_scope):
        if not msg["owner"] or is_check_in_only(msg["raw"]):
            continue
        blocks = extract_question_blocks(msg["raw"])
        if not blocks:
            continue
        burst_end = idx
        while burst_end + 1 < len(in_scope):
            nxt = in_scope[burst_end + 1]
            if nxt["owner"] and not is_check_in_only(nxt["raw"]) and nxt["at"] - in_scope[burst_end]["at"] <= SAME_MOMENT:
                burst_end += 1
            else:
                break
        answers = _answers_for_message(in_scope, idx, burst_end)
        answer_start = answers[0]["at"] if answers else None
        after_cut = answers[-1]["at"] if answers else in_scope[burst_end]["at"]
        after = [{"at": m["at"], "text": m["text"]} for m in in_scope[idx + 1 :]
                 if m["owner"] and m["at"] > after_cut and not is_check_in_only(m["raw"]) and m["text"]]
        ans_rows = [{"at": a["at"], "text": a["text"]} for a in answers]
        for block in blocks:
            if answers and any(
                later_at > answer_start and _quote_reacts_to_question(cid, ctxt, answers, block, blocks)
                for later_at, cites in owner_cites for cid, ctxt in cites
            ):
                dropped_quote += 1
                continue
            out.append({"at": msg["at"], "text": block, "answers": ans_rows, "after": after})
    return out, {"dropped_quote": dropped_quote}


def card_answered_question(question, decisions_ended):
    q_norm = " ".join(question["text"].lower().split())
    for decision in decisions_ended or ():
        if decision.get("outcome") != "answered":
            continue
        answered_at = parse_time(decision.get("answeredAt") or decision.get("endedAt"))
        if answered_at is None or answered_at <= question["at"]:
            continue
        key = str(decision.get("key") or "").strip().lower()
        if len(key) >= 8 and not key.startswith("land-intent-") and key in q_norm:
            return True
        asked = decision.get("asked") if isinstance(decision.get("asked"), dict) else {}
        body = str(asked.get("decision") or decision.get("title") or "").strip()
        first = " ".join(body.splitlines()[0].split("?")[0].lower().split()) if body else ""
        if len(first) >= 15 and first in q_norm:
            return True
    return False


def filter_answered_questions(questions, decisions_ended):
    kept, dropped_card = [], 0
    for q in questions or ():
        if card_answered_question(q, decisions_ended):
            dropped_card += 1
        else:
            kept.append(q)
    return kept, dropped_card


def read_talk(db_path, thread_id, now, *, connect=connect_ro):
    """What was said in a chat since the owner's last message before the one that asks to be caught up, plus recent direct questions.

    {since: the time of that message, None when there was none, said: [{at, owner, text}], questions: [{at, text, answers, after}], question_stats: {...}, oldest first}.
    """
    prefix = owner_message_prefix()
    con = connect(db_path)
    try:
        rows, owners, answered, moment = [], [], False, 0
        found_since, since_tail_at = False, None
        for message_id, role, created_at, raw in con.execute(
            """
            SELECT message_id, role, created_at, payload_json
            FROM orchestration_v2_projection_messages
            WHERE thread_id = ?
            ORDER BY created_at DESC
            """,
            (thread_id,),
        ):
            at, payload = parse_time(created_at), json_object(raw)
            if at is None or at > now:
                continue
            owner = role == "user" and (payload.get("createdBy") == "user" or bool(prefix and message_id.startswith(prefix)))
            if role not in ("user", "assistant"):
                continue
            raw_text = str(payload.get("text") or "")
            text = format_quotes(raw_text)
            run_id = payload.get("runId") if isinstance(payload.get("runId"), str) else ""
            message = {"id": message_id, "at": at, "role": role, "owner": owner, "run_id": run_id, "text": text, "raw": raw_text}
            if found_since and since_tail_at is not None:
                if owner and since_tail_at - at <= SAME_MOMENT:
                    since_tail_at = at
                    owners[-1] = message
                elif owner or role == "assistant":
                    since_tail_at = None
            if found_since and since_tail_at is None and now - at > QUESTION_WINDOW:
                break
            rows.append(message)
            if owner and not found_since:
                owners.append(message)
                if answered and owners[0]["at"] - at > SAME_MOMENT:
                    found_since = True
                    since_tail_at = at
                else:
                    moment = len(owners)
            if owner or role == "assistant":
                answered = not owner
    finally:
        con.close()
    asking = max((n for n, m in enumerate(owners[:moment]) if CATCH_UP.search(m["text"])), default=0)
    since = owners[asking + 1]["at"] if len(owners) > asking + 1 else None
    chronological = list(reversed(rows))
    said = [{"at": m["at"], "owner": m["owner"], "text": m["text"]}
            for m in chronological if (m["owner"] or m["role"] == "assistant") and m["text"] and (since is None or m["at"] >= since)]
    exclude_id = owners[asking]["id"] if (owners and asking < len(owners) and is_check_in_only(owners[asking]["raw"])) else None
    questions, q_stats = extract_unreacted_questions(chronological, exclude_id=exclude_id)
    return {"since": since, "said": said, "questions": questions, "question_stats": q_stats}


def read_actions(actions_path, cutoff=None, *, until=None):
    """(results, error). Scan all receipts because in-window results can arrive out of order."""
    try:
        with Path(actions_path).open(encoding="utf-8") as lines:
            return parse_actions_lines(lines, cutoff, until=until), None
    except FileNotFoundError:
        return parse_actions_lines([]), None
    except (OSError, UnicodeDecodeError) as error:
        return parse_actions_lines([]), "actions.jsonl: %s" % error


def read_workflow_alerts(workflows_path, cutoff=None, until=None):
    """Scan all workflow records because alerts can arrive out of order."""
    try:
        with Path(workflows_path).open(encoding="utf-8") as lines:
            return parse_workflow_alerts(lines, cutoff, until), None
    except FileNotFoundError:
        return [], None
    except (OSError, UnicodeDecodeError) as error:
        return [], "workflows.jsonl: %s" % error


def read_state_fyis(state_md_path):
    """Read the notes under `## Unsent FYIs` of STATE.md, strictly read-only.

    A missing file is an error. `heading_found` is False only when the file was read, is not the empty state and has no such heading.
    """
    try:
        text = Path(state_md_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return {"fyis": [], "error": str(error), "heading_found": True}
    return {"fyis": parse_unsent_fyis(text), "error": None,
            "heading_found": FYI_SECTION.search(text) is not None
            or [line.rstrip() for line in text.splitlines() if line.strip()] == EMPTY_STATE}

"""Read-only sources of the owner's check-in (fleet-view). mistakes-report also counts land's results with it.

Reads T3's statev2.sqlite strictly read-only (?mode=ro, PRAGMA query_only=1,
150 ms busy timeout), coordinator/actions.jsonl, agent-ops/workflows.jsonl, and
coordinator-workspace/STATE.md. Never mutates any file or database.
"""
from datetime import datetime, timedelta, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.parse import parse_qs, unquote_plus

DEFAULT_DB = Path.home() / ".t3/userdata/statev2.sqlite"
DEFAULT_HQ_ROOT = Path.home() / ".local/share/coordinator-workspace"
DEFAULT_STATE_MD = DEFAULT_HQ_ROOT / "STATE.md"
THREAD_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")
WORKING_STATUSES = frozenset({"running", "starting", "preparing", "queued"})
ACTUALLY_RUNNING_STATUSES = frozenset({"running", "starting", "preparing"})
IDLE_FOLD = timedelta(hours=24)
# The outcomes of watchdog and steward rows that the check-in leaves out. Every other outcome is shown, a new or unknown one too.
# A word belongs here only when nobody needs to act on it: nothing was wrong, or the run goes on and any finding has its own row.
# tests/fleet-view/test_fleet_sources.py reads the code that writes these rows and fails on a word nobody has sorted yet.
ROUTINE_OUTCOMES = frozenset({
    # Nothing found, or nothing to do this time.
    "ok", "healthy", "quiet", "proof", "precheck-quiet", "precheck-wake",
    "skipped-concurrent", "skipped-disabled", "skipped-interval", "skipped-transient", "skipped-weekday",
    # Found, and followed by a row of its own, an open card or a message to the Coordinator.
    "candidates", "info-logged", "seen", "told", "reminded", "told-coordinator", "suppressed", "carded",
    "ask-notified", "ask-answered", "ask-timeout", "open-carded", "warned",
    # Over, delivered or saved.
    "cleared", "open-cleared", "sent", "delivered", "run-end-notified", "relay-confirmed", "thread-saved", "released",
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
        watch = pr.get("watch") if isinstance(pr.get("watch"), dict) else None
        watch_norm = None
        if watch is not None:
            watch_norm = {
                "until": str(watch.get("until") or ""),
                "checksPending": bool(watch.get("checksPending")),
                "passed": bool(watch.get("passed")),
                "failedChecks": [str(x) for x in (watch.get("failedChecks") or []) if x],
                "owedChecks": [str(x) for x in (watch.get("owedChecks") or []) if x],
                "awaitingApproval": [str(x) for x in (watch.get("awaitingApproval") or []) if x],
                "startedAt": str(watch.get("startedAt") or ""),
            }
        out.append({
            "repository": str(pr.get("repository") or ""),
            "number": num,
            "url": pr.get("url") or "",
            "state": state,
            "host": pr.get("host") or "",
            "title": str(snap.get("title") or ""),
            "watch": watch_norm,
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


def _last_message_text(con, thread_id, run_id=None, since=None):
    """The newest assistant message, optionally scoped to `run_id` (falling back to `since` when a message carries no run ID). julianday() handles offsets but stops at milliseconds, so ties go to the finer fraction, then the ID."""
    cols = {row[1] for row in con.execute("PRAGMA table_info(orchestration_v2_projection_messages)")}
    msg_run = "COALESCE(NULLIF(run_id, ''), json_extract(payload_json, '$.runId'))" if "run_id" in cols else "json_extract(payload_json, '$.runId')"
    where = ["thread_id = ?", "role = 'assistant'"]
    params = [thread_id]
    if run_id:
        if since:
            where.append(f"({msg_run} = ? OR ({msg_run} IS NULL AND julianday(created_at) >= julianday(?)))")
            params.extend([run_id, since])
        else:
            where.append(f"({msg_run} = ? OR {msg_run} IS NULL)")
            params.append(run_id)
    elif since:
        where.append("julianday(created_at) >= julianday(?)")
        params.append(since)
    row = con.execute(
        f"""
        SELECT json_extract(payload_json, '$.text')
        FROM orchestration_v2_projection_messages
        WHERE {' AND '.join(where)}
        ORDER BY julianday(created_at) DESC, CAST('0' || substr(created_at, 20) AS REAL) DESC, message_id DESC
        LIMIT 1
        """,
        tuple(params),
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


def _latest_run(con, thread_id):
    row = con.execute(
        """
        SELECT status, run_id, requested_at
        FROM orchestration_v2_projection_runs
        WHERE thread_id = ?
        ORDER BY ordinal DESC
        LIMIT 1
        """,
        (thread_id,),
    ).fetchone()
    return (
        str(row[0]) if row and row[0] else "completed",
        str(row[1]) if row and row[1] else None,
        row[2] if row else None,
    )


def _latest_run_status(con, thread_id):
    return _latest_run(con, thread_id)[0]


def _route_helper_issue(con, child, status, text, entry, failures, uncertain, at=None, task=None):
    kind = _interruption_kind(con, child, text, at, task) if status == "interrupted" else "failure"
    if kind != "deliberate":
        (uncertain if kind == "uncertain" else failures).append(entry)


def _interruption_kind(con, child, result, at=None, task=None):
    """Classify an interrupted helper: 'deliberate' (omit), 'uncertain' (no text and no interrupt record), or 'failure'."""
    text = str(result or "").strip()
    if text.startswith(("Stopped with its parent.", "Stopped with its parent:")):
        return "deliberate"
    if child:
        has_req = con.execute("""
            SELECT 1 FROM orchestration_v2_projection_turn_items
            WHERE thread_id = :child AND type = 'run_interrupt_request' AND status = 'completed'
              AND run_id = (SELECT run_id FROM orchestration_v2_projection_runs
                            WHERE thread_id = :child AND (:at IS NULL OR requested_at <= :at)
                              AND (:task IS NULL OR COALESCE(json_extract(payload_json, '$.delegatedTaskId'), :task) = :task)
                            ORDER BY json_extract(payload_json, '$.delegatedTaskId') = :task DESC, ordinal DESC LIMIT 1)
            LIMIT 1
        """, {"child": child, "at": at, "task": task}).fetchone() is not None
        if has_req:
            return "deliberate"
    return "uncertain" if not text else "failure"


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


def read_threads_db(db_path, now, cutoff=None, *, closed_since=None, coordinator_id=None, steward_ids=frozenset(), until=None, connect=connect_ro):
    """Read leads, runs and answered decisions from statev2.sqlite in read-only mode.

    Ended decisions start at cutoff, closed leads at closed_since or cutoff. Both exclude until.
    `last_messages` holds the last message of each returned lead.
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
        closed_since = closed_since or cutoff
        unsettled_rows = con.execute(f"{thread_query} AND ({settled_at}) IS NULL").fetchall()
        settled_rows = con.execute(
            f"{thread_query} AND julianday({settled_at}) >= julianday(?) ORDER BY julianday({settled_at}) DESC", (closed_since.isoformat(),)
        ).fetchall()
        unreadable = set(_unreadable_thread_ids(con))

        helpers = []

        def leads(rows):
            found = []
            for tid, title, updated_at, raw, root in rows:
                try:
                    payload = json.loads(raw or "")
                except ValueError:
                    unreadable.add(tid)
                    continue
                if is_lead_thread(tid, payload, coordinator_id=coordinator_id, steward_ids=steward_ids):
                    status = _latest_run_status(con, tid)
                    found.append(_thread_dict(tid, title, updated_at, payload, root, status, env_id))
                elif isinstance(payload, dict) and isinstance(lineage := payload.get("lineage"), dict) and lineage.get("parentThreadId"):
                    helpers.append((lineage.get("rootThreadId") or lineage["parentThreadId"], tid, title))
            return found

        threads = leads(unsettled_rows)
        # SQLite's dates stop at milliseconds: filter again on the exact time.
        closed_leads = [t for t in leads(settled_rows)
                        if (dt := parse_time(t["settledAt"])) is not None and in_window(dt, closed_since, until)]

        parents = {t["threadId"]: t["title"] for t in threads + closed_leads}
        failures = []
        uncertain = []
        recorded = set()
        parent_ids = list(parents)
        for i in range(0, len(parent_ids), 200):
            batch = parent_ids[i : i + 200]
            ph = ",".join("?" * len(batch))
            for parent, child, status, updated, raw in con.execute(
                f"""SELECT thread_id, child_thread_id, status, updated_at, payload_json
                    FROM orchestration_v2_projection_subagents
                    WHERE thread_id IN ({ph}) AND status IN ('failed', 'interrupted')""",
                batch,
            ):
                recorded.add(child)
                helper = json_object(raw)
                title = helper.get("title") or "helper"
                entry = "%s / %s: %s at %s" % (parents[parent], title, status, updated)
                _route_helper_issue(con, child, status, helper.get("result"), entry, failures, uncertain, updated, helper.get("id"))
        for parent, tid, title in helpers:
            if tid not in recorded and parent in parents:
                status, run_id, requested_at = _latest_run(con, tid)
                if status in ("failed", "interrupted"):
                    message = _last_message_text(con, tid, run_id=run_id, since=requested_at)
                    entry = ("%s / %s: %s %s" % (parents[parent], title or tid, status, message)).strip()
                    _route_helper_issue(con, tid, status, message, entry, failures, uncertain)
        active_runs, failed_runs, later = [], [], set()
        wfr_cols = {row[1] for row in con.execute("PRAGMA table_info(workflow_runs)")}
        has_wfr_updated = "updated_at" in wfr_cols
        wfr_sel = "run_id, workflow, title, status, detail, started_at, input_json, result_json, ended_at" + (", updated_at" if has_wfr_updated else "")
        for wrow in con.execute(
            f"""
            SELECT {wfr_sel}
            FROM workflow_runs
            WHERE (ended_at IS NULL AND status IN ('running', 'waiting', 'paused', 'failed', 'interrupted'))
               OR (workflow = 'review' AND ended_at IS NOT NULL)
               OR (julianday(ended_at) >= julianday(?) AND
                   (workflow = 'steward-obligations' OR status IN ('failed', 'interrupted') OR
                    CASE WHEN json_valid(result_json) THEN json_extract(result_json, '$.outcome') END
                    IN ('incomplete', 'failed', 'interrupted', 'crashed')))
            ORDER BY started_at DESC
            """, (closed_since.isoformat(),)
        ):
            rid, wf, title, status, detail, started, raw, result, ended = wrow[:9]
            wf_updated = wrow[9] if has_wfr_updated else None
            if ended and not in_window(parse_time(ended), None if wf == "review" else closed_since, until):
                continue
            if until and (at := parse_time(started)) and at >= until:
                continue
            request, response = json_object(raw), json_object(result)
            if status == "completed":
                status = response.get("outcome")
            failed = status in ("failed", "interrupted", "incomplete", "crashed")
            if wf == "review" and request.get("repo") and request.get("pr"):
                key = (request["repo"], request["pr"])
                if key in later and failed:
                    continue
                if failed or status == "reviewed" or (not ended and status in ("running", "waiting")):
                    later.add(key)
            if wf == "steward-obligations":
                if wf in later and ended:
                    continue
                if status == "healthy":
                    later.add(wf)
            if ended and not failed:
                continue
            detail = response.get("summary") or detail
            if failed and wf == "review":
                reasons = ["%s: %s" % (name, reason) for name, reason in con.execute(
                    """SELECT name, detail FROM workflow_steps
                       WHERE run_id = ? AND kind = 'agent' AND status = 'failed' AND detail IS NOT NULL""", (rid,)
                ) if reason]
                if reasons:
                    detail = " ".join([*reasons, detail or ""]).strip()
            run = {"runId": rid, "workflow": wf, "title": title or rid, "status": status,
                   "detail": detail, "startedAt": started, "updatedAt": wf_updated or started, "endedAt": ended,
                   "repo": request.get("repo"), "prs": request.get("prs") or [request.get("pr")]}
            if wf == "review" and ended and parse_time(ended) < closed_since:
                run["needsOpenChange"] = True
            (failed_runs if failed else active_runs).append(run)
        decisions_ended = []
        off_cutoff = min(cutoff, closed_since or cutoff, now - timedelta(days=7))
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
            ended = parse_time(ended_at)
            win_start = off_cutoff if outcome == "off" else cutoff
            if ended is not None and in_window(ended, win_start, until):
                decisions_ended.append({"runId": rid, "title": title or rid, "status": status, "key": key, "outcome": outcome,
                                        "choice": choice, "endedAt": ended_at, "asked": json_object(input_json)})

        # Open steps for active non-decision workflows (e.g. active reviewer agents).
        wf_cols = {row[1] for row in con.execute("PRAGMA table_info(workflow_steps)")}
        has_step_thread = "thread_id" in wf_cols
        has_step_ended = "ended_at" in wf_cols
        active_non_decision_ids = [r["runId"] for r in active_runs if r["workflow"] != "decision"]
        steps_by_run = {}
        wf_step_tids = set()
        if active_non_decision_ids:
            ph_wf = ",".join("?" * len(active_non_decision_ids))
            sel_cols = "run_id, name, kind, status, detail" + (", thread_id" if has_step_thread else "") + (", started_at" if "started_at" in wf_cols else "")
            where_open = " AND ended_at IS NULL" if has_step_ended else " AND status IN ('running', 'starting', 'waiting')"
            for srow in con.execute(f"SELECT {sel_cols} FROM workflow_steps WHERE run_id IN ({ph_wf}){where_open}", active_non_decision_ids):
                idx = 5
                step_tid = srow[idx] if has_step_thread else None
                if has_step_thread:
                    idx += 1
                step_started = srow[idx] if "started_at" in wf_cols else None
                stid_s = str(step_tid or "")
                if stid_s:
                    wf_step_tids.add(stid_s)
                steps_by_run.setdefault(srow[0], []).append({
                    "name": str(srow[1] or ""),
                    "kind": str(srow[2] or ""),
                    "status": str(srow[3] or ""),
                    "detail": str(srow[4] or ""),
                    "threadId": stid_s,
                    "startedAt": str(step_started or ""),
                })
        for run in active_runs:
            run["openSteps"] = steps_by_run.get(run["runId"], [])

        # Active running T3 runs (indexed by thread_id + status; never scans the full runs table).
        unsettled_meta = {}
        for tid, title, updated_at, raw, _root in unsettled_rows:
            unsettled_meta[tid] = (title, updated_at, raw)
        extra_step_tids = [t for t in wf_step_tids if t not in unsettled_meta]
        for i in range(0, len(extra_step_tids), 500):
            batch = extra_step_tids[i : i + 500]
            ph = ",".join("?" * len(batch))
            for tid, title, updated_at, raw in con.execute(
                f"SELECT thread_id, title, updated_at, payload_json FROM orchestration_v2_projection_threads "
                f"WHERE thread_id IN ({ph}) AND deleted_at IS NULL AND archived_at IS NULL",
                batch,
            ):
                unsettled_meta[tid] = (title, updated_at, raw)

        candidate_tids = list(unsettled_meta)
        if coordinator_id and coordinator_id not in unsettled_meta:
            candidate_tids.append(coordinator_id)

        running_threads = []
        seen_running_tids = set()
        for i in range(0, len(candidate_tids), 500):
            batch = candidate_tids[i : i + 500]
            ph = ",".join("?" * len(batch))
            for tid, run_status, req_at in con.execute(
                f"""
                SELECT thread_id, status, requested_at
                FROM orchestration_v2_projection_runs
                WHERE thread_id IN ({ph}) AND status IN ('running', 'starting', 'preparing')
                ORDER BY ordinal DESC
                """,
                batch,
            ):
                if tid in seen_running_tids or tid not in unsettled_meta:
                    continue
                seen_running_tids.add(tid)
                title, updated_at, raw = unsettled_meta[tid]
                payload = json_object(raw)
                lineage = payload.get("lineage") if isinstance(payload.get("lineage"), dict) else {}
                running_threads.append({
                    "threadId": tid,
                    "title": title or payload.get("title") or tid,
                    "status": str(run_status),
                    "startedAt": req_at or updated_at,
                    "lastActivityAt": updated_at or req_at,
                    "createdBy": str(payload.get("createdBy") or ""),
                    "parentThreadId": str(lineage.get("parentThreadId") or ""),
                    "rootThreadId": str(lineage.get("rootThreadId") or ""),
                    "pullRequests": normalize_prs(payload.get("pullRequests")),
                    "link": _thread_link(env_id, tid),
                })

        running_subagents = []
        for i in range(0, len(candidate_tids), 500):
            batch = candidate_tids[i : i + 500]
            ph = ",".join("?" * len(batch))
            for parent_tid, child_tid, status, updated, raw in con.execute(
                f"""
                SELECT thread_id, child_thread_id, status, updated_at, payload_json
                FROM orchestration_v2_projection_subagents
                WHERE thread_id IN ({ph}) AND status IN ('running', 'starting')
                """,
                batch,
            ):
                helper = json_object(raw)
                running_subagents.append({
                    "parentThreadId": str(parent_tid or ""),
                    "childThreadId": str(child_tid or ""),
                    "status": str(status or "running"),
                    "title": str(helper.get("title") or "helper"),
                    "lastActivityAt": str(updated or ""),
                })

        # Lightweight metadata for all live unsettled threads (so held non-lead helpers also resolve plain titles/board keys).
        unsettled_thread_meta = {}
        for tid, title, updated_at, raw in [(r[0], r[1], r[2], r[3]) for r in unsettled_rows]:
            payload = json_object(raw)
            lineage = payload.get("lineage") if isinstance(payload.get("lineage"), dict) else {}
            unsettled_thread_meta[tid] = {
                "threadId": tid,
                "title": title or payload.get("title") or tid,
                "parentThreadId": str(lineage.get("parentThreadId") or ""),
                "rootThreadId": str(lineage.get("rootThreadId") or ""),
                "pullRequests": normalize_prs(payload.get("pullRequests")),
                "link": _thread_link(env_id, tid),
            }

        last_messages = {thread["threadId"]: _last_message_text(con, thread["threadId"]) for thread in threads + closed_leads}

        unreadable_ids = sorted(unreadable)
        return {
            "threads": threads,
            "threads_error": unreadable_threads_error(unreadable_ids),
            "unreadable_thread_ids": unreadable_ids,
            "closed_leads": closed_leads,
            "active_runs": active_runs,
            "running_threads": running_threads,
            "running_subagents": running_subagents,
            "unsettled_thread_meta": unsettled_thread_meta,
            "failures": failures,
            "uncertain": uncertain,
            "failed_runs": failed_runs,
            "decisions_ended": decisions_ended,
            "last_messages": last_messages,
            "elapsed_ms": (time.monotonic() - t0) * 1000.0,
        }
    finally:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        con.close()


SAME_MOMENT = timedelta(minutes=15)
CATCH_UP_STRETCH = timedelta(hours=6)
QUOTE = re.compile(r"\[Assistant quote\]\(t3-citation://[^)\s?]+\?([^)\s]*)\)")


def _decode_quote(m):
    qs = parse_qs(m.group(1))
    quoted = (qs.get("text") or [""])[0]
    comment = (qs.get("comment") or [""])[0].strip()
    out = "“%s”" % quoted if quoted else ""
    if comment:
        out = ("%s %s" % (out, comment)).strip()
    return out


def owner_message_prefix():
    """How a message id of the owner's outside sign-in starts (the rule is in change/CONTRACT.md), or None without the private file."""
    try:
        sign_in = (Path.home() / ".config/agent-harness/owner-sign-in").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return "message:mcp:client%%3A%s:" % sign_in if sign_in else None


def _is_owner(message_id, role, payload, prefix):
    return role == "user" and (payload.get("createdBy") == "user" or bool(prefix and message_id.startswith(prefix)))


def _message_text(payload):
    return QUOTE.sub(_decode_quote, str(payload.get("text") or "")).strip()


def read_talk(db_path, thread_id, now, *, since=None, connect=connect_ro):
    """Keep six hours or more, including the owner’s whole burst across the start."""
    start = min(since or now, now - CATCH_UP_STRETCH)
    prefix = owner_message_prefix()
    said, last_owner = [], None
    con = connect(db_path)
    try:
        for message_id, role, created_at, raw in con.execute(
            """SELECT message_id, role, created_at, payload_json
               FROM orchestration_v2_projection_messages
               WHERE thread_id = ? ORDER BY created_at DESC""", (thread_id,)
        ):
            at = parse_time(created_at)
            if at is None or at > now:
                continue
            if at < start and (not last_owner or last_owner - at > SAME_MOMENT):
                break
            payload = json_object(raw)
            owner = _is_owner(message_id, role, payload, prefix)
            if owner:
                last_owner = at
                start = min(start, at)
            if owner or role == "assistant":
                if text := _message_text(payload):
                    said.append({"at": at, "owner": owner, "text": text})
    finally:
        con.close()
    return {"since": start, "said": [m for m in reversed(said) if m["at"] >= start]}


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
    held = re.search(r"^##[ \t]+Held threads\b[^\n]*(.*?)(?=^##\s|\Z)", text, re.M | re.S | re.I)
    return {"fyis": parse_unsent_fyis(text), "held": held[1].strip() if held else "", "error": None,
            "heading_found": FYI_SECTION.search(text) is not None
            or [line.rstrip() for line in text.splitlines() if line.strip()] == EMPTY_STATE}


def read_pace_check(bin_name=None, timeout=15):
    """Run `pace-check list --json` read-only. Returns (data_dict, error_or_none)."""
    explicit = bin_name or os.environ.get("FLEET_VIEW_PACE_CHECK_BIN")
    candidates = [explicit] if explicit else [
        "pace-check",
        str(Path.home() / ".local/share/blood/bin/pace-check"),
        str(Path.home() / ".local/bin/pace-check"),
    ]
    res = None
    for cmd in candidates:
        try:
            res = subprocess.run([cmd, "list", "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
            break
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            return {}, "pace-check timed out"
        except OSError as error:
            return {}, "pace-check: %s" % error
    if res is None:
        return ({}, "pace-check not found") if explicit else ({}, None)
    if res.returncode != 0:
        detail = " ".join((res.stderr or res.stdout or "").split())[:160]
        return {}, "pace-check exited %d%s" % (res.returncode, (": " + detail) if detail else "")
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError as error:
        return {}, "pace-check returned invalid JSON: %s" % error
    return (data, None) if isinstance(data, dict) else ({}, "pace-check returned non-object JSON")


def read_board_handoffs(agent_ops_dir):
    """Read cached board handoffs (`Waits for:` / `Given to:` / `lead`) from watchdog-alerted.json.

    A missing file is not an error (returns {}, None).
    """
    override = os.environ.get("FLEET_VIEW_WATCHDOG_ALERTED")
    path = Path(override) if override else Path(agent_ops_dir) / "watchdog-alerted.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return {}, "watchdog-alerted.json: %s" % error
    handoffs = raw.get("handoffs") if isinstance(raw, dict) else None
    if not isinstance(handoffs, dict):
        return {}, None
    return {k: v for k, v in handoffs.items() if isinstance(k, str) and isinstance(v, dict)}, None


BOARD_KEY_GROUP_RE = re.compile(r"\b(AGENT)-(\d+)\b((?:,\s*\d+\b)*)", re.IGNORECASE)
REVIEW_TITLE_PR_RE = re.compile(r"\bReview\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b(?:\s+([A-Za-z0-9_-]+))?", re.IGNORECASE)
SYSTEM_WORKFLOWS = frozenset({"decision", "watchdog", "steward-watchdog", "steward-obligations"})


def extract_board_keys_from_text(text):
    """Extract ordered, deduplicated AGENT-N keys (expanding comma lists like 'AGENT-642, 612')."""
    if not isinstance(text, str) or not text:
        return []
    out = []
    seen = set()
    for m in BOARD_KEY_GROUP_RE.finditer(text):
        prefix = m.group(1).upper()
        nums = [m.group(2)]
        if m.group(3):
            nums.extend(re.findall(r"\d+", m.group(3)))
        for n in nums:
            k = "%s-%s" % (prefix, n)
            if k not in seen:
                seen.add(k)
                out.append(k)
    return out


def _fmt_ago_short(now, ts_str):
    dt = parse_time(ts_str)
    if dt is None:
        return ""
    secs = max(0, int((now - dt).total_seconds()))
    if secs < 60:
        rel = "%ds ago" % secs
    elif secs < 3600:
        rel = "%dm ago" % (secs // 60)
    elif secs < 86400:
        rel = "%dh ago" % (secs // 3600)
    else:
        rel = "%dd ago" % (secs // 86400)
    return "%s (%s)" % (rel, dt.strftime("%H:%MZ"))


def _clean_plain_title(raw_title, board_key, plane_items):
    if board_key and isinstance(plane_items, dict):
        pe = plane_items.get(board_key)
        if isinstance(pe, dict) and str(pe.get("name") or "").strip():
            return " ".join(str(pe["name"]).split())
    title = " ".join(str(raw_title or "").split())
    title = re.sub(r"^(?:Lead:\s*|Report:\s*)", "", title, flags=re.IGNORECASE).strip()
    return title or board_key or "Untitled work"


def _fmt_what_frees_plan(plan_name, paces_by_plan):
    pace = paces_by_plan.get(plan_name)
    if not isinstance(pace, dict):
        return "frees when %s drops under pace" % (plan_name or "its plan")
    bits = []
    left = pace.get("left_pct")
    if isinstance(left, (int, float)):
        bits.append("%d%% left" % round(left))
    hrs = pace.get("hours_to_reset")
    if isinstance(hrs, (int, float)):
        if hrs >= 48:
            bits.append("resets in %.1fd" % (hrs / 24.0))
        else:
            bits.append("resets in %.0fh" % hrs)
    detail = (" (%s)" % ", ".join(bits)) if bits else ""
    if pace.get("over_pace"):
        return "%s over pace%s; frees when pace drops below limit or resets" % (plan_name, detail)
    return "%s%s; frees when next eligible pace check releases it (top-ranked after cooldown)" % (plan_name, detail)


def build_in_flight(
    *,
    db,
    now,
    opened_prs=(),
    pace_data=None,
    handoffs=None,
    plane_items=None,
    pr_keys_map=None,
    main_thread_id=None,
    coordinator_id=None,
    steward_ids=frozenset(),
):
    """Build the four-bucket in-flight snapshot from T3's live run records, pace-check, and board Waits-for lines.

    Buckets (facts only, plain titles, one line per board item):
      1. running: active T3 runs/subagents/reviewers/merges right now (never idle/open chats)
      2. waiting: open watched PR checks/reviews/merges, waiting review/land workflows, or pending background tasks
      3. held: threads held by pace-check with what frees them
      4. resting: active (non-Done/Cancelled/Backlog) board items with a 'Waits for:' line
    """
    db = db or {}
    pace_data = pace_data if isinstance(pace_data, dict) else {}
    handoffs = handoffs if isinstance(handoffs, dict) else {}
    plane_items = plane_items if isinstance(plane_items, dict) else {}
    pr_keys_map = pr_keys_map if isinstance(pr_keys_map, dict) else {}
    steward_set = set(steward_ids or ())

    # Index lead threads, running threads, and unsettled thread metadata (including non-lead helpers)
    threads_by_id = {}
    pr_to_thread_ids = {}
    for tid, meta in (db.get("unsettled_thread_meta") or {}).items():
        if tid and isinstance(meta, dict):
            threads_by_id[tid] = meta
            for pr in meta.get("pullRequests") or []:
                repo, num = pr.get("repository"), pr.get("number")
                if repo and num and tid not in pr_to_thread_ids.get((repo, num), []):
                    pr_to_thread_ids.setdefault((repo, num), []).append(tid)
    for t in db.get("threads") or []:
        tid = t.get("threadId")
        if tid:
            threads_by_id[tid] = t
            for pr in t.get("pullRequests") or []:
                repo, num = pr.get("repository"), pr.get("number")
                if repo and num:
                    pr_to_thread_ids.setdefault((repo, num), []).append(tid)
    for rt in db.get("running_threads") or []:
        tid = rt.get("threadId")
        if tid:
            if tid not in threads_by_id:
                threads_by_id[tid] = rt
            for pr in rt.get("pullRequests") or []:
                repo, num = pr.get("repository"), pr.get("number")
                if repo and num and tid not in pr_to_thread_ids.get((repo, num), []):
                    pr_to_thread_ids.setdefault((repo, num), []).append(tid)

    # Reverse map: thread_id -> active board keys from handoffs (`Given to:` / non-resting `lead`),
    # keeping resting `Waits for:` keys as a fallback only when a thread has no other board key.
    thread_to_active_keys = {}
    thread_to_waiting_keys = {}
    for bk, h in handoffs.items():
        if not isinstance(h, dict):
            continue
        ho = str(h.get("handoff") or "").strip()
        lead_tid = str(h.get("lead") or "").strip()
        if not lead_tid and ho.startswith("Given to:"):
            lead_tid = ho.removeprefix("Given to:").strip().rstrip(".")
        if lead_tid:
            if ho.startswith("Waits for:"):
                thread_to_waiting_keys.setdefault(lead_tid, []).append(bk)
            else:
                thread_to_active_keys.setdefault(lead_tid, []).append(bk)

    # Normalize pr_keys_map (may be keyed by (host, repo, num) or (repo, num))
    repo_num_to_keys = {}
    for pk, ks in pr_keys_map.items():
        if not ks:
            continue
        if isinstance(pk, tuple) and len(pk) == 3:
            _, repo, num = pk
        elif isinstance(pk, tuple) and len(pk) == 2:
            repo, num = pk
        else:
            continue
        for k in ks:
            lst = repo_num_to_keys.setdefault((repo, num), [])
            if k not in lst:
                lst.append(k)
    for pr in opened_prs or []:
        repo = str((pr.get("repository") or {}).get("nameWithOwner") or "")
        num = pr.get("number")
        if repo and num:
            for k in extract_board_keys_from_text(str(pr.get("title") or "") + "\n" + str(pr.get("body") or "")):
                lst = repo_num_to_keys.setdefault((repo, num), [])
                if k not in lst:
                    lst.append(k)

    def keys_for_thread(tid, title="", prs=(), visited=None):
        visited = set(visited or ())
        if tid in visited:
            return []
        visited.add(tid)
        keys = []
        for k in extract_board_keys_from_text(title):
            if k not in keys:
                keys.append(k)
        for k in thread_to_active_keys.get(tid, []):
            if k not in keys:
                keys.append(k)
        for pr in prs or []:
            repo, num = pr.get("repository"), pr.get("number")
            if repo and num and pr.get("state") == "open":
                for k in repo_num_to_keys.get((repo, num), []):
                    if k not in keys:
                        keys.append(k)
        if not keys:
            for k in thread_to_waiting_keys.get(tid, []):
                if k not in keys:
                    keys.append(k)
        # Check parent/root ONLY when this helper did not name its own board item (4-astra-2)
        if not keys:
            t_rec = threads_by_id.get(tid) or {}
            parent = str(t_rec.get("parentThreadId") or "")
            root = str(t_rec.get("rootThreadId") or "")
            for anc in (parent, root):
                if anc and anc != tid and anc != coordinator_id and anc not in visited:
                    anc_rec = threads_by_id.get(anc) or {}
                    for k in keys_for_thread(anc, anc_rec.get("title", ""), anc_rec.get("pullRequests") or (), visited):
                        if k not in keys:
                            keys.append(k)
        return keys

    def keys_for_pr(repo, num):
        keys = list(repo_num_to_keys.get((repo, num), []))
        if keys:
            return keys
        for tid in pr_to_thread_ids.get((repo, num), []):
            t_rec = threads_by_id.get(tid) or {}
            for k in keys_for_thread(tid, t_rec.get("title", ""), ()):
                if k not in keys:
                    keys.append(k)
        return keys

    # Map active workflow agent threads -> (workflow, repo, prs, step_name)
    wf_thread_info = {}
    for run in db.get("active_runs") or []:
        wf = str(run.get("workflow") or "")
        if wf in SYSTEM_WORKFLOWS:
            continue
        for step in run.get("openSteps") or []:
            stid = step.get("threadId")
            if stid:
                wf_thread_info[stid] = (wf, run.get("repo"), [p for p in (run.get("prs") or []) if p], step.get("name") or "")

    # 1. RUNNING NOW (grouped one entry per board item, or per thread/PR if no board item)
    running_groups = {}  # group_key -> dict

    def _add_running(group_key, board_keys, fallback_title, role_label, last_at, link_str=""):
        targets = [(bk, [bk]) for bk in board_keys] if board_keys else [(group_key, [])]
        for gk, bk_list in targets:
            entry = running_groups.get(gk)
            if entry is None:
                primary_bk = bk_list[0] if bk_list else ""
                entry = {
                    "groupKey": gk,
                    "boardKeys": list(bk_list),
                    "title": _clean_plain_title(fallback_title, primary_bk, plane_items),
                    "actors": [],
                    "lastActivityAt": last_at or "",
                    "link": link_str or "",
                }
                running_groups[gk] = entry
            else:
                if not entry["link"] and link_str:
                    entry["link"] = link_str
                dt_new = parse_time(last_at)
                dt_cur = parse_time(entry["lastActivityAt"])
                if dt_new and (dt_cur is None or dt_new > dt_cur):
                    entry["lastActivityAt"] = last_at
            if role_label and role_label not in entry["actors"]:
                entry["actors"].append(role_label)

    # Track which threads are actively running
    running_tids = set()
    for rt in db.get("running_threads") or []:
        tid = rt.get("threadId") or ""
        if not tid or tid == main_thread_id or tid == coordinator_id or tid in steward_set:
            continue
        title = str(rt.get("title") or "")
        last_at = rt.get("lastActivityAt") or rt.get("startedAt") or ""
        running_tids.add(tid)

        # Reviewer workflow thread?
        if tid in wf_thread_info:
            wf, repo, prs, step_name = wf_thread_info[tid]
            bks = []
            for pnum in prs:
                for k in keys_for_pr(repo, pnum):
                    if k not in bks:
                        bks.append(k)
            reviewer_name = step_name.removeprefix("review-") if step_name.startswith("review-") else (step_name or "reviewer")
            pr_label = "%s#%s" % (repo.split("/")[-1], prs[0]) if (repo and prs) else ""
            gk = bks[0] if bks else ("pr:%s#%s" % (repo, prs[0]) if (repo and prs) else "thread:" + tid)
            role = "reviewer (%s)" % reviewer_name if wf == "review" else "%s (%s)" % (wf, reviewer_name)
            _add_running(gk, bks, title or pr_label, role, last_at, rt.get("link") or "")
            continue

        rev_m = REVIEW_TITLE_PR_RE.search(title)
        if tid.startswith("workflow:") and rev_m:
            repo, pnum, rev_who = rev_m.group(1), int(rev_m.group(2)), (rev_m.group(3) or "reviewer")
            bks = keys_for_pr(repo, pnum)
            gk = bks[0] if bks else "pr:%s#%d" % (repo, pnum)
            _add_running(gk, bks, title, "reviewer (%s)" % rev_who, last_at, rt.get("link") or "")
            continue

        # Helper / delegated child thread?
        parent = str(rt.get("parentThreadId") or "")
        if parent:
            bks = keys_for_thread(tid, title, rt.get("pullRequests") or ())
            gk = bks[0] if bks else ("thread:" + (parent if parent != coordinator_id else tid))
            _add_running(gk, bks, title, "helper", last_at, rt.get("link") or "")
            continue

        # Ordinary person-started non-agent thread (other than leads)?
        if rt.get("createdBy") and rt.get("createdBy") != "agent":
            continue

        # Top-level lead thread
        bks = keys_for_thread(tid, title, rt.get("pullRequests") or ())
        gk = bks[0] if bks else "thread:" + tid
        _add_running(gk, bks, title, "lead", last_at, rt.get("link") or "")

    # Also include active running subagents whose child thread wasn't already in running_threads
    for sub in db.get("running_subagents") or []:
        child_tid = sub.get("childThreadId") or ""
        if child_tid and child_tid in running_tids:
            continue
        parent_tid = sub.get("parentThreadId") or ""
        if not parent_tid or parent_tid == main_thread_id or parent_tid in steward_set:
            continue
        p_rec = threads_by_id.get(parent_tid) or {}
        sub_title = sub.get("title") or p_rec.get("title") or "helper"
        bks = keys_for_thread(child_tid or parent_tid, sub_title, ()) if parent_tid == coordinator_id else keys_for_thread(parent_tid, p_rec.get("title", ""), p_rec.get("pullRequests") or ())
        gk = bks[0] if bks else ("thread:" + (child_tid if parent_tid == coordinator_id and child_tid else parent_tid))
        _add_running(gk, bks, sub_title, "helper", sub.get("lastActivityAt") or "", p_rec.get("link") or "")

    # Active running `land` workflows (actively rebasing/merging right now)
    active_review_prs = set()
    active_land_prs = set()
    waiting_groups = {}

    def _add_waiting(group_key, board_keys, fallback_title, reason, link_str=""):
        targets = [(bk, [bk]) for bk in board_keys] if board_keys else [(group_key, [])]
        for gk, bk_list in targets:
            entry = waiting_groups.get(gk)
            if entry is None:
                primary_bk = bk_list[0] if bk_list else ""
                entry = {
                    "groupKey": gk,
                    "boardKeys": list(bk_list),
                    "title": _clean_plain_title(fallback_title, primary_bk, plane_items),
                    "reasons": [],
                    "link": link_str or "",
                }
                waiting_groups[gk] = entry
            if reason and reason not in entry["reasons"]:
                entry["reasons"].append(reason)

    for run in db.get("active_runs") or []:
        wf = str(run.get("workflow") or "")
        if wf in SYSTEM_WORKFLOWS:
            continue
        repo = str(run.get("repo") or "")
        prs = [p for p in (run.get("prs") or []) if p]
        bks = []
        for pnum in prs:
            for k in keys_for_pr(repo, pnum):
                if k not in bks:
                    bks.append(k)
        pr_short = ", ".join("%s#%s" % (repo.split("/")[-1], p) for p in prs) if (repo and prs) else str(run.get("title") or wf)
        gk = bks[0] if bks else ("pr:%s#%s" % (repo, prs[0]) if (repo and prs) else "wf:" + str(run.get("runId") or wf))
        if wf == "review":
            for pnum in prs:
                active_review_prs.add((repo, pnum))
            running_rev_steps = [s for s in (run.get("openSteps") or []) if s.get("kind") == "agent" and s.get("status") in ACTUALLY_RUNNING_STATUSES]
            if running_rev_steps:
                for st in running_rev_steps:
                    rname = str(st.get("name") or "reviewer").removeprefix("review-")
                    _add_running(gk, bks, pr_short, "reviewer (%s)" % rname, st.get("startedAt") or run.get("startedAt") or "")
            else:
                detail = (" (%s)" % run["detail"]) if run.get("detail") else ""
                _add_waiting(gk, bks, pr_short, "waiting on review of %s%s" % (pr_short, detail))
        elif wf == "land":
            for pnum in prs:
                active_land_prs.add((repo, pnum))
            if run.get("status") in ACTUALLY_RUNNING_STATUSES:
                _add_running(gk, bks, pr_short, "merge (%s)" % pr_short, run.get("updatedAt") or run.get("startedAt") or "")
            else:
                detail = (" (%s)" % run["detail"]) if run.get("detail") else ""
                _add_waiting(gk, bks, pr_short, "waiting on merge of %s%s" % (pr_short, detail))
        elif run.get("status") == "waiting":
            detail = (" (%s)" % run["detail"]) if run.get("detail") else ""
            _add_waiting(gk, bks, str(run.get("title") or wf), "waiting on %s%s" % (wf, detail))

    # 2. WAITING ON BUILD, REVIEW, OR MERGE (from watched open PRs on ANY live unsettled thread, including asking/coordinator/steward chats)
    watch_threads = []
    seen_watch_tids = set()
    for t in list(db.get("threads") or []) + list(db.get("running_threads") or []) + list((db.get("unsettled_thread_meta") or {}).values()):
        tid = t.get("threadId") or ""
        if not tid or tid in seen_watch_tids:
            continue
        seen_watch_tids.add(tid)
        watch_threads.append(t)

    for t in watch_threads:
        tid = t.get("threadId") or ""
        bks = keys_for_thread(tid, t.get("title", ""), t.get("pullRequests") or ())
        gk = bks[0] if bks else "thread:" + tid
        for pr in t.get("pullRequests") or []:
            watch = pr.get("watch")
            if not isinstance(watch, dict) or pr.get("state") != "open":
                continue
            repo, num = pr.get("repository") or "", pr.get("number")
            pr_bks = keys_for_pr(repo, num) or bks
            pr_gk = pr_bks[0] if pr_bks else ("pr:%s#%s" % (repo, num) if (repo and num) else gk)
            pr_short = "%s#%s" % (repo.split("/")[-1] if repo else "PR", num)
            failed = watch.get("failedChecks") or []
            pending = bool(watch.get("checksPending"))
            owed = [c for c in (watch.get("owedChecks") or []) if c not in failed]
            if failed and pending:
                owed_s = (" (%s)" % ", ".join(owed)) if owed else ""
                _add_waiting(pr_gk, pr_bks, t.get("title", pr_short), "checks failed on %s (%s); still waiting on checks%s" % (pr_short, ", ".join(failed), owed_s), t.get("link") or "")
            elif failed:
                _add_waiting(pr_gk, pr_bks, t.get("title", pr_short), "checks failed on %s (%s)" % (pr_short, ", ".join(failed)), t.get("link") or "")
            elif pending:
                owed_s = (" (%s)" % ", ".join(owed)) if owed else ""
                _add_waiting(pr_gk, pr_bks, t.get("title", pr_short), "waiting on build/checks for %s%s" % (pr_short, owed_s), t.get("link") or "")
            elif (repo, num) in active_review_prs or (repo, num) in active_land_prs:
                continue
            elif watch.get("until") == "merged":
                _add_waiting(pr_gk, pr_bks, t.get("title", pr_short), "waiting on review or merge of %s" % pr_short, t.get("link") or "")
            elif watch.get("until") == "checks":
                _add_waiting(pr_gk, pr_bks, t.get("title", pr_short), "waiting on checks for %s" % pr_short, t.get("link") or "")
        bg_tasks = t.get("pendingBackgroundTasks") or []
        if bg_tasks and tid not in running_tids:
            _add_waiting(gk, bks, t.get("title", ""), "waiting on %d background job%s" % (len(bg_tasks), "" if len(bg_tasks) == 1 else "s"), t.get("link") or "")

    # 3. HELD BY ALLOWANCE CHECK (pace-check list --json)
    paces_by_plan = {}
    for p in pace_data.get("paces") or []:
        if isinstance(p, dict) and p.get("plan"):
            paces_by_plan[str(p["plan"])] = p
    held_items = []
    held_board_keys = set()
    for h in pace_data.get("held") or []:
        if not isinstance(h, dict):
            continue
        tid = str(h.get("thread") or "")
        t_rec = threads_by_id.get(tid) or {}
        bks = keys_for_thread(tid, t_rec.get("title", ""), t_rec.get("pullRequests") or ())
        for bk in bks:
            held_board_keys.add(bk)
        plan = str(h.get("plan") or h.get("harness") or "allowance")
        msgs = h.get("messages") if isinstance(h.get("messages"), list) else []
        targets = [[bk] for bk in bks] if bks else [[]]
        for bk_list in targets:
            primary_bk = bk_list[0] if bk_list else ""
            held_items.append({
                "boardKeys": bk_list,
                "title": _clean_plain_title(t_rec.get("title") or tid, primary_bk, plane_items),
                "plan": plan,
                "heldSince": str(h.get("held_since") or ""),
                "queuedCount": len(msgs),
                "frees": _fmt_what_frees_plan(plan, paces_by_plan),
                "link": t_rec.get("link") or "",
                "alsoRunning": tid in running_tids,
            })

    # 4. RESTING (from board "Waits for:" lines, active items not already running/waiting/held)
    active_board_keys = set(held_board_keys)
    for g in list(running_groups.values()) + list(waiting_groups.values()):
        active_board_keys.update(g.get("boardKeys") or [])

    resting_items = []
    backlog_resting_count = 0
    for bk, h in sorted(handoffs.items(), key=lambda kv: (int(kv[0].split("-")[1]) if "-" in kv[0] and kv[0].split("-")[1].isdigit() else 999999, kv[0])):
        ho = str(h.get("handoff") or "").strip()
        if not ho.startswith("Waits for:"):
            continue
        if bk in active_board_keys:
            continue
        pe = plane_items.get(bk) if isinstance(plane_items.get(bk), dict) else {}
        st_name = str(pe.get("state_name") or "").strip().lower()
        if st_name in ("done", "cancelled", "canceled"):
            continue
        if st_name == "backlog":
            backlog_resting_count += 1
            continue
        waits_text = ho.removeprefix("Waits for:").strip()
        resting_items.append({
            "boardKey": bk,
            "title": _clean_plain_title(bk, bk, plane_items),
            "waitsFor": waits_text,
        })

    # Sort running newest activity first
    running_list = sorted(
        running_groups.values(),
        key=lambda e: parse_time(e["lastActivityAt"]) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    waiting_list = sorted(waiting_groups.values(), key=lambda e: e["title"].lower())
    return {
        "running": running_list,
        "waiting": waiting_list,
        "held": held_items,
        "resting": resting_items,
        "backlog_resting_count": backlog_resting_count,
    }


def format_in_flight_lines(in_flight, now):
    """Render `# In flight` as four factual subsections with plain titles."""
    out = ["", "# In flight"]
    running = in_flight.get("running") or []
    out.append("## Running now (%d)" % len(running))
    if not running:
        out.append("- None.")
    else:
        for item in running:
            bks = ", ".join(item["boardKeys"])
            bk_s = (" (%s)" % bks) if bks else ""
            actors = ", ".join(item["actors"]) if item["actors"] else "agent"
            ago_s = _fmt_ago_short(now, item.get("lastActivityAt"))
            act_s = (", last activity %s" % ago_s) if ago_s else ""
            out.append("- %s%s: %s running%s" % (item["title"], bk_s, actors, act_s))

    waiting = in_flight.get("waiting") or []
    out.append("## Waiting on build, review, or merge (%d)" % len(waiting))
    if not waiting:
        out.append("- None.")
    else:
        for item in waiting:
            bks = ", ".join(item["boardKeys"])
            bk_s = (" (%s)" % bks) if bks else ""
            out.append("- %s%s: %s" % (item["title"], bk_s, "; ".join(item["reasons"])))

    held = in_flight.get("held") or []
    out.append("## Held by allowance check (%d)" % len(held))
    if not held:
        out.append("- None.")
    else:
        for item in held:
            bks = ", ".join(item["boardKeys"])
            bk_s = (" (%s)" % bks) if bks else ""
            since_s = _fmt_ago_short(now, item.get("heldSince"))
            held_for = ("held since %s; " % since_s) if since_s else ""
            q_s = ("%d queued; " % item["queuedCount"]) if item.get("queuedCount") else ""
            also_s = "next turn held while current turn finishes; " if item.get("alsoRunning") else ""
            out.append("- %s%s: %s%s%s%s" % (item["title"], bk_s, also_s, held_for, q_s, item["frees"]))

    resting = in_flight.get("resting") or []
    backlog_cnt = int(in_flight.get("backlog_resting_count") or 0)
    out.append("## Resting (%d)" % len(resting))
    if not resting:
        out.append("- None.")
    else:
        for item in resting:
            out.append("- %s (%s): waits for %s" % (item["title"], item["boardKey"], item["waitsFor"]))
    if backlog_cnt > 0:
        out.append("  (+%d deferred Backlog items with board wait dates omitted)" % backlog_cnt)
    return out


def build_ending_resolver(*, needs=(), in_flight=None, handoffs=None, plane_items=None, db=None, now=None):
    """Build a resolver returning `(display_ending, fingerprint_ending)` for an unread result.

    Returns one of:
      - decision for him, with its card (matching an explicit open/folded card ID in text, board handoff, or board key)
      - next step, with who has it and whether it runs or what it waits for
      - finished, nothing follows
      - no board item (unlinked entry with no open card in text; Main judges finished vs unfollowed)
      - nobody is following this up (open board item with no card, run, wait, or owner)
    `fingerprint_ending` omits ticking relative ages while keeping card numbers so renumbered cards refresh unread items.
    """
    in_flight = in_flight if isinstance(in_flight, dict) else {}
    handoffs = handoffs if isinstance(handoffs, dict) else {}
    plane_items = plane_items if isinstance(plane_items, dict) else {}
    db = db if isinstance(db, dict) else {}

    need_by_bk = {}
    need_by_run = {}
    for nd in needs or ():
        if not isinstance(nd, dict):
            continue
        rid = str(nd.get("runId") or "")
        if rid:
            need_by_run[rid] = nd
        for fid in nd.get("folds") or ():
            fs_id = str(fid or "").strip()
            if fs_id:
                need_by_run.setdefault(fs_id, nd)
        for bk in nd.get("board_keys") or ():
            need_by_bk.setdefault(str(bk), nd)

    running_by_bk = {}
    for r in in_flight.get("running") or ():
        for bk in r.get("boardKeys") or ():
            running_by_bk.setdefault(bk, r)

    waiting_by_bk = {}
    for w in in_flight.get("waiting") or ():
        for bk in w.get("boardKeys") or ():
            waiting_by_bk.setdefault(bk, w)

    held_by_bk = {}
    for h in in_flight.get("held") or ():
        for bk in h.get("boardKeys") or ():
            held_by_bk.setdefault(bk, h)

    thread_titles = {}
    for t in list(db.get("threads") or []) + list(db.get("running_threads") or []) + list((db.get("unsettled_thread_meta") or {}).values()):
        if isinstance(t, dict) and t.get("threadId"):
            thread_titles.setdefault(str(t["threadId"]), _clean_plain_title(t.get("title") or "", "", {}))

    def _lead_label(bk):
        h = handoffs.get(bk) if isinstance(handoffs.get(bk), dict) else {}
        tid = str(h.get("lead") or "").strip()
        if not tid:
            ho = str(h.get("handoff") or "").strip()
            if ho.startswith("Given to:"):
                tid = ho.removeprefix("Given to:").strip().rstrip(".")
        if not tid:
            return ""
        return thread_titles.get(tid) or tid[:24]

    def _fmt_decision(nd):
        rid = str(nd.get("runId") or "").strip()
        if not rid:
            return None
        num = nd.get("n")
        card_s = ("card #%s (%s)" % (num, rid[:8])) if num else ("card %s" % rid[:8])
        return "decision for him — %s" % card_s, "decision:%s:%s" % (num or "", rid)

    def _match_open_card_in_text(text):
        if not text or not need_by_run:
            return None
        for tok in re.findall(r"\b([0-9a-f]{8,64})\b", str(text), re.IGNORECASE):
            low = tok.lower()
            matches = [cand for rid, cand in need_by_run.items() if rid.lower().startswith(low)]
            # Multiple runIds (e.g. gate + folded card) pointing to the same need dict still identify one card.
            uniq = {id(c): c for c in matches}
            if len(uniq) == 1:
                return next(iter(uniq.values()))
        return None

    def resolve(board_keys, text=""):
        bks = [str(k).upper() for k in (board_keys or ()) if str(k).strip()]

        # 1. Decision for him, with its card (explicit card ID in text -> board handoff -> board key)
        nd_txt = _match_open_card_in_text(text)
        if nd_txt is not None:
            res = _fmt_decision(nd_txt)
            if res is not None:
                return res

        for bk in bks:
            nd = None
            h = handoffs.get(bk) if isinstance(handoffs.get(bk), dict) else {}
            ho = str(h.get("handoff") or "")
            m = re.search(r"\bcard\s+([0-9a-f]{8,64})\b", ho, re.IGNORECASE)
            if m:
                cid = m.group(1).lower()
                for rid, cand in need_by_run.items():
                    if rid.lower().startswith(cid):
                        nd = cand
                        break
            if nd is None:
                nd = need_by_bk.get(bk)
            if nd is not None:
                res = _fmt_decision(nd)
                if res is not None:
                    return res

        if not bks:
            return "no board item", "no-board-item"

        # 2. Next step (running -> waiting -> held -> board Waits for -> assigned lead)
        for bk in bks:
            r = running_by_bk.get(bk)
            if r is not None:
                actors = ", ".join(r.get("actors") or ["agent"])
                ago_s = _fmt_ago_short(now, r.get("lastActivityAt")) if now is not None else ""
                act_s = (", last activity %s" % ago_s) if ago_s else ""
                return "next step (%s): %s running%s" % (bk, actors, act_s), "running:%s:%s" % (bk, actors)

        for bk in bks:
            w = waiting_by_bk.get(bk)
            if w is not None:
                reasons = "; ".join(w.get("reasons") or ["waiting"])
                owner = _lead_label(bk)
                who = ("%s, " % owner) if owner else ""
                return "next step (%s): %s%s" % (bk, who, reasons), "waiting:%s:%s:%s" % (bk, owner, reasons)

        for bk in bks:
            pe = plane_items.get(bk) if isinstance(plane_items.get(bk), dict) else {}
            if str(pe.get("state_name") or "").strip().lower() in ("done", "cancelled", "canceled"):
                continue
            h = held_by_bk.get(bk)
            if h is not None:
                frees = str(h.get("frees") or "held by allowance check")
                owner = _lead_label(bk)
                who = ("%s, " % owner) if owner else ""
                return "next step (%s): %sheld by allowance check (%s)" % (bk, who, frees), "held:%s:%s:%s" % (bk, owner, frees)

        for bk in bks:
            pe = plane_items.get(bk) if isinstance(plane_items.get(bk), dict) else {}
            st = str(pe.get("state_name") or "").strip().lower()
            if st in ("done", "cancelled", "canceled"):
                continue
            h = handoffs.get(bk) if isinstance(handoffs.get(bk), dict) else {}
            ho = str(h.get("handoff") or "").strip()
            owner = _lead_label(bk)
            if ho.startswith("Waits for:"):
                waits = ho.removeprefix("Waits for:").strip()
                who = ("%s, " % owner) if owner else ""
                return "next step (%s): %swaits for %s" % (bk, who, waits), "resting:%s:%s:%s" % (bk, owner, waits)
            if owner:
                return "next step (%s): assigned to %s (idle)" % (bk, owner), "assigned:%s:%s" % (bk, owner)

        # 3. Finished, nothing follows (all linked board items are Done or Cancelled)
        states = [str((plane_items.get(bk) or {}).get("state_name") or "").strip().lower() for bk in bks]
        if states and all(st in ("done", "cancelled", "canceled") for st in states):
            return "finished, nothing follows", "finished"

        # 4. Nobody is following this up
        return "nobody is following this up", "nobody"

    return resolve


def _resolve_reader():
    dispatcher = os.environ.get("BLOOD_EXEC") or Path.home() / ".local/bin/blood-exec"
    try:
        resolved = subprocess.run([dispatcher, "--resolve", "true", "--", "fleet-sources"],
                                  check=True, capture_output=True, text=True)
    except FileNotFoundError:
        return None
    return resolved.stdout.strip() or None


def _wire_value(value):
    if isinstance(value, datetime):
        return utc_stamp(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"unsupported fleet source value: {type(value).__name__}")


def _from_wire(name, result):
    if name in ("read_actions", "read_workflow_alerts", "coordinator_thread_id", "load_steward_ids",
                "read_pace_check", "read_board_handoffs"):
        value, error = result
        if name == "load_steward_ids":
            value = frozenset(value)
        if name in ("read_actions", "read_workflow_alerts"):
            value = _from_wire("parse_actions_lines" if name == "read_actions" else "parse_workflow_alerts", value)
        return value, error
    if name == "parse_actions_lines":
        for rows in result.values():
            for row in rows:
                row["dt"] = parse_time(row["dt"])
    if name == "parse_workflow_alerts":
        for row in result:
            row["dt"] = parse_time(row["dt"])
    if name == "read_talk":
        result["since"] = parse_time(result["since"])
        for row in result["said"]:
            row["at"] = parse_time(row["at"])
    return result


def _request(binary, name, args, kwargs):
    request = json.dumps(dict(function=name, args=args, kwargs=kwargs), default=_wire_value, ensure_ascii=False)
    output = subprocess.run([binary], input=request.encode(), capture_output=True)
    if output.returncode:
        message = output.stderr.decode(errors="replace").strip() or f"fleet-sources exited {output.returncode}"
        if name in ("read_talk", "read_threads_db"):
            raise sqlite3.OperationalError(message)
        raise RuntimeError(message)
    return _from_wire(name, json.loads(output.stdout))


def _native_ending_resolver(binary, function):
    @wraps(function)
    def build(*, needs=(), in_flight=None, handoffs=None, plane_items=None, db=None, now=None):
        context = dict(needs=list(needs or ()), in_flight=in_flight, handoffs=handoffs,
                       plane_items=plane_items, db=db, now=now)

        def resolve(board_keys, text=""):
            query = [list(board_keys or ()), text]
            result, = _request(binary, "resolve_endings", [], dict(context, queries=[query]))
            return tuple(result)

        return resolve

    return build


def _native_reader(binary, function):
    name = function.__name__

    @wraps(function)
    def read(*args, **kwargs):
        if "connect" in kwargs:
            return function(*args, **kwargs)
        if name in ("parse_actions_lines", "parse_workflow_alerts"):
            if args:
                args = (list(args[0]), *args[1:])
            else:
                kwargs["lines"] = list(kwargs["lines"])
        if name == "build_in_flight" and isinstance(kwargs.get("pr_keys_map"), dict):
            kwargs["pr_keys_map"] = list(kwargs["pr_keys_map"].items())
        return _request(binary, name, args, kwargs)

    return read


_READER = _resolve_reader()
if _READER:
    build_ending_resolver = _native_ending_resolver(_READER, build_ending_resolver)
    for _function in (read_threads_db, read_talk, read_actions, read_workflow_alerts, read_state_fyis,
                      coordinator_thread_id, load_steward_ids, read_pace_check, read_board_handoffs,
                      parse_actions_lines, parse_workflow_alerts, parse_unsent_fyis, has_evidence,
                      build_in_flight, format_in_flight_lines):
        globals()[_function.__name__] = _native_reader(_READER, _function)

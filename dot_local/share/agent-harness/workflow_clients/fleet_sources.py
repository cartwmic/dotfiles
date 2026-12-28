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
from urllib.parse import parse_qs, unquote_plus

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


def _omit_interruption(con, child, result, at=None, task=None):
    """Report a shared stop once, on the lead. Match the task before considering run order."""
    text = str(result or "").strip()
    if not text or text.startswith(("Stopped with its parent.", "Stopped with its parent:")):
        return True
    if not child:
        return False
    return con.execute("""
        SELECT 1 FROM orchestration_v2_projection_turn_items
        WHERE thread_id = :child AND type = 'run_interrupt_request' AND status = 'completed'
          AND run_id = (SELECT run_id FROM orchestration_v2_projection_runs
                        WHERE thread_id = :child AND (:at IS NULL OR requested_at <= :at)
                          AND (:task IS NULL OR COALESCE(json_extract(payload_json, '$.delegatedTaskId'), :task) = :task)
                        ORDER BY json_extract(payload_json, '$.delegatedTaskId') = :task DESC, ordinal DESC LIMIT 1)
        LIMIT 1
    """, {"child": child, "at": at, "task": task}).fetchone() is not None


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
                if status == "interrupted" and _omit_interruption(con, child, helper.get("result"), updated, helper.get("id")):
                    continue
                title = helper.get("title") or "helper"
                failures.append("%s / %s: %s at %s" % (parents[parent], title, status, updated))
        for parent, tid, title in helpers:
            if tid not in recorded and parent in parents and (status := _latest_run_status(con, tid)) in ("failed", "interrupted"):
                message = _last_message_text(con, tid)
                if status == "interrupted" and _omit_interruption(con, tid, message):
                    continue
                failures.append("%s / %s: %s %s" % (parents[parent], title or tid, status, message))
        active_runs, failed_runs, later = [], [], set()
        for rid, wf, title, status, detail, started, raw, result, ended in con.execute(
            """
            SELECT run_id, workflow, title, status, detail, started_at, input_json, result_json, ended_at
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
                   "detail": detail, "startedAt": started, "endedAt": ended,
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

        last_messages = {thread["threadId"]: _last_message_text(con, thread["threadId"]) for thread in threads + closed_leads}

        unreadable_ids = sorted(unreadable)
        return {
            "threads": threads,
            "threads_error": unreadable_threads_error(unreadable_ids),
            "unreadable_thread_ids": unreadable_ids,
            "closed_leads": closed_leads,
            "active_runs": active_runs,
            "failures": failures,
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

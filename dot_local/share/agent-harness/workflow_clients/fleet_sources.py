"""Read-only fleet data sources shared by fleet-view and coordinator-digest.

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

DEFAULT_DB = Path.home() / ".t3/userdata/statev2.sqlite"
DEFAULT_HQ_ROOT = Path.home() / ".local/share/coordinator-workspace"
DEFAULT_STATE_MD = DEFAULT_HQ_ROOT / "STATE.md"
THREAD_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")
REL_SHORT_RE = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)
REL_AGO_RE = re.compile(r"^\s*(\d+)\s+(minute|minutes|min|mins|hour|hours|hr|hrs|day|days|week|weeks)\s+ago\s*$", re.IGNORECASE)
YESTERDAY_RE = re.compile(r"^\s*yesterday(?:\s+(\d{1,2}):(\d{2}))?\s*$", re.IGNORECASE)
UNIT_SECONDS = {
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}
WORKING_STATUSES = frozenset({"running", "starting", "preparing", "queued"})
IDLE_FOLD = timedelta(hours=24)
# The outcomes of watchdog and steward rows that the digest leaves out. Every other outcome is shown, a new or unknown one too.
# A word belongs here only when nobody needs to act on it: nothing was wrong, or the run goes on and any finding has its own row.
# tests/fleet-view/test_fleet_sources.py reads the code that writes these rows and fails on a word nobody has sorted yet.
ROUTINE_OUTCOMES = frozenset({
    # Nothing found, or nothing to do this time.
    "ok", "healthy", "quiet", "proof", "precheck-quiet",
    "skipped", "skipped-concurrent", "skipped-disabled", "skipped-interval", "skipped-transient", "skipped-weekday",
    # Found, and followed by a row of its own, an open card or a message to the Coordinator.
    "candidates", "info-logged", "deduped", "judged", "missing-handoff", "seen", "told", "suppressed", "carded",
    "ask-notified", "ask-answered", "open-carded",
    # Over, delivered or saved.
    "cleared", "left", "open-cleared", "sent", "confirmed", "superseded", "delivered", "run-end-notified", "relay-confirmed", "thread-saved", "false-alert",
    # A lookup failed and the step went on without it: the card still opens and the gate is still tracked.
    "dedup-skip-untagged", "dedup-unavailable", "owner-lookup-error",
    # The relay's reply could not be read this time: the next scan reads again, and the watchdog reports the fault itself when it lasts.
    "relay-read-error",
    # The relay had not answered in time. The watchdog settles the notice later: a lost one then gets its own row, which is shown.
    "relay-queued-timeout",
})
QUOTE_CAP = 800  # a first paragraph longer than this is cut after its last full sentence inside it
LINK_SPAN = re.compile(r"\[[^\]]*\]\([^)]*\)|\S*://\S*")  # a Markdown link or a bare URL: no cut lands inside one
SENTENCE_END = re.compile(r"""[.!?]["')\]”’]*(?= )""")  # a sentence ends at its punctuation when a space follows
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


def parse_since(text, now):
    """Parse --since deterministically into an aware UTC datetime.

    Accepts ISO-8601 dates/timestamps, short spans (30m, 24h, 7d, 1w),
    relative phrases ("24 hours ago", "2 days ago"), "yesterday [HH:MM]".
    "yesterday" and a date with no time are local; a timestamp with no zone is UTC, like the digest header.
    Raises ValueError with accepted formats on invalid or out-of-range input.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("empty --since; expected ISO-8601, e.g. 24h, 30m, 7d, '24 hours ago', or 'yesterday 09:00'")
    m = REL_SHORT_RE.match(raw) or REL_AGO_RE.match(raw)
    if m:
        amount = int(m.group(1))
        if amount <= 0:
            raise ValueError("--since duration must be positive")
        try:
            return now - timedelta(seconds=amount * UNIT_SECONDS[m.group(2).lower()])
        except OverflowError as error:
            raise ValueError("--since duration %r is out of range" % raw) from error
    m = YESTERDAY_RE.match(raw)
    if m:
        day = now.astimezone().date() - timedelta(days=1)  # the owner's day, not UTC's
        hour = int(m.group(1)) if m.group(1) is not None else 0
        minute = int(m.group(2)) if m.group(2) is not None else 0
        if hour > 23 or minute > 59:
            raise ValueError("invalid time in --since %r" % raw)
        return datetime(day.year, day.month, day.day, hour, minute).astimezone(timezone.utc)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            return datetime.strptime(raw, "%Y-%m-%d").astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    parsed = parse_time(raw)
    if parsed is not None and re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", raw):
        return parsed
    raise ValueError(
        "invalid --since %r; accepted: ISO-8601 (2026-12-20T10:00Z), 30m, 24h, 7d, '24 hours ago', 'yesterday [HH:MM]'" % raw
    )


def in_window(when, cutoff=None, until=None):
    """Half-open: cutoff <= when < until, so one digest's end can be the next one's start. A bound of None is open."""
    return (cutoff is None or when >= cutoff) and (until is None or when < until)


def span(delta):
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh" % (seconds // 3600)
    return "%dd" % (seconds // 86400)


def utc_stamp(when):
    """The full-precision UTC text of an instant. parse_since and parse_time read it back unchanged."""
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def short_line(text, limit=140):
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def first_paragraph(text, more):
    """The first paragraph of a text (up to its first blank line), whitespace folded onto one line. At most QUOTE_CAP characters is
    printed whole. Longer: cut after the last full sentence that ends within QUOTE_CAP characters, then `more`. With no sentence end inside that
    limit, cut at the last space inside it. A first word longer than the limit is kept whole and the cut is at the next space after it. A
    sentence end or a space inside a Markdown link or a bare URL is never a cut point, so a link is never split. `more` is added whenever text is
    left out, a later paragraph included, and only then. Nothing is cut with an ellipsis."""
    body = str(text or "").strip()
    first, _, rest = re.sub(r"\n[ \t]*\n\s*", "\n\n", body).partition("\n\n")
    flat = " ".join(first.split())
    left_out = more if rest.strip() else ""
    if len(flat) <= QUOTE_CAP:
        return flat + left_out
    spans = [(m.start(), m.end()) for m in LINK_SPAN.finditer(flat)]

    def inside(at):
        return any(start < at < end for start, end in spans)

    ends = [m.end() for m in SENTENCE_END.finditer(flat) if m.end() <= QUOTE_CAP and not inside(m.start()) and not inside(m.end())]
    if ends:
        return flat[: ends[-1]] + more
    spaces = [at for at, char in enumerate(flat) if char == " " and not inside(at)]
    before = [at for at in spaces if at <= QUOTE_CAP]
    after = [at for at in spaces if at > QUOTE_CAP]
    cut = before[-1] if before else (after[0] if after else None)
    return flat + left_out if cut is None else flat[:cut] + more


def refusal_reason(rec):
    """Why land refused, short enough for one line and with its links whole. Text left out is named with the place that holds it."""
    reason = re.sub(r"^Address review findings for (?:#|pr-)\d+[:\s]+", "", rec.get("reason") or "")
    return first_paragraph(reason, " (more in `change replay %s`)" % rec["change_id"] if rec.get("change_id") else " (more in the action log)")


def fyi_id(text):
    norm = " ".join(str(text or "").split()).encode("utf-8")
    return hashlib.sha256(norm).hexdigest()[:8]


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


def is_parked_lead(thread, now, *, has_active_run=False, idle_fold=IDLE_FOLD):
    """True when an open lead has been idle past idle_fold with no active work, PR, or linked run."""
    if has_active_run or not is_idle_thread(thread):
        return False
    if any(p.get("state") == "open" and p.get("number") for p in thread.get("pullRequests") or []) or thread.get("openPullRequestCount"):
        return False
    updated = parse_time(thread.get("updatedAt")) or now
    return now - updated > idle_fold


def normalize_prs(raw_prs):
    """Normalize payload.pullRequests into fleet-view's pullRequests list shape."""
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


def normalize_workflow_result(raw_json):
    try:
        result = json.loads(raw_json) if raw_json else None
    except ValueError:
        return None
    return result if isinstance(result, dict) else None


FYI_SECTION = re.compile(r"^##\s+Unsent\s+FYIs\b[^\n]*(?:\n|\Z)(.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL | re.IGNORECASE)


NOTE_BULLET = re.compile(r"^\s*[-*+](?:\s+(.*))?$")
NOTE_SUBHEADING = re.compile(r"^ {0,3}#{1,6}\s")


def parse_unsent_fyis(state_md_text):
    """Every note under `## Unsent FYIs` in STATE.md, whole and in file order, without mutating the file.

    The heading may have words after it, such as `(for next digest)`. A bullet, a paragraph and a sub-heading line are each one note.
    An indented paragraph after a blank line is part of the note before it. A note that is only "None", "Nothing" or "n/a" is left out.

    Returns a list of {"id": 8-hex-sha256, "text": normalized-note}.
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
        items.append({"id": fyi_id(body), "text": body})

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


def parse_actions_lines(lines, cutoff=None, *, include_refusals=True, until=None):
    """Count the newest valid result per (run, change_id, action), ignoring results at or after `until`.

    receipt_ids decides which results are the same receipt. A landing without its evidence is in no list: `ignored` counts those in the window.
    A merge wins a tie with a refusal. Both modes count refusals in the window.
    Only fleet-view needs unresolved refusals from before the cutoff to annotate open PRs.
    """
    terminal = {}
    ignored = 0
    for line in lines:
        if not isinstance(line, str) or '"result"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("stage") != "result":
            continue
        if not is_terminal_result(row):
            continue
        outcome = row["outcome"]
        ts = parse_time(row.get("ts"))
        # `until` applies before the newest result is picked: a later one must not hide the one that belongs to this window.
        if ts is None or not in_window(ts, None if include_refusals else cutoff, until):
            continue
        if not has_evidence(row):
            ignored += in_window(ts, cutoff)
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
        prev = terminal.get(key)
        if prev and (prev["dt"], prev["outcome"] != "refused") >= (ts, outcome != "refused"):
            continue
        terminal[key] = rec

    merged, refused, latest_refusal = [], [], {}
    # Replay chronologically, clearing a refusal when a merge has the same timestamp.
    for rec in sorted(terminal.values(), key=lambda r: (r["dt"], r["outcome"] != "refused")):
        is_refusal = rec["outcome"] == "refused"
        if in_window(rec["dt"], cutoff):
            (refused if is_refusal else merged).append(rec)
        if include_refusals:
            for pr in rec["prs"]:
                pr_key = (rec["repo"], pr)
                if is_refusal:
                    latest_refusal[pr_key] = rec
                else:
                    latest_refusal.pop(pr_key, None)
    return {"merged": merged[::-1], "refused": refused[::-1], "latest_refusal": latest_refusal, "ignored": ignored}


ALERT_WORKFLOWS = ("watchdog", "steward")
WORKFLOW_FIELD = re.compile(r'"workflow"\s*:\s*"(?:%s)' % "|".join(ALERT_WORKFLOWS))
OUTCOME_FIELD = re.compile(r'"outcome"\s*:\s*"([^"]*)"')


def is_routine_outcome(outcome):
    return outcome.lower() in ROUTINE_OUTCOMES


def may_hold_alert(line):
    """Cheap check before JSON parsing: parsing every record of this growing log made the digest slow.

    It drops a watchdog or steward line only when every outcome on it is routine. A line whose outcome it cannot find goes on to the parser.
    """
    if ('"watchdog' not in line and '"steward' not in line) or not WORKFLOW_FIELD.search(line):
        return False
    outcomes = OUTCOME_FIELD.findall(line)
    return not outcomes or not all(map(is_routine_outcome, outcomes))


def parse_workflow_alerts(lines, cutoff=None, until=None):
    """The watchdog and steward rows in the window whose outcome is not routine, newest first."""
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
            "detail": first_paragraph(row.get("detail") or row.get("reason") or row.get("summary"), " (more in agent-ops/workflows.jsonl)"),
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
    """Which receipt this is, for choosing the newest result and for the logs. Without a run or change ID, its own details name it.

    The reason appears only as a fingerprint, so a log never holds its text.
    """
    ids = {"change_id": rec["change_id"], "run": rec["run"], "action": rec["action"]}
    if not (rec["change_id"] or rec["run"]):
        ids.update(repo=rec["repo"], prs=rec["prs"], ts=utc_stamp(rec["dt"]), outcome=rec["outcome"], merge_sha=rec["merge_sha"],
                   failed_stage=rec["failed_stage"], reason_sha256=hashlib.sha256(rec["reason"].encode("utf-8", "replace")).hexdigest()[:16])
    return ids


def format_receipt_line(rec):
    """One landed PR or approved override, shared by the two Markdown views."""
    repo = rec["repo"]
    nums = ", ".join(f"[#{p}](https://github.com/{repo}/pull/{p})" if repo else f"#{p}"
                     for p in rec["prs"]) or rec["change_id"][:8]
    label = repo + " " if repo else ""
    sha = " (`%s`)" % rec["merge_sha"][:8] if rec["merge_sha"] else ""
    kind = "override" if rec["action"] == "owner-override" else "merged"
    return "- %s %s%s%s" % (kind, label, nums, sha)


def format_ignored_line(count):
    """The line that keeps a landing without its evidence from looking like no landing, shared by the two Markdown views."""
    return "- %d landing result%s ignored: %s evidence is missing in actions.jsonl" % (count, *(("", "its") if count == 1 else ("s", "their")))


def state_freshness(state_mtime, cutoff, now):
    """Use the same UTC precision for the note window, displayed age and log."""
    if state_mtime is None:
        return None, None, None
    mtime_dt = datetime.fromtimestamp(state_mtime, tz=timezone.utc)
    return mtime_dt, max(0, int((now - mtime_dt).total_seconds())), mtime_dt < cutoff


def digest_is_quiet(cutoff, now, *, landed, refused, closed_leads, decisions, alerts, fyis, ignored=0, state_mtime=None, heading_found=True):
    """Old notes alone never trigger a new digest. A missing notes heading or an ignored landing always does."""
    _, _, state_older = state_freshness(state_mtime, cutoff, now)
    fresh_notes = fyis and not state_older
    return not (landed or refused or ignored or closed_leads or decisions or alerts or fresh_notes or not heading_found)


def format_digest(since_label, cutoff, now, *, landed, refused, closed_leads, decisions, alerts, fyis, ignored=0, state_mtime=None, heading_found=True):
    """Format a concise, mobile-friendly deterministic digest. Quiet on zero signal."""
    if digest_is_quiet(cutoff, now, landed=landed, refused=refused, closed_leads=closed_leads, decisions=decisions,
                       alerts=alerts, fyis=fyis, ignored=ignored, state_mtime=state_mtime, heading_found=heading_found):
        return "Nothing new since %s.\n" % since_label
    out = ["**Digest since %s** (%s)" % (since_label, utc_stamp(now))]
    if landed or refused or ignored:
        out.append("")
        out.append("**PRs (%d landed · %d refused)**" % (len(landed), len(refused)))
        if ignored:
            out.append(format_ignored_line(ignored))
        out.extend(format_receipt_line(rec) for rec in landed)
        # Group repeated refusals by PR so one stuck PR does not hide others on mobile.
        grouped_refused = []
        seen_refused = {}
        for rec in refused:
            key = (rec["repo"], tuple(rec["prs"])) if rec["prs"] else (rec["repo"], rec["change_id"])
            if key in seen_refused:
                seen_refused[key]["count"] += 1
            else:
                entry = {"rec": rec, "count": 1}
                seen_refused[key] = entry
                grouped_refused.append(entry)
        for entry in grouped_refused:
            rec = entry["rec"]
            nums = ", ".join("#%d" % p for p in rec["prs"]) or rec["change_id"][:8]
            label = rec["repo"] + " " if rec["repo"] else ""
            times = " (%d×, latest" % entry["count"] if entry["count"] > 1 else ""
            stage = " at %s" % rec["failed_stage"] if rec["failed_stage"] else ""
            close = ")" if entry["count"] > 1 else ""
            reason = refusal_reason(rec)
            why = ": " + reason if reason else ""
            out.append("- refused %s%s%s%s%s%s" % (label, nums, times, stage, close, why))
    if closed_leads:
        out.append("")
        out.append("**Closed leads (%d)**" % len(closed_leads))
        for lead in closed_leads:
            out.append("- %s" % short_line(lead.get("title") or lead.get("threadId") or "lead", 100))
    if decisions:
        out.append("")
        out.append("**Decisions (%d)**" % len(decisions))
        for d in decisions:
            out.append("- %s → %s" % (
                short_line(d.get("key") or d.get("title") or d.get("runId") or "card", 80),
                d.get("choice") or d.get("outcome") or d.get("status") or "",
            ))
    if alerts:
        out.append("")
        out.append("**Watchdog & stewards (%d)**" % len(alerts))
        for a in alerts:
            out.append("- %s (%s)%s" % (
                a["workflow"] or a["action"] or "alert",
                a["outcome"],
                ": %s" % a["detail"] if a["detail"] else "",
            ))
    if fyis:
        out.append("")
        age_note = ""
        _, age_seconds, state_older = state_freshness(state_mtime, cutoff, now)
        if age_seconds is not None:
            flags = []
            if state_older:
                flags.append("older than window")
            flags.append("unverified")
            age_note = " · STATE.md %s ago, %s" % (span(timedelta(seconds=age_seconds)), ", ".join(flags))
        out.append("**Coordinator notes (%d%s)**" % (len(fyis), age_note))
        for item in fyis:
            out.append("- `[%s]` %s" % (item["id"], item["text"]))
    if not heading_found:
        out.append("")
        out.append("**Coordinator notes: not read.** STATE.md has no `## Unsent FYIs` heading.")
    return "\n".join(out) + "\n"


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


def _thread_dict(thread_id, title, created_at, updated_at, payload, workspace_root, status, env_id, *, fleet_details):
    summary = {
        "threadId": thread_id,
        "title": title or payload.get("title") or thread_id,
        "settledAt": payload.get("settledAt"),
        "updatedAt": updated_at or payload.get("updatedAt"),
    }
    if not fleet_details:
        return summary
    prs = normalize_prs(payload.get("pullRequests"))
    return {
        **summary,
        "workspaceRoot": workspace_root or "",
        "link": _thread_link(env_id, thread_id),
        "status": status or "completed",
        "pullRequests": prs,
        "openPullRequestCount": normalize_open_pr_count(prs, payload.get("openPullRequestCount")),
        "pendingBackgroundTasks": normalize_background_tasks(payload.get("pendingBackgroundTasks")),
        "blockedOnThreadWait": bool(payload.get("blockedOnThreadWait")),
        "createdAt": created_at or payload.get("createdAt"),
    }


def read_threads_db(db_path, now, cutoff=None, *, coordinator_id=None, steward_ids=frozenset(), include_open=True,
                    include_messages=True, include_parked_messages=True, include_runs=True, include_decisions=True,
                    until=None, connect=connect_ro):
    """Read leads, workflows, questions and decisions from statev2.sqlite in read-only mode.

    Closed leads and ended runs are those with cutoff <= time < until; without `until` there is no upper bound.
    `unreadable_thread_ids` lists every live thread whose data could not be decoded, for the log; they are in no other list.
    `threads_error` is one short line about them for the reader, or None.
    Only open leads and runs require project data and thread links.
    A missing table used by the requested subsets raises sqlite3.OperationalError
    even when there are no rows.
    """
    t0 = time.monotonic()
    if cutoff is None:
        cutoff = now - IDLE_FOLD
    fleet_details = include_open or include_runs
    env_id = _environment_id(db_path) if fleet_details else ""
    con = connect(db_path)
    try:
        con.execute("BEGIN")
        # Only these reads can be skipped when there are no leads or active runs.
        if include_open and include_runs:
            con.execute("SELECT 1 FROM orchestration_v2_projection_runs LIMIT 0")
        if include_messages:
            con.execute("SELECT 1 FROM orchestration_v2_projection_messages LIMIT 0")
        if include_runs:
            con.execute("SELECT 1 FROM workflow_steps LIMIT 0")

        # Match T3's active-shell expression index so SQLite can filter on
        # settledAt without decoding every thread payload on every check-in.
        settled_at = "CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.settledAt') END"
        project_join = "LEFT JOIN projection_projects p ON p.project_id = t.project_id" if fleet_details else ""
        thread_query = f"""
            SELECT t.thread_id, t.title, t.created_at, t.updated_at, t.payload_json,
                   {"p.workspace_root" if fleet_details else "NULL"} AS workspace_root
            FROM orchestration_v2_projection_threads t
            {project_join}
            WHERE t.deleted_at IS NULL AND t.archived_at IS NULL
        """
        unsettled_rows = []
        if include_open:
            unsettled_rows = con.execute(
                f"{thread_query} AND ({settled_at}) IS NULL"
            ).fetchall()

        cutoff_iso = cutoff.astimezone(timezone.utc).isoformat()
        settled_rows = con.execute(
            f"""{thread_query}
              AND julianday({settled_at}) >= julianday(?)
            ORDER BY julianday({settled_at}) DESC
            """,
            (cutoff_iso,),
        ).fetchall()

        threads = []
        closed_leads = []
        last_messages = {}
        other_threads = {}

        unreadable = set(_unreadable_thread_ids(con))

        def ingest(rows, dest, want_status):
            for tid, title, cat, uat, pj, wroot in rows:
                try:
                    payload = json.loads(pj or "")
                except ValueError:
                    unreadable.add(tid)
                    continue
                if not is_lead_thread(tid, payload, coordinator_id=coordinator_id, steward_ids=steward_ids):
                    if include_runs and want_status:
                        # A run can report to a non-lead. Keep its label without reading messages.
                        other_threads[tid] = {"title": title, "link": _thread_link(env_id, tid)}
                    continue
                status = _latest_run_status(con, tid) if want_status and include_runs else "completed"
                dest.append(_thread_dict(tid, title, cat, uat, payload, wroot, status, env_id, fleet_details=fleet_details))

        ingest(unsettled_rows, threads, True)
        ingest(settled_rows, closed_leads, False)

        # Double-filter settled leads using exact UTC datetime comparison (handles fractional seconds / offsets).
        closed_leads = [t for t in closed_leads if (dt := parse_time(t.get("settledAt"))) is not None and in_window(dt, cutoff, until)]

        active_runs = []
        changes_ended = []
        run_threads = {}
        questions = []
        decisions_ended = []

        if include_runs:
            for rid, wf, title, status, detail, result_json, started_at, ended_at in con.execute(
                """
                SELECT run_id, workflow, title, status, detail, result_json, started_at, ended_at
                FROM workflow_runs
                WHERE status IN ('running', 'waiting', 'paused') AND ended_at IS NULL
                ORDER BY started_at DESC
                """
            ).fetchall():
                active_runs.append({
                    "runId": rid, "workflow": wf, "title": title or rid, "status": status,
                    "detail": detail, "result": normalize_workflow_result(result_json),
                    "startedAt": started_at, "endedAt": ended_at,
                })
            for rid, wf, title, status, detail, result_json, started_at, ended_at in con.execute(
                """
                SELECT run_id, workflow, title, status, detail, result_json, started_at, ended_at
                FROM workflow_runs
                WHERE workflow = 'change' AND ended_at IS NOT NULL
                  AND julianday(ended_at) >= julianday(?)
                ORDER BY julianday(ended_at) DESC
                """,
                (cutoff_iso,),
            ).fetchall():
                ended_dt = parse_time(ended_at)
                if ended_dt is None or not in_window(ended_dt, cutoff, until):
                    continue
                changes_ended.append({
                    "runId": rid, "workflow": wf, "title": title or rid, "status": status,
                    "detail": detail, "result": normalize_workflow_result(result_json),
                    "startedAt": started_at, "endedAt": ended_at,
                })
            active_ids = [r["runId"] for r in active_runs]
            if active_ids:
                ph = ",".join("?" * len(active_ids))
                for rid, sres in con.execute(
                    f"SELECT run_id, result_json FROM workflow_steps WHERE run_id IN ({ph}) AND name = 'resolve-thread'",
                    active_ids,
                ).fetchall():
                    thread_id = (normalize_workflow_result(sres) or {}).get("threadId")
                    if isinstance(thread_id, str) and thread_id:
                        run_threads[rid] = thread_id

            # A run can outlive the closed-lead window. Fetch only its target's label.
            missing = set(run_threads.values()).difference(other_threads, (t["threadId"] for t in threads + closed_leads))
            if missing:
                ph = ",".join("?" * len(missing))
                for tid, title, project_id, root in con.execute(
                    f"""
                    SELECT t.thread_id, t.title, t.project_id, p.workspace_root
                    FROM orchestration_v2_projection_threads t
                    LEFT JOIN projection_projects p ON p.project_id = t.project_id
                    WHERE t.thread_id IN ({ph}) AND t.deleted_at IS NULL AND t.archived_at IS NULL
                    """,
                    tuple(missing),
                ):
                    other_threads[tid] = {"title": title, "link": _thread_link(env_id, tid),
                                          "projectId": project_id, "workspaceRoot": root or ""}

            for rid, name, wf, req_json, opened_at in con.execute(
                """
                SELECT run_id, name, workflow, request_json, opened_at
                FROM workflow_waits
                WHERE signalled_at IS NULL
                ORDER BY opened_at ASC
                """
            ).fetchall():
                try:
                    req = json.loads(req_json or "{}")
                except ValueError:
                    req = {}
                questions.append({
                    "runId": rid, "name": name, "kind": wf, "askedAt": opened_at, "request": req,
                })

        if include_decisions:
            for rid, wf, title, status, result_json, ended_at in con.execute(
                """
                SELECT run_id, workflow, title, status, result_json, ended_at
                FROM workflow_runs
                WHERE workflow = 'decision' AND ended_at IS NOT NULL
                  AND julianday(ended_at) >= julianday(?)
                ORDER BY julianday(ended_at) DESC
                """,
                (cutoff_iso,),
            ).fetchall():
                ended_dt = parse_time(ended_at)
                if ended_dt is None or not in_window(ended_dt, cutoff, until):
                    continue
                res = normalize_workflow_result(result_json) or {}
                key, outcome, choice = res.get("key"), res.get("outcome"), res.get("choice")
                decisions_ended.append({
                    "runId": rid,
                    "title": title or rid,
                    "status": status,
                    "key": key if isinstance(key, str) else "",
                    "outcome": outcome if isinstance(outcome, str) else "",
                    "choice": choice if isinstance(choice, str) else "",
                    "endedAt": ended_at,
                })

        linked_threads = set(run_threads.values())
        for thread in threads:
            tid = thread["threadId"]
            thread["parked"] = is_parked_lead(thread, now, has_active_run=tid in linked_threads)
            if include_messages and (include_parked_messages or not thread["parked"]):
                last_messages[tid] = _last_message_text(con, tid)
        if include_messages:
            for thread in closed_leads:
                tid = thread["threadId"]
                last_messages[tid] = _last_message_text(con, tid)

        unreadable_ids = sorted(unreadable)
        return {
            "threads": threads,
            "threads_error": unreadable_threads_error(unreadable_ids),
            "unreadable_thread_ids": unreadable_ids,
            "other_threads": other_threads,
            "closed_leads": closed_leads,
            "active_runs": active_runs,
            "changes_ended": changes_ended,
            "questions": questions,
            "run_threads": run_threads,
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


def read_actions(actions_path, cutoff=None, *, include_refusals=True, until=None):
    """Scan all receipts because in-window results can arrive out of order."""
    path = Path(actions_path)
    try:
        with path.open(encoding="utf-8") as lines:
            return parse_actions_lines(lines, cutoff, include_refusals=include_refusals, until=until), None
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
    """Read `## Unsent FYIs` and mtime from STATE.md strictly read-only.

    A missing file is an error. `heading_found` is False only when the file was read, is not the empty state and has no such heading.
    """
    path = Path(state_md_path)
    try:
        with path.open(encoding="utf-8") as handle:
            text = handle.read()
            # After the read, so a change made during it counts as later than the text, never as part of an older file.
            stat_res = os.fstat(handle.fileno())
    except (OSError, UnicodeDecodeError) as error:
        return {"fyis": [], "mtime": None, "error": str(error), "heading_found": True}
    return {"fyis": parse_unsent_fyis(text), "mtime": stat_res.st_mtime, "error": None,
            "heading_found": FYI_SECTION.search(text) is not None
            or [line.rstrip() for line in text.splitlines() if line.strip()] == EMPTY_STATE}

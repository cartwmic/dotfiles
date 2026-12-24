#!/usr/bin/env python3
"""quiet-bench.py: measure and prove the quiet-thread detector (`agent-check quiet` and the watchdog's collector).

    quiet-bench.py gold [--gold FILE] [--db PATH] [--agent-check BIN] [--model M]   judge every gold row with the real command; print the confusion matrix and accuracy
    quiet-bench.py replay-db THREAD --before ISO --out PATH [--db PATH]            build a scratch database of one thread as it stood at ISO, for the watchdog's proof run
    quiet-bench.py report [--thread ID]                                               the six measures, from workflows.jsonl and agent-check.jsonl

The gold file (agent_check/gold/quiet-threads.jsonl) holds ids, a hand label and a short note, never message text: `gold` reads each row's texts from the T3 database
(read-only, as of the row's message_id), so it is not `agent-check bench` compatible. Rows with held_out false (the #923 thread) are scored but left out of the held-out accuracy:
the question wording was tuned on them. A row whose thread got no verdict (a failed or stopped batch) counts as `no-verdict`, so errors lower the number and are not hidden.
Nothing here prints or logs message text. The T3 database is only ever opened read-only (`mode=ro`).

Logs it reads: ${XDG_STATE_HOME:-~/.local/state}/agent-ops/workflows.jsonl and agent-check.jsonl (WORKFLOWS_LOG and AGENT_CHECK_LOG move them).
Log it writes: one JSON line per invocation to ${XDG_STATE_HOME:-~/.local/state}/agent-ops/quiet-bench.jsonl (QUIET_BENCH_LOG moves it): utc, cmd, outcome (ok, failed, error or usage),
exit, duration_ms and the command's counts. An unwritable log never changes the result.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
GOLD_DEFAULT = os.path.join(HERE, "..", "dot_local/share/agent-harness/agent_check/gold/quiet-threads.jsonl")
VERDICTS = ("done", "waiting", "handoff", "unclear")
BATCH = 20
MESSAGES_READ = 50
FIRST_STEP_MIN = 60
REPLAY_AGE_MIN = 65
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9:_.-]+$")
ISO_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")
REAL_MESSAGE = ("streaming = 0 AND json_type(payload_json,'$.notification') IS NULL AND json_type(payload_json,'$.delegatedCompletion') IS NULL AND json_type(payload_json,'$.idleCompaction') IS NULL "
                "AND COALESCE(json_extract(payload_json,'$.text'),'') <> ''")
TABLES = ("orchestration_v2_projection_threads", "orchestration_v2_projection_runs", "orchestration_v2_projection_messages", "orchestration_v2_projection_runtime_requests",
          "orchestration_v2_projection_subagents", "orchestration_v2_projection_provider_threads", "orchestration_v2_projection_turn_items", "scheduled_tasks")
LOG_EXTRA = {}


def state_dir():
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "agent-ops")


def bench_log():
    return os.environ.get("QUIET_BENCH_LOG") or os.path.join(state_dir(), "quiet-bench.jsonl")


def append_bench_log(cmd, outcome, code, started, reason=None):
    """One JSON line per invocation. Never fatal, and never holds message text."""
    row = {"utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "cmd": cmd, "outcome": outcome, "exit": code,
           "duration_ms": int((time.time() - started) * 1000), **LOG_EXTRA}
    if reason:
        row["reason"] = reason[:300]
    try:
        os.makedirs(os.path.dirname(bench_log()), exist_ok=True)
        with open(bench_log(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


def read_jsonl(path):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


def default_db():
    return os.environ.get("T3_DB") or os.path.expanduser("~/.t3/userdata/statev2.sqlite")


def open_ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def author(role, created_by):
    if role == "assistant":
        return "agent"
    if role == "user":
        return {"agent": "other-agent", "user": "owner"}.get(created_by or "", "unknown")
    return "unknown"


def messages_as_of(con, thread_id, message_id):
    """The thread's newest real messages at or before `message_id` (up to MESSAGES_READ, newest first), however far back it is. The ids are bound parameters, never part of the SQL text. None when the message is not one of the thread's real messages."""
    if not THREAD_ID_RE.match(thread_id):
        return None
    anchor = con.execute(f"SELECT created_at FROM orchestration_v2_projection_messages WHERE thread_id = ? AND message_id = ? AND {REAL_MESSAGE}", (thread_id, message_id)).fetchone()
    if not anchor:
        return None
    rows = con.execute(f"SELECT rowid, message_id, role, json_extract(payload_json,'$.createdBy') FROM orchestration_v2_projection_messages WHERE thread_id = ? AND {REAL_MESSAGE} "
                       "AND (created_at < ? OR (created_at = ? AND message_id <= ?)) ORDER BY created_at DESC, message_id DESC LIMIT ?",
                       (thread_id, anchor[0], anchor[0], message_id, MESSAGES_READ)).fetchall()
    return rows or None


def text_of(con, rowid):
    r = con.execute("SELECT json_extract(payload_json,'$.text') FROM orchestration_v2_projection_messages WHERE rowid = ?", (int(rowid),)).fetchone()
    return (r[0] if r else "") or ""


def thread_payload(con, row):
    msgs = messages_as_of(con, row["thread_id"], row["message_id"])
    if not msgs:
        return None
    agent = next((m for m in msgs if m[2] == "assistant"), None)
    inbound = next((m for m in msgs if m[2] == "user"), None)
    facts = row.get("facts") or {}
    return {
        "threadId": row["thread_id"], "messageId": row["message_id"], "step": int(facts.get("step", FIRST_STEP_MIN)), "title": row.get("title", ""), "seat": facts.get("seat", ""),
        "quietMinutes": int(facts.get("quietMinutes", FIRST_STEP_MIN)), "lastRun": facts.get("lastRun", "completed"),
        "openPrs": [{"repo": p["repo"], "number": int(p["number"]), "watched": bool(p.get("watched", False))} for p in facts.get("openPrs", [])],
        "pendingAsk": bool(facts.get("pendingAsk", False)), "scheduledTask": bool(facts.get("scheduledTask", False)),
        "lastMessageFrom": author(msgs[0][2], msgs[0][3]), "agentText": text_of(con, agent[0]) if agent else "",
        "inboundFrom": author("user", inbound[3]) if inbound else "none", "inboundText": text_of(con, inbound[0]) if inbound else "",
    }


def quiet_command(args):
    cmd = [args.agent_check, "quiet"]
    if args.model:
        cmd.extend(["--model", args.model])
    return cmd


def cmd_gold(args):
    path = args.gold
    rows = read_jsonl(path)
    if not rows:
        print(f"quiet-bench: no gold rows in {path}", file=sys.stderr)
        return 2, "failed"
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()[:12]
    con = open_ro(args.db)
    got = {}
    batches = 0
    payloads = []
    try:
        for r in rows:
            p = thread_payload(con, r)
            if p is not None:
                payloads.append((r, p))
    finally:
        con.close()
    cmd = quiet_command(args)
    for i in range(0, len(payloads), BATCH):
        chunk = payloads[i:i + BATCH]
        batches += 1
        try:
            out = subprocess.run(cmd, input=json.dumps({"threads": [p for _, p in chunk]}), capture_output=True, text=True, timeout=600)
            if out.returncode == 0:
                for v in json.loads(out.stdout).get("verdicts", []):
                    got[(v["threadId"], v["messageId"])] = v["verdict"]
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    matrix = {t: {g: 0 for g in VERDICTS + ("no-verdict",)} for t in VERDICTS}
    for r in rows:
        matrix[r["verdict"]][got.get((r["thread_id"], r["message_id"]), "no-verdict")] += 1

    def accuracy(subset):
        ok = sum(1 for r in subset if got.get((r["thread_id"], r["message_id"])) == r["verdict"])
        return ok, len(subset)

    held = [r for r in rows if r.get("held_out")]
    ok, n = accuracy(held)
    print(f"gold file {os.path.basename(path)} sha256:{digest}: {len(rows)} rows ({len(held)} held out), {batches} batches")
    print("expected \\ judged  " + "  ".join(f"{g:>10}" for g in VERDICTS + ("no-verdict",)))
    for t in VERDICTS:
        print(f"{t:>17}  " + "  ".join(f"{matrix[t][g]:>10}" for g in VERDICTS + ("no-verdict",)))
    for v in VERDICTS:
        tp = matrix[v][v]
        judged_v = sum(matrix[t][v] for t in VERDICTS)
        expected_v = sum(matrix[v].values())
        print(f"{v:>9}: precision {tp}/{judged_v} recall {tp}/{expected_v}")
    print(f"held-out accuracy: {ok}/{n}" + (f" = {ok / n:.1%}" if n else ""))
    LOG_EXTRA.update({"rows": len(rows), "unreadable": len(rows) - len(payloads), "held_out": n, "correct": ok, "batches": batches, "no_verdict": sum(m["no-verdict"] for m in matrix.values()), "gold_sha": digest})
    return 0, "ok"


# ---- replay-db ----

def shift_iso(text, delta):
    def one(m):
        t = parse_utc(m.group(0)) + delta
        return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
    return ISO_RE.sub(one, text)


def unsafe_out(out, db):
    """Why --out may not be written, or None. The script removes an existing --out before it builds the scratch database, and --db defaults to the live T3 database,
    so --out is never the --db file (same path or same file), and an existing --out is only replaced when it sits under the temp dir (where scratch files live)."""
    if os.path.realpath(out) == os.path.realpath(db):
        return "--out is the --db file; refusing to replace the source database"
    if os.path.exists(out):
        if os.path.exists(db) and os.path.samefile(out, db):
            return "--out is the same file as --db; refusing to replace the source database"
        tmp = os.path.realpath(tempfile.gettempdir())
        if os.path.commonpath([tmp, os.path.realpath(out)]) != tmp:
            return "--out exists outside the temp dir; refusing to delete a file this script did not make"
    return None


def cmd_replay_db(args):
    if not THREAD_ID_RE.match(args.thread):
        print("quiet-bench: the thread id has characters a thread id never has", file=sys.stderr)
        return 2, "usage"
    cutoff = args.before
    refusal = unsafe_out(args.out, args.db)
    if refusal:
        print(f"quiet-bench: {refusal}", file=sys.stderr)
        return 2, "usage"
    src = open_ro(args.db)
    if os.path.exists(args.out):
        os.remove(args.out)
    dst = sqlite3.connect(args.out)
    try:
        return replay_into(args, src, dst, cutoff)
    finally:
        src.close()
        dst.close()


def is_real_message(r):
    """The collector's clock: not streaming, not a notification, a delegated completion or T3's note about an idle chat, and with text."""
    if r.get("streaming"):
        return False
    try:
        p = json.loads(r.get("payload_json") or "{}")
    except ValueError:
        return False
    return bool(p.get("text")) and p.get("notification") is None and p.get("delegatedCompletion") is None and p.get("idleCompaction") is None


def replay_into(args, src, dst, cutoff):
    copied = {}
    for table in TABLES:
        ddl = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if not ddl:
            continue
        dst.execute(ddl[0])
        cols = [c[1] for c in src.execute(f"PRAGMA table_info({table})")]
        rows = [dict(zip(cols, r)) for r in src.execute(f"SELECT * FROM {table} WHERE thread_id = ?", (args.thread,))]
        keep = []
        for r in rows:
            if table.endswith("_messages") and (r.get("created_at") or "") > cutoff:
                continue
            if table.endswith("_runs"):
                if (r.get("requested_at") or r.get("created_at") or "") > cutoff:
                    continue
                if (r.get("completed_at") or "") > cutoff:  # still open at the cut-off
                    r["completed_at"], r["status"] = None, "running"
            if table.endswith("_threads"):
                if (r.get("updated_at") or "") > cutoff:
                    r["updated_at"] = cutoff
                for col in ("archived_at", "deleted_at"):
                    if (r.get(col) or "") > cutoff:
                        r[col] = None
                p = json.loads(r["payload_json"])
                for key in ("settledAt", "pinnedAt", "snoozedUntil"):
                    if isinstance(p.get(key), str) and p[key] > cutoff:
                        p[key] = None
                if isinstance(p.get("pullRequests"), list):
                    p["pullRequests"] = [pr for pr in p["pullRequests"] if (pr.get("linkedAt") or "") <= cutoff]  # a PR linked after the cut-off was not there yet
                for pr in p.get("pullRequests") or []:
                    snap = pr.get("snapshot")
                    if isinstance(snap, dict):
                        merged, closed = snap.get("mergedAt"), snap.get("closedAt")
                        if (merged is None or merged > cutoff) and (closed is None or closed > cutoff):
                            snap["state"] = "open"
                            snap.pop("mergedAt", None)
                            snap.pop("closedAt", None)
                r["payload_json"] = json.dumps(p)
            keep.append(r)
        copied[table] = keep
    real = [r for r in copied.get("orchestration_v2_projection_messages", []) if r["role"] in ("assistant", "user") and is_real_message(r)]
    if not real:
        print("quiet-bench: the thread has no message at or before the cut-off", file=sys.stderr)
        return 2, "failed"
    last = max((r["created_at"] for r in real), key=parse_utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    last_t = parse_utc(last)
    delta = (now - datetime.timedelta(minutes=REPLAY_AGE_MIN)) - last_t
    for table, keep in copied.items():
        for r in keep:
            vals = [shift_iso(v, delta) if isinstance(v, str) and ISO_RE.search(v) else v for v in r.values()]
            dst.execute(f"INSERT INTO {table} ({','.join(r)}) VALUES ({','.join('?' * len(r))})", vals)
    dst.commit()
    LOG_EXTRA.update({"tables": len(copied), "rows": sum(len(v) for v in copied.values())})
    print(f"scratch database {args.out}: {LOG_EXTRA['rows']} rows in {LOG_EXTRA['tables']} tables; the last message is about {REPLAY_AGE_MIN} minutes old")
    return 0, "ok"


# ---- report ----

def parse_utc(text):
    """An ISO UTC time with any number of fraction digits (T3 writes 3 to 7), or None when it is not one."""
    try:
        m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z?$", text)
        if not m:
            return None
        frac = (m.group(2) or "0")[:6].ljust(6, "0")
        return datetime.datetime.strptime(f"{m.group(1)}.{frac}", "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=datetime.timezone.utc)
    except (ValueError, TypeError):
        return None


def cmd_report(args):
    wf = read_jsonl(os.environ.get("WORKFLOWS_LOG") or os.path.join(state_dir(), "workflows.jsonl"))
    ac = read_jsonl(os.environ.get("AGENT_CHECK_LOG") or os.path.join(state_dir(), "agent-check.jsonl"))
    scans = [r for r in wf if r.get("action") == "watchdog-scan" and "quietThreads" in r]
    quiet = [r for r in wf if r.get("action") == "watchdog-quiet"]
    judged = [t for r in quiet if r.get("outcome") == "judged" for t in r.get("threads", []) if "verdict" in t]
    verdicts = {v: sum(1 for t in judged if t["verdict"] == v) for v in VERDICTS}
    left = [r for r in quiet if r.get("outcome") == "left"]
    notices = sum(1 for r in quiet if r.get("outcome") == "judged" and r.get("notice") == "sent")
    false_n = sum(1 for r in left if r.get("reason") in ("settled", "archived"))
    useful = sum(1 for r in left if r.get("reason") == "new-message")
    # first-step handoffs: the earliest handoff for each (thread, message); answered = a `left` row for the same thread and message, reason new-message, within the hour after it
    firsts = {}
    for r in quiet:
        if r.get("outcome") != "judged":
            continue
        for t in r.get("threads", []):
            if t.get("verdict") == "handoff":
                k = (t.get("threadId"), t.get("msgId"))
                at = parse_utc(r.get("utc"))
                if k not in firsts or (at is not None and (firsts[k] is None or at < firsts[k])):
                    firsts[k] = at
    early = 0
    for (tid, mid), at in firsts.items():
        for r in left:
            lt = parse_utc(r.get("utc"))
            if r.get("threadId") == tid and r.get("msgId") == mid and r.get("reason") == "new-message" and at is not None and lt is not None and at <= lt <= at + datetime.timedelta(hours=1):
                early += 1
                break
    first = list(firsts)
    qrows = [r for r in ac if r.get("action") == "quiet"]
    errors = [r for r in qrows if r.get("outcome") == "error"]
    per_thread = {}
    for r in errors:
        per_thread[r.get("session")] = per_thread.get(r.get("session"), 0) + 1
    cost = sum(float(r.get("cost_usd") or 0) for r in qrows)
    over_judge = sum(1 for r in scans if int(r.get("quietToJudge") or 0) > 0)
    print(f"1 ticks with the quiet fields: {len(scans)}; with something new to judge: {over_judge}")
    print(f"2 verdicts: {verdicts}; notices sent: {notices}")
    print(f"3 left rows: {len(left)}; useful (new-message): {useful}; false (settled or archived with no new message): {false_n}")
    print(f"5 first-step handoffs: {len(first)}; of them answered by a new message within the hour: {early}")
    print(f"6 judge calls: {len(qrows)}; errors: {len(errors)}; cost ${cost:.5f}; worst thread error rows: {max(per_thread.values(), default=0)}")
    if args.thread:
        seen = [r for r in quiet if any(t.get('threadId') == args.thread for t in r.get('threads', [])) or r.get('threadId') == args.thread]
        print(f"4 thread {args.thread}: {len(seen)} watchdog-quiet rows" + ("" if seen else " (none: it was never selected, so the collector is the thing to fix)"))
    LOG_EXTRA.update({"ticks": len(scans), "judged": len(judged), "notices": notices, "left": len(left), "false_notices": false_n, "calls": len(qrows), "errors": len(errors), "cost_usd": round(cost, 6)})
    return 0, "ok"


def build_parser():
    p = argparse.ArgumentParser(prog="quiet-bench.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gold")
    g.add_argument("--gold", default=GOLD_DEFAULT)
    g.add_argument("--db", default=default_db())
    g.add_argument("--agent-check", default=os.environ.get("AGENT_CHECK_BIN") or os.path.expanduser("~/.local/bin/agent-check"))
    g.add_argument("--model", default=None)
    r = sub.add_parser("replay-db")
    r.add_argument("thread")
    r.add_argument("--before", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--db", default=default_db())
    rp = sub.add_parser("report")
    rp.add_argument("--thread")
    return p


def main(argv=None):
    started = time.time()
    LOG_EXTRA.clear()  # a second in-process call must not carry the first call's counts
    cmd = (argv if argv is not None else sys.argv[1:])[:1]
    cmd = cmd[0] if cmd else ""
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if code != 0:
            append_bench_log(cmd or "none", "usage", code, started)
        return code
    try:
        code, outcome = {"gold": cmd_gold, "replay-db": cmd_replay_db, "report": cmd_report}[args.cmd](args)
    except Exception as exc:  # a runtime fault is a row too
        print(f"quiet-bench: {type(exc).__name__}", file=sys.stderr)
        append_bench_log(args.cmd, "error", 1, started, type(exc).__name__)
        return 1
    append_bench_log(args.cmd, outcome, code, started)
    return code


if __name__ == "__main__":
    sys.exit(main())

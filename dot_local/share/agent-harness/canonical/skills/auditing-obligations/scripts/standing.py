#!/usr/bin/env python3
"""The mechanical half of a daily dropped-asks audit: the window, the ledger of open findings, what is new, closing a finding. No judgment.

Usage: standing.py inputs [--now ISO] [--run-id ID] [--t3-home DIR]
       standing.py carry --out OUT
       standing.py settle --out OUT [--register F] [--verdicts F] [--empty] [--now ISO]
       standing.py ack --run-id ID
       standing.py close ID --why TEXT [--false] [--miss]
inputs  gives the window [start, end) (end is 24 hours before now, start is the last settled end), the T3 threads (Main, the Coordinator, every lead: thread_seats.py) with a real
        message in it, and their records, cut into OUT. The last line it prints is JSON: {"wake": bool, "text": str, ...}. It is the steward's model-free check: "wake": false
        (and nothing written) when there is no new message, no finding due for a re-send and nothing sent but not acknowledged.
carry   writes OUT/carry.tsv: the open and tracked findings as register rows, to be merged with the extract output by merge_obligations.py.
settle  reads OUT/OBLIGATIONS.tsv and OUT/VERDICTS.tsv, writes OUT/NEW.tsv (what to send), rewrites the ledger and moves the window end, all or nothing. Twice is the same as once.
ack     the message was delivered: clears the `pending` mark of that run.
close   the Coordinator declines a finding (`declined`), or says it was never real (`--false`); `--miss` also logs a dropped ask found by hand.
Times are `YYYY-MM-DDTHH:MM:SS.000Z`, always: T3 stores milliseconds, so text order is time order. A message is in a window when start <= created_at < end.
The ledger is `<state>/auditing-obligations/standing/open.tsv`; a state is one of new (only in NEW.tsv), open, tracked, done (dropped at settle), declined, false.
Exit codes: 0 done; 1 refused or could not read (a ledger, window or register that would be damaged is left as it was); 2 bad usage or an unknown id.
"""
import argparse
import contextlib
import datetime
import fcntl
import glob
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import authors  # noqa: E402
import obligations  # noqa: E402
import runlog  # noqa: E402
import thread_seats  # noqa: E402
from logged import logged  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
COMMANDS = ["inputs", "carry", "settle", "ack", "close"]
LEDGER_COLUMNS = ["id", "state", "first_seen", "last_sent", "resends", "pending", "noticed", "thread", "source", "ref", "time", "type", "kind", "words", "target", "check", "verdict", "evidence", "why"]
NEW_COLUMNS = ["id", "reason", "thread", "target", "words", "verdict", "evidence"]
THREAD_COLUMNS = ["thread_id", "title", "seat", "messages", "driver", "native_id", "record", "adapted", "via", "status"]
MILLIS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.000Z$")
HEADER = re.compile(r"^# window_end=(\S*) run_id=(\S*) settled_at=(\S*)$")
NO_TIME = {"no time", "see headings"}
REAL = "{a}.streaming = 0 AND json_type({a}.payload_json,'$.notification') IS NULL AND json_type({a}.payload_json,'$.delegatedCompletion') IS NULL AND COALESCE(json_extract({a}.payload_json,'$.text'),'') <> ''"
CANDIDATES_SQL = """SELECT thread_id, title, seat, n FROM (
  SELECT t.thread_id AS thread_id, substr(t.title,1,80) AS title, COALESCE(t.provider_instance_id,'') AS seat,
    (SELECT count(*) FROM orchestration_v2_projection_messages m WHERE m.thread_id = t.thread_id AND %s AND m.created_at >= ? AND m.created_at < ?) AS n
  FROM orchestration_v2_projection_threads t
  WHERE t.archived_at IS NULL AND t.deleted_at IS NULL AND t.thread_id NOT LIKE 'workflow:%%'
    AND json_extract(t.payload_json,'$.lineage.relationshipToParent') IS NULL
    AND json_type(t.payload_json,'$.delegatedFrom') IS NULL
    AND t.title NOT LIKE 'steward-%%'
) WHERE n > 0 ORDER BY thread_id""" % REAL.format(a="m")
EXPORT_SQL = ("SELECT m.created_at, COALESCE(json_extract(m.payload_json,'$.createdBy'),''), json_extract(m.payload_json,'$.text') FROM orchestration_v2_projection_messages m "
              "WHERE m.thread_id = ? AND %s AND m.created_at >= ? AND m.created_at < ? ORDER BY m.created_at, m.message_id" % REAL.format(a="m"))
PROVIDER_SQL = "SELECT driver, json_extract(payload_json,'$.nativeThreadRef.nativeId') FROM orchestration_v2_projection_provider_threads WHERE thread_id = ? ORDER BY provider_thread_id"


class Refused(Exception):
    pass


# ---- times ----

def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def fmt(dt):
    """The one spelling of a window time. Whole seconds and `.000Z`: T3's own `...:52.191Z` then orders correctly as text."""
    s = dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + ".000Z"
    return check_fmt(s)


def check_fmt(s):
    if not MILLIS.match(s or ""):
        raise Refused(f"a window time must read YYYY-MM-DDTHH:MM:SS.000Z, got {s!r}")
    return s


def parse(s):
    return authors.parse(s)


# ---- the ledger ----

def state_dir():
    return os.path.join(os.path.dirname(runlog.log_path()), "standing")


def ledger_path():
    return os.path.join(state_dir(), "open.tsv")


@contextlib.contextmanager
def locked():
    """One lock for settle, close and ack: neither rewrites the ledger over the other."""
    os.makedirs(state_dir(), exist_ok=True)
    with open(ledger_path() + ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def read_ledger():
    """(header dict, rows). No ledger is an empty one. A damaged one is refused: it is never guessed at."""
    path = ledger_path()
    if not os.path.exists(path):
        return {}, []
    with open(path, encoding="utf-8") as f:
        lines = [l.rstrip("\n") for l in f if l.strip()]
    m = HEADER.match(lines[0]) if lines else None
    if not m or len(lines) < 2 or lines[1].split("\t") != LEDGER_COLUMNS:
        raise Refused(f"{path} is not a ledger this script wrote (header lines); it is left as it is")
    header = {"window_end": m.group(1), "run_id": m.group(2), "settled_at": m.group(3)}
    if header["window_end"]:
        check_fmt(header["window_end"])
    rows = []
    for n, line in enumerate(lines[2:], 3):
        cells = line.split("\t")
        if len(cells) != len(LEDGER_COLUMNS):
            raise Refused(f"{path} line {n}: {len(cells)} columns, want {len(LEDGER_COLUMNS)}")
        rows.append(dict(zip(LEDGER_COLUMNS, cells)))
    return header, rows


def clean(v):
    return re.sub(r"[\t\r\n]+", " ", str(v))


def write_ledger(header, rows):
    path = ledger_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(f"# window_end={header['window_end']} run_id={header['run_id']} settled_at={header['settled_at']}\n")
        f.write("\t".join(LEDGER_COLUMNS) + "\n")
        for r in rows:
            f.write("\t".join(clean(r.get(c, "")) for c in LEDGER_COLUMNS) + "\n")
    os.replace(tmp, path)


def write_table(path, columns, rows):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(columns) + "\n" + "".join("\t".join(clean(r.get(c, "")) for c in columns) + "\n" for r in rows))


def read_tsv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = [l.rstrip("\n") for l in f if l.strip()]
    if not lines:
        return []
    cols = lines[0].split("\t")
    return [dict(zip(cols, l.split("\t"))) for l in lines[1:]]


def log_rows():
    path = runlog.log_path()
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


# ---- the T3 store ----

def open_store(t3_home):
    path = os.path.join(authors.t3_home(t3_home), *authors.STORE)
    if not os.path.isfile(path):
        raise Refused(f"no T3 store at {path}")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    deadline = time.monotonic() + float(os.environ.get("STANDING_SQL_SECONDS", "240"))
    db.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
    return db


def is_read(title, thread):
    """Whether the daily check reads a thread: Main, the Coordinator and every lead."""
    return title == "Main" or thread_seats.is_lead(thread) or thread_seats.seat_of(thread) == "coordinator"


def threads_in(db, start, end):
    """(thread_id, title, instance, messages) of Main, the Coordinator and every lead with a real message in [start, end)."""
    seats = thread_seats.Seats(db)
    return [row for row in db.execute(CANDIDATES_SQL, (start, end)).fetchall() if is_read(row[1], seats.thread(row[0]))]


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:80] or "thread"


def records_of(db, thread_id, t3_home):
    """Every record of the thread, one row per resolved path: (driver, native_id, path)."""
    home = os.path.expanduser("~")
    seen, out = set(), []
    for driver, native in db.execute(PROVIDER_SQL, (thread_id,)).fetchall():
        if not isinstance(native, str) or not re.match(r"^[A-Za-z0-9._-]+$", native):
            continue
        if driver == "claudeAgent":
            pattern = os.path.join(home, ".claude*", "projects", "*", native + ".jsonl")
        elif driver == "antigravity":
            pattern = os.path.join(authors.t3_home(t3_home), "userdata", "providers", "antigravity", "*", "antigravity-acp", "brain", native, ".system_generated", "logs", "transcript.jsonl")
        else:
            continue
        for p in sorted(glob.glob(pattern)):
            rp = os.path.realpath(p)
            if rp not in seen:
                seen.add(rp)
                out.append((driver, native, rp))
    return out


# ---- inputs ----

def due_step(row, today):
    """The re-send reason a row is due, or ''. One clock (first_seen), threshold logic, open rows only."""
    if row["state"] != "open":
        return ""
    age = (datetime.date.fromisoformat(today) - datetime.date.fromisoformat(row["first_seen"])).days
    resends = int(row["resends"] or 0)
    if resends == 0 and age >= 7:
        return "resend-7"
    if resends == 0 and age >= 3:
        return "resend-3"
    if resends == 1 and age >= 7:
        return "resend-7"
    return ""


def cost_of(header):
    """The previous run's list cost, from a `standing-cost` row, written once. None when unavailable."""
    prev = header.get("run_id")
    if not prev:
        return None
    for row in log_rows():
        if row.get("action") == "standing-cost" and str(row.get("prev_run_id")) == prev:
            return row.get("list_usd")
    try:
        since = fmt(datetime.datetime.fromtimestamp(int(prev) / 1000, datetime.timezone.utc))
        until = check_fmt(header["settled_at"]) if header.get("settled_at") else fmt(utcnow())
    except (ValueError, Refused):
        return None
    cmd = [os.environ.get("STANDING_SESSION_COST_BIN") or "session-cost", "--since", since, "--until", until]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        m = re.search(r"window:.*? list \$([0-9][0-9,]*(?:\.\d+)?)", r.stdout)
        if r.returncode != 0 or not m:
            raise ValueError(f"session-cost exited {r.returncode} with no window line")
        usd = float(m.group(1).replace(",", ""))
        runlog.log_run("standing.py", "standing-cost", "ok", prev_run_id=prev, since=since, until=until, list_usd=usd, scope="host-wide upper bound")
        return usd
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        runlog.log_run("standing.py", "standing-cost", "failed", prev_run_id=prev, since=since, until=until, unavailable=type(e).__name__ + ": " + str(e)[:120])
        return None


def run_cut(record, folder, start, end, thread_id, t3_home):
    """0 a cut, 1 nothing in the window on this record, 2 the reader refused, 124 timeout."""
    binary = os.environ.get("STANDING_CUT_BIN")
    cmd = [binary] if binary else [sys.executable, "-I", os.path.join(HERE, "cut_window.py")]
    cmd += [record, folder, "--from", start, "--to", end, "--t3-thread", thread_id, "--t3-home", authors.t3_home(t3_home)]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=float(os.environ.get("STANDING_CUT_SECONDS", "120")), stdin=subprocess.DEVNULL).returncode
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 2


def cmd_inputs(a, stats):
    now = parse(a.now) if a.now else utcnow()
    run_id = a.run_id or str(int(now.timestamp() * 1000))
    today = now.astimezone(datetime.timezone.utc).date().isoformat()
    end_dt = (now - datetime.timedelta(hours=24)).replace(microsecond=0)
    end = fmt(end_dt)
    header, rows = read_ledger()
    start = header.get("window_end") or fmt(end_dt - datetime.timedelta(hours=24))
    prev_cost = cost_of(header)
    db = open_store(a.t3_home)
    try:
        threads = threads_in(db, start, end) if start < end else []
        due = [r["id"] for r in rows if due_step(r, today)]
        unacked = [r["id"] for r in rows if r["state"] in ("open", "tracked") and r["pending"] and r["pending"] != run_id]
        stats.update(threads=len(threads), due=len(due), unacked=len(unacked), run_id=run_id)
        cost_line = f"previous run cost: ${prev_cost:.2f} list (host-wide)" if prev_cost is not None else "previous run cost: unavailable"
        if not (threads or due or unacked):
            print(json.dumps({"wake": False, "text": f"nothing new in [{start}, {end}), nothing due, nothing unacked", "prev_cost_usd": prev_cost}))
            return 0
        out = os.path.join(state_dir(), "runs", run_id)
        os.makedirs(os.path.join(out, "threads"), exist_ok=True)
        with open(os.path.join(out, "standing-window.json"), "w", encoding="utf-8") as f:
            json.dump({"start": start, "end": end, "run_id": run_id, "now": fmt(now.replace(microsecond=0))}, f)
        write_table(os.path.join(out, "OPEN-TARGETS.tsv"), ["id", "target"], rows)
        tsv, adapt, notread, n_cut = [], [], [], 0
        for thread_id, title, seat, n in threads:
            export = os.path.realpath(os.path.join(out, "threads", safe(thread_id) + ".md"))
            with open(export, "w", encoding="utf-8") as f:
                f.write(f"# T3 thread {thread_id}: {title}\n\nMessages in [{start}, {end}).\n\n")
                for at, by, text in db.execute(EXPORT_SQL, (thread_id, start, end)):
                    who = {"user": "owner", "agent": "agent"}.get(by, "cannot tell")
                    f.write(f"## message at {at} [written by: {who}]\n\n{str(text).strip()}\n\n")
            recs, cuts, codes = records_of(db, thread_id, a.t3_home), [], []
            for driver, native, rec in recs:
                n_cut += 1
                folder = os.path.realpath(os.path.join(out, f"cut-{n_cut}"))
                code = run_cut(rec, folder, start, end, thread_id, a.t3_home)
                codes.append(code)
                if code == 0:
                    cuts.append((driver, native, rec, folder))
            base = {"thread_id": thread_id, "title": title, "seat": seat, "messages": n}
            if cuts:
                for driver, native, rec, folder in cuts:
                    tsv.append({**base, "driver": driver, "native_id": native, "record": rec, "adapted": folder, "via": "cut", "status": "ok"})
                    adapt.append(("--transcript", folder))
            else:
                why = "no record" if not recs else "reader refused rc 2" if 2 in codes else "timeout" if 124 in codes else "all records empty"
                first = recs[0] if recs else ("", "", "")
                tsv.append({**base, "driver": first[0], "native_id": first[1], "record": first[2], "adapted": export, "via": "export", "status": why})
                adapt.append(("--intent", export))
                notread.append(f"{thread_id} {title}: read from T3 export, not the record ({why})")
        write_table(os.path.join(out, "THREADS.tsv"), THREAD_COLUMNS, tsv)
        with open(os.path.join(out, "ADAPT-ARGS.txt"), "w", encoding="utf-8") as f:
            f.write(" ".join(f"{flag} {shlex.quote(p)}" for flag, p in adapt) + "\n")
        with open(os.path.join(out, "NOT-READ.txt"), "w", encoding="utf-8") as f:
            f.write("".join(l + "\n" for l in notread))
        text = "\n".join([f"OUT: {out}", f"window: [{start}, {end})", f"threads with messages: {len(threads)}; findings due for a re-send: {len(due)}; sent but not acknowledged: {len(unacked)}",
                          f"prev_cost_usd: {prev_cost}", cost_line, f"read from the T3 export, not the record: {len(notread)}" + "".join("\n- " + l for l in notread[:30])])
        print(json.dumps({"wake": True, "out": out, "text": text, "counts": {"threads": len(threads), "due": len(due), "unacked": len(unacked), "not_read": len(notread)}, "prev_cost_usd": prev_cost}))
        return 0
    finally:
        db.close()


# ---- carry ----

def register_row(r):
    return {c: r[c] for c in obligations.COLUMNS}


def cmd_carry(a, stats):
    _, rows = read_ledger()
    kept = [register_row(r) for r in rows if r["state"] in ("open", "tracked")]
    os.makedirs(a.out, exist_ok=True)
    write_table(os.path.join(a.out, "carry.tsv"), obligations.COLUMNS, kept)
    stats.update(carried=len(kept))
    print(f"carried {len(kept)} findings into {os.path.join(a.out, 'carry.tsv')}")
    return 0


# ---- settle ----

def make_resolver(out):
    """source (a SOURCES.tsv `file` in one of three spellings, or an `origin`) -> T3 thread id, or `-`. Exact matches only; nothing is guessed."""
    threads = read_tsv(os.path.join(out, "THREADS.tsv"))
    sources = read_tsv(os.path.join(out, "SOURCES.tsv"))
    adapted = {}
    for t in threads:
        adapted.setdefault(os.path.realpath(t["adapted"]), set()).add(t["thread_id"])

    def real(p):
        if os.path.isabs(p):
            return [os.path.realpath(p)]
        return [os.path.realpath(os.path.join(out, p)), os.path.realpath(p)]

    def resolve(source):
        s = source.strip()
        cand, hits = s, []
        if s:
            for r in sources:
                f = r["file"]
                if s == f or os.path.realpath(os.path.join(out, f)) in [os.path.realpath(x) for x in real(s)] or ("/" not in s and s == os.path.basename(f)):
                    hits.append(r)
        if len(hits) > 1:
            return "-"
        if hits:
            cand = hits[0]["origin"]
        found = set()
        for rp in real(cand):
            for path, ids in adapted.items():
                if rp == path or rp.startswith(path + os.sep):
                    found |= ids
            if found:
                break
        return next(iter(found)) if len(found) == 1 else "-"
    return resolve


def watchdog_handoffs():
    """The `watchdog-quiet` judged rows that sent a notice, as (utc datetime, set of threads called `handoff`). Read once per settle."""
    path = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "agent-ops", "workflows.jsonl")
    found = []
    if not os.path.exists(path):
        return found
    with open(path, encoding="utf-8") as f:
        for line in f:
            if "watchdog-quiet" not in line:
                continue
            try:
                row = json.loads(line)
                if row.get("action") != "watchdog-quiet" or row.get("outcome") != "judged" or row.get("notice") != "sent":
                    continue
                threads = {t.get("threadId") for t in row.get("threads") or [] if t.get("verdict") == "handoff"}
                if threads:
                    found.append((parse(row["utc"]), threads))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return found


def noticed_since(handoffs, thread, since):
    """Did a `watchdog-quiet` notice, at or after `since` (a datetime), call this thread `handoff`?"""
    return any(utc >= since and thread in threads for utc, threads in handoffs)


def obligation_time(value, fallback):
    if value in NO_TIME or not obligations.ISO.match(value.strip()):
        return fallback
    try:
        return parse(value.strip())
    except ValueError:
        return fallback


def peek_repeat(argv):
    """Read-only: is this `settle` the second call of a run that already settled? Chooses the log action before the run is logged."""
    try:
        out = argv[argv.index("--out") + 1]
        win = json.load(open(os.path.join(out, "standing-window.json"), encoding="utf-8"))
        header, _ = read_ledger()
        return bool(header.get("window_end")) and header["window_end"] >= win["end"] and header["run_id"] == str(win["run_id"])
    except (ValueError, IndexError, OSError, KeyError, Refused):
        return False


def refuse(stats, why):
    stats["reason"] = why[:200]
    print(f"standing.py: refused: {why}", file=sys.stderr)
    return 1


def cmd_settle(a, stats):
    try:
        with open(os.path.join(a.out, "standing-window.json"), encoding="utf-8") as f:
            win = json.load(f)
        start, end, run_id = check_fmt(win["start"]), check_fmt(win["end"]), str(win["run_id"])
        stats["run_id"] = run_id
    except (OSError, ValueError, KeyError, Refused) as e:
        return refuse(stats, f"{a.out}/standing-window.json is missing or damaged ({type(e).__name__}); run `inputs` first")
    register = a.register or os.path.join(a.out, "OBLIGATIONS.tsv")
    verdicts = a.verdicts or os.path.join(a.out, "VERDICTS.tsv")
    now = parse(a.now) if a.now else utcnow()
    today = now.astimezone(datetime.timezone.utc).date().isoformat()
    with locked():
        header, ledger = read_ledger()
        if header.get("window_end") and header["window_end"] >= end:
            if header["run_id"] == run_id:
                print("already settled")
                return 0
            return refuse(stats, f"a stale run folder: the ledger window already ends at {header['window_end']} (run {header['run_id']}), this folder ends at {end} (run {run_id})")
        by_id = {r["id"]: r for r in ledger}
        required = [r["id"] for r in ledger if r["state"] in ("open", "tracked")]
        if a.empty:
            if required:
                return refuse(stats, "--empty with open or tracked findings in the ledger: " + ", ".join(required))
            reg, ver = [], []
        else:
            reg, problems = obligations.load_obligations(register)
            ver, p2 = obligations.load_verdicts(verdicts, known={r["id"] for r in reg})
            problems += p2
            have = {v["id"] for v in ver}
            problems += [f"{r['id']}: no verdict row" for r in reg if r["id"] not in have]
            if problems:
                return refuse(stats, "; ".join(problems[:8]))
            missing = [i for i in required if i not in {r["id"] for r in reg}]
            if missing:
                return refuse(stats, "the register leaves out carried findings (merge OUT/carry.tsv too): " + ", ".join(missing))
        verdict_of = {v["id"]: v for v in ver}
        resolve = make_resolver(a.out)
        handoffs = watchdog_handoffs()
        stamp = re.sub(r"-", "", today)
        counter = max([int(m.group(1)) for r in ledger for m in [re.match(rf"^F{stamp}-(\d+)$", r["id"])] if m] or [0])
        win_start = parse(start)
        targets = {r["target"] for r in ledger}
        sent, c = [], {"new": 0, "changed": 0, "resend": 0, "redeliver": 0, "done": 0, "closed_midrun": 0, "unmapped": 0, "to_tracked": 0, "folded": 0}
        tally = {v: 0 for v in obligations.VERDICTS}
        kept = list(ledger)
        added = []

        def send(row, reason, verdict):
            sent.append({"id": row["id"], "reason": reason, "thread": row["thread"], "target": row["target"], "words": row["words"], "verdict": verdict["verdict"], "evidence": verdict["evidence"]})
            row["last_sent"], row["pending"] = today, run_id

        dropped = set()
        for r in reg:
            v = verdict_of[r["id"]]
            tally[v["verdict"]] += 1
            led = by_id.get(r["id"])
            if led is not None:
                if led["state"] in ("declined", "false"):
                    c["closed_midrun"] += 1   # the close came after carry: it wins, and the verdict never overwrites it
                    continue
                if v["verdict"] == "DONE":
                    dropped.add(led["id"])
                    c["done"] += 1
                    continue
                prev_state, prev_verdict = led["state"], led["verdict"]
                led.update(verdict=v["verdict"], evidence=v["evidence"])
                if v["verdict"] == "GATED":
                    if prev_state == "open":
                        c["to_tracked"] += 1   # now silent: the unacknowledged mark goes too, or it would wake the next run for a row nobody is waiting on
                        led.update(state="tracked", pending="")
                    elif led["pending"] and led["pending"] != run_id:
                        c["redeliver"] += 1
                        send(led, "redeliver", v)
                    continue
                if prev_state == "tracked" or v["verdict"] != prev_verdict:
                    led.update(state="open", first_seen=today, resends=0)
                    c["changed"] += 1
                    send(led, "changed", v)
                    continue
                reason = due_step(led, today)
                if reason:
                    led["resends"] = 2 if reason == "resend-7" else 1
                    c["resend"] += 1
                    send(led, reason, v)
                elif led["pending"] and led["pending"] != run_id:
                    c["redeliver"] += 1
                    send(led, "redeliver", v)
                continue
            # a row the extract workers found this run
            if r["target"] in targets:
                c["folded"] += 1   # a restated ask: the exact target text is already a ledger row, and that row's own probe decides
                continue
            if v["verdict"] == "DONE":
                c["done"] += 1
                continue
            counter += 1
            thread = resolve(r["source"])
            if thread == "-":
                c["unmapped"] += 1
            when = obligation_time(r["time"], win_start)
            noticed = thread != "-" and noticed_since(handoffs, thread, when)
            row = {**{k: r[k] for k in obligations.COLUMNS}, "id": f"F{stamp}-{counter}", "state": "tracked" if v["verdict"] == "GATED" else "open", "first_seen": today, "last_sent": "", "resends": "0",
                   "pending": "", "noticed": "1" if noticed else "", "thread": thread, "verdict": v["verdict"], "evidence": v["evidence"], "why": ""}
            targets.add(r["target"])
            added.append(row)
            if noticed and row["state"] == "open":
                continue   # the detector already told the Coordinator: held until the first re-send step
            c["new"] += 1
            send(row, "new", v)
        out_rows = [r for r in kept if r["id"] not in dropped] + added
        counts = {s: sum(1 for r in out_rows if r["state"] == s) for s in ("open", "tracked")}
        total = len(reg)
        stats.update(new=c["new"], changed=c["changed"], resend=c["resend"], redeliver=c["redeliver"], open=counts["open"], tracked=counts["tracked"], done=c["done"], total=total,
                     unverified_share=round(tally["UNVERIFIED"] / total, 3) if total else 0, not_read=len(read_lines(os.path.join(a.out, "NOT-READ.txt"))), unmapped=c["unmapped"],
                     closed_midrun=c["closed_midrun"], to_tracked=c["to_tracked"], folded=c["folded"], run_id=run_id, **tally)
        # validate first, write last: NEW.tsv, then the ledger and the window in one rename
        write_table(os.path.join(a.out, "NEW.tsv"), NEW_COLUMNS, sent)
        write_ledger({"window_end": end, "run_id": run_id, "settled_at": fmt(now.replace(microsecond=0))}, out_rows)
    print(f"settled {run_id}: {len(sent)} to send ({c['new']} new, {c['changed']} changed, {c['resend']} re-sent, {c['redeliver']} redelivered); {counts['open']} open, {counts['tracked']} tracked, {c['done']} done")
    return 0


def read_lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [l for l in f.read().splitlines() if l.strip()]
    except OSError:
        return []


# ---- ack, close ----

def cmd_ack(a, stats):
    with locked():
        header, rows = read_ledger()
        n = 0
        for r in rows:
            if r["pending"] == a.run_id:
                r["pending"] = ""
                n += 1
        if n:
            write_ledger(header, rows)
    stats.update(cleared=n, run_id=a.run_id)
    print(f"acknowledged {n} findings of run {a.run_id}")
    return 0


def cmd_close(a, stats):
    stats.update(id=a.id, why=a.why[:300], false=a.false, miss=a.miss)
    with locked():
        header, rows = read_ledger()
        hit = [r for r in rows if r["id"] == a.id]
        if not hit and not a.miss:
            stats["reason"] = "unknown id"
            print(f"standing.py: no finding {a.id} in the ledger (add --miss to log a dropped ask found by hand)", file=sys.stderr)
            return 2
        for r in hit:
            r.update(state="false" if a.false else "declined", pending="", why=a.why)
        stats["state"] = ("false" if a.false else "declined") if hit else "miss"
        if hit:
            write_ledger(header, rows)
    print(f"closed {a.id} as {'false' if a.false else 'declined'}" if hit else f"logged a miss: {a.id}")
    return 0


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="standing.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("inputs")
    p.add_argument("--now")
    p.add_argument("--run-id")
    p.add_argument("--t3-home")
    p = sub.add_parser("carry")
    p.add_argument("--out", required=True)
    p = sub.add_parser("settle")
    p.add_argument("--out", required=True)
    p.add_argument("--register")
    p.add_argument("--verdicts")
    p.add_argument("--empty", action="store_true")
    p.add_argument("--now")
    p = sub.add_parser("ack")
    p.add_argument("--run-id", required=True)
    p = sub.add_parser("close")
    p.add_argument("id")
    p.add_argument("--why", required=True)
    p.add_argument("--false", action="store_true")
    p.add_argument("--miss", action="store_true")
    a = ap.parse_args(argv)
    try:
        return {"inputs": cmd_inputs, "carry": cmd_carry, "settle": cmd_settle, "ack": cmd_ack, "close": cmd_close}[a.cmd](a, stats)
    except Refused as e:
        return refuse(stats, str(e))
    except (OSError, sqlite3.Error) as e:
        return refuse(stats, f"{type(e).__name__}: {e}")


def action_of(argv):
    if argv and argv[0] in COMMANDS:
        return "standing-settle-repeat" if argv[0] == "settle" and peek_repeat(argv) else f"standing-{argv[0]}"
    return "standing"


if __name__ == "__main__":
    sys.exit(logged("standing.py", action_of(sys.argv[1:]), cli, sys.argv[1:]))

#!/usr/bin/env python3
"""The status page's feed: writes the page's lines into the page service's shared storage. No model, no prompt, no standard input.

Usage: feed.py --once | --loop | --stop | --report
  --once    read the ledger and GitHub, write the one shared key `lines`, log one line. Exit 0 ran (also when nothing changed); 1 failed (the ledger's asks
            or the page service could not be read or written; the old key is left as it was); 2 refused (page address or page id setting missing); 3 skipped
            (another run holds the lock).
  --loop    start one detached background loop that runs --once every minute; prints its process id, kept in loop.pid. A stopgap until the scheduler runs --once.
  --stop    end exactly the process in loop.pid, after checking that it is the loop.
  --report  print the three numbers that change course against their limits; exit 1 when one is over.
Settings: ~/.config/status-page/settings.json {"base": ..., "page": ...}, or STATUS_PAGE_BASE and STATUS_PAGE_ID. The ledger is
$COORDINATOR_STATE_DIR/pane-bin/ledger. State and log: ${XDG_STATE_HOME:-~/.local/state}/status-page/. The contract is in SKILL.md.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from runlog import log_path, log_run  # noqa: E402

GH_CALLS_PER_RUN = 20
PAGE_ACTIONS_PER_RUN = 50
GH_REREAD_SECONDS = 300
GH_CALL_SECONDS = 8
GH_BUDGET_SECONDS = 30
OWNER_LINE_DAYS = 14
LEAD_FRESH_MINUTES = 120
LOOP_SECONDS = int(os.environ.get("STATUS_PAGE_LOOP_SECONDS") or 60)
LIMITS = {"failed_share": 20, "run_seconds": 20, "gh_calls_hour": 60}
PAGE_ACTIONS = {"seen", "bring_back", "undo", "save_failed", "read_failed", "copy", "copy_failed"}
KINDS = {"done": "done", "corrected": "corrected", "fyi": "know", "decided": "decided", "running": "running", "waiting": "waiting"}
REF = {"pr": re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$"), "issue": re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$"), "tag": re.compile(r"^([\w.-]+/[\w.-]+)@(.+)$"),
       "ask": re.compile(r"^(\d+)$"), "decision": re.compile(r"^(\d+)$")}
FINAL = {"pr": {"MERGED", "CLOSED"}, "issue": {"CLOSED"}, "tag": {"EXISTS"}}
WORDS = {"MERGED": "merged", "CLOSED": "closed", "OPEN": "open", "EXISTS": "exists", "MISSING": "not found", "VOIDED": "voided", "ACTIVE": "in force"}


def state_dir():
    return os.path.dirname(log_path())


def settings():
    base, page = os.environ.get("STATUS_PAGE_BASE"), os.environ.get("STATUS_PAGE_ID")
    try:
        with open(os.path.join(os.path.expanduser("~"), ".config", "status-page", "settings.json"), encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    return (base or saved.get("base") or "").rstrip("/"), page or saved.get("page") or ""


def run(argv, timeout, env=None):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)


def ledger(stats, *args):
    stats["ledger_calls"] += 1
    state = os.environ.get("COORDINATOR_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".local", "share", "coordinator")
    try:
        r = run([os.path.join(state, "pane-bin", "ledger"), *args], 30, {**os.environ, "COORDINATOR_STATE_DIR": state})
        return json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def storage(base, page, **body):
    req = urllib.request.Request(f"{base}/api/artifacts/{page}/storage", json.dumps(body).encode(), {"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def parse_ts(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def iso(moment):
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clock(moment):
    return moment.astimezone(datetime.timezone.utc).strftime("%H:%M")


def when(at, now):
    at, now = at.astimezone(datetime.timezone.utc), now.astimezone(datetime.timezone.utc)
    return at.strftime("%H:%M") if at.date() == now.date() else f"{at.day} {at.strftime('%b %H:%M')}"


def digest(*parts):
    return hashlib.sha1(json.dumps(parts).encode()).hexdigest()[:12]


def first_url(*texts):
    found = re.search(r"https?://[^\s)\]>\"']+", " ".join(t or "" for t in texts))
    return found.group(0).rstrip(".,;") if found else ""


def paused_workstreams(rows):
    return {w["name"]: "|".join(str(w.get(k)) for k in ("status", "parked_at", "hidden_at", "closed_at")) for w in rows if w.get("status") != "active" or w.get("hidden_at")}


def lead_line(w, owner_rows, now):
    """A running lead with no owner line of its own: its last state report in the ledger is where it stands. Silent when the report is older than LEAD_FRESH_MINUTES."""
    stamp = w.get("last_seen")  # set only by a state report or an upsert; updated_at also moves on rename, unpark and reopen
    state, reported = re.sub(r"\s+", " ", w.get("state") or "").strip(), parse_ts(stamp) if stamp else None
    if w.get("status") != "active" or w.get("hidden_at") or not (w.get("pane") or w.get("conversation")) or not state or not reported:
        return None
    if now - reported > datetime.timedelta(minutes=LEAD_FRESH_MINUTES):
        return None
    if any(r.get("workstream") == w["name"] and r.get("kind") in ("running", "waiting") and parse_ts(r["at"]) >= reported for r in owner_rows):
        return None
    return {"key": f"ws:{w['id']}", "kind": "running", "ws": w["name"], "time": when(reported, now), "title": state if len(state) <= 240 else state[:237] + "...", "detail": "", "tag": "reported",
            "source": f"The lead's last state report in the ledger, {clock(reported)} UTC; not checked live", "rev": digest("ws", w["id"], w.get("last_seen"))}


def ask_line(a, now, paused=None):
    detail = re.sub(r"\s+", " ", re.sub(r"https?://\S+", "", a.get("recommendation") or "")).strip(" :")
    link = a.get("evidence") or first_url(a.get("summary"), a.get("recommendation"))
    parked = (paused or {}).get(a.get("workstream") or "")
    line = {"key": f"ask:{a['id']}", "kind": "waiting" if parked else "need", "ws": a.get("workstream") or a.get("worker") or "", "time": when(parse_ts(a["at"]), now),
            "title": a.get("question") or (a.get("summary") or "").split("\n")[0], "detail": detail, "tag": "seen",
            "source": f"Ledger, ask {a['id']} open; its work is paused (parked, hidden or finished), read {clock(now)} UTC" if parked else f"Ledger, ask {a['id']} open, read {clock(now)} UTC",
            "rev": digest("ask", a["id"], a.get("state"), a.get("revised_at"), a.get("updated_at"), a.get("question"), parked)}
    if link and re.match(r"https?://", link):
        line.update(link_label="Open the ask", link_url=link)
    return line


def ref_link(kind, value):
    m = REF[kind].match(value)
    if kind in ("pr", "issue") and m:
        return f"Open {'pull request' if kind == 'pr' else 'issue'} {m.group(2)}", f"https://github.com/{m.group(1)}/{'pull' if kind == 'pr' else 'issues'}/{m.group(2)}"
    if kind == "tag" and m:
        return f"Open release {m.group(2)}", f"https://github.com/{m.group(1)}/releases/tag/{m.group(2)}"
    return None


def contradicts(kind, ref_kind, state):
    if kind != "done":
        return False
    return state not in {"pr": {"MERGED"}, "issue": {"CLOSED"}, "tag": {"EXISTS"}, "ask": {"ANSWERED"}, "decision": {"ACTIVE"}}[ref_kind]


def owner_line(row, reads, now):
    ref = row.get("ref") or {}
    ref_kind, value = ref.get("type"), str(ref.get("value") or "")
    kind = KINDS.get(row.get("kind"), "know")
    line = {"key": f"ol:{row['id']}", "kind": kind, "ws": row.get("workstream") or "", "time": when(parse_ts(row["at"]), now), "title": row.get("sentence") or "",
            "detail": "", "tag": "reported", "source": "The lead's report" + ("; not checked live" if kind in ("running", "waiting") else "")}
    read = reads.get(f"{ref_kind}:{value}") if ref_kind in REF and REF[ref_kind].match(value) else None
    state = read["state"] if read else None
    line["rev"] = digest("ol", row["id"], value, state)
    if ref_kind in REF and REF[ref_kind].match(value):
        link = ref_link(ref_kind, value)
        if link:
            line["link_label"], line["link_url"] = link
    if read is None:
        if ref_kind in REF and REF[ref_kind].match(value):
            line["source"] = f"{ref_kind} {value} could not be read; the lead's report only"
        return line
    where = "Ledger" if ref_kind in ("ask", "decision") else "GitHub"
    note = f"{where}, {ref_kind} {value} {WORDS.get(state, state.lower())}, read {clock(datetime.datetime.fromtimestamp(read['read_at'], datetime.timezone.utc))} UTC"
    line.update(tag="seen", source=note + (f"; {where} could not be read at {clock(datetime.datetime.fromtimestamp(read['tried_at'], datetime.timezone.utc))} UTC" if read["tried_at"] > read["read_at"] else ""))
    if contradicts(kind, ref_kind, state):
        line["check"] = "failed"
    return line


def read_github(kind, value):
    m = REF[kind].match(value)
    repo, ident = m.group(1), m.group(2)
    argv = {"pr": ["gh", "pr", "view", ident, "--repo", repo, "--json", "state"], "issue": ["gh", "issue", "view", ident, "--repo", repo, "--json", "state"],
            "tag": ["gh", "api", f"repos/{repo}/git/ref/tags/{ident}"]}[kind]
    try:
        r = run(argv, GH_CALL_SECONDS, {**os.environ, "GH_PROMPT_DISABLED": "1"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    if kind == "tag":
        return "EXISTS" if r.returncode == 0 else "MISSING" if "404" in r.stderr + r.stdout else None
    try:
        return json.loads(r.stdout)["state"] if r.returncode == 0 else None
    except (ValueError, KeyError):
        return None


def update_reads(refs, stats, started, newest_done=None):
    path = os.path.join(state_dir(), "gh-reads.json")
    try:
        with open(path, encoding="utf-8") as f:
            reads = json.load(f)
    except (OSError, ValueError):
        reads = {}
    now = time.time()
    newest_done = newest_done or {}
    due = [k for k in refs if k not in reads or (reads[k]["state"] not in FINAL[k.split(":", 1)[0]]
                                                 and (now - reads[k]["tried_at"] >= GH_REREAD_SECONDS or reads[k]["tried_at"] < newest_done.get(k, 0)))]
    for k in sorted(due, key=lambda k: reads.get(k, {"tried_at": 0})["tried_at"])[:GH_CALLS_PER_RUN]:
        if time.monotonic() - started > GH_BUDGET_SECONDS:
            break
        kind, value = k.split(":", 1)
        stats["gh_calls"] += 1
        state = read_github(kind, value)
        if state is None:
            stats["gh_unreadable"] += 1
            if k in reads:
                reads[k]["tried_at"] = time.time()
            else:
                reads[k] = {"state": None, "read_at": 0, "tried_at": time.time()}
        else:
            read_at = time.time()
            reads[k] = {"state": state, "read_at": read_at, "tried_at": read_at}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(reads, f)
    except OSError:
        pass
    return {k: v for k, v in reads.items() if k in refs and v["state"]}


def ledger_states(refs, open_asks, stats):
    now = time.time()
    out = {}
    ids = {k: {v for kind, v in (x.split(":", 1) for x in refs) if kind == k} for k in ("ask", "decision")}
    open_ids = {str(a["id"]) for a in open_asks}
    for ident in ids["ask"] & open_ids:
        out[f"ask:{ident}"] = "OPEN"
    if ids["ask"] - open_ids:
        rows = ledger(stats, "list", "asks", "--json")
        for row in rows if isinstance(rows, list) else []:
            if str(row.get("id")) in ids["ask"]:
                out[f"ask:{row['id']}"] = "ANSWERED" if row.get("state") != "open" else "OPEN"
    if ids["decision"]:
        rows = ledger(stats, "list", "decisions", "--json")
        for row in rows if isinstance(rows, list) else []:
            if str(row.get("id")) in ids["decision"]:
                out[f"decision:{row['id']}"] = "VOIDED" if row.get("voided_at") else "ACTIVE"
    return {k: {"state": v, "read_at": now, "tried_at": now} for k, v in out.items()}


def collect_page_actions(base, page):
    done = 0
    try:
        keys = storage(base, page, op="list", prefix="a:", shared=True)["keys"][:PAGE_ACTIONS_PER_RUN]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for key in keys:
        try:
            raw = storage(base, page, op="get", key=key, shared=True)["value"]
            rec = json.loads(raw) if isinstance(raw, str) else raw
            name, count, at = rec["a"], int(rec["n"]), int(rec["at"])
            if name not in PAGE_ACTIONS:
                raise ValueError(name)
        except (OSError, ValueError, KeyError, TypeError):
            name, count, at = "unreadable", 1, 0
        log_run("page", name, "failed" if name.endswith("failed") or name == "unreadable" else "ok", count=count,
                at=iso(datetime.datetime.fromtimestamp(at / 1000, datetime.timezone.utc)) if at else None)
        try:
            storage(base, page, op="delete", key=key, shared=True)
            done += 1
        except (OSError, ValueError):
            pass
    return done


def once():
    started = time.monotonic()
    stats = {"ledger_calls": 0, "gh_calls": 0, "gh_unreadable": 0}
    base, page = settings()
    if not base or not page:
        print("status-page: set base and page in ~/.config/status-page/settings.json (or STATUS_PAGE_BASE and STATUS_PAGE_ID)", file=sys.stderr)
        log_run("feed.py", "once", "refused", exit=2, reason="settings missing")
        return 2
    os.makedirs(state_dir(), exist_ok=True)
    lock = open(os.path.join(state_dir(), "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log_run("feed.py", "once", "skipped", exit=3, reason="another run holds the lock")
        return 3
    now = datetime.datetime.now(datetime.timezone.utc)
    asks = ledger(stats, "list", "asks", "--json", "--state", "open")
    if not isinstance(asks, list):
        log_run("feed.py", "once", "failed", exit=1, reason="ledger asks not readable", **stats)
        return 1
    since = iso(now - datetime.timedelta(days=OWNER_LINE_DAYS))
    rows = ledger(stats, "list", "owner-lines", "--json", "--since", since)
    available = isinstance(rows, list)
    rows = [r for r in rows if parse_ts(r["at"]) >= parse_ts(since)] if available else []
    ledger_refs, github, newest_done = set(), [], {}
    for r in rows:
        ref = r.get("ref") or {}
        key = f"{ref.get('type')}:{ref.get('value')}"
        if ref.get("type") in ("ask", "decision") and REF[ref["type"]].match(str(ref["value"])):
            ledger_refs.add(key)
        elif ref.get("type") in FINAL and REF[ref["type"]].match(str(ref["value"])):
            if key not in github:
                github.append(key)
            if r.get("kind") == "done":
                newest_done[key] = max(newest_done.get(key, 0), parse_ts(r["at"]).timestamp())
    reads = ledger_states(ledger_refs, [a for a in asks if a.get("state") == "open"], stats)
    reads.update(update_reads(github, stats, started, newest_done))
    open_asks = sorted((a for a in asks if a.get("state") == "open"), key=lambda a: (a["at"], a["id"]))
    workstreams = ledger(stats, "list", "workstreams", "--json")
    workstreams_readable = isinstance(workstreams, list)
    paused = paused_workstreams(workstreams) if workstreams_readable else {}
    lines = [ask_line(a, now, paused) for a in open_asks]
    leads = [lead_line(w, rows, now) for w in (workstreams if workstreams_readable else [])]
    lines += sorted((x for x in leads if x), key=lambda x: x["ws"])
    lines += [owner_line(r, reads, now) for r in sorted(rows, key=lambda r: (r["at"], r["id"]), reverse=True)]
    value = json.dumps({"v": 1, "as_at": iso(now), "rev": digest(lines), "lines": lines}, separators=(",", ":"))
    try:
        storage(base, page, op="set", key="lines", value=value, shared=True)
    except (OSError, ValueError) as e:
        log_run("feed.py", "once", "failed", exit=1, reason="page service write failed", why=type(e).__name__, **stats)
        return 1
    try:
        marked = len(storage(base, page, op="list", prefix="m:", shared=True)["keys"])
    except (OSError, ValueError, KeyError, TypeError):
        marked = None
    acts = collect_page_actions(base, page)
    by = lambda f: {k: sum(1 for x in lines if f(x) == k) for k in sorted({f(x) for x in lines})}  # noqa: E731
    log_run("feed.py", "once", "ok", exit=0, lines=len(lines), by_kind=by(lambda x: x["kind"]), by_tag=by(lambda x: x["tag"]), check_failed=sum(1 for x in lines if x.get("check")),
            owner_lines_available=available, marked=marked, page_actions=acts, asks_paused=sum(1 for x in lines if x["key"].startswith("ask:") and x["kind"] == "waiting"),
            workstreams_readable=workstreams_readable, bytes=len(value), **({} if available else {"note": "owner lines not available"}), **({} if workstreams_readable else {"workstreams_note": "workstream list not available, every ask kept as a need"}), **stats)
    return 0


def alive(pid_path):
    try:
        pid = int(open(pid_path).read())
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            words = f.read().split(b"\0")
    except (OSError, ValueError):
        return None
    return pid if b"--loop-run" in words and any(w.endswith(b"feed.py") for w in words) else None


def loop_start():
    pid_path = os.path.join(state_dir(), "loop.pid")
    if alive(pid_path):
        print(f"status-page: the loop is already running (pid {alive(pid_path)})", file=sys.stderr)
        log_run("feed.py", "loop", "refused", exit=2, reason="already running")
        return 2
    os.makedirs(state_dir(), exist_ok=True)
    out = open(os.path.join(state_dir(), "loop.out"), "ab")
    child = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "--loop-run"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, close_fds=True)
    with open(pid_path, "w") as f:
        f.write(str(child.pid))
    log_run("feed.py", "loop", "ok", exit=0, pid=child.pid)
    print(child.pid)
    return 0


def loop_stop():
    pid_path = os.path.join(state_dir(), "loop.pid")
    pid = alive(pid_path)
    if not pid:
        print("status-page: loop.pid does not name a running loop; nothing stopped", file=sys.stderr)
        log_run("feed.py", "stop", "refused", exit=2, reason="stale or missing pid file")
        return 2
    os.kill(pid, signal.SIGTERM)
    os.unlink(pid_path)
    log_run("feed.py", "stop", "ok", exit=0, pid=pid)
    return 0


def loop_run():
    while True:
        subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--once"], stdin=subprocess.DEVNULL)
        time.sleep(LOOP_SECONDS)


def report():
    now, rows = time.time(), []
    try:
        with open(log_path(), encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]
    except OSError:
        pass
    ran = [r for r in rows if r.get("action") == "once" and r.get("outcome") == "ok" and now - parse_ts(r["ts"]).timestamp() < 86400]
    lines, failed = sum(r["lines"] for r in ran), sum(r["check_failed"] for r in ran)
    slowest = max((r["duration_s"] for r in ran), default=0)
    calls = sum(r.get("gh_calls", 0) for r in rows if r.get("action") == "once" and now - parse_ts(r["ts"]).timestamp() < 3600)
    over = [failed * LIMITS["failed_share"] > lines > 0, slowest > LIMITS["run_seconds"], calls > LIMITS["gh_calls_hour"]]
    print(f"failed checks: {failed} of {lines} lines in the last 24 hours (limit: 1 in {LIMITS['failed_share']})" + (" OVER" if over[0] else ""))
    print(f"slowest run: {slowest} seconds in the last 24 hours (limit: {LIMITS['run_seconds']})" + (" OVER" if over[1] else ""))
    print(f"gh calls: {calls} in the last hour (limit: {LIMITS['gh_calls_hour']})" + (" OVER" if over[2] else ""))
    log_run("feed.py", "report", "failed" if any(over) else "ok", exit=1 if any(over) else 0, lines=lines, check_failed=failed, slowest_s=slowest, gh_calls_hour=calls)
    return 1 if any(over) else 0


def main(argv):
    ap = argparse.ArgumentParser(prog="feed.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    for flag in ("once", "loop", "stop", "report", "loop-run"):
        mode.add_argument("--" + flag, action="store_true")
    a = ap.parse_args(argv)
    return once() if a.once else loop_start() if a.loop else loop_stop() if a.stop else report() if a.report else loop_run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

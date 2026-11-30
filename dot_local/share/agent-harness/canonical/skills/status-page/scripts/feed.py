#!/usr/bin/env python3
"""The status page's feed: writes the page's lines into the page service's shared storage. No model, no prompt, no standard input.

Usage: feed.py --once | --loop | --stop | --report | --off ID | --on ID
  --once    read every view (views.json), re-read the GitHub references on their lines, write the shared keys `lines` and `views` (and the same two keys of each view's own
            page), log one line. Exit 0 ran (also when a view could not be read: it shows as one red line); 1 failed (views.json unreadable, or the page service could not
            be read or written; the old keys are left as they were); 2 refused (page address or page id setting missing); 3 skipped (another run holds the lock).
  --loop    start one detached background loop that runs --once every minute; prints its process id, kept in loop.pid. A stopgap until the scheduler runs --once.
  --stop    end exactly the process in loop.pid, after checking that it is the loop.
  --report  print the three numbers that change course against their limits; exit 1 when one is over.
  --off ID  stop reading the view ID (a name in views.json) from the next run on; --on ID reads it again. Kept in views-off.json in the state folder.
Settings: ~/.config/status-page/settings.json (or the file STATUS_PAGE_SETTINGS names) {"base": ..., "page": ..., "views": {view id: page id}, "programs": {"views": path,
view id: argv}}, or STATUS_PAGE_BASE and STATUS_PAGE_ID. State and log: ${XDG_STATE_HOME:-~/.local/state}/status-page/. The contract is in SKILL.md.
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
import views  # noqa: E402
from runlog import log_path, log_run  # noqa: E402

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VIEWS_FILE = os.path.join(SKILL, "views.json")
GH_CALLS_PER_RUN = 20
PAGE_ACTIONS_PER_RUN = 50
GH_REREAD_SECONDS = 300
GH_CALL_SECONDS = 8
GH_BUDGET_SECONDS = 30
LOOP_SECONDS = int(os.environ.get("STATUS_PAGE_LOOP_SECONDS") or 60)
LIMITS = {"failed_share": 20, "run_seconds": 20, "gh_calls_hour": 60}
PAGE_ACTIONS = {"seen", "bring_back", "undo", "save_failed", "read_failed", "copy", "copy_failed"}
REF = {"pr": re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$"), "issue": re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$"), "tag": re.compile(r"^([\w.-]+/[\w.-]+)@(.+)$")}
FINAL = {"pr": {"MERGED", "CLOSED"}, "issue": {"CLOSED"}, "tag": {"EXISTS"}}
WORDS = {"MERGED": "merged", "CLOSED": "closed", "OPEN": "open", "EXISTS": "exists", "MISSING": "not found"}
# A view line asks for a GitHub re-read by linking to the pull request, issue or release with one of these labels. Any other link (an ask's evidence, say) is only a link.
GH_LINKS = (("pr", re.compile(r"^Open pull request \d+$"), re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)$"), "{0}#{1}"),
            ("issue", re.compile(r"^Open issue \d+$"), re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)$"), "{0}#{1}"),
            ("tag", re.compile(r"^Open release \S+$"), re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/releases/tag/(.+)$"), "{0}@{1}"))


def state_dir():
    return os.path.dirname(log_path())


def settings():
    """The page address and page id (the environment wins), and the optional page ids and program paths of the views."""
    path = os.environ.get("STATUS_PAGE_SETTINGS") or os.path.join(os.path.expanduser("~"), ".config", "status-page", "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    ok_map = lambda x: x if isinstance(x, dict) else {}  # noqa: E731
    return {"base": (os.environ.get("STATUS_PAGE_BASE") or saved.get("base") or "").rstrip("/"), "page": os.environ.get("STATUS_PAGE_ID") or saved.get("page") or "",
            "views": ok_map(saved.get("views")), "programs": ok_map(saved.get("programs"))}


def run(argv, timeout, env=None):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)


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


def digest(*parts):
    return hashlib.sha1(json.dumps(parts).encode()).hexdigest()[:12]


def failure_line(entry, snap, now):
    """The one red line a view that cannot be read leaves on the page, in place of its lines. Nothing from an older read is kept."""
    return {"key": f"view:{entry['id']}", "kind": "need", "ws": entry.get("title") or entry["id"], "time": clock(now), "title": f"The {entry['id']} view cannot be read: {snap['error']}",
            "detail": "Nothing from this view is shown until it can be read again.", "tag": "seen", "source": f"The status page feed, read {clock(now)} UTC", "rev": digest("view", entry["id"], snap["error"]),
            "check": "failed"}


def github_ref(line):
    """(kind, value) of the pull request, issue or release a line asks to have re-read from GitHub, or None."""
    for kind, label, url, form in GH_LINKS:
        found = url.match(line.get("link_url", "")) if label.match(line.get("link_label", "")) else None
        if found:
            return kind, form.format(*found.groups())
    return None


def contradicts(kind, ref_kind, state):
    return kind == "done" and state not in {"pr": {"MERGED"}, "issue": {"CLOSED"}, "tag": {"EXISTS"}}[ref_kind]


def apply_read(line, ref_kind, value, read):
    """What a GitHub reference adds to a line: its state in the source note and the revision, the tag `seen`, and `check: failed` when a done line's reference says otherwise."""
    if read is None:
        line["source"] = f"{ref_kind} {value} could not be read; the lead's report only"
        return
    where = "GitHub"
    note = f"{where}, {ref_kind} {value} {WORDS.get(read['state'], read['state'].lower())}, read {clock(datetime.datetime.fromtimestamp(read['read_at'], datetime.timezone.utc))} UTC"
    retry = f"; {where} could not be read at {clock(datetime.datetime.fromtimestamp(read['tried_at'], datetime.timezone.utc))} UTC" if read["tried_at"] > read["read_at"] else ""
    line.update(tag="seen", source=note + retry, rev=digest(line["rev"], read["state"]))
    if contradicts(line["kind"], ref_kind, read["state"]):
        line["check"] = "failed"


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


def update_reads(refs, stats, started):
    """Re-reads the references of the lines. `refs` maps "kind:value" to the keys of the done lines that name it: a done line the last read has not seen forces a fresh read,
    so a line written after the cached state is never judged on it. Returns the last known read of each reference that has one."""
    path = os.path.join(state_dir(), "gh-reads.json")
    try:
        with open(path, encoding="utf-8") as f:
            reads = json.load(f)
    except (OSError, ValueError):
        reads = {}
    now = time.time()
    due = [k for k in refs if k not in reads or (reads[k]["state"] not in FINAL[k.split(":", 1)[0]]
                                                 and (now - reads[k]["tried_at"] >= GH_REREAD_SECONDS or refs[k] - set(reads[k].get("done", ()))))]
    for k in sorted(due, key=lambda k: reads.get(k, {"tried_at": 0})["tried_at"])[:GH_CALLS_PER_RUN]:
        if time.monotonic() - started > GH_BUDGET_SECONDS:
            break
        kind, value = k.split(":", 1)
        stats["gh_calls"] += 1
        state = read_github(kind, value)
        tried = time.time()
        if state is None:
            stats["gh_unreadable"] += 1
            reads[k] = {**reads[k], "tried_at": tried} if k in reads else {"state": None, "read_at": 0, "tried_at": tried}
        else:
            reads[k] = {"state": state, "read_at": tried, "tried_at": tried}
        reads[k]["done"] = sorted(refs[k])
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(reads, f)
    except OSError:
        pass
    return {k: v for k, v in reads.items() if k in refs and v["state"]}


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


def views_off():
    try:
        with open(os.path.join(state_dir(), "views-off.json"), encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError, TypeError):
        return set()


def switch(view_id, on):
    """--off and --on: the way back for one view. Exit 0 done, 2 refused (no such view)."""
    action = "on" if on else "off"
    try:
        known = {e["id"] for e in views.load_views(VIEWS_FILE)}
    except ValueError as e:
        print(f"status-page: {e}", file=sys.stderr)
        log_run("feed.py", action, "failed", exit=1, view=view_id, reason=str(e))
        return 1
    if view_id not in known:
        print(f"status-page: no view named {view_id}; views.json has {', '.join(sorted(known))}", file=sys.stderr)
        log_run("feed.py", action, "refused", exit=2, view=view_id, reason="no such view")
        return 2
    off = views_off() - {view_id} if on else views_off() | {view_id}
    try:
        os.makedirs(state_dir(), exist_ok=True)
        with open(os.path.join(state_dir(), "views-off.json"), "w", encoding="utf-8") as f:
            json.dump(sorted(off), f)
    except OSError as e:
        print(f"status-page: could not write the list of views that are off: {type(e).__name__}", file=sys.stderr)
        log_run("feed.py", action, "failed", exit=1, view=view_id, reason="views-off.json is not writable", why=type(e).__name__)
        return 1
    log_run("feed.py", action, "ok", exit=0, view=view_id, views_off=sorted(off))
    return 0


def read_all(entries, cfg, now, started):
    """The snapshot of each entry, in order, and how they were read: 'composer', 'direct' or 'none', and the host's numbers when the host view ran."""
    env = {**os.environ, "COORDINATOR_STATE_DIR": os.environ.get("COORDINATOR_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".local", "share", "coordinator")}
    commands = [{**e, "argv": cfg["programs"][e["id"]]} if isinstance(cfg["programs"].get(e["id"]), list) else e for e in entries if not e.get("builtin")]
    try:
        composer = cfg["programs"].get("views") or views.expand("$AGENT_KIT/bin/views", env)
    except ValueError:
        composer = None
    read, route, why = views.read_views(commands, composer, env, now, started)
    answers, host = {s["view"]: s for s in read}, None
    for e in entries:
        if e.get("builtin"):
            answers[e["id"]], numbers = views.read_builtin(e, now, os.environ.get("STATUS_PAGE_PROC") or "/proc",
                                                           lambda: views.read_pod(override=os.environ.get("STATUS_PAGE_POD")), restart_memory(),
                                                           lambda: views.read_tmp(os.environ.get("STATUS_PAGE_TMP") or "/tmp"),
                                                           int(os.environ.get("STATUS_PAGE_TMP_LIMIT") or views.TMP_WARN_BYTES),
                                                           lambda: views.read_daemon_start(env["COORDINATOR_STATE_DIR"], os.environ.get("STATUS_PAGE_PROC") or "/proc"), views.pod_missing)
            host = numbers or host
    return [answers[e["id"]] for e in entries], route, host, why


def restart_memory():
    """The restart counts the last run saw, or None."""
    try:
        with open(os.path.join(state_dir(), "host-restarts.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def keep_restart_memory(seen):
    try:
        with open(os.path.join(state_dir(), "host-restarts.json"), "w", encoding="utf-8") as f:
            json.dump(seen, f)
    except OSError:
        pass  # the next run sets a new baseline; no restart is shown in the meantime


def page_lines(entries, snapshots, now):
    lines, per_view = [], {}
    for e, snap in zip(entries, snapshots):
        per_view[e["id"]] = snap["lines"] if snap["ok"] else [failure_line(e, snap, now)]
        lines += per_view[e["id"]]
    return lines, per_view


def view_entry(e, snap, cfg):
    pid = cfg["views"].get(e["id"])
    entry = {"id": e["id"], "title": e.get("title") or e["id"], "read_at": snap["read_at"], "ok": snap["ok"], "lines": len(snap["lines"]),
             "address": f"{cfg['base']}/a/{pid}" if isinstance(pid, str) and pid else None, "back": e.get("back") or ""}
    if not snap["ok"]:
        entry["error"] = snap["error"]
    return entry


def write_value(base, page, key, body):
    storage(base, page, op="set", key=key, value=json.dumps(body, separators=(",", ":")), shared=True)


def once():
    started = time.monotonic()
    stats = {"gh_calls": 0, "gh_unreadable": 0}
    cfg = settings()
    base, page = cfg["base"], cfg["page"]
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
    try:
        listed = views.load_views(VIEWS_FILE)
    except ValueError as e:
        log_run("feed.py", "once", "failed", exit=1, reason=str(e))
        return 1
    off = views_off()
    pending = [e["id"] for e in listed if e.get("pending")]
    entries = [e for e in listed if not e.get("pending") and e["id"] not in off]
    snapshots, route, host, why = read_all(entries, cfg, now, started)
    if host and (host.get("pod") or host.get("daemon_started")):
        keep_restart_memory(host["seen"])
    host = {k: v for k, v in host.items() if k != "seen"} if host else host
    lines, per_view = page_lines(entries, snapshots, now)
    refs, wanted = {}, []
    for line in lines:
        found = github_ref(line)
        if found:
            wanted.append((line, *found))
            refs.setdefault(f"{found[0]}:{found[1]}", set())
            if line["kind"] == "done":
                refs[f"{found[0]}:{found[1]}"].add(line["key"])
    reads = update_reads(refs, stats, started)
    for line, kind, value in wanted:
        apply_read(line, kind, value, reads.get(f"{kind}:{value}"))
    as_at = iso(now)
    value = json.dumps({"v": 1, "as_at": as_at, "rev": digest(lines), "lines": lines}, separators=(",", ":"))
    entries_out = [view_entry(e, snap, cfg) for e, snap in zip(entries, snapshots)]
    try:
        storage(base, page, op="set", key="lines", value=value, shared=True)
        write_value(base, page, "views", {"v": 1, "as_at": as_at, "views": entries_out})
    except (OSError, ValueError) as e:
        log_run("feed.py", "once", "failed", exit=1, reason="page service write failed", why=type(e).__name__, **stats)
        return 1
    page_failed = []
    for e, entry in zip(entries, entries_out):
        pid = cfg["views"].get(e["id"])
        if not isinstance(pid, str) or not pid:
            continue
        try:
            write_value(base, pid, "lines", {"v": 1, "as_at": as_at, "rev": digest(per_view[e["id"]]), "lines": per_view[e["id"]]})
            write_value(base, pid, "views", {"v": 1, "as_at": as_at, "views": [entry]})
        except (OSError, ValueError):
            page_failed.append(e["id"])
    try:
        marked = len(storage(base, page, op="list", prefix="m:", shared=True)["keys"])
    except (OSError, ValueError, KeyError, TypeError):
        marked = None
    acts = collect_page_actions(base, page)
    by = lambda f: {k: sum(1 for x in lines if f(x) == k) for k in sorted({f(x) for x in lines})}  # noqa: E731
    log_run("feed.py", "once", "ok", exit=0, lines=len(lines), by_kind=by(lambda x: x["kind"]), by_tag=by(lambda x: x["tag"]), check_failed=sum(1 for x in lines if x.get("check")),
            marked=marked, page_actions=acts, bytes=len(value), route=route, views={e["id"]: {"ok": s["ok"], "lines": len(s["lines"]), **({} if s["ok"] else {"error": s["error"]})} for e, s in zip(entries, snapshots)},
            **({"composer_error": why} if route == "direct" and why else {}),
            views_pending=pending, views_off=sorted(off & {e["id"] for e in listed}), view_pages_failed=page_failed, **({"host": host} if host else {}), **stats)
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
    for flag in ("off", "on"):
        mode.add_argument("--" + flag, metavar="ID")
    a = ap.parse_args(argv)
    if a.off or a.on:
        return switch(a.off or a.on, on=bool(a.on))
    return once() if a.once else loop_start() if a.loop else loop_stop() if a.stop else report() if a.report else loop_run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""The status page's views: what each reads, how the answers are gathered, and the one check every answer passes. No model, no standard input.

A view is one component's read-only answer, a snapshot {view, title, read_at, ok, error?, lines}. The skill's views.json lists them in the order the page shows
them. A view with a command (`argv`) is read by the agent kit's `views` command, which runs every command at once and returns {read_at, views: [snapshot...]}; when that
command is missing or fails as a whole, the same commands are run here, one thread each, and the answers gathered the same way. A view marked `builtin` (the host's load) is
read by this file, and a view marked `pending` is skipped until its command exists. Either way each answer goes through `check_snapshot`, so the page never depends on which
route was used. A view that cannot be read, answers in a bad shape or answers with a read older than three minutes is one failed snapshot; it never stops another view.
"""
import concurrent.futures
import datetime
import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.request

VIEW_SECONDS = 8  # each view's own time to answer
COMPOSER_SLACK_SECONDS = 3  # the composer's own start-up and output on top of that
PHASE_SECONDS = 18  # the whole read of the views, a composer that hangs included
STALE_SECONDS = 180
HOST_LOAD_PER_CPU = 8
HOST_PROCESSES = 5000
POD_SECONDS = 3  # the pod read's own time to answer
RESTART_WINDOW_SECONDS = 3600  # a restart is shown for this long after the feed saw the count rise
SERVICE_ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"
VIEW_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
KINDS = {"need", "corrected", "know", "decided", "done", "running", "waiting"}
LINE_TEXT = ("ws", "time", "detail", "source")
VARIABLES = {"COORDINATOR_STATE_DIR": os.path.join("~", ".local", "share", "coordinator"), "AGENT_KIT": os.path.join("~", ".local", "share", "agent-kit")}


def parse_ts(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def utc_iso(moment):
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_views(path):
    """The entries of views.json, in order. Raises ValueError when the file is not the shape the feed and the page agree on."""
    try:
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)["views"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ValueError(f"views.json is not readable: {type(e).__name__}") from e
    ids = [e.get("id") if isinstance(e, dict) else None for e in entries] if isinstance(entries, list) else []
    if not ids or len(set(ids)) != len(ids) or not all(isinstance(i, str) and VIEW_ID.match(i) for i in ids):
        raise ValueError("views.json: every view needs its own id (lower case letters, digits, - and _)")
    for e in entries:
        if not (e.get("builtin") or e.get("pending") or (isinstance(e.get("argv"), list) and e["argv"] and all(isinstance(w, str) for w in e["argv"]))):
            raise ValueError(f"views.json: view {e['id']} has no argv")
    return entries


def expand(word, env):
    """`$NAME` in a word of a view's argv: the environment's value, else the default for the name. Any other name is an error."""
    def one(m):
        name = m.group(1)
        value = env.get(name) or VARIABLES.get(name)
        if not value:
            raise ValueError(f"unknown variable ${name}")
        return os.path.expanduser(value)
    return re.sub(r"\$([A-Z][A-Z0-9_]*)", one, word)


def failed(entry, error, now):
    return {"view": entry["id"], "title": entry.get("title") or entry["id"], "read_at": utc_iso(now), "ok": False, "error": re.sub(r"\s+", " ", error).strip(), "lines": []}


class LineError(ValueError):
    pass


def check_snapshot(entry, raw, now):
    """One snapshot, or the failed snapshot for a view whose answer cannot be trusted. The lines come back with every field the page reads, and nothing else."""
    try:
        if not isinstance(raw, dict) or raw.get("view") != entry["id"] or not isinstance(raw.get("ok"), bool) or not isinstance(raw.get("lines"), list):
            return failed(entry, "its answer is not a snapshot of this view", now)
        read_at = parse_ts(raw["read_at"])
        if read_at.tzinfo is None:
            return failed(entry, "its read time has no time zone", now)
        if not raw["ok"]:
            return {**failed(entry, str(raw.get("error") or "the view could not read its source"), now), "read_at": utc_iso(read_at)}
        age = (now - read_at).total_seconds()
        if age > STALE_SECONDS:
            return {**failed(entry, f"its answer is from {read_at.strftime('%H:%M')} UTC, older than {STALE_SECONDS // 60} minutes", now), "read_at": utc_iso(read_at)}
        lines = [check_line(entry, n, x) for n, x in enumerate(raw["lines"], 1)]
        return {"view": entry["id"], "title": entry.get("title") or entry["id"], "read_at": utc_iso(read_at), "ok": True, "lines": lines}
    except LineError as e:
        return failed(entry, str(e), now)
    except (ValueError, TypeError, KeyError):
        return failed(entry, "its answer is not a snapshot of this view", now)


def check_line(entry, n, raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("key"), str) or not raw["key"].startswith(entry["id"] + ":") or raw.get("kind") not in KINDS or not isinstance(raw.get("title"), str):
        raise LineError(f"line {n} is not a line of this view (it needs a key that starts with {entry['id']}: and a known kind and a title)")
    line = {"key": raw["key"], "kind": raw["kind"], "title": raw["title"], "tag": raw["tag"] if raw.get("tag") in ("seen", "reported") else "reported", "rev": str(raw.get("rev") or "")}
    for name in LINE_TEXT:
        line[name] = str(raw.get(name) or "")
    if isinstance(raw.get("link_url"), str) and re.match(r"https?://", raw["link_url"]):  # a link that is not http(s) is dropped, with its label
        line["link_url"], line["link_label"] = raw["link_url"], str(raw.get("link_label") or "Open")
    if raw.get("check") == "failed":
        line["check"] = "failed"
    return line


def run_command(argv, timeout, env):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)


def read_command(entry, timeout, env):
    """One view's own command, run here: its stdout is one snapshot as JSON. Returns the parsed answer, or the failed snapshot's error as a string."""
    try:
        r = run_command([expand(w, env) for w in entry["argv"]], timeout, env)
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout} s"
    except (OSError, ValueError) as e:
        return f"could not start: {e}"
    if r.returncode != 0:
        return f"exit {r.returncode}: {(r.stderr or r.stdout).strip()[:200]}"
    try:
        return json.loads(r.stdout)
    except ValueError:
        return "its output is not JSON"


def read_direct(entries, env, timeout, now):
    """The fallback: every command at once, one thread each, answers gathered as the composer would."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(entries))) as pool:
        answers = list(pool.map(lambda e: read_command(e, timeout, env), entries))
    return {e["id"]: (a if isinstance(a, dict) else {"view": e["id"], "ok": False, "error": a, "read_at": utc_iso(now), "lines": []}) for e, a in zip(entries, answers)}


def read_composer(composer, entries, env, timeout):
    """The agent kit's `views` command over every command view. Raises ValueError when it cannot be used as a whole (missing, fails, prints something else)."""
    argv = [composer]
    for e in entries:
        words = [expand(w, env) for w in e["argv"]]
        argv += ["--source", f"command:{e['id']}:{words[0]}", *words[1:]]
    argv += ["--timeout-ms", str(timeout * 1000)]
    try:
        r = run_command(argv, timeout + COMPOSER_SLACK_SECONDS, env)
        if r.returncode != 0:
            raise ValueError(f"exit {r.returncode}: {(r.stderr or r.stdout).strip()[:200]}")
        return {v["view"]: v for v in json.loads(r.stdout)["views"]}
    except (OSError, subprocess.TimeoutExpired, KeyError, TypeError) as e:
        raise ValueError(type(e).__name__) from e


def read_views(entries, composer, env, now, started=None):
    """The snapshots of the command views, in the order of `entries`, and which route read them: 'composer' or 'direct'. Never raises, never takes longer than PHASE_SECONDS."""
    if not entries:
        return [], "none"
    started = started if started is not None else time.monotonic()
    route, answers = "composer", None
    if composer and os.path.exists(composer):
        try:
            answers = read_composer(composer, entries, env, VIEW_SECONDS)
        except ValueError:
            answers = None
    if answers is None:
        route, timeout = "direct", int(max(1, min(VIEW_SECONDS, PHASE_SECONDS - (time.monotonic() - started))))
        answers = read_direct(entries, env, timeout, now)
    return [check_snapshot(e, answers[e["id"]], now) if e["id"] in answers else failed(e, "the views command did not return it", now) for e in entries], route


def read_host(proc="/proc"):
    """The host's one-minute load, its CPU count and its process count. `proc` is the folder that holds loadavg and one numbered folder for each process."""
    with open(os.path.join(proc, "loadavg"), encoding="ascii") as f:
        load1 = float(f.read().split()[0])
    return {"load1": load1, "cpus": len(os.sched_getaffinity(0)), "processes": sum(1 for n in os.listdir(proc) if n.isdigit())}


def read_pod(account=SERVICE_ACCOUNT, env=None, override=None):
    """The agent host's own pod as the cluster reports it, read with the pod's own service-account token: {name, phase, ready, containers: {name: {restarts, ready}}}.
    None when this is not a pod (no token or no cluster address). Raises OSError or ValueError when it is a pod and the cluster does not answer. `override` is a file
    holding the pod's JSON, for tests and proof."""
    env = os.environ if env is None else env
    if override:
        with open(override, encoding="utf-8") as f:
            pod = json.load(f)
    else:
        host, port = env.get("KUBERNETES_SERVICE_HOST"), env.get("KUBERNETES_SERVICE_PORT")
        if not (host and port and env.get("HOSTNAME") and os.path.exists(os.path.join(account, "token"))):
            return None
        with open(os.path.join(account, "token"), encoding="ascii") as f:
            token = f.read().strip()
        with open(os.path.join(account, "namespace"), encoding="ascii") as f:
            namespace = f.read().strip()
        url = f"https://{host if ':' not in host else '[' + host + ']'}:{port}/api/v1/namespaces/{namespace}/pods/{env['HOSTNAME']}"
        ctx = ssl.create_default_context(cafile=os.path.join(account, "ca.crt"))
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + token}), timeout=POD_SECONDS, context=ctx) as r:
            pod = json.load(r)
    try:
        status = pod["status"]
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or [])
        containers = {c["name"]: {"restarts": int(c["restartCount"]), "ready": bool(c.get("ready"))} for c in status.get("containerStatuses") or []}
        return {"name": str(pod["metadata"]["name"]), "phase": str(status["phase"]), "ready": ready, "containers": containers}
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"the pod's answer is not a pod: {type(e).__name__}") from e


def pod_lines(pod, seen, now):
    """The lines for the pod (one red `need` for a pod that is not ready, one for a container that restarted within the last hour) and the memory to keep for the next
    run: {pod name, containers: {name: {count, rose_at}}}. `seen` is that memory from the last run, or None. The first sight of a pod, or of a replaced pod, only sets
    the baseline: the feed cannot know how many restarts came before it looked."""
    stamp = now.astimezone(datetime.timezone.utc)
    lines, kept = [], {"pod": pod["name"], "containers": {}}
    before = seen.get("containers") if isinstance(seen, dict) and seen.get("pod") == pod["name"] and isinstance(seen.get("containers"), dict) else None
    for name, c in sorted(pod["containers"].items()):
        old = before.get(name) if before is not None else None
        rose = old.get("rose_at") if isinstance(old, dict) else None
        if isinstance(old, dict) and isinstance(old.get("count"), int) and c["restarts"] > old["count"]:
            rose = utc_iso(now)
        kept["containers"][name] = {"count": c["restarts"], "rose_at": rose}
    if not pod["ready"] or pod["phase"] != "Running":
        off = sorted(n for n, c in pod["containers"].items() if not c["ready"])
        lines.append({"key": "host:pod", "kind": "need", "ws": "Agent host", "time": stamp.strftime("%H:%M"),
                      "title": "The agent host pod is not ready" + (f": {', '.join(off)} not ready" if off else f": {pod['phase']}"),
                      "detail": f"The cluster reports the pod as {pod['phase']} and not ready.", "tag": "seen",
                      "source": f"The cluster's record of pod {pod['name']}, read {stamp.strftime('%H:%M')} UTC", "rev": stamp.strftime("pod-%Y%m%d%H"), "check": "failed"})
    recent = []
    for name, c in kept["containers"].items():
        try:
            fresh = c["rose_at"] and (now - parse_ts(c["rose_at"])).total_seconds() <= RESTART_WINDOW_SECONDS
        except ValueError:
            fresh = False
        if fresh:
            recent.append((name, c["count"]))
    if recent:
        lines.append({"key": "host:restarts", "kind": "need", "ws": "Agent host", "time": stamp.strftime("%H:%M"),
                      "title": "The agent host restarted " + ", ".join(f"{n} (restart {c} in all)" for n, c in recent),
                      "detail": f"The restart count of a container rose within the last {RESTART_WINDOW_SECONDS // 60} minutes.", "tag": "seen",
                      "source": f"The cluster's record of pod {pod['name']}, read {stamp.strftime('%H:%M')} UTC",
                      "rev": "restarts-" + ",".join(f"{n}{c}" for n, c in recent), "check": "failed"})
    return lines, kept


def host_snapshot(entry, now, reader=read_host, pod_reader=None, seen=None):
    """The built-in view of the host: one `need` line when the agent host is overloaded, one when its pod is not ready and one when a container restarted, else none.
    Returns (snapshot, the numbers it read, or None). The numbers carry `pod` (what the cluster said, or None) and `seen` (the restart memory to keep), and `pod_error`
    when the cluster could not be asked: the pod lines are then missing, not wrong, and the feed's log says why."""
    try:
        host = reader()
    except (OSError, ValueError, IndexError) as e:
        return failed(entry, f"could not read the host's load: {type(e).__name__}", now), None
    lines = []
    if host["load1"] > HOST_LOAD_PER_CPU * host["cpus"] or host["processes"] > HOST_PROCESSES:
        stamp = now.astimezone(datetime.timezone.utc)
        lines.append({"key": "host:load", "kind": "need", "ws": "Agent host", "time": stamp.strftime("%H:%M"),
                      "title": f"The agent host is overloaded: load {host['load1']:g} on {host['cpus']} CPUs, {host['processes']} processes",
                      "detail": f"It is overloaded above {HOST_LOAD_PER_CPU} times the CPU count in load or above {HOST_PROCESSES} processes.", "tag": "seen",
                      "source": f"The host's /proc, read {stamp.strftime('%H:%M')} UTC", "rev": stamp.strftime("host-%Y%m%d%H"), "check": "failed"})
    host = {**host, "pod": None, "seen": seen}
    if pod_reader:
        try:
            pod = pod_reader()
        except (OSError, ValueError, urllib.error.URLError) as e:
            host["pod_error"] = type(e).__name__
        else:
            if pod:
                more, host["seen"] = pod_lines(pod, seen, now)
                lines += more
                host["pod"] = {"ready": pod["ready"], "phase": pod["phase"], "restarts": {n: c["restarts"] for n, c in pod["containers"].items()}}
    return {"view": entry["id"], "title": entry.get("title") or entry["id"], "read_at": utc_iso(now), "ok": True, "lines": lines}, host


def read_builtin(entry, now, proc="/proc", pod_reader=None, seen=None):
    """A view this file reads itself: today only `host`. Returns (snapshot, the numbers it read or None)."""
    if entry["id"] == "host":
        return host_snapshot(entry, now, lambda: read_host(proc), pod_reader, seen)
    return failed(entry, "this program has no built-in view of that name", now), None

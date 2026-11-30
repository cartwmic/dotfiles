"""The status page's views: what each reads, how the answers are gathered, and the one check every answer passes. No model, no standard input.

A view is one component's read-only answer, a snapshot {view, title, read_at, ok, error?, lines}. The skill's views.json lists them in the order the page shows
them. A view with a command (`argv`) is read by the agent kit's `views` command, which runs every command at once and returns {read_at, views: [snapshot...]}; when that
command is missing or fails as a whole, the same commands are run here, one thread each, and the answers gathered the same way. A view marked `builtin` (the host's load) is
read by this file, and a view marked `pending` is skipped until its command exists. Either way each answer goes through `check_snapshot`, so the page never depends on which
route was used. A view that cannot be read, answers in a bad shape or answers with a read older than three minutes is one failed snapshot; it never stops another view.
"""
import concurrent.futures
import datetime
import http.client
import json
import os
import re
import ssl
import subprocess
import time
import urllib.request

VIEW_SECONDS = 8  # each view's own time to answer
COMPOSER_SLACK_SECONDS = 3  # the composer's own start-up and output on top of that
PHASE_SECONDS = 18  # the whole read of the views, a composer that hangs included
STALE_SECONDS = 180
SKEW_SECONDS = 60  # a read time this far ahead of this host's clock is taken as a bad clock, not a fresh read
HOST_LOAD_PER_CPU = 8
HOST_PROCESSES = 5000
POD_SECONDS = 3  # the pod read's own time to answer
RESTART_WINDOW_SECONDS = 3600  # a restart is shown for this long after the feed saw the count rise
TMP_WARN_BYTES = 8 * 2**30  # the line shows above this much of /tmp
TMP_LIMIT_GIB = 16  # the pod's limit for the /tmp volume (named in the line; the cluster enforces it)
TMP_SECONDS = 4  # the most time the walk of /tmp may take
SERVICE_ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"
DAEMON_COMMAND = "coordinatord/main.ts"  # the daemon's own command line names this file (the pod's coordinatord container runs `exec node ... coordinatord/main.ts`)
DAEMON_SAME_SECONDS = 10  # two reads of the daemon's start this close are the same process (the start is boot time plus ticks, and boot time can move a little)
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
        if not isinstance(raw.get("read_at"), str):
            return failed(entry, "its read time is missing or is not a time", now)
        read_at = parse_ts(raw["read_at"])
        if read_at.tzinfo is None:
            return failed(entry, "its read time has no time zone", now)
        if not raw["ok"]:
            return {**failed(entry, str(raw.get("error") or "the view could not read its source"), now), "read_at": utc_iso(read_at)}
        age = (now - read_at).total_seconds()
        if age < -SKEW_SECONDS:
            return {**failed(entry, f"its read time, {read_at.strftime('%H:%M')} UTC, is ahead of this host's clock", now), "read_at": utc_iso(now)}
        if age > STALE_SECONDS:
            return {**failed(entry, f"its answer is from {read_at.strftime('%H:%M')} UTC, older than {STALE_SECONDS // 60} minutes", now), "read_at": utc_iso(read_at)}
        lines = [check_line(entry, n, x) for n, x in enumerate(raw["lines"], 1)]
        return {"view": entry["id"], "title": entry.get("title") or entry["id"], "read_at": utc_iso(read_at), "ok": True, "lines": lines}
    except LineError as e:
        return failed(entry, str(e), now)
    except Exception as e:  # an answer is untrusted input: whatever is wrong with it, it is this view's failure and no other's
        return failed(entry, f"its answer is not a snapshot of this view ({type(e).__name__})", now)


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
    """The snapshots of the command views, in the order of `entries`, which route read them ('composer' or 'direct'), and why the composer was not used ('' when it was).
    Never raises, never takes longer than PHASE_SECONDS."""
    if not entries:
        return [], "none", ""
    started = started if started is not None else time.monotonic()
    route, answers, why = "composer", None, ""
    if composer and os.path.exists(composer):
        try:
            answers = read_composer(composer, entries, env, VIEW_SECONDS)
        except ValueError as e:
            answers, why = None, str(e)[:200]
    else:
        why = "the views command is not installed"
    if answers is None:
        route, timeout = "direct", int(max(1, min(VIEW_SECONDS, PHASE_SECONDS - (time.monotonic() - started))))
        answers = read_direct(entries, env, timeout, now)
    return [check_snapshot(e, answers[e["id"]], now) if e["id"] in answers else failed(e, "the views command did not return it", now) for e in entries], route, why


def read_host(proc="/proc"):
    """The host's one-minute load, its CPU count and its process count. `proc` is the folder that holds loadavg and one numbered folder for each process."""
    with open(os.path.join(proc, "loadavg"), encoding="ascii") as f:
        load1 = float(f.read().split()[0])
    return {"load1": load1, "cpus": len(os.sched_getaffinity(0)), "processes": sum(1 for n in os.listdir(proc) if n.isdigit())}


def read_daemon_start(state, proc="/proc", ticks=None):
    """When the coordinator daemon's process started, as a UTC datetime, or None when this process cannot see it. The daemon names its pid in `<state>/coordinatord.pid`;
    the pid is only used when that process's command line is the daemon's (DAEMON_COMMAND): the state folder is shared by the pod's containers, and a pid from one
    container means another process in a sibling's own process list. The start is the machine's boot time plus the process's start in clock ticks, both from `proc`.
    Needs no credential."""
    try:
        with open(os.path.join(state, "coordinatord.pid"), encoding="ascii") as f:
            pid = int(f.read().split()[0])
        with open(os.path.join(proc, str(pid), "cmdline"), "rb") as f:
            if DAEMON_COMMAND not in f.read().replace(b"\0", b" ").decode("utf-8", "replace"):
                return None
        with open(os.path.join(proc, str(pid), "stat"), encoding="utf-8", errors="replace") as f:
            started = int(f.read().rsplit(")", 1)[1].split()[19])  # field 22 of the line; field 2 (the name) may hold spaces, so count from the closing bracket
        with open(os.path.join(proc, "stat"), encoding="ascii") as f:
            boot = next(int(line.split()[1]) for line in f if line.startswith("btime "))
        return datetime.datetime.fromtimestamp(boot + started / (ticks or os.sysconf("SC_CLK_TCK")), datetime.timezone.utc).replace(microsecond=0)
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def daemon_lines(started, seen, now):
    """The line for a restart of the coordinator daemon (one `need` for an hour after the feed saw its start change) and the memory to keep for the next run:
    {started, was, changed_at}, all UTC ISO text or None. `started` is the daemon's start as a datetime and `seen` the last run's memory (the whole restart memory;
    this part is its `daemon` key). The first sight only sets the baseline."""
    stamp = now.astimezone(datetime.timezone.utc)
    old = seen.get("daemon") if isinstance(seen, dict) and isinstance(seen.get("daemon"), dict) else {}
    try:
        before = parse_ts(old["started"])
    except (KeyError, ValueError, TypeError, AttributeError):
        before = None
    changed = old.get("changed_at") if isinstance(old.get("changed_at"), str) else None
    kept = {"started": utc_iso(before if before and abs((started - before).total_seconds()) <= DAEMON_SAME_SECONDS else started),
            "was": old.get("was") if isinstance(old.get("was"), str) else None, "changed_at": changed}
    if before and abs((started - before).total_seconds()) > DAEMON_SAME_SECONDS:
        kept.update(was=utc_iso(before), changed_at=utc_iso(now))
    if not (kept["changed_at"] and stopped_recently(kept["changed_at"], now)):
        return [], kept
    at = parse_ts(kept["started"]).strftime("%H:%MZ")
    return [{"key": "host:restarts", "kind": "need", "ws": "Agent host", "time": stamp.strftime("%H:%M"), "title": f"The Coordinator daemon restarted at {at}",
             "detail": f"The daemon's process start changed since the feed last looked (it was {kept['was'] or 'not known'}, it is {kept['started']}). The feed reads it from the daemon's own "
                       "process and has no credential for the cluster, so this line cannot say why, and the page cannot show a pod that is not ready.",
             "tag": "seen", "source": f"The Coordinator daemon's process start, read {stamp.strftime('%H:%M')} UTC", "rev": "daemon-restart-" + kept["started"], "check": "failed"}], kept


def parse_pod(pod):
    """One pod record as the feed uses it: {name, phase, ready, reason, message, stopped_at, containers: {name: {restarts, ready, last}}}. `last` is how the container
    last stopped, as the cluster says ('Error, exit 75'), or ''. `stopped_at` is when the pod last stopped being ready, or ''. Raises ValueError for anything else."""
    try:
        status = pod["status"]
        conditions = status.get("conditions") or []
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
        stopped = next((str(c.get("lastTransitionTime") or "") for c in conditions if c.get("type") == "Ready" and c.get("status") != "True"), "")
        containers = {}
        for c in status.get("containerStatuses") or []:
            end = ((c.get("lastState") or {}).get("terminated")) or {}
            containers[c["name"]] = {"restarts": int(c["restartCount"]), "ready": bool(c.get("ready")),
                                     "last": ", ".join(x for x in (str(end.get("reason") or ""), f"exit {end['exitCode']}" if "exitCode" in end else "") if x)}
        return {"name": str(pod["metadata"]["name"]), "phase": str(status["phase"]), "ready": ready, "reason": str(status.get("reason") or ""),
                "message": re.sub(r"\s+", " ", str(status.get("message") or "")).strip(), "stopped_at": stopped, "containers": containers}
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise ValueError(f"the pod's answer is not a pod: {type(e).__name__}") from e


def pod_missing(account=SERVICE_ACCOUNT, env=None):
    """What this process lacks to read its own pod, as words ('no cluster address, no token'), or '' when it has all of it. A container of the pod can lack the token while
    its siblings have it: the agent host's coordinatord container is given none, on purpose."""
    env = os.environ if env is None else env
    lacks = []
    if not (env.get("KUBERNETES_SERVICE_HOST") and env.get("KUBERNETES_SERVICE_PORT")):
        lacks.append("no cluster address")
    if not os.path.exists(os.path.join(account, "token")):
        lacks.append("no token")
    if not env.get("HOSTNAME"):
        lacks.append("no HOSTNAME")
    return ", ".join(lacks)


def read_pod(account=SERVICE_ACCOUNT, env=None, override=None):
    """The agent host's own pod as the cluster reports it (see parse_pod), read with the pod's own service-account token, plus `failed`: the other pods of the same
    app that ended (an evicted pod stays in the cluster's record and is the only place the reason is kept). None when this is not a pod (no token or no cluster
    address). Raises OSError or ValueError when it is a pod and the cluster does not answer; a failure to list the other pods only leaves `failed` empty.
    `override` is a file holding the pod's JSON, or {"pod": ..., "others": [...]}, for tests and proof."""
    env = os.environ if env is None else env
    others = []
    if override:
        with open(override, encoding="utf-8") as f:
            pod = json.load(f)
        if "pod" in pod:
            pod, others = pod["pod"], pod.get("others") or []
    else:
        if pod_missing(account, env):
            return None
        host, port = env.get("KUBERNETES_SERVICE_HOST"), env.get("KUBERNETES_SERVICE_PORT")
        with open(os.path.join(account, "token"), encoding="ascii") as f:
            token = f.read().strip()
        with open(os.path.join(account, "namespace"), encoding="ascii") as f:
            namespace = f.read().strip()
        ctx = ssl.create_default_context(cafile=os.path.join(account, "ca.crt"))
        root = f"https://{host if ':' not in host else '[' + host + ']'}:{port}/api/v1/namespaces/{namespace}/pods"

        def get(url):
            with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + token}), timeout=POD_SECONDS, context=ctx) as r:
                return json.load(r)
        pod = get(f"{root}/{env['HOSTNAME']}")
        app = ((pod.get("metadata") or {}).get("labels") or {}).get("app")
        if isinstance(app, str) and re.match(r"^[\w.-]+$", app):
            try:
                others = get(f"{root}?labelSelector=app%3D{app}")["items"]
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                others = []
    mine = parse_pod(pod)
    failed = []
    for o in others if isinstance(others, list) else []:
        try:
            other = parse_pod(o)
        except ValueError:
            continue
        if other["name"] != mine["name"] and other["phase"] == "Failed":
            failed.append(other)
    return {**mine, "failed": failed}


def read_tmp(path="/tmp", seconds=TMP_SECONDS, limit=TMP_WARN_BYTES):
    """The disk /tmp's tree uses, in bytes, and whether the count is whole: (bytes, complete). The volume is not its own file system's only tenant, so the
    file system's own numbers (statvfs) are the node's, not the volume's, and the tree is walked. The walk stops at once when it is over `limit` (the answer is then
    'over', which is all that is asked) and after `seconds`; then it is not whole and the count is what was seen. Stays on the one file system, follows no links."""
    deadline = time.monotonic() + seconds
    try:
        device = os.stat(path).st_dev
    except OSError:
        return 0, False
    total, stack = 0, [path]
    while stack:
        if total > limit:
            return total, True
        if time.monotonic() > deadline:
            return total, False
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += st.st_blocks * 512
                    if e.is_dir(follow_symlinks=False) and st.st_dev == device:
                        stack.append(e.path)
        except OSError:
            continue
    return total, True


def stopped_recently(text, now):
    try:
        return (now - parse_ts(text)).total_seconds() <= RESTART_WINDOW_SECONDS
    except (ValueError, TypeError, AttributeError):
        return False


def pod_lines(pod, seen, now):
    """The lines for the pod (one red `need` for a pod that is not ready, one for a restart within the last hour) and the memory to keep for the next run: {pod name,
    containers: {name: {count, rose_at}}}. `seen` is that memory from the last run, or None. A restart is a container whose count rose since the last run, or another pod
    of the app that ended (an eviction) within the hour; the cluster's reason for each goes in the line's detail. The first sight of a pod, or of a replaced pod, only
    sets the baseline for the counts: the feed cannot know how many restarts came before it looked."""
    stamp = now.astimezone(datetime.timezone.utc)
    lines, kept = [], {"pod": pod["name"], "containers": {}}
    before = seen.get("containers") if isinstance(seen, dict) and seen.get("pod") == pod["name"] and isinstance(seen.get("containers"), dict) else None
    for name, c in sorted(pod["containers"].items()):
        old = before.get(name) if before is not None else None
        rose = old.get("rose_at") if isinstance(old, dict) and isinstance(old.get("rose_at"), str) else None
        if isinstance(old, dict) and isinstance(old.get("count"), int) and c["restarts"] > old["count"]:
            rose = utc_iso(now)
        kept["containers"][name] = {"count": c["restarts"], "rose_at": rose}
    source = f"The cluster's record of pod {pod['name']}, read {stamp.strftime('%H:%M')} UTC"
    if not pod["ready"] or pod["phase"] != "Running":
        off = sorted(n for n, c in pod["containers"].items() if not c["ready"])
        lines.append({"key": "host:pod", "kind": "need", "ws": "Agent host", "time": stamp.strftime("%H:%M"),
                      "title": "The agent host pod is not ready" + (f": {', '.join(off)} not ready" if off else f": {pod['phase']}"),
                      "detail": f"The cluster reports the pod as {pod['phase']} and not ready." + (f" Reason: {pod['reason']}. {pod['message']}".rstrip() if pod["reason"] else ""),
                      "tag": "seen", "source": source, "rev": stamp.strftime("pod-%Y%m%d%H"), "check": "failed"})
    recent = [(n, c["count"]) for n, c in kept["containers"].items() if c["rose_at"] and stopped_recently(c["rose_at"], now)]
    gone = [o for o in pod.get("failed") or [] if stopped_recently(o["stopped_at"], now)]
    if recent or gone:
        why = [f"Pod {o['name']} ended at {o['stopped_at'][11:16]} UTC: {o['reason'] or o['phase']}. {o['message']}".rstrip() for o in gone]
        why += [f"{n} last stopped: {pod['containers'][n]['last']}." for n, _ in recent if pod["containers"][n]["last"]]
        title = ("The agent host pod was " + (gone[0]["reason"].lower() or "stopped") + " and replaced" if gone else "The agent host restarted") \
            + ("; " if gone and recent else " " if recent else "") + ", ".join(f"{n} (restart {c} in all)" for n, c in recent)
        lines.append({"key": "host:restarts", "kind": "need", "ws": "Agent host", "time": stamp.strftime("%H:%M"), "title": title,
                      "detail": " ".join(why) or f"The restart count of a container rose within the last {RESTART_WINDOW_SECONDS // 60} minutes.", "tag": "seen", "source": source,
                      "rev": "restarts-" + ",".join(f"{n}{c}" for n, c in recent) + "".join("-" + o["name"] for o in gone), "check": "failed"})
    return lines, kept


def host_snapshot(entry, now, reader=read_host, pod_reader=None, seen=None, tmp_reader=None, tmp_limit=TMP_WARN_BYTES, daemon_reader=None, pod_lacks=None):
    """The built-in view of the host: one `need` line when the agent host is overloaded, one when its pod is not ready and one when a container restarted, else none.
    Returns (snapshot, the numbers it read, or None). The numbers carry `pod` (what the cluster said, or None) and `seen` (the restart memory to keep), and `pod_error`
    when the cluster could not be asked: the pod lines are then missing, not wrong, and the feed's log says why. `daemon_reader` gives the coordinator daemon's start (a
    datetime, or None when this process cannot see it); a start that changed since the last run is one `host:restarts` line for an hour, and needs no credential. `pod_lacks`
    says in words what the pod read lacked, for `pod_error`."""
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
    about_daemon = []
    if daemon_reader:
        started = daemon_reader()
        host["daemon_started"] = utc_iso(started) if started else None
        if started:
            about_daemon, kept = daemon_lines(started, seen, now)
            host["seen"] = {**(seen if isinstance(seen, dict) else {}), "daemon": kept}
    if tmp_reader:
        used, whole = tmp_reader()
        host.update(tmp_bytes=used, tmp_whole=whole)
        if used > tmp_limit:
            stamp = now.astimezone(datetime.timezone.utc)
            lines.append({"key": "host:tmp", "kind": "need", "ws": "Agent host", "time": stamp.strftime("%H:%M"),
                          "title": f"The agent host's /tmp is filling up: {used / 2**30:.1f} GiB of its {TMP_LIMIT_GIB} GiB limit",
                          "detail": f"Going over the limit evicts the pod and ends every session. This line shows above {tmp_limit / 2**30:g} GiB.", "tag": "seen",
                          "source": f"The disk use of /tmp, read {stamp.strftime('%H:%M')} UTC", "rev": stamp.strftime("tmp-%Y%m%d%H"), "check": "failed"})
    if pod_reader:
        try:
            pod = pod_reader()
        except (OSError, ValueError, http.client.HTTPException) as e:
            host["pod_error"] = type(e).__name__
        else:
            if not pod:
                host["pod_error"] = "not a pod" + (f" ({pod_lacks()})" if pod_lacks and pod_lacks() else "")
            else:
                more, kept = pod_lines(pod, seen, now)
                lines += more
                host["seen"] = {**kept, **({"daemon": host["seen"]["daemon"]} if isinstance(host["seen"], dict) and "daemon" in host["seen"] else {})}
                host["pod"] = {"ready": pod["ready"], "phase": pod["phase"], "restarts": {n: c["restarts"] for n, c in pod["containers"].items()},
                               **({"ended": [o["name"] for o in pod.get("failed") or []]} if pod.get("failed") else {})}
    lines += [l for l in about_daemon if all(x["key"] != l["key"] for x in lines)]  # one `host:restarts` line: the pod's, which knows the container and why, wins
    return {"view": entry["id"], "title": entry.get("title") or entry["id"], "read_at": utc_iso(now), "ok": True, "lines": lines}, host


def read_builtin(entry, now, proc="/proc", pod_reader=None, seen=None, tmp_reader=None, tmp_limit=TMP_WARN_BYTES, daemon_reader=None, pod_lacks=None):
    """A view this file reads itself: today only `host`. Returns (snapshot, the numbers it read or None)."""
    if entry["id"] == "host":
        return host_snapshot(entry, now, lambda: read_host(proc), pod_reader, seen, tmp_reader, tmp_limit, daemon_reader, pod_lacks)
    return failed(entry, "this program has no built-in view of that name", now), None

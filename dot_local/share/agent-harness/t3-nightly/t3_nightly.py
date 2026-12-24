#!/usr/bin/env python3
"""Every night: a new T3 and new agent programs on each listed machine, one machine at a time. No model. The guide is docs/t3-nightly.md.

    t3_nightly.py                   one tick (t3-nightly.timer starts it): does what is due now, else nothing
    python3 -I - there WHAT ...     the half that runs on the machine itself; the tick sends this file over standard input, so nothing is installed there

The first machine of the settings gets a new release first. The others get a version only when the first one ran it at the end of an earlier night and still runs it tonight.
The first failure stops the night. The row `t3-nightly` of schedule-approvals.yaml switches the job off, and each machine has its own switch in t3-nightly.json.
"Accepted" is no success: only the new version answering, with T3's own record of the update at `committed`, is. A request is sent once. When no answer comes, the job looks, and never sends again.
It never puts an old copy back and never ends an update that takes long.
"""
import base64
import contextlib
import datetime as dt
import fcntl
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path.home()
BASE = Path(os.environ.get("T3CODE_HOME") or HOME / ".t3")
PORT = int(os.environ.get("T3CODE_PORT") or 3773)
NO_WAY = "no way to reach it yet: T3's link offers no update request"   # the work computer; the one place that says so
TAGS = {"stable": "latest", "every": "nightly"}   # our word -> npm's tag, which is also the `channel` of T3's request
WAIT_S = 30 * 60        # past updates here were back after 4 to 15 minutes; after twice the longest the job reports and leaves T3 alone
LOOK_EVERY_S = 15
CALM_S = 10 * 60        # after joining the database file
PIECES = 200_000        # above this, T3's own copy of the file writes so much that cluster volumes lost their copy on this disk
FRESH_H = 24
TICK_S = 29 * 60        # a last tick may start this late
LOCK_S = 5 * 60         # so long it waits for the other job that works on these machines (it applies the dotfiles on the agent host)
MISE = {"antigravity": "antigravity-cli", "cursor": "cursor-agent", "claudeAgent": "claude", "codex": "codex"}   # T3's name -> mise's


class Skip(Exception):
    """Not tonight: nothing was changed."""


class Failed(Exception):
    """Stops the night."""


# --- on the machine itself -----------------------------------------------------------------------------------------------

class Refused(Exception):
    """T3 said no, or nothing was sent."""


def frame(stream):
    head = stream.read(2)
    if len(head) < 2:
        raise OSError("closed")
    size = head[1] & 127
    if size > 125:
        size = int.from_bytes(stream.read(2 if size == 126 else 8), "big")
    return head[0] & 128, head[0] & 15, stream.read(size)


def ask(tag, payload, right, seconds):
    """T3's answer to one request, sent the way its buttons send it. The login has one right, ends after 5 minutes and is never printed, stored or part of an error.
    Refused: nothing happened. OSError: it was sent, and no answer came."""
    try:
        active = json.loads((BASE / "runtime/service-state.json").read_text())["activeVersion"]
        login = subprocess.run([str(BASE / "runtime/versions" / active / "t3"), "auth", "session", "issue", "--base-dir", str(BASE), "--token-only", "--ttl", "5m", "--scope", right,
                                "--label", "t3-nightly"], capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        web = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
        web.request("POST", "/api/auth/websocket-ticket", headers={"Authorization": "Bearer " + login})
        ticket = urllib.request.quote(json.loads(web.getresponse().read())["ticket"], safe="")
        link = socket.create_connection(("127.0.0.1", PORT), timeout=20)
        stream = link.makefile("rb")
        link.sendall(("GET /ws?orchestrationProtocol=2&wsTicket=%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                      "Sec-WebSocket-Key: %s\r\n\r\n" % (ticket, PORT, base64.b64encode(os.urandom(16)).decode())).encode())
        if b" 101 " not in stream.readline():
            raise ValueError
        while stream.readline().strip():
            pass
    except Exception as error:
        raise Refused("T3 gave no login for this (%s)" % type(error).__name__) from None

    def say(message, kind=1):
        body, mask = message if isinstance(message, bytes) else json.dumps(message).encode(), os.urandom(4)
        size = bytes([128 | len(body)]) if len(body) < 126 else bytes([128 | 126]) + len(body).to_bytes(2, "big")
        link.sendall(bytes([128 | kind]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(body)))

    with link:
        end, text = time.monotonic() + seconds, b""
        say({"_tag": "Request", "id": "1", "tag": tag, "payload": payload, "headers": []})
        while time.monotonic() < end:
            link.settimeout(max(1, end - time.monotonic()))
            final, kind, part = frame(stream)
            if kind == 8:
                break
            if kind == 9:
                say(part, 10)
            if kind > 2:
                continue
            text += part
            if not final:
                continue
            messages, text = json.loads(text), b""
            for message in messages if isinstance(messages, list) else [messages]:
                if message["_tag"] == "Ping":
                    say({"_tag": "Pong"})
                if message["_tag"] in ("Exit", "Defect"):
                    done = message.get("exit") or {}
                    if done.get("_tag") == "Success":
                        return done.get("value")
                    raise Refused(re.search(r'"reason": "([^"]*)|$', json.dumps(done or message))[1] or json.dumps(done or message)[:300])
    raise OSError("no answer")


def there_look(since=None):
    """Read only: what runs, what T3's record of the last update says, and the chats that were there at `since` (now, when not given)."""
    out = {"at": since or time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()), "answers": None, "step": None, "command": None, "chats": None}
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/.well-known/t3/environment" % PORT, timeout=10) as reply:
            seen = json.load(reply)
        out.update(answers=seen["serverVersion"], step=seen.get("databaseMigration"))
    except (OSError, ValueError, KeyError):
        pass
    try:
        update = json.loads((BASE / "runtime/service-state.json").read_text()).get("update") or {}
        out.update({key: update.get(key) for key in ("status", "targetVersion", "reason")})
        own = re.fullmatch(r"#!/bin/sh\nexec '[^']*/versions/([^/']+)/t3' \"\$@\"\n", (HOME / ".local/bin/t3").read_text())   # T3's own form
        out["command"] = own and own[1]
    except (OSError, ValueError):
        pass
    try:
        file = BASE / "userdata/statev2.sqlite"
        out.update(bytes=file.stat().st_size, free=shutil.disk_usage(file).free)
        db, end, runs = sqlite3.connect("file:%s?mode=ro" % file, uri=True, timeout=5), time.monotonic() + 60, "orchestration_v2_projection_runs"
        db.execute("pragma query_only=1")
        db.set_progress_handler(lambda: time.monotonic() > end, 100_000)
        out["chats"] = db.execute("select count(*) from orchestration_v2_projection_threads where created_at <= ?", (out["at"],)).fetchone()[0]
        cut = {row[0] for row in db.execute("select run_id from %s where status in ('cancelled', 'interrupted') and requested_at <= ? and completed_at >= ?" % runs, 2 * (out["at"],))}
        again = {row[0] for row in db.execute("select json_extract(payload_json, '$.restartContinuationOfRunId') from %s where requested_at >= ?" % runs, (out["at"],))}
        out.update(cut=len(cut), continued=len(cut & again))
        db.close()
    except (OSError, sqlite3.Error):
        pass
    return out


def there_update(version, step):
    payload = {"targetVersion": version, "channel": TAGS["every" if "-" in version else "stable"], "targetDatabaseMigration": int(step)}
    try:
        ask("server.updateServer", payload, "environment:maintain", 600)
        return {"result": "accepted"}
    except Refused as error:
        return {"result": "refused", "why": str(error)}
    except (OSError, ValueError) as error:
        return {"result": "no answer", "why": str(error)}


def there_limits():
    """Can the check of what each thread may use still read this T3's database?"""
    script = HOME / ".local/share/agent-harness/hooks/caller_limits.py"
    if not script.exists():
        return {"limits": "not installed"}
    done = subprocess.run([sys.executable, "-I", str(script), "--check-record"], capture_output=True, text=True, timeout=120)
    return {"limits": "good"} if done.returncode == 0 else {"limits": "failed", "why": (done.stderr or done.stdout).strip()[-300:] or "exit %d" % done.returncode}


def by_t3(shown, row):
    try:
        after = ask("server.updateProvider", {"provider": shown["driver"], "instanceId": shown["instanceId"]}, "providers:manage", 900)
    except Refused as error:
        return row.update(result="failed", why=str(error))
    except (OSError, ValueError):
        return row.update(result="failed", why="T3 did not answer")
    new = next((p for p in after["providers"] if p["instanceId"] == shown["instanceId"]), {})
    state, row["after"] = new.get("updateState") or {}, new.get("installedVersion") or new.get("version")
    why = str(state.get("message"))[:300]
    if state.get("status") == "succeeded":
        row["result"] = "current" if why.startswith("Already up to date") else "updated"
    else:   # T3 waits 5 seconds for running agents, then leaves the program as it is
        row.update(result="left" if why.startswith("Active turns") else "failed", why=why)


def by_mise(tool, row):
    def mise(*args, seconds=60):
        return subprocess.run(["mise", *args, tool], capture_output=True, text=True, timeout=seconds, cwd=HOME, stdin=subprocess.DEVNULL)
    try:
        row["before"] = mise("current").stdout.strip()
        if not row["before"]:
            return row.update(result="failed", why="neither T3 nor mise can update it here")
        done = mise("upgrade", seconds=900)
        row["after"] = mise("current").stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as error:
        return row.update(result="failed", why="mise: %s" % type(error).__name__)
    if done.returncode:
        return row.update(result="failed", why="mise upgrade: %s" % (done.stderr.strip()[-300:] or "exit %d" % done.returncode))
    row["result"] = "updated" if row["after"] != row["before"] else "current"


def there_programs():
    """One row per installed agent program. T3's saved view says who can update it. It may be days old, so T3 is asked every night; it looks for itself and answers "Already up to date"."""
    settings = json.loads((BASE / "userdata/settings.json").read_text())
    shown = [json.loads(path.read_text()) for path in sorted((BASE / "caches").glob("*.json"))]   # T3 leaves the files of removed accounts there
    shown = [p for p in shown if p.get("enabled") and p.get("installed") and (p["instanceId"] in settings.get("providerInstances", {}) or p["instanceId"] == p["driver"])]
    rows, seen = [], set()
    for p in sorted(shown, key=lambda p: p["instanceId"] != p["driver"]):   # T3's own entry first, then further accounts
        verdict = p.get("versionAdvisory") or {}
        installation = (p["driver"], verdict.get("updateCommand") if verdict.get("canUpdate") else None)
        if installation in seen:
            continue
        seen.add(installation)
        rows.append({"program": p["driver"], "by": "t3" if verdict.get("canUpdate") else "mise", "before": p.get("version")})
        if verdict.get("canUpdate"):
            by_t3(p, rows[-1])
        elif p["driver"] in MISE:
            by_mise(MISE[p["driver"]], rows[-1])
        else:
            rows[-1].update(result="failed", why="T3 cannot update it, and the job knows no other way")
    return rows


# --- rules: no file, no program ------------------------------------------------------------------------------------------

def switched_on(text, host):
    """The approval row says yes for this host. Anything it cannot read is no."""
    row = re.search(r"^  t3-nightly:\n((?:    .*\n?)+)", text, re.M)
    hosts = row and re.search(r"^    hosts: \[(.*)\]", row[1], re.M)
    return bool(hosts and host in re.split(r",\s*", hosts[1]) and re.search(r"^    enabled: true\s*$", row[1], re.M) and re.search(r'^    approved_at: "\d{4}-\d\d-\d\d"', row[1], re.M))


def order(version):
    base, _, build = version.partition("-")
    return [int(n) for n in base.split(".")], not build, [int(n) for n in re.findall(r"\d+", build)]


def results(lines, machine):
    return [line for line in lines if line["machine"] == machine and line["result"] != "sent"]


def unfinished(lines, machine):
    """The line of a request after which the job itself was ended, so nobody saw how it went."""
    last = next((line for line in reversed(lines) if line["machine"] == machine), None)
    return last if last and last["result"] == "sent" else None


def proven(lines, first, night):
    """The version the first machine runs tonight and ran at the end of an earlier night, or None."""
    mine = results(lines, first)
    now = next((line.get("before") for line in mine if line["night"] == night), None)
    return now if any(line["night"] < night and line.get("after") == now and line["result"] != "failed" for line in mine) else None


def why_not(release, have, step, lines):
    """None when a machine with version `have` and database step `step` should get this release."""
    version, its_step = release["version"], (release.get("t3code") or {}).get("databaseMigration")
    if order(version) <= order(have):
        return "no newer release than %s" % have
    if version in {line.get(key) for line in lines for key in ("bad", "went_back") if line["result"] != "sent"}:
        return "%s failed on a machine before, so it is not tried again" % version
    if its_step is None or its_step < step:
        return "%s has an older database (step %s, here %s)" % (version, its_step, step)


def hours_since(stamp, now):
    return (now - dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() / 3600


def unsafe(lists, here, now):
    """Why the data in the cluster is not safe enough now, or None. A copy on this computer does not count, because an update may cost it."""
    volumes, copies = lists["volumes"], {}
    for item in lists["replicas"]:
        if item["spec"].get("nodeID") != here and item["status"].get("currentState") == "running" and item["spec"].get("healthyAt") and not item["spec"].get("failedAt"):
            copies[item["spec"]["volumeName"]] = True
    if not volumes:
        return "the cluster shows no volumes"

    def named(text, bad):
        names = [(v["status"].get("kubernetesStatus") or {}).get("pvcName") or v["metadata"]["name"] for v in volumes if bad(v)]
        return names and "%s: %s" % (text, ", ".join(names[:5]))
    return (named("not every copy of a volume is whole", lambda v: v["status"].get("robustness") != "healthy")
            or named("no whole copy on a second machine", lambda v: v["metadata"]["name"] not in copies)
            or named("no backup in the last %d hours" % FRESH_H, lambda v: not v["status"].get("lastBackupAt") or hours_since(v["status"]["lastBackupAt"], now) > FRESH_H)
            or any(n["spec"].get("unschedulable") or not any(c["type"] == "Ready" and c["status"] == "True" for c in n["status"]["conditions"]) for n in lists["nodes"])
            and "a machine of the cluster is not ready"
            or any(job["status"].get("active") for job in lists["jobs"]) and "a volume backup runs"
            or any(p["status"].get("phase") == "Running" and any(c["name"] == "dind" for c in p["spec"]["containers"] + p["spec"].get("initContainers", [])) for p in lists["pods"])
            and "a container build runs in the cluster" or None)


def copied_at(log):
    """When the last good backup of this computer ended that holds a good copy of T3's database, or None."""
    good, ended = set(), None
    for row in map(json.loads, log.splitlines()):
        if row.get("event") == "step" and row.get("name") == "sqlite-t3" and row.get("code") == 0:
            good.add(row["run"])
        if row.get("event") == "success" and row["run"] in good:
            ended = row["ts"]
    return ended


def state_of(seen, version, chats):
    """good, back, missing, or what is still to come."""
    if seen.get("targetVersion") == version and seen.get("status") in ("rolled-back", "failed") and seen["answers"]:
        return "back"
    if seen.get("answers") != version or seen.get("status") != "committed" or seen.get("targetVersion") != version:
        return "T3 answers with %s, and its record of the update says %s" % (seen.get("answers"), seen.get("status"))
    if seen["chats"] is None or seen["command"] != version:
        return "the chats cannot be counted" if seen["chats"] is None else "the `t3` command is not the new one"
    return "missing" if seen["chats"] < chats else "good"


# --- this computer: files, the cluster, messages -------------------------------------------------------------------------

def run(*command, seconds=60, text=None):
    return subprocess.run(command, input=text, capture_output=True, text=True, timeout=seconds, **({} if text is not None else {"stdin": subprocess.DEVNULL}))


class World:
    host = os.uname().nodename.split(".")[0].lower()
    state = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state")
    log = state / "agent-ops/t3-nightly.jsonl"
    unsent = state / "agent-ops/t3-nightly.unsent"
    lockfile = state / "agent-ops/t3-nightly.lock"
    backup = HOME / ".local/share/mac-backup/mac_backup.py"
    door = None   # the ssh command that reaches the cluster

    def now(self):
        return dt.datetime.now(dt.timezone.utc)

    def sleep(self, seconds):
        time.sleep(seconds)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def write(self, line):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log, "a") as handle:
            handle.write(json.dumps(line) + "\n")

    def tell(self, text=""):
        """One message to the Coordinator's thread. One that cannot be sent (this computer's own T3 may be away) waits for the next tick."""
        text = "\n\n".join(filter(None, [self.unsent.read_text() if self.unsent.exists() else "", text]))
        if text:
            sys.path.insert(0, str(HOME / ".local/share/agent-harness/hooks"))
            from check_files_watch import send
            self.unsent.write_text(text)
            error = send(HOME, text)
            print("t3-nightly: message %s" % (error or "sent"))
            if not error:
                self.unsent.unlink()

    @contextlib.contextmanager
    def lock(self):
        self.lockfile.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lockfile, "a") as handle:
            for left in range(LOCK_S, -1, -10):
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not left:
                        raise Skip("another job holds %s" % self.lockfile.name) from None
                    self.sleep(10)
            yield

    def compare(self, command):
        """(exit code, its line) of the command that compares this computer with the agent host."""
        try:
            done = run(*map(os.path.expanduser, shlex.split(command)), seconds=600)
            return done.returncode, (done.stdout or done.stderr).strip()[-2000:]
        except (OSError, subprocess.TimeoutExpired) as error:
            return 2, "%s: %s" % (command, type(error).__name__)

    def release(self, name):
        with urllib.request.urlopen("https://registry.npmjs.org/t3/" + name, timeout=30) as reply:
            return json.load(reply)

    def kubectl(self, *args, seconds=60, text=None):
        """The way of kgate: its hosts and its key, and the first host that answers."""
        for host in [] if self.door else re.split(r"[\s,]+", (HOME / ".config/kgate/host").read_text().strip()):
            door = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30", "-i", str(HOME / ".ssh/homelab"), host]
            if run(*door, "true", seconds=30).returncode == 0:
                self.door = door
                break
        if not self.door:
            raise Skip("the cluster does not answer")
        return run(*self.door, "sudo kubectl --kubeconfig /etc/kubernetes/admin.conf " + shlex.join(args), seconds=seconds, text=text)

    def call(self, row, what, *args, seconds=150):
        """What `there WHAT` says on that machine. None: no answer came back."""
        command = ["python3", "-I", "-", "there", what, *map(str, args)]
        try:
            if row["reach"] == "here":
                done = run(*command, seconds=seconds, text=Path(__file__).read_text())
            elif row["reach"] == "pod":
                done = self.kubectl("-n", row["name"], "exec", "-i", "deploy/" + row.get("deploy", row["name"]), "-c", "t3", "--", *command, seconds=seconds, text=Path(__file__).read_text())
            else:
                raise Skip(NO_WAY)
            return json.loads(done.stdout.splitlines()[-1])
        except (subprocess.TimeoutExpired, IndexError, ValueError):
            return None

    def unsafe(self, row):
        kinds = {"volumes": "longhorn-system volumes.longhorn.io", "replicas": "longhorn-system replicas.longhorn.io", "jobs": "longhorn-system jobs", "pods": "kgate pods", "nodes": "default nodes"}
        try:
            lists = {kind: json.loads(self.kubectl("get", "-o", "json", "-n", *where.split()).stdout)["items"] for kind, where in kinds.items()}
        except (subprocess.TimeoutExpired, ValueError):
            return "the cluster does not answer"
        if row["reach"] == "here":
            if run("systemctl", "--user", "is-active", "--quiet", "mac-backup.service").returncode == 0:
                return "the backup of this computer runs"
            log = self.state / "mac-backup/log.jsonl"
            ended = log.exists() and copied_at(log.read_text())
            if not ended or hours_since(ended, self.now()) > FRESH_H:
                return "no good backup copy of T3's database in the last %d hours" % FRESH_H
        return unsafe(lists, self.host, self.now())

    def pieces(self):
        return int(run("filefrag", str(BASE / "userdata/statev2.sqlite"), seconds=900).stdout.rsplit(":", 1)[1].split()[0])

    def join(self):
        """Why the database file could not be joined, or None."""
        if "join" not in run("python3", str(self.backup), "--help").stdout:
            return "mac_backup.py has no `join` yet"
        done = run("python3", str(self.backup), "join", seconds=2 * 3600)
        return done.returncode and "joining it stopped: %s" % (done.stderr or done.stdout).strip()[-200:] or None


# --- one night -----------------------------------------------------------------------------------------------------------

def not_ready(world, row, seen):
    """Why this machine cannot get a new T3 now, or None."""
    if seen.get("status") == "pending":
        return "an update is already under way"
    if not seen["command"]:
        return "the `t3` command is not in T3's own form"
    if not seen.get("bytes") or seen["free"] < 2 * seen["bytes"]:   # T3's copy of its database, and as much again for the steps
        return "not enough free room for a copy of T3's database"
    if row["reach"] == "here" and world.pieces() >= PIECES:
        why = world.join()
        if why:
            return "T3's database file lies in more than %d pieces, and %s" % (PIECES, why)
        world.sleep(CALM_S)
        return world.unsafe(row) or (world.pieces() >= PIECES and "T3's database file still lies in too many pieces after joining") or None


def bring_home(world, row, line, since):
    """Wait until the new version runs and is whole. It only looks."""
    begun, away = world.now(), world.now()
    while True:
        seen = world.call(row, "look", since) or {}
        if seen.get("answers") == line["before"]:
            away = world.now()
        state = state_of(seen, line["wanted"], line["chats_before"])
        line.update(after=seen.get("answers"), chats_after=seen.get("chats"))
        if state in ("good", "missing") and "minutes_away" not in line:
            line["minutes_away"] = round((world.now() - away).total_seconds() / 60, 1)
        if state == "good":
            break
        if state == "back":
            raise Failed("%s went back to %s by itself (%s)" % (line["wanted"], line["before"], seen.get("reason")))
        if state == "missing":
            raise Failed("chats are missing after the update: %d before, %d now" % (line["chats_before"], seen["chats"]))
        if (world.now() - begun).total_seconds() >= WAIT_S:
            raise Failed("%s is not back after %d minutes: %s. T3 was left alone" % (line["wanted"], WAIT_S // 60, state))
        world.sleep(LOOK_EVERY_S)
    limits = world.call(row, "limits") or {"limits": "failed", "why": "no answer"}
    line["limits_check"] = limits["limits"]
    if limits["limits"] == "failed":
        raise Failed("the check of what each thread may use cannot read the new T3's database: %s" % limits["why"])


def new_t3(world, row, line, lines, channel, first, last):
    """Bring a new T3 to this machine, if there is one for it. Fills the line. Returns the time of the request, or None when nothing was sent."""
    if row["name"] == first:
        release = world.release(TAGS[channel])
    else:
        version = proven(lines, first, line["night"])
        if not version or channel == "stable" and "-" in version:
            return line.update(why="%s has not run a new release since an earlier night" % first)
        release = world.release(version)
    why = why_not(release, line["before"], line["step"], [*lines, line])
    if why:
        return line.update(why=why)
    line["wanted"] = release["version"]
    seen = world.call(row, "look") or {}
    why = not_ready(world, row, seen) if seen.get("answers") else "T3 does not answer"
    if why and not last:
        raise Skip(why)
    if why:
        return line.update(result="skipped", why=why)   # the agent programs still get their turn
    seen = world.call(row, "look") or {}   # joining may have taken an hour
    if seen.get("chats") is None:
        raise Skip("the chats cannot be counted")
    line.update(chats_before=seen["chats"], bad=release["version"])   # bad until it has shown the opposite
    world.write({**line, "result": "sent", "since": seen["at"]})
    answer = world.call(row, "update", release["version"], release["t3code"]["databaseMigration"], seconds=700) or {"result": "no answer"}
    if answer["result"] == "refused":
        del line["bad"]   # nothing was changed
        raise Failed("T3 refused the update to %s: %s" % (release["version"], answer["why"]))
    bring_home(world, row, line, seen["at"])
    return seen["at"]


def visit(world, row, line, lines, channel, first, last):
    """One machine, one night. Fills the line."""
    sent = unfinished(lines, row["name"])
    if sent:   # look, never send again
        since = sent["since"]
        line.update({key: sent[key] for key in ("before", "step", "wanted", "chats_before", "bad")})
        bring_home(world, row, line, since)
    else:
        seen = world.call(row, "look")
        if not seen or not seen["answers"]:
            raise Skip("T3 does not answer" if seen else "not reachable")
        line.update(before=seen["answers"], after=seen["answers"], step=seen["step"])
        if seen.get("status") == "rolled-back":
            line["went_back"] = seen["targetVersion"]
        why = world.unsafe(row)
        if why:
            raise Skip(why)
        since = new_t3(world, row, line, lines, channel, first, last)
    line.pop("bad", None)
    line["programs"] = world.call(row, "programs", seconds=5400) or [{"program": "all", "result": "failed", "why": "no answer"}]
    line["programs_left"] = sum(program["result"] == "left" for program in line["programs"])
    if since:
        seen = world.call(row, "look", since) or {}
        line.update({key: seen.get(key) for key in ("cut", "continued")})


def machines_due(world, settings, night, said):
    """Do what is due. A machine waits for every machine before it in the list. True when nothing more comes tonight."""
    for row in settings["machines"]:
        lines = world.lines()
        done = next((line for line in results(lines, row["name"]) if line["night"] == night), None)
        if done and done["result"] == "failed":
            return True
        if done or not row["on"]:
            continue
        times = [dt.datetime.fromisoformat("%sT%s:00+00:00" % (night, at)) for at in row["at"]]
        if world.now() < times[0]:
            return False
        last = world.now() >= times[-1]
        line = {"night": night, "utc": world.now().strftime("%Y-%m-%dT%H:%M:%SZ"), "machine": row["name"], "result": "done"}
        try:
            if (world.now() - times[-1]).total_seconds() > TICK_S and not unfinished(lines, row["name"]):
                raise Skip("the job did not run at its time")
            with world.lock():
                visit(world, row, line, lines, settings["channel"], settings["machines"][0]["name"], last)
        except Skip as why:
            if not last:
                print("t3-nightly: %s: not yet: %s" % (row["name"], why))
                return False
            line.update(result="skipped", why=str(why))
        except Exception as error:
            line.update(result="failed", why=str(error) if isinstance(error, Failed) else "the job broke: %s: %s" % (type(error).__name__, error))
        world.write(line)
        print("t3-nightly: %s: %s: %s" % (row["name"], line["result"], line.get("why") or line["after"]))
        said += to_tell(line, [*lines, line])
        if line["result"] == "failed":
            return True
    return True


def to_tell(line, lines):
    """What the Coordinator should know: a failure, or three skipped nights in a row. Else the log is enough."""
    said, mine = [], results(lines, line["machine"])
    skipped = next((n for n, old in enumerate(reversed(mine)) if old["result"] != "skipped"), len(mine))
    if line["result"] == "failed":
        said.append("The nightly update stopped at %s: %s. Nothing more is updated tonight, on any machine." % (line["machine"], line["why"]))
    elif skipped and skipped % 3 == 0:
        said.append("The nightly update has skipped %s for %d nights in a row. Last reason: %s." % (line["machine"], skipped, line["why"]))
    return said + ["%s could not be updated on %s: %s." % (p["program"], line["machine"], p["why"]) for p in line.get("programs", []) if p["result"] == "failed"]


def tick(world, settings):
    said, night = [], world.now().strftime("%Y-%m-%d")
    over, command = machines_due(world, settings, night, said), settings["compare_command"]
    if over and command and not any(line["night"] == night for line in results(world.lines(), "compare")):
        code, text = world.compare(command)
        world.write({"night": night, "utc": world.now().strftime("%Y-%m-%dT%H:%M:%SZ"), "machine": "compare", "result": {0: "equal", 1: "different"}.get(code, "could not read"), "said": text})
        if code:
            said.append("This computer and the agent host %s: %s" % ("differ" if code == 1 else "could not be compared", text[:500]))
    if said:   # one message for all of it
        world.tell("%s\nLog: ~/.local/state/agent-ops/t3-nightly.jsonl" % "\n".join(said))


def main(argv):
    if argv[:1] == ["there"]:
        print(json.dumps({"look": there_look, "update": there_update, "limits": there_limits, "programs": there_programs}[argv[1]](*argv[2:])))
        return
    world, config = World(), HOME / ".config/agent-harness"
    if not switched_on((config / "schedule-approvals.yaml").read_text(), world.host):
        return print("t3-nightly: off (its row in schedule-approvals.yaml)")
    world.tell()
    try:
        tick(world, json.loads((config / "t3-nightly.json").read_text()))
    except Exception as error:
        world.tell("The nightly update job broke: %s: %s. See: journalctl --user -u t3-nightly" % (type(error).__name__, error))
        raise


if __name__ == "__main__":
    main(sys.argv[1:])

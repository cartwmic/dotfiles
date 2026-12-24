#!/usr/bin/env python3
"""One run a night (t3-nightly.timer): each machine of t3-nightly.json updates T3 to its newest build, then its agent programs, one machine after the other. No model.

For a machine it checks that no backup runs and that every cluster volume has a whole copy elsewhere, sends the request of T3's own Update button once, and waits until T3 answers on the
new version with its own record at `committed`. T3 makes the copy and goes back by itself. The first failure stops the night and is told to the Coordinator. Guide: docs/t3-nightly.md.

    python3 -I - there look|update VERSION|programs     the half that runs on the machine itself; this file is sent to it over standard input
"""
import base64
import datetime as dt
import fcntl
import functools
import http.client
import importlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path.home()
BASE = Path(os.environ.get("T3CODE_HOME") or HOME / ".t3")
PORT = int(os.environ.get("T3CODE_PORT") or 3773)
LOGS = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "agent-ops"
WAIT_S = 30 * 60   # past updates here took 4 to 15 minutes
TELL_S = 23 * 3600   # a message still waiting then stays for the next night, which must begin
BACKUP_S = 3600   # how long a night waits for a backup to end
CHECKS = 60        # one every 3 seconds, for T3's view of the programs
RUN = os.urandom(4).hex()   # one night
SAID = []   # why the first try to send a message failed
MISE = {"antigravity": "antigravity-cli", "cursor": "cursor-agent"}   # the programs T3 cannot update, and mise's names for them


class Failed(Exception):
    pass


# --- on the machine itself -----------------------------------------------------------------------------------------------

def ask(tag, payload, right, seconds):
    """T3's answer to one request, sent once, the way its buttons send it. The login has one right, ends after 5 minutes, and is never printed or stored.
    Failed: T3 said no, or nothing was sent. OSError: it was sent, and no answer came."""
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
        raise Failed("T3 gave no login (%s)" % type(error).__name__) from None   # the text of the error could hold it

    def send(body, kind=1):
        mask, size = os.urandom(4), bytes([128 | len(body)]) if len(body) < 126 else bytes([254]) + len(body).to_bytes(2, "big")
        link.sendall(bytes([128 | kind]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(body)))

    end, text = time.monotonic() + seconds, b""
    send(json.dumps({"_tag": "Request", "id": "1", "tag": tag, "payload": payload, "headers": []}).encode())
    while True:
        link.settimeout(max(0.1, end - time.monotonic()))
        head = stream.read(2)
        if len(head) < 2 or head[0] & 15 == 8:
            raise OSError("the link ended")
        size = head[1] & 127
        part = stream.read(size if size < 126 else int.from_bytes(stream.read(2 if size == 126 else 8), "big"))
        if head[0] & 15 == 9:
            send(part, 10)
        if head[0] & 15 > 2:
            continue
        text += part
        if head[0] < 128:   # more of it follows
            continue
        messages, text = json.loads(text), b""
        for message in messages if isinstance(messages, list) else [messages]:
            if message["_tag"] == "Ping":
                send(b'{"_tag":"Pong"}')
            if message["_tag"] in ("Exit", "Defect"):
                done = message.get("exit") or message
                if done["_tag"] == "Success":
                    return done.get("value")
                raise Failed(re.search(r'"reason": "([^"]*)|$', json.dumps(done))[1] or json.dumps(done)[:300])


def look():
    """The version that answers, and T3's own record of its last update."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/.well-known/t3/environment" % PORT, timeout=10) as reply:
            answers = json.load(reply)["serverVersion"]
    except (OSError, ValueError):
        answers = None
    return {"answers": answers, **(json.loads((BASE / "runtime/service-state.json").read_text()).get("update") or {})}


def update(version):
    try:
        ask("server.updateServer", {"targetVersion": version}, "environment:maintain", 600)
    except Failed as error:
        return {"refused": str(error)}
    except (OSError, ValueError):   # the restart may cut the link: only a look can tell
        pass
    return {}


def by_t3(shown):
    answer = ask("server.updateProvider", {"provider": shown["driver"], "instanceId": shown["instanceId"]}, "providers:manage", 900)
    new = next(p for p in answer["providers"] if p["instanceId"] == shown["instanceId"])
    state = new["updateState"]
    if state["status"] != "succeeded":
        busy = state["message"].startswith("Active turns")   # agents use it: T3 leaves it as it is
        return {"result": "left" if busy else "failed", "why": state["message"][:300]}
    return {"result": "done", "after": new.get("installedVersion") or new.get("version")}


def by_mise(tool):
    def mise(*words):
        done = subprocess.run(["mise", *words], capture_output=True, text=True, timeout=900, cwd=HOME, stdin=subprocess.DEVNULL)
        if done.returncode:
            raise Failed("mise %s: %s" % (" ".join(words), done.stderr.strip()[-300:]))
        return done.stdout.strip()

    folder = os.path.dirname(os.path.realpath(mise("where", tool))) + "/"   # with its older versions: mise deletes the one it replaces
    for process in Path("/proc").glob("[0-9]*/exe"):
        try:
            if os.readlink(process).startswith(folder):
                return {"result": "left", "why": "in use"}
        except OSError:   # it has ended, or belongs to somebody else
            pass
    mise("upgrade", tool)
    return {"result": "done", "after": mise("current", tool)}


def programs(sleep=time.sleep):
    """One row per installed program, not per account. T3's saved view says who can update it; whether there is something new, T3 and mise find out themselves."""
    accounts = json.loads((BASE / "userdata/settings.json").read_text()).get("providerInstances", {})
    for left in reversed(range(CHECKS)):   # after a start T3 saves a program first without its verdict, and adds that a little later
        shown = [json.loads(path.read_text()) for path in (BASE / "caches").glob("*.json")]
        shown = [p for p in shown if p.get("enabled") and p.get("installed") and (p["instanceId"] in accounts or p["instanceId"] == p["driver"])]   # removed accounts leave their file there
        if not left or all(p.get("versionAdvisory") or p["driver"] in MISE for p in shown):
            break
        sleep(3)
    rows = {}
    for p in sorted(shown, key=lambda p: (p["instanceId"] != p["driver"], p["instanceId"])):
        verdict, name = p.get("versionAdvisory") or {}, p["driver"]
        key = (name, verdict.get("updateCommand"))
        if key in rows:
            continue
        rows[key] = {"program": name, "before": p.get("version")}
        try:
            if not verdict.get("canUpdate") and name not in MISE:
                raise Failed("T3 cannot update it, and the job knows no other way")
            rows[key].update(by_t3(p) if verdict.get("canUpdate") else by_mise(MISE[name]))
        except Exception as error:
            rows[key].update(result="failed", why=str(error) if isinstance(error, Failed) else "no answer (%s)" % type(error).__name__)
    return list(rows.values())


# --- on this computer ----------------------------------------------------------------------------------------------------

def run(*command, seconds=60, text=""):
    return subprocess.run(command, input=text, capture_output=True, text=True, timeout=seconds)


def borrow(script, name):
    """A function of another script under ~/.local/share."""
    path = HOME / ".local/share" / script
    sys.path.insert(0, str(path.parent))
    return getattr(importlib.import_module(path.stem), name)


def number(version):
    return [int(n) for n in re.findall(r"\d+", version)]


def reason(jobs, volumes, replicas, here, backup):
    """Why no machine may be updated now, or None: a backup runs, or a volume has no whole copy on a machine other than this computer, whose copy an update may cost.
    `backup` is systemd's word for this computer's backup. It is "activating" for the whole run, because the unit is a oneshot."""
    if backup not in ("inactive", "failed") or any(job["status"].get("active") for job in jobs):
        return "a backup runs"
    unused = {v["metadata"]["name"] for v in volumes if v["status"].get("state") == "detached"}   # no app has it open, so its copies do not run; one that failed is still marked
    whole = {r["spec"]["volumeName"] for r in replicas
             if r["spec"].get("nodeID") != here and r["status"].get("currentState") in (("running", "stopped") if r["spec"]["volumeName"] in unused else ("running",))
             and r["spec"].get("healthyAt") and not r["spec"].get("failedAt") and not r["metadata"].get("deletionTimestamp")}
    names = [(v["status"].get("kubernetesStatus") or {}).get("pvcName") or v["metadata"]["name"] for v in volumes if v["metadata"]["name"] not in whole]
    return "no whole copy on another machine: " + ", ".join(names[:5]) if names or not volumes else None


class World:
    """What the night reaches outside itself."""
    host = os.uname().nodename.split(".")[0]
    now, sleep = staticmethod(time.time), staticmethod(time.sleep)
    began = time.time()

    def kubectl(self, *args, **more):
        """The road of kgate: its hosts, in their order, and its key."""
        for host in re.split(r"[\s,]+", (HOME / ".config/kgate/host").read_text().strip()):
            ssh = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30", "-i", str(HOME / ".ssh/homelab"), host]
            if run(*ssh, "true").returncode == 0:
                return run(*ssh, "sudo kubectl --kubeconfig /etc/kubernetes/admin.conf " + shlex.join(args), **more).stdout
        return ""

    def call(self, row, *what, seconds=60):
        """What the other half says on that machine, or None."""
        if "login" in row:   # a desktop app far away
            command, text = ["node", str(Path(__file__).with_name("t3_far.mjs")), what[0], row["login"], *what[1:]], ""
        else:
            command, text = ["python3", "-I", "-", "there", *what], Path(__file__).read_text()
        try:
            said = self.kubectl("-n", row["name"], "exec", "-i", row["pod"], "-c", "t3", "--", *command, seconds=seconds, text=text) if "pod" in row else run(*command, seconds=seconds, text=text).stdout
            return json.loads(said)
        except (subprocess.TimeoutExpired, ValueError):
            return None

    @functools.cached_property
    def at_its_hour(self):
        """Whether this night began at the hour of the timer; asked once a night. systemd starts the job at once when an install moves the hour to one that has passed today:
        then the timer's file is newer than its hour. An hour is allowed for a computer that was asleep."""
        timer = run("systemctl", "--user", "show", "--property=TimersCalendar", "--value", "t3-nightly.timer").stdout
        hour = re.search(r"OnCalendar=\*-\*-\* (\d\d):(\d\d):\d\d( UTC)? ;", timer)
        if not hour:
            raise Failed("the checks could not run, because the timer names no daily hour")
        began = (time.gmtime if hour[3] else time.localtime)(self.began)
        late = (began.tm_hour * 60 + began.tm_min - int(hour[1]) * 60 - int(hour[2])) % 1440
        return late < 60 and (HOME / ".config/systemd/user/t3-nightly.timer").stat().st_mtime < self.began // 60 * 60 - late * 60

    def not_now(self):
        if not self.at_its_hour:
            return "it was not started at the timer's hour"
        try:
            found = tuple(json.loads(self.kubectl("-n", "longhorn-system", "get", kind, "-o", "json"))["items"] for kind in ("jobs", "volumes.longhorn.io", "replicas.longhorn.io"))
        except (subprocess.TimeoutExpired, ValueError):
            raise Failed("the checks could not run, because the cluster does not answer") from None
        return reason(*found, self.host, run("systemctl", "--user", "show", "--property=ActiveState", "--value", "mac-backup.service").stdout.strip())

    def newest(self):
        with urllib.request.urlopen("https://registry.npmjs.org/t3/nightly", timeout=30) as reply:
            return json.load(reply)["version"]

    def tell(self, text):
        """Why T3 did not take it, or None. One try."""
        return borrow("agent-harness/hooks/check_files_watch.py", "send")(HOME, text)


def asleep(seen):
    """Whether t3_far.mjs itself says that the machine does not answer. No word from it is a fault here."""
    return seen.get("answers", "") is None


def visit(world, row, newest, line):
    """One machine. Fills its log line."""
    seen, app = world.call(row, "look") or {}, "login" in row   # a desktop app keeps no record, may install a newer build still, and sleeps with its machine
    line["before"] = line["after"] = seen.get("answers")
    if not line["before"]:
        if app and asleep(seen):
            return line.update(result="skipped", why="it does not answer")
        raise Failed(seen.get("failed") or ("the look at it ended without a word" if app else "T3 does not answer"))
    if number(newest) > number(line["before"]):
        begun = away = world.now()
        said = world.call(row, "update", newest, seconds=1800 if app else 700) or {}
        if said.get("lost"):   # before the install, so nothing was installed
            if asleep(world.call(row, "look") or {}):
                return line.update(result="skipped", why="it stopped answering before the install")
            raise Failed("%s was not installed: %s" % (newest, said["lost"]))
        if said.get("refused"):
            raise Failed("T3 refused the update to %s: %s" % (newest, said["refused"]))
        if app:   # the download took its own time
            begun = away = world.now()
        earlier, seen = seen.get("id"), {}
        while number(seen.get("answers") or "") < number(newest) if app else (seen.get("answers"), seen.get("status")) != (newest, "committed"):   # "accepted" is no success; from here on the job only looks
            line["after"] = seen.get("answers")
            if seen.get("answers") and seen.get("id") != earlier and seen.get("status") in ("rolled-back", "failed"):
                raise Failed("%s went back to %s by itself (%s)" % (newest, seen["answers"], seen.get("reason")))
            if world.now() - begun > WAIT_S:
                raise Failed("%s is not there after %d minutes. T3 was left alone" % (newest, WAIT_S // 60))
            world.sleep(60 if app else 15)   # each look at an app reads its login
            seen = world.call(row, "look") or {}
            away = world.now() if seen.get("answers") == line["before"] else away
        line.update(after=seen["answers"], minutes_away=round((world.now() - away) / 60, 1))
    if not app:   # its login has no right to
        line["programs"] = world.call(row, "programs", seconds=3600) or [{"program": "every program", "result": "failed", "why": "no answer"}]


def entry(world, machine, **more):
    return {"run": RUN, "utc": dt.datetime.fromtimestamp(world.now(), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "machine": machine, **more}


def night(world, machines):
    """All machines, one after the other. What the Coordinator has to know, or nothing."""
    begun, told, newest, date = world.now(), [], None, dt.datetime.fromtimestamp(world.now(), dt.timezone.utc).strftime("%-d %B %Y")   # it may be read a day later
    for row in [row for row in machines if row["on"]]:
        line = entry(world, row["name"], result="done")
        try:
            while (why := world.not_now()) == "a backup runs" and world.now() - begun < BACKUP_S:
                world.sleep(60)
            if why:
                line.update(result="skipped", why=why)
            else:
                newest = newest or world.newest()
                visit(world, row, newest, line)
        except Exception as error:
            line.update(result="failed", why=str(error) if isinstance(error, Failed) else "%s: %s" % (type(error).__name__, error))
            told.append("It stopped at %s: %s. Nothing more was updated that night." % (row["name"], line["why"]))
        told += ["%s could not be updated on %s: %s." % (p["program"], row["name"], p["why"]) for p in line.get("programs", []) if p["result"] == "failed"]
        log(line)
        if line["result"] != "done":
            break
    return "\n".join(["The nightly update of %s:" % date, *told, "Log: ~/.local/state/agent-ops/t3-nightly.jsonl"]) if told else None


def deliver(world):
    """One try to tell what lies in the file; why it failed, or None. The file goes only when T3 has the message, so it outlives a restart of this computer."""
    unsent = LOGS / "t3-nightly.unsent"
    try:
        error = world.tell(unsent.read_text()) if unsent.exists() else None
        if not error:
            unsent.unlink(missing_ok=True)
    except Exception as broken:   # nothing about a message may stop a night
        error = "%s: %s" % (type(broken).__name__, broken)
    if error and not SAID:   # once a run
        SAID.append(error)
        print("t3-nightly: T3 did not take the message (%s); it waits in %s" % (error, unsent), flush=True)
    return error


def log(line):
    with open(LOGS / "t3-nightly.jsonl", "a") as handle:
        handle.write(json.dumps(line) + "\n")
    print(json.dumps(line))


def main(argv, world=None):
    if argv[:1] == ["there"]:
        return print(json.dumps({"look": look, "update": update, "programs": programs}[argv[1]](*argv[2:])))
    world, config = world or World(), HOME / ".config/agent-harness"
    LOGS.mkdir(parents=True, exist_ok=True)
    begun = world.now()
    deliver(world)   # what an earlier night could not tell; it never holds up this one
    if (config / "t3-nightly.off").exists():
        return print("t3-nightly: off (%s is there)" % (config / "t3-nightly.off"))
    approved, why = borrow("plane-sync/plane_sync_gate.py", "approval")((config / "schedule-approvals.yaml").read_text(), world.host, "t3-nightly")
    if not approved:
        return print("t3-nightly: off (its row in schedule-approvals.yaml: %s)" % why)
    with open(LOGS / "t3-nightly.lock", "a") as lock:   # shared with the job that applies the dotfiles on the agent host
        for left in reversed(range(5)):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not left:
                    return log(entry(world, "all", result="skipped", why="another job holds t3-nightly.lock"))
                world.sleep(60)
        told = night(world, json.loads((config / "t3-nightly.json").read_text())["machines"])
        if told:
            with open(LOGS / "t3-nightly.unsent", "a") as unsent:   # behind what still waits there
                unsent.write(told + "\n\n")
    while error := deliver(world):   # without the lock: this computer's own T3 may be the one that is down
        if world.now() - begun > TELL_S:
            sys.exit("t3-nightly: T3 did not take the message (%s); it stays in %s" % (error, LOGS / "t3-nightly.unsent"))
        world.sleep(60)


if __name__ == "__main__":
    main(sys.argv[1:])

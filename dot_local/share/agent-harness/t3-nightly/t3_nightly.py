#!/usr/bin/env python3
"""One run a night (t3-nightly.timer): each machine of t3-nightly.json updates T3 to its newest build, then its agent programs, one machine after the other. No model.

For a machine it checks that no backup runs and that every cluster volume has a whole copy elsewhere, renews T3's launcher when it is older than T3, sends the request of T3's own Update button once, and waits until T3 answers on the
new version with its own record at `committed`. T3 makes the copy and goes back by itself. The first failure stops the night and is told to the Coordinator; only a machine whose launcher
is too old for the new build is left out, and told, and the others go on. Guide: docs/t3-nightly.md.

    python3 -I - there look|renew|copy|update VERSION|install TOKEN|programs     the half that runs on the machine itself; this file is sent to it over standard input
    t3_nightly.py mac                                   the same night on the work computer, for its own T3 and then its settings (local.t3-nightly.plist)
"""
import base64
import contextlib
import datetime as dt
import fcntl
import functools
import http.client
import importlib
import json
import os
import re
import shlex
import shutil
import signal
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
LOGS = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "agent-ops"
LOOKS = 120        # one every 15 seconds: 30 minutes. Past updates here took 4 to 15. Not the clock: a Mac that sleeps makes no looks
ROOM = 5 * 10 ** 9   # stays free beside the copy, for the app's own download too
TELL_S = 23 * 3600   # a message still waiting then stays for the next night, which must begin
CHECKS = 60        # one every 3 seconds, for T3's view of the programs
RUN = os.urandom(4).hex()   # one night
SAID = []   # why the first try to send a message failed
MISE = {"antigravity": "antigravity-cli", "cursor": "cursor-agent"}   # the programs T3 cannot update, and mise's names for them


class Failed(Exception):
    pass


class LeftOut(Failed):
    """T3 refused because of the launcher it runs under there, before it changed anything."""


# --- on the machine itself -----------------------------------------------------------------------------------------------

def service():
    """T3's own record of its background service. The desktop app has none."""
    path = BASE / "runtime/service-state.json"
    return json.loads(path.read_text()) if path.exists() else {}


def port():
    """Where T3 listens. The desktop app may take another port when it opens again."""
    try:
        return json.loads((BASE / "userdata/server-runtime.json").read_text())["port"]
    except (OSError, ValueError, KeyError):
        return PORT


def ask(tag, payload, right, seconds):
    """T3's answer to one request, sent once, the way its buttons send it. The login has one right and is never printed or stored. It lasts a minute longer than the wait,
    because T3 ends the link with it.
    Failed: T3 said no, or nothing was sent. OSError: it was sent, and no answer came."""
    try:
        active, at = service().get("activeVersion"), port()
        login = subprocess.run([str(BASE / "runtime/versions" / active / "t3") if active else "t3", "auth", "session", "issue", "--base-dir", str(BASE), "--token-only", "--ttl", "%dm" % ((seconds + 119) // 60), "--scope", right,
                                "--label", "t3-nightly"], capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        web = http.client.HTTPConnection("127.0.0.1", at, timeout=20)
        web.request("POST", "/api/auth/websocket-ticket", headers={"Authorization": "Bearer " + login})
        ticket = urllib.request.quote(json.loads(web.getresponse().read())["ticket"], safe="")
        link = socket.create_connection(("127.0.0.1", at), timeout=20)
        stream = link.makefile("rb")
        link.sendall(("GET /ws?orchestrationProtocol=2&wsTicket=%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                      "Sec-WebSocket-Key: %s\r\n\r\n" % (ticket, at, base64.b64encode(os.urandom(16)).decode())).encode())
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


def launcher():
    """T3's service launcher that runs here: its process, its version and when it started. The desktop app has none."""
    for path in Path("/proc").glob("[0-9]*"):
        try:
            words = (path / "cmdline").read_bytes().decode().split("\0")
            if "__service-launcher" in words[1:2] and Path(words[0]).parent.parent == BASE / "runtime/versions":
                return {"pid": int(path.name), "version": Path(words[0]).parent.name, "since": (path / "stat").read_text().rsplit(")", 1)[1].split()[19]}
        except (OSError, ValueError):   # it ended meanwhile
            pass
    return {}


def renew():
    """T3's own update leaves the launcher that runs. When it ends, systemd or the cluster starts the one of the version T3 has noted, as after every restart."""
    os.kill(launcher()["pid"], signal.SIGTERM)
    return {}


def look():
    """The version that answers, the launcher it runs under, and T3's own record of its last update."""
    try:
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # a Mac would ask its proxy for this address too
        with direct.open("http://127.0.0.1:%d/.well-known/t3/environment" % port(), timeout=10) as reply:
            answers = json.load(reply)["serverVersion"]
    except (OSError, ValueError):
        answers = None
    return {"answers": answers, "launcher": launcher(), **(service().get("update") or {})}


def copy():
    """One good copy of the chats, before the desktop app installs: T3 makes none there. In one step, so that T3 may write meanwhile. The last copy goes only when the new one is whole."""
    chats, folder = BASE / "userdata/statev2.sqlite", HOME / "t3-copy"
    os.umask(0o077)
    folder.mkdir(exist_ok=True)
    folder.chmod(0o700)
    new = folder / "new.sqlite"
    new.unlink(missing_ok=True)
    try:
        size = sum(path.stat().st_size for path in chats.parent.glob("statev2.sqlite*"))
        if shutil.disk_usage(folder).free < size + ROOM:
            return {"failed": "not enough room"}
        with contextlib.closing(sqlite3.connect(chats.as_uri() + "?mode=ro", uri=True)) as source, contextlib.closing(sqlite3.connect(new)) as target:
            source.backup(target)
            said = target.execute("pragma quick_check").fetchone()[0]
        if said != "ok":
            return {"failed": said}
        new.replace(folder / chats.name)
        return {"failed": None}
    except (OSError, sqlite3.Error) as error:
        return {"failed": "%s: %s" % (type(error).__name__, error)}
    finally:
        new.unlink(missing_ok=True)


def sent(tag, payload, seconds):
    """T3's answer to an update request, why it refused, or nothing: a restart may cut the link, and then only a look can tell."""
    try:
        return ask(tag, payload, "environment:maintain", seconds) or {}
    except Failed as error:
        return {"refused": str(error)}
    except (OSError, ValueError):
        return {}


def update(version):
    return sent("server.updateServer", {"targetVersion": version}, 600 if service() else 21 * 60)   # T3 gives the desktop app 20 minutes for its download


def install(token):
    """The desktop app has the build, and installs it when it is asked. After two minutes T3 calls a slow install failed; the job stops listening before that."""
    return sent("server.commitDesktopUpdate", {"requestId": token}, 90)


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


def at_home(command):
    """Whether a program lies in the user's own home folder, links followed. T3's update command tells the place: its path, or npm's folder. Two commands
    name none but have a known one: mise's folder, and the only file for which T3 offers `agy update`. Not sure is no."""
    words = shlex.split(command)
    if words[:2] == ["mise", "upgrade"] and len(words) == 3:
        places = [HOME / ".local/share/mise/installs" / words[2] / "latest"]
    elif words == ["agy", "update"]:
        places = [HOME / ".local/bin/agy"]
    else:
        places = [Path(word) for word in words if word.startswith("/")]
    return bool(places) and all(place.exists() and place.resolve().is_relative_to(HOME.resolve()) for place in places)


def by_desktop(shown, verdict):
    """On the work computer only T3 updates programs, and none that the employer may have installed. What is left alone is in the log, without a message."""
    if not verdict.get("canUpdate"):
        return {"result": "left", "why": "T3 does not say that it can update it"}
    command = verdict.get("updateCommand")   # none: T3 downloaded this copy itself, and replaces it without a command
    if command is not None and not at_home(command):
        return {"result": "left", "why": "not seen in the home folder, so perhaps the employer's"}
    return by_t3(shown)


def programs(sleep=time.sleep):
    """One row per installed program, not per account. T3's saved view says who can update it; whether there is something new, T3 and mise find out themselves."""
    settings = BASE / "userdata/settings.json"
    accounts = json.loads(settings.read_text()).get("providerInstances", {}) if settings.exists() else {}   # the desktop app may have none yet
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
            if not service():
                rows[key].update(by_desktop(p, verdict))
                continue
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
    closed = {v["metadata"]["name"] for v in volumes if v["status"].get("state") in ("detached", "attaching", "detaching")}   # its app is off or just restarts, so its copies need not run; one that failed is still marked
    whole = {r["spec"]["volumeName"] for r in replicas
             if r["spec"].get("nodeID") != here and r["status"].get("currentState") in (("running", "stopped", "starting", "stopping") if r["spec"]["volumeName"] in closed else ("running",))
             and r["spec"].get("healthyAt") and not r["spec"].get("failedAt") and not r["metadata"].get("deletionTimestamp")}
    names = [(v["status"].get("kubernetesStatus") or {}).get("pvcName") or v["metadata"]["name"] for v in volumes if v["metadata"]["name"] not in whole]
    return "no whole copy on another machine: " + ", ".join(names[:5]) if names or not volumes else None


class World:
    """What the night reaches outside itself."""
    host = os.uname().nodename.split(".")[0]
    now, sleep = staticmethod(time.time), staticmethod(time.sleep)
    began = time.time()

    def release_jobs(self):
        check = borrow("agent-harness/t3-nightly/release_jobs.py", "open_jobs")
        return check(HOME / ".local/share/chezmoi/scripts/ci-tool-pins.txt", run, HOME)

    def kubectl(self, *args, **more):
        """The road of kgate: its hosts, in their order, and its key."""
        for host in re.split(r"[\s,]+", (HOME / ".config/kgate/host").read_text().strip()):
            ssh = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30", "-i", str(HOME / ".ssh/homelab"), host]
            if run(*ssh, "true").returncode == 0:
                return run(*ssh, "sudo kubectl --kubeconfig /etc/kubernetes/admin.conf " + shlex.join(args), **more).stdout
        return ""

    def call(self, row, *what, seconds=60):
        """What the other half says on that machine, or None."""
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
        hour = re.search(r"OnCalendar=\*-\*-\* (\d\d):(\d\d):\d\d ;", timer)
        if not hour:
            raise Failed("the checks could not run, because the timer names no daily hour in local time")
        began = time.localtime(self.began)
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

    def approved(self, config):
        return borrow("plane-sync/plane_sync_gate.py", "approval")((config / "schedule-approvals.yaml").read_text(), self.host, "t3-nightly")

    def machines(self, config):
        return json.loads((config / "t3-nightly.json").read_text())["machines"]

    def notice(self, text):
        pass

    def tell(self, text):
        """Why T3 did not take it, or None. One try."""
        return borrow("agent-harness/tell_coordinator.py", "send")(HOME, text)

    def patience(self):
        return TELL_S


class Mac(World):
    """The work computer. launchd starts a missed night when the Mac wakes, so the job looks at the clock."""
    def not_now(self):
        at = time.localtime(self.now())
        return None if at.tm_hour == 3 else "it is not between 03:00 and 04:00"

    def stay_awake(self):
        """The Mac does not doze off during the updates. Two hours at most, because the job may wait all day to tell a failure. Nothing waits for this program."""
        with contextlib.suppress(OSError):   # without it the look at the clock still protects the working day
            return subprocess.Popen(["caffeinate", "-i", "-t", "7200", "-w", str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def too_late(self):
        """The Mac may have slept during the copy or the download. T3 does not restart in the working day."""
        return "it was 05:00 or later before the install" if time.localtime(self.now()).tm_hour >= 5 else None

    def approved(self, config):
        return True, None   # schedule-approvals.yaml is on the personal machines only

    def machines(self, config):
        return [{"name": "work-computer", "on": True, "app": True}]

    def notice(self, text):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            run("osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "T3 update"', "-e", "end run", text)

    def patience(self):
        """Until 01:30: launchd starts no night while this one still runs."""
        at = time.localtime(self.now())
        return (25 * 60 + 30 - at.tm_hour * 60 - at.tm_min) % (24 * 60) * 60


def fresh(world, row, line, old):
    """The launcher of the T3 that runs, so that no new build finds it too old. Every night the same way, not only when T3 refuses."""
    began, seen = world.now(), {}
    world.call(row, "renew")   # on a cluster machine this ends the container, and the link with it
    for _ in range(LOOKS):
        world.sleep(15)
        seen = world.call(row, "look") or {}
        line["after"] = seen.get("answers")
        if seen.get("answers") and seen.get("launcher") not in (None, {}, old):
            line.update(launcher=seen["launcher"]["version"], launcher_minutes=round((world.now() - began) / 60, 1))
            return seen
    raise Failed("T3 does not answer under a new launcher %d minutes after its restart. T3 was left alone" % (LOOKS // 4) if not seen.get("answers") else "the launcher did not restart. T3 was left alone")


def visit(world, row, newest, line):
    """One machine. Fills its log line."""
    seen, app = world.call(row, "look") or {}, "app" in row   # the desktop app: it keeps no record, and may install a newer build still
    line["before"] = line["after"] = seen.get("answers")
    if not line["before"]:
        if app and seen:
            return line.update(result="skipped", why="T3 is not open")
        raise Failed("T3 does not answer")
    if app:
        world.stay_awake()
    if number(newest) > number(line["before"]):
        if app:   # before the request: its download is ready for five minutes only
            wrong = (world.call(row, "copy", seconds=3600) or {"failed": "no answer"})["failed"]
            if wrong:
                raise Failed("there is no good copy of the chats (%s), so T3 was not updated" % wrong)
        old = seen.get("launcher") or {}
        if old and number(old["version"]) < number(line["before"]):
            seen = fresh(world, row, line, old)
        away = world.now()
        said = world.call(row, "update", newest, seconds=24 * 60 if app else 700) or {}
        why = world.too_late() if app else None
        if why:   # whatever T3 said: after a sleep its answer may be missing
            return line.update(result="skipped", why=why)
        if app and "refused" not in said:   # that was only the download
            if "desktopUpdateToken" not in said:
                raise Failed("T3 did not say that %s is ready to install" % newest)
            away = world.now()
            said = world.call(row, "install", said["desktopUpdateToken"], seconds=4 * 60) or {}
        refused = said.get("refused")
        if refused and app and re.search("already up to date|found no build of", refused):   # npm has a build before the app is offered it: T3 is as new as it can be, and its programs are next
            line.update(result="skipped", why=refused)
        elif refused:
            raise (LeftOut if re.search("service launcher cannot update safely|still runs an old launcher|service launcher speaks protocol", refused) else Failed)("T3 refused the update to %s: %s" % (newest, refused))   # T3's own words
        else:
            earlier, seen, looks = seen.get("id"), {}, 0
            while number(seen.get("answers") or "") < number(newest) if app else (seen.get("answers"), seen.get("status")) != (newest, "committed"):   # "accepted" is no success; from here on the job only looks
                line["after"] = seen.get("answers")
                if seen.get("answers") and seen.get("id") != earlier and seen.get("status") in ("rolled-back", "failed"):
                    raise Failed("%s went back to %s by itself (%s)" % (newest, seen["answers"], seen.get("reason")))
                if looks == LOOKS:
                    raise Failed("%s is not there after %d minutes. T3 was left alone" % (newest, LOOKS // 4))
                looks += 1
                world.sleep(15)
                seen = world.call(row, "look") or {}
                away = world.now() if seen.get("answers") == line["before"] else away
            line.update(after=seen["answers"], minutes_away=round((world.now() - away) / 60, 1))
    if row.get("programs", True):
        line["programs"] = world.call(row, "programs", seconds=3600) or [{"program": "every program", "result": "failed", "why": "no answer"}]


def entry(world, machine, **more):
    return {"run": RUN, "utc": dt.datetime.fromtimestamp(world.now(), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "machine": machine, **more}


def last_held_files():
    held = []
    with contextlib.suppress(OSError):
        with open(LOGS / "t3-nightly.jsonl", errors="replace") as history:
            for row in history:
                with contextlib.suppress(json.JSONDecodeError):
                    line = json.loads(row)
                    if isinstance(line, dict) and line.get("machine") == "files" and "held" in line:
                        held = line["held"]
    return held


def update_files():
    """`dotfiles-update` as an agent there runs it, in a login shell: its exit code, its output, and the line it wrote in its own log."""
    own = HOME / ".local/state/dotfiles-update/log.jsonl"
    before = own.stat().st_size if own.exists() else 0
    update = subprocess.run(["zsh", "-lc", "dotfiles-update"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    said = update.stdout
    print(said, flush=True)
    wrote = own.read_bytes()[before:].decode(errors="replace").splitlines() if own.exists() else []
    return update.returncode, said, json.loads(wrote[-1]) if wrote else {}


def files(world, config):
    """The normal update of our set-up. It leaves a file that was changed there alone. The same files are told once, not every night; a failure is told each night."""
    line, began = entry(world, "files", result="done"), world.now()
    off = config / "dotfiles-nightly.off"
    if off.exists() or not 3 <= time.localtime(began).tm_hour < 5:
        return log({**line, "result": "skipped", "why": "%s is there" % off if off.exists() else "it is not between 03:00 and 05:00"})
    try:
        code, said, done = update_files()
        failed = [script["name"] for script in done.get("scripts", []) if script["exit"] != 0]
        line.update(before=done.get("source_was"), after=done.get("source_now"), applied=len(done.get("applied", [])), scripts=[script["name"] for script in done.get("scripts", [])])
        if "held" in done:
            line["held"] = sorted(row["path"] for row in done["held"])
        if line.get("held"):
            line["result"] = "held"
        if code != 0 and not (code == 3 and line.get("held")):
            raise Failed(": ".join([done["error"], *failed]) if done.get("error") else (said.strip().splitlines() or ["no answer"])[-1][:300])
    except Exception as error:
        line.update(result="failed", why=str(error) if isinstance(error, Failed) else "%s: %s" % (type(error).__name__, error))
    line["minutes"] = round((world.now() - began) / 60, 1)
    log(line)
    return line


def work_notice(line, previous):
    messages = []
    held = line.get("held", previous)
    if held and held != previous:
        messages.append("These files were changed on this computer, so the nightly update of our set-up left them as they are: %s. The installation steps wait until each one is settled. That is the owner's decision: "
                        "ask, and then run `dotfiles-update --take-source PATH` (it saves the copy here first)." % ", ".join(held))
    if line.get("result") == "failed":
        messages.append("The nightly update of our set-up failed: %s. It is tried again the next night. Whole output: ~/Library/Logs/t3-nightly.log" % line["why"])
    return messages


def google_job_known():
    """(when the newest finished Google job on this computer started, whether a hook knew its chat), or None when there is none. The pace check writes a line naming every job as it starts.
    Measured on 30 December 2026: 570 of 570 jobs named before T3's update of that day, 0 of 78 after it. A single hook that cannot find its chat is told sooner, on every machine, by caller_limits.py."""
    record, rows = BASE / "userdata/statev2.sqlite", HOME / ".local/state/pace-check/log.jsonl"
    if not record.exists():
        return None
    with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % record, uri=True, timeout=10)) as db:
        job = db.execute("SELECT thread_id, requested_at FROM orchestration_v2_projection_runs WHERE provider_instance_id = 'antigravity' AND thread_id LIKE 'workflow:%' AND status = 'completed' "
                         "ORDER BY completed_at DESC LIMIT 1").fetchone()
    if not job:
        return None
    lines = rows.read_text(encoding="utf-8", errors="replace").splitlines() if rows.exists() else []
    seen = (json.loads(line) for line in lines if '"%s"' % job[0] in line)
    return job[1], any(row.get("action") == "hook" and row.get("thread") == job[0] and row["utc"][:19] >= job[1][:19] for row in seen)


def night(world, machines, work_config=None):
    """All machines, one after the other. What the Coordinator has to know, or nothing."""
    told, newest, date = [], None, dt.datetime.fromtimestamp(world.now(), dt.timezone.utc).strftime("%-d %B %Y")   # it may be read a day later
    try:
        job = google_job_known() if work_config is None else None
        if job:
            log(entry(world, "google-hooks", result="known" if job[1] else "unknown", job=job[0]))
        if job and not job[1]:
            told.append("The checks on Google did not know the chat of its last job (%s), so they may not work there. See \"Hooks and their chat\" in ~/.local/share/agent-harness/README.md." % job[0])
    except Exception as error:   # it never holds up an update
        why = "%s: %s" % (type(error).__name__, error)
        log(entry(world, "google-hooks", result="failed", why=why))
        told.append("The check that Google hooks know their chat did not run: %s." % why)
    for row in [row for row in machines if row["on"]]:
        line = entry(world, row["name"], result="done")
        try:
            why = world.not_now()
            if why:
                line.update(result="skipped", why=why)
            else:
                newest = newest or world.newest()
                visit(world, row, newest, line)
        except LeftOut as error:
            line.update(result="left out", why=str(error))
            told.append("%s was left out: %s The night went on with the others." % (row["name"], line["why"]))
        except Exception as error:
            line.update(result="failed", why=str(error) if isinstance(error, Failed) else "%s: %s" % (type(error).__name__, error))
            told.append("It stopped at %s: %s.%s" % (row["name"], line["why"], "" if work_config else " Nothing more was updated that night."))
        told += ["%s could not be updated on %s: %s." % (p["program"], row["name"], p["why"]) for p in line.get("programs", []) if p["result"] == "failed"]
        log(line)
        if line["result"] not in ("done", "left out"):
            break
    if work_config is not None:
        previous = last_held_files()
        result = files(world, work_config)
        if result:
            told.extend(work_notice(result, previous))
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


def start_mac_session():
    """Keep the whole night, including delivery retries, alive when a new plist unloads its launchd job."""
    child = os.fork()
    if child:
        status = os.waitpid(child, 0)[1]
        sys.exit(os.waitstatus_to_exitcode(status))
    os.setsid()


def main(argv, world=None):
    if argv[:1] == ["there"]:
        return print(json.dumps({"look": look, "renew": renew, "copy": copy, "update": update, "install": install, "programs": programs}[argv[1]](*argv[2:])))
    world, config = world or (Mac() if argv == ["mac"] else World()), HOME / ".config/agent-harness"
    LOGS.mkdir(parents=True, exist_ok=True)
    until = world.now() + world.patience()
    deliver(world)   # what an earlier night could not tell; it never holds up this one
    if (config / "t3-nightly.off").exists():
        return print("t3-nightly: off (%s is there)" % (config / "t3-nightly.off"))
    approved, why = world.approved(config)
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
        told = night(world, world.machines(config), config if argv == ["mac"] else None)
        if not argv:
            try:
                jobs = world.release_jobs()
                for job in jobs:
                    log(entry(world, "releases", result="opened", item=job))
            except Exception as error:
                release_error = f"Release check failed ({type(error).__name__}). It will retry next night."
                log(entry(world, "releases", result="failed", why=release_error))
        if told:
            with open(LOGS / "t3-nightly.unsent", "a") as unsent:   # behind what still waits there
                unsent.write(told + "\n\n")
            world.notice(told)
    while error := deliver(world):   # without the lock: this computer's own T3 may be the one that is down
        if world.now() > until:
            sys.exit("t3-nightly: T3 did not take the message (%s); it stays in %s" % (error, LOGS / "t3-nightly.unsent"))
        world.sleep(60)


if __name__ == "__main__":
    if sys.argv[1:] == ["mac"]:
        start_mac_session()
    main(sys.argv[1:])

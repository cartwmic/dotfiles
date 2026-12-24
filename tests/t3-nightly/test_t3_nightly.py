"""The nightly update of T3 and the agent programs (docs/t3-nightly.md).

The nights run with stand-in machines. The requests go to a stand-in T3 that speaks T3's own protocol on a free port, started the way the job starts them: the script over standard input.
No test reaches a real T3, npm or cluster.

    python3 -m unittest discover -s tests/t3-nightly
"""
import base64
import contextlib
import fcntl
import hashlib
import http.server
import importlib.util
import io
import json
import os
import select
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/share/agent-harness/t3-nightly/t3_nightly.py"
CONFIG = "dot_config/private_agent-harness/"
OLD, NEW = "0.1.18-nightly.20261223.6701", "0.1.18-nightly.20261224.6720"
LOGIN, TICKET = "login-that-must-stay-secret", "ticket-that-must-stay-secret"
HOUR, CODE = "hour-that-must-stay-secret", "code-that-must-stay-secret"
HERE = os.uname().nodename.split(".")[0]
ROW = '  t3-nightly:\n    enabled: true\n    hosts: [%s]\n    approved_by: x\n    approved_at: "2026-12-24"\n  other:\n    enabled: true\n' % HERE
OFF = ".config/agent-harness/t3-nightly.off"
FOUR = ["agent-host", "homelab-steward", "spotify-steward", "omarchy"]   # the machines that are on as delivered


class Case(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="t3-nightly-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        spec = importlib.util.spec_from_file_location("t3_nightly", SCRIPT)
        self.job = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.job)
        self.job.HOME, self.job.BASE, self.job.LOGS = self.home, self.home / ".t3", self.home / ".local/state/agent-ops"
        self.job.PORT = 1   # no mistake in a test reaches a real T3
        for script in ("plane-sync/plane_sync_gate.py", "agent-harness/hooks/check_files_watch.py"):   # the two it borrows from
            copy = self.home / ".local/share" / script
            copy.parent.mkdir(parents=True)
            shutil.copy(ROOT / "dot_local/share" / script, copy)
        config = self.home / ".config/agent-harness"
        config.mkdir(parents=True)
        (config / "schedule-approvals.yaml").write_text(ROW)
        machines = json.loads((ROOT / CONFIG / "t3-nightly.json").read_text())["machines"]
        (config / "t3-nightly.json").write_text(json.dumps({"machines": [{**row, "on": True} for row in machines]}))
        self.names = [row["name"] for row in machines]


    def put(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def live_here(self):
        """This home, and the programs in its bin before the real ones, for what a test calls directly."""
        before = dict(os.environ)
        self.addCleanup(os.environ.update, before)
        self.addCleanup(os.environ.clear)
        for name in ("XDG_STATE_HOME", "AGENT_COORDINATOR_THREAD_ID"):
            os.environ.pop(name, None)
        os.environ.update(HOME=str(self.home), PATH="%s:%s" % (self.home / "bin", before["PATH"]))


class Nights(Case):
    """`after` says what an update does on a machine: good, never comes back, goes back, or refused."""

    def night(self, after=None, versions=None, why=None, programs=None, takes=lambda now: None, begins=0.0):
        after, clock, self.asked, self.told, self.slept = after or {}, [begins], [], [], []
        self.clock = clock
        self.versions = {**dict.fromkeys(self.names, OLD), **(versions or {})}
        records, case = {name: {"id": "earlier", "status": "committed"} for name in self.names}, self

        class World(self.job.World):
            now = staticmethod(lambda: clock[0])

            def sleep(self, seconds):
                clock[0] += seconds
                case.slept.append(seconds)

            def not_now(self):
                return why(len(case.asked), clock[0]) if why else None

            def newest(self):
                return NEW

            def tell(self, text):
                error = takes(clock[0])
                if not error:
                    case.told.append(text)
                return error

            def call(self, row, what, *args, seconds=0):
                name, how = row["name"], after.get(row["name"], "good")
                if what == "programs":
                    assert "login" not in row
                    return programs or [{"program": "claudeAgent", "result": "done"}]
                if what == "update":
                    case.asked.append((name, *args))
                    if how == "refused":
                        return {"refused": "no room"}
                    records[name] = {"id": "ours", "status": "pending", "until": clock[0] + 240}
                    return {}
                record = records[name]
                if record["status"] == "pending" and clock[0] >= record["until"] and how != "never comes back":
                    record["status"] = "rolled-back" if how == "goes back" else "committed"
                    case.versions[name] = OLD if how == "goes back" else NEW
                return {"answers": None if record["status"] == "pending" else case.versions[name], **record}
        self.job.main([], World())
        log = self.home / ".local/state/agent-ops/t3-nightly.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_a_new_build_reaches_every_machine_in_order_the_same_night(self):
        lines = self.night()
        self.assertEqual(self.asked, [(name, NEW) for name in ("agent-host", "homelab-steward", "spotify-steward", "omarchy", "work-computer")])
        self.assertEqual([(line["result"], line["before"], line["after"], line["minutes_away"]) for line in lines], [("done", OLD, NEW, 4.0)] * 5)
        self.assertEqual(self.told, [])

    def test_an_agent_host_that_does_not_come_back_stops_the_night_and_is_told(self):
        lines = self.night({"agent-host": "never comes back"})
        self.assertEqual((self.asked, [line["result"] for line in lines]), ([("agent-host", NEW)], ["failed"]))   # accepted is no success, and it is sent once
        self.assertEqual(len(self.told), 1)
        self.assertIn("stopped at agent-host: %s is not there after 30 minutes" % NEW, self.told[0])
        self.assertFalse((self.job.LOGS / "t3-nightly.unsent").exists())

    def test_a_message_that_cannot_be_sent_never_holds_up_an_update(self):
        unsent = self.job.LOGS / "t3-nightly.unsent"
        self.put(unsent, "from the night before\n")
        def broken(now):
            raise ImportError("no sender")
        for takes, why in ((lambda now: "no such thread", "no such thread"), (broken, "ImportError: no sender")):
            with self.assertRaisesRegex(SystemExit, "T3 did not take the message .%s.; it stays in " % why):
                self.night(takes=takes)
            self.assertEqual([name for name, _ in self.asked], self.names)
        self.assertEqual(unsent.read_text(), "from the night before\n")
        self.assertTrue(23 * 3600 < self.clock[0] < 24 * 3600 - 60)   # the next night begins

    def test_the_messages_of_two_nights_both_arrive_and_say_which_night(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()) as journal:
            self.night({"agent-host": "refused"}, takes=lambda now: "T3 is down")
        self.assertEqual(journal.getvalue().count("T3 did not take the message (T3 is down); it waits in"), 1)
        self.night({"agent-host": "refused"}, begins=86400.0, takes=lambda now: None if now > 86400 + 5 * 3600 else "T3 is down")
        self.assertEqual(self.told[0].count("It stopped at agent-host: T3 refused the update"), 2)
        self.assertLess(self.told[0].index("The nightly update of 1 January 1970:"), self.told[0].index("The nightly update of 2 January 1970:"))
        self.assertEqual((len(self.told), (self.job.LOGS / "t3-nightly.unsent").exists()), (1, False))

    def test_a_run_that_is_ended_while_it_tells_leaves_the_message(self):
        def ended(now):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.night({"agent-host": "refused"}, takes=ended)
        self.assertIn("T3 refused the update", (self.job.LOGS / "t3-nightly.unsent").read_text())

    def test_going_back_by_itself_and_a_refusal_are_failures(self):
        for how, why in (("goes back", "%s went back to %s by itself" % (NEW, OLD)), ("refused", "T3 refused the update to %s: no room" % NEW)):
            with self.subTest(how):
                self.setUp()
                line, = self.night({"agent-host": how})
                self.assertIn(why, line["why"])
                self.assertEqual((line["result"], len(self.told), len(self.asked)), ("failed", 1, 1))

    def test_a_volume_without_a_copy_elsewhere_stops_the_night_at_once_without_a_message(self):
        line, = self.night(why=lambda asked, now: "no whole copy on another machine: chats")
        self.assertEqual((line["result"], line["why"], self.asked, self.told), ("skipped", "no whole copy on another machine: chats", [], []))
        self.assertEqual(self.slept, [])

    def test_a_check_that_could_not_run_stops_the_night_and_is_told(self):
        def silent(asked, now):
            raise self.job.Failed("the checks could not run, because the cluster does not answer")
        lines = self.night(why=silent)
        self.assertEqual((self.asked, [line["result"] for line in lines], len(self.told)), ([], ["failed"], 1))
        self.assertIn("the checks could not run", self.told[0])

    def test_the_checks_are_made_again_before_each_machine(self):
        lines = self.night(why=lambda asked, now: "a backup runs" if asked == 2 else None)
        self.assertEqual([(line["machine"], line["result"]) for line in lines], [("agent-host", "done"), ("homelab-steward", "done"), ("spotify-steward", "skipped")])
        self.assertEqual(({line["run"] for line in lines}, self.told), ({self.job.RUN}, []))

    def test_a_night_waits_an_hour_at_most_for_a_backup_to_end(self):
        lines = self.night(why=lambda asked, now: "a backup runs" if now < 1800 else None)   # the backup's own timer ticks every full hour, so also at 03:00
        self.assertEqual(([line["result"] for line in lines], lines[0]["utc"], self.slept[:30]), (["done"] * len(self.names), "1970-01-01T00:00:00Z", [60] * 30))
        lines = self.night(why=lambda asked, now: "a backup runs")[len(lines):]
        self.assertEqual(([(line["machine"], line["result"], line["why"]) for line in lines], self.asked, self.told, sum(self.slept)), ([("agent-host", "skipped", "a backup runs")], [], [], 3600))
        self.night(why=lambda asked, now: "no whole copy on another machine: chats")
        self.assertEqual(self.slept, [])   # nothing else is waited for

    def test_a_machine_with_the_newest_build_gets_only_its_programs(self):
        lines = self.night(versions={"agent-host": NEW, "homelab-steward": "0.1.19-nightly.20261225.6800"})
        self.assertEqual([name for name, _ in self.asked], ["spotify-steward", "omarchy", "work-computer"])
        self.assertEqual([len(line.get("programs", [])) for line in lines], [1] * 4 + [0])   # the last one is a desktop app

    def test_a_program_that_fails_is_told_and_does_not_stop_the_order(self):
        lines = self.night(programs=[{"program": "claudeAgent", "result": "left", "why": "Active turns"}, {"program": "pi", "result": "failed", "why": "exit 1"}])
        self.assertEqual([line["result"] for line in lines], ["done"] * 5)
        self.assertEqual(len(self.told), 1)
        self.assertIn("pi could not be updated on omarchy: exit 1.", self.told[0])
        self.assertNotIn("claudeAgent", self.told[0])

    def test_nothing_is_sent_while_another_job_holds_the_lock_or_the_row_is_off(self):
        lock = self.home / ".local/state/agent-ops/t3-nightly.lock"
        lock.parent.mkdir(parents=True)
        with open(lock, "w") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            line, = self.night()
        self.assertEqual((line, self.asked), ({"run": self.job.RUN, "utc": "1970-01-01T00:04:00Z", "machine": "all", "result": "skipped", "why": "another job holds t3-nightly.lock"}, []))
        config = self.home / ".config/agent-harness"
        (config / "t3-nightly.json").unlink()   # it does not even read the settings
        for text in (ROW.replace("true", "false", 1), ROW.replace("hosts: [", "hosts: [not-"), ROW.replace("approved_by: x", "approved_by:")):
            (config / "schedule-approvals.yaml").write_text(text)
            self.assertEqual((len(self.night()), self.asked), (1, []))

    def test_as_delivered_the_agent_host_the_stewards_and_then_this_computer_are_updated(self):
        shutil.copy(ROOT / CONFIG / "t3-nightly.json", self.home / ".config/agent-harness")
        self.assertEqual(([line["machine"] for line in self.night()], self.asked), (FOUR, [(name, NEW) for name in FOUR]))

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("chezmoi"), "a systemd timer, put there by chezmoi")
    def test_the_off_file_lasts_through_an_apply_that_starts_the_timer_again(self):
        source, timer = self.home / "source", self.home / "timer.on"
        self.put(self.home / "bin/systemctl", '#!/bin/sh\ncase "$*" in *is-enabled*|*is-active*) [ -e "$HOME/timer.on" ] ;; *restart*) touch "$HOME/timer.on" ;; esac\n')
        for name in ("run_after_98_t3_nightly_systemd.sh.tmpl", CONFIG + "schedule-approvals.yaml", CONFIG + "t3-nightly.json"):
            self.put(source / name, (ROOT / name).read_text().replace("hosts: [omarchy]", "hosts: [%s]" % HERE))
            (source / name).chmod(0o644)
        self.put(self.home / "chezmoi.json", json.dumps({"data": {"profile": "personal"}}))
        guide = (ROOT / "docs/t3-nightly.md").read_text()
        self.live_here()
        for command, machines in (("touch ~/" + OFF, []), ("rm ~/" + OFF, FOUR)):
            self.assertIn("```sh\n%s\n```" % command, guide)
            subprocess.run(["sh", "-c", command], check=True)
            timer.unlink(missing_ok=True)   # somebody stopped it too
            done = subprocess.run(["chezmoi", "--source", str(source), "--destination", str(self.home), "--config", str(self.home / "chezmoi.json"), "--persistent-state",
                                   str(self.home / "chezmoi.state"), "apply", "--force", "--no-tty"], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, timer.exists()), (0, True), done.stderr)
            self.assertEqual([line["machine"] for line in self.night()], machines)


class Checks(Case):
    def test_a_backup_or_a_volume_with_its_only_whole_copy_here_says_no(self):
        def replica(node="other", **spec):
            return {"metadata": {}, "spec": {"volumeName": "v1", "nodeID": node, "healthyAt": "x", **spec}, "status": {"currentState": "running"}}
        volumes, busy = [{"metadata": {"name": "v1"}, "status": {"kubernetesStatus": {"pvcName": "chats"}}}], [{"status": {"active": 1}}]
        self.assertIsNone(self.job.reason([{"status": {}}], volumes, [replica()], "here", "inactive"))
        for replicas in ([replica("here")], [replica(failedAt="y")], [replica(healthyAt="")], []):
            self.assertEqual(self.job.reason([], volumes, replicas, "here", "inactive"), "no whole copy on another machine: chats")
        self.assertIn("no whole copy", self.job.reason([], [], [], "here", "inactive"))   # a list without volumes is no yes
        stopped, unused = {"status": {"currentState": "stopped"}}, [{"metadata": {"name": "v1"}, "status": {"state": "detached"}}]   # an app that is switched off
        self.assertIsNone(self.job.reason([], unused, [{**replica(), **stopped}], "here", "inactive"))
        for copies, of in (([{**replica(failedAt="y"), **stopped}], unused), ([{**replica("here"), **stopped}], unused), ([{**replica(), **stopped}], volumes),
                           ([{**replica(), **stopped, "metadata": {"deletionTimestamp": "z"}}], unused), ([{**replica(), "metadata": {"deletionTimestamp": "z"}}], volumes),
                           ([{**replica(), "status": {"currentState": "error"}}], unused), ([{**replica(), "status": {"currentState": "unknown"}}], unused)):
            self.assertIn("no whole copy", self.job.reason([], of, copies, "here", "inactive"))
        self.assertIsNone(self.job.reason([], volumes, [replica()], "here", "failed"))
        for jobs, backup in ((busy, "inactive"), ([], "activating"), ([], "active"), ([], "deactivating"), ([], "")):   # no word from systemd is no yes
            self.assertEqual(self.job.reason(jobs, volumes, [replica()], "here", backup), "a backup runs")

    def test_a_running_backup_of_this_computer_is_seen(self):
        """The real question to systemd, for the real unit. A oneshot unit is "activating" while it runs, and `is-active` calls that no."""
        self.assertIn("Type=oneshot", (ROOT / "dot_config/systemd/user/mac-backup.service").read_text())
        world, tool = self.job.World(), self.home / "bin/systemctl"
        world.at_its_hour = True
        volumes = {"items": [{"metadata": {"name": "v1"}, "status": {}}]}
        replicas = {"items": [{"metadata": {}, "spec": {"volumeName": "v1", "nodeID": "other", "healthyAt": "x"}, "status": {"currentState": "running"}}]}
        world.kubectl = lambda *args, **more: json.dumps({"volumes.longhorn.io": volumes, "replicas.longhorn.io": replicas}.get(args[3], {"items": []}))
        self.live_here()
        for state, says in (("activating", "a backup runs"), ("inactive", None)):
            self.put(tool, "#!/bin/sh\ncase \"$*\" in *is-active*) exit 3;; *ActiveState*mac-backup.service*) echo %s;; esac\n" % state)
            self.assertEqual(world.not_now(), says)

    def test_the_real_sending_takes_the_file_away_only_when_t3_took_it(self):
        """With a stand-in for the `t3` command. The job is off here: a waiting message is tried once all the same."""
        up, unsent = self.home / "t3.is.up", self.job.LOGS / "t3-nightly.unsent"
        self.put(self.home / "bin/t3", '#!/bin/sh\n[ -e "$HOME/t3.is.up" ] || { echo "T3 is not running" >&2; exit 1; }\necho "$*" >> "$HOME/sent"\ncat >> "$HOME/sent"\n')
        self.put(self.home / ".local/state/agent-ops/coordinator-thread-id", "the-coordinator\n")
        self.put(unsent, "The nightly update stopped.\n")
        self.put(self.home / OFF, "")
        self.live_here()
        self.job.main([])
        self.assertEqual(unsent.read_text(), "The nightly update stopped.\n")
        up.touch()
        self.job.main([])
        self.job.main([])
        self.assertEqual(((self.home / "sent").read_text(), unsent.exists()), ("thread send the-coordinator -\nThe nightly update stopped.\n", False))

    def test_a_cluster_that_does_not_answer_says_no(self):
        world = self.job.World()
        world.kubectl = lambda *args, **more: ""   # what it gives when no machine of the cluster can be reached
        world.at_its_hour = True
        with self.assertRaisesRegex(self.job.Failed, "the cluster does not answer"):
            world.not_now()

    def test_a_night_counts_only_when_it_begins_at_the_hour_of_the_timer(self):
        """With systemd's own words: the timer as delivered, and one with a local time. Not when an install after the hour made systemd start it."""
        timer = self.home / ".config/systemd/user/t3-nightly.timer"
        self.put(timer, "")
        delivered = next(line for line in (ROOT / "dot_config/systemd/user/t3-nightly.timer").read_text().splitlines() if line.startswith("OnCalendar="))
        self.live_here()
        for hour, clock in ((delivered, time.gmtime), ("OnCalendar=*-*-* 05:30:00", time.localtime)):
            self.put(self.home / "bin/systemctl", "#!/bin/sh\ncase \"$*\" in *TimersCalendar*t3-nightly.timer*) echo '{ %s ; next_elapse=Fri 2026-12-25 05:30:00 PST }' ;; esac\n" % hour)
            at = next(t for t in range(0, 172800, 60) if time.strftime("%H:%M:%S", clock(t)) in hour)
            for installed, after, counts in ((-3600, 0, True), (-3600, 90, True), (-3600, 1800, True), (-3600, 4 * 3600, False), (-7200, -60, False), (30, 60, False), (900, 900, False)):
                os.utime(timer, (at + installed, at + installed))
                world = self.job.World()
                world.kubectl, world.began = (lambda *args, **more: self.fail("it asked the cluster")), at + after
                self.assertEqual(world.at_its_hour, counts, (hour, installed, after))
            self.assertEqual(world.not_now(), "it was not started at the timer's hour")
        self.put(self.home / "bin/systemctl", "#!/bin/sh\n")
        self.assertEqual(world.not_now(), "it was not started at the timer's hour")   # asked once: an hour changed during the night does not cut it short
        with self.assertRaisesRegex(self.job.Failed, "no daily hour"):
            self.job.World().not_now()


class T3(http.server.BaseHTTPRequestHandler):
    """The stand-in T3. `server.answer` is what its next request gets; None ends the link."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(json.dumps(body))))
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        good = self.path == "/api/auth/websocket-ticket" and self.headers["Authorization"] == "Bearer " + LOGIN
        self.reply(200 if good else 401, {"ticket": TICKET} if good else {})

    def do_GET(self):
        if self.path == "/.well-known/t3/environment":
            return self.reply(200, {"serverVersion": OLD})
        assert self.path == "/ws?orchestrationProtocol=2&wsTicket=" + TICKET, self.path
        self.send_response(101)
        self.end_headers()
        self.close_connection = True
        asked = json.loads(self.read()[1])
        self.server.asked.append((asked["tag"], asked["payload"]))
        self.write(b"there?", 9)
        self.write(b'[{"_tag": "Ping"}]')
        assert [self.read(), self.read()] == [(10, b"there?"), (1, b'{"_tag":"Pong"}')]
        if self.server.answer:
            text = json.dumps({"_tag": "Exit", "requestId": "1", "exit": self.server.answer}).encode()
            self.write(text[:-9], final=0)   # a long answer comes in parts
            self.write(text[-9:], 0)

    def read(self):
        head = self.rfile.read(2)
        size = head[1] & 127
        size, mask = int.from_bytes(self.rfile.read(2), "big") if size == 126 else size, self.rfile.read(4)
        return head[0] & 15, bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(size)))

    def write(self, body, kind=1, final=128):
        size = bytes([len(body)]) if len(body) < 126 else bytes([126]) + len(body).to_bytes(2, "big") if len(body) < 65536 else bytes([127]) + len(body).to_bytes(8, "big")
        self.wfile.write(bytes([final | kind]) + size + body)


class Requests(Case):
    def setUp(self):
        super().setUp()
        self.t3 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), T3)
        self.t3.daemon_threads, self.t3.asked, self.t3.answer = True, [], None
        threading.Thread(target=self.t3.serve_forever, daemon=True).start()
        self.addCleanup(self.t3.server_close)
        self.addCleanup(self.t3.shutdown)
        self.base = self.home / ".t3"
        self.put(self.base / "runtime/service-state.json", json.dumps({"activeVersion": OLD, "update": {"id": "one", "status": "committed"}}))
        self.put(self.base / "userdata/settings.json", json.dumps({"providerInstances": {"second": {}}}))
        self.tool = self.base / "runtime/versions" / OLD / "t3"
        self.put(self.tool, '#!/bin/sh\necho "$*" >> "$HOME/t3.calls"\necho %s\n' % LOGIN)
        self.put(self.home / "bin/mise", '#!/bin/sh\necho "$*" >> "$HOME/mise.calls"\n[ "$1 $2" != "upgrade cursor-agent" ] || { echo broken >&2; exit 1; }\n[ "$1" != where ] || echo "$HOME/installs/$2/1.6.3"\n[ "$1" != current ] || echo 1.6.4\n')
        self.said = ""

    def there(self, *args):
        env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % (self.home / "bin"), "T3CODE_PORT": str(self.t3.server_port)}
        done = subprocess.run([sys.executable, "-I", "-", "there", *args], input=SCRIPT.read_text(), env=env, capture_output=True, text=True, timeout=60)
        self.said += done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def tearDown(self):   # no login in what it says or leaves behind
        self.assertNotIn("must-stay-secret", self.said + "".join(path.read_text(errors="replace") for path in self.home.rglob("*") if path.is_file() and path != self.tool))

    def test_the_look(self):
        self.assertEqual(self.there("look"), {"answers": OLD, "id": "one", "status": "committed"})
        self.t3.shutdown()
        self.t3.server_close()
        self.assertEqual(self.there("look")["answers"], None)

    def test_the_update_is_the_request_of_t3s_button_sent_once_with_a_login_of_one_right(self):
        self.t3.answer = {"_tag": "Success", "value": {}}
        self.assertEqual(self.there("update", NEW), {})
        self.assertEqual(self.t3.asked, [("server.updateServer", {"targetVersion": NEW})])
        self.assertEqual((self.home / "t3.calls").read_text(), "auth session issue --base-dir %s --token-only --ttl 5m --scope environment:maintain --label t3-nightly\n" % self.base)
        self.t3.answer = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"reason": "This database has changes."}}]}
        self.assertEqual(self.there("update", NEW), {"refused": "This database has changes."})
        self.t3.answer = None   # the restart cuts the link: only a look can tell
        self.assertEqual((self.there("update", NEW), len(self.t3.asked)), ({}, 3))
        self.put(self.tool, "#!/bin/sh\necho %s-old\n" % LOGIN)
        self.assertEqual((self.there("update", NEW), len(self.t3.asked)), ({"refused": "T3 gave no login (KeyError)"}, 3))

    def programs(self, *shown, status="succeeded", message="Provider updated."):
        for name, driver, verdict in shown:
            self.put(self.base / "caches" / (name + ".json"), json.dumps({"instanceId": name, "driver": driver, "enabled": True, "installed": True, "version": "1.0", "versionAdvisory": verdict}))
        self.t3.answer = {"_tag": "Success", "value": {"providers": [{"instanceId": "claudeAgent", "version": "1.1", "models": ["x" * 90_000], "updateState": {"status": status, "message": message}}]}}
        return self.there("programs")

    def test_t3_updates_each_installation_once_and_one_in_use_is_left_for_the_next_night(self):
        can = {"canUpdate": True, "updateCommand": "mise upgrade claude"}
        shown = ("claudeAgent", "claudeAgent", can), ("second", "claudeAgent", can), ("removed", "claudeAgent", {**can, "updateCommand": "old"})
        self.assertEqual(self.programs(*shown), [{"program": "claudeAgent", "before": "1.0", "result": "done", "after": "1.1"}])
        self.assertEqual(self.t3.asked, [("server.updateProvider", {"provider": "claudeAgent", "instanceId": "claudeAgent"})])
        for message, result in (("Active turns or a running server are using this provider.", "left"), ("exit 1", "failed")):
            row, = self.programs(*shown, status="failed", message=message)
            self.assertEqual((row["result"], row["why"]), (result, message))

    def test_after_a_start_it_waits_three_minutes_at_most_until_t3_has_said_who_can_update_a_program(self):
        shown = {"instanceId": "claudeAgent", "driver": "claudeAgent", "enabled": True, "installed": True}
        for comes in (2, 1000):
            slept = []

            def sleep(seconds):
                slept.append(seconds)
                if len(slept) == comes:
                    self.put(self.base / "caches/claudeAgent.json", json.dumps({**shown, "versionAdvisory": {"canUpdate": False}}))
            self.put(self.base / "caches/claudeAgent.json", json.dumps(shown))
            row, = self.job.programs(sleep)
            self.assertEqual((row["why"], slept), ("T3 cannot update it, and the job knows no other way", [3] * min(comes, 59)))

    def test_only_what_t3_cannot_update_goes_through_mise(self):
        rows = self.programs(("antigravity", "antigravity", {"canUpdate": False}), ("cursor", "cursor", None))
        self.assertEqual(rows, [{"program": "antigravity", "before": "1.0", "result": "done", "after": "1.6.4"},
                                {"program": "cursor", "before": "1.0", "result": "failed", "why": "mise upgrade cursor-agent: broken"}])
        self.assertEqual(((self.home / "mise.calls").read_text().splitlines()[:2], self.t3.asked), (["where antigravity-cli", "upgrade antigravity-cli"], []))

    @unittest.skipUnless(sys.platform == "linux", "it reads /proc")
    def test_a_program_that_only_mise_can_update_is_left_while_a_process_runs_from_its_folder(self):
        """Also from an older version, because mise deletes that one."""
        for shown, tool in ((("antigravity", "antigravity", {"canUpdate": False}), "antigravity-cli"), (("cursor", "cursor", None), "cursor-agent")):
            program = self.home / "installs" / tool / "1.6.2/sleep"
            self.put(program, "")
            shutil.copy(shutil.which("sleep"), program)
            shutil.rmtree(self.base / "caches", True)
            agent = subprocess.Popen([program, "60"])
            try:
                row, = self.programs(shown)
            finally:
                agent.kill()
                agent.wait()
            self.assertEqual((row["result"], row["why"]), ("left", "in use"))
            self.assertNotIn("upgrade " + tool, (self.home / "mise.calls").read_text())
            row, = self.programs(shown)
            self.assertNotEqual(row["result"], "left")


class App(http.server.BaseHTTPRequestHandler):
    """The stand-in for T3 as a desktop app behind an https address. It checks every proof the way T3 does, with openssl. `server.script` says what the next two requests get."""
    protocol_version = "HTTP/1.1"
    log_message, reply, read, write = T3.log_message, T3.reply, T3.read, T3.write

    def proven(self, token=None):
        """The key that signed this request, or None."""
        proof = self.headers["DPoP"] or dict(urllib.parse.parse_qsl(self.path)).get("dpop", "..")
        head, claims, signature = proof.split(".")
        raw = [base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)) for part in (head, claims, signature)]
        head, claims, jwk = json.loads(raw[0]), json.loads(raw[1]), json.loads(raw[0])["jwk"]
        point = b"".join(base64.urlsafe_b64decode(jwk[axis] + "=") for axis in "xy")
        whole = [b"\x02%c%s" % (len(n), n) for n in (int.from_bytes(raw[2][at:at + 32], "big").to_bytes(33, "big").lstrip(b"\0") for at in (0, 32)) for n in [b"\0" + n if n[0] > 127 else n]]
        folder = Path(tempfile.mkdtemp(dir=self.server.home))
        (folder / "pub").write_bytes(bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d03010703420004") + point)
        (folder / "sig").write_bytes(b"\x30%c%s" % (len(b"".join(whole)), b"".join(whole)))
        good = subprocess.run(["openssl", "dgst", "-sha256", "-keyform", "DER", "-verify", folder / "pub", "-signature", folder / "sig"], input=proof.rsplit(".", 1)[0].encode(), capture_output=True).returncode == 0
        want = {"htm": self.command, "htu": self.server.url + self.path.split("?")[0]}
        if token:
            want["ath"] = base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest()).rstrip(b"=").decode()
        fresh = claims["jti"] not in self.server.proofs and abs(claims["iat"] - time.time()) < 300
        self.server.proofs.append(claims["jti"])
        return jwk["x"] if good and fresh and head["alg"] == "ES256" and {name: claims.get(name) for name in want} == want else None

    def do_POST(self):
        assert self.headers["User-Agent"] == "t3-nightly"
        s, form = self.server, dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"] or 0)).decode()))
        if self.path == "/api/auth/websocket-ticket":
            good = self.headers["Authorization"] == "DPoP " + HOUR and self.proven(HOUR) == s.key
            return self.reply(200 if good else 401, {"ticket": TICKET} if good else {})
        assert self.path == "/oauth/token"
        signer, kind = self.proven(), form["subject_token_type"].rsplit(":", 1)[1]
        if kind == "environment-bootstrap" and signer and form["subject_token"] == CODE and form["scope"] == "environment:maintain" and not s.key:
            s.key = signer
            return self.reply(200, {"access_token": LOGIN, "token_type": "DPoP", "scope": s.scope})
        good = kind == "access_token" and signer == s.key and form["subject_token"] == LOGIN and "scope" not in form   # T3 renews even one that has ended
        self.reply(200 if good else 401, {"access_token": HOUR, "token_type": "DPoP", "scope": "environment:maintain"} if good else {})

    def do_GET(self):
        s = self.server
        assert self.headers["User-Agent"] == "t3-nightly"
        if self.path == "/.well-known/t3/environment":
            return self.reply(*((503, {}) if s.asleep else (200, {"serverVersion": s.version, "environmentId": s.environment})))
        if not self.path.startswith("/ws?orchestrationProtocol=2&wsTicket=%s&dpop=" % TICKET) or self.proven(TICKET) != s.key:
            return self.reply(401, {})
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode())
        self.end_headers()
        self.close_connection = True
        asked = json.loads(self.read()[1])
        s.asked.append((asked["tag"], asked["payload"]))
        does = s.script.pop(0)
        if does == "quiet":   # a long download: the client has to keep the link alive
            self.connection.settimeout(10)
            assert self.read() == (1, b'{"_tag":"Ping"}')
            self.write(b'{"_tag": "Pong"}')
            does = "ready"
        if does == "late":   # the app is there in the end, but reported nothing in T3's two minutes, which are four seconds here
            s.version, end = s.brings, time.monotonic() + 4
            while select.select([self.connection], [], [], max(0, end - time.monotonic()))[0]:
                if not self.connection.recv(4096):
                    return   # the job did not wait for that
            does = "The desktop app did not report an install result in time."
        if does in ("cut", "cut and asleep", "installs"):
            s.asleep = does == "cut and asleep"
            s.version = s.brings if does == "installs" else s.version
            return
        answer = {"_tag": "Success", "value": {"targetVersion": NEW, "method": "desktop-app", "desktopUpdateToken": "prepared-one"}} if does == "ready" else \
            {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"reason": does}}]}
        self.write(json.dumps({"_tag": "Exit", "requestId": "1", "exit": answer}).encode())


@unittest.skipUnless(sys.platform == "linux" and shutil.which("node") and shutil.which("openssl"), "node makes the requests, openssl checks them")
class DesktopApp(Case):
    """The work computer: T3 as a desktop app, over https, with stand-ins for it and for 1Password."""

    def setUp(self):
        super().setUp()
        self.live_here()
        self.put(self.home / "cert.cnf", "[req]\ndistinguished_name=n\nx509_extensions=e\nprompt=no\n[n]\nCN=localhost\n[e]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:TRUE\n")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "2", "-config", self.home / "cert.cnf", "-keyout", self.home / "cert.key",
                        "-out", self.home / "cert.pem"], capture_output=True, check=True)
        os.environ.update(NODE_EXTRA_CA_CERTS=str(self.home / "cert.pem"), T3_FAR_PING_MS="200")
        self.app = app = http.server.ThreadingHTTPServer(("localhost", 0), App)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.home / "cert.pem", self.home / "cert.key")
        app.socket = context.wrap_socket(app.socket, server_side=True)
        app.home, app.url, app.environment, app.scope, app.version, app.brings = self.home, "https://localhost:%d" % app.server_port, "that-machine", "environment:maintain", OLD, NEW
        app.daemon_threads, app.key, app.asleep, app.asked, app.proofs, app.script = True, None, False, [], [], []
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        self.links = self.home / ".t3/userdata/statev2.sqlite"
        self.links.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.links)) as database:
            database.execute("CREATE TABLE peer_environment_links (environment_id, label, urls_json)")
            database.execute("INSERT INTO peer_environment_links VALUES (?, ?, ?)", ("that-machine", "Its name", json.dumps([app.url])))
            database.commit()
        # 1Password: one item in a file outside this home's search for secrets
        self.vault = Path(tempfile.mkdtemp(prefix="t3-nightly-vault-"))
        self.addCleanup(shutil.rmtree, self.vault, True)
        self.put(self.home / ".local/share/op-shim/op", """#!/bin/sh
echo "$*" >> "$HOME/op.calls"
cd %s
case "$1 $2" in
  "item get") set -- "$3" *.item; [ -e "$2" ] || { echo "[ERROR] \\"$1\\" isn't an item in the \\"developer\\" vault." >&2; exit 1; }
    [ $# = 2 ] || { echo "[ERROR] More than one item matches \\"$1\\"." >&2; exit 1; }; cat "$2" ;;
  "item create") id=id$(grep -c "^item create" "$HOME/op.calls"); sed "s/^{/{\\"id\\": \\"$id\\",/" > $id.item ;;
  "item delete") [ ! -e locked ] || { echo "[ERROR] not allowed" >&2; exit 1; }; rm "$3.item" ;;
esac
""" % self.vault)
        self.code = self.vault / "code"
        self.code.write_text(CODE + "\n")
        self.said = io.StringIO()

    def tearDown(self):   # no secret in what it says, logs, tells or hands to another program
        left = "".join(path.read_text(errors="replace") for path in self.home.rglob("*") if path.is_file() and path.suffix != ".pem")
        self.assertNotIn("must-stay-secret", self.said.getvalue() + left)

    def pair(self, link="Its name", file=None):
        done = subprocess.run(["node", SCRIPT.with_name("t3_far.mjs"), "pair", "the-item", link, file or self.code], capture_output=True, text=True, timeout=60)
        self.said.write(done.stdout + done.stderr)
        return json.loads(done.stdout)

    def night(self, *script, **app):
        """One night with only this machine on."""
        self.app.script = list(script)
        for name, value in app.items():
            setattr(self.app, name, value)
        (self.home / ".config/agent-harness/t3-nightly.json").write_text(json.dumps({"machines": [{"name": "work-computer", "on": True, "login": "the-item"}]}))
        self.clock, self.told = [0.0], []
        clock = self.clock

        class World(self.job.World):
            now = staticmethod(lambda: clock[0])

            def sleep(world, seconds):
                clock[0] += seconds * 10   # each look starts node, so there are fewer of them

            def not_now(world):
                return None

            def newest(world):
                return NEW

            def tell(world, text):
                self.told.append(text)
        with contextlib.redirect_stdout(self.said), contextlib.redirect_stderr(self.said):
            self.job.main([], World())
        return json.loads((self.job.LOGS / "t3-nightly.jsonl").read_text().splitlines()[-1])

    def test_it_downloads_then_installs_and_the_new_version_is_the_proof(self):
        self.assertEqual(self.pair(), "stored")
        line = self.night("quiet", "installs")
        self.assertEqual(self.app.asked, [("server.updateServer", {"targetVersion": NEW}), ("server.commitDesktopUpdate", {"requestId": "prepared-one"})])
        self.assertEqual((line["result"], line["before"], line["after"], self.told), ("done", OLD, NEW, []))
        self.assertNotIn("programs", line)
        self.assertEqual((self.night()["result"], len(self.app.asked)), ("done", 2))   # nothing newer: nothing is asked

    def test_the_app_may_install_something_newer_than_asked(self):
        self.assertEqual(self.pair(), "stored")
        newer = "0.1.18-nightly.20261225.6733"
        line = self.night("ready", "installs", brings=newer)
        self.assertEqual((line["result"], line["after"], self.told), ("done", newer, []))

    def test_a_machine_that_is_asleep_is_skipped_without_a_message(self):
        self.assertEqual(self.pair(), "stored")
        for other in ({"asleep": True}, {"asleep": False, "environment": "another machine at its address"}):
            line = self.night(**other)
            self.assertEqual((line["result"], line["why"], self.told, self.app.asked), ("skipped", "it does not answer", [], []))

    def test_what_t3_refuses_is_told_with_its_reason(self):
        self.assertEqual(self.pair(), "stored")
        for script in (["Updates are switched off by your organization."], ["ready", "The app could not install it."]):
            line = self.night(*script)
            self.assertEqual((line["result"], line["why"]), ("failed", "T3 refused the update to %s: %s" % (NEW, script[-1])))
            self.assertEqual(len(self.told), 1)
        self.assertEqual([tag for tag, _ in self.app.asked], ["server.updateServer", "server.updateServer", "server.commitDesktopUpdate"])

    def test_a_link_lost_before_the_install(self):
        self.assertEqual(self.pair(), "stored")
        line = self.night("cut")
        self.assertEqual((line["result"], len(self.told)), ("failed", 1))
        self.assertIn("was not installed: the link ended", line["why"])
        line = self.night("cut and asleep")
        self.assertEqual((line["result"], self.told), ("skipped", []))
        self.assertEqual([tag for tag, _ in self.app.asked], ["server.updateServer"] * 2)

    def test_a_link_lost_after_the_install_was_asked_is_only_looked_at(self):
        self.assertEqual(self.pair(), "stored")
        for end in ("cut", "cut and asleep"):
            self.app.asked.clear()
            line = self.night("ready", end, asleep=False)
            self.assertEqual((line["result"], line["why"], len(self.told)), ("failed", "%s is not there after 30 minutes. T3 was left alone" % NEW, 1))
            self.assertTrue(30 * 60 < self.clock[0] <= 40 * 60)
            self.assertEqual([tag for tag, _ in self.app.asked], ["server.updateServer", "server.commitDesktopUpdate"])

    def test_an_app_that_reports_nothing_in_time_is_looked_at_and_not_taken_for_a_refusal(self):
        self.assertEqual(self.pair(), "stored")
        os.environ["T3_FAR_MINUTE_MS"] = "2000"
        line = self.night("ready", "late")
        self.assertEqual((line["result"], line["after"], self.told), ("done", NEW, []))

    def test_a_fault_on_this_side_never_looks_like_a_computer_that_sleeps(self):
        self.assertEqual(self.pair(), "stored")
        with contextlib.closing(sqlite3.connect(self.links)) as database:
            database.execute("UPDATE peer_environment_links SET urls_json = ?", (json.dumps(["http://192.0.2.1:3773"]),))
            database.commit()
        line = self.night()
        self.assertEqual((line["result"], line["why"], len(self.told)), ("failed", "the link here has no internet address; make the link again", 1))
        op = self.home / ".local/share/op-shim/op"
        for script, why, limit in (("echo '[ERROR] not signed in' >&2; exit 1", "1Password: [ERROR] not signed in", "20000"), ("exec tail -f /dev/null", "1Password: no answer", "500")):
            os.environ["T3_FAR_OP_MS"] = limit
            self.put(op, "#!/bin/sh\n" + script + "\n")
            line = self.night()
            self.assertEqual((line["result"], line["why"], len(self.told)), ("failed", why, 1))
        for words, why in (([""], "the look at it ended without a word"), (["{"], "the look at it ended without a word"),
                           ([json.dumps({"answers": OLD}), json.dumps({"lost": "the link ended"}), ""], NEW + " was not installed: the link ended")):
            (self.home / "words").write_text("\n".join(words) + "\n")
            self.put(self.home / "bin/node", '#!/bin/sh\nhead -n 1 "$HOME/words"\nsed -i 1d "$HOME/words"\n')
            line = self.night()
            self.assertEqual((line["result"], line["why"], len(self.told)), ("failed", why, 1))
        self.assertEqual(self.app.asked, [])

    def test_a_login_that_has_ended_is_told_and_a_new_pairing_replaces_it(self):
        self.assertEqual(self.pair(), "stored")
        line = self.night(key="revoked")
        self.assertEqual((line["why"], self.app.asked), ("%s was not installed: T3 gave no login (401)" % NEW, []))
        self.app.key = None
        self.assertEqual(self.pair(), "stored")
        self.assertEqual(self.night("ready", "installs")["result"], "done")
        self.assertEqual([call for call in (self.home / "op.calls").read_text().splitlines() if " get " not in call],
                         ["item create - --format json --vault developer"] * 2 + ["item delete id1 --vault developer"])
        self.app.key = None
        (self.vault / "locked").touch()
        self.assertEqual(self.pair()["failed"], "The new login is stored, but the old item id2 is still there. Delete it by hand, or the job cannot tell the two apart. 1Password: [ERROR] not allowed")
        self.assertEqual(sorted(path.name for path in self.vault.glob("*.item")), ["id2.item", "id3.item"])

    def test_a_pairing_that_cannot_work_says_why_and_stores_nothing(self):
        wrong = self.vault / "wrong"
        wrong.write_text("another-code")
        for change, link, file, why in (({}, "No such name", self.code, "has 0 links"), ({"asleep": True}, "Its name", self.code, "the code was not used"), ({"asleep": False}, "Its name", wrong, "no login (401)"),
                                        ({"scope": "environment:maintain terminal:operate"}, "Its name", self.code, "another login than asked for")):
            for name, value in change.items():
                setattr(self.app, name, value)
            self.assertIn(why, self.pair(link, file)["failed"])
            self.assertEqual(list(self.vault.glob("*.item")), [])


if __name__ == "__main__":
    unittest.main()

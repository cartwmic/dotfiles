"""The nightly update of T3 and the agent programs (docs/t3-nightly.md).

The nights run with stand-in machines. The requests go to a stand-in T3 that speaks T3's own protocol on a free port, started the way the job starts them: the script over standard input.
No test reaches a real T3, npm or cluster.

    python3 -m unittest discover -s tests/t3-nightly
"""
import fcntl
import http.server
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/share/agent-harness/t3-nightly/t3_nightly.py"
CONFIG = "dot_config/private_agent-harness/"
OLD, NEW = "0.1.18-nightly.20261223.6701", "0.1.18-nightly.20261224.6720"
LOGIN, TICKET = "login-that-must-stay-secret", "ticket-that-must-stay-secret"
HERE = os.uname().nodename.split(".")[0]
ROW = '  t3-nightly:\n    enabled: true\n    hosts: [%s]\n    approved_by: x\n    approved_at: "2026-12-24"\n  other:\n    enabled: true\n' % HERE
OFF = ".config/agent-harness/t3-nightly.off"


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
        self.assertEqual(self.asked, [(name, NEW) for name in ("agent-host", "homelab-steward", "spotify-steward", "omarchy")])
        self.assertEqual([(line["result"], line["before"], line["after"], line["minutes_away"]) for line in lines], [("done", OLD, NEW, 4.0)] * 4)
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
        with self.assertRaises(SystemExit):
            self.night({"agent-host": "refused"}, takes=lambda now: "T3 is down")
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

    def test_the_checks_are_made_again_before_each_machine(self):
        lines = self.night(why=lambda asked, now: "a backup runs" if asked == 2 else None)
        self.assertEqual([(line["machine"], line["result"]) for line in lines], [("agent-host", "done"), ("homelab-steward", "done"), ("spotify-steward", "skipped")])
        self.assertEqual(({line["run"] for line in lines}, self.told), ({self.job.RUN}, []))

    def test_a_machine_with_the_newest_build_gets_only_its_programs(self):
        lines = self.night(versions={"agent-host": NEW, "homelab-steward": "0.1.19-nightly.20261225.6800"})
        self.assertEqual([name for name, _ in self.asked], ["spotify-steward", "omarchy"])
        self.assertEqual([len(line["programs"]) for line in lines], [1] * 4)

    def test_a_program_that_fails_is_told_and_does_not_stop_the_order(self):
        lines = self.night(programs=[{"program": "claudeAgent", "result": "left", "why": "Active turns"}, {"program": "pi", "result": "failed", "why": "exit 1"}])
        self.assertEqual([line["result"] for line in lines], ["done"] * 4)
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

    def test_as_delivered_only_the_agent_host_is_updated(self):
        shutil.copy(ROOT / CONFIG / "t3-nightly.json", self.home / ".config/agent-harness")
        self.assertEqual(([line["machine"] for line in self.night()], self.asked), (["agent-host"], [("agent-host", NEW)]))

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
        for command, machines in (("touch ~/" + OFF, []), ("rm ~/" + OFF, ["agent-host"])):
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
            return {"spec": {"volumeName": "v1", "nodeID": node, "healthyAt": "x", **spec}, "status": {"currentState": "running"}}
        volumes, busy = [{"metadata": {"name": "v1"}, "status": {"kubernetesStatus": {"pvcName": "chats"}}}], [{"status": {"active": 1}}]
        self.assertIsNone(self.job.reason([{"status": {}}], volumes, [replica()], "here", "inactive"))
        for replicas in ([replica("here")], [replica(failedAt="y")], [replica(healthyAt="")], []):
            self.assertEqual(self.job.reason([], volumes, replicas, "here", "inactive"), "no whole copy on another machine: chats")
        self.assertIn("no whole copy", self.job.reason([], [], [], "here", "inactive"))   # a list without volumes is no yes
        self.assertIsNone(self.job.reason([], volumes, [replica()], "here", "failed"))
        for jobs, backup in ((busy, "inactive"), ([], "activating"), ([], "active"), ([], "deactivating"), ([], "")):   # no word from systemd is no yes
            self.assertEqual(self.job.reason(jobs, volumes, [replica()], "here", backup), "a backup runs")

    def test_a_running_backup_of_this_computer_is_seen(self):
        """The real question to systemd, for the real unit. A oneshot unit is "activating" while it runs, and `is-active` calls that no."""
        self.assertIn("Type=oneshot", (ROOT / "dot_config/systemd/user/mac-backup.service").read_text())
        world, tool = self.job.World(), self.home / "bin/systemctl"
        volumes = {"items": [{"metadata": {"name": "v1"}, "status": {}}]}
        replicas = {"items": [{"spec": {"volumeName": "v1", "nodeID": "other", "healthyAt": "x"}, "status": {"currentState": "running"}}]}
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
        self.assertEqual(world.not_now(), "the cluster does not answer")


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


if __name__ == "__main__":
    unittest.main()

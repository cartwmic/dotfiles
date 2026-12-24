"""The requests of the nightly update job against a stand-in T3 that speaks T3's own protocol on a free port: the login, the websocket, the update, the agent programs.

The half that runs on a machine is started the way the job starts it: the script over standard input. The agent host is reached through a stand-in `ssh`. No test reaches a real T3 or npm.
"""
import base64
import hashlib
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from nightly import NEW, OLD, ROOT, SCRIPT, SETTINGS, Case, load  # noqa: E402
from test_nights import cluster  # noqa: E402

LOGIN, TICKET = "login-that-must-stay-secret", "ticket-that-must-stay-secret"
T3 = """#!/bin/sh
echo "$*" >> "%s/t3.calls"
echo %s
"""


class T3Server(http.server.ThreadingHTTPServer):
    """T3 on one machine: what its files say is what it answers."""
    daemon_threads = True

    def __init__(self, home):
        super().__init__(("127.0.0.1", 0), Handler)
        self.home, self.base, self.requests, self.answers, self.version, self.step = home, home / ".t3", [], {}, OLD, 181
        for folder in ("runtime/versions", "userdata", "caches"):
            (self.base / folder).mkdir(parents=True)
        (home / ".local/bin").mkdir(parents=True)
        (self.base / "userdata/settings.json").write_text(json.dumps({"providerInstances": {"claudeAgent": {}, "second": {}, "antigravity": {}, "pi": {}}}))
        db = sqlite3.connect(self.base / "userdata/statev2.sqlite")
        db.execute("create table orchestration_v2_projection_threads (thread_id, created_at)")
        db.execute("create table orchestration_v2_projection_runs (run_id, status, requested_at, completed_at, payload_json)")
        db.executemany("insert into orchestration_v2_projection_threads values (?, '2026-12-01T00:00:00.000Z')", [("a",), ("b",)])
        db.executemany("insert into orchestration_v2_projection_runs values (?, 'running', '2026-12-01T00:00:00.000Z', null, '{}')", [("run-1",), ("run-2",)])
        db.commit()
        db.close()
        self.install(OLD, "committed")
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def install(self, version, status):
        self.version = version
        t3 = self.base / "runtime/versions" / version / "t3"
        t3.parent.mkdir(exist_ok=True)
        t3.write_text(T3 % (self.home, LOGIN))
        t3.chmod(0o755)
        (self.home / ".local/bin/t3").write_text("#!/bin/sh\nexec '%s' \"$@\"\n" % t3)
        (self.base / "runtime/service-state.json").write_text(json.dumps({"activeVersion": version, "update": {"status": status, "targetVersion": version}}))

    def restart_with(self, version, step):
        """What T3's update does: the running turns are cut off, the new version starts and continues one of them."""
        db = sqlite3.connect(self.base / "userdata/statev2.sqlite")
        db.execute("update orchestration_v2_projection_runs set status = 'interrupted', completed_at = '2099-01-01T00:00:00.000Z'")
        db.execute("insert into orchestration_v2_projection_runs values ('run-3', 'running', '2099-01-01T00:00:01.000Z', null, ?)", (json.dumps({"restartContinuationOfRunId": "run-1"}),))
        db.commit()
        db.close()
        self.step = step
        self.install(version, "committed")

    def programs(self, *rows):
        for name, driver, verdict in rows:
            (self.base / "caches" / (name + ".json")).write_text(json.dumps(
                {"instanceId": name, "driver": driver, "enabled": True, "installed": True, "version": "1.0", "versionAdvisory": verdict}))


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, code, body):
        body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        good = self.path == "/api/auth/websocket-ticket" and self.headers["Authorization"] == "Bearer " + LOGIN
        self.reply(200 if good else 401, {"ticket": TICKET} if good else {"error": "no"})

    def do_GET(self):
        if self.path == "/.well-known/t3/environment":
            return self.reply(200, {"serverVersion": self.server.version, "databaseMigration": self.server.step})
        if self.path != "/ws?orchestrationProtocol=2&wsTicket=" + TICKET:
            return self.reply(401, {})
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode())
        self.end_headers()
        self.close_connection = True
        asked = json.loads(self.read()[1])
        self.server.requests.append((asked["tag"], asked["payload"]))
        self.write(b"still there?", kind=9)
        self.write(json.dumps([{"_tag": "Ping"}]).encode())
        pongs = [self.read() for _ in range(2)]
        assert pongs[0] == (10, b"still there?") and json.loads(pongs[1][1]) == {"_tag": "Pong"}, pongs
        answer = self.server.answers.get(asked["tag"]) or (lambda payload: None)
        exit_ = answer(asked["payload"])
        if exit_ is None:
            return   # the link ends without an answer
        text = json.dumps({"_tag": "Exit", "requestId": "1", "exit": exit_}).encode()
        self.write(text[:70_000], final=False)   # a long answer comes in parts
        self.write(text[70_000:], kind=0)

    def read(self):
        head = self.rfile.read(2)
        size = head[1] & 127
        size = int.from_bytes(self.rfile.read(2), "big") if size == 126 else size
        mask = self.rfile.read(4)
        assert head[1] & 128, "a client must mask what it sends"
        return head[0] & 15, bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(size)))

    def write(self, body, kind=1, final=True):
        size = bytes([len(body)]) if len(body) < 126 else bytes([126]) + len(body).to_bytes(2, "big") if len(body) < 65536 else bytes([127]) + len(body).to_bytes(8, "big")
        self.wfile.write(bytes([128 * final | kind]) + size + body)


def success(value):
    return {"_tag": "Success", "value": value}


def refusal(reason):
    return {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"_tag": "ServerSelfUpdateError", "reason": reason}}]}


class Machine(Case):
    def setUp(self):
        super().setUp()
        self.t3 = T3Server(self.home)
        self.addCleanup(self.t3.server_close)
        self.addCleanup(self.t3.shutdown)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % self.bin, "T3CODE_PORT": str(self.t3.server_port), "LANG": "C.UTF-8"}
        self.said = ""

    def tool(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def there(self, *args):
        done = subprocess.run([sys.executable, "-I", "-", "there", *args], input=SCRIPT.read_text(), env=self.env, capture_output=True, text=True, timeout=60)
        self.said += done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def tearDown(self):
        self.assertNotIn("must-stay-secret", self.said)
        for path in self.home.rglob("*"):   # nothing the job wrote holds a login
            if path.is_file() and path.name != "t3":
                self.assertNotIn(b"must-stay-secret", path.read_bytes(), path)


class TheUpdateRequest(Machine):
    def test_it_is_the_request_of_t3s_button_with_a_login_of_one_right(self):
        self.t3.answers["server.updateServer"] = lambda payload: success({"targetVersion": payload["targetVersion"]})
        self.assertEqual(self.there("update", NEW, "190"), {"result": "accepted"})
        self.assertEqual(self.there("update", "0.1.19-nightly.20261229.7001", "200"), {"result": "accepted"})
        self.assertEqual(self.t3.requests, [("server.updateServer", {"targetVersion": NEW, "channel": "latest", "targetDatabaseMigration": 190}),
                                            ("server.updateServer", {"targetVersion": "0.1.19-nightly.20261229.7001", "channel": "nightly", "targetDatabaseMigration": 200})])
        self.assertEqual((self.home / "t3.calls").read_text().splitlines()[0],
                         "auth session issue --base-dir %s/.t3 --token-only --ttl 5m --scope environment:maintain --label t3-nightly" % self.home)

    def test_a_refusal_and_a_lost_link_are_told_apart(self):
        self.t3.answers["server.updateServer"] = lambda payload: refusal("This database has changes.")
        self.assertEqual(self.there("update", NEW, "190"), {"result": "refused", "why": "This database has changes."})
        self.t3.answers.clear()
        self.assertEqual(self.there("update", NEW, "190")["result"], "no answer")
        self.assertEqual(len(self.t3.requests), 2)   # each was sent once

    def test_without_a_login_nothing_is_sent(self):
        (self.t3.base / "runtime/versions" / OLD / "t3").write_text("#!/bin/sh\necho not-the-login\n")
        self.assertEqual(self.there("update", NEW, "190"), {"result": "refused", "why": "T3 gave no login for this (KeyError)"})
        self.assertEqual(self.t3.requests, [])


class TheLook(Machine):
    def test_it_reads_version_record_command_and_chats(self):
        seen = self.there("look")
        self.assertEqual({key: seen[key] for key in ("answers", "step", "status", "targetVersion", "command", "chats", "cut", "continued")},
                         {"answers": OLD, "step": 181, "status": "committed", "targetVersion": OLD, "command": OLD, "chats": 2, "cut": 0, "continued": 0})
        self.t3.restart_with(NEW, 190)
        db = sqlite3.connect(self.t3.base / "userdata/statev2.sqlite")
        db.execute("delete from orchestration_v2_projection_threads where thread_id = 'a'")
        db.execute("insert into orchestration_v2_projection_threads values ('new', '2099-01-01T00:00:00.000Z')")
        db.commit()
        db.close()
        seen = self.there("look", seen["at"])
        self.assertEqual((seen["answers"], seen["chats"], seen["cut"], seen["continued"]), (NEW, 1, 2, 1))   # a new chat does not hide a missing one

    def test_a_t3_command_in_another_form_and_a_t3_that_is_away_show(self):
        (self.home / ".local/bin/t3").write_text("#!/bin/sh\nexec %s/t3 \"$@\"\n" % self.home)
        self.t3.shutdown()
        self.t3.server_close()
        seen = self.there("look")
        self.assertEqual((seen["answers"], seen["command"], seen["chats"]), (None, None, 2))


class TheLimitsCheck(Machine):
    def check(self, text):
        script = self.home / ".local/share/agent-harness/hooks/caller_limits.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("import sys\nassert sys.argv[1:] == ['--check-record']\n" + text)
        return self.there("limits")

    def test_good_failed_and_not_installed(self):
        self.assertEqual(self.there("limits"), {"limits": "not installed"})
        self.assertEqual(self.check(""), {"limits": "good"})
        self.assertEqual(self.check("sys.exit('cannot read: no such table')"), {"limits": "failed", "why": "cannot read: no such table"})


class ThePrograms(Machine):
    BY_T3 = {"canUpdate": True, "updateCommand": "mise upgrade claude", "status": "current"}
    BY_HAND = {"canUpdate": False, "updateCommand": None, "status": "behind_latest"}

    def answer(self, status, message, version="1.1"):
        """T3 answers with all its programs, which is a long text."""
        self.t3.answers["server.updateProvider"] = lambda payload: success({"providers": [
            {"instanceId": payload["instanceId"], "version": version, "models": ["x" * 90_000], "updateState": {"status": status, "message": message}}]})

    def test_t3_updates_an_installation_once_and_not_once_per_account(self):
        self.t3.programs(("claudeAgent", "claudeAgent", self.BY_T3), ("second", "claudeAgent", self.BY_T3), ("removed", "claudeAgent", {**self.BY_T3, "updateCommand": "old"}))
        self.answer("succeeded", "Provider updated.")
        self.assertEqual(self.there("programs"), [{"program": "claudeAgent", "by": "t3", "before": "1.0", "after": "1.1", "result": "updated"}])
        self.assertEqual(self.t3.requests, [("server.updateProvider", {"provider": "claudeAgent", "instanceId": "claudeAgent"})])
        self.assertIn("--scope providers:manage ", (self.home / "t3.calls").read_text())

    def test_what_t3_says_becomes_the_result(self):
        self.t3.programs(("pi", "pi", self.BY_T3))
        for status, message, result in (("succeeded", "Already up to date.", "current"), ("unchanged", "Could not verify.", "failed"),
                                        ("failed", "Active turns or a running server are using this provider. Finish or stop them, then try updating again.", "left")):
            with self.subTest(message):
                self.answer(status, message)
                self.assertEqual(self.there("programs")[0]["result"], result)
        self.t3.answers["server.updateProvider"] = lambda payload: refusal("An update is already running for this provider.")
        self.assertEqual({key: self.there("programs")[0][key] for key in ("result", "why")}, {"result": "failed", "why": "An update is already running for this provider."})

    def test_a_program_t3_cannot_update_goes_through_mise(self):
        self.t3.programs(("antigravity", "antigravity", self.BY_HAND), ("cursor", "cursor", None))
        self.tool("mise", '#!/bin/sh\necho "$*" >> "$HOME/mise.calls"\nif [ "$1" = upgrade ]; then [ "$2" != cursor-agent ] || { echo broken >&2; exit 1; }; echo 1.6.4 > "$HOME/v"; fi\n'
                          'if [ "$1" = current ]; then cat "$HOME/v" 2>/dev/null || echo 1.6.2; fi\n')
        self.assertEqual(self.there("programs"), [{"program": "antigravity", "by": "mise", "before": "1.6.2", "after": "1.6.4", "result": "updated"},
                                                  {"program": "cursor", "by": "mise", "before": "1.6.4", "after": "1.6.4", "result": "failed", "why": "mise upgrade: broken"}])
        self.assertIn("upgrade antigravity-cli\n", (self.home / "mise.calls").read_text())
        self.assertEqual(self.t3.requests, [])


SSH = """#!/bin/sh
# The road to the agent host: drops ssh's own arguments, then answers as kubectl would.
for last; do :; done
echo "$last" >> "%(log)s"
case $last in
  true) ;;
  *" exec -i deploy/agent-host -c t3 -- "*) HOME=%(pod)s T3CODE_PORT=%(port)s sh -c "${last#* -- }" ;;
  *" get "*) set -- $last; for kind; do :; done; cat "%(lists)s/$kind" ;;
  *) exit 1 ;;
esac
"""


class OneRealNight(Machine):
    """The whole job on this computer, down to the update of the T3 on the agent host. Stand-ins: ssh, kubectl's answers, npm, T3 and the sleep."""

    def test_the_agent_host_gets_the_new_release_over_the_road_of_kgate(self):
        desk = self.home / "desk"
        (desk / ".config/kgate").mkdir(parents=True)
        (desk / ".config/kgate/host").write_text("someone@cluster\n")
        lists = self.home / "lists"
        lists.mkdir()
        job = load(desk)
        now = job.dt.datetime.now(job.dt.timezone.utc)
        shown = cluster()
        shown["volumes"][0]["status"]["lastBackupAt"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        for kind, name in (("volumes", "volumes.longhorn.io"), ("replicas", "replicas.longhorn.io"), ("jobs", "jobs"), ("pods", "pods"), ("nodes", "nodes")):
            (lists / name).write_text(json.dumps({"items": shown[kind]}))
        self.tool("ssh", SSH % {"log": self.home / "ssh.calls", "pod": self.home, "port": self.t3.server_port, "lists": lists})
        self.t3.programs(("claudeAgent", "claudeAgent", ThePrograms.BY_T3))
        self.t3.answers["server.updateProvider"] = lambda payload: success({"providers": [{"instanceId": "claudeAgent", "version": "1.0", "updateState": {"status": "succeeded", "message": "Already up to date."}}]})
        self.t3.answers["server.updateServer"] = lambda payload: self.t3.restart_with(payload["targetVersion"], payload["targetDatabaseMigration"])   # and the link breaks

        class World(job.World):
            told = []

            def release(self, name):
                return {"version": NEW, "t3code": {"databaseMigration": 190}}

            def sleep(self, seconds):
                pass

            def tell(self, text=""):
                self.told.append(text)
        settings = {"channel": "stable", "compare_command": "", "machines": [{**SETTINGS["machines"][0], "on": True, "at": ["00:00", "23:59"]}]}
        with mock.patch.dict(os.environ, {"PATH": "%s:%s" % (self.bin, os.environ["PATH"])}):
            job.tick(World(), settings)
        sent, line = World().lines()
        self.assertEqual((sent["result"], World.told), ("sent", []), line)
        self.assertEqual({key: line.get(key) for key in ("machine", "result", "before", "after", "chats_before", "chats_after", "cut", "continued", "limits_check", "programs_left")},
                         {"machine": "agent-host", "result": "done", "before": OLD, "after": NEW, "chats_before": 2, "chats_after": 2, "cut": 2, "continued": 1, "limits_check": "not installed", "programs_left": 0})
        self.assertEqual([tag for tag, _ in self.t3.requests], ["server.updateServer", "server.updateProvider"])


class TheMessage(Case):
    def test_a_message_that_cannot_be_sent_waits_for_the_next_tick(self):
        hooks = self.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        (hooks / "check_files_watch.py").write_text((ROOT / "dot_local/share/agent-harness/hooks/check_files_watch.py").read_text())
        tools = self.home / "bin"
        tools.mkdir()
        (tools / "t3").write_text('#!/bin/sh\n[ -e "$HOME/up" ] || { echo "not running" >&2; exit 1; }\necho "$3" >> "$HOME/sent"; cat >> "$HOME/sent"\n')
        (tools / "t3").chmod(0o755)
        world = self.job.World()
        world.unsent.parent.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"PATH": "%s:%s" % (tools, os.environ["PATH"]), "HOME": str(self.home), "AGENT_COORDINATOR_THREAD_ID": "the-thread"}):
            world.tell("it stopped")
            self.assertEqual(world.unsent.read_text(), "it stopped")
            (self.home / "up").touch()
            world.tell()
            world.tell()
        self.assertEqual((self.home / "sent").read_text(), "the-thread\nit stopped")
        self.assertFalse(world.unsent.exists())


if __name__ == "__main__":
    unittest.main()

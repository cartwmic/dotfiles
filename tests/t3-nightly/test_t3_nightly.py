"""The nightly update of T3 and the agent programs (docs/t3-nightly.md).

The nights run with stand-in machines. The requests go to a stand-in T3 that speaks T3's own protocol on a free port, started the way the job starts them: the script over standard input.
No test reaches a real T3, npm or cluster.

    python3 -m unittest discover -s tests/t3-nightly
"""
import contextlib
import fcntl
import http.server
import importlib.util
import io
import json
import os
import plistlib
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import t3_store  # noqa: E402
import source_tree  # noqa: E402  (the source with its archives replaced: chezmoi downloads nothing)
SCRIPT = ROOT / "dot_local/share/agent-harness/t3-nightly/t3_nightly.py"
CONFIG = "dot_config/private_agent-harness/"
OLD, NEW = "0.1.18-nightly.20261223.6701", "0.1.18-nightly.20261224.6720"
LOGIN, TICKET = "login-that-must-stay-secret", "ticket-that-must-stay-secret"
HERE = os.uname().nodename.split(".")[0]
ROW = '  t3-nightly:\n    enabled: true\n    hosts: [%s]\n    approved_by: x\n    approved_at: "2026-12-24"\n  other:\n    enabled: true\n' % HERE
OFF = ".config/agent-harness/t3-nightly.off"
ALL = ["agent-host", "homelab-steward", "budget-steward", "omarchy"]   # the machines that are on as delivered


class Case(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="t3-nightly-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        spec = importlib.util.spec_from_file_location("t3_nightly", SCRIPT)
        self.job = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.job)
        self.job.HOME, self.job.BASE, self.job.LOGS = self.home, self.home / ".t3", self.home / ".local/state/agent-ops"
        self.job.PORT = 1   # no mistake in a test reaches a real T3
        for script in ("plane-sync/plane_sync_gate.py", "agent-harness/tell_coordinator.py"):   # the two it borrows from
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
        for name in ("XDG_STATE_HOME", "AGENT_COORDINATOR_THREAD_ID", "T3CODE_HOME"):
            os.environ.pop(name, None)
        os.environ.update(HOME=str(self.home), PATH="%s:%s" % (self.home / "bin", before["PATH"]))


class BloodReleases(Case):
    def setUp(self):
        super().setUp()
        self.releases = runpy.run_path(str(SCRIPT.with_name("release_jobs.py")))

    def test_each_new_stable_version_once_in_numeric_order(self):
        pins = "blood v0.0.9 linux-amd64\nblood v0.0.9 darwin-arm64\n"
        tags = "v0.0.11\nv0.0.10\nv0.0.10\nv0.0.9\nv0.0.8\nv0.0.12-rc1\nother"
        newer = self.releases["newer_blood_versions"]
        self.assertEqual(newer(pins, tags), ["v0.0.10", "v0.0.11"])
        self.assertEqual(newer("blood v0.0.11 linux-amd64", tags), [])
        with self.assertRaises(ValueError):
            newer(pins + "blood v0.0.8 linux-arm64", tags)
        with self.assertRaises(ValueError):
            newer(pins, "v0.0.12-rc1")

    def test_release_keeps_the_request_and_identifies_the_release(self):
        board = runpy.run_path(str(ROOT / "dot_local/bin/executable_plane-item"))
        render = board["comment_to_html"]
        original = "Request\nSaid: original source\nFinished when: install v0.0.9"
        fields = self.releases["blood_release_item"]("v0.0.10", "todo", original, render)
        self.assertEqual(fields["state"], "todo")
        self.assertEqual(fields["name"], "Check and integrate Blood v0.0.10")
        self.assertEqual((fields["external_source"], fields["external_id"]), ("blood-release", "v0.0.10"))
        description = board["plain_text"](fields["description_html"])
        self.assertTrue(description.startswith("Request\nSaid: original source\nFinished when: Check Blood v0.0.10"))
        self.assertIn("verify the installed guide against the same release", description)
        self.assertIn("repeat the ticket counter", description)
        self.assertIn("book N or cancel N", description)
        self.assertNotIn("v0.0.9", description)
        self.assertIn("releases/tag/v0.0.10", fields["description_html"])
        with self.assertRaises(ValueError):
            self.releases["blood_release_item"]("v0.0.10", "todo", render("Request"), render)


class Nights(Case):
    """`after` says what an update does on a machine: good, never comes back, goes back, refused, or what T3 says when it refuses."""

    def night(self, after=None, versions=None, why=None, programs=None, takes=lambda now: None, begins=0.0, launchers=None, renewed=True):
        after, clock, self.asked, self.told, self.slept = after or {}, [begins], [], [], []
        self.clock = clock
        self.versions = {**dict.fromkeys(self.names, OLD), **(versions or {})}
        self.launchers = {name: {"version": version, "since": "0"} for name, version in (launchers or {}).items()}
        records, case = {name: {"id": "earlier", "status": "committed"} for name in self.names}, self

        class World(self.job.World):
            now = staticmethod(lambda: clock[0])

            def sleep(self, seconds):
                clock[0] += seconds
                case.slept.append(seconds)

            def not_now(self):
                return why(len(case.asked), clock[0]) if why else None

            def release_jobs(self):
                return super().release_jobs() if getattr(case, "check_releases", False) else []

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
                if what == "renew":
                    case.asked.append((name, "renew"))
                    if renewed:
                        case.launchers[name] = {"version": case.versions[name], "since": "1", "until": clock[0] + (9e9 if renewed == "without T3" else 30)}
                    return None   # the container ended, and the link with it
                if what == "update":
                    case.asked.append((name, *args))
                    if how == "refused":
                        return {"refused": "no room"}
                    if how not in ("good", "never comes back", "goes back"):
                        return {"refused": how}
                    records[name] = {"id": "ours", "status": "pending", "until": clock[0] + 240}
                    return {}
                record, under = records[name], dict(case.launchers.get(name, {}))
                if clock[0] < under.pop("until", 0):
                    return {"answers": None, "launcher": under, **record} if renewed == "without T3" else None
                if record["status"] == "pending" and clock[0] >= record["until"] and how != "never comes back":
                    record["status"] = "rolled-back" if how == "goes back" else "committed"
                    case.versions[name] = OLD if how == "goes back" else NEW
                return {"answers": None if record["status"] == "pending" else case.versions[name], "launcher": under, **record}
        self.job.main([], World())
        log = self.home / ".local/state/agent-ops/t3-nightly.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_two_nights_open_one_stable_release_job(self):
        self.live_here()
        self.check_releases = True
        self.put(self.home / "bin/gh", "#!/bin/sh\nprintf '%s\\n' v0.0.24 v0.0.25 v0.0.26-rc1\n")
        self.put(self.home / ".local/share/chezmoi/scripts/ci-tool-pins.txt", "blood v0.0.24 linux-amd64\n")
        self.put(self.home / ".local/bin/plane-item", (ROOT / "dot_local/bin/executable_plane-item").read_text())
        self.put(self.home / ".local/share/agent-harness/t3-nightly/release_jobs.py", SCRIPT.with_name("release_jobs.py").read_text())
        jobs = []
        request = dict(external_source="blood-release", external_id="request", name="Renamed request",
                       description_html="<p>Request</p><p>Said: source</p><p>Finished when: tested</p>")
        class Board(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, data, status=200):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path.endswith("/projects/"):
                    return self.reply([dict(identifier="AGENT", id="p")])
                if path.endswith("/p/states/"):
                    return self.reply([dict(name="Todo", id="todo")])
                if path.endswith("/p/issues/"):
                    if query == "external_source=blood-release&external_id=request":
                        return self.reply(request)
                    if query == "external_source=blood-release&external_id=v0.0.25":
                        return self.reply(jobs[0]) if jobs else self.reply({}, 404)
                self.reply({}, 400)

            def do_POST(self):
                if not self.path.endswith("/p/issues/"):
                    return self.reply({}, 400)
                item = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                jobs.append(dict(item, sequence_id=2 + len(jobs)))
                self.reply(jobs[-1], 201)

        with http.server.HTTPServer(("127.0.0.1", 0), Board) as board:
            os.environ.update(PLANE_API_KEY="fixture", PLANE_BASE_URL=f"http://127.0.0.1:{board.server_port}",
                              PLANE_WORKSPACE_SLUG="personal")
            thread = threading.Thread(target=board.serve_forever)
            thread.start()
            try:
                self.night()
                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0]["state"], "todo")
                jobs[0]["state"] = "cancelled"
                lines = self.night()
            finally:
                board.shutdown()
                thread.join()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["external_id"], "v0.0.25")
        self.assertEqual(jobs[0]["external_source"], "blood-release")
        self.assertEqual([(line["result"], line.get("item")) for line in lines if line["machine"] == "releases"],
                         [("opened", "AGENT-2")])

    def test_missing_release_pins_leave_updates_running(self):
        folder = self.home / ".local/share/agent-harness/t3-nightly"
        folder.mkdir()
        shutil.copy(SCRIPT.with_name("release_jobs.py"), folder)
        self.check_releases = True
        lines = self.night()
        self.assertIn("FileNotFoundError", lines[-1]["why"])
        self.assertEqual(lines[-1]["machine"], "releases")
        self.assertEqual(lines[-1]["result"], "failed")
        self.assertEqual(self.asked, [(name, NEW) for name in ALL])
        self.assertNotIn("Release check failed", str(self.told))

    def test_a_new_build_reaches_every_machine_in_order_the_same_night(self):
        lines = self.night()
        self.assertEqual(self.asked, [(name, NEW) for name in ALL])
        self.assertEqual([(line["result"], line["before"], line["after"], line["minutes_away"]) for line in lines], [("done", OLD, NEW, 4.0)] * len(ALL))
        self.assertEqual(self.told, [])

    def test_an_agent_host_that_does_not_come_back_stops_the_night_and_is_told(self):
        lines = self.night({"agent-host": "never comes back"})
        self.assertEqual((self.asked, [line["result"] for line in lines]), ([("agent-host", NEW)], ["failed"]))   # accepted is no success, and it is sent once
        self.assertEqual(len(self.told), 1)
        self.assertIn("stopped at agent-host: %s is not there after 30 minutes" % NEW, self.told[0])
        self.assertEqual(self.slept, [15] * 120)   # the 30 minutes
        self.assertFalse((self.job.LOGS / "t3-nightly.unsent").exists())

    def test_personal_warnings_append_to_the_existing_plain_text_queue(self):
        queue = self.job.LOGS / "t3-nightly.unsent"
        self.put(queue, "previous night\n")
        with queue.open() as original:
            with self.assertRaises(SystemExit):
                self.night({"agent-host": "refused"}, takes=lambda now: "offline")
            self.assertEqual(original.read(), queue.read_text())
        self.assertTrue(queue.read_text().startswith("previous night\nThe nightly update"))
        self.assertIn("T3 refused the update", queue.read_text())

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

    def test_a_machine_whose_launcher_is_too_old_is_left_out_and_the_others_go_on(self):
        for says in ("The running t3@%s service launcher cannot update safely. Update manually on the server; nothing was changed." % OLD,   # T3's own words, 0.1.18-nightly.20261224.6746
                     "Run `systemctl restart t3` on the server, then update again. The service still runs an old launcher; nothing was changed.",
                     "The installed service launcher speaks protocol 3, but t3@%s requires protocol 4." % NEW):
            with self.subTest(says):
                self.setUp()
                lines = self.night({"homelab-steward": says})
                self.assertEqual([name for name, _ in self.asked], self.names)
                self.assertEqual([line["result"] for line in lines], ["done", "left out"] + ["done"] * (len(ALL) - 2))
                self.assertEqual(self.versions, {**dict.fromkeys(ALL, NEW), "homelab-steward": OLD})
                self.assertNotIn("programs", lines[1])
                self.assertEqual(len(self.told), 1)
                self.assertIn("homelab-steward was left out: T3 refused the update to %s: %s The night went on with the others." % (NEW, says), self.told[0])

    def test_a_launcher_older_than_its_t3_is_renewed_before_the_new_build_is_asked_for(self):
        lines = self.night(launchers={**dict.fromkeys(ALL, "0.1.18-nightly.20261221.6587"), "omarchy": OLD})   # omarchy's fits
        self.assertEqual(self.asked, [ask for name in ALL[:-1] for ask in ((name, "renew"), (name, NEW))] + [("omarchy", NEW)])
        self.assertEqual([(line["result"], line.get("launcher"), line.get("launcher_minutes"), line["minutes_away"]) for line in lines], [("done", OLD, 0.5, 4.0)] * (len(ALL) - 1) + [("done", None, None, 4.0)])
        self.assertEqual(self.told, [])

    def test_a_google_job_no_hook_could_name_is_told_and_holds_nothing_up(self):
        runs = "orchestration_v2_projection_runs"
        for thread, program, status, at in [("workflow:job", "antigravity", "completed", "2026-12-30T01"), ("workflow:job", "antigravity", "completed", "2026-12-30T03"),
                                            ("workflow:stopped", "antigravity", "interrupted", "2026-12-30T04"), ("workflow:claude", "claudeAgent", "completed", "2026-12-30T04"), ("mcp:main", "antigravity", "completed", "2026-12-30T04")]:
            t3_store.add(self.home / ".t3", runs, thread_id=thread, provider_instance_id=program, status=status, requested_at=at + ":00:00.000Z", completed_at=at + ":10:00.000Z")
        rows = self.home / ".local/state/pace-check/log.jsonl"
        def line(at, action="hook", harness="antigravity", time=":00:02.5Z"):
            return json.dumps({"utc": at + time, "action": action, "harness": harness, "thread": "workflow:job"}) + "\n"
        for text, result in ((None, "unknown"), (line("2026-12-30T01"), "unknown"), (line("2026-12-30T03", "release"), "unknown"), (line("2026-12-30T03", harness="codex"), "unknown"), (line("2026-12-30T04"), "unknown"), (line("2026-12-30T03", time=":10:00.500Z"), "unknown"), (line("2026-12-30T03"), "known"), ("not json workflow:job \"workflow:job\"", "failed")):
            with self.subTest(text=text):
                rows.parent.mkdir(parents=True, exist_ok=True)
                if text:
                    rows.write_text(text)
                before = len(self.lines_of_the_night())
                self.night()
                new = self.lines_of_the_night()[before:]
                self.assertEqual([r["result"] for r in new if r["machine"] == "google-hooks"], [result])
                self.assertEqual([(r["machine"], r["result"], r["after"]) for r in new if r["machine"] != "google-hooks"], [(name, "done", NEW) for name in self.names])
                words = {"unknown": "did not know the chat of its last job (2026-12-30T03", "failed": "did not run: JSONDecodeError"}
                self.assertEqual([words[result] in told for told in self.told], [True]) if result in words else self.assertEqual(self.told, [])

    def test_a_night_whose_t3_record_has_moved_says_that_the_google_look_did_not_run(self):
        rows = self.home / ".local/state/pace-check/log.jsonl"
        rows.parent.mkdir(parents=True)
        rows.write_text("{}\n")
        self.night()
        self.assertEqual(["did not run: OperationalError" in told for told in self.told], [True])

    def lines_of_the_night(self):
        log = self.home / ".local/state/agent-ops/t3-nightly.jsonl"
        return [json.loads(text) for text in log.read_text().splitlines()] if log.exists() else []

    def test_a_night_without_a_new_build_restarts_nothing(self):
        self.night(versions=dict.fromkeys(ALL, NEW), launchers=dict.fromkeys(ALL, OLD))
        self.assertEqual(self.asked, [])

    def test_a_launcher_that_does_not_restart_stops_the_night_before_any_update(self):
        line, = self.night(launchers={"agent-host": "0.1.18-nightly.20261221.6587"}, renewed=False)
        self.assertEqual((line["result"], self.asked), ("failed", [("agent-host", "renew")]))
        self.assertIn("the launcher did not restart", self.told[0])

    def test_a_t3_that_stays_away_after_the_renewal_stops_the_night_and_is_told_once(self):
        line, = self.night(launchers=dict.fromkeys(ALL, "0.1.18-nightly.20261221.6587"), renewed="without T3")
        self.assertEqual((line["result"], line["after"], self.asked, len(self.told)), ("failed", None, [("agent-host", "renew")], 1))
        self.assertIn("It stopped at agent-host: T3 does not answer under a new launcher 30 minutes after its restart", self.told[0])

    def test_another_trouble_with_the_launcher_stops_the_night(self):
        for says in ("Could not ask the service launcher to activate the prepared update.",   # T3's own words too: it does not say that nothing was changed, or does not know the launcher's age
                     "Could not verify that the running service launcher can update safely. Update manually on the server; nothing was changed."):
            with self.subTest(says):
                self.setUp()
                line, = self.night({"agent-host": says})
                self.assertEqual((line["result"], [name for name, _ in self.asked]), ("failed", ["agent-host"]))
                self.assertIn("It stopped at agent-host: T3 refused the update to %s: %s" % (NEW, says), self.told[0])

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
        self.assertEqual([(line["machine"], line["result"]) for line in lines], [("agent-host", "done"), ("homelab-steward", "done"), ("budget-steward", "skipped")])
        self.assertEqual(({line["run"] for line in lines}, self.told), ({self.job.RUN}, []))

    def test_a_machine_with_the_newest_build_gets_only_its_programs(self):
        lines = self.night(versions={"agent-host": NEW, "homelab-steward": "0.1.19-nightly.20261225.6800"})
        self.assertEqual([name for name, _ in self.asked], ["budget-steward", "omarchy"])
        self.assertEqual([len(line.get("programs", [])) for line in lines], [1, 1, 0, 1])   # the budget steward's programs are part of its image

    def test_a_program_that_fails_is_told_and_does_not_stop_the_order(self):
        lines = self.night(programs=[{"program": "claudeAgent", "result": "left", "why": "Active turns"}, {"program": "pi", "result": "failed", "why": "exit 1"}])
        self.assertEqual([line["result"] for line in lines], ["done"] * len(ALL))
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
        self.assertEqual(([line["machine"] for line in self.night()], self.asked), (ALL, [(name, NEW) for name in ALL]))

    def test_every_agent_with_a_pod_of_its_own_in_the_register_is_in_the_list(self):
        agents = json.loads((ROOT / "dot_local/share/agent-harness/agents.json").read_text())["agents"]
        pods = {(a["workload"]["namespace"], "deploy/" + a["workload"]["name"]) for a in agents if a["host"].startswith("own-pod:")}
        rows = json.loads((ROOT / CONFIG / "t3-nightly.json").read_text())["machines"]
        self.assertEqual({(row["name"], row["pod"]) for row in rows if "pod" in row}, pods | {("agent-host", "deploy/agent-host")})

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
        for command, machines in (("touch ~/" + OFF, []), ("rm ~/" + OFF, ALL)):
            self.assertIn("```sh\n%s\n```" % command, guide)
            subprocess.run(["sh", "-c", command], check=True)
            timer.unlink(missing_ok=True)   # somebody stopped it too
            done = subprocess.run(["chezmoi", "--source", str(source), "--destination", str(self.home), "--config", str(self.home / "chezmoi.json"), "--persistent-state",
                                   str(self.home / "chezmoi.state"), "apply", "--force", "--no-tty"], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, timer.exists()), (0, True), done.stderr)
            self.assertEqual([line["machine"] for line in self.night()], machines)


class Checks(Case):
    def test_settings_notices_name_only_changed_holds_and_every_failure(self):
        previous = ["~/a"]
        failure = {"result": "failed", "why": "pull failed"}
        self.assertEqual(self.job.work_notice({"held": previous}, previous), [])
        self.assertEqual(self.job.work_notice({"held": []}, previous), [])
        self.assertIn("~/b", self.job.work_notice({"held": ["~/b"]}, previous)[0])
        warning, = self.job.work_notice(failure, previous)
        self.assertIn("pull failed", warning)
        self.assertNotIn("~/a", warning)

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
        for state, copy in (("detaching", "stopping"), ("detached", "stopped"), ("attaching", "stopped"), ("attaching", "starting")):   # an app that restarts, step by step
            restarts, at = [{"metadata": {"name": "v1"}, "status": {"state": state}}], {"status": {"currentState": copy}}
            self.assertIsNone(self.job.reason([], restarts, [{**replica(), **at}], "here", "inactive"))
            self.assertIn("no whole copy", self.job.reason([], restarts, [{**replica("here"), **at}], "here", "inactive"))
        for copies, of in (([{**replica(failedAt="y"), **stopped}], unused), ([{**replica("here"), **stopped}], unused), ([{**replica(), **stopped}], volumes),
                           ([{**replica(), **stopped, "metadata": {"deletionTimestamp": "z"}}], unused), ([{**replica(), "metadata": {"deletionTimestamp": "z"}}], volumes),
                           ([{**replica(), "status": {"currentState": "error"}}], unused), ([{**replica(), "status": {"currentState": "unknown"}}], unused)):
            self.assertIn("no whole copy", self.job.reason([], of, copies, "here", "inactive"))
        self.assertIsNone(self.job.reason([], volumes, [replica()], "here", "failed"))
        for jobs, backup in ((busy, "inactive"), ([], "activating"), ([], "active"), ([], "deactivating"), ([], "")):   # no word from systemd is no yes
            self.assertEqual(self.job.reason(jobs, volumes, [replica()], "here", backup), "a backup runs")

    def test_a_running_backup_of_this_computer_is_seen(self):
        """The real question to systemd, for the real unit (installed from the homelab repo as Type=oneshot). A oneshot unit is "activating" while it runs, and `is-active` calls that no."""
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
        self.assertEqual(((self.home / "sent").read_text(), unsent.exists()), ("thread send the-coordinator -\nThe nightly update stopped.\nJob: checks\nSeat: as the-coordinator", False))

    def test_a_cluster_that_does_not_answer_says_no(self):
        world = self.job.World()
        world.kubectl = lambda *args, **more: ""   # what it gives when no machine of the cluster can be reached
        world.at_its_hour = True
        with self.assertRaisesRegex(self.job.Failed, "the cluster does not answer"):
            world.not_now()

    def test_a_night_counts_only_when_it_begins_at_the_hour_of_the_timer(self):
        """With systemd's own words: the timer as delivered, and one with another hour. Not when an install after the hour made systemd start it."""
        timer = self.home / ".config/systemd/user/t3-nightly.timer"
        self.put(timer, "")
        delivered = next(line for line in (ROOT / "dot_config/systemd/user/t3-nightly.timer").read_text().splitlines() if line.startswith("OnCalendar="))
        self.live_here()
        for hour in (delivered, "OnCalendar=*-*-* 05:30:00"):
            self.put(self.home / "bin/systemctl", "#!/bin/sh\ncase \"$*\" in *TimersCalendar*t3-nightly.timer*) echo '{ %s ; next_elapse=Fri 2026-12-25 05:30:00 PST }' ;; esac\n" % hour)
            at = next(t for t in range(0, 172800, 60) if time.strftime("%H:%M:%S", time.localtime(t)) in hour)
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
    """The stand-in T3. `server.answer` is what its next request gets, or a function of the request's name; None ends the link."""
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
            return self.reply(200, {"serverVersion": self.server.version}) if self.server.version else self.reply(503, {})
        assert self.path == "/ws?orchestrationProtocol=2&wsTicket=" + TICKET, self.path
        self.send_response(101)
        self.end_headers()
        self.close_connection = True
        asked = json.loads(self.read()[1])
        self.server.asked.append((asked["tag"], asked["payload"]))
        self.write(b"there?", 9)
        self.write(b'[{"_tag": "Ping"}]')
        assert [self.read(), self.read()] == [(10, b"there?"), (1, b'{"_tag":"Pong"}')]
        answer = self.server.answer(asked["tag"]) if callable(self.server.answer) else self.server.answer
        if answer:
            text = json.dumps({"_tag": "Exit", "requestId": "1", "exit": answer}).encode()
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


class WithT3(Case):
    def setUp(self):
        super().setUp()
        self.t3 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), T3)
        self.t3.daemon_threads, self.t3.asked, self.t3.answer, self.t3.version = True, [], None, OLD
        threading.Thread(target=self.t3.serve_forever, daemon=True).start()
        self.addCleanup(self.t3.server_close)
        self.addCleanup(self.t3.shutdown)
        self.base, self.said = self.home / ".t3", ""

    def tearDown(self):   # no login in what it says or leaves behind
        self.assertNotIn("must-stay-secret", self.said + "".join(path.read_text(errors="replace") for path in self.home.rglob("*") if path.is_file() and path != self.tool))


class Requests(WithT3):
    def setUp(self):
        super().setUp()
        self.put(self.base / "runtime/service-state.json", json.dumps({"activeVersion": OLD, "update": {"id": "one", "status": "committed"}}))
        self.put(self.base / "userdata/settings.json", json.dumps({"providerInstances": {"second": {}}}))
        self.tool = self.base / "runtime/versions" / OLD / "t3"
        self.put(self.tool, '#!/bin/sh\necho "$*" >> "$HOME/t3.calls"\necho %s\n' % LOGIN)
        self.put(self.home / "bin/mise", '#!/bin/sh\necho "$*" >> "$HOME/mise.calls"\n[ "$1 $2" != "upgrade cursor-agent" ] || { echo broken >&2; exit 1; }\n[ "$1" != where ] || echo "$HOME/installs/$2/1.6.3"\n[ "$1" != current ] || echo 1.6.4\n')

    def there(self, *args):
        env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % (self.home / "bin"), "T3CODE_PORT": str(self.t3.server_port)}
        done = subprocess.run([sys.executable, "-I", "-", "there", *args], input=SCRIPT.read_text(), env=env, capture_output=True, text=True, timeout=60)
        self.said += done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_look(self):
        self.assertEqual(self.there("look"), {"answers": OLD, "launcher": {}, "id": "one", "status": "committed"})

    @unittest.skipUnless(sys.platform == "linux", "a Mac has no /proc")
    def test_the_launcher_of_this_t3_is_seen_and_ended_and_no_other(self):
        def start(base):   # its own words: <base>/runtime/versions/<version>/t3 __service-launcher
            self.put(base / "__service-launcher", "import signal\nprint(flush=True)\nsignal.pause()\n")
            process = subprocess.Popen([str(base / "runtime/versions" / OLD / "t3"), "__service-launcher"], executable=sys.executable, cwd=base, stdout=subprocess.PIPE)
            self.addCleanup(process.stdout.close)
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
            process.stdout.readline()
            return process
        ours, other = start(self.base), start(self.home / "other")
        seen = self.there("look")["launcher"]
        self.assertEqual((seen["pid"], seen["version"]), (ours.pid, OLD))
        self.there("renew")
        self.assertEqual((ours.wait(10), other.poll()), (-signal.SIGTERM, None))
        self.t3.shutdown()
        self.t3.server_close()
        self.assertEqual(self.there("look")["answers"], None)

    def test_the_update_is_the_request_of_t3s_button_sent_once_with_a_login_of_one_right(self):
        self.t3.answer = {"_tag": "Success", "value": {}}
        self.assertEqual(self.there("update", NEW), {})
        self.assertEqual(self.t3.asked, [("server.updateServer", {"targetVersion": NEW})])
        self.assertEqual((self.home / "t3.calls").read_text(), "auth session issue --base-dir %s --token-only --ttl 11m --scope environment:maintain --label t3-nightly\n" % self.base)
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


class WorkComputer(WithT3):
    """The night of the work computer, from its clock to the requests, against a stand-in for T3's desktop app. It has no service record, and its `t3` is the one the app writes to ~/.t3/bin."""
    def setUp(self):
        super().setUp()
        self.live_here()
        os.environ.update(T3CODE_PORT="1", PATH="%s:%s" % (self.base / "bin", os.environ["PATH"]))   # only server-runtime.json knows the port
        self.put(self.base / "userdata/server-runtime.json", json.dumps({"port": self.t3.server_port}))
        self.tool, self.brings, self.commit, self.takes, self.limits = self.base / "bin/t3", NEW, None, {}, {}
        self.opens, self.job.LOOKS = 0, 12   # each look starts a program, so there are fewer of them
        self.put(self.tool, """#!/bin/sh
case "$1" in
  auth) echo "$*" >> "$HOME/logins"; echo %s ;;
  *) [ -e "$HOME/t3.is.up" ] || { echo "T3 is not running" >&2; exit 1; }; cat >> "$HOME/told" ;;
esac
""" % LOGIN)
        self.put(self.home / "bin/osascript", '#!/bin/sh\n[ ! -e "$HOME/told" ] || exit 1\nfor last; do :; done\necho "$last" >> "$HOME/notices"\n')
        self.put(self.home / "bin/caffeinate", '#!/bin/sh\necho "$*" >> "$HOME/awake"\n')
        self.put(self.home / ".local/state/agent-ops/coordinator-thread-id", "the-coordinator\n")
        self.put(self.home / "bin/zsh", '#!/bin/sh\n[ "$1" = -lc ] && exec sh -c "$2"\n')
        self.update_of_our_files()
        self.chats = self.base / "userdata/statev2.sqlite"
        with contextlib.closing(sqlite3.connect(self.chats)) as database:
            database.executescript("pragma journal_mode = wal; create table chats (text); insert into chats values ('hello');")
        self.copy = self.home / "t3-copy/statev2.sqlite"
        self.t3.answer, self.state = self.app, {"status": "succeeded", "message": "Provider updated."}
        self.program("cursor", None, can=False)
        script, room = self.home / "t3_nightly.py", "\nROOM = 5 * 10 ** 9 "
        self.assertEqual(SCRIPT.read_text().count(room), 1)
        self.put(script, SCRIPT.read_text().replace(room, "\nROOM = 0 "))   # the free space of the computer that runs the tests is not what they are about
        self.job.__file__ = str(script)

    def app(self, tag):
        """What the desktop app does: get the build ready, then install it, which ends the link. The link also ends when the login does."""
        if tag == "server.updateServer":
            login = self.left("logins").splitlines()[-1]
            if self.takes.get("update", 0) >= 60 * int(login.split("--ttl ")[1].split("m ")[0]):
                return None
            return {"_tag": "Success", "value": {"targetVersion": NEW, "method": "desktop-app", "desktopUpdateToken": "prepared-one"}}
        if tag == "server.updateProvider":
            return {"_tag": "Success", "value": {"providers": [{"instanceId": path.stem, "version": "1.1", "updateState": self.state} for path in (self.base / "caches").glob("*.json")]}}
        if not self.commit:
            self.t3.version = self.brings
        return self.commit

    def night(self, hour=3, minute=0, up_after=0, **world):
        """The last line of the log. T3 takes messages `up_after` seconds after the start."""
        start = time.mktime((2026, 12, 24, hour, minute, 0, 0, 0, -1))
        self.clock = clock = [start]
        up = self.home / "t3.is.up"

        class Mac(self.job.Mac):
            now = staticmethod(lambda: clock[0])

            def sleep(world, seconds):
                clock[0] += seconds * 10
                self.opens -= 1
                if not self.opens:
                    self.t3.version = NEW
                if clock[0] - start >= up_after:
                    up.touch()

            def call(world, row, what, *args, seconds=60):
                said = super().call(row, what, *args, seconds=seconds)
                self.limits[what] = seconds
                clock[0] += self.takes.get(what, 0)
                return said

            def stay_awake(world):
                started = super().stay_awake()
                if started:   # the stand-in only writes a line
                    started.wait()

            def newest(world):
                return NEW
        up.unlink(missing_ok=True)
        if not up_after:
            up.touch()
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.job.main(["mac"], Mac())
        self.said += said.getvalue()
        lines = [line for line in self.lines() if line["machine"] != "files"]
        return lines[-1] if lines else None

    def lines(self):
        log = self.job.LOGS / "t3-nightly.jsonl"
        rows = []
        for line in log.read_text().splitlines() if log.exists() else []:
            with contextlib.suppress(json.JSONDecodeError):
                rows.append(json.loads(line))
        return rows

    def files(self):
        return [line for line in self.lines() if line["machine"] == "files"]

    def update_of_our_files(self, *held, code=0, says="dotfiles-update: applied 1 file(s)", more=None):
        """A stand-in for dotfiles-update, with the log line that the real one writes."""
        row = {"source_was": "aaa", "source_now": "bbb", "applied": ["~/one"], "scripts": [] if held else [{"name": "10_x.sh", "exit": 0}], "held": [{"path": path, "reason": "edited here"} for path in held], "exit": code, **(more or {})}
        self.put(self.home / "bin/dotfiles-update", """#!/bin/sh
echo "$#" >> "$HOME/updates"
mkdir -p "$HOME/.local/state/dotfiles-update"
echo '%s' >> "$HOME/.local/state/dotfiles-update/log.jsonl"
echo '%s'
exit %d
""" % (json.dumps(row), says, code))

    def program(self, name, command, can=True):
        """What T3 has saved about a program, and how it would update it."""
        self.put(self.base / "caches" / (name + ".json"), json.dumps({"instanceId": name, "driver": name, "enabled": True, "installed": True, "version": "1.0",
                                                                      "versionAdvisory": {"canUpdate": can, "updateCommand": command}}))

    def left(self, name):
        path = self.home / name
        return path.read_text() if path.exists() else ""

    def failure(self, why):
        """Told once on the screen and once to the Coordinator. Forgotten here, for the next night of a test."""
        for name in ("notices", "told"):
            text = self.left(name)
            self.assertEqual((text.count("It stopped at "), text.count("It stopped at work-computer: " + why)), (1, 1), text)
            (self.home / name).unlink()

    def asked(self):
        return [tag for tag, _ in self.t3.asked]

    def test_a_newer_version_is_installed_after_a_copy_and_the_night_after_asks_nothing(self):
        line = self.night()
        self.assertEqual(self.t3.asked, [("server.updateServer", {"targetVersion": NEW}), ("server.commitDesktopUpdate", {"requestId": "prepared-one"})])
        self.assertEqual((line["machine"], line["result"], line["before"], line["after"]), ("work-computer", "done", OLD, NEW))
        self.assertEqual(line["programs"], [{"program": "cursor", "before": "1.0", "result": "left", "why": "T3 does not say that it can update it"}])
        with contextlib.closing(sqlite3.connect(self.copy)) as copy:
            self.assertEqual(copy.execute("select text from chats").fetchall(), [("hello",)])
        self.assertEqual([path.stat().st_mode & 0o777 for path in (self.copy.parent, self.copy)], [0o700, 0o600])
        self.copy.unlink()
        line = self.night()
        self.assertEqual((line["result"], line["after"], len(self.t3.asked), self.copy.exists()), ("done", NEW, 2, False))
        self.assertEqual((self.left("notices"), self.left("told"), len(self.lines()) - len(self.files())), ("", "", 2))

    def test_the_app_may_install_something_newer_than_asked(self):
        self.brings = "0.1.18-nightly.20261225.6733"
        self.assertEqual((self.night()["after"], self.left("told")), (self.brings, ""))

    def test_t3_updates_the_programs_in_the_home_folder_and_no_other(self):
        """The employer's: linked from outside, by Homebrew, in npm's folder of the system, or not found at all."""
        outside = Path(tempfile.mkdtemp(prefix="t3-nightly-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        for place in (outside / "bin/tool", outside / "bin/brew", self.home / "own programs/tool", self.home / "npm/lib/tool", self.home / ".local/share/mise/installs/codex/1.0/codex"):
            self.put(place, "")
        for link, target in ((".local/bin/tool", self.home / "own programs/tool"), (".local/bin/theirs", outside / "bin/tool"), (".local/share/mise/installs/codex/latest", Path("1.0")),
                             (".local/share/mise/installs/theirs/latest", outside / "bin")):
            (self.home / link).parent.mkdir(parents=True, exist_ok=True)
            (self.home / link).symlink_to(target)
        own = {"native": "%s/.local/bin/tool update" % self.home, "quoted": "'%s/own programs/tool' update" % self.home, "npm": "npm install -g --prefix %s/npm @a/tool@latest" % self.home, "mise": "mise upgrade codex", "by-t3-itself": None}
        theirs = {"linked": "%s/.local/bin/theirs update" % self.home, "brew": "%s/bin/brew upgrade --cask tool" % outside, "npm-theirs": "npm install -g --prefix %s tool@latest" % outside,
                  "mise-linked": "mise upgrade theirs", "mise-elsewhere": "mise upgrade nowhere", "gone": "%s/gone update" % self.home, "bare": "brew upgrade tool", "bun": "bun i -g tool@latest", "pnpm": "pnpm add -g tool@latest", "yarn": "yarn global add tool@latest", "volta": "volta install tool@latest", "empty": "", "half": "%s/.local/bin/tool %s/bin/tool update" % (self.home, outside)}
        for name, command in {**own, **theirs}.items():
            self.program(name, command)
        self.program("manual", "sudo port upgrade tool", can=False)
        for asked_first in (2, 0):   # after an update of T3, and on a night when it already was on the newest build
            self.t3.asked.clear()
            line = self.night()
            self.assertEqual({row["program"]: (row["result"], row.get("after") or row["why"]) for row in line["programs"]},
                             {**dict.fromkeys(own, ("done", "1.1")), **dict.fromkeys(theirs, ("left", "not seen in the home folder, so perhaps the employer's")),
                              **dict.fromkeys(("manual", "cursor"), ("left", "T3 does not say that it can update it"))})
            self.assertEqual(self.t3.asked[asked_first:], [("server.updateProvider", {"provider": name, "instanceId": name}) for name in sorted(own)])
        self.assertEqual((line["result"], self.left("notices"), self.left("told")), ("done", "", ""))

    def test_antigravity_is_updated_only_where_it_lies_in_the_home_folder(self):
        """`agy update` names no place. T3 offers it for ~/.local/bin/agy alone."""
        outside, agy = Path(tempfile.mkdtemp(prefix="t3-nightly-outside-")), self.home / ".local/bin/agy"
        self.addCleanup(shutil.rmtree, outside, True)
        self.program("antigravity", "agy update")
        left = ("left", "not seen in the home folder, so perhaps the employer's")

        def row():
            return next((row["result"], row.get("after") or row["why"]) for row in self.night()["programs"] if row["program"] == "antigravity")
        self.assertEqual(row(), left)   # not there
        self.put(outside / "agy", "")
        agy.parent.mkdir(parents=True, exist_ok=True)
        agy.symlink_to(outside / "agy")
        self.assertEqual((row(), "server.updateProvider" in self.asked()), (left, False))
        agy.unlink()
        self.put(agy, "")
        self.assertEqual((row(), self.asked()[-1]), (("done", "1.1"), "server.updateProvider"))

    def own_program(self):
        self.put(self.home / "tool", "")
        self.program("codex", "%s/tool update" % self.home)

    def test_a_program_in_use_waits_and_one_that_fails_is_told_and_the_night_is_done(self):
        self.own_program()
        for message, result in (("Active turns or a running server are using this provider.", "left"), ("exit 1", "failed")):
            self.assertEqual(self.left("told"), "")
            self.state = {"status": "failed", "message": message}
            line = self.night()
            self.assertEqual((line["result"], line["programs"][0]["result"], line["programs"][0]["why"]), ("done", result, message))
        for name in ("notices", "told"):
            self.assertEqual(self.left(name).count("codex could not be updated on work-computer: exit 1."), 1)

    def test_the_programs_are_updated_when_the_app_is_not_offered_the_build_or_opens_after_five(self):
        self.own_program()
        self.takes = {"install": 6 * 3600}
        self.assertEqual((self.night()["programs"][0]["result"], self.asked()[-1]), ("done", "server.updateProvider"))
        self.t3.version = OLD
        app = self.app
        self.t3.answer = lambda tag: app(tag) if tag == "server.updateProvider" else {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"reason": "The desktop app found no build of %s." % NEW}}]}
        line = self.night()
        self.assertEqual((line["result"], line["programs"][0]["result"], self.asked()[-1]), ("skipped", "done", "server.updateProvider"))
        self.t3.answer, self.takes, before = self.app, {"update": 6 * 3600}, len(self.t3.asked)
        self.assertNotIn("programs", self.night())   # too late for T3: the whole night is left out
        self.assertEqual(self.asked()[before:], ["server.updateServer"])

    def test_the_mac_is_kept_awake_only_while_the_job_updates(self):
        self.night(9)
        self.assertEqual(self.night()["result"], "done")
        self.assertEqual(self.left("awake"), "-i -t 7200 -w %d\n" % os.getpid())
        self.night()   # nothing new, but the programs are updated
        self.assertEqual(len(self.left("awake").splitlines()), 2)

    def test_without_caffeinate_the_night_goes_on(self):
        (self.home / "bin/caffeinate").write_text("no program")
        self.assertEqual(self.night()["result"], "done")

    def test_the_end_of_the_job_does_not_wait_for_caffeinate(self):
        # real-clock: the launcher must exit with its pipes closed while caffeinate remains alive
        self.put(self.home / "bin/caffeinate", "#!/bin/sh\nexec sleep 300\n")
        job = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import t3_nightly; print(t3_nightly.Mac().stay_awake().pid)", str(self.home)],
                             capture_output=True, text=True, timeout=60)   # it also ends only when nobody holds its output any more
        if job.stdout.strip().isdigit() and int(job.stdout) > 1:
            os.kill(int(job.stdout), signal.SIGKILL)   # it was still there after the job had ended
        self.assertEqual((job.returncode, job.stderr), (0, ""))
        self.assertGreater(int(job.stdout), 1)

    def test_a_slow_download_gets_the_twenty_minutes_t3_allows(self):
        listens = []
        self.job.ask = lambda tag, payload, right, seconds: listens.append(seconds)
        self.job.update(NEW)
        self.job.install("prepared-one")
        self.assertEqual(listens, [21 * 60, 90])
        self.night()
        for what, seconds in zip(("update", "install"), listens):
            self.assertGreaterEqual(self.limits[what], seconds + 120)   # it gets a login first
        self.put(self.base / "runtime/service-state.json", json.dumps({"activeVersion": OLD}))
        self.job.update(NEW)
        self.assertEqual(listens[2], 600)   # a T3 that runs as a service keeps its time

    def test_the_login_lasts_through_a_long_download_which_is_no_time_away(self):
        for minutes in (12, 20):
            self.t3.version, self.takes = OLD, {"update": minutes * 60}
            line = self.night()
            self.assertEqual((line["result"], line["after"]), ("done", NEW))
            self.assertLess(line["minutes_away"], 5)

    def test_a_mac_that_slept_before_the_install_leaves_t3_alone_in_the_working_day(self):
        for takes in ({"update": 6 * 3600}, {"copy": 6 * 3600}, {"copy": 2 * 3600}):   # it is 09:00, or just 05:00
            self.takes = takes
            line = self.night()
            self.assertEqual((line["result"], line["why"], line["after"]), ("skipped", "it was 05:00 or later before the install", OLD))
        self.assertEqual((self.asked(), self.left("notices"), self.left("told")), (["server.updateServer"] * 3, "", ""))
        self.takes = {"copy": 2 * 3600 - 60}
        self.assertEqual(self.night()["result"], "done")

    def test_a_sleep_while_t3_opens_again_does_not_use_up_the_waiting(self):
        self.brings, self.opens, self.takes = None, 3, {"install": 6 * 3600}
        self.assertEqual((self.night()["result"], self.left("told")), ("done", ""))

    def test_a_download_without_an_answer_is_told_and_nothing_is_installed(self):
        self.t3.answer = None
        self.assertEqual((self.night()["result"], self.asked()), ("failed", ["server.updateServer"]))
        self.failure("T3 did not say that %s is ready to install" % NEW)

    def test_a_night_missed_in_sleep_is_left_out(self):
        for hour, minute in ((9, 0), (4, 0), (2, 59)):
            line = self.night(hour, minute)
            self.assertEqual((line["result"], line["why"]), ("skipped", "it is not between 03:00 and 04:00"))
        self.assertEqual((self.t3.asked, self.copy.exists(), self.left("told"), self.left("notices")), ([], False, "", ""))
        self.assertEqual(self.night(3, 59)["result"], "done")

    def test_updates_switched_off_by_the_company_are_told_once_and_not_tried_again(self):
        self.t3.answer = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"reason": "Updates are switched off by your organization."}}]}
        self.assertEqual(self.night()["result"], "failed")
        self.assertEqual(self.asked(), ["server.updateServer"])
        self.failure("T3 refused the update to %s: Updates are switched off by your organization." % NEW)

    def test_a_t3_that_does_not_come_back_is_on_the_screen_at_once_and_told_later(self):
        """The stand-in for the screen refuses a notice that comes after the message."""
        self.brings = None
        line = self.night(up_after=3 * 3600)
        self.assertEqual((line["result"], self.asked()), ("failed", ["server.updateServer", "server.commitDesktopUpdate"]))
        self.failure("%s is not there after 3 minutes. T3 was left alone" % NEW)

    def test_an_install_that_fails_is_told(self):
        self.commit = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"reason": "The app could not install it."}}]}
        self.night()
        self.failure("T3 refused the update to %s: The app could not install it." % NEW)

    def test_a_build_the_app_is_not_offered_yet_and_a_closed_app_are_skipped_without_a_message(self):
        for why in ("The T3 Code desktop app on this machine is already up to date on %s." % OLD, "The desktop app found no build of %s." % NEW):
            self.t3.answer = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"reason": why}}]}
            line = self.night()
            self.assertEqual((line["result"], line["why"]), ("skipped", why))
        (self.base / "userdata/server-runtime.json").unlink()   # the app removes it when it is closed
        line = self.night()
        self.assertEqual((line["result"], line["why"], len(self.t3.asked)), ("skipped", "T3 is not open", 2))
        self.assertEqual((self.left("notices"), self.left("told")), ("", ""))

    def test_without_a_good_copy_nothing_is_updated_and_the_last_copy_stays(self):
        self.put(self.copy, "the last good one")
        self.job.ROOM = 10 ** 18
        self.assertEqual(self.job.copy(), {"failed": "not enough room"})
        with contextlib.closing(sqlite3.connect(self.chats)) as database:   # it opens and can be copied, but it is not whole
            database.executescript("insert into chats values (null); pragma writable_schema = on; update sqlite_master set sql = 'CREATE TABLE chats (text not null)';")
        for why in ("NULL value in chats.text", "DatabaseError: "):
            self.assertEqual((self.night()["result"], self.t3.asked), ("failed", []))
            self.failure("there is no good copy of the chats (" + why)
            self.assertEqual([(path.name, path.read_text()) for path in self.copy.parent.iterdir()], [("statev2.sqlite", "the last good one")])
            self.chats.write_bytes(b"x" * 8192)
        shutil.rmtree(self.copy.parent)
        self.put(self.copy.parent, "a file in the way")   # the step ends without a word
        self.assertEqual((self.night()["result"], self.t3.asked), ("failed", []))
        self.failure("there is no good copy of the chats (no answer)")

    def test_the_off_file_works_there_too(self):
        self.put(self.home / OFF, "")
        self.assertEqual((self.night(), self.t3.asked, self.left("updates")), (None, [], ""))

    def test_our_files_are_updated_once_a_night_after_t3_also_when_t3_failed(self):
        self.night()
        self.assertEqual([line["machine"] for line in self.lines()], ["work-computer", "files"])
        line, = self.files()
        self.assertEqual((line["run"], line["minutes"]), (self.lines()[0]["run"], 0))
        self.assertEqual({key: line[key] for key in ("result", "before", "after", "applied", "scripts", "held")},
                         {"result": "done", "before": "aaa", "after": "bbb", "applied": 1, "scripts": ["10_x.sh"], "held": []})
        self.assertEqual((self.left("updates"), self.left("told"), self.left("notices")), ("0\n", "", ""))
        self.brings = OLD
        self.t3.version = OLD
        self.assertEqual((self.night()["result"], self.files()[-1]["result"], len(self.files())), ("failed", "done", 2))

    def test_a_file_changed_there_is_named_once_and_again_only_when_the_list_changes(self):
        for held, told in ((["~/a"], 1), (["~/a"], 1), (["~/b", "~/a"], 2), ([], 2), (["~/a"], 3)):
            self.update_of_our_files(*held, code=3 if held else 0)
            self.night()
            self.assertEqual((self.files()[-1]["held"], self.left("told").count("were changed on this computer")), (sorted(held), told))
        self.assertIn("left them as they are: ~/a, ~/b.", self.left("told"))

    def test_an_update_of_our_files_that_fails_is_told_each_night_with_its_last_words(self):
        self.update_of_our_files(code=1, says="dotfiles-update: the pull failed")
        for nights in (1, 2):
            self.assertEqual(self.night()["result"], "done")
            line = self.files()[-1]
            self.assertEqual((line["result"], line["why"], self.left("told").count("The nightly update of our set-up failed: dotfiles-update: the pull failed.")), ("failed", "dotfiles-update: the pull failed", nights))

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi applies the files")
    def test_a_broken_remote_is_reported_on_both_nights(self):
        self.real_update()
        (self.home / "upstream").rename(self.home / "offline")
        for night in (1, 2):
            self.night()
            self.assertEqual(self.files()[-1]["result"], "failed")
            self.assertEqual(self.left("told").count("The nightly update of our set-up failed: pull failed."), night)

    def four_am(self):
        utc = time.gmtime()
        four_am = "UTC%d:%02d" % ((utc.tm_hour - 4) % 24, utc.tm_min)
        return dict(os.environ, TZ=four_am)

    def run_files_night(self):
        (self.home / "t3.is.up").touch()
        return subprocess.run([sys.executable, "-I", self.job.__file__, "mac"], env=self.four_am(), capture_output=True, text=True, timeout=30)

    def test_restarting_during_the_desktop_notice_delivers_the_hold_once(self):
        self.update_of_our_files("~/a", code=3)
        self.put(self.home / "bin/osascript", '#!/bin/sh\nkill -KILL "$PPID"\n')
        self.assertNotEqual(self.run_files_night().returncode, 0)
        self.assertEqual(([row["result"] for row in self.files()], self.left("told")), (["held"], ""))
        self.put(self.home / "bin/osascript", "#!/bin/sh\nexit 0\n")
        self.assertEqual(self.run_files_night().returncode, 0)
        self.assertEqual(self.left("told").count("left them as they are: ~/a."), 1)

    def test_both_failures_wait_in_the_same_plain_text_message(self):
        self.brings = OLD
        self.update_of_our_files("~/a", code=1, more={"error": "refresh failed"})
        with self.assertRaisesRegex(SystemExit, "T3 did not take"):
            self.night(up_after=10 ** 9)
        pending = (self.job.LOGS / "t3-nightly.unsent").read_text()
        self.assertTrue(pending.startswith("The nightly update of "))
        for part in ("It stopped at work-computer", "left them as they are: ~/a.", "set-up failed: refresh failed.", "Log:"):
            self.assertEqual(pending.count(part), 1)
        self.brings = NEW
        self.update_of_our_files("~/a", code=3)
        self.night()
        self.assertEqual(self.left("told").strip(), pending.strip() + "\nJob: checks\nSeat: as the-coordinator")
        self.assertFalse((self.job.LOGS / "t3-nightly.unsent").exists())

    def test_a_missing_history_never_silences_a_new_warning(self):
        self.update_of_our_files("~/a", code=3)
        self.night()
        (self.job.LOGS / "t3-nightly.jsonl").unlink()
        self.update_of_our_files("~/b", code=3)
        self.night()
        self.assertIn("left them as they are: ~/b.", self.left("told"))

    def test_a_failed_refresh_still_names_held_files_and_a_failed_script_is_named(self):
        self.update_of_our_files("~/a", code=1, more={"error": "external refresh failed"})
        self.night()
        self.assertEqual((self.files()[-1]["result"], self.files()[-1]["held"]), ("failed", ["~/a"]))
        self.assertIn("left them as they are: ~/a.", self.left("told"))
        self.assertIn("set-up failed: external refresh failed.", self.left("told"))
        self.update_of_our_files(code=1, more={"error": "script run stopped", "scripts": [{"name": "10_x.sh", "exit": 0}, {"name": "47_y.sh", "exit": 1}]})
        self.night()
        self.assertIn("set-up failed: script run stopped: 47_y.sh.", self.left("told"))

    def test_a_log_line_that_was_cut_off_stops_no_update(self):
        self.update_of_our_files("~/a", code=3)
        self.night()
        for log in (self.job.LOGS / "t3-nightly.jsonl", self.home / ".local/state/dotfiles-update/log.jsonl"):
            with open(log, "a") as handle:
                handle.write('{"run": "cut o\n')
        self.night()
        self.assertEqual((self.left("updates"), self.left("told").count("~/a"), self.files()[-1]["result"]), ("0\n0\n", 1, "held"))

    def test_a_missing_login_shell_is_reported(self):
        (self.home / "bin/zsh").unlink()
        (self.home / "bin/cat").symlink_to(shutil.which("cat"))
        os.environ["PATH"] = os.pathsep.join(map(str, (self.base / "bin", self.home / "bin")))
        self.night(hour=4)
        self.assertEqual((self.files()[-1]["result"], self.left("updates")), ("failed", ""))
        self.assertIn("The nightly update of our set-up failed: FileNotFoundError", self.left("told"))

    def test_no_other_word_starts_the_work_computers_night(self):
        self.put(self.home / OFF, "")
        def never():
            raise AssertionError("this is the work computer's night")
        self.job.Mac = never
        for words in (["--help"], ["files"], []):
            with contextlib.redirect_stdout(io.StringIO()) as said:
                self.job.main(words)
            self.assertIn("t3-nightly: off", said.getvalue())

    def real_update(self, **initial):
        """The real dotfiles-update and chezmoi, with a small set-up of our own in a repository."""
        upstream, source = self.home / "upstream", self.home / "source"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        def commit(**files):
            for name, text in files.items():
                (upstream / name).parent.mkdir(parents=True, exist_ok=True)
                (upstream / name).write_text(text)
            subprocess.run([*git, "-C", str(upstream), "add", "-A"], check=True)
            subprocess.run([*git, "-C", str(upstream), "commit", "-qm", "x"], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(upstream)], check=True)
        commit(dot_a="one\n", dot_b="one\n", **initial)
        subprocess.run(["git", "clone", "-q", str(upstream), str(source)], check=True)
        (self.home / "bin/zsh").unlink()
        os.environ["ZDOTDIR"] = str(self.home)
        self.put(self.home / ".zprofile", 'export PATH="$HOME/bin:$PATH"\n')
        (self.home / "bin/dotfiles-update").unlink()
        shutil.copy(ROOT / "dot_local/bin/executable_dotfiles-update", self.home / "bin/dotfiles-update")
        (self.home / "bin/dotfiles-update").chmod(0o755)
        self.put(self.home / "chezmoi.yaml", "")
        flags = "--config %s --config-format yaml --source %s --destination %s" % (self.home / "chezmoi.yaml", source, self.home)
        os.environ["DOTFILES_UPDATE_CHEZMOI_ARGS"] = flags
        subprocess.run(["chezmoi", "--no-tty", *flags.split(), "apply"], check=True, stdin=subprocess.DEVNULL)
        return commit

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi applies the files")
    def test_what_landed_in_the_evening_is_there_in_the_morning_and_a_hand_changed_file_stays(self):
        commit = self.real_update()
        (self.home / ".b").write_text("by hand\n")
        commit(dot_a="two\n", dot_b="two\n", **{"run_onchange_after_10_x.sh": '#!/bin/sh\necho ran >> "$HOME/ran"\n'})
        for night in (1, 2):
            self.night()
            self.assertEqual((self.left(".a"), self.left(".b"), self.left("ran"), self.files()[-1]["held"], self.left("told").count("~/.b")), ("two\n", "by hand\n", "", ["~/.b"], 1))
        (self.home / ".b").write_text("one\n")
        self.night()
        self.assertEqual((self.left(".b"), self.left("ran"), self.files()[-1]["result"], self.files()[-1]["scripts"]), ("two\n", "ran\n", "done", ["10_x.sh"]))

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi applies the files")
    def test_an_update_that_replaces_this_job_finishes_and_leaves_it_loaded(self):
        """The real update and the real loader. launchctl is a stand-in that does what launchd does: it ends the job with its whole process group."""
        (self.home / "t3.is.up").touch()
        self.put(self.home / ".local/share/launchd-reload/launchd_reload.sh", (ROOT / "dot_local/share/launchd-reload/launchd_reload.sh").read_text())
        self.put(self.home / "bin/launchctl", """#!/bin/sh
echo "$1" >> "$HOME/calls"
case "$1" in
  bootout) rm -f "$HOME/loaded"; if [ -f "$HOME/job" ]; then kill -9 "-$(cat "$HOME/job")"; fi ;;
  print) [ -e "$HOME/loaded" ] ;;
  bootstrap) cp "$3" "$HOME/loaded" ;;
esac
""")
        plist = "Library/LaunchAgents/local.t3-nightly.plist.tmpl"
        loader = "run_onchange_after_98_t3_nightly_launchd.sh.tmpl"
        current = (ROOT / plist).read_text()
        previous = current.replace("<integer>3</integer>", "<integer>2</integer>")
        commit = self.real_update(**{plist: previous, loader: (ROOT / loader).read_text()})
        self.assertEqual(plistlib.loads((self.home / "loaded").read_bytes())["StartCalendarInterval"]["Hour"], 2)
        (self.home / "calls").unlink()
        commit(**{plist: current})
        start = ['sh', '-c', 'echo $$ > "$HOME/job"; exec "$@"', 'launch', sys.executable, "-I", self.job.__file__, "mac"]
        job = subprocess.Popen(start, env=self.four_am(), stdout=subprocess.PIPE, start_new_session=True)
        job.communicate(timeout=60)
        self.assertEqual((job.returncode, self.left("calls").split(), (self.home / "loaded").exists()), (-signal.SIGKILL, ["bootout", "print", "bootstrap"], True))
        self.assertEqual((self.files()[-1]["result"], self.files()[-1]["scripts"]), ("done", ["98_t3_nightly_launchd.sh"]))
        loaded = (self.home / "loaded").read_bytes()
        self.assertEqual(loaded, (self.home / plist.removesuffix(".tmpl")).read_bytes())
        self.assertEqual(plistlib.loads(loaded)["StartCalendarInterval"], {"Hour": 3, "Minute": 0})

    def test_our_files_wait_for_the_next_night_in_the_working_day_and_have_an_off_file_of_their_own(self):
        self.night(hour=9)
        off = self.home / ".config/agent-harness/dotfiles-nightly.off"
        self.put(off, "")
        self.assertEqual(self.night()["after"], NEW)
        self.assertEqual(([(line["result"], line["why"]) for line in self.files()], self.left("updates"), self.left("told")),
                         ([("skipped", "it is not between 03:00 and 05:00"), ("skipped", "%s is there" % off)], "", ""))
        off.unlink()
        self.night(hour=4, minute=30)   # too late for T3, not for the files
        self.assertEqual(self.files()[-1]["result"], "done")

    def test_a_message_that_nobody_takes_ends_before_the_next_night(self):
        self.t3.answer = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"reason": "No."}}]}
        for hour, minute in ((3, 0), (9, 0)):
            with self.assertRaisesRegex(SystemExit, "T3 did not take the message"):
                self.night(hour, minute, up_after=10 ** 9)
            self.assertEqual(time.localtime(self.clock[0])[2:4], (25, 1))


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi renders the files")
class WorkComputerFiles(Case):
    def chezmoi(self, *args, profile="axon-work-computer", system="darwin", text=None):
        (self.home / "chezmoi.yaml").write_text("data:\n  profile: personal\n")
        data = {"profile": profile, "chezmoi": {"os": system, "homeDir": str(self.home), "sourceDir": str(ROOT)}}
        done = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(self.home / "chezmoi.yaml"), *args, "--override-data", json.dumps(data)],
                              input=text, capture_output=True, text=True, timeout=120, env=source_tree.chezmoi_env(self.home))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_only_the_work_mac_gets_the_launch_agent_and_it_starts_the_job_at_three(self):
        agent = {"Library/LaunchAgents/local.t3-nightly.plist", "98_t3_nightly_launchd.sh"}
        timer = {".local/share/agent-harness/t3-nightly/release_jobs.py", ".config/systemd/user/t3-nightly.timer", ".config/agent-harness/t3-nightly.json", "98_t3_nightly_systemd.sh"}
        scripts = {".local/share/agent-harness/t3-nightly/t3_nightly.py", ".local/share/agent-harness/tell_coordinator.py"}
        for profile, system, wanted in (("axon-work-computer", "darwin", agent | scripts), ("axon-work-computer", "linux", set()), ("personal", "darwin", set()), ("personal", "linux", timer | scripts), ("termux", "linux", set())):
            with self.subTest(profile=profile, system=system):
                self.assertEqual(set(self.chezmoi("managed", profile=profile, system=system).split()) & (agent | timer | scripts), wanted)
        plist = plistlib.loads(self.chezmoi("execute-template", text=(ROOT / "Library/LaunchAgents/local.t3-nightly.plist.tmpl").read_text()).encode())
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", "-I", str(self.home / ".local/share/agent-harness/t3-nightly/t3_nightly.py"), "mac"])
        self.assertEqual((plist["StartCalendarInterval"], plist["RunAtLoad"]), ({"Hour": 3, "Minute": 0}, False))
        self.assertTrue(plist["EnvironmentVariables"]["PATH"].startswith(str(self.home / ".t3/bin") + ":"))

    def test_the_retired_remote_script_is_removed_from_personal_machines(self):
        for profile, gone in (("personal", True), ("axon-work-computer", False)):
            removed = self.chezmoi("execute-template", profile=profile, text=(ROOT / ".chezmoiremove").read_text()).splitlines()
            self.assertEqual(".local/share/agent-harness/t3-nightly/t3_far.mjs" in removed, gone)

    def test_the_loader_loads_it_and_fails_the_apply_when_launchd_does_not_take_it(self):
        self.put(self.home / "loader", self.chezmoi("execute-template", text=(ROOT / "run_onchange_after_98_t3_nightly_launchd.sh.tmpl").read_text()))
        self.put(self.home / ".local/share/launchd-reload/launchd_reload.sh", (ROOT / "dot_local/share/launchd-reload/launchd_reload.sh").read_text())
        self.live_here()
        os.environ["LAUNCHD_RETRIES"] = "0"
        for takes, code in (("exit 0", 0), ("exit 5", 1)):
            self.put(self.home / "bin/launchctl", '#!/bin/sh\necho "$*" >> "$HOME/calls"\ncase "$1" in print) exit 1 ;; bootstrap) %s ;; esac\n' % takes)
            done = subprocess.run(["sh", self.home / "loader"], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, "INFO: loaded local.t3-nightly" in done.stdout), (code, not code), done.stdout + done.stderr)
        user = "gui/%d" % os.getuid()
        self.assertEqual((self.home / "calls").read_text().splitlines()[:3], ["bootout %s/local.t3-nightly" % user, "print %s/local.t3-nightly" % user,
                         "bootstrap %s %s/Library/LaunchAgents/local.t3-nightly.plist" % (user, self.home)])


if __name__ == "__main__":
    unittest.main()

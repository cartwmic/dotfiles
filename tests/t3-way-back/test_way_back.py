"""t3-way-back: keep T3's copy of its database from before an update, and go back to it with one command.

A made-up T3 stands in for the real one: small programs named `t3` in runtime/versions, a small web server that says which version runs, stand-ins for
`systemctl` and `systemd-run`, and a real SQLite file with one row per chat, the newest still in its log (WAL). Where the script would pause, the tests
take the next step of the update instead, so nothing here waits for a clock.
Run: python3 -m unittest discover -s tests/t3-way-back
"""
import contextlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_t3-way-back"
OLD, NEW, NEWER = "0.1.1", "0.1.2", "0.1.3"
# Like T3: an older version refuses a database that a newer one has changed.
T3 = """#!/bin/sh
echo "$0 $*" >> "BASE/../calls"
[ "$1" = service ] || exit 0
[ "$(python3 -c 'import sqlite3
print(sqlite3.connect("BASE/userdata/statev2.sqlite").execute("select max(step) from steps").fetchone()[0])')" -le STEP ] || { echo "does not support this database" >&2; exit 1; }
printf '{"protocol": 4, "activeVersion": "%s"}' VERSION > "BASE/runtime/service-state.json"
[ -e "BASE/../mute-VERSION" ] || printf VERSION > "BASE/../serving"
"""
SYSTEMCTL = """#!/bin/sh
[ "$2" != stop ] || { [ ! -e "$T3CODE_HOME/../stop-fails" ] || exit 1; rm -f "$T3CODE_HOME/../serving"; }
"""
SYSTEMD_RUN = """#!/bin/sh
echo "systemd-run $*" >> "$T3CODE_HOME/../calls"
while [ $# -gt 0 ]; do case "$1" in --setenv=*) export "${1#--setenv=}" ;; --*) ;; *) break ;; esac; shift; done
exec "$@"
"""


class WayBack(unittest.TestCase):
    def setUp(self):
        top = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.top, self.base, self.updates = top, top / "t3", 0
        self.db, self.kept = self.base / "userdata/statev2.sqlite", self.base / "way-back/kept"
        for folder in ("t3/userdata", "t3/runtime/db-backup", "bin"):
            (top / folder).mkdir(parents=True)
        self.program(top / "bin/systemctl", SYSTEMCTL)
        self.program(top / "bin/systemd-run", SYSTEMD_RUN)
        for step, version in enumerate((OLD, NEW, NEWER), 1):
            self.program(self.base / f"runtime/versions/{version}/t3", T3.replace("BASE", str(self.base)).replace("STEP", str(step)).replace("VERSION", version))
        open_t3 = sqlite3.connect(self.db)    # an open connection keeps the newest rows in the log, as a running T3 does
        self.addCleanup(open_t3.close)
        open_t3.execute("pragma journal_mode=wal")
        open_t3.execute("select * from sqlite_master").fetchall()
        self.sql("create table chats (text)", "create table steps (step)", "insert into steps values (1)", "insert into chats values ('before')")
        self.state(activeVersion=OLD)
        (top / "serving").write_text(OLD)
        self.serve()
        self.addCleanup(os.environ.update, {"PATH": os.environ["PATH"]})
        os.environ.update({"T3CODE_HOME": str(self.base), "XDG_STATE_HOME": str(top / "state"), "PATH": f"{top}/bin:{os.environ['PATH']}"})
        for name in ("T3CODE_HOME", "XDG_STATE_HOME", "T3_WAY_BACK_OUTSIDE"):
            self.addCleanup(os.environ.pop, name, None)
        loader = importlib.machinery.SourceFileLoader("t3_way_back", str(SCRIPT))
        self.tool = importlib.util.module_from_spec(importlib.util.spec_from_loader("t3_way_back", loader))
        loader.exec_module(self.tool)

    def serve(self):
        serving = self.top / "serving"

        class T3Server(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"serverVersion": serving.read_text()}).encode() if serving.exists() else b""
                self.send_response(200 if body else 503)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), T3Server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        (self.base / "userdata/server-runtime.json").write_text(json.dumps({"origin": f"http://127.0.0.1:{server.server_port}"}))

    def program(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def sql(self, *lines, db=None):
        with contextlib.closing(sqlite3.connect(db or self.db)) as c, c:
            return [c.execute(line).fetchall() for line in lines][-1]

    def chats(self, db=None):
        return [row[0] for row in self.sql("select text from chats order by rowid", db=db)]

    def state(self, **fields):
        (self.base / "runtime/service-state.json").write_text(json.dumps({"protocol": 4, **fields}))

    def running(self):
        return json.loads((self.base / "runtime/service-state.json").read_text())["activeVersion"]

    def log(self):
        return [json.loads(line) for line in (self.top / "state/agent-ops/t3-way-back.jsonl").read_text().splitlines()]

    def call(self, function, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = function(*args)
        return code, out.getvalue()

    def back(self):
        """`back --yes` as it runs outside T3."""
        os.environ[self.tool.OUTSIDE] = "1"
        return self.call(self.tool.back, True, lambda _seconds: None)

    def keep(self, *steps):
        """What the watcher starts; each time `keep` pauses, the update takes its next step."""
        steps = list(steps)
        return self.call(self.tool.keep, lambda _seconds: steps.pop(0)())

    def named(self, status, active, **more):
        self.state(activeVersion=active, update={"id": f"u{self.updates}", "fromVersion": self.old, "targetVersion": self.new, "status": status, **more})

    def begins(self, old=OLD, new=NEW):
        """T3 names the update first, and makes its copy after that."""
        self.old, self.new, self.updates = old, new, self.updates + 1
        self.named("pending", old)

    def copied(self):
        copy = self.base / f"runtime/db-backup/u{self.updates}"
        copy.mkdir()
        for side in ("", "-wal"):
            if Path(f"{self.db}{side}").exists():    # T3 too leaves out a log that is not there
                shutil.copy(f"{self.db}{side}", copy / f"database{side}")
        self.inode = (copy / "database").stat().st_ino

    def ends(self, status, active, **more):
        self.named(status, active, **more)
        (self.top / "serving").write_text(active)
        shutil.rmtree(self.base / f"runtime/db-backup/u{self.updates}")    # T3 deletes its copy

    def updated(self):
        self.sql(f"insert into steps values ({(OLD, NEW, NEWER).index(self.new) + 1})")
        self.ends("committed", self.new)

    def power_cut(self, *_):
        raise KeyboardInterrupt

    def update(self, old=OLD, new=NEW, chat="after"):
        self.begins(old, new)
        result = self.keep(self.copied, lambda: None, self.updated)
        self.sql(f"insert into chats values ('{chat}')")
        return result

    def test_one_command_brings_back_the_version_and_chats_from_before_the_update(self):
        """The command a person types, as a program, down to the job it starts outside T3."""
        self.assertEqual(self.update()[0], 0)
        shutil.rmtree(self.base / f"runtime/versions/{OLD}")    # T3 removes versions it no longer needs
        self.assertEqual((self.running(), self.chats()), (NEW, ["before", "after"]))
        done = subprocess.run([sys.executable, str(SCRIPT), "back", "--yes"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"T3 runs {OLD} again", done.stdout)
        self.assertEqual((self.running(), self.chats()), (OLD, ["before"]))
        calls = (self.top / "calls").read_text()
        self.assertIn("systemd-run --user", calls)
        self.assertIn(f"{OLD}/t3 install", calls)    # the `t3` command goes back too

    def test_chats_written_after_the_update_stay_in_a_file(self):
        self.update()
        self.assertEqual(self.back()[0], 0)
        (aside,) = (self.base / "way-back").glob("newer-*")
        self.assertEqual(self.chats(aside / "statev2.sqlite"), ["before", "after"])

    def test_after_two_updates_it_goes_back_to_just_before_the_second(self):
        self.update()
        self.assertEqual(self.update(NEW, NEWER, "later")[0], 0)
        self.assertEqual(self.back()[0], 0)
        self.assertEqual((self.running(), self.chats()), (NEW, ["before", "after"]))

    def test_keeping_the_copy_copies_nothing(self):
        self.update()
        self.assertEqual((self.kept / "db/database").stat().st_ino, self.inode)

    def test_a_failed_update_leaves_the_older_kept_copy(self):
        self.update()
        kept = (self.kept / "db/database").stat().st_ino
        self.begins(NEW, NEWER)
        code, said = self.keep(self.copied, lambda: None, lambda: self.ends("rolled-back", NEW, reason="candidate-exited"))
        self.assertEqual((code, (self.kept / "db/database").stat().st_ino), (0, kept))
        self.assertIn("rolled-back", said)

    def test_a_computer_that_restarts_during_the_update_still_keeps_the_copy(self):
        def half_linked():
            (self.base / "way-back/next/update.json").unlink()
            shutil.rmtree(self.base / "way-back/next/runtime")
            self.power_cut()

        def emptied():
            (self.base / "way-back/next/update.json").write_text("")    # written, but not yet on the disk
            self.power_cut()

        def over():
            self.updated()
            self.power_cut()
        for cut, before, at_login in (("before the copy", [self.power_cut], [self.copied, lambda: None, self.updated]),
                                      ("while linking", [self.copied, half_linked], [lambda: None, self.updated]),
                                      ("while writing", [self.copied, emptied], [lambda: None, self.updated]),
                                      ("after linking", [self.copied, lambda: None, self.power_cut], [self.updated]),
                                      ("when the update was over", [self.copied, lambda: None, over], [])):
            with self.subTest(cut):
                self.begins()
                with self.assertRaises(KeyboardInterrupt):
                    self.keep(*before)
                self.assertEqual(self.keep(*at_login)[0], 0)
                self.assertEqual(self.back()[0], 0)
                self.assertEqual((self.running(), self.chats()), (OLD, ["before"]))
                shutil.rmtree(next((self.base / "way-back").glob("newer-*")))

    def test_the_watcher_also_starts_keep_at_login(self):
        unit = (SCRIPT.parents[2] / "dot_config/systemd/user/t3-way-back.path").read_text().splitlines()
        self.assertLessEqual({"Wants=t3-way-back.service", "WantedBy=default.target"}, set(unit))

    def test_a_going_back_that_was_cut_off_between_the_two_databases_says_where_the_chats_are_and_can_be_done_again(self):
        self.update()
        move, self.tool.move = self.tool.move, lambda source, target: move(source, target) if source == self.tool.DB else self.power_cut()
        with self.assertRaises(KeyboardInterrupt):
            self.back()
        self.tool.move = move
        (aside,) = (self.base / "way-back").glob("newer-*")
        self.assertIn(str(aside), self.call(self.tool.back, False)[1])
        self.assertEqual(self.chats(aside / "statev2.sqlite"), ["before", "after"])
        shutil.move(aside, self.top / "aside")    # a second try in the same second would take the same name
        self.assertEqual(self.back()[0], 0)
        self.assertEqual((self.running(), self.chats()), (OLD, ["before"]))

    def test_a_going_back_that_was_cut_off_is_not_done_a_second_time(self):
        self.update()
        self.tool.install = self.power_cut    # by then the kept database is in place
        with self.assertRaises(KeyboardInterrupt):
            self.back()
        code, said = self.back()
        self.assertEqual((code, self.chats()), (1, ["before"]))
        (aside,) = (self.base / "way-back").glob("newer-*")
        self.assertIn(str(aside), said)
        self.assertEqual(self.chats(aside / "statev2.sqlite"), ["before", "after"])

    def test_other_changes_of_the_state_file_do_nothing(self):
        self.update()
        lines = len(self.log())
        self.assertEqual(self.keep(), (0, ""))    # the same update, already kept
        self.state(activeVersion=NEW)
        self.assertEqual(self.keep(), (0, ""))
        self.assertEqual((len(self.log()), self.kept.exists()), (lines, True))

    def test_a_copy_that_was_not_kept_is_said_and_logged(self):
        self.begins()
        shutil.rmtree(self.base / f"runtime/versions/{OLD}")    # one of the two things to keep is missing
        code, said = self.keep(self.copied)
        self.assertEqual((code, self.log()[-1]["result"]), (1, said.strip()))
        self.assertIn("there is no way back", said)
        self.updated()
        self.assertEqual(self.keep(), (0, ""))    # said once
        self.begins(NEW, NEWER)
        self.copied()
        self.updated()
        code, said = self.keep()    # started when the update was over
        self.assertEqual((code, self.log()[-1]["result"]), (1, said.strip()))
        self.assertIn("There is no way back", said)

    def test_status_and_the_preview_change_nothing_and_are_logged(self):
        self.update()
        for args, code, words in ((["status"], 0, f"Kept: version {OLD}"), (["back"], 1, "no longer shown")):
            done = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, code, done.stderr)
            self.assertIn(words, done.stdout)
            self.assertEqual({"utc", "run", "seconds", "exit", "result", "action"} - set(self.log()[-1]), set())
        self.assertEqual((self.running(), self.chats()), (NEW, ["before", "after"]))

    def test_nothing_kept_or_a_later_update_changes_nothing(self):
        self.assertEqual(self.back()[0], 1)
        self.update()
        self.state(activeVersion=NEWER)
        self.assertEqual(self.back()[0], 1)
        self.assertEqual((self.running(), self.chats()), (NEWER, ["before", "after"]))

    def test_when_the_old_version_does_not_answer_today_comes_back_and_the_copy_stays(self):
        self.update()
        (self.top / f"mute-{OLD}").touch()
        code, said = self.back()
        self.assertEqual((code, self.running(), self.chats()), (1, NEW, ["before", "after"]), said)
        self.assertEqual(list((self.base / "way-back").glob("newer-*")), [])
        (self.top / f"mute-{OLD}").unlink()
        self.assertEqual(self.back()[0], 0)
        self.assertEqual((self.running(), self.chats()), (OLD, ["before"]))

    def test_a_second_job_beside_a_running_one_does_not_show_the_result_of_the_first(self):
        self.update()
        log = self.top / "state/agent-ops/t3-way-back.jsonl"    # the first job ends while systemd-run refuses the second, whose name is taken
        self.program(self.top / "bin/systemd-run", f"""#!/bin/sh\necho '{{"run": "first", "action": "back", "result": "T3 runs again"}}' >> {log}\nexit 1\n""")
        done = subprocess.run([sys.executable, str(SCRIPT), "back", "--yes"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("another one still running", done.stdout)
        self.assertNotIn("T3 runs again", done.stdout)
        self.assertEqual((self.log()[-1]["exit"], self.log()[-1]["result"]), (1, done.stdout.splitlines()[-1]))

    def test_when_t3_cannot_be_stopped_nothing_moves(self):
        self.update()
        (self.top / "stop-fails").touch()
        code, said = self.back()
        self.assertEqual((code, self.running(), self.chats()), (1, NEW, ["before", "after"]), said)
        self.assertIn("Nothing was moved", said)
        self.assertEqual(list((self.base / "way-back").glob("newer-*")), [])

    def test_when_undoing_fails_too_it_says_where_both_databases_are(self):
        self.update()
        for version in (OLD, NEW):
            (self.top / f"mute-{version}").touch()
        code, said = self.back()
        self.assertEqual(code, 2)
        self.assertIn("T3 IS NOT RUNNING", said)
        self.assertEqual(self.chats(), ["before", "after"])


if __name__ == "__main__":
    unittest.main()

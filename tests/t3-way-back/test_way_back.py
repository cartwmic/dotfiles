"""t3-way-back: keep T3's copy of its database from before an update, and go back to it with one command.

A made-up T3 stands in for the real one: small programs named `t3` in runtime/versions, a stand-in `systemctl`, and a real SQLite file with one row per
chat. `keep` waits in a loop; the tests replace its sleep with the next step of the update, so nothing here waits for a clock.
Run: python3 -m unittest discover -s tests/t3-way-back
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_t3-way-back"
OLD, NEW = "0.1.1", "0.1.2"
# Like T3: an older version refuses a database that a newer one has changed.
T3 = """#!/bin/sh
echo "$0 $*" >> "BASE/../calls"
[ "$1" = service ] || exit 0
[ "$(python3 -c 'import sqlite3
print(sqlite3.connect("BASE/userdata/statev2.sqlite").execute("select max(step) from steps").fetchone()[0])')" -le STEP ] || { echo "does not support this database" >&2; exit 1; }
printf '{"protocol": 4, "activeVersion": "%s"}' VERSION > "BASE/runtime/service-state.json"
touch "BASE/../running"
"""
SYSTEMCTL = """#!/bin/sh
R="$T3CODE_HOME/../running"
case "$2" in
  stop) [ ! -e "$T3CODE_HOME/../stop-fails" ] || exit 1; rm -f "$R" ;;
  is-active) [ -e "$R" ] ;;
esac
"""


class WayBack(unittest.TestCase):
    def setUp(self):
        top = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.top, self.base = top, top / "t3"
        self.db, self.kept = self.base / "userdata/statev2.sqlite", self.base / "way-back/kept"
        for folder in ("t3/userdata", "t3/runtime/db-backup", "bin"):
            (top / folder).mkdir(parents=True)
        self.program(top / "bin/systemctl", SYSTEMCTL)
        for version, step in ((OLD, 1), (NEW, 2)):
            self.program(self.base / f"runtime/versions/{version}/t3", T3.replace("BASE", str(self.base)).replace("STEP", str(step)).replace("VERSION", version))
        self.sql("create table chats (text)", "create table steps (step)", "insert into steps values (1)", "insert into chats values ('before')")
        self.state(activeVersion=OLD)
        (top / "running").touch()
        env = {"T3CODE_HOME": str(self.base), "XDG_STATE_HOME": str(top / "state"), "PATH": f"{top}/bin:{os.environ['PATH']}"}
        self.enterContext(mock.patch.dict(os.environ, env))
        loader = importlib.machinery.SourceFileLoader("t3_way_back", str(SCRIPT))
        self.tool = importlib.util.module_from_spec(importlib.util.spec_from_loader("t3_way_back", loader))
        with mock.patch("sys.dont_write_bytecode", True):
            loader.exec_module(self.tool)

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

    def call(self, function, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = function(*args)
        return code, out.getvalue()

    def keep(self, *steps):
        """Run `keep`; each time it sleeps, the update takes its next step. After the last step the time is up."""
        steps, clock = list(steps), [0]

        def sleep(_seconds):
            if steps:
                steps.pop(0)()
            else:
                clock[0] += 1e9
        with mock.patch.object(self.tool.time, "sleep", sleep), mock.patch.object(self.tool.time, "monotonic", lambda: clock[0]):
            return self.call(self.tool.keep, 1)

    def pending(self):
        copy = self.base / "runtime/db-backup/u1"
        copy.mkdir()
        shutil.copy(self.db, copy / "database")
        self.inode = (copy / "database").stat().st_ino
        self.state(activeVersion=OLD, update={"id": "u1", "fromVersion": OLD, "targetVersion": NEW, "status": "pending"})

    def ends(self, status, active, **more):
        self.state(activeVersion=active, update={"id": "u1", "fromVersion": OLD, "targetVersion": NEW, "status": status, **more})
        shutil.rmtree(self.base / "runtime/db-backup/u1")    # T3 deletes its copy

    def updated(self):
        self.sql("insert into steps values (2)")
        self.ends("committed", NEW)

    def update(self):
        result = self.keep(self.pending, self.updated)
        self.sql("insert into chats values ('after')")
        return result

    def test_one_command_brings_back_the_version_and_chats_from_before_the_update(self):
        self.assertEqual(self.update()[0], 0)
        shutil.rmtree(self.base / f"runtime/versions/{OLD}")    # T3 removes versions it no longer needs
        self.assertEqual((self.running(), self.chats()), (NEW, ["before", "after"]))
        code, said = self.call(self.tool.back, True)
        self.assertEqual(code, 0, said)
        self.assertEqual((self.running(), self.chats()), (OLD, ["before"]))
        self.assertIn(f"{OLD}/t3 install", (self.top / "calls").read_text())    # the `t3` command goes back too

    def test_chats_written_after_the_update_stay_in_a_file(self):
        self.update()
        self.call(self.tool.back, True)
        (aside,) = (self.base / "way-back").glob("newer-*")
        self.assertEqual(self.chats(aside / "statev2.sqlite"), ["before", "after"])

    def test_keeping_the_copy_copies_nothing(self):
        self.update()
        self.assertEqual((self.kept / "db/database").stat().st_ino, self.inode)

    def test_a_failed_update_leaves_the_older_kept_copy(self):
        self.update()
        self.state(activeVersion=NEW)
        kept = (self.kept / "db/database").stat().st_ino
        code, said = self.keep(self.pending, lambda: self.ends("rolled-back", NEW, reason="candidate-exited"))
        self.assertEqual((code, (self.kept / "db/database").stat().st_ino), (1, kept))
        self.assertIn("rolled-back", said)

    def test_an_update_without_the_button_is_not_called_kept(self):
        self.state(activeVersion=OLD, update={"id": "u0", "fromVersion": "0.1.0", "targetVersion": OLD, "status": "committed"})
        code, said = self.keep(lambda: self.state(activeVersion=NEW))    # what `t3 update` writes
        self.assertEqual((code, self.kept.exists()), (1, False))
        self.assertIn("The Update button was not used", said)

    def test_a_copy_that_cannot_be_kept_is_said_at_once(self):
        with mock.patch.object(self.tool.os, "link", side_effect=OSError("no room")):
            code, said = self.keep(self.pending, self.updated)
        self.assertEqual(code, 1)
        self.assertIn("there is no way back", said)

    def test_without_yes_nothing_changes(self):
        self.update()
        code, said = self.call(self.tool.back, False)
        self.assertEqual((code, self.running(), self.chats()), (1, NEW, ["before", "after"]))
        self.assertIn("no longer shown", said)

    def test_nothing_kept_or_a_later_update_changes_nothing(self):
        self.assertEqual(self.call(self.tool.back, True)[0], 1)
        self.update()
        self.state(activeVersion="0.1.3")
        self.assertEqual(self.call(self.tool.back, True)[0], 1)
        self.assertEqual((self.running(), self.chats()), ("0.1.3", ["before", "after"]))

    def test_when_the_old_version_does_not_start_today_comes_back_and_the_copy_stays(self):
        self.update()
        old = self.base / f"runtime/versions/{OLD}/t3"
        good = old.read_text()
        old.unlink()
        self.program(old, "#!/bin/sh\nexit 9\n")
        code, said = self.call(self.tool.back, True)
        self.assertEqual((code, self.running(), self.chats()), (1, NEW, ["before", "after"]), said)
        self.assertEqual(list((self.base / "way-back").glob("newer-*")), [])
        old.write_text(good)
        self.assertEqual(self.call(self.tool.back, True)[0], 0)
        self.assertEqual((self.running(), self.chats()), (OLD, ["before"]))

    def test_a_move_that_stops_halfway_is_undone(self):
        self.update()
        real, wal = os.rename, Path(f"{self.db}-wal")
        wal.write_bytes(b"")

        def rename(source, target):
            if source == str(wal) and "newer-" in target:
                raise OSError("disk")
            real(source, target)
        with mock.patch.object(self.tool.os, "rename", rename):
            code, said = self.call(self.tool.back, True)
        self.assertEqual((code, self.running(), self.chats()), (1, NEW, ["before", "after"]), said)
        self.assertEqual(self.chats(self.kept / "db/database"), ["before"])

    def test_when_t3_cannot_be_stopped_nothing_moves(self):
        self.update()
        (self.top / "stop-fails").touch()
        code, said = self.call(self.tool.back, True)
        self.assertEqual((code, self.running(), self.chats()), (1, NEW, ["before", "after"]), said)

    def test_when_undoing_fails_too_it_says_where_both_databases_are(self):
        self.update()
        for version in (OLD, NEW):
            path = self.base / f"runtime/versions/{version}/t3"
            path.unlink()
            self.program(path, "#!/bin/sh\nexit 9\n")
        code, said = self.call(self.tool.back, True)
        self.assertEqual(code, 2)
        self.assertIn("T3 IS NOT RUNNING", said)
        self.assertEqual(self.chats(), ["before", "after"])


if __name__ == "__main__":
    unittest.main()

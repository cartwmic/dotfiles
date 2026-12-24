"""Shared by the t3-nightly tests: the job itself, loaded for a scratch home, and stand-in machines."""
import datetime as dt
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/share/agent-harness/t3-nightly/t3_nightly.py"
SETTINGS = json.loads((ROOT / "dot_config/private_agent-harness/t3-nightly.json").read_text())
sys.dont_write_bytecode = True


def load(home, port=1):
    """The job as it is on a computer with this home. Port 1 has no T3, so a mistake in a test cannot reach a real one."""
    with mock.patch.dict(os.environ, {"HOME": str(home), "T3CODE_PORT": str(port), "XDG_STATE_HOME": str(Path(home) / ".local/state"), "T3CODE_HOME": ""}):
        spec = importlib.util.spec_from_file_location("t3_nightly", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


OLD, NEW, NEWER = "0.1.18-nightly.20261223.6701", "0.1.18", "0.1.19"


class Host:
    """A machine with a T3. `after` says what an update does: good, silent, rolls back, refuses, loses chats, or breaks the link."""

    def __init__(self, after="good", minutes=6):
        self.version, self.step, self.status, self.target = OLD, 181, "committed", OLD
        self.chats, self.after, self.minutes, self.awake = 40, after, minutes, True
        self.limits = {"limits": "good"}
        self.programs = [{"program": "claudeAgent", "by": "t3", "result": "current"}]
        self.own_form, self.asked, self.back_at = True, [], None

    def look(self, now, since=None):
        if self.back_at and now >= self.back_at and self.after != "silent":
            self.back_at, self.status = None, "committed"
            if self.after == "rolls back":
                self.status = "rolled-back"
            else:
                self.version, self.chats = self.target, self.chats - 2 * (self.after == "loses chats")
        return {"at": since or now.isoformat(), "answers": None if self.back_at else self.version, "step": self.step, "status": self.status, "targetVersion": self.target, "reason": "candidate-exited",
                "command": self.version if self.own_form else None, "chats": self.chats, "bytes": 10, "free": 100, "cut": 3, "continued": 2}


class Case(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="t3-nightly-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.job = load(self.home)


def make_world(case, hosts, stable=NEW, on=None):
    """The real order, log and lock of the job; the machines, npm, the cluster and the clock are stand-ins."""
    class World(case.job.World):
        clock = dt.datetime(2026, 12, 27, tzinfo=dt.timezone.utc)
        steps = {"0.1.17": 164, NEW: 190, NEWER: 195, "0.1.19-nightly.20261229.7001": 200, OLD: 181}
        extents, joins, compared = 10, None, (0, '{"equal": true}')

        def __init__(self):
            self.contacted, self.told, self.programs_ran, self.danger = [], [], [], {}
            self.npm = {"latest": stable, "nightly": "0.1.19-nightly.20261229.7001"}

        def now(self):
            return self.clock

        def sleep(self, seconds):
            self.clock += dt.timedelta(seconds=seconds)

        def tell(self, text=""):
            self.told += [text] if text else []

        def release(self, name):
            version = self.npm.get(name, name)
            return {"version": version, "t3code": {"databaseMigration": self.steps[version]}}

        def unsafe(self, row):
            return self.danger.get(row["name"])

        def pieces(self):
            return self.extents

        def join(self):
            self.extents = 10 if self.joins is None else self.extents
            return self.joins

        def compare(self, command):
            return self.compared

        def call(self, row, what, *args, seconds=0):
            if row["reach"] == "none":
                return super().call(row, what, *args)   # the real refusal
            self.contacted.append(row["name"])
            host = hosts[row["name"]]
            if not host.awake:
                return None
            if what == "look":
                return host.look(self.clock, *args)
            if what == "limits":
                return host.limits
            if what == "programs":
                self.programs_ran.append(row["name"])
                return host.programs
            host.asked.append(args)
            if host.after == "refuses":
                return {"result": "refused", "why": "no room"}
            host.target, host.status, host.back_at = args[0], "pending", self.clock + dt.timedelta(minutes=host.minutes)
            return None if host.after == "breaks the link" else {"result": "accepted"}

    world = World()
    settings = {**SETTINGS, "machines": [{**row, "on": row["name"] in (on or hosts)} for row in SETTINGS["machines"]]}

    def night(day, until="23:59"):
        """Every tick of the timer on that day of December. Returns that night's result line of each machine."""
        for at in sorted({at for row in settings["machines"] for at in row["at"]}):
            tick = dt.datetime.fromisoformat("2026-12-%02dT%s:00+00:00" % (day, at))
            if at <= until and tick > world.clock:   # a tick that comes while the job still runs is lost, as with systemd
                world.clock = tick
                case.job.tick(world, settings)
        return {line["machine"]: line for line in world.lines() if line["night"] == "2026-12-%02d" % day and line["result"] != "sent"}
    return world, settings, night

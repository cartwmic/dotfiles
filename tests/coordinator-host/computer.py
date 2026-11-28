"""A made-up computer for the coordinator-host tests: a throwaway HOME holding the marker the dotfiles render, a bin folder with the real commands that decide and refuse,
and a stale state folder (the old copy a laptop keeps) that holds a ledger which records every call, so a test can see whether anything read it.

The commands under test are the real files in dot_local/bin, run as a person runs them. Nothing here reads the real ~/.local/share/coordinator or the real guard log.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BIN = REPO / "dot_local" / "bin"
sys.path.insert(0, str(REPO / "tests" / "support"))

FAKE_LEDGER = """#!/bin/sh
echo "$@" >> "$0.calls"
echo "ledger ran"
"""


class Computer:
    """role: "host", "remote" or None (no marker file: the dotfiles were never applied)."""

    def __init__(self, role, stale=True):
        self.tmp = Path(tempfile.mkdtemp(prefix="chost-")).resolve()
        self.home = self.tmp / "home"
        self.bin = self.tmp / "bin"
        self.guard = self.tmp / "guard.jsonl"
        for d in (self.home, self.bin):
            d.mkdir()
        for name in ("coordinator-state-dir", "agent-refuse", "ci-main-status", "review-intent"):
            (self.bin / name).symlink_to(BIN / ("executable_" + name))
        gh = self.bin / "gh"   # GitHub is never reached from these tests, whether or not the machine running them has a gh
        gh.write_text("#!/bin/sh\necho 'stand-in gh: GitHub is not reachable from this test' >&2\nexit 1\n")
        gh.chmod(0o755)
        self.state = self.home / ".local" / "share" / "coordinator"
        if stale:   # the old copy a computer that no longer runs the coordinator still has
            (self.state / "pane-bin").mkdir(parents=True)
            ledger = self.state / "pane-bin" / "ledger"
            ledger.write_text(FAKE_LEDGER)
            ledger.chmod(0o755)
            (self.state / "brake").mkdir()
            (self.state / "brake" / "old").write_text("2026-01-01T00:00:00Z a stale pause\n")
        if role is not None:
            marker = self.home / ".local" / "share" / "agent-harness" / "coordinator-instance"
            marker.parent.mkdir(parents=True)
            marker.write_text("%s/git/coordinator\n\n%s\n" % (self.home, role))

    def cleanup(self):
        shutil.rmtree(self.tmp, True)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k not in ("COORDINATOR_STATE_DIR", "LEDGER_BIN", "CI_MAIN_STATUS_JOURNAL", "OWNER_APPROVED_LOG")}
        env.update(HOME=str(self.home), PATH="%s:/usr/bin:/bin" % self.bin, AGENT_HARNESS_GUARD_LOG=str(self.guard), XDG_STATE_HOME=str(self.tmp / "xdg"))
        env.update(extra)
        return env

    def run(self, argv, **extra):
        return subprocess.run(argv, capture_output=True, text=True, env=self.env(**extra), cwd=str(self.tmp), timeout=120)

    def ledger_calls(self):
        """What was asked of the stale ledger: the argument lines it recorded."""
        path = self.state / "pane-bin" / "ledger.calls"
        return path.read_text().splitlines() if path.exists() else []

    def guard_records(self):
        return [json.loads(l) for l in self.guard.read_text().splitlines()] if self.guard.exists() else []


class ComputerCase(unittest.TestCase):
    def computer(self, role, **kw):
        c = Computer(role, **kw)
        self.addCleanup(c.cleanup)
        return c

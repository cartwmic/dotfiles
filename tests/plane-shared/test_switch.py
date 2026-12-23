#!/usr/bin/env python3
"""Turning the shared Plane copy on and off, on a scratch computer (machine.py): no list is ever left without Plane, and an apply keeps the choice.

    python3 tests/plane-shared/test_switch.py -v
"""
import http.server
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from machine import REPO, Machine  # noqa: E402

# Runs the command and kills it at the given step: an even one just before a file is replaced, an odd one just after.
KILL = """
import importlib.machinery, os, signal, sys
real, count = os.replace, [int(sys.argv[3])]
def replace(a, b):
    for act in (lambda: None, lambda: real(a, b)):
        act()
        count[0] -= 1
        if count[0] < 0:
            os.kill(os.getpid(), signal.SIGKILL)
os.replace = replace
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("command", sys.argv[1])
import importlib.util
module = importlib.util.module_from_spec(importlib.util.spec_from_loader("command", loader))
loader.exec_module(module)
module.main([sys.argv[2]])
"""
SERVERS = "dot_local/share/agent-harness/canonical/mcp/servers.json.tmpl"


class SharedCopy(http.server.BaseHTTPRequestHandler):
    """Answers tools/list like the shared copy; remembers what each list said at that moment."""

    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        self.server.seen.append(self.server.machine.kinds())
        body = b'data: ' + json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "project"}]}}).encode() + b"\n\n"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq") and sys.platform == "linux", "chezmoi, jq and Linux needed")
class Switch(unittest.TestCase):
    def setUp(self):
        self.pc = Machine(self)

    def serve(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", self.pc.port), SharedCopy)
        server.machine, server.seen = self.pc, []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def settled(self):
        """The apply has switched the lists (if not, say so here: the record below never comes). Then wait until its detached step has brought chezmoi's record up to date."""
        self.assertEqual((self.pc.kinds(), [row["ok"] for row in self.pc.log() if row["event"] == "on"][-1:]), ({"shared"}, [True]), self.pc.log())
        def recorded():
            return any(row["event"] == "chezmoi-record" for row in self.pc.log())
        end = time.monotonic() + 60
        while time.monotonic() < end and not recorded():   # safety-deadline: the detached step can die without a line; then this fails
            time.sleep(0.05)
        if not recorded():
            self.fail("the detached step left no line in the log")

    def restarts(self):
        return (self.pc.home / "systemctl.log").read_text().count("try-restart")

    def test_the_first_apply_switches_every_list_once_the_shared_copy_has_answered(self):
        server = self.serve()
        self.pc.apply()
        self.assertEqual(server.seen, [{"private"}])
        self.assertEqual(self.pc.kinds(), {"shared"})
        self.assertEqual((self.pc.home / "units/plane-shared.socket").read_text().count(f"ListenStream=127.0.0.1:{self.pc.port}\n"), 1)

    def test_dotfiles_apply_of_only_these_paths_switches_it_on_and_a_changed_service_file_restarts_it(self):
        server = self.serve()
        host = '(eq (printf "%v" (dig "profile" "" .)) "personal")'
        self.pc.edit_source(".chezmoitemplates/plane_shared", host, "false")
        self.pc.apply()   # the computer before this change
        self.assertFalse((self.pc.home / ".local/bin/plane-shared").exists())
        self.pc.edit_source(".chezmoitemplates/plane_shared", "and false ", "and " + host + " ")
        self.pc.dotfiles_apply(".local/bin/plane-shared", ".local/share/plane-shared")
        self.settled()
        self.assertEqual((server.seen, self.restarts()), ([{"private"}], 1))
        self.pc.dotfiles_apply(".local/share/plane-shared/server.py")
        self.assertEqual(self.restarts(), 1, "nothing changed")
        with (self.pc.source / "dot_local/share/plane-shared/server.py").open("a") as f:
            f.write("# a new version\n")
        self.pc.dotfiles_apply(".local/share/plane-shared/server.py")
        self.assertEqual((len(server.seen), self.restarts(), self.pc.kinds()), (2, 2, {"shared"}))

    def test_a_later_apply_writes_the_address_itself_and_holds_nothing_back(self):
        server = self.serve()
        self.pc.apply()
        self.settled()
        by_command = self.pc.texts()
        self.pc.edit_source(SERVERS, '"mcpServers": {', '"mcpServers": {\n    "new": {"command": "/bin/true"},')
        updated = self.pc.update()
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertEqual(self.pc.kinds(), {"shared"})
        self.assertIn('"new"', self.pc.texts()[".cursor/mcp.json"])
        self.pc.edit_source(SERVERS, '\n    "new": {"command": "/bin/true"},', "")
        for name in (".codex/config.toml", ".pi/agent/mcp.json", ".cursor/mcp.json", ".gemini/config/mcp_config.json"):
            (self.pc.home / name).unlink()
        self.pc.run("claude", "mcp", "remove", "new"), self.pc.run("claude", "mcp", "remove", "plane")
        self.assertEqual(self.pc.update().returncode, 0)
        by_apply = self.pc.texts()
        claude, claude_again = json.loads(by_command.pop(".claude.json")), json.loads(by_apply.pop(".claude.json"))
        self.assertEqual(claude, claude_again)
        self.assertEqual(by_command, by_apply)
        self.assertEqual(len(server.seen), 1, "an apply that finds it on and unchanged asks nothing")
        self.assertEqual(self.restarts(), 1)

    def test_off_gives_every_list_its_start_command_back_and_later_applies_keep_it(self):
        self.pc.edit_source(".chezmoitemplates/plane_shared", '(eq .chezmoi.os "linux")', '(eq .chezmoi.os "linux") (not (env "NO_SHARED"))')
        self.pc.env["NO_SHARED"] = "1"
        self.pc.apply()
        never = self.pc.texts()
        del self.pc.env["NO_SHARED"]
        self.serve()
        self.pc.apply()
        self.settled()
        self.assertEqual(self.pc.kinds(), {"shared"})
        self.pc.command("off")
        self.assertEqual({k: json.loads(v) if k == ".claude.json" else v for k, v in self.pc.texts().items()},
                         {k: json.loads(v) if k == ".claude.json" else v for k, v in never.items()})
        self.assertEqual([p.name for p in (self.pc.home / "units").iterdir()], [])
        with (self.pc.source / "dot_local/share/plane-shared/plane-shared.service").open("a") as f:
            f.write("# a new version\n")
        self.assertEqual(self.pc.update().returncode, 0)
        self.assertEqual(self.pc.kinds(), {"private"})
        self.assertEqual([p.name for p in (self.pc.home / "units").iterdir()], [])
        self.pc.command("on")
        self.assertEqual(self.pc.kinds(), {"shared"})
        self.assertEqual(self.pc.update().returncode, 0)

    def test_off_works_with_a_broken_copy_no_1password_and_leaves_the_other_servers_alone(self):
        server = self.serve()
        self.pc.apply()
        server.shutdown(), server.server_close()
        (self.pc.home / "locked").touch()
        del self.pc.env["OP_SERVICE_ACCOUNT_TOKEN"]
        before = json.loads((self.pc.home / ".cursor/mcp.json").read_text())["mcpServers"]
        self.pc.command("off")
        after = json.loads((self.pc.home / ".cursor/mcp.json").read_text())["mcpServers"]
        self.assertEqual(self.pc.kinds(), {"private"})
        self.assertEqual({k: v for k, v in before.items() if k != "plane"}, {k: v for k, v in after.items() if k != "plane"})

    def test_a_copy_that_does_not_answer_leaves_the_lists_and_the_next_apply_tries_again(self):
        done = self.pc.apply()
        self.assertIn("the next full apply tries again, or run plane-shared on, or off (see: plane-shared status)", done.stdout + done.stderr)
        self.assertEqual([row["event"] for row in self.pc.log()].count("on"), 1)   # the advice is printed, not run
        self.assertEqual(self.pc.kinds(), {"private"})
        self.assertEqual([p.name for p in (self.pc.home / "units").iterdir()], [])
        self.serve()
        self.pc.apply()
        self.assertEqual(self.pc.kinds(), {"shared"})

    def test_a_taken_port_is_a_logged_failed_start_and_the_lists_keep_the_start_command(self):
        self.serve()
        (self.pc.home / "port-taken").touch()
        self.pc.apply()
        self.assertEqual(self.pc.kinds(), {"private"})
        self.assertIn({"event": "start-failed", "result": "address"}, [{k: r[k] for k in ("event", "result")} for r in self.pc.log() if "result" in r])

    def test_without_a_systemd_user_manager_the_apply_ends_well_and_nothing_changes(self):
        (self.pc.home / "no-systemd").touch()
        self.pc.apply()
        self.assertEqual(self.pc.kinds(), {"private"})

    def test_off_without_systemd_says_what_is_left_and_a_later_off_or_apply_finishes_it(self):
        self.serve()
        units, lost = self.pc.home / "units", self.pc.home / "no-systemd"
        for finish in (lambda: self.pc.command("off"), self.pc.apply):
            self.pc.command("on") if units.exists() else self.pc.apply()
            lost.touch()
            done = self.pc.command("off", ok=False)
            self.assertEqual((done.returncode, done.stdout), (1, ""))
            self.assertIn("plane-shared.socket and plane-shared.service are gone, so the service may still run", done.stderr)
            self.assertEqual(self.pc.kinds(), {"private"})
            self.assertEqual({p.name for p in units.iterdir()}, {"plane-shared.socket", "plane-shared.service"})
            lost.unlink()
            finish()
            self.assertEqual(([p.name for p in units.iterdir()], self.pc.kinds()), ([], {"private"}))

    def test_a_kill_in_the_middle_leaves_every_list_readable_in_one_of_its_two_forms(self):
        self.serve()
        self.pc.apply()
        self.settled()
        mixed = 0
        for word in ("off", "on"):
            for step in range(14):   # the setting and six lists, each killed just before and just after the moment it is replaced
                killed = subprocess.run([sys.executable, "-c", KILL, str(self.pc.home / ".local/bin/plane-shared"), word, str(step)], env=self.pc.env, capture_output=True)
                self.assertEqual(killed.returncode, -signal.SIGKILL, (word, step, killed.stderr))
                self.assertLessEqual(self.pc.kinds(), {"shared", "private"})
                mixed += len(self.pc.kinds()) == 2
                shutil.rmtree(self.pc.home / ".claude.json.lock", ignore_errors=True)
                self.pc.command({"off": "on", "on": "off"}[word])
            self.pc.command(word)
        self.assertGreater(mixed, 10, "the kills came between two lists")
        self.pc.command("off")
        self.assertEqual(self.pc.kinds(), {"private"})

    def test_a_running_claude_that_holds_its_file_is_waited_for(self):
        self.serve()
        self.pc.apply()
        lock = self.pc.home / ".claude.json.lock"
        lock.mkdir()
        ended = threading.Event()
        self.addCleanup(ended.set)   # a failed `off` ends this test at once: the other thread must not wait on

        def session():
            data = json.loads((self.pc.home / ".claude.json").read_text())
            while "plane-mcp" not in (self.pc.home / ".local/share/agent-harness/canonical/mcp/servers.json").read_text() and not ended.is_set():   # the list before Claude's own: `off` is at the lock now
                time.sleep(0.01)
            data["numStartups"] = 7
            (self.pc.home / ".claude.json").write_text(json.dumps(data))
            os.rmdir(lock)
        writer = threading.Thread(target=session)
        writer.start()
        self.pc.command("off")
        writer.join()
        claude = json.loads((self.pc.home / ".claude.json").read_text())
        self.assertEqual((claude["numStartups"], "command" in claude["mcpServers"]["plane"]), (7, True))

    def test_reading_helpers_and_the_homelab_chat_are_refused_plane_in_either_state(self):
        """They run on the shared set-up, whose list has Plane; the check of the caller refuses the call. The tool's name comes from the list, as in Claude Code."""
        limits = runpy.run_path(str(REPO / "dot_local/share/agent-harness/hooks/caller_limits.py"))
        self.serve()
        self.pc.apply()
        for word in ("off", "on"):
            self.pc.command(word)
            servers = json.loads((self.pc.home / ".claude.json").read_text())["mcpServers"]
            name, = [n for n, entry in servers.items() if entry == self.pc.entries()[".claude.json"]]
            for kind in (limits["READ_ONLY"], limits["HOMELAB"]):
                for tool in ("workitem", "project"):
                    self.assertIn("list", limits["refusal"](kind, {"tool_name": f"mcp__{name}__{tool}", "tool_input": {"action": "list"}}) or "", (word, kind, tool))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Turning the shared Plane copy on and off, on a scratch computer (machine.py): no list is ever left without Plane, and an apply keeps the choice.

    python3 tests/plane-shared/test_switch.py -v
"""
import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from machine import Machine  # noqa: E402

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
        """Wait until the detached step has brought chezmoi's record up to date."""
        for _ in range(200):
            if any(row["event"] == "chezmoi-record" for row in self.pc.log()):
                return
            time.sleep(0.1)
        self.fail("no chezmoi-record line: %s" % self.pc.log())

    def test_the_first_apply_switches_every_list_once_the_shared_copy_has_answered(self):
        server = self.serve()
        self.pc.apply()
        self.assertEqual(server.seen, [{"private"}])
        self.assertEqual(self.pc.kinds(), {"shared"})
        self.assertEqual((self.pc.home / "units/plane-shared.socket").read_text().count(f"ListenStream=127.0.0.1:{self.pc.port}\n"), 1)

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
        self.assertEqual((self.pc.home / "systemctl.log").read_text().count("try-restart"), 1)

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
        self.assertIn("the next apply tries again", done.stdout + done.stderr)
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

    def test_a_kill_in_the_middle_leaves_every_list_readable_in_one_of_its_two_forms(self):
        self.serve()
        self.pc.apply()
        self.settled()
        for step in range(12):
            word = ("off", "on")[step % 2]
            running = subprocess.Popen([str(self.pc.home / ".local/bin/plane-shared"), word], env=self.pc.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.05 + 0.02 * step)
            running.send_signal(signal.SIGKILL)
            running.wait()
            self.assertLessEqual(self.pc.kinds(), {"shared", "private"})
            shutil.rmtree(self.pc.home / ".claude.json.lock", ignore_errors=True)
        self.pc.command("off")
        self.assertEqual(self.pc.kinds(), {"private"})

    def test_a_running_claude_that_holds_its_file_is_waited_for(self):
        self.serve()
        self.pc.apply()
        lock = self.pc.home / ".claude.json.lock"
        lock.mkdir()

        def session():
            data = json.loads((self.pc.home / ".claude.json").read_text())
            time.sleep(1)
            data["numStartups"] = 7
            (self.pc.home / ".claude.json").write_text(json.dumps(data))
            os.rmdir(lock)
        writer = threading.Thread(target=session)
        writer.start()
        self.pc.command("off")
        writer.join()
        claude = json.loads((self.pc.home / ".claude.json").read_text())
        self.assertEqual((claude["numStartups"], "command" in claude["mcpServers"]["plane"]), (7, True))

    def test_the_three_roles_without_plane_get_none_in_either_state(self):
        self.serve()
        self.pc.apply()
        for word in ("off", "on"):
            self.pc.command(word)
            for name in ("scout", "computer", "homelab-chat"):
                self.assertNotIn("plane", (self.pc.home / f".claude/fleet/mcp-{name}.json").read_text().lower().replace(str(self.pc.root).lower(), ""), (word, name))


if __name__ == "__main__":
    unittest.main()

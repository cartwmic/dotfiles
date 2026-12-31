"""~/.local/bin/browse (dot_local/bin/executable_browse): the real wrapper in a scratch HOME with a fake mise shim.
The last case is the gap it closes: a non-interactive `bash -c` started from a zsh that has only what ~/.zshenv gives it (the Mac agent shell: ~/.local/bin,
no mise shims, no mise install directory) must find `browse`. It uses the real ~/.zshenv from this source."""
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
import zsh_startup  # noqa: E402
from old_suite import pruned  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "dot_local/bin/executable_browse"
SHIM = '#!/bin/sh\necho "shim $*"\n[ "$1" = --version ] && echo 0.1.0\nenv | grep -q "^BROWSE_PATH_WRAPPER=" && echo guard-set\nexit 7\n'
BARE_PATH = "/usr/local/bin:/usr/bin:/bin"   # no mise anywhere on it


class WrapperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="browse-wrapper-test-")
        self.home = Path(self.tmp.name)
        (self.home / ".local/bin").mkdir(parents=True)
        self.wrapper = self.home / ".local/bin/browse"
        self.wrapper.write_text(WRAPPER.read_text())
        self.wrapper.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def shim(self, body=SHIM):
        p = self.home / ".local/share/mise/shims/browse"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
        p.chmod(0o755)

    def env(self, **extra):
        return dict({"HOME": str(self.home), "PATH": BARE_PATH}, **extra)

    def test_it_runs_the_shim_with_the_same_arguments_and_exit_code(self):
        self.shim()
        r = subprocess.run([str(self.wrapper), "pair", "--wait-seconds", "5"], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.splitlines()[0]), (7, "shim pair --wait-seconds 5"), r.stderr)

    def test_a_missing_shim_exits_127_and_names_the_fix(self):
        r = subprocess.run([str(self.wrapper), "--version"], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 127)
        self.assertIn("mise install", r.stderr)

    def test_a_shim_that_lands_back_on_the_wrapper_stops_instead_of_looping(self):
        # mise's shim searches PATH when it cannot resolve the tool, and finds ~/.local/bin/browse again.
        self.shim('#!/bin/sh\nexec "$HOME/.local/bin/browse" "$@"\n')
        r = subprocess.run([str(self.wrapper), "--version"], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 127, r.stdout + r.stderr)
        self.assertIn("mise did not resolve browse", r.stderr)

    def test_a_non_interactive_bash_started_from_zsh_with_only_zshenv_finds_browse(self):
        self.shim()
        (self.home / ".zshenv").write_text(zsh_startup.render("zshenv"))
        r = subprocess.run(["zsh", "-c", "bash -c 'browse --version'"], env={"HOME": str(self.home), "PATH": BARE_PATH, "ZDOTDIR": str(self.home)},
                           capture_output=True, text=True, timeout=60)
        self.assertIn("0.1.0", r.stdout.splitlines(), r.stdout + r.stderr)

    def test_without_the_wrapper_that_same_shell_cannot_find_browse(self):   # the failure the wrapper fixes, so the case above can fail
        self.shim()
        self.wrapper.unlink()
        (self.home / ".zshenv").write_text(zsh_startup.render("zshenv"))
        only = self.home / "only-zsh-and-bash"   # a PATH that holds nothing but the two shells, so no `browse` on the host can be found
        only.mkdir()
        for tool in ("zsh", "bash"):
            (only / tool).symlink_to(shutil.which(tool))
        r = subprocess.run([str(only / "zsh"), "-c", "bash -c 'browse --version'"], env={"HOME": str(self.home), "PATH": str(only), "ZDOTDIR": str(self.home)},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 127, r.stdout + r.stderr)
        self.assertIn("browse", r.stderr)   # the shell names the command it could not find
        self.assertNotIn("0.1.0", r.stdout)

    def _install_fake_systemctl(self, active=False, start_rc=0):
        unit = self.home / ".config/systemd/user/browse-relay.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Unit]\nDescription=test\n")
        fake_bin = self.home / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        log = self.home / "systemctl.log"
        active_flag = self.home / "relay-active"
        if active:
            active_flag.write_text("1\n")
        sc = fake_bin / "systemctl"
        sc.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{log}"\n'
            'if [ "$2" = "is-active" ]; then [ -f "' + str(active_flag) + '" ] && exit 0 || exit 3; fi\n'
            'if [ "$2" = "start" ]; then\n'
            f'  if [ "{start_rc}" -ne 0 ]; then echo "unit start failed" >&2; exit {start_rc}; fi\n'
            f'  echo 1 > "{active_flag}"\n'
            '  exit 0\n'
            'fi\n'
            'if [ "$2" = "restart" ]; then\n'
            f'  if [ "{start_rc}" -ne 0 ]; then echo "unit restart failed" >&2; exit {start_rc}; fi\n'
            f'  echo 1 > "{active_flag}"\n'
            '  exit 0\n'
            'fi\n'
            "exit 0\n"
        )
        sc.chmod(0o755)
        return fake_bin, log, active_flag

    def test_stop_during_proxy_launch(self):
        from procscan import stop_at_launch
        hook = stop_at_launch(self.home, self.home / ".local/share/mise/shims/browse", wait_for_stop=True)
        self.shim("""#!/usr/bin/env python3
import os, signal, sys
def stopped(*_):
    open(os.path.join(os.environ["HOME"], "stopped"), "w").close()
    sys.exit(0)
signal.signal(signal.SIGTERM, stopped)
signal.alarm(5)
os.kill(os.getpid(), signal.SIGSTOP)
signal.pause()
""")
        fake_bin, _, _ = self._install_fake_systemctl(active=True)
        r = subprocess.run([str(self.wrapper), "mcp"], input="", env=self.env(PATH=f"{fake_bin}:{BARE_PATH}", **hook),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 143, r.stderr)
        self.assertTrue((self.home / "stopped").exists())

    def test_when_relay_unit_exists_relay_commands_start_it_and_status_skips_it(self):
        self.shim('#!/bin/sh\necho "shim $* autostart=${OPENCODE_BROWSER_AUTOSTART:-unset}"\nexit 7\n')
        fake_bin, log, _ = self._install_fake_systemctl(active=False)
        env = self.env(PATH=f"{fake_bin}:{BARE_PATH}")
        r = subprocess.run([str(self.wrapper), "mcp"], input="", env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.splitlines()[0]), (7, "shim mcp autostart=0"), r.stderr)
        self.assertEqual(log.read_text().splitlines(), [
            "--user is-active --quiet browse-relay.service",
            "--user reset-failed browse-relay.service",
            "--user start browse-relay.service",
        ])
        log.unlink()
        r_status = subprocess.run([str(self.wrapper), "status"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((r_status.returncode, r_status.stdout.splitlines()[0]), (7, "shim status autostart=unset"), r_status.stderr)
        self.assertFalse(log.exists(), "status must not start the relay service")

    def test_mcp_proxy_restarts_relay_service_on_tools_call_after_relay_stops(self):
        # Simulates a long-lived `browse mcp` session whose relay service stops, then receives tools/call.
        self.shim(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "assert os.environ.get('OPENCODE_BROWSER_AUTOSTART') == '0'\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    print(json.dumps({'id': msg.get('id'), 'method': msg.get('method'), 'autostart': os.environ['OPENCODE_BROWSER_AUTOSTART']}), flush=True)\n"
        )
        fake_bin, log, active_flag = self._install_fake_systemctl(active=False)
        env = self.env(PATH=f"{fake_bin}:{BARE_PATH}")
        proc = subprocess.Popen([str(self.wrapper), "mcp"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
            proc.stdin.flush()
            first = json.loads(proc.stdout.readline())
            self.assertEqual(first, {"id": 1, "method": "tools/list", "autostart": "0"})
            # Relay service stops while the chat stays open.
            active_flag.unlink()
            log.unlink()
            # Next tools/call from the same open chat must start browse-relay.service before forwarding to browse mcp.
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "tabs"}}) + "\n")
            proc.stdin.flush()
            second = json.loads(proc.stdout.readline())
            self.assertEqual(second, {"id": 2, "method": "tools/call", "autostart": "0"})
            self.assertTrue(active_flag.exists(), "tools/call must restart browse-relay.service after it stops")
            self.assertEqual(log.read_text().splitlines(), [
                "--user is-active --quiet browse-relay.service",
                "--user reset-failed browse-relay.service",
                "--user start browse-relay.service",
            ])
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=15)

    def test_cli_relay_command_fails_loudly_and_logs_when_service_start_fails(self):
        self.shim()
        fake_bin, _log, _flag = self._install_fake_systemctl(active=False, start_rc=1)
        # Point at an unused port so relay_alive() returns false.
        env = self.env(PATH=f"{fake_bin}:{BARE_PATH}", BROWSE_RELAY_UNIT="browse-relay.service", OPENCODE_BROWSER_PORT="19997")
        r = subprocess.run([str(self.wrapper), "tabs"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("failed to start browse-relay.service", r.stderr)
        self.assertEqual(r.stdout, "", "must not silently fall back to spawning an in-chat relay")
        wrapper_log = (self.home / ".local/state/browse/logs/relay-wrapper.log").read_text()
        self.assertIn("action=start reason=tabs unit=browse-relay.service rc=1", wrapper_log)

    def test_cli_reuses_healthy_existing_relay_with_autostart_off_when_service_start_fails(self):
        class VersionHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"version":"0.1.0","pid":12345}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, _fmt, *_args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), VersionHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        self.shim('#!/bin/sh\necho "shim $* autostart=${OPENCODE_BROWSER_AUTOSTART:-unset}"\nexit 0\n')
        fake_bin, _log, _flag = self._install_fake_systemctl(active=False, start_rc=1)
        env = self.env(PATH=f"{fake_bin}:{BARE_PATH}", BROWSE_RELAY_UNIT="browse-relay.service", OPENCODE_BROWSER_PORT=str(port))
        r = subprocess.run([str(self.wrapper), "tabs"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "shim tabs autostart=0"), r.stderr)
        wrapper_log = (self.home / ".local/state/browse/logs/relay-wrapper.log").read_text()
        self.assertIn("action=reuse-existing reason=tabs unit=browse-relay.service", wrapper_log)

    def test_restart_restarts_the_relay_service_directly(self):
        self.shim()
        fake_bin, log, _ = self._install_fake_systemctl(active=True)
        env = self.env(PATH=f"{fake_bin}:{BARE_PATH}")
        r = subprocess.run([str(self.wrapper), "restart"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(log.read_text().splitlines(), [
            "--user reset-failed browse-relay.service",
            "--user restart browse-relay.service",
        ])

    def test_missing_session_bus_env_defaults_to_uid_runtime_dir_and_bus_socket(self):
        # Reproduces callers like codex app-server that strip XDG_RUNTIME_DIR and DBUS_SESSION_BUS_ADDRESS.
        self.shim('#!/bin/sh\necho "shim $*"\nexit 0\n')
        fake_bin, _log, _flag = self._install_fake_systemctl(active=False)
        env_log = self.home / "systemctl-env.log"
        sc = fake_bin / "systemctl"
        sc.write_text(
            "#!/bin/sh\n"
            f'printf "XDG=%s DBUS=%s ARGS=%s\\n" "${{XDG_RUNTIME_DIR:-UNSET}}" "${{DBUS_SESSION_BUS_ADDRESS:-UNSET}}" "$*" >> "{env_log}"\n'
            'if [ "$2" = "is-active" ]; then exit 3; fi\n'
            "exit 0\n"
        )
        sc.chmod(0o755)
        uid = os.getuid()
        expected_xdg = f"/run/user/{uid}"
        expected_dbus = f"unix:path=/run/user/{uid}/bus"
        # Minimal environment with neither XDG_RUNTIME_DIR nor DBUS_SESSION_BUS_ADDRESS set.
        bare_env = {"HOME": str(self.home), "PATH": f"{fake_bin}:{BARE_PATH}"}
        for subcmd, stdin_data in (("tabs", None), ("mcp", "")):
            with self.subTest(subcmd=subcmd):
                if env_log.exists():
                    env_log.unlink()
                r = subprocess.run([str(self.wrapper), subcmd], input=stdin_data, env=bare_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                lines = env_log.read_text().splitlines()
                self.assertTrue(lines, "systemctl --user must have been called")
                for line in lines:
                    self.assertIn(f"XDG={expected_xdg}", line)
                    self.assertIn(f"DBUS={expected_dbus}", line)
        # Existing values are preserved rather than overwritten.
        env_log.unlink()
        custom_env = dict(bare_env, XDG_RUNTIME_DIR="/tmp/custom-xdg", DBUS_SESSION_BUS_ADDRESS="unix:path=/tmp/custom-bus")
        r = subprocess.run([str(self.wrapper), "tabs"], env=custom_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for line in env_log.read_text().splitlines():
            self.assertIn("XDG=/tmp/custom-xdg", line)
            self.assertIn("DBUS=unix:path=/tmp/custom-bus", line)
        # Missing PATH is defaulted and exported for child shims even when invoked with a minimal env.
        self.shim('#!/bin/sh\nenv | grep -q "^PATH="\n')
        r_no_path = subprocess.run([str(self.wrapper), "--version"], env={"HOME": str(self.home)}, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_no_path.returncode, 0, r_no_path.stdout + r_no_path.stderr)


if __name__ == "__main__":
    unittest.main()

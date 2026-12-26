"""Tests for browse-relay.service, wait-relay.py readiness ownership check, 94_browse_relay_linux.sh, and shell PATH precedence."""
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "dot_config/systemd/user/browse-relay.service"
WAIT_SCRIPT = ROOT / "dot_local/share/browse-wrapper/wait-relay.py"
RELOAD_TMPL = ROOT / "run_onchange_after_94_browse_relay_linux.sh.tmpl"
DROPIN_TMPL = ROOT / "dot_config/systemd/user/t3code.service.d/10-path.conf.tmpl"
CHEZMOI = shutil.which("chezmoi")


def start_version_server(reported_pid):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/version":
                body = json.dumps({"version": "0.1.0", "pid": reported_pid, "managed": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, _fmt, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def render_template(path, home="/home/test", profile="personal", os_name="linux"):
    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "c.yaml"
        cfg.write_text("{}\n")
        payload = {"profile": profile, "chezmoi": {"os": os_name, "homeDir": home, "sourceDir": str(ROOT)}}
        return subprocess.run(
            [CHEZMOI, "--source", str(ROOT), "--config", str(cfg), "execute-template", "--override-data", json.dumps(payload)],
            input=path.read_text(),
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout


class BrowseRelayServiceTest(unittest.TestCase):
    def test_unit_sets_managed_relay_and_uses_wait_relay(self):
        text = UNIT.read_text()
        self.assertIn("Environment=OPENCODE_BROWSER_MANAGED_RELAY=1", text)
        self.assertIn("ExecStart=%h/.local/share/mise/shims/browse serve", text)
        self.assertIn("ExecStartPost=/usr/bin/python3 %h/.local/share/browse-wrapper/wait-relay.py $MAINPID", text)
        self.assertIn("Restart=on-failure", text)

    def test_wait_relay_rejects_foreign_pid_on_default_port(self):
        # An older chat's relay already owns the configured port (pid 1 is not owned by this test process).
        server, port = start_version_server(reported_pid=1)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        with tempfile.TemporaryDirectory(prefix="wait-relay-") as td:
            env = dict(
                os.environ,
                XDG_STATE_HOME=td,
                OPENCODE_BROWSER_PORT=str(port),
                BROWSE_RELAY_WAIT_ATTEMPTS="2",
            )
            r = subprocess.run(["python3", str(WAIT_SCRIPT), str(os.getpid())], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 1, "must not accept an unrelated process's /version as ready")

    def test_wait_relay_accepts_service_pid_on_next_free_port_from_relay_json(self):
        # Configured port is unused/busy, while the service's own relay bound an alternate port recorded in relay.json.
        server, actual_port = start_version_server(reported_pid=os.getpid())
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        cfg_port = actual_port + 1
        with tempfile.TemporaryDirectory(prefix="wait-relay-") as td:
            relay_json = Path(td) / "browse/relays" / str(cfg_port) / "relay.json"
            relay_json.parent.mkdir(parents=True)
            relay_json.write_text(json.dumps({"port": actual_port, "configuredPort": cfg_port, "pid": os.getpid()}))
            env = dict(
                os.environ,
                XDG_STATE_HOME=td,
                OPENCODE_BROWSER_PORT=str(cfg_port),
                BROWSE_RELAY_WAIT_ATTEMPTS="3",
            )
            r = subprocess.run(["python3", str(WAIT_SCRIPT), str(os.getpid())], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_wait_relay_fails_immediately_when_main_pid_is_dead(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        with tempfile.TemporaryDirectory(prefix="wait-relay-") as td:
            env = dict(os.environ, XDG_STATE_HOME=td, OPENCODE_BROWSER_PORT="19999", BROWSE_RELAY_WAIT_ATTEMPTS="50")
            r = subprocess.run(["python3", str(WAIT_SCRIPT), str(dead.pid)], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 1)

    @unittest.skipUnless(CHEZMOI, "needs chezmoi")
    def test_reload_script_reloads_daemon_and_restarts_only_when_active(self):
        rendered = render_template(RELOAD_TMPL)
        self.assertIn("# unit:", rendered)
        self.assertIn("# wait:", rendered)
        pin_sha = hashlib.sha256((ROOT / "dot_config/mise/conf.d/browse.toml").read_bytes()).hexdigest()
        self.assertIn(f"# pin:  {pin_sha}", rendered)
        for active, expected in (
            (False, ["--user show-environment", "--user daemon-reload", "--user is-active --quiet browse-relay.service"]),
            (True, ["--user show-environment", "--user daemon-reload", "--user is-active --quiet browse-relay.service", "--user restart browse-relay.service"]),
        ):
            with self.subTest(active=active), tempfile.TemporaryDirectory(prefix="reload-94-") as td:
                td_p = Path(td)
                log = td_p / "systemctl.log"
                sc = td_p / "systemctl"
                sc.write_text(
                    "#!/bin/sh\n"
                    f'echo "$*" >> "{log}"\n'
                    'if [ "$2" = "is-active" ]; then exit ' + ("0" if active else "3") + '; fi\n'
                    "exit 0\n"
                )
                sc.chmod(0o755)
                r = subprocess.run(["/bin/sh", "-c", rendered], env={"HOME": td, "PATH": f"{td}:/usr/bin:/bin"}, capture_output=True, text=True, timeout=15)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(log.read_text().splitlines(), expected)

    @unittest.skipUnless(CHEZMOI, "needs chezmoi")
    def test_t3_path_puts_browse_wrapper_ahead_of_mise_shims(self):
        out = render_template(DROPIN_TMPL)
        path_line = next(line for line in out.splitlines() if line.startswith("Environment=PATH="))
        self.assertLess(path_line.index(".local/share/browse-wrapper/bin"), path_line.index(".local/share/mise/shims"))


if __name__ == "__main__":
    unittest.main()

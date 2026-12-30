"""Offline tests for the Gitea CLI installer, onchange hook, and `gt` runtime wrapper."""

import functools
import hashlib
import http.server
import json
import lzma
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "dot_local/user_scripts/executable_install_gitea_cli.sh"
WRAPPER = ROOT / "dot_local/bin/executable_gt"
ONCHANGE = ROOT / "run_onchange_after_69_gitea_cli.sh.tmpl"


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class GiteaCliTests(unittest.TestCase):
    def test_installer_verifies_checksum_decompresses_logs_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            serve_dir = tmp_path / "serve"
            serve_dir.mkdir()
            payload = b"#!/bin/sh\necho fake-gt-ok \"$@\"\n"
            archive = serve_dir / "gitea-cli-2.3.0-linux-arm64.xz"
            archive.write_bytes(lzma.compress(payload))
            sha = hashlib.sha256(archive.read_bytes()).hexdigest()

            handler = functools.partial(QuietHandler, directory=str(serve_dir))
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                dest = tmp_path / "dest"
                state_dir = tmp_path / "state"
                env = {
                    **os.environ,
                    "XDG_STATE_HOME": str(state_dir),
                    "GITEA_CLI_BASE_URL": f"http://127.0.0.1:{port}",
                    "GITEA_CLI_DEST": str(dest),
                    "GITEA_CLI_PLATFORM": "linux-arm64",
                    "GITEA_CLI_PIN_SHA256": sha,
                }
                res = subprocess.run(["sh", str(INSTALLER)], env=env, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
                installed = dest / "gt"
                self.assertTrue(installed.is_file())
                self.assertEqual(installed.read_bytes(), payload)
                self.assertTrue(os.access(installed, os.X_OK))
                self.assertEqual((dest / ".pin").read_text().strip(), f"v2.3.0 linux-arm64 {sha}")

                env_offline = {**env, "GITEA_CLI_BASE_URL": "http://127.0.0.1:1"}
                res2 = subprocess.run(["sh", str(INSTALLER)], env=env_offline, capture_output=True, text=True)
                self.assertEqual(res2.returncode, 0, res2.stderr)

                dest_bad = tmp_path / "dest-bad"
                env_bad = {**env, "GITEA_CLI_DEST": str(dest_bad), "GITEA_CLI_PIN_SHA256": "0" * 64}
                res_bad = subprocess.run(["sh", str(INSTALLER)], env=env_bad, capture_output=True, text=True)
                self.assertNotEqual(res_bad.returncode, 0)
                self.assertIn("checksum mismatch", res_bad.stderr)
                self.assertFalse((dest_bad / "gt").exists())

                log_path = state_dir / "agent-harness/gitea-cli-install.jsonl"
                entries = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
                self.assertEqual([e["event"] for e in entries], ["installed", "already-installed", "failed"])
                self.assertEqual([e["exit"] for e in entries], [0, 0, 1])
                for entry in entries:
                    self.assertIn("duration_ms", entry)
                    self.assertEqual(entry["version"], "v2.3.0")
            finally:
                server.shutdown()
                server.server_close()

    def test_wrapper_auth_lookup_skips_version_and_explicit_token_and_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            git_log = tmp_path / "git-calls.log"

            fake_gt = tmp_path / "fake-gt"
            fake_gt.write_text(
                "#!/bin/sh\n"
                "printf 'HOST=%s\\nTOKEN=%s\\nARGS=%s\\n' \"${GITEA_CLI_HOST:-}\" \"${GITEA_TOKEN:-}\" \"$*\"\n"
            )
            fake_gt.chmod(fake_gt.stat().st_mode | stat.S_IEXEC)

            fake_git = tmp_path / "git"
            fake_git.write_text(
                "#!/bin/sh\n"
                "body=$(cat)\n"
                f"printf '%s\\n---\\n' \"$body\" >> '{git_log}'\n"
                "if [ \"$1\" = credential ] && [ \"$2\" = fill ]; then\n"
                "  case \"$body\" in\n"
                "    *'protocol=https'*'host=gitea.internal.cartwmic.com'*)\n"
                "      printf 'protocol=https\\nhost=gitea.internal.cartwmic.com\\nusername=cartwmic\\npassword=tok-from-cred\\n'\n"
                "      exit 0 ;;\n"
                "  esac\n"
                "fi\n"
                "exit 1\n"
            )
            fake_git.chmod(fake_git.stat().st_mode | stat.S_IEXEC)

            base_env = {
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "HOME": str(tmp_path),
                "XDG_STATE_HOME": str(state_dir),
                "GITEA_CLI_BIN": str(fake_gt),
            }

            # Local version/help commands must not invoke git credential fill.
            res_ver = subprocess.run(["sh", str(WRAPPER), "--version"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res_ver.returncode, 0, res_ver.stderr)
            self.assertIn("TOKEN=\n", res_ver.stdout)
            self.assertFalse(git_log.exists(), "version check should not invoke git credential fill")

            # Explicit GITEA_TOKEN must win and must not invoke git credential fill.
            explicit_env = {
                **base_env,
                "GITEA_CLI_HOST": "https://example.test",
                "GITEA_TOKEN": "explicit-tok",
            }
            res_exp = subprocess.run(["sh", str(WRAPPER), "api", "user"], env=explicit_env, capture_output=True, text=True)
            self.assertEqual(res_exp.returncode, 0, res_exp.stderr)
            self.assertIn("HOST=https://example.test\n", res_exp.stdout)
            self.assertIn("TOKEN=explicit-tok\n", res_exp.stdout)
            self.assertFalse(git_log.exists(), "explicit GITEA_TOKEN should not invoke git credential fill")

            # Authenticated command without GITEA_TOKEN reads git credential fill with matching host/protocol.
            res_auth = subprocess.run(["sh", str(WRAPPER), "auth", "status"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res_auth.returncode, 0, res_auth.stderr)
            self.assertIn("HOST=https://gitea.internal.cartwmic.com\n", res_auth.stdout)
            self.assertIn("TOKEN=tok-from-cred\n", res_auth.stdout)
            self.assertIn("ARGS=auth status\n", res_auth.stdout)
            self.assertTrue(git_log.exists())

            log_path = state_dir / "agent-harness/gitea-cli.jsonl"
            entries = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
            self.assertEqual([e["auth"] for e in entries], ["none", "env", "git-credential"])
            self.assertEqual([e["command"] for e in entries], ["--version", "api", "auth"])
            self.assertEqual([e["exit"] for e in entries], [0, 0, 0])
            raw_log = log_path.read_text()
            self.assertNotIn("tok-from-cred", raw_log)
            self.assertNotIn("explicit-tok", raw_log)

            refuse_bin = tmp_path / "agent-refuse"
            refuse_bin.symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")
            missing_env = {**base_env, "GITEA_CLI_BIN": str(tmp_path / "missing")}
            res_miss = subprocess.run(["sh", str(WRAPPER), "version"], env=missing_env, capture_output=True, text=True)
            self.assertEqual(res_miss.returncode, 127)
            self.assertIn("binary not found", res_miss.stderr)

    def test_onchange_hook_runs_installer_in_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stub = tmp_path / ".local/user_scripts/install_gitea_cli.sh"
            stub.parent.mkdir(parents=True)
            marker = tmp_path / "ran"
            stub.write_text(f"#!/bin/sh\necho ok > '{marker}'\n")
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

            # Execute the non-comment shell body of run_onchange_after_69_gitea_cli.sh.tmpl.
            lines = [ln for ln in ONCHANGE.read_text().splitlines() if not ln.startswith("#")]
            script = tmp_path / "hook.sh"
            script.write_text("#!/bin/sh\n" + "\n".join(lines) + "\n")
            res = subprocess.run(["sh", str(script)], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(marker.read_text().strip(), "ok")


if __name__ == "__main__":
    unittest.main()

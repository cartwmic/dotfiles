"""Offline tests for the Gitea CLI installer and `gt` runtime wrapper."""

import functools
import hashlib
import http.server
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
    def test_installer_verifies_checksum_decompresses_and_is_idempotent(self):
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
                env = {
                    **os.environ,
                    "GITEA_CLI_BASE_URL": f"http://127.0.0.1:{port}",
                    "GITEA_CLI_DEST": str(dest),
                    "GITEA_CLI_PLATFORM": "linux-arm64",
                    "GITEA_CLI_PIN_SHA256": sha,
                    "GITEA_CLI_RETRY_DELAY": "0",
                }
                res = subprocess.run(["sh", str(INSTALLER)], env=env, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
                installed = dest / "gt"
                self.assertTrue(installed.is_file())
                self.assertEqual(installed.read_bytes(), payload)
                self.assertTrue(os.access(installed, os.X_OK))
                self.assertEqual((dest / ".pin").read_text().strip(), f"v2.3.0 linux-arm64 {sha}")

                # Repeat run must succeed without touching the network.
                env_offline = {**env, "GITEA_CLI_BASE_URL": "http://127.0.0.1:1"}
                res2 = subprocess.run(["sh", str(INSTALLER)], env=env_offline, capture_output=True, text=True)
                self.assertEqual(res2.returncode, 0, res2.stderr)

                # Bad checksum must fail and leave no binary behind.
                dest_bad = tmp_path / "dest-bad"
                env_bad = {**env, "GITEA_CLI_DEST": str(dest_bad), "GITEA_CLI_PIN_SHA256": "0" * 64}
                res_bad = subprocess.run(["sh", str(INSTALLER)], env=env_bad, capture_output=True, text=True)
                self.assertNotEqual(res_bad.returncode, 0)
                self.assertIn("checksum mismatch", res_bad.stderr)
                self.assertFalse((dest_bad / "gt").exists())
            finally:
                server.shutdown()
                server.server_close()

    def test_wrapper_reads_git_credential_and_respects_explicit_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_gt = tmp_path / "fake-gt"
            fake_gt.write_text(
                "#!/bin/sh\n"
                "printf 'HOST=%s\\nTOKEN=%s\\nARGS=%s\\n' \"${GITEA_CLI_HOST:-}\" \"${GITEA_TOKEN:-}\" \"$*\"\n"
            )
            fake_gt.chmod(fake_gt.stat().st_mode | stat.S_IEXEC)

            fake_git = tmp_path / "git"
            fake_git.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = credential ] && [ \"$2\" = fill ]; then\n"
                "  printf 'protocol=https\\nhost=gitea.internal.cartwmic.com\\nusername=cartwmic\\npassword=tok-from-cred\\n'\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n"
            )
            fake_git.chmod(fake_git.stat().st_mode | stat.S_IEXEC)

            base_env = {
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "HOME": str(tmp_path),
                "GITEA_CLI_BIN": str(fake_gt),
            }
            res = subprocess.run(["sh", str(WRAPPER), "auth", "status"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("HOST=https://gitea.internal.cartwmic.com\n", res.stdout)
            self.assertIn("TOKEN=tok-from-cred\n", res.stdout)
            self.assertIn("ARGS=auth status\n", res.stdout)

            # Explicit env wins and skips git credential fill.
            explicit_env = {
                **base_env,
                "GITEA_CLI_HOST": "https://example.test",
                "GITEA_TOKEN": "explicit-tok",
            }
            res2 = subprocess.run(["sh", str(WRAPPER), "version"], env=explicit_env, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("HOST=https://example.test\n", res2.stdout)
            self.assertIn("TOKEN=explicit-tok\n", res2.stdout)

            # Missing binary fails cleanly with exit 127 via agent-refuse.
            refuse_bin = tmp_path / "agent-refuse"
            refuse_bin.symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")
            missing_env = {
                **base_env,
                "XDG_STATE_HOME": str(tmp_path / "state"),
                "GITEA_CLI_BIN": str(tmp_path / "missing"),
            }
            res3 = subprocess.run(["sh", str(WRAPPER), "version"], env=missing_env, capture_output=True, text=True)
            self.assertEqual(res3.returncode, 127)
            self.assertIn("binary not found", res3.stderr)

    def test_onchange_script_hashes_and_invokes_installer(self):
        text = ONCHANGE.read_text()
        self.assertIn('include "dot_local/user_scripts/executable_install_gitea_cli.sh" | sha256sum', text)
        self.assertIn('exec "$HOME/.local/user_scripts/install_gitea_cli.sh"', text)


if __name__ == "__main__":
    unittest.main()

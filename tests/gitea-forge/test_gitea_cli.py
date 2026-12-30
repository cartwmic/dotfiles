"""Offline tests for the Gitea CLI installer, onchange hook, and `gt` runtime wrapper."""

import functools
import hashlib
import http.server
import json
import lzma
import os
from pathlib import Path
import shutil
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
    def test_installer_verifies_checksum_decompresses_logs_and_records_unexpected_failures(self):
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

                blocker = tmp_path / "not-a-dir"
                blocker.write_text("x")
                env_unwritable = {**env, "GITEA_CLI_DEST": str(blocker)}
                res_unw = subprocess.run(["sh", str(INSTALLER)], env=env_unwritable, capture_output=True, text=True)
                self.assertNotEqual(res_unw.returncode, 0)

                log_path = state_dir / "agent-harness/gitea-cli-install.jsonl"
                entries = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
                self.assertEqual([e["event"] for e in entries], ["installed", "already-installed", "failed", "failed"])
                self.assertEqual([e["exit"] for e in entries][:3], [0, 0, 1])
                self.assertNotEqual(entries[3]["exit"], 0)
                self.assertEqual(entries[2]["step"], "sha256")
                self.assertEqual(entries[3]["step"], "mkdir")
                self.assertEqual(entries[3]["reason"], "step-mkdir-failed")
                for entry in entries:
                    self.assertTrue(entry["action_id"])
                    self.assertIn("duration_ms", entry)
                    self.assertEqual(entry["version"], "v2.3.0")
            finally:
                server.shutdown()
                server.server_close()

    def test_wrapper_auth_skips_nested_help_distinguishes_actions_and_redacts_long_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            git_log = tmp_path / "git-calls.log"
            pad = "x" * 155

            fake_gt = tmp_path / "fake-gt"
            fake_gt.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = fail-short ]; then\n"
                "  printf 'simulated\\tfailure with %s\\n' \"${GITEA_TOKEN:-none}\" >&2\n"
                "  exit 4\n"
                "fi\n"
                "if [ \"$1\" = fail-long ]; then\n"
                f"  printf '%s%s\\n' '{pad}' \"${{GITEA_TOKEN:-none}}\" >&2\n"
                "  exit 5\n"
                "fi\n"
                "stdin_val=''\n"
                "for a in \"$@\"; do\n"
                "  if [ \"$a\" = '-' ]; then stdin_val=$(cat); break; fi\n"
                "done\n"
                "printf 'HOST=%s\\nTOKEN=%s\\nARGS=%s\\nSTDIN=%s\\n' \"${GITEA_CLI_HOST:-}\" \"${GITEA_TOKEN:-}\" \"$*\" \"$stdin_val\"\n"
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

            res_ver = subprocess.run(["sh", str(WRAPPER), "--version"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res_ver.returncode, 0, res_ver.stderr)
            self.assertIn("TOKEN=\n", res_ver.stdout)
            res_help = subprocess.run(["sh", str(WRAPPER), "auth", "--help"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res_help.returncode, 0, res_help.stderr)
            self.assertIn("TOKEN=\n", res_help.stdout)
            self.assertFalse(git_log.exists(), "version and nested --help should not invoke git credential fill")

            explicit_env = {
                **base_env,
                "GITEA_CLI_HOST": "https://example.test",
                "GITEA_TOKEN": "explicit-tok",
            }
            res_get = subprocess.run(["sh", str(WRAPPER), "api", "repos/a/b/pulls/1"], env=explicit_env, capture_output=True, text=True)
            self.assertEqual(res_get.returncode, 0, res_get.stderr)
            self.assertIn("HOST=https://example.test\n", res_get.stdout)
            self.assertIn("TOKEN=explicit-tok\n", res_get.stdout)
            self.assertIn("ARGS=api repos/a/b/pulls/1\n", res_get.stdout)

            res_post = subprocess.run(["sh", str(WRAPPER), "api", "-X", "POST", "repos/a/b/pulls/1/merge"], env=explicit_env, capture_output=True, text=True)
            self.assertEqual(res_post.returncode, 0, res_post.stderr)
            self.assertIn("HOST=https://example.test\n", res_post.stdout)
            self.assertIn("TOKEN=explicit-tok\n", res_post.stdout)
            self.assertIn("ARGS=api -X POST repos/a/b/pulls/1/merge\n", res_post.stdout)
            self.assertFalse(git_log.exists(), "explicit GITEA_TOKEN should not invoke git credential fill")

            res_auth = subprocess.run(["sh", str(WRAPPER), "auth", "status"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res_auth.returncode, 0, res_auth.stderr)
            self.assertIn("HOST=https://gitea.internal.cartwmic.com\n", res_auth.stdout)
            self.assertIn("TOKEN=tok-from-cred\n", res_auth.stdout)
            self.assertIn("ARGS=auth status\n", res_auth.stdout)
            self.assertTrue(git_log.exists())

            # T3's exact API command form targeting another host via --host must never receive the home token,
            # must forward args and stdin body intact, and must log the selected host and full operation.
            res_other = subprocess.run(
                [
                    "sh", str(WRAPPER), "api", "--include",
                    "--host", "https://other.example.test",
                    "--user", "alice",
                    "--method", "POST",
                    "--input", "-",
                    "https://other.example.test/api/v1/repos/a/b/pulls/1/merge",
                ],
                env=base_env,
                input='{"merge":"squash"}',
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_other.returncode, 0, res_other.stderr)
            self.assertIn("TOKEN=\n", res_other.stdout)
            self.assertIn("ARGS=api --include --host https://other.example.test --user alice --method POST --input - https://other.example.test/api/v1/repos/a/b/pulls/1/merge\n", res_other.stdout)
            self.assertIn('STDIN={"merge":"squash"}\n', res_other.stdout)
            self.assertNotIn("tok-from-cred", res_other.stdout)
            self.assertIn("host=other.example.test", git_log.read_text())

            # Equals form (--host=<non-default>) must also override default host and never leak the home token.
            res_eq = subprocess.run(
                [
                    "sh", str(WRAPPER), "api", "--include",
                    "--host=https://eq.example.test",
                    "--method", "GET",
                    "https://eq.example.test/api/v1/repos/a/b/pulls",
                ],
                env=base_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_eq.returncode, 0, res_eq.stderr)
            self.assertIn("TOKEN=\n", res_eq.stdout)
            self.assertIn("ARGS=api --include --host=https://eq.example.test --method GET https://eq.example.test/api/v1/repos/a/b/pulls\n", res_eq.stdout)
            self.assertIn("host=eq.example.test", git_log.read_text())

            # T3's exact API command form targeting the home host via --host= receives the home token and matching host env.
            res_home_t3 = subprocess.run(
                [
                    "sh", str(WRAPPER), "api", "--include",
                    "--host=https://gitea.internal.cartwmic.com",
                    "--method", "GET",
                    "https://gitea.internal.cartwmic.com/api/v1/repos/a/b/pulls",
                ],
                env=base_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_home_t3.returncode, 0, res_home_t3.stderr)
            self.assertIn("HOST=https://gitea.internal.cartwmic.com\n", res_home_t3.stdout)
            self.assertIn("TOKEN=tok-from-cred\n", res_home_t3.stdout)
            self.assertIn("ARGS=api --include --host=https://gitea.internal.cartwmic.com --method GET https://gitea.internal.cartwmic.com/api/v1/repos/a/b/pulls\n", res_home_t3.stdout)

            # Short failing diagnostic with internal tab must replay stderr and preserve redacted text in JSON.
            res_fail_short = subprocess.run(["sh", str(WRAPPER), "fail-short"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res_fail_short.returncode, 4)
            self.assertIn("simulated\tfailure", res_fail_short.stderr)

            # Failing command with token spanning across the 160-char boundary must redact before truncating.
            res_fail_long = subprocess.run(["sh", str(WRAPPER), "fail-long"], env=base_env, capture_output=True, text=True)
            self.assertEqual(res_fail_long.returncode, 5)
            self.assertIn(pad, res_fail_long.stderr)

            log_path = state_dir / "agent-harness/gitea-cli.jsonl"
            entries = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
            self.assertEqual([e["command"] for e in entries], ["--version", "auth", "api", "api", "auth", "api", "api", "api", "fail-short", "fail-long"])
            self.assertEqual([e["auth"] for e in entries], ["none", "none", "env", "env", "git-credential", "none", "none", "git-credential", "git-credential", "git-credential"])
            self.assertEqual([e["exit"] for e in entries], [0, 0, 0, 0, 0, 0, 0, 0, 4, 5])
            self.assertEqual(entries[2]["action"], "api GET repos/a/b/pulls/1")
            self.assertEqual(entries[3]["action"], "api POST repos/a/b/pulls/1/merge")
            self.assertEqual(entries[4]["action"], "auth status")
            self.assertEqual(entries[5]["host"], "https://other.example.test")
            self.assertEqual(entries[5]["action"], "api POST https://other.example.test/api/v1/repos/a/b/pulls/1/merge")
            self.assertEqual(entries[6]["host"], "https://eq.example.test")
            self.assertEqual(entries[6]["action"], "api GET https://eq.example.test/api/v1/repos/a/b/pulls")
            self.assertEqual(entries[7]["host"], "https://gitea.internal.cartwmic.com")
            self.assertEqual(entries[7]["action"], "api GET https://gitea.internal.cartwmic.com/api/v1/repos/a/b/pulls")
            self.assertEqual(entries[8]["error"], "simulated\tfailure with <redacted>")
            self.assertIn("<reda", entries[9]["error"])
            for entry in entries:
                self.assertTrue(entry["action_id"])
                self.assertGreaterEqual(entry["duration_ms"], 0)
            raw_log = log_path.read_text()
            self.assertNotIn("tok-from-cred", raw_log)
            self.assertNotIn("tok-f", raw_log)
            self.assertNotIn("explicit-tok", raw_log)

            refuse_bin = tmp_path / "agent-refuse"
            refuse_bin.symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")
            missing_env = {**base_env, "GITEA_CLI_BIN": str(tmp_path / "missing")}
            res_miss = subprocess.run(["sh", str(WRAPPER), "version"], env=missing_env, capture_output=True, text=True)
            self.assertEqual(res_miss.returncode, 127)
            self.assertIn("binary not found", res_miss.stderr)

    def test_onchange_hook_hash_changes_on_installer_edit_and_runs_installer(self):
        chezmoi = shutil.which("chezmoi")
        self.assertIsNotNone(chezmoi, "chezmoi must be on PATH to render the onchange template")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "source"
            (src / "dot_local/user_scripts").mkdir(parents=True)
            src_inst = src / "dot_local/user_scripts/executable_install_gitea_cli.sh"
            src_hook = src / "run_onchange_after_69_gitea_cli.sh.tmpl"
            shutil.copy2(INSTALLER, src_inst)
            shutil.copy2(ONCHANGE, src_hook)

            r1 = subprocess.run(
                [chezmoi, "execute-template", "--source", str(src)],
                input=src_hook.read_text(),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)

            src_inst.write_text(src_inst.read_text() + "\n# bump\n")
            r2 = subprocess.run(
                [chezmoi, "execute-template", "--source", str(src)],
                input=src_hook.read_text(),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertNotEqual(r1.stdout, r2.stdout)

            home = tmp_path / "home"
            stub = home / ".local/user_scripts/install_gitea_cli.sh"
            stub.parent.mkdir(parents=True)
            marker = tmp_path / "ran"
            stub.write_text(f"#!/bin/sh\necho ok > '{marker}'\n")
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

            rendered = tmp_path / "rendered.sh"
            rendered.write_text(r1.stdout)
            res = subprocess.run(["sh", str(rendered)], env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(marker.read_text().strip(), "ok")


if __name__ == "__main__":
    unittest.main()

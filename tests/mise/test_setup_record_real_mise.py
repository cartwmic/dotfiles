"""The real mise starts each task through setup-step.sh: a renamed MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS or MISE_TASK_NAME would silence the record.

A made-up config with small tasks in a throwaway HOME; nothing is downloaded or installed. Run: python3 -m unittest discover -s tests/mise
"""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts/setup-step.sh"
MISE = shutil.which("mise")
CURL = shutil.which("curl")
CONFIG = """[tasks.install-uv]
run = "echo uv ready; true"
[tasks.install-rust]
depends = ["install-uv"]
run = '''
echo "rust: $RUST_SAYS"
exit $RUST_STATUS
'''
[tasks.bootstrap]
depends = ["install-rust"]
run = "echo all done; true"
"""


@unittest.skipUnless(MISE, "mise is required")
class RealMiseTest(unittest.TestCase):
    def bootstrap(self, says, status):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".config/mise").mkdir(parents=True)
            (home / ".config/mise/config.toml").write_text(CONFIG)
            env = {"HOME": tmp, "PATH": os.environ["PATH"], "MISE_OFFLINE": "1", "RUST_SAYS": says, "RUST_STATUS": str(status),
                   "MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS": "sh '%s' --task" % HELPER}
            r = subprocess.run(["sh", str(HELPER), "mise", "run", "bootstrap"], cwd=tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=60)
            lines = (home / ".local/state/mise-bootstrap/steps.jsonl").read_text().splitlines()
            return r, [json.loads(line) for line in lines]

    def test_a_failing_task_leaves_its_name_and_reason(self):
        r, records = self.bootstrap("no network", 7)
        self.assertEqual(r.returncode, 7, r.stderr)
        (failed,) = [s for s in records if s["step"] == "install-rust"]
        self.assertEqual((failed["result"], failed["status"], failed["last_lines"]), ("failed", 7, "rust: no network"))

    def test_a_working_run_leaves_one_line_for_each_task(self):
        r, records = self.bootstrap("ready", 0)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([(s["step"], s["result"]) for s in records], [("install-uv", "ok"), ("install-rust", "ok"), ("bootstrap", "ok")])

    @unittest.skipUnless(CURL, "curl is required")
    def test_real_install_uv_records_failed_download_and_cleans_up_temp_file(self):
        task = tomllib.loads((ROOT / "dot_config/mise/config.toml").read_text())["tasks"]["install-uv"]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            unused_port = sock.getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, tmpdir, clean_bin = root / "home", root / "tmp", root / "bin"
            (home / ".config/mise").mkdir(parents=True)
            tmpdir.mkdir()
            clean_bin.mkdir()
            for tool in ("sh", "mktemp", "mkfifo", "tee", "sleep", "cut", "rm", "curl", "mise", "mkdir", "dirname", "tail", "cat", "date", "sed", "tr", "awk", "grep"):
                found = shutil.which(tool)
                if found:
                    (clean_bin / tool).symlink_to(found)
            (home / ".config/mise/config.toml").write_text("[tasks.install-uv]\nrun = " + json.dumps(task["run"]) + "\n")
            env = {
                "HOME": str(home),
                "TMPDIR": str(tmpdir),
                "PATH": str(clean_bin),
                "MISE_OFFLINE": "1",
                "MISE_SYSTEM_CONFIG_DIR": str(root / "system"),
                "MISE_DATA_DIR": str(root / "mise-data"),
                "MISE_CACHE_DIR": str(root / "mise-cache"),
                "HTTPS_PROXY": f"http://proxyuser:super-secret-token@127.0.0.1:{unused_port}",
                "MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS": "sh '%s' --task" % HELPER,
            }
            r = subprocess.run(
                ["sh", str(HELPER), "mise", "run", "install-uv"],
                cwd=str(home),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
            records = [
                json.loads(line)
                for line in (home / ".local/state/mise-bootstrap/steps.jsonl").read_text().splitlines()
            ]
            (failed,) = [s for s in records if s["step"] == "install-uv"]
            self.assertEqual((failed["result"], failed["status"]), ("failed", 7))
            self.assertNotIn("super-secret-token", failed["last_lines"])
            self.assertTrue(failed["last_lines"].strip(), failed)
            self.assertEqual(list(tmpdir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

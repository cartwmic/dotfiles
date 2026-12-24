"""The real mise starts each task through setup-step.sh: a renamed MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS or MISE_TASK_NAME would silence the record.

A made-up config with small tasks in a throwaway HOME; nothing is downloaded or installed. Run: python3 -m unittest discover -s tests/mise
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parents[2] / "scripts/setup-step.sh"
MISE = shutil.which("mise")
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


if __name__ == "__main__":
    unittest.main()

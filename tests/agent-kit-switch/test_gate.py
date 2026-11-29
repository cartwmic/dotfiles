"""The kit's wrappers, their lib and the settings file are managed on the personal profile only: without them the Rust `lean-change` stays first on PATH on the work Mac and on termux.

The real chezmoi lists what it manages for each profile (`chezmoi managed`: no files written, no network). The gate is the `agent_kit_config.enabled` block of .chezmoiignore.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402

KIT_FILES = {".local/share/agent-kit/bin/workflows", ".local/share/agent-kit/bin/lean-change", ".local/share/agent-kit/libexec/kit.sh", ".config/workflows/workflows.toml"}
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


def managed(profile, extra=""):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "chezmoi.yaml").write_text("data:\n  profile: %s\n%s" % (profile, extra))
        home = root / "home"
        home.mkdir()
        run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                              "managed", "--include=files", "--path-style=relative"], capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=300)
        assert run.returncode == 0, run.stderr
        return set(run.stdout.split())


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class ProfileGate(unittest.TestCase):
    def test_personal_manages_the_four_files(self):
        self.assertEqual(KIT_FILES - managed("personal"), set())

    def test_the_work_profile_manages_none_of_them(self):
        self.assertEqual(KIT_FILES & managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items())), set())

    def test_termux_manages_none_of_them(self):
        self.assertEqual(KIT_FILES & managed("termux"), set())


if __name__ == "__main__":
    unittest.main()

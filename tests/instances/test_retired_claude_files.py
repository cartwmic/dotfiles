"""The settings files of the separate Claude set-ups: an apply deletes them on personal machines and servers, and leaves the work computer's alone.

Real applies of the full source, ignore rules included, into a scratch HOME: `.claude/fleet` is both ignored and listed in .chezmoiremove there, and only a run shows which wins.
The homelab chat's live check and its list of allowed calls are no longer installed on the work computer; the copies it has must stay.
Run: python3 tests/instances/test_retired_claude_files.py
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402
FLEET = ".claude/fleet"
CHAT_FILES = (".local/bin/homelab-chat-live-check", ".local/share/agent-harness/hooks/homelab_chat_allowlist.py", ".claude/fleet/seat-homelab-chat.json")
WORK_FILES = {"mcp.json", "mcp-computer.json", "mcp-homelab-chat.json", "mcp-scout.json", "worker/CLAUDE.md",
              *("seat-%s.json" % seat for seat in ("builder", "computer", "coordinator", "lead", "planner", "reviewer", "scout"))}
THEIRS = "my-own.json"   # a file no apply of ours ever wrote
WORK = {"profile": "axon-work-computer", "workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
        "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class RetiredClaudeFilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"

    def put(self, *names):
        for name in names:
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("old " + name)

    def apply(self, data, os_name, *args):
        config = self.root / "chezmoi.yaml"
        config.write_text(json.dumps({"data": data}))
        env = source_tree.chezmoi_env(self.home)
        env.pop("OP_SERVICE_ACCOUNT_TOKEN", None)
        done = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(config), "--config-format", "yaml",
                               "--destination", str(self.home), "--persistent-state", str(self.root / "state.boltdb"), "--no-tty",
                               "apply", "--force", "--override-data", json.dumps({"chezmoi": {"os": os_name}}), *args],
                              capture_output=True, text=True, env=env, timeout=180)
        self.assertEqual(done.returncode, 0, done.stderr)

    def files(self):
        return {str(path.relative_to(self.home / FLEET)): path.read_bytes() for path in (self.home / FLEET).rglob("*") if path.is_file()}

    def test_a_personal_machine_loses_every_file_we_installed_and_keeps_a_file_of_its_owner(self):
        for os_name, container in (("linux", False), ("linux", True), ("darwin", False)):
            with self.subTest(os=os_name, container=container):
                self.put(*("%s/%s" % (FLEET, name) for name in (*WORK_FILES, "seat-homelab-chat.json", "judge.json", THEIRS)))
                self.apply({"profile": "personal", "container": {"enabled": container}}, os_name, "--include=remove")
                self.assertEqual(self.files(), {THEIRS: ("old %s/%s" % (FLEET, THEIRS)).encode()})

    def test_the_work_computer_keeps_its_files_and_its_copies_of_the_homelab_chats(self):
        for os_name in ("darwin", "linux"):
            with self.subTest(os=os_name):
                (self.home / ".claude").mkdir(parents=True)
                self.apply(WORK, os_name, "--exclude=scripts,externals", str(self.home / FLEET))
                before = self.files()
                self.assertEqual(set(before), WORK_FILES)
                self.put(*CHAT_FILES)
                self.apply(WORK, os_name, "--include=remove")
                self.apply(WORK, os_name, "--exclude=scripts,externals", str(self.home / FLEET), *(str((self.home / name).parent) for name in CHAT_FILES))
                expected = dict(before)
                expected["seat-homelab-chat.json"] = b"old .claude/fleet/seat-homelab-chat.json"
                self.assertEqual(self.files(), expected)
                for name in CHAT_FILES:
                    self.assertEqual((self.home / name).read_text(), "old " + name)
                shutil.rmtree(self.home)


if __name__ == "__main__":
    unittest.main()

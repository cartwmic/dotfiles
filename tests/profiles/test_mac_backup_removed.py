"""The old second copy of the NAS backup is gone from this repository; the real copy is installed from homelab.

Proves both approved examples:
1. After the change, a chezmoi apply on a home with installed backup files and systemd user timers leaves
   every one of them untouched.
2. Setting macBackup.enabled=true in local chezmoi data deploys nothing and manages nothing for mac-backup.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from work_data import data_for  # noqa: E402


REMOVED_PATHS = (
    "dot_local/share/mac-backup",
    "dot_config/systemd/user/mac-backup.service",
    "dot_config/systemd/user/mac-backup.timer",
    "dot_config/systemd/user/mac-backup-restore-check.service",
    "dot_config/systemd/user/mac-backup-restore-check.timer",
    "run_onchange_after_95_mac_backup_systemd.sh.tmpl",
    ".chezmoitemplates/mac_backup_config",
    "docs/mac-backup.md",
    "docs/mac-backup",
    "tests/mac-backup",
)

LIVE_FILES = (
    ".local/share/mac-backup/mac_backup.py",
    ".local/share/mac-backup/rustic.toml",
    ".local/share/mac-backup/ssh_config",
    ".local/share/mac-backup/op-sa.sh",
    ".local/share/mac-backup/run-step",
    ".local/share/mac-backup/sample-select.sh",
    ".local/share/mac-backup/sqlite-backup.py",
    ".config/systemd/user/mac-backup.service",
    ".config/systemd/user/mac-backup.timer",
    ".config/systemd/user/mac-backup-restore-check.service",
    ".config/systemd/user/mac-backup-restore-check.timer",
)


def run_chezmoi(tmp, home, data, *args):
    config = Path(tmp) / "chezmoi.yaml"
    config.write_text(json.dumps({"data": data}) + "\n", encoding="utf-8")
    return subprocess.run(
        [
            "chezmoi",
            "--source", str(source_tree.source()),
            "--config", str(config),
            "--config-format", "yaml",
            "--destination", str(home),
            "--persistent-state", str(Path(tmp) / "state.boltdb"),
            "--no-tty",
            "--force",
            *args,
        ],
        capture_output=True,
        text=True,
        env=source_tree.chezmoi_env(home),
        timeout=180,
    )


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is required")
class MacBackupRemovedTest(unittest.TestCase):
    def test_old_copy_sources_tests_units_and_docs_are_gone(self):
        for rel in REMOVED_PATHS:
            self.assertFalse((REPO / rel).exists(), f"old mac-backup copy still exists: {rel}")
        remove_text = (REPO / ".chezmoiremove").read_text(encoding="utf-8")
        self.assertNotIn("mac-backup", remove_text, ".chezmoiremove must not delete the homelab-installed backup")

    def test_next_apply_leaves_installed_backup_files_and_timers_untouched(self):
        """Example 1: this computer's next update runs, and the backup's timers and files are the same as before."""
        with tempfile.TemporaryDirectory(prefix="mac-backup-apply-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            sentinels = {}
            for rel in LIVE_FILES:
                p = home / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                content = f"# homelab-owned sentinel for {rel}\n"
                p.write_text(content, encoding="utf-8")
                sentinels[rel] = content

            data = {"profile": "personal", **data_for("personal")}
            managed = run_chezmoi(tmp, home, data, "managed", "--path-style", "relative")
            self.assertEqual(managed.returncode, 0, managed.stderr)
            managed_hits = [line for line in managed.stdout.splitlines() if "mac-backup" in line or "mac_backup" in line]
            self.assertEqual(managed_hits, [], f"dotfiles still manages mac-backup paths: {managed_hits}")

            applied = run_chezmoi(tmp, home, data, "apply", "--include=files,dirs,symlinks,remove")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            for rel, expected in sentinels.items():
                p = home / rel
                self.assertTrue(p.is_file(), f"chezmoi apply removed homelab-owned file: {rel}")
                self.assertEqual(p.read_text(encoding="utf-8"), expected, f"chezmoi apply modified homelab-owned file: {rel}")

    def test_enabling_mac_backup_in_chezmoi_data_deploys_nothing(self):
        """Example 2: nobody can switch on the old copy by mistake via macBackup.enabled=true."""
        with tempfile.TemporaryDirectory(prefix="mac-backup-optin-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            data = {
                "profile": "personal",
                **data_for("personal"),
                "macBackup": {
                    "enabled": True,
                    "nasHost": "nas.example.test",
                    "nasUser": "backup",
                    "opItem": "op://vault/item",
                    "ntfyUrl": "https://ntfy.example.test/backup",
                    "nasRoot": "/backup/host",
                },
            }
            managed = run_chezmoi(tmp, home, data, "managed", "--path-style", "relative")
            self.assertEqual(managed.returncode, 0, managed.stderr)
            managed_hits = [line for line in managed.stdout.splitlines() if "mac-backup" in line or "mac_backup" in line]
            self.assertEqual(managed_hits, [], f"macBackup.enabled=true still manages paths: {managed_hits}")

            applied = run_chezmoi(tmp, home, data, "apply", "--include=files,dirs,symlinks,remove")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            for rel in LIVE_FILES:
                self.assertFalse((home / rel).exists(), f"macBackup.enabled=true created {rel}")


if __name__ == "__main__":
    unittest.main()

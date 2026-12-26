"""Unit tests for the omarchy-crash-watch notification grouping and replacement shim."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SHIM = REPO / "dot_local/share/omarchy-crash-watch-shim/executable_omarchy-notification-send"

FAKE_NOTIFY = """#!/bin/sh
line=""
for a in "$@"; do line="${line:+$line }[$a]"; done
echo "$line" >> "$FAKE_CALLS"
if [ -n "${FAKE_FAIL:-}" ]; then
  exit 1
fi
count=0
if [ -f "$FAKE_SEQ" ]; then
  count=$(cat "$FAKE_SEQ")
fi
count=$((count + 1))
echo "$count" > "$FAKE_SEQ"
printf '%s\\n' "$((100 + count))"
"""


class CrashWatchShimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cw-shim-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        self.fake = self.tmp / "fake-notify"
        self.fake.write_text(FAKE_NOTIFY)
        self.fake.chmod(0o755)
        self.calls_file = self.tmp / "calls"
        self.seq_file = self.tmp / "seq"
        self.id_dir = self.tmp / "ids"

    def run_shim(self, *args, **extra):
        env = dict(
            os.environ,
            OMARCHY_REAL_NOTIFY=str(self.fake),
            OMARCHY_CRASH_ID_DIR=str(self.id_dir),
            FAKE_CALLS=str(self.calls_file),
            FAKE_SEQ=str(self.seq_file),
        )
        env.update(extra)
        return subprocess.run(["/bin/sh", str(SHIM), *args], env=env, capture_output=True, text=True, timeout=15)

    def calls(self):
        return self.calls_file.read_text().splitlines() if self.calls_file.exists() else []

    def test_first_crash_groups_under_omarchy_crash_and_repeat_replaces_in_place(self):
        r1 = self.run_shim("--urgency", "critical", "Process crashed: gnome-keyring-daemon", "Diagnose",
                           "--exec", "omarchy-agent-crash", "101", "gnome-keyring-daemon", "/usr/bin/gnome-keyring-daemon", "SIGABRT")
        self.assertEqual((r1.returncode, r1.stdout, r1.stderr), (0, "", ""))

        r2 = self.run_shim("--urgency", "critical", "Process crashed: gnome-keyring-daemon", "Diagnose",
                           "--exec", "omarchy-agent-crash", "202", "gnome-keyring-daemon", "/usr/bin/gnome-keyring-daemon", "SIGABRT")
        self.assertEqual((r2.returncode, r2.stdout, r2.stderr), (0, "", ""))

        lines = self.calls()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("[-p] [--app-name] [omarchy-crash] [--urgency] [critical]"), lines[0])
        self.assertNotIn("[-r]", lines[0])
        self.assertTrue(lines[1].startswith("[-p] [--app-name] [omarchy-crash] [-r] [101] [--urgency] [critical]"), lines[1])

    def test_different_programs_keep_separate_replace_ids_in_same_group(self):
        self.assertEqual(self.run_shim("Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "1", "zsh", "/usr/bin/zsh", "SIGSEGV").returncode, 0)
        self.assertEqual(self.run_shim("Process crashed: beepertexts", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "2", "beepertexts", "/opt/beeper", "SIGTRAP").returncode, 0)
        self.assertEqual(self.run_shim("Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "3", "zsh", "/usr/bin/zsh", "SIGSEGV").returncode, 0)
        lines = self.calls()
        self.assertNotIn("[-r]", lines[0])
        self.assertNotIn("[-r]", lines[1])
        self.assertIn("[-r] [101]", lines[2])
        for line in lines:
            self.assertIn("[--app-name] [omarchy-crash]", line)

    def test_non_crash_notification_passes_through_unchanged(self):
        r = self.run_shim("--urgency", "low", "Hello", "World")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), ["[--urgency] [low] [Hello] [World]"])

    def test_failed_send_keeps_previous_id_intact(self):
        self.assertEqual(self.run_shim("Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "1", "zsh", "/usr/bin/zsh", "SIGSEGV").returncode, 0)
        r_fail = self.run_shim("Process crashed: zsh", "Diagnose",
                               "--exec", "omarchy-agent-crash", "2", "zsh", "/usr/bin/zsh", "SIGSEGV",
                               FAKE_FAIL="1")
        self.assertNotEqual(r_fail.returncode, 0)
        self.assertEqual((self.id_dir / "zsh").read_text().strip(), "101")

    def test_dot_and_slash_program_names_stay_inside_state_dir(self):
        r = self.run_shim("Process crashed: ../evil", "Diagnose",
                          "--exec", "omarchy-agent-crash", "9", "../evil", "-", "SIGSEGV")
        self.assertEqual(r.returncode, 0, r.stderr)
        files = [p.name for p in self.id_dir.iterdir()]
        self.assertEqual(len(files), 1)
        self.assertFalse(files[0].startswith("."))
        self.assertNotIn("/", files[0])


if __name__ == "__main__":
    unittest.main()

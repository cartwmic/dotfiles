"""Tests for omarchy-crash-watch grouping/replacement shim, drop-in, and one-time pile cleanup script."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SHIM = REPO / "dot_local/share/omarchy-crash-watch-shim/executable_omarchy-notification-send"
DROPIN = REPO / "dot_config/systemd/user/omarchy-crash-watch.service.d/group-and-replace.conf"
RELOAD_TMPL = REPO / "run_onchange_after_93_omarchy_crash_watch_linux.sh.tmpl"
CHEZMOI = shutil.which("chezmoi")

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
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = self.tmp / "fake-notify"
        self.fake.write_text(FAKE_NOTIFY)
        self.fake.chmod(0o755)
        self.fake_dismiss = self.tmp / "fake-dismiss"
        self.dismiss_file = self.tmp / "dismisses"
        self.fake_dismiss.write_text(f'#!/bin/sh\necho "$*" >> "{self.dismiss_file}"\nexit 0\n')
        self.fake_dismiss.chmod(0o755)
        self.calls_file = self.tmp / "calls"
        self.seq_file = self.tmp / "seq"
        self.id_dir = self.tmp / "ids"
        self.log_file = self.tmp / "shim.log"

    def run_shim(self, *args, **extra):
        env = dict(
            os.environ,
            OMARCHY_REAL_NOTIFY=str(self.fake),
            OMARCHY_DISMISS_BIN=str(self.fake_dismiss),
            OMARCHY_CRASH_ID_DIR=str(self.id_dir),
            OMARCHY_CRASH_LOG=str(self.log_file),
            OMARCHY_NOTIFY_OWNER=":1.20",
            OMARCHY_NOTIFY_DND="off",
            FAKE_CALLS=str(self.calls_file),
            FAKE_SEQ=str(self.seq_file),
        )
        env.update(extra)
        return subprocess.run(["/bin/sh", str(SHIM), *args], env=env, capture_output=True, text=True, timeout=15)

    def calls(self):
        return self.calls_file.read_text().splitlines() if self.calls_file.exists() else []

    def dismisses(self):
        return self.dismiss_file.read_text().splitlines() if self.dismiss_file.exists() else []

    def test_first_crash_groups_under_omarchy_crash_preserves_click_exec_and_replaces_in_place(self):
        r1 = self.run_shim("--urgency", "critical", "Process crashed: gnome-keyring-daemon", "Diagnose",
                           "--exec", "omarchy-agent-crash", "101", "gnome-keyring-daemon", "/usr/bin/gnome-keyring-daemon", "SIGABRT")
        self.assertEqual((r1.returncode, r1.stdout, r1.stderr), (0, "", ""))

        r2 = self.run_shim("--urgency", "critical", "Process crashed: gnome-keyring-daemon", "Diagnose",
                           "--exec", "omarchy-agent-crash", "202", "gnome-keyring-daemon", "/usr/bin/gnome-keyring-daemon", "SIGABRT")
        self.assertEqual((r2.returncode, r2.stdout, r2.stderr), (0, "", ""))

        lines = self.calls()
        self.assertEqual(lines, [
            "[-p] [--app-name] [omarchy-crash] [--urgency] [critical] [Process crashed: gnome-keyring-daemon] [Diagnose] [--exec] [omarchy-agent-crash] [101] [gnome-keyring-daemon] [/usr/bin/gnome-keyring-daemon] [SIGABRT]",
            "[-p] [--app-name] [omarchy-crash] [-r] [101] [--urgency] [critical] [Process crashed: gnome-keyring-daemon] [Diagnose] [--exec] [omarchy-agent-crash] [202] [gnome-keyring-daemon] [/usr/bin/gnome-keyring-daemon] [SIGABRT]",
        ])
        log = self.log_file.read_text()
        self.assertIn("program=gnome-keyring-daemon app=omarchy-crash owner=_1.20 replaced=none new_id=101 rc=0", log)
        self.assertIn("program=gnome-keyring-daemon app=omarchy-crash owner=_1.20 replaced=101 new_id=102 rc=0", log)

    def test_do_not_disturb_round_trip_forgets_old_mode_id_and_dismisses_old_card(self):
        # DND off -> card 101; DND on -> dismisses card 101, sends omarchy-action 102;
        # DND off again -> must forget 101, dismiss card 102, and send a fresh omarchy-crash 103 without -r 101.
        self.assertEqual(self.run_shim("--urgency", "critical", "Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "10", "zsh", "/usr/bin/zsh", "SIGSEGV",
                                       OMARCHY_NOTIFY_DND="off").returncode, 0)
        self.dismiss_file.unlink(missing_ok=True)
        self.assertEqual(self.run_shim("--urgency", "critical", "Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "11", "zsh", "/usr/bin/zsh", "SIGSEGV",
                                       OMARCHY_NOTIFY_DND="on").returncode, 0)
        self.assertEqual(self.dismisses(), ["Process crashed: zsh"])
        self.dismiss_file.unlink(missing_ok=True)
        self.assertEqual(self.run_shim("--urgency", "critical", "Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "12", "zsh", "/usr/bin/zsh", "SIGSEGV",
                                       OMARCHY_NOTIFY_DND="off").returncode, 0)
        self.assertEqual(self.dismisses(), ["Process crashed: zsh"],
                         "returning from DND must dismiss the DND card instead of reusing the obsolete pre-DND id")
        lines = self.calls()
        self.assertIn("[--app-name] [omarchy-crash]", lines[0])
        self.assertNotIn("[-r]", lines[0])
        self.assertIn("[--app-name] [omarchy-action]", lines[1])
        self.assertNotIn("[-r]", lines[1])
        self.assertIn("[--app-name] [omarchy-crash]", lines[2])
        self.assertNotIn("[-r]", lines[2])
        self.assertEqual((self.id_dir / "_1.20" / "zsh").read_text().strip(), "omarchy-crash 103")

    def test_shell_restart_new_dbus_owner_dismisses_old_card_and_never_reuses_stale_replace_id(self):
        self.assertEqual(self.run_shim("Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "1", "zsh", "/usr/bin/zsh", "SIGSEGV",
                                       OMARCHY_NOTIFY_OWNER=":1.20").returncode, 0)
        self.dismiss_file.unlink(missing_ok=True)
        self.assertEqual(self.run_shim("Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "2", "zsh", "/usr/bin/zsh", "SIGSEGV",
                                       OMARCHY_NOTIFY_OWNER=":1.85").returncode, 0)
        lines = self.calls()
        self.assertNotIn("[-r]", lines[0])
        self.assertNotIn("[-r]", lines[1], "new notification server owner must not receive stale -r id")
        self.assertEqual(self.dismisses(), ["Process crashed: zsh"],
                         "must dismiss restored/previous card for that program before sending a fresh card")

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

    def test_failed_send_keeps_previous_id_intact_and_logs_failure(self):
        self.assertEqual(self.run_shim("Process crashed: zsh", "Diagnose",
                                       "--exec", "omarchy-agent-crash", "1", "zsh", "/usr/bin/zsh", "SIGSEGV").returncode, 0)
        r_fail = self.run_shim("Process crashed: zsh", "Diagnose",
                               "--exec", "omarchy-agent-crash", "2", "zsh", "/usr/bin/zsh", "SIGSEGV",
                               FAKE_FAIL="1")
        self.assertNotEqual(r_fail.returncode, 0)
        self.assertEqual((self.id_dir / "_1.20" / "zsh").read_text().strip(), "omarchy-crash 101")
        self.assertIn("program=zsh app=omarchy-crash owner=_1.20 replaced=101 new_id=fail rc=1", self.log_file.read_text())

    def test_dot_and_slash_program_names_stay_inside_state_dir(self):
        r = self.run_shim("Process crashed: ../evil", "Diagnose",
                          "--exec", "omarchy-agent-crash", "9", "../evil", "-", "SIGSEGV")
        self.assertEqual(r.returncode, 0, r.stderr)
        ns = self.id_dir / "_1.20"
        files = [p.name for p in ns.iterdir()]
        self.assertEqual(len(files), 1)
        self.assertFalse(files[0].startswith("."))
        self.assertNotIn("/", files[0])

    def test_dropin_puts_shim_first_on_path(self):
        text = DROPIN.read_text()
        self.assertIn("[Service]", text)
        self.assertIn('Environment="PATH=%h/.local/share/omarchy-crash-watch-shim:/usr/local/bin:/usr/bin:/bin"', text)

    @unittest.skipUnless(CHEZMOI, "needs chezmoi")
    def test_reload_script_dismisses_old_pile_only_once(self):
        cfg = self.tmp / "c.yaml"
        cfg.write_text("{}\n")
        payload = {"profile": "personal", "chezmoi": {"os": "linux", "homeDir": str(self.tmp), "sourceDir": str(REPO)}}
        rendered = subprocess.run(
            [CHEZMOI, "--source", str(REPO), "--config", str(cfg), "execute-template", "--override-data", json.dumps(payload)],
            input=RELOAD_TMPL.read_text(),
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout
        bin_dir = self.tmp / "fake-bin"
        bin_dir.mkdir()
        sc_log = self.tmp / "sc.log"
        dismiss_log = self.tmp / "dismiss.log"
        sc = bin_dir / "systemctl"
        sc.write_text(f'#!/bin/sh\necho "$*" >> "{sc_log}"\nexit 0\n')
        sc.chmod(0o755)
        dm = bin_dir / "omarchy-notification-dismiss"
        dm.write_text(f'#!/bin/sh\necho "$*" >> "{dismiss_log}"\nexit 0\n')
        dm.chmod(0o755)
        sh_bin = bin_dir / "omarchy-shell"
        ping_flag = self.tmp / "ping-ok"
        sh_bin.write_text(f'#!/bin/sh\n[ -f "{ping_flag}" ] && exit 0 || exit 1\n')
        sh_bin.chmod(0o755)
        env = {"HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state"), "PATH": f"{bin_dir}:/usr/bin:/bin"}

        # If omarchy-shell cannot be reached (e.g. headless SSH), do not write the stamp.
        r0 = subprocess.run(["/bin/sh", "-c", rendered], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertFalse((self.tmp / "state/omarchy/crash-watch-pile-cleared").exists())
        self.assertFalse(dismiss_log.exists())

        ping_flag.write_text("1\n")
        r1 = subprocess.run(["/bin/sh", "-c", rendered], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(dismiss_log.read_text().splitlines(), ["Process crashed:"])
        self.assertTrue((self.tmp / "state/omarchy/crash-watch-pile-cleared").exists())
        self.assertIn("dismiss-pile-once ok", (self.tmp / "state/omarchy/crash-watch-shim.log").read_text())

        # Second run (e.g. a later shim update) restarts the watcher without clearing fresh crash cards.
        r2 = subprocess.run(["/bin/sh", "-c", rendered], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(dismiss_log.read_text().splitlines(), ["Process crashed:"])


if __name__ == "__main__":
    unittest.main()

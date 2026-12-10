"""run_once_after_78_retire_agent_chrome.sh against a scratch HOME, a fake uname (Linux) and a fake systemctl, so it runs the same on Linux and
macOS CI. The fake systemctl keeps a state folder: `active`, `enabled` and `loadstate` files. Like real systemd, `disable` fails when the unit
file is already gone, and `stop` works without it. The agent Chrome profile is checked before and after: it must never change."""
import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from test_render import ROOT

SCRIPT = ROOT / "run_once_after_78_retire_agent_chrome.sh"
UNIT = "agent-chrome.service"

FAKE_SYSTEMCTL = textwrap.dedent('''\
    #!/bin/sh
    # Fake systemctl --user: state in $FAKE_SYSTEMD, calls logged to $FAKE_SYSTEMD/calls.
    st="$FAKE_SYSTEMD"
    echo "$*" >> "$st/calls"
    [ "$1" = --user ] || exit 2
    cmd="$2"
    unit_file="$HOME/.config/systemd/user/agent-chrome.service"
    case "$cmd" in
      show-environment) [ "${FAKE_NO_MANAGER:-0}" = 1 ] && exit 1; exit 0 ;;
      stop)
        [ "${FAKE_STOP_FAILS:-0}" = 1 ] || rm -f "$st/active"
        exit 0 ;;
      disable)
        if [ ! -e "$unit_file" ]; then echo "Unit file does not exist." >&2; exit 1; fi
        rm -f "$st/enabled"; exit 0 ;;
      is-active) [ -e "$st/active" ] ;;
      is-enabled) [ -e "$st/enabled" ] ;;
      show)
        if [ -e "$st/loadstate" ]; then cat "$st/loadstate"; else echo not-found; fi
        exit 0 ;;
      daemon-reload) [ "${FAKE_RELOAD_FAILS:-0}" = 1 ] && exit 1; exit 0 ;;
      *) exit 0 ;;
    esac
''')
FAKE_UNAME = "#!/bin/sh\necho Linux\n"


class RetireAgentChromeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.systemd = self.tmp / "systemd"
        self.bin = self.tmp / "bin"
        for d in (self.home, self.systemd, self.bin):
            d.mkdir(parents=True)
        (self.home / ".config/systemd/user").mkdir(parents=True)
        self.profile = self.home / ".local/share/agent-chrome-profile/Default"
        self.profile.mkdir(parents=True)
        (self.profile / "Cookies").write_bytes(b"cookie-bytes")
        (self.profile / "Login Data").write_bytes(b"login-bytes")
        for name, body in (("systemctl", FAKE_SYSTEMCTL), ("uname", FAKE_UNAME)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def unit(self, state=None):
        (self.home / ".config/systemd/user" / UNIT).write_text("[Unit]\n")
        for name in (state or ()):
            (self.systemd / name).write_text("loaded\n" if name == "loadstate" else "")

    def run_script(self, **env):
        scratch = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home / ".local/state"),
                       PATH=f"{self.bin}:/usr/bin:/bin", FAKE_SYSTEMD=str(self.systemd), **env)
        result = subprocess.run(["sh", str(SCRIPT)], env=scratch, capture_output=True, text=True, timeout=60)
        return result

    def calls(self):
        log = self.systemd / "calls"
        return log.read_text().splitlines() if log.exists() else []

    def records(self):
        log = self.home / ".local/state/agent-harness/retire-agent-chrome.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def profile_bytes(self):
        return sorted((str(p.relative_to(self.profile)), p.read_bytes()) for p in self.profile.rglob("*") if p.is_file())

    def assert_record(self, outcome, error_has=None):
        records = self.records()
        self.assertEqual(len(records), 1, records)
        rec = records[-1]
        self.assertEqual(rec["event"], "retire-agent-chrome")
        self.assertEqual(rec["outcome"], outcome)
        self.assertEqual(rec["script"], "run_once_after_78_retire_agent_chrome.sh")
        self.assertIsInstance(rec["duration_ms"], int)
        self.assertTrue(rec["ts"].endswith("Z"))
        if error_has:
            self.assertIn(error_has, rec["error"])
        else:
            self.assertEqual(rec["error"], "")

    def test_active_enabled_unit_is_stopped_disabled_removed_and_the_profile_kept(self):
        self.unit(["active", "enabled", "loadstate"])
        before = self.profile_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn("--user stop agent-chrome.service", calls)
        self.assertIn("--user disable agent-chrome.service", calls)
        self.assertIn("--user daemon-reload", calls)
        self.assertLess(calls.index("--user stop agent-chrome.service"), calls.index("--user disable agent-chrome.service"))
        self.assertFalse((self.home / ".config/systemd/user" / UNIT).exists())
        self.assert_record("retired")
        self.assertEqual(self.profile_bytes(), before)

    def test_unit_file_already_removed_while_still_active_is_stopped_by_the_standalone_stop(self):
        self.unit()
        (self.home / ".config/systemd/user" / UNIT).unlink()
        (self.systemd / "active").write_text("")
        (self.systemd / "loadstate").write_text("loaded\n")
        before = self.profile_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.systemd / "active").exists())
        self.assertIn("--user daemon-reload", self.calls())
        self.assert_record("retired")
        self.assertEqual(self.profile_bytes(), before)

    def test_host_with_stale_loaded_record_and_no_unit_file_is_retired(self):
        (self.systemd / "loadstate").write_text("loaded\n")
        before = self.profile_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--user daemon-reload", self.calls())
        self.assert_record("retired")
        self.assertEqual(self.profile_bytes(), before)

    def test_clean_machine_does_nothing_and_says_noop(self):
        before = self.profile_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse([c for c in calls if " stop " in f" {c} " or " disable " in f" {c} " or "daemon-reload" in c], calls)
        self.assert_record("noop")
        self.assertEqual(self.profile_bytes(), before)

    def test_a_unit_that_refuses_to_stop_fails_closed_and_the_next_apply_retries(self):
        self.unit(["active", "enabled", "loadstate"])
        before = self.profile_bytes()
        result = self.run_script(FAKE_STOP_FAILS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("still active", result.stdout + result.stderr)
        self.assertTrue((self.home / ".config/systemd/user" / UNIT).exists())
        self.assert_record("error", error_has="still active")
        self.assertEqual(self.profile_bytes(), before)

    def test_a_failed_daemon_reload_is_an_error_and_keeps_the_profile(self):
        self.unit(["loadstate"])
        before = self.profile_bytes()
        result = self.run_script(FAKE_RELOAD_FAILS="1")
        self.assertEqual(result.returncode, 1)
        self.assert_record("error", error_has="daemon-reload failed")
        self.assertEqual(self.profile_bytes(), before)

    def test_no_systemd_user_manager_removes_a_stray_unit_file_only(self):
        self.unit()
        before = self.profile_bytes()
        result = self.run_script(FAKE_NO_MANAGER="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / ".config/systemd/user" / UNIT).exists())
        self.assert_record("retired-no-systemd")
        self.assertEqual(self.profile_bytes(), before)

    def test_no_command_in_the_script_touches_the_profile_folder(self):
        for line in SCRIPT.read_text().splitlines():
            if line.lstrip().startswith("#") or "agent-chrome-profile" not in line:
                continue
            for verb in ("rm ", "mv ", "cp ", "find ", "chmod ", "tar ", "rsync ", "truncate "):
                self.assertNotIn(verb, line, line)


if __name__ == "__main__":
    unittest.main()

"""run_onchange_after_96_chromium_browse_policy_linux.sh.tmpl, rendered by chezmoi and run against a scratch root (CHROMIUM_POLICY_ROOT), a scratch
HOME, a fake uname (Linux), a stub id (uid 1000, so the sudo -n path runs even as root) and a stub sudo that logs its calls and runs the command
as is. A failing sudo stub stands in for a machine with no passwordless sudo."""
import json
import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from test_render import ROOT, chezmoi

TEMPLATE = ROOT / "run_onchange_after_96_chromium_browse_policy_linux.sh.tmpl"
POLICY = ROOT / "dot_local/share/chromium-policies/browse-extension.json"
EXTENSION_ID = "mfnicocicmmlkpjnaffgihfjhdgjkdjg"

STUB_UNAME = "#!/bin/sh\necho Linux\n"
STUB_ID = textwrap.dedent('''\
    #!/bin/sh
    if [ "$1" = -u ]; then echo 1000; else exec /usr/bin/id "$@"; fi
''')
STUB_SUDO = textwrap.dedent('''\
    #!/bin/sh
    echo "$*" >> "$FAKE_SUDO_LOG"
    [ "${FAKE_SUDO_FAILS:-0}" = 1 ] && { echo "sudo: a password is required" >&2; exit 1; }
    [ "$1" = -n ] && shift
    exec "$@"
''')


class ChromiumPolicyInstallerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script_text = chezmoi("personal", "execute-template", stdin=TEMPLATE.read_text())

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.root = self.tmp / "root"
        self.bin = self.tmp / "bin"
        self.log = self.tmp / "sudo.log"
        for d in (self.home, self.root, self.bin):
            d.mkdir(parents=True)
        (self.home / ".local/share/chromium-policies").mkdir(parents=True)
        (self.home / ".local/share/chromium-policies/browse-extension.json").write_bytes(POLICY.read_bytes())
        self.script = self.tmp / "install.sh"
        self.script.write_text(self.script_text)
        for name, body in (("uname", STUB_UNAME), ("id", STUB_ID), ("sudo", STUB_SUDO)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    @property
    def dest(self):
        return self.root / "etc/chromium/policies/managed/browse-extension.json"

    def run_script(self, **env):
        scratch = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home / ".local/state"),
                       CHROMIUM_POLICY_ROOT=str(self.root), PATH=f"{self.bin}:/usr/bin:/bin", FAKE_SUDO_LOG=str(self.log), **env)
        return subprocess.run(["sh", str(self.script)], env=scratch, capture_output=True, text=True, timeout=60)

    def sudo_calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def records(self):
        path = self.home / ".local/state/agent-harness/chromium-browse-policy.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_record(self, outcome, error_has=None):
        rec = self.records()[-1]
        self.assertEqual(rec["event"], "chromium-browse-policy")
        self.assertEqual(rec["outcome"], outcome)
        self.assertEqual(rec["script"], "run_onchange_after_96_chromium_browse_policy_linux.sh")
        self.assertIsInstance(rec["duration_ms"], int)
        if error_has:
            self.assertIn(error_has, rec["error"])
        else:
            self.assertEqual(rec["error"], "")

    def test_first_run_installs_the_repo_bytes_at_mode_0644_through_sudo(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.dest.read_bytes(), POLICY.read_bytes())
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o644)
        self.assertTrue(any(c.startswith("-n install") for c in self.sudo_calls()), self.sudo_calls())
        self.assert_record("installed")

    def test_second_run_is_idempotent_and_runs_no_sudo(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.log.unlink()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sudo_calls(), [])
        self.assert_record("unchanged")

    def test_a_0600_copy_is_repaired_to_0644(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.dest.chmod(0o600)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o644)
        self.assert_record("installed")

    def test_a_changed_repo_file_is_copied_again(self):
        self.assertEqual(self.run_script().returncode, 0)
        changed = json.loads(POLICY.read_text())
        changed["ExtensionInstallForcelist"].append("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa;https://example.invalid/update.xml")
        (self.home / ".local/share/chromium-policies/browse-extension.json").write_text(json.dumps(changed, indent=2) + "\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.dest.read_text()), changed)
        self.assert_record("installed")

    def test_no_passwordless_sudo_stops_with_the_manual_command_and_logs_the_error(self):
        result = self.run_script(FAKE_SUDO_FAILS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("sudo -n", result.stdout + result.stderr)
        self.assertIn("sudo install -m 644", result.stdout + result.stderr)
        self.assertFalse(self.dest.exists())
        self.assert_record("error", error_has="passwordless sudo")

    def test_a_missing_source_file_is_an_error_and_logs_it(self):
        (self.home / ".local/share/chromium-policies/browse-extension.json").unlink()
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assert_record("error", error_has="is missing")

    def test_the_repo_policy_is_valid_json_and_force_installs_the_browse_extension(self):
        policy = json.loads(POLICY.read_text())
        self.assertEqual(list(policy), ["ExtensionInstallForcelist"])
        self.assertEqual(len(policy["ExtensionInstallForcelist"]), 1)
        self.assertTrue(policy["ExtensionInstallForcelist"][0].startswith(EXTENSION_ID + ";"))

    def test_the_header_says_why_the_work_mac_is_left_out(self):
        self.assertIn("Work Mac is left out", self.script_text)


if __name__ == "__main__":
    unittest.main()

"""browser-1password and the script that runs it, against a scratch root (BROWSER_1PASSWORD_ROOT) and HOME, with a stub id (uid 1000, so sudo -n runs
even as root) and a stub sudo that logs its calls. Whether Chromium really installs and removes the extension is not tested here: it needs the web store."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_chromium_policy import STUB_ID, STUB_SUDO, STUB_UNAME
from test_render import LINUX, ROOT, chezmoi

COMMAND = ROOT / "dot_local/bin/executable_browser-1password"
REFUSE = ROOT / "dot_local/bin/executable_agent-refuse"
SOURCE = ROOT / "dot_local/share/chromium-policies/1password-extension.json"
SCRIPT = ROOT / "run_onchange_after_96_chromium_1password_linux.sh.tmpl"


@unittest.skipUnless(LINUX, "browser-1password is only on omarchy, a Linux computer")
class Browser1Password(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home, self.root, stubs, self.sudo_log = self.tmp / "home", self.tmp / "root", self.tmp / "bin", self.tmp / "sudo.log"
        for folder in (self.home / ".local/share/chromium-policies", self.home / ".local/bin", self.root, stubs):
            folder.mkdir(parents=True)
        (self.home / ".local/share/chromium-policies/1password-extension.json").write_bytes(SOURCE.read_bytes())
        self.command = self.home / ".local/bin/browser-1password"
        for source, installed in ((COMMAND, self.command), (REFUSE, self.command.with_name("agent-refuse"))):
            installed.write_bytes(source.read_bytes())
            installed.chmod(0o755)
        for name, body in (("uname", STUB_UNAME), ("id", STUB_ID), ("sudo", STUB_SUDO)):
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % stubs, "BROWSER_1PASSWORD_ROOT": str(self.root), "FAKE_SUDO_LOG": str(self.sudo_log)}
        self.policy = self.root / "etc/chromium/policies/managed/1password-extension.json"
        self.allowed = self.root / "etc/1password/custom_allowed_browsers"

    def run_it(self, *args, code=0, **env):
        done = subprocess.run([str(self.command), *args], env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def records(self):
        return [json.loads(line) for line in (self.home / ".local/state/agent-harness/browser-1password.jsonl").read_text().splitlines()]

    def outcomes(self):
        return [record["outcome"] for record in self.records()]

    def test_on_puts_both_files_in_place_and_a_second_run_changes_nothing(self):
        self.assertIn("off (", self.run_it("status", code=1))
        self.run_it("on")
        self.assertEqual(self.policy.read_bytes(), SOURCE.read_bytes())
        self.assertEqual(self.allowed.read_text(), "chromium\n")
        self.assertEqual([oct(path.stat().st_mode & 0o777) for path in (self.policy, self.allowed)], ["0o644", "0o644"])
        self.assertIn("set up (", self.run_it("status"))
        self.sudo_log.unlink()
        self.run_it("on")
        self.assertFalse(self.sudo_log.exists())
        self.assertEqual(self.outcomes(), ["on", "unchanged"])

    def test_off_takes_both_out_and_an_apply_leaves_it_out_until_on(self):
        self.run_it("on")
        self.run_it("off")
        self.assertFalse(self.policy.exists() or self.allowed.exists())
        self.assertIn("off: nothing to change", self.run_it("apply"))
        self.assertFalse(self.policy.exists() or self.allowed.exists())
        self.run_it("on")
        self.run_it("apply")
        self.assertTrue(self.policy.exists() and self.allowed.exists())

    def test_other_allowed_browsers_stay(self):
        self.allowed.parent.mkdir(parents=True)
        self.allowed.write_text("librewolf")   # no newline at the end
        self.run_it("on")
        self.assertEqual(self.allowed.read_text(), "librewolf\nchromium\n")
        self.run_it("off")
        self.assertEqual(self.allowed.read_text(), "librewolf\n")

    def test_without_sudo_it_fails_and_says_why(self):
        self.assertIn("needs sudo without a password", self.run_it("on", code=1, FAKE_SUDO_FAILS="1"))
        self.assertEqual(self.outcomes(), ["error"])
        self.run_it("on")
        self.assertIn("needs sudo without a password", self.run_it("off", code=1, FAKE_SUDO_FAILS="1"))
        self.assertTrue(self.policy.exists() and self.allowed.exists())
        last = self.records()[-1]
        self.assertEqual((last["action"], last["outcome"], last["extension_file"], last["link"]), ("off", "error", True, True))
        self.assertIn("could not remove", last["error"])
        self.run_it("apply")   # the next apply finishes what `off` could not
        self.assertFalse(self.policy.exists() or self.allowed.exists())
        self.assertEqual([(r["action"], r["outcome"]) for r in self.records()][-1], ("apply", "off"))

    def test_half_in_place_is_said_and_repaired(self):
        self.run_it("on")
        self.allowed.unlink()
        self.assertIn("partly", self.run_it("status", code=2))
        self.run_it("apply")
        self.assertIn("set up (", self.run_it("status"))

    def test_status_says_that_it_does_not_know_whether_the_extension_is_connected(self):
        self.assertNotIn("Not checked here", self.run_it("status", code=1))
        self.run_it("on")
        self.assertIn("Not checked here: whether the extension is connected to an account", self.run_it("status"))

    def test_a_wrong_call_changes_nothing(self):
        for args in ((), ("remove",), ("on", "now")):
            self.assertIn("usage", self.run_it(*args, code=64))
        self.assertFalse(self.policy.exists())

    def test_the_apply_script_runs_the_command(self):
        done = subprocess.run(["sh"], input=chezmoi("personal", "execute-template", stdin=SCRIPT.read_text()), env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.policy.exists() and self.allowed.exists())

    def test_only_omarchy_gets_it(self):
        files = {".local/bin/browser-1password", ".local/share/chromium-policies/1password-extension.json", "96_chromium_1password_linux.sh"}
        for profile, os_name, hostname, container, gets_it in (("personal", "linux", "omarchy", False, True), ("personal", "linux", "elsewhere", False, False),
                                                               ("personal", "linux", "omarchy", True, False), ("personal", "darwin", "omarchy", False, False),
                                                               ("axon-work-computer", "darwin", "omarchy", False, False)):
            with self.subTest(profile=profile, os=os_name, hostname=hostname, container=container):
                data = {"chezmoi": {"os": os_name, "hostname": hostname}, **({"container": {"enabled": True}} if container else {})}
                ignored = set(chezmoi(profile, "execute-template", "--override-data", json.dumps(data), stdin=(ROOT / ".chezmoiignore").read_text()).splitlines())
                self.assertEqual(files & ignored, set() if gets_it else files)

    def test_the_policy_names_only_the_1password_extension_and_no_key_of_the_browse_policy(self):
        policy = json.loads(SOURCE.read_text())
        self.assertEqual(policy, {"ExtensionSettings": {"aeblfdkhhhdcdjpifhhbdiojplfjncoa": {
            "installation_mode": "normal_installed", "update_url": "https://clients2.google.com/service/update2/crx"}}})
        browse = json.loads((SOURCE.parent / "browse-extension.json").read_text())
        self.assertFalse(set(policy) & set(browse))   # Chromium takes one key from one file only


if __name__ == "__main__":
    unittest.main()

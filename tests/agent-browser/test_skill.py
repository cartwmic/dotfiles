"""The using-browse skill (a template, one file for both profiles) as chezmoi renders it for personal Linux, personal macOS and the work Mac.
One browser only: the daily browser through the Browse extension. Personal Linux is the text the machines run, byte for byte
(fixtures/using-browse-personal-linux.md). The work Mac gets no personal account, 1Password, Beeper or Gmail instruction."""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_render import ROOT, chezmoi

TMPL = ROOT / "dot_local/share/agent-harness/canonical/skills/using-browse/SKILL.md.tmpl"
GOLDEN = ROOT / "tests/agent-browser/fixtures/using-browse-personal-linux.md"
WORK_INTRO = "Work Mac. Never use personal accounts, personal 1Password, Beeper or Gmail. If a site needs a sign-in, a code or an approval you do not have, stop and ask your lead."
RETRY_MESSAGE = "The paired browser isn't connected right now"
RETRY_RULE = ("Wait a few seconds, then retry that call once. The extension reconnects by itself. "
              "If the retry fails with the same message, stop and tell your lead.")
NO_CAUSE = "Do not try to work out why the browser disconnected"


def render(profile, os_name):
    return chezmoi(profile, "execute-template", "--override-data", json.dumps({"chezmoi": {"os": os_name}}), stdin=TMPL.read_text())


class UsingBrowseSkillTest(unittest.TestCase):
    def test_personal_linux_is_the_shipped_text_byte_for_byte(self):
        self.assertEqual(render("personal", "linux"), GOLDEN.read_text())

    def test_personal_linux_keeps_the_status_retry_step(self):
        self.assertIn("call `status` again, up to 3 times", render("personal", "linux"))

    def test_personal_linux_focuses_the_daily_chromium_with_agent_desktop(self):
        text = render("personal", "linux")
        self.assertIn("agent-desktop focus chromium", text)
        self.assertIn("## 1Password rules", text)

    def test_personal_linux_puts_the_password_only_into_the_right_field(self):
        # The guide's own command, with a stand-in for `op` and one for `browse` that runs the script on a made-up page.
        text = render("personal", "linux")
        command = next(line for line in text.splitlines() if line.startswith("set -o pipefail; op read"))
        for name, value in (("ITEM_ID", "item-1"), ("REF", "e2"), ("HOST", "example.com"), ("TAB", "7")):
            self.assertEqual(command.count(name), 1, name)
            command = command.replace(name, value)
        op = "#!/bin/sh\necho \"op $*\" >> calls\nprintf %s \"$SECRET\"\nexit ${OP_EXIT:-0}\n"
        browse = """#!/usr/bin/env node
const fs = require('fs'), code = fs.readFileSync(0, 'utf8'), [host, type] = process.env.FIELD.split(' ');
fs.appendFileSync('calls', 'browse ' + process.argv.slice(2).join(' ') + '\\n');
globalThis.location = { host };
const field = { evaluate: async fn => fn({ type }), fill: async value => fs.writeFileSync('field', value) };
const ref = name => { if (name !== 'e2') throw Error('unknown ref'); return field; };
new (Object.getPrototypeOf(async () => {}).constructor)('ref', code)(ref).then(console.log);
"""
        password = "a\"b\\n`$c'\u00e9! 9"
        for field, secret, code, said in (("example.com password", password, "0", "filled"), ("other.com password", password, "0", "stopped"),
                                          ("example.com text", password, "0", "stopped"), ("example.com password", "", "1", "stopped")):
            with self.subTest(field=field, code=code), tempfile.TemporaryDirectory() as folder:
                for name, script in (("op", op), ("browse", browse)):
                    Path(folder, name).write_text(script)
                    Path(folder, name).chmod(0o755)
                ran = subprocess.run(["bash", "-c", command], cwd=folder, capture_output=True, text=True,
                                     env={**os.environ, "PATH": folder + ":" + os.environ["PATH"], "SECRET": secret, "OP_EXIT": code, "FIELD": field})
                self.assertTrue(ran.stdout.startswith(said), ran.stdout + ran.stderr)
                self.assertEqual(ran.returncode, int(code))
                filled = Path(folder, "field")
                self.assertEqual(filled.read_text() if filled.exists() else None, password if said == "filled" else None)
                calls = Path(folder, "calls").read_text()
                self.assertEqual(sorted(calls.splitlines()), ["browse execute --tab 7 --file -", "op read --no-newline op://developer/item-1/password"])
                self.assertNotIn(password, ran.stdout + ran.stderr)

    def test_personal_linux_tries_the_extension_first_and_uses_only_its_menu(self):
        text = render("personal", "linux")
        self.assertLess(text.index("**First, the 1Password extension.**"), text.index("**Second, the `developer` vault,**"))
        for want in ("use a login only on the site the task needs", "never appear in a message, a file, a command line, a log or a screenshot",
                     "Never type, look for or ask for his password, and never unlock the app.", "Use nothing but that menu.",
                     "do not search or list items or vaults, and do not show or copy a password", "Never use a login from a work account."):
            self.assertIn(want, text)
        self.assertNotIn("key x ctrl shift", text)   # the popup lists every item

    def test_personal_linux_names_the_site_when_it_cannot_sign_in(self):
        text = render("personal", "linux")
        self.assertIn("If there is none, stop and tell your lead which site it is, and whether 1Password was locked.", text)
        self.assertIn("If there is only a passkey you cannot use or a backup code, stop and tell your lead which site it is.", text)

    def test_personal_macos_focuses_chrome_and_keeps_the_personal_text(self):
        text = render("personal", "darwin")
        for want in ('agent-desktop focus "Google Chrome"', "agent-desktop key x cmd shift", "~/Downloads",
                     "Personal accounts only; never the work Mac.", "## 1Password rules", "read it from Gmail or Beeper"):
            self.assertIn(want, text)

    def test_the_agent_harness_readme_popup_command_keeps_its_modifiers(self):
        # The README's 1Password popup line is a command a person copies; without the modifiers it sends a plain x.
        readme = ROOT / "dot_local/share/agent-harness/README.md.tmpl"
        line = next(each for each in readme.read_text().splitlines() if "The 1Password popup" in each)
        self.assertIn("agent-desktop key x ctrl shift", line)
        self.assertIn("agent-desktop key x cmd shift", line)

    def test_the_work_mac_has_no_personal_instruction(self):
        text = render("axon-work-computer", "darwin")
        self.assertIn(WORK_INTRO, text)
        self.assertIn('agent-desktop focus "Google Chrome"', text)
        self.assertIn("agent-desktop key Escape", text)
        self.assertIn("exits 1 and names a permission, stop and tell Michael", text)
        # The one place the words appear is the intro's "never" line.
        rest = text.replace(WORK_INTRO, "")
        for word in ("Gmail", "Beeper", "1Password", "1password"):
            self.assertNotIn(word, rest)
        for gone in ("ctrl shift", "key x ", "Personal accounts only", "## 1Password rules", "do not ask Michael first"):
            self.assertNotIn(gone, text)

    def test_every_profile_names_one_browser_and_no_retired_helper(self):
        for profile, os_name in (("personal", "linux"), ("personal", "darwin"), ("axon-work-computer", "darwin")):
            with self.subTest(profile=profile, os=os_name):
                text = render(profile, os_name)
                for gone in ("agent-chrome", "agent-login", "agent-browse-setup", "9333", "systemctl", "frontmostApplication",
                             "agent-chrome-profile", "second Google Chrome"):
                    self.assertNotIn(gone, text)
                self.assertIn("one browser only", text)

    def test_every_profile_keeps_the_fill_form_and_the_status_lines_notes(self):
        for profile, os_name in (("personal", "linux"), ("personal", "darwin"), ("axon-work-computer", "darwin")):
            with self.subTest(profile=profile, os=os_name):
                text = render(profile, os_name)
                for want in ("`Setup: not installed. Run browse install`", "`Updates: not installed in a way that updates`",
                             "never runs `browse install`", "`browse fill e52 Hello` fails with \"--tab takes integer\"",
                             'browse fill --tab 12 --ref e52 --value "Hello"',
                             """browse fill --json '{"tab":12,"ref":"e52","value":"Hello"}'""", "Menu popups",
                             "browse click --tab 12 --selector 'text=Rename'"):
                    self.assertIn(want, text)

    def test_every_profile_retries_a_disconnected_browser_once_and_does_not_guess_the_cause(self):
        for profile, os_name in (("personal", "linux"), ("personal", "darwin"), ("axon-work-computer", "darwin")):
            with self.subTest(profile=profile, os=os_name):
                text = render(profile, os_name)
                self.assertIn(RETRY_MESSAGE, text)
                self.assertIn(RETRY_RULE, text)
                self.assertIn(NO_CAUSE, text)

    def test_only_the_work_mac_is_told_its_downloads_land_in_the_real_downloads_folder(self):
        want = "A file Browse downloads on the work Mac lands in the real `~/Downloads`"
        self.assertIn(want, render("axon-work-computer", "darwin"))
        self.assertIn("the tool for downloads", render("axon-work-computer", "darwin"))
        for os_name in ("linux", "darwin"):
            self.assertNotIn(want, render("personal", os_name))

    def test_the_work_mac_asks_its_lead_not_michael_for_a_sign_in(self):
        text = render("axon-work-computer", "darwin")
        self.assertNotIn("stop and ask Michael", text)
        self.assertIn("Do not ask your lead until you have tried that", text)
        self.assertIn("Do not ask Michael until you have tried that", render("personal", "linux"))

    def test_every_render_is_a_valid_skill_file(self):
        for profile, os_name in (("personal", "linux"), ("personal", "darwin"), ("axon-work-computer", "darwin")):
            with self.subTest(profile=profile, os=os_name):
                text = render(profile, os_name)
                self.assertTrue(text.startswith("---\nname: using-browse\ndescription: "), text[:80])
                self.assertEqual(len(re.findall(r"^---$", text, re.M)), 2)
                self.assertNotIn("{{", text)
                self.assertTrue(text.endswith("\n"))
                self.assertFalse(text.endswith("\n\n"))


if __name__ == "__main__":
    unittest.main()

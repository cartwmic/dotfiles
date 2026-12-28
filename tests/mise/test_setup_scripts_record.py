"""With the `interpreters` setting of the README's fresh-install block, every set-up script that fails leaves its name and last lines in steps.jsonl.

Real chezmoi applies a small source in a throwaway HOME with its own state file: the real scripts 00 and 10, the real setup-step.sh and a few small scripts;
mise and curl are stand-ins, so nothing is installed. The setting is read from README.md. Run: python3 -m unittest discover -s tests/mise
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_setup_record import link_tools

REPO = Path(__file__).resolve().parents[2]
CHEZMOI = shutil.which("chezmoi")
# GitHub puts a chezmoi that refuses connections first; with the short PATH below it cannot find the real one by itself (scripts/ci-offline/chezmoi).
REAL_CHEZMOI = os.environ.get("CI_OFFLINE_REAL_CHEZMOI") or shutil.which(
    "chezmoi", path=os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep) if not d.rstrip("/").endswith("scripts/ci-offline"))) or ""
SETTING = re.search(r"<<'EOF'\n(interpreters:\n.*?)EOF\n", (REPO / "README.md").read_text(), re.S)
MISE_SCRIPT = "run_onchange_after_10_mise_bootstrap.sh.tmpl"
MISE_FILES = ["dot_config/mise/config.toml"] + ["dot_config/mise/conf.d/%s.toml" % n for n in ("qmd", "browse", "linux", "macos", "spotify")]
FAKE_MISE = """#!/bin/sh
case "$1" in
  --version) echo "2026.12.0 linux-x64 (2026-12-01)" ;;
  run) export MISE_TASK_NAME="$2"; eval "$MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS 'echo task output'" ;;
esac
"""


@unittest.skipUnless(CHEZMOI, "chezmoi is required")
class SetupScriptsRecordTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src, self.bin, self.home = self.root / "source", self.root / "bin", self.root / "home"
        for d in (self.src / "scripts", self.bin, self.home):
            d.mkdir(parents=True)
        link_tools(self.bin)
        (self.src / ".chezmoiignore").write_text("scripts\n")
        shutil.copy(REPO / "scripts/setup-step.sh", self.src / "scripts")

    def script(self, name, text):
        (self.src / name).write_text(text)

    def stand_in(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def env(self):
        return {"HOME": str(self.home), "PATH": str(self.bin), "GITHUB_TOKEN": "stand-in-value", "CI_OFFLINE_REAL_CHEZMOI": REAL_CHEZMOI}

    def apply(self, setting=True, profile="personal"):
        config = self.root / "chezmoi.yaml"
        config.write_text((SETTING.group(1) if setting else "") + f"data:\n  profile: {profile}\n")
        r = subprocess.run([CHEZMOI, "--source", str(self.src), "--config", str(config), "--destination", str(self.home), "--persistent-state",
                            str(self.root / "state.boltdb"), "--no-tty", "apply", "--force"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, env=self.env(), timeout=60)
        return r.returncode, r.stdout, re.sub(r"\S*?\d+\.(?=\d\d_)", "", r.stderr)  # chezmoi's temporary copy has another number in each run

    def records(self):
        log = self.home / ".local/state/mise-bootstrap/steps.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def without_and_with(self):
        """The same apply without the setting and with it, each on a machine where no script ran yet."""
        before = self.apply(setting=False)
        self.assertEqual(self.records(), [])
        (self.root / "state.boltdb").unlink(missing_ok=True)  # a failed first apply writes none
        return before, self.apply()

    def test_the_example_config_has_the_same_setting(self):
        self.assertIn(SETTING.group(1), (REPO / "example.chezmoi.yaml").read_text())

    def test_the_real_mise_install_script_that_fails_leaves_its_name_and_reason(self):
        shutil.copy(REPO / "run_once_after_00_install_mise.sh", self.src)
        self.script("run_after_99_later.sh", "#!/bin/sh\necho later\n")
        self.stand_in("curl", "#!/bin/sh\necho 'curl: (6) Could not resolve host' >&2\nexit 6\n")
        before, after = self.without_and_with()
        self.assertNotEqual(after[0], 0)
        self.assertEqual(after, before)
        self.assertNotIn("later", after[1])
        (line,) = self.records()
        self.assertEqual((line["step"], line["result"], line["status"]), ("00_install_mise.sh", "failed", 1))
        self.assertRegex(line["last_lines"], "ERROR: (mise installation failed|Homebrew is not installed)")

    def test_the_exit_code_of_a_script_reaches_chezmoi(self):
        self.script("run_onchange_after_20_x.sh.tmpl", "#!/bin/sh\necho why >&2\nexit 7\n")
        before, after = self.without_and_with()
        self.assertEqual(after, before)
        self.assertIn("exit status 7", after[2])

    def test_working_scripts_show_nothing_new_and_a_second_apply_starts_nothing_again(self):
        self.script("run_once_after_01_once.sh", "#!/bin/sh\necho once\n")
        self.script("run_onchange_after_02_bash.sh.tmpl", '#!/usr/bin/env bash\nwords=(one two)\necho "bash ${words[1]} ${BASH_VERSION:+yes}"\n')
        self.script("run_after_03_always.sh", "#!/bin/sh\necho always\n")
        before, after = self.without_and_with()
        self.assertEqual(after, before)
        self.assertEqual(after, (0, "once\nbash two yes\nalways\n", ""))
        lines = [("01_once.sh", "ok"), ("02_bash.sh", "ok")]  # not 03: it would add a line at every apply
        self.assertEqual([(s["step"], s["result"]) for s in self.records()], lines)
        self.assertEqual(self.apply(), (0, "always\n", ""))
        self.assertEqual([(s["step"], s["result"]) for s in self.records()], lines)

    def test_adding_or_removing_the_setting_runs_nothing_again(self):
        self.script("run_onchange_after_02_x.sh.tmpl", "#!/bin/sh\necho ran\n")
        self.script("run_once_after_01_y.sh", "#!/bin/sh\necho ran once\n")
        self.assertEqual(self.apply(setting=False)[1], "ran once\nran\n")
        self.assertEqual(self.apply(), (0, "", ""))
        self.assertEqual(self.apply(setting=False), (0, "", ""))

    def test_a_source_without_the_helper_still_runs_its_scripts(self):
        (self.src / "scripts/setup-step.sh").unlink()
        self.script("run_once_after_01_y.sh", "#!/bin/sh\necho ran\n")
        self.assertEqual(self.apply(), (0, "ran\n", ""))

    def test_a_service_that_a_script_leaves_running_does_not_hold_the_setup(self):
        script = self.src / "01_y.sh"
        # real-clock: a background service must outlive setup while holding its output open
        script.write_text('#!/bin/sh\nsleep 30 &\necho $! > "$HOME/pid"\necho started\n')
        script.chmod(0o755)
        self.addCleanup(lambda: subprocess.run(["kill", (self.home / "pid").read_text().strip()], capture_output=True))
        with (self.root / "out").open("w") as out:
            r = subprocess.run(["sh", str(REPO / "scripts/setup-step.sh"), "--script", str(script)], stdin=subprocess.DEVNULL,
                               stdout=out, stderr=out, env=self.env(), timeout=20)
        self.assertEqual((r.returncode, (self.root / "out").read_text()), (0, "started\n"))

    def test_the_steps_of_the_mise_script_are_written_once(self):
        for name in [MISE_SCRIPT, *MISE_FILES]:
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / name, self.src / name)
        self.stand_in("mise", FAKE_MISE)
        code, _, stderr = self.apply()
        self.assertEqual(code, 0, stderr)
        self.assertEqual([s["step"] for s in self.records()], ["setup-ubuntu-essentials", "mise install", "bootstrap"])

    def test_work_profile_mise_script_skips_setup_step_logging(self):
        for name in [MISE_SCRIPT, *MISE_FILES]:
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / name, self.src / name)
        self.script("run_onchange_after_20_x.sh.tmpl", "#!/bin/sh\necho other-script\n")
        self.stand_in("mise", "#!/bin/sh\ncase \"$1\" in --version) echo '2026.12.0 linux-x64 (2026-12-01)' ;; esac\n")
        code, stdout, stderr = self.apply(setting=True, profile="axon-work-computer")
        self.assertEqual(code, 0, stderr)
        self.assertIn("other-script", stdout)
        self.assertEqual(self.records(), [])


if __name__ == "__main__":
    unittest.main()

"""The agent-kit files retired on 2026-12-22 (docs/agent-kit-frozen.md) and the Loop Engine files, T3 pin check and finding triage retired on 2026-12-24 leave a personal machine, and only a personal machine.

The real chezmoi applies this repository's `.chezmoiremove` to a throwaway home that holds the files an earlier apply put there. No script runs.

    python3 tests/agent-kit-switch/test_retired_files.py
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RETIRED = (".local/bin/workflows", ".config/workflows/workflows.toml", ".local/share/agent-kit/bin/workflows", ".local/user_scripts/agent_kit_bump.py",
           ".local/user_scripts/loop_engine_bump.py", ".local/user_scripts/t3_pin_check.py",
           ".local/share/agent-harness/agent_check/usecases/triage.py")
# The catalog `workflows` wrote, the Pi database, and what the review log commands and `change` still use. The timer's unit is here because its load
# script must stop the timer before the unit goes (tests/agent-events). The Loop Engine database is here because the nightly backup reads it.
KEPT = (".local/share/workflows/catalog.db", ".local/share/agent-traces/pi/events.sqlite", ".local/share/agent-kit/bin/change",
        ".local/share/agent-kit/package.json", ".local/bin/agent-traces", ".local/share/loop-engine/loop.db",
        ".local/share/mise/installs/loop-engine/0.72.3/loop-engine",
        ".config/systemd/user/agent-events.timer")


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class RetiredFiles(unittest.TestCase):
    def left_after_apply(self, profile):
        """Which of RETIRED and KEPT are still in the home after an apply whose source holds only .chezmoiremove."""
        with tempfile.TemporaryDirectory() as tmp:
            source, home = Path(tmp) / "source", Path(tmp) / "home"
            source.mkdir()
            shutil.copy(REPO / ".chezmoiremove", source)
            for name in RETIRED + KEPT:
                (home / name).parent.mkdir(parents=True, exist_ok=True)
                (home / name).write_text("x")
            link = home / ".local/bin/workflows"   # deployed as a link to the wrapper
            link.unlink()
            link.symlink_to(home / ".local/share/agent-kit/bin/workflows")
            config = Path(tmp) / "chezmoi.yaml"
            config.write_text("data:\n  profile: %s\n" % profile)
            run = subprocess.run(["chezmoi", "--source", str(source), "--config", str(config), "--destination", str(home),
                                  "--persistent-state", str(Path(tmp) / "state.boltdb"), "--no-tty", "apply", "--exclude=scripts"],
                                 capture_output=True, text=True, env={**os.environ, "HOME": str(home)}, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)
            return {name for name in RETIRED + KEPT if os.path.lexists(home / name)}

    def test_personal_loses_the_retired_files_and_keeps_the_data_and_what_is_still_used(self):
        self.assertEqual(self.left_after_apply("personal"), set(KEPT))

    def test_other_profiles_lose_nothing(self):
        for profile in ("axon-work-computer", "termux"):
            with self.subTest(profile=profile):
                self.assertEqual(self.left_after_apply(profile), set(RETIRED + KEPT))


if __name__ == "__main__":
    unittest.main()

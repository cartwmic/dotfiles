"""~/.t3/userdata/settings.json stays mode 600.

T3 writes that file with mode 600 and it holds provider instances and local paths. The source file is a chezmoi modify script, and chezmoi takes the
target's mode from the script's name: without `private_` it asks for 644, so every `dotfiles-apply` that touched the file would loosen it, and
a bare apply stopped on the mode change. The script is named modify_private_settings.json.tmpl.

The first test names the source file. The second gives chezmoi a scratch source that holds a stub under the same name, next to a settings.json
that is already 600, and asks `chezmoi diff` (no apply) whether the file's mode would change.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FOLDER = "dot_t3/private_userdata"
NAME = "modify_private_settings.json.tmpl"


class SettingsMode(unittest.TestCase):
    def test_source_file_is_named_private(self):
        self.assertTrue((ROOT / FOLDER / NAME).is_file(), "the T3 settings modify script must carry private_ so chezmoi keeps the file at 600")
        self.assertFalse((ROOT / FOLDER / "modify_settings.json.tmpl").exists(), "the old name (no private_) would ask chezmoi for 644 again")

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
    def test_chezmoi_leaves_a_600_file_at_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "src" / FOLDER).mkdir(parents=True)
            (tmp / "src" / FOLDER / NAME).write_text("#!/bin/sh\ncat\n")
            target = tmp / "home" / ".t3/userdata"
            target.mkdir(parents=True)
            os.chmod(target, 0o700)
            os.chmod(target.parent, 0o755)
            (target / "settings.json").write_text("{}\n")
            os.chmod(target / "settings.json", 0o600)
            (tmp / "cfg.toml").write_text("")
            env = {k: v for k, v in os.environ.items() if not k.startswith("CHEZMOI")}
            r = subprocess.run(["chezmoi", "--source", str(tmp / "src"), "--destination", str(tmp / "home"), "--config", str(tmp / "cfg.toml"), "diff"],
                               capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("settings.json", r.stdout, "chezmoi would change the mode of settings.json:\n" + r.stdout)


if __name__ == "__main__":
    unittest.main()

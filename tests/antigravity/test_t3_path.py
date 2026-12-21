"""T3 resolves `agy` from the PATH it captures with `zsh -ilc` (the login shell's PATH first, the t3code service's PATH after it), so the launch shim only
runs when it comes ahead of mise's shims, which hold the real agy, in what that shell prints. Starting the shim directly (test_shim.py) cannot show that.

Replays the capture: renders the repository's zshrc (and the t3code drop-in) with real chezmoi, copies dot_zshenv and dot_zprofile, and runs the real
`zsh -ilc` with the real mise in a scratch HOME where the shim folder exists (as it does after an apply on the personal profile) and mise's shims hold
a fake agy. Skipped where zsh, mise or chezmoi is missing.

    python3 tests/antigravity/test_t3_path.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import zsh_startup  # noqa: E402
ZSH, MISE, CHEZMOI = shutil.which("zsh"), shutil.which("mise"), shutil.which("chezmoi")


def render(template, data, home):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "c.yaml"
        cfg.write_text("{}\n")
        payload = dict(data, chezmoi={"homeDir": str(home), "os": "linux", "sourceDir": str(ROOT)})
        return subprocess.run([CHEZMOI, "--source", str(ROOT), "--config", str(cfg), "execute-template", "--override-data", json.dumps(payload)],
                              input=(ROOT / template).read_text(), text=True, capture_output=True, timeout=60, check=True).stdout


def exe(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


@unittest.skipUnless(ZSH and MISE and CHEZMOI, "needs zsh, mise and chezmoi")
class T3PathCapture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-path-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.zdot = self.tmp / "zdot"
        self.data = self.tmp / "data"
        (self.home / ".config/mise").mkdir(parents=True)
        self.zdot.mkdir()
        (self.zdot / ".zshenv").write_text(zsh_startup.render("zshenv"))
        (self.zdot / ".zprofile").write_text(zsh_startup.render("zprofile"))
        # the folders an apply leaves: the shim (its own file, and the link in ~/.local/bin), and mise's shims with the real agy in them
        exe(self.home / ".local/share/agy-shim/bin/agy", "echo launch-shim")
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/agy").symlink_to(self.home / ".local/share/agy-shim/bin/agy")
        exe(self.data / "shims/agy", "echo real-agy")

    def capture(self, data, zshrc=None):
        """What T3's fixPath does: `zsh -ilc` under the service's PATH. Returns (entries of the PATH it prints, what `agy` resolves to there)."""
        (self.zdot / ".zshrc").write_text(zshrc if zshrc is not None else render("private_dot_zshrc.tmpl", data, self.home))
        unit = render("dot_config/systemd/user/t3code.service.d/10-path.conf.tmpl", data, self.home)
        unit_path = [l.split("=", 2)[2] for l in unit.splitlines() if l.startswith("Environment=PATH=")][0]
        env = {"HOME": str(self.home), "USER": os.environ.get("USER", "u"), "TERM": "xterm", "ZDOTDIR": str(self.zdot), "PATH": unit_path + ":%s" % Path(MISE).parent,
               "MISE_DATA_DIR": str(self.data), "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_DATA_HOME": str(self.tmp / "xdg-data"),
               "XDG_STATE_HOME": str(self.tmp / "xdg-state"), "MISE_STATE_DIR": str(self.tmp / "state"), "MISE_CACHE_DIR": str(self.tmp / "cache"),
               "MISE_IGNORED_CONFIG_PATHS": os.path.expanduser("~/.config/mise"), "MISE_TRUSTED_CONFIG_PATHS": str(self.tmp)}
        done = subprocess.run([ZSH, "-ilc", "print -r -- $PATH; command -v agy"], capture_output=True, text=True, env=env, timeout=60, cwd=str(self.tmp))
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.strip().splitlines()
        return lines[-2].split(":"), lines[-1]

    def test_the_shim_resolves_first_on_the_personal_profile(self):
        entries, resolved = self.capture({"profile": "personal"})
        self.assertEqual(resolved, str(self.home / ".local/share/agy-shim/bin/agy"))
        self.assertLess(entries.index(str(self.home / ".local/share/agy-shim/bin")), entries.index(str(self.data / "shims")))

    def test_the_shim_resolves_first_in_the_agent_host_pod_too(self):
        # the pod renders the same zshrc (container mode drops files, not this one)
        entries, resolved = self.capture({"profile": "personal", "container": {"enabled": True}})
        self.assertEqual(resolved, str(self.home / ".local/share/agy-shim/bin/agy"))

    def test_without_the_shim_folder_nothing_is_put_on_the_path(self):
        shutil.rmtree(self.home / ".local/share/agy-shim")
        (self.home / ".local/bin/agy").unlink()
        entries, resolved = self.capture({"profile": "personal"})
        self.assertEqual(resolved, str(self.data / "shims/agy"))

    def test_the_zshrc_before_this_fix_lets_mises_agy_win(self):
        # the zshrc as it was at e5173958: the shim's branch removed. This is the failure the test exists for.
        text = render("private_dot_zshrc.tmpl", {"profile": "personal"}, self.home)
        # cut the block that tests for the shim's folder, found by the path it names and the `if` and `fi` around it (not by the wording of a comment)
        lines = text.splitlines(keepends=True)
        at = next(i for i, l in enumerate(lines) if 'agy-shim/bin' in l and l.lstrip().startswith("if [ -d"))
        end = next(i for i in range(at, len(lines)) if lines[i].strip() == "fi")
        cut = "".join(lines[:at] + lines[end + 1:])
        self.assertNotIn("agy-shim", cut, "the control must hold no mention of the shim folder")
        entries, resolved = self.capture({"profile": "personal"}, zshrc=cut)
        self.assertEqual(resolved, str(self.data / "shims/agy"))


if __name__ == "__main__":
    unittest.main()

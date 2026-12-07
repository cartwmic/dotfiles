"""No Python bytecode is tracked in the source, and chezmoi never manages any on any profile.

`__pycache__` folders and `.pyc` files are build output. git ignores them (.gitignore), but chezmoi reads the folder on disk, so before
the catch-all rules in .chezmoiignore a cache next to a source file (for example `dot_local/share/plane-sync/__pycache__/`) deployed to a
host that had run the tests. Two checks:

- the tracked tree holds none (`git ls-files`: this is what CI, a clean checkout, can see; a walk of the disk would trip on the cache
  that unittest itself writes while importing the test modules);
- chezmoi's `managed` list holds none, on every profile, for probe folders planted in paths that stay managed (no per-folder
  bytecode line in .chezmoiignore covers them): `__pycache__/x.pyc`, `sub/__pycache__/x.pyc` and a loose `loose.pyc`, beside a
  `keep.py` that must still be managed, so a source that renders nothing cannot pass.

The second check builds a small source (.chezmoiignore, .chezmoidata.toml, .chezmoitemplates and the probes), so there is no
.chezmoiexternal.toml and no network. It uses the first `chezmoi` on PATH. Run:
    python3 tests/profiles/test_no_bytecode.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
HAVE_CHEZMOI = shutil.which("chezmoi") is not None
# profile -> the probe folder that stays managed on it (source name, target name)
PROBES = {
    "personal": ("dot_config/bytecode-probe", ".config/bytecode-probe"),
    "axon-work-computer": ("dot_config/bytecode-probe", ".config/bytecode-probe"),
    "termux": ("dot_termux/bytecode-probe", ".termux/bytecode-probe"),
}


def tracked_bytecode(repo):
    """The tracked paths (relative to `repo`) that are bytecode: a `.pyc` file or anything inside a `__pycache__` folder."""
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, check=True, timeout=60).stdout.decode()
    names = [n for n in out.split("\0") if n]
    return [n for n in names if "__pycache__" in Path(n).parts or n.endswith(".pyc")]


def run(cmd, **options):
    """subprocess.run with a time limit (kept in a helper so a loop around it is not a timing wait)."""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, **options)


def plant(folder):
    folder.mkdir(parents=True)
    (folder / "keep.py").write_text("x = 1\n")
    (folder / "loose.pyc").write_bytes(b"\0")
    for sub in ("__pycache__", "sub/__pycache__"):
        (folder / sub).mkdir(parents=True)
        (folder / sub / "x.pyc").write_bytes(b"\0")


class TrackedBytecode(unittest.TestCase):
    @unittest.skipUnless((ROOT / ".git").exists(), "not a git checkout")
    def test_no_tracked_bytecode(self):
        self.assertEqual(tracked_bytecode(ROOT), [])

    def test_tracked_check_catches_a_committed_pyc(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            run(["git", "-C", tmp, "init", "-q"])
            for name in ("a/__pycache__/x.pyc", "loose.pyc", "__pycache__/notes.txt", "ok.py"):
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"\0")
            run(["git", "-C", tmp, "add", "-f", "."])
            self.assertEqual(sorted(tracked_bytecode(repo)), ["__pycache__/notes.txt", "a/__pycache__/x.pyc", "loose.pyc"])


@unittest.skipUnless(HAVE_CHEZMOI, "chezmoi not installed")
class ChezmoiDoesNotManageBytecode(unittest.TestCase):
    def managed(self, profile):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src, home = root / "src", root / "home"
        src.mkdir()
        home.mkdir()
        shutil.copy(ROOT / ".chezmoiignore", src / ".chezmoiignore")
        shutil.copy(ROOT / ".chezmoidata.toml", src / ".chezmoidata.toml")
        shutil.copytree(ROOT / ".chezmoitemplates", src / ".chezmoitemplates")
        plant(src / PROBES[profile][0])
        (root / "chezmoi.yaml").write_text("data:\n  profile: %s\n" % profile)
        env = source_tree.chezmoi_env(home, XDG_CONFIG_HOME=str(root / "xdg-config"), XDG_CACHE_HOME=str(root / "xdg-cache"),
                                      XDG_STATE_HOME=str(root / "xdg-state"), XDG_DATA_HOME=str(root / "xdg-data"))
        r = run(["chezmoi", "--source", str(src), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                 "--persistent-state", str(root / "state.boltdb"), "--no-tty", "managed"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.split()

    def test_no_bytecode_is_managed_on_any_profile(self):
        for profile, (_src, target) in PROBES.items():
            with self.subTest(profile=profile):
                managed = self.managed(profile)
                self.assertIn(target + "/keep.py", managed)
                self.assertEqual([m for m in managed if "__pycache__" in m or m.endswith(".pyc")], [])


if __name__ == "__main__":
    unittest.main()

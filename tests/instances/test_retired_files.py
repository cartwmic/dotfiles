"""The retired coordinator unit files on personal Linux: .chezmoiremove takes them off personal hosts and leaves the hand-written installed unit.

Two kinds of test. The apply tests run a real `chezmoi apply` into a scratch HOME, with a source dir that holds only a copy of .chezmoiremove
(the full source pulls a GitHub archive on any apply). That source has no .chezmoiignore, so it proves the removal itself; FullSourceTest then dry-runs the removal against
the full source, so the ignore rules are in play and a personal Mac or a work host loses nothing. The source tests read the repo: the retired files are gone and .chezmoiremove lists each one.
Run: python3 -m unittest discover -s tests/instances -v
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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)
UNITS = ".local/share/instances/systemd"
DROP_IN = ".config/systemd/user/coordinatord.service.d"
INSTALLED = ".config/systemd/user/coordinatord.service"
SCRIPT = ".local/user_scripts/instances_reconcile_systemd.sh"
PI_LEAD = ".local/user_scripts/pi_lead.sh"
WORK = "axon-work-computer"
HAVE_CHEZMOI = shutil.which("chezmoi") is not None


@unittest.skipUnless(HAVE_CHEZMOI, "chezmoi not installed")
class RetiredFilesTest(unittest.TestCase):
    """Personal removes the retired unit copies, the drop-in and the script, and keeps the hand-written installed unit. The work profile never had them, so its apply leaves every one alone."""

    def apply(self, profile):
        """chezmoi with a source dir that holds only a copy of .chezmoiremove, against a scratch HOME that holds every file."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src, home = root / "src", root / "home"
        src.mkdir()
        shutil.copy(ROOT / ".chezmoiremove", src / ".chezmoiremove")
        for rel in (UNITS + "/retrod.service", UNITS + "/coordinatord.service", DROP_IN + "/10-path.conf", INSTALLED, SCRIPT, PI_LEAD):
            f = home / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
        cfg = root / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile)
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "--persistent-state", str(root / "state.boltdb"), "--no-tty",
                            "apply", "--exclude=scripts", "--override-data", json.dumps({"chezmoi": {"os": "linux"}})],
                           capture_output=True, text=True, env=dict(os.environ, HOME=str(home)), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return home

    def test_personal_removes_the_retired_files_and_keeps_the_installed_unit(self):
        home = self.apply("personal")
        self.assertFalse((home / UNITS).exists())               # retrod.service, the unit copy and the directory
        self.assertFalse((home / DROP_IN).exists())
        self.assertFalse((home / SCRIPT).exists())
        self.assertFalse((home / PI_LEAD).exists())            # the retired pi-lead wrapper
        self.assertTrue((home / INSTALLED).exists())            # hand-written: the live way back is `systemctl --user enable`

    def test_work_keeps_every_file(self):
        home = self.apply(WORK)
        for rel in (UNITS + "/retrod.service", UNITS + "/coordinatord.service", DROP_IN + "/10-path.conf", INSTALLED, SCRIPT, PI_LEAD):
            self.assertTrue((home / rel).exists(), rel)


@unittest.skipUnless(HAVE_CHEZMOI, "chezmoi not installed")
class FullSourceTest(unittest.TestCase):
    """The same removal, dry-run against the full source (its .chezmoiignore too): only personal Linux loses the retired files."""

    def removed(self, profile, os_name):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home = root / "home"
        for rel in (UNITS + "/coordinatord.service", DROP_IN + "/10-path.conf", INSTALLED, SCRIPT, PI_LEAD):
            f = home / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
        cfg = root / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile)
        env = source_tree.chezmoi_env(home)
        env.pop("OP_SERVICE_ACCOUNT_TOKEN", None)
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "--persistent-state", str(root / "state.boltdb"), "--no-tty",
                            "apply", "--dry-run", "--verbose", "--include=remove", "--override-data", json.dumps({"chezmoi": {"os": os_name}})],
                           capture_output=True, text=True, env=env, timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_personal_linux_removes_the_unit_copy_the_drop_in_and_the_script(self):
        out = self.removed("personal", "linux")
        for rel in (UNITS, DROP_IN, SCRIPT, PI_LEAD):
            self.assertIn("deleted file mode", out.split("diff --git a/%s b/%s" % (rel, rel))[1].split("\n")[1], rel)
        self.assertNotIn("diff --git a/%s b/" % INSTALLED, out)       # the hand-written unit is not touched

    def test_personal_macos_and_the_work_profile_lose_nothing(self):
        for profile, os_name in (("personal", "darwin"), (WORK, "darwin"), (WORK, "linux")):
            with self.subTest(profile=profile, os=os_name):
                out = self.removed(profile, os_name)
                for rel in (UNITS, DROP_IN, SCRIPT, INSTALLED, PI_LEAD):
                    self.assertNotIn(rel, out)


class RetiredSourceTest(unittest.TestCase):
    def test_the_unit_the_drop_in_the_script_and_the_golden_are_gone_from_the_source(self):
        for rel in ("dot_local/share/instances/systemd", "dot_config/systemd/user/coordinatord.service.d",
                    "dot_local/user_scripts/executable_instances_reconcile_systemd.sh", "tests/instances/golden/coordinatord.service",
                    "tests/instances/test_systemd.py", "dot_local/user_scripts/executable_pi_lead.sh", "tests/pi-lead"):
            self.assertFalse((ROOT / rel).exists(), rel)

    def test_remove_file_lists_each_retired_path(self):
        lines = (ROOT / ".chezmoiremove").read_text(encoding="utf-8").splitlines()
        for rel in (UNITS + "/retrod.service", UNITS, DROP_IN, SCRIPT, PI_LEAD):
            self.assertIn(rel, lines)
        self.assertNotIn(INSTALLED, lines)                      # the installed unit is not ours to remove
        self.assertFalse([l for l in lines if l.startswith(INSTALLED) and l != DROP_IN])   # and no glob reaches it

    def test_the_wrapper_names_only_the_launchd_script_and_is_ignored_off_macos(self):
        self.assertNotIn("systemd", (ROOT / "run_after_75_instances_reconcile.sh.tmpl").read_text(encoding="utf-8"))
        ignore = (ROOT / ".chezmoiignore").read_text(encoding="utf-8")
        self.assertNotIn("instances_reconcile_systemd", ignore)


if __name__ == "__main__":
    unittest.main()

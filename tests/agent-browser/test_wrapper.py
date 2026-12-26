"""~/.local/bin/browse (dot_local/bin/executable_browse): the real wrapper in a scratch HOME with a fake mise shim.
The last case is the gap it closes: a non-interactive `bash -c` started from a zsh that has only what ~/.zshenv gives it (the Mac agent shell: ~/.local/bin,
no mise shims, no mise install directory) must find `browse`. It uses the real ~/.zshenv from this source."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
import zsh_startup  # noqa: E402
from old_suite import pruned  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "dot_local/bin/executable_browse"
SHIM = '#!/bin/sh\necho "shim $*"\n[ "$1" = --version ] && echo 0.1.0\nenv | grep -q "^BROWSE_PATH_WRAPPER=" && echo guard-set\nexit 7\n'
BARE_PATH = "/usr/local/bin:/usr/bin:/bin"   # no mise anywhere on it


class WrapperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="browse-wrapper-test-")
        self.home = Path(self.tmp.name)
        (self.home / ".local/bin").mkdir(parents=True)
        self.wrapper = self.home / ".local/bin/browse"
        self.wrapper.write_text(WRAPPER.read_text())
        self.wrapper.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def shim(self, body=SHIM):
        p = self.home / ".local/share/mise/shims/browse"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
        p.chmod(0o755)

    def env(self, **extra):
        return dict({"HOME": str(self.home), "PATH": BARE_PATH}, **extra)

    def test_it_runs_the_shim_with_the_same_arguments_and_exit_code(self):
        self.shim()
        r = subprocess.run([str(self.wrapper), "pair", "--wait-seconds", "5"], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.splitlines()[0]), (7, "shim pair --wait-seconds 5"), r.stderr)

    def test_a_missing_shim_exits_127_and_names_the_fix(self):
        r = subprocess.run([str(self.wrapper), "--version"], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 127)
        self.assertIn("mise install", r.stderr)

    def test_a_shim_that_lands_back_on_the_wrapper_stops_instead_of_looping(self):
        # mise's shim searches PATH when it cannot resolve the tool, and finds ~/.local/bin/browse again.
        self.shim('#!/bin/sh\nexec "$HOME/.local/bin/browse" "$@"\n')
        r = subprocess.run([str(self.wrapper), "--version"], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 127, r.stdout + r.stderr)
        self.assertIn("mise did not resolve browse", r.stderr)

    def test_a_non_interactive_bash_started_from_zsh_with_only_zshenv_finds_browse(self):
        self.shim()
        (self.home / ".zshenv").write_text(zsh_startup.render("zshenv"))
        r = subprocess.run(["zsh", "-c", "bash -c 'browse --version'"], env={"HOME": str(self.home), "PATH": BARE_PATH, "ZDOTDIR": str(self.home)},
                           capture_output=True, text=True, timeout=60)
        self.assertIn("0.1.0", r.stdout.splitlines(), r.stdout + r.stderr)

    def test_without_the_wrapper_that_same_shell_cannot_find_browse(self):   # the failure the wrapper fixes, so the case above can fail
        self.shim()
        self.wrapper.unlink()
        (self.home / ".zshenv").write_text(zsh_startup.render("zshenv"))
        only = self.home / "only-zsh-and-bash"   # a PATH that holds nothing but the two shells, so no `browse` on the host can be found
        only.mkdir()
        for tool in ("zsh", "bash"):
            (only / tool).symlink_to(shutil.which(tool))
        r = subprocess.run([str(only / "zsh"), "-c", "bash -c 'browse --version'"], env={"HOME": str(self.home), "PATH": str(only), "ZDOTDIR": str(self.home)},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 127, r.stdout + r.stderr)
        self.assertIn("browse", r.stderr)   # the shell names the command it could not find
        self.assertNotIn("0.1.0", r.stdout)

    def _install_fake_systemctl(self, active=False):
        unit = self.home / ".config/systemd/user/browse-relay.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Unit]\nDescription=test\n")
        fake_bin = self.home / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        log = self.home / "systemctl.log"
        sc = fake_bin / "systemctl"
        sc.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{log}"\n'
            'if [ "$2" = "is-active" ]; then exit ' + ("0" if active else "3") + '; fi\n'
            "exit 0\n"
        )
        sc.chmod(0o755)
        return fake_bin, log

    def test_when_relay_unit_exists_relay_commands_start_it_and_status_skips_it(self):
        self.shim()
        fake_bin, log = self._install_fake_systemctl(active=False)
        env = self.env(PATH=f"{fake_bin}:{BARE_PATH}")
        r = subprocess.run([str(self.wrapper), "mcp"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.splitlines()[0]), (7, "shim mcp"), r.stderr)
        self.assertEqual(log.read_text().splitlines(), [
            "--user is-active --quiet browse-relay.service",
            "--user start browse-relay.service",
        ])
        log.unlink()
        r_status = subprocess.run([str(self.wrapper), "status"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((r_status.returncode, r_status.stdout.splitlines()[0]), (7, "shim status"), r_status.stderr)
        self.assertFalse(log.exists(), "status must not start the relay service")

    def test_restart_restarts_the_relay_service_directly(self):
        self.shim()
        fake_bin, log = self._install_fake_systemctl(active=True)
        env = self.env(PATH=f"{fake_bin}:{BARE_PATH}")
        r = subprocess.run([str(self.wrapper), "restart"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(log.read_text().splitlines(), ["--user restart browse-relay.service"])


if __name__ == "__main__":
    unittest.main()

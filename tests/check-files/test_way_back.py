"""The way back of the README ("The checks protect their own files"), pasted as it is written in a scratch home with real git and real chezmoi.

The change lands there in both ways it can here: in a batch, as a merge "Compose #N", and alone, as one commit "<title> (#N)"; then comes another commit that lists the title in its text. The files of before the change are made up, or, with
WAY_BACK_BEFORE=COMMIT, are the ones of that commit; then the test also prints what it saw.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import work_data  # noqa: E402

README = "dot_local/share/agent-harness/README.md.tmpl"
HOOKS = "dot_local/share/agent-harness/hooks/"
UNITS = "dot_config/systemd/user/check-files."
KEEP = (".chezmoiignore", ".chezmoidata.toml", ".chezmoitemplates/", ".texts/", HOOKS, UNITS, README)
BEFORE = os.environ.get("WAY_BACK_BEFORE")


def git_out(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=True).stdout


@unittest.skipUnless(shutil.which("chezmoi") and sys.platform == "linux", "chezmoi and systemd needed")
class WayBack(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="way-back-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.src, self.hooks = self.home / ".local/share/chezmoi", self.home / ".local/share/agent-harness/hooks"
        for folder in ("bin", ".local/share/agent-harness", ".config/systemd/user"):
            (self.home / folder).mkdir(parents=True)
        (self.home / "bin/systemctl").write_text('#!/bin/sh\necho "$*" >> "$HOME/systemctl.calls"\n')
        (self.home / "bin/systemctl").chmod(0o755)
        (self.home / ".config/chezmoi").mkdir(parents=True)
        (self.home / ".config/chezmoi/chezmoi.yaml").write_text(json.dumps({"data": dict(work_data.data_for("personal"), profile="personal")}))
        (self.home / ".gitconfig").write_text("[user]\n\tname = test\n\temail = test@localhost\n[init]\n\tdefaultBranch = main\n")
        self.env = {"HOME": str(self.home), "PATH": "%s:%s" % (self.home / "bin", os.environ["PATH"]), "GIT_CONFIG_NOSYSTEM": "1", "LANG": "C.UTF-8"}

    def shell(self, command):
        done = subprocess.run(["sh", "-c", command], cwd=self.home, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, command + "\n" + done.stdout + done.stderr)
        return done.stdout.strip()

    def git(self, *args):
        done = subprocess.run(["git", "-C", str(self.src), *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def fill(self, files):
        for old in self.src.iterdir():
            if old.name != ".git":
                shutil.rmtree(old) if old.is_dir() else old.unlink()
        for name, data in files.items():
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            (self.src / name).write_bytes(data)
        self.git("add", "-A")

    def now(self):
        return {n: (ROOT / n).read_bytes() for n in git_out("ls-files", "-coz", "--exclude-standard").decode().split("\0") if n.startswith(KEEP) and (ROOT / n).is_file()}

    def before(self):
        if BEFORE:
            return {n: git_out("show", "%s:%s" % (BEFORE, n)) for n in git_out("ls-tree", "-rz", "--name-only", BEFORE).decode().split("\0") if n.startswith(KEEP)}
        files = {n: b for n, b in self.now().items() if not n.startswith((HOOKS + "check_files", UNITS))}
        files[HOOKS + "browse_only.py"] = b"# the rules of before\n"
        return files

    def installed(self):
        return {p.name: p.read_bytes() for p in self.hooks.iterdir() if p.is_file()}

    def test_the_pasted_command_after_a_batch(self):
        self.way_back("merge")

    def test_the_pasted_command_after_the_change_landed_alone(self):
        self.way_back("squash")

    def way_back(self, landing):
        """Land the change this way and paste the command. With only the pattern of the other way it finds nothing and changes nothing."""
        section = (ROOT / README).read_text().split("\n### The checks protect their own files\n")[1].split("\n### ")[0]
        block, = re.findall(r"```sh\n(.*?)```", section, re.S)
        compose, alone = re.findall(r"--grep='\^([^']+)\$'", block)   # the subjects of the two ways, as the command has them
        number = re.fullmatch(r"Compose #(\w+)", compose).group(1)
        self.assertRegex(alone, r"^\w+: .+ \(#%s\)$" % number)
        subject, other = (compose, alone) if landing == "merge" else (alone, compose)
        self.src.mkdir(parents=True)
        self.git("init", "-q")
        self.fill(self.before())
        self.git("commit", "-qm", "before")
        self.shell("chezmoi apply --force ~/.local/share/agent-harness/hooks")
        before = self.installed()
        self.git("switch", "-q", "-c", "change")
        self.fill(self.now())
        self.git("commit", "-qm", "the change")
        self.git("switch", "-q", "main")
        if landing == "merge":
            self.git("merge", "-q", "--no-ff", "-m", subject, "change")
        else:
            self.git("merge", "-q", "--squash", "change")
            self.git("commit", "-qm", subject)
        landed, shown = self.git("rev-parse", "HEAD"), self.git("log", "-1", "--format=%h, parents: %p, %s")
        self.assertEqual(len(self.git("log", "-1", "--format=%p").split()), 2 if landing == "merge" else 1)
        self.git("commit", "-q", "--allow-empty", "-m", "another change\n\n* " + alone)
        self.assertEqual(self.git("log", "-1", "--format=%H", "--grep=(#%s)$" % number), self.git("rev-parse", "HEAD"))   # a looser pattern would take this one
        self.shell("chezmoi apply --force ~/.local/share/agent-harness/hooks ~/.config/systemd/user/check-files.service ~/.config/systemd/user/check-files.timer")
        after = self.installed()
        self.assertNotEqual(after["browse_only.py"], before["browse_only.py"])

        one, count = re.subn(r"( --grep='[^']*')+", lambda _: " --grep='^%s$'" % other, block)
        self.assertEqual(count, 1)
        head = self.git("rev-parse", "HEAD")
        failed = subprocess.run(["sh", "-c", one], cwd=self.home, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(failed.returncode, 0, one)
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain"), self.installed()), (head, "", after))

        self.shell(block)

        self.assertIn("This reverts commit " + landed, self.git("log", "-1", "--format=%B"))
        back = self.installed()
        self.assertEqual({n: back.get(n) for n in before}, before)
        left = sorted(set(back) - set(before))
        self.assertEqual(left, ["check_files.json", "check_files.py", "check_files_watch.py"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        look = self.shell("/usr/bin/python3 -I ~/.local/share/agent-harness/hooks/check_files_watch.py")
        self.assertIn("no longer manages this look; stopping its timer", look)
        self.assertEqual(self.shell("cat systemctl.calls"), "--user disable --now check-files.timer")
        if BEFORE:
            print("\nlanded as: %s\nwith only --grep='^%s$': exit %d, %s\n$ %s\nchanged by the change: %s\nas before %s again: all %d files of the hooks folder\nleft behind: %s\nthe next look: %s\nsystemctl was asked: %s" % (
                shown, other, failed.returncode, failed.stderr.strip(), block.strip(), ", ".join(n for n in sorted(before) if before[n] != after[n]), BEFORE[:9], len(before), ", ".join(left), look, self.shell("cat systemctl.calls")))


if __name__ == "__main__":
    unittest.main()

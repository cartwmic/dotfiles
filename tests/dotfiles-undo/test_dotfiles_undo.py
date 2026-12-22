"""dotfiles-undo (dot_local/bin/executable_dotfiles-undo): one command puts the last installed setup back, and forward again.

Real chezmoi, real git and the real run_before_ script against a scratch source and HOME. Undo and forward run with `chezmoi`, `git`, `gh`, `curl`, `claude`
and `t3` replaced by programs that fail, so a round trip that passes needed no network, no chezmoi and no AI. One prepared machine is copied for each test.
Files are compared by type, mode and hash, so a failure names a path and never shows what is in it.
"""
import hashlib
import importlib.machinery
import importlib.util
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
import gitcopy  # noqa: E402
import inproc  # noqa: E402

SCRIPT = ROOT / "dot_local/bin/executable_dotfiles-undo"
BEFORE = ROOT / "run_before_00_save_undo_copy.sh"
UPDATE = ROOT / "dot_local/bin/executable_dotfiles-update"
GIT = ["-c", "user.name=dotfiles-undo tests", "-c", "user.email=dotfiles-undo-tests@localhost"]
NOT_SETUP = (".local/state", ".cache")   # the command's own store and logs, and chezmoi's cache
OWNER = (".owner2",)   # a create_ file is the owner's once it exists, so an undo leaves it

# A setup script, as run scripts 20 and 47 are: it writes files chezmoi does not manage (a merged config, a skill link, Claude's server list).
SETUP = r"""#!/bin/sh
set -eu
mkdir -p "$HOME/.cursor" "$HOME/.claude/skills" "$HOME/.local/share/agent-harness/generated/claude" "$HOME/.config/gh-wrapper"
printf '{"server": "VERSION"}\n' > "$HOME/.cursor/mcp.json"
printf 'VERSION\n' > "$HOME/.config/gh-wrapper/policy"
printf 'VERSION\n' > "$HOME/.local/share/agent-harness/generated/claude/VERSION.json"
ln -sfn "$HOME/.local/share/agent-harness/canonical/skills/VERSION" "$HOME/.claude/skills/VERSION"
python3 - "$HOME/.claude.json" <<'PY'
import json, os, sys
data = json.load(open(sys.argv[1])) if os.path.exists(sys.argv[1]) else {"sessions": 1}
data["mcpServers"] = {"memory": {"url": "VERSION"}}
json.dump(data, open(sys.argv[1], "w"))
PY
"""
KEYS = "#!/bin/sh\nold=$(cat)\ncase \"$old\" in *key-one*) ;; *) old=key-one ;; esac\nprintf '%s\\n' \"$old\"\n"


def write(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mode:
        path.chmod(mode)


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("git"), "chezmoi and git needed")
class DotfilesUndo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """One machine at version 2, installed over version 1 by plain `chezmoi apply`s, saved beside its two known states."""
        root = Path(tempfile.mkdtemp(prefix="dotfiles-undo-"))
        cls.addClassCleanup(shutil.rmtree, root, True)
        cls.saved, cls.work = root / "saved", root / "t"
        cls.home, cls.src, cls.bin, cls.dead = (cls.work / name for name in ("home", "src", "bin", "dead"))
        cls.store = cls.home / ".local/state/dotfiles-undo"
        cls.stop = cls.home / ".local/state/dotfiles-apply/stop"
        cls.args = "--config %s --source %s --destination %s" % (cls.work / "cfg/chezmoi.yaml", cls.src, cls.home)
        cls.env = dict(os.environ, HOME=str(cls.home), PATH="%s:%s" % (cls.bin, os.environ["PATH"]), CALLS=str(cls.work / "calls"),
                       DOTFILES_UNDO_CHEZMOI_ARGS=cls.args, DOTFILES_UPDATE_CHEZMOI_ARGS=cls.args)
        for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            cls.env.pop(name, None)
        fails = "#!/bin/sh\necho \"NAME $*\" >> \"$CALLS\"\nexit 1\n"
        for name in ("chezmoi", "git", "gh", "curl", "claude", "npm", "op"):
            write(cls.dead / name, fails.replace("NAME", name), 0o755)
        write(cls.bin / "t3", fails.replace("NAME", "t3"), 0o755)
        write(cls.bin / "systemctl", "#!/bin/sh\necho \"systemctl $*\" >> \"$CALLS\"\n", 0o755)
        write(cls.work / "cfg/chezmoi.yaml", "data:\n  profile: personal\n")
        cls.home.mkdir(parents=True)
        cls.version_one()
        cls.v1 = cls.commit("Version one")
        cls.apply()
        cls.one = cls.picture()
        cls.version_two()
        cls.v2 = cls.commit("Version two")
        cls.apply()
        cls.two = cls.picture()
        gitcopy.copytree(cls.work, cls.saved)

    @classmethod
    def version_one(cls):
        src = cls.src
        write(src / "dot_local/bin/executable_dotfiles-undo", SCRIPT.read_text())
        write(src / BEFORE.name, BEFORE.read_text())
        for name in ("dot_changed", "dot_dropped", "symlink_dot_link", "create_dot_owner", "dot_config/systemd/user/a.service"):
            write(src / name, "one\n")
        write(src / "dot_mode", "same\n")
        write(src / "modify_dot_settings", "#!/bin/sh\ncat > /dev/null\necho one\n")
        write(src / "private_dot_ssh/modify_private_authorized_keys", KEYS)
        write(src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "one"))
        for name in ("one", "two"):
            write(src / "dot_local/share/agent-harness/canonical/skills" / name / "SKILL.md", name + "\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)

    @classmethod
    def version_two(cls):
        src = cls.src
        for name in ("dot_changed", "symlink_dot_link", "create_dot_owner2", "dot_new/dir/file", "dot_config/systemd/user/a.service"):
            write(src / name, "two\n")
        (src / "dot_mode").rename(src / "private_executable_dot_mode")
        (src / "dot_dropped").unlink()
        write(src / ".chezmoiremove", ".dropped\n")
        write(src / "modify_dot_settings", "#!/bin/sh\ncat > /dev/null\necho two\n")
        write(src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "two"))

    @classmethod
    def commit(cls, message):
        subprocess.run(["git", "-C", str(cls.src), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(cls.src), *GIT, "commit", "-qm", message], check=True)
        return subprocess.run(["git", "-C", str(cls.src), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    @classmethod
    def apply(cls, *args):
        done = subprocess.run(["chezmoi", "--no-tty", *cls.args.split(), "apply", "--force", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=cls.env, timeout=120)
        assert done.returncode == 0, done.stderr
        return done.stdout + done.stderr

    @classmethod
    def picture(cls):
        """{path: (type, mode, hash or link target)} of the home, without the command's own store. Claude's own file counts by its server list only."""
        seen = {}
        for folder, dirs, files in os.walk(cls.home):
            for name in dirs + files:
                path = Path(folder) / name
                rel = str(path.relative_to(cls.home))
                if rel.startswith(NOT_SETUP):
                    continue
                if path.is_symlink():
                    seen[rel] = ("link", 0, os.readlink(path))
                elif path.is_dir():
                    seen[rel] = ("dir", path.stat().st_mode & 0o777, "")
                else:
                    data = path.read_bytes()
                    if rel == ".claude.json":
                        data = json.dumps(json.loads(data).get("mcpServers")).encode()
                    seen[rel] = ("file", path.stat().st_mode & 0o777, hashlib.sha256(data).hexdigest())
        return seen

    def setUp(self):
        shutil.rmtree(self.work, ignore_errors=True)
        gitcopy.copytree(self.saved, self.work)

    def undo(self, *args, real=False, **env):
        """The command with no network, no chezmoi and no AI: the programs that would give it one fail."""
        env = dict(self.env, PATH="%s:%s" % (self.dead, self.env["PATH"]), **env)
        if real:
            return subprocess.run([sys.executable, str(SCRIPT), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=120)
        return inproc.run_script(SCRIPT, *args, env=env, isolated=False)

    def ok(self, *args, **env):
        done = self.undo(*args, **env)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        return done.stdout

    def log(self):
        return [json.loads(line) for line in (self.store / "log.jsonl").read_text().splitlines()]

    def same(self, want, but=OWNER):
        got = self.picture()
        self.assertEqual([], sorted(p for p in set(want) | set(got) if want.get(p) != got.get(p) and p not in but))

    def test_undo_then_forward_puts_every_path_back_with_no_network(self):
        said = self.ok(real=True)
        self.same(self.one)
        self.assertIn("compared", said)
        self.ok("--forward", real=True)
        self.same(self.two, but=())
        undone, forward = self.log()[-2:]
        self.assertEqual(("undo", "restored", self.v2, self.v1), (undone["action"], undone["outcome"], undone["left"], undone["restored"]))
        self.assertEqual(("forward", "restored", self.v1, self.v2), (forward["action"], forward["outcome"], forward["left"], forward["restored"]))
        for row in (undone, forward):
            self.assertGreater(row["compared"], row["changed"])
            self.assertEqual(0, row["mismatched"])
            self.assertIn("~/.changed", row["paths"])


if __name__ == "__main__":
    unittest.main()

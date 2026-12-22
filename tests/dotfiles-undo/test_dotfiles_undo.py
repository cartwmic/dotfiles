"""dotfiles-undo (dot_local/bin/executable_dotfiles-undo): one command puts the last installed setup back, and forward again.

Real chezmoi, real git, the real save scripts and the real dotfiles-update against a scratch source and HOME. An undo runs with `chezmoi`, `gh`, `curl`, `claude`,
`npm` and `op` replaced by programs that fail, so a round trip that passes needed no network, no chezmoi and no AI. One prepared machine is copied for each
test. Files are compared by type, mode and hash, so a failure names a path and never shows what is in it.
"""
import fcntl
import hashlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import gitcopy  # noqa: E402
import scratch_home  # noqa: E402

SCRIPT = ROOT / "dot_local/bin/executable_dotfiles-undo"
BEFORE = ROOT / "run_onchange_before_00_save_undo_copy.sh.tmpl"
AFTER = ROOT / "run_onchange_after_99_undo_installed.sh.tmpl"
UPDATE = ROOT / "dot_local/bin/executable_dotfiles-update.tmpl"
GIT = ["-c", "user.name=dotfiles-undo tests", "-c", "user.email=dotfiles-undo-tests@localhost"]
NOT_SETUP = (".local/state", ".cache")   # the command's own store and logs, and chezmoi's cache
KEYS = ".ssh/authorized_keys"
GENERATED = ".local/share/agent-harness/generated/claude/"
STAYS = [GENERATED + "two.json", ".new", ".new/dir", ".owner2"]   # what version two brought and an undo leaves: a file only a script knows, folders, a create_ file

# A setup script, as run scripts 20 and 47 are: it writes files chezmoi does not manage (a merged config, skill links, Claude's server list).
SETUP = r"""#!/bin/sh
set -eu
mkdir -p "$HOME/.cursor" "$HOME/.claude/skills" "$HOME/.local/share/agent-harness/generated/claude" "$HOME/.config/gh-wrapper"
printf '{"server": "VERSION"}\n' > "$HOME/.cursor/mcp.json"
chmod 600 "$HOME/.cursor/mcp.json"
printf 'VERSION\n' > "$HOME/.config/gh-wrapper/policy"
printf 'VERSION\n' > "$HOME/.local/share/agent-harness/generated/claude/VERSION.json"
for name in VERSION both; do ln -sfn "$HOME/.local/share/agent-harness/canonical/skills/$name" "$HOME/.claude/skills/$name"; done
python3 - "$HOME/.claude.json" <<'PY'
import json, os, sys
data = json.load(open(sys.argv[1])) if os.path.exists(sys.argv[1]) else {"sessions": 1}
data["mcpServers"] = {"memory": {"url": "VERSION"}}
json.dump(data, open(sys.argv[1], "w"))
PY
"""
# As the real one: the owner's keys stay, and a key the source names is added.
KEYS_SCRIPT = "#!/bin/sh\nold=$(cat)\ncase \"$old\" in *key-one*) ;; *) old=key-one ;; esac\nprintf '%s\\n' \"$old\"\n"
# Runs the command and does something at its Nth write (0: before it starts, -1: at each one). Every file, link, record and copy gets its place by os.replace or os.rename.
AT_WRITE = """
import errno, os, runpy, shutil, sys
number, action, script = int(sys.argv[1]), sys.argv[2], sys.argv[3]
seen, home = [0], os.environ["HOME"]
def wrap(name):
    real = getattr(os, name)
    def call(*args, **options):
        seen[0] += 1
        if seen[0] == number or number < 0:
            exec(action, {**globals(), "args": args, "name": name})
        return real(*args, **options)
    setattr(os, name, call)
wrap("replace"), wrap("rename")
if not number:
    exec(action)
sys.argv = sys.argv[3:]
runpy.run_path(script, run_name="__main__")
"""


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
        cls.home, cls.src, cls.dead = (cls.work / name for name in ("home", "src", "dead"))
        cls.store = cls.home / ".local/state/dotfiles-undo"
        cls.stop = cls.home / ".local/state/dotfiles-apply/stop"
        cls.db = cls.work / "cfg/chezmoistate.boltdb"
        cls.args = "--config %s --source %s --destination %s" % (cls.work / "cfg/chezmoi.yaml", cls.src, cls.home)
        cls.env = dict(scratch_home.folders(cls.work), GIT_CONFIG_NOSYSTEM="1", LANG="C.UTF-8", PATH=os.environ["PATH"], CALLS=str(cls.work / "calls"), DOTFILES_UNDO_CHEZMOI_ARGS=cls.args, DOTFILES_UPDATE_CHEZMOI_ARGS=cls.args)
        for name in ("chezmoi", "gh", "curl", "claude", "npm", "op", "t3", "systemctl"):
            write(cls.dead / name, "#!/bin/sh\necho \"%s $*\" >> \"$CALLS\"\nexit 1\n" % name, 0o755)
        write(cls.work / "cfg/chezmoi.yaml", "data:\n  profile: personal\n")
        write(cls.home / ".t3/userdata/state.sqlite", "T3's own database\n")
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
        for script in (BEFORE, AFTER):
            write(src / script.name, script.read_text())
        for name in ("dot_changed", "dot_dropped", "symlink_dot_link", "create_dot_owner", "dot_config/systemd/user/a.service", "dot_claude/settings.json", "executable_dot_tool",
                     "dot_t3/userdata/private_settings.json"):
            write(src / name, "one\n")
        write(src / "dot_mode", "same\n")
        write(src / "modify_dot_settings", "#!/bin/sh\ncat > /dev/null\necho one\n")
        write(src / "private_dot_ssh/modify_private_authorized_keys", KEYS_SCRIPT)
        write(src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "one"))
        for name in ("one", "two", "both"):
            write(src / "dot_local/share/agent-harness/canonical/skills" / name / "SKILL.md", name + "\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True, env=cls.env)

    @classmethod
    def version_two(cls):
        src = cls.src
        for name in ("dot_changed", "symlink_dot_link", "create_dot_owner2", "dot_new/dir/file", "dot_config/systemd/user/a.service", "dot_claude/settings.json", "executable_dot_tool",
                     "dot_t3/userdata/private_settings.json"):
            write(src / name, "two\n")
        (src / "dot_mode").rename(src / "private_executable_dot_mode")
        (src / "dot_dropped").unlink()
        write(src / ".chezmoiremove", ".dropped\n")
        write(src / "modify_dot_settings", "#!/bin/sh\ncat > /dev/null\necho two\n")
        write(src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "two"))

    @classmethod
    def commit(cls, message):
        subprocess.run(["git", "-C", str(cls.src), "add", "-A"], check=True, env=cls.env)
        subprocess.run(["git", "-C", str(cls.src), *GIT, "commit", "-qm", message, "--allow-empty-message"], check=True, env=cls.env)
        return subprocess.run(["git", "-C", str(cls.src), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=cls.env).stdout.strip()

    @classmethod
    def apply(cls, *args, code=0):
        done = subprocess.run(["chezmoi", "--no-tty", *cls.args.split(), "apply", "--force", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=cls.env, timeout=120)
        assert done.returncode == code, done.stdout + done.stderr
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
                elif not path.is_file():
                    seen[rel] = ("other", 0, "")
                else:
                    data = path.read_bytes()
                    if rel == ".claude.json" and data != b"{broken":
                        data = json.dumps(json.loads(data).get("mcpServers")).encode()
                    seen[rel] = ("file", path.stat().st_mode & 0o777, hashlib.sha256(data).hexdigest())
        return seen

    def setUp(self):
        shutil.rmtree(self.work, ignore_errors=True)
        gitcopy.copytree(self.saved, self.work)

    def run_undo(self, *args, before=(), **env):
        done = subprocess.run([sys.executable, *before, str(SCRIPT), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=dict(self.env, **env), timeout=120)
        if os.environ.get("UNDO_CASES"):   # for a list of what each case's commands said
            with open(os.environ["UNDO_CASES"], "a") as handle:
                handle.write(json.dumps([self.id().split(".")[-1], list(args), done.returncode, (done.stdout + done.stderr).replace(str(self.home), "~")]) + "\n")
        return done

    def undo(self, *args, **options):
        """The command with no network, no chezmoi and no AI: the programs that would give it one fail."""
        return self.run_undo(*args, **{"PATH": "%s:%s" % (self.dead, self.env["PATH"]), **options})

    def at_write(self, number, action, *args):
        """An undo that does `action` (Python) at its Nth write."""
        return self.undo(*args, before=("-c", AT_WRITE, str(number), action))

    def ok(self, *args, **options):
        done = self.undo(*args, **options)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual((0, {}), (self.log()[-1]["mismatched"], self.log()[-1]["not_restored"]))
        return done.stdout

    def refused(self, outcome, *args, code=1, **options):
        """A refused run changes nothing outside the store, makes no copy, and is logged. Returns what it said."""
        before = self.picture(), self.copies(), self.record()
        done = self.undo(*args, **options)
        self.assertEqual((code, outcome), (done.returncode, self.log()[-1]["outcome"]), done.stdout + done.stderr)
        self.assertEqual(before, (self.picture(), self.copies(), self.record()))
        return done.stderr

    def part(self, paths, *args):
        """An undo that puts all but `paths` back: exit 1, each named with its reason, and the record stays "not finished". Returns the reasons."""
        done = self.undo(*args)
        row = self.log()[-1]
        self.assertEqual((1, "not-restored", set(paths)), (done.returncode, row["outcome"], {path.removeprefix("~/") for path in row["not_restored"]}), done.stdout + done.stderr)
        self.assertFalse(self.record()["finished"])
        for path, why in row["not_restored"].items():
            self.assertIn("  %s: %s\n" % (path, why), done.stderr)
        return row["not_restored"]

    def forward(self):
        """The command that the last undo printed."""
        return self.ok("--to", self.log()[-1]["copy"])

    def save(self, *args, code=0, **options):
        """`save` with the real chezmoi and git."""
        done = self.run_undo("save", *args, **options)
        self.assertEqual(code, done.returncode, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def third(self, setup=None):
        write(self.src / "dot_changed", "three\n")
        if setup:
            write(self.src / "run_onchange_after_20_setup.sh", setup)
        return self.commit("Version three")

    def fourth(self):
        write(self.src / "dot_changed", "four\n")
        write(self.src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "two") + "# four\n")
        return self.commit("Version four")

    def failed_install(self):
        """Version three, whose setup script writes its files and then fails."""
        version = self.third(SETUP.replace("VERSION", "three") + "exit 1\n")
        self.apply(code=1)
        return version

    def update(self, *args, code=0, **env):
        done = subprocess.run([sys.executable, str(UPDATE), "--no-pull", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=dict(self.env, **env), timeout=120)
        self.assertEqual(code, done.returncode, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def held_update(self):
        """An update by hand to version three that stops part-way, because the owner edited a file it also changes. Returns what was there before."""
        write(self.home / ".claude/settings.json", "edited\n")
        before = self.picture()
        write(self.src / "dot_claude/settings.json", "three\n")
        self.third()
        self.update(code=3)
        return before

    def log(self):
        return [json.loads(line) for line in (self.store / "log.jsonl").read_text().splitlines()]

    def record(self):
        return json.loads((self.store / "installed.json").read_text())

    def copies(self):
        return sorted(p.name for p in (self.store / "saved").iterdir())

    def info(self, name):
        return json.loads((self.store / "saved" / name / "info.json").read_text())

    def in_copy(self, rel, copy=None, part="files"):
        return self.store / "saved" / (copy or self.log()[-1]["copy"]) / part / rel

    def same(self, want, but=()):
        got = self.picture()
        self.assertEqual([], sorted(p for p in set(want) | set(got) if want.get(p) != got.get(p) and p not in but))

    def left(self):
        return {path.removeprefix("~/"): why for path, why in self.log()[-1]["left_alone"].items()}

    def link_away(self, path):
        """Put a link to a folder of the owner's where a folder is, with files of the same names in it. Returns a check that nothing there changed."""
        mine = self.home / "mine"
        path.rename(self.home / "was")
        for name in ("policy", "a.service", "file", "dir/file", "chezmoistate.boltdb", "systemd/user/a.service", "gh-wrapper/policy"):
            write(mine / name, "mine\n")
        path.symlink_to(mine)

        def look():
            return {str(p.relative_to(mine)): (p.lstat().st_mtime_ns, p.lstat().st_mode) for p in mine.rglob("*")}
        before = look()
        return lambda: self.assertEqual((before, True), (look(), path.is_symlink()))

    # --- back and forward -----------------------------------------------------------------------------------------------------------------------

    def test_undo_then_forward_puts_every_path_back_with_no_network(self):
        said = self.ok()
        self.same(self.one, but=STAYS)
        self.assertEqual(set(STAYS), set(self.left()))
        self.forward()
        self.same(self.two)
        undone, forward = self.log()[-2:]
        self.assertEqual(("undo", "restored", self.v2, self.v1, self.v1), tuple(undone[key] for key in ("action", "outcome", "left", "target", "restored")))
        self.assertEqual(("undo", "restored", self.v1, self.v2, self.v2), tuple(forward[key] for key in ("action", "outcome", "left", "target", "restored")))
        for row in (undone, forward):
            self.assertGreater(row["compared"], row["changed"])
            self.assertEqual((0, row["changed"]), (row["mismatched"], len(row["paths"])))
            for path in ("~/.changed", "~/.cursor/mcp.json", "~/.claude.json", "~/.claude/skills/two", "~/.t3/userdata/settings.json"):
                self.assertIn(path, row["paths"])
        for path in undone["paths"]:   # each changed path is on the screen too, not only in the log
            self.assertRegex(said, r"(?m)^  (put back|moved out): %s$" % path.replace(".", r"\."))
        self.assertIn("  moved out: ~/.new/dir/file\n", said)
        self.assertEqual("two\n", self.in_copy(".new/dir/file", undone["copy"], "moved").read_text())
        self.assertFalse((self.work / "calls").exists(), "it called a program that needs the network or an AI")

    def test_two_steps_back_and_a_named_version(self):
        three = self.third()
        self.apply()
        at_three = self.picture()
        self.ok()
        newest = self.log()[-1]["copy"]
        self.same(self.two)
        self.assertTrue(self.stop.exists())
        self.ok()
        self.same(self.one, but=STAYS)
        self.assertIn("no older version that finished installing is saved", self.refused("no-copy"))
        self.ok("--to", self.v2[:10])
        self.same(self.two)
        self.assertTrue(self.stop.exists(), "a newer version is still ahead")
        self.ok("--to", newest)
        self.same(at_three)
        self.assertFalse(self.stop.exists())
        self.assertEqual(three, self.record()["version"])
        self.ok()   # and plain undo still goes one step from here
        self.same(self.two)
        self.ok()
        self.forward()   # to the copy that the undo of version two made: a later one than the copy of version three that the undo before it made
        self.same(self.two)
        self.ok()
        self.same(self.one, but=STAYS)

    def test_the_setup_installs_again_after_an_undo(self):
        """chezmoi's own state went back too: a plain apply finds the new version pending and runs its setup script again."""
        self.ok()
        self.stop.unlink()
        self.apply()
        self.same(self.two)
        self.assertEqual((self.v2, True), (self.record()["version"], self.record()["finished"]))
        self.ok()
        self.same(self.one, but=STAYS)

    def test_a_dry_run_changes_nothing_and_says_what_it_would(self):
        before = self.picture(), self.record(), self.copies()
        said = self.ok("--dry-run")
        self.assertIn("  put back: ~/.dropped\n", said)
        self.assertIn("  moved out: ~/.new/dir/file\n", said)
        self.assertIn("would be changed", said)
        self.assertEqual((*before, False), (self.picture(), self.record(), self.copies(), self.stop.exists()))
        self.assertEqual(("dry-run", True), (self.log()[-1]["outcome"], self.log()[-1]["dry_run"]))

    def test_the_first_install_on_a_new_machine_is_not_something_to_undo(self):
        for folder in (self.home, self.work / "cfg"):
            shutil.rmtree(folder)
        write(self.work / "cfg/chezmoi.yaml", "data:\n  profile: personal\n")
        self.home.mkdir()
        self.assertEqual(1, self.undo().returncode)
        self.assertIn("nothing has been saved yet", self.log()[-1]["reason"])
        self.apply()
        first = self.picture()
        self.refused("no-copy")
        self.third()
        self.apply()
        self.ok()
        self.same(first)

    def test_the_first_copy_is_never_taken_as_finished(self):
        """The record is gone, or the command was just brought: nothing says that what is in place finished installing."""
        (self.store / "installed.json").unlink()
        self.save("--from", self.v2)
        info = self.info(self.copies()[-1])
        self.assertEqual((self.v2, False), (info["version"], info["finished"]))

    def test_the_command_in_a_copy_works_when_the_installed_one_is_gone(self):
        self.ok()
        copy = self.log()[-1]["copy"]
        (self.home / ".local/bin/dotfiles-undo").unlink()
        done = subprocess.run([sys.executable, str(self.in_copy(".local/bin/dotfiles-undo", copy)), "--to", copy], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, done.returncode, done.stderr)
        self.same(self.two)

    # --- which version it goes to -----------------------------------------------------------------------------------------------------------------

    def test_a_failed_install_is_not_undone_by_guess_and_a_later_undo_goes_past_it(self):
        self.failed_install()
        said = self.refused("unfinished")
        self.assertIn("the last install or undo did not finish", said)
        self.assertIn(self.v2[:12] + "  Version two\n", said)
        self.ok("--to", self.v2[:12])
        self.same(self.two, but=[GENERATED + "three.json"])
        self.assertEqual({GENERATED + "three.json"}, set(self.left()))
        self.stop.unlink()
        self.apply(code=1)
        self.fourth()
        self.apply()
        said = self.ok()
        self.assertIn("passed over", said)
        self.same(self.two, but=[GENERATED + "three.json"])

    def test_a_half_done_update_by_hand_is_refused_and_every_file_can_come_back(self):
        (self.src / "dot_mode2").write_text("x\n")
        (self.src / ".chezmoiremove").write_text(".dropped\n.mode2\n.tool\n")   # the half that ran took a file away as well
        (self.src / "dot_mode2").unlink()
        (self.src / "executable_dot_tool").unlink()
        before = self.held_update()
        self.assertFalse((self.home / ".tool").exists())
        self.assertIn("did not finish", self.refused("unfinished"))
        self.ok("--to", self.v2[:12])
        self.same(before)

    def test_a_version_installed_over_a_half_done_one_never_gives_a_mix(self):
        before = self.held_update()
        self.fourth()
        self.apply()
        half = self.info(self.copies()[-1])
        self.assertEqual(("Version three", False), (half["subject"], half["finished"]))
        self.ok()
        self.same(before)
        self.assertEqual(self.v2, self.log()[-1]["restored"])

    def test_every_way_to_install_by_hand_that_runs_the_scripts_keeps_a_copy_first(self):
        for name, install in (("dotfiles-update", self.update), ("chezmoi apply", self.apply), ("chezmoi init", lambda: self.apply("--init"))):
            with self.subTest(name):
                self.setUp()
                self.third()
                count = len(self.copies())
                install()
                self.assertEqual((count + 1, "three\n"), (len(self.copies()), (self.home / ".changed").read_text()))
                self.assertTrue(self.record()["finished"])
                self.ok()
                self.same(self.two)

    def test_an_apply_from_another_checkout_is_recorded_as_that_ones_version(self):
        other = self.work / "other checkout"   # as from a worktree: the usual source stays at version two
        gitcopy.copytree(self.src, other)
        write(other / "dot_changed", "three\n")
        subprocess.run(["git", "-C", str(other), *GIT, "commit", "-qam", "Version three"], check=True, env=self.env)
        env = {key: value for key, value in self.env.items() if key != "DOTFILES_UNDO_CHEZMOI_ARGS"}
        done = subprocess.run(["chezmoi", "--no-tty", "--config", str(self.work / "cfg/chezmoi.yaml"), "--source", str(other), "--destination", str(self.home), "apply", "--force"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        record = self.record()
        self.assertEqual(("Version three", True, str(other)), (record["subject"], record["finished"], record["source"]))
        self.assertEqual((self.v2, True), (self.info(self.copies()[-1])["version"], self.info(self.copies()[-1])["finished"]))
        self.ok()
        self.same(self.two)

    def test_an_apply_to_another_folder_than_the_home_is_not_recorded(self):
        self.third()
        before, there = (self.record(), self.copies(), self.picture()), self.work / "elsewhere"
        there.mkdir()
        self.apply("--destination", str(there), "--persistent-state", str(self.work / "other.boltdb"))
        self.assertEqual("three\n", (there / ".changed").read_text())
        self.same({**before[2], **{rel: at for rel, at in self.picture().items() if rel.startswith((".cursor", ".claude", ".config/gh-wrapper", GENERATED))}})   # its setup script writes to $HOME
        self.assertEqual(before[:2], (self.record(), self.copies()))

    def test_an_apply_of_one_path_saves_nothing_and_no_later_copy_is_called_by_the_old_versions_name(self):
        """Stated limit: such an apply runs no script. The undo then says so, and the copy that the next install makes is not taken for a good version two."""
        write(self.home / ".extra", "mine\n")
        write(self.src / "dot_extra", "three\n")
        self.third()
        self.apply(str(self.home / ".changed"), str(self.home / ".extra"))
        self.assertIn("the dotfiles source is not at the version recorded here", self.refused("unfinished"))
        self.ok("--to", self.v1)
        mixed = self.log()[-1]["copy"]
        self.assertFalse(self.info(mixed)["finished"], "what was there was not known to be version two, or three")
        self.ok("--to", mixed)
        self.stop.unlink()
        self.apply()
        self.assertFalse(self.info(self.copies()[-1])["finished"])
        self.ok()   # past it, to the last version that finished with a copy
        self.same(self.one, but=[*STAYS, ".extra"])
        self.assertIn("no copy says what was there then", self.left()[".extra"])   # and version three's file is not put there as if version one had it
        self.assertEqual("three\n", (self.home / ".extra").read_text())

    def test_a_file_of_the_owners_that_a_later_version_took_over_comes_back(self):
        write(self.home / ".extra", "mine\n")
        write(self.src / "dot_extra", "three\n")
        self.third()
        self.apply()
        self.ok("--to", self.v1[:12])
        self.assertEqual("mine\n", (self.home / ".extra").read_text())
        self.same({**self.one, ".extra": self.picture()[".extra"]}, but=STAYS)

    def test_a_version_put_in_while_no_copy_could_be_made_is_not_called_the_one_before(self):
        self.third()
        saved = self.store / "saved"
        saved.rename(self.home / "aside")
        saved.write_text("in the way\n")
        said = self.apply()   # a container starts this way, so a whole `chezmoi apply` goes on
        self.assertIn("ERROR: no copy of the present setup was kept", said)
        saved.unlink()
        (self.home / "aside").rename(saved)
        self.assertIn("something may have been installed with no copy made", self.refused("unfinished"))
        self.fourth()
        self.apply()
        info = self.info(self.copies()[-1])
        self.assertEqual(("unknown", False), (info["version"], info["finished"]))

    def test_an_install_with_no_copy_is_never_marked_as_finished(self):
        self.third()
        self.assertIn("no copy was saved before this version was installed", self.save("--applied", code=1))
        self.assertFalse(self.record()["finished"])

    def test_a_version_applied_with_keep_going_is_not_marked_as_finished(self):
        self.third(SETUP.replace("VERSION", "three") + "exit 1\n")
        self.assertIn("--keep-going: a failed script cannot be seen from here", self.apply("--keep-going", code=1))
        self.assertFalse(self.record()["finished"])

    def test_an_update_by_hand_is_finished_only_when_nothing_was_held_back(self):
        self.held_update()
        self.assertFalse(self.record()["finished"])
        self.update("--keep-local", str(self.home / ".claude/settings.json"))
        self.assertFalse(self.record()["finished"], "a file the version has was kept back")
        self.update("--take-source", str(self.home / ".claude/settings.json"))
        self.assertTrue(self.record()["finished"])
        self.update()   # a second run at the same commit, with nothing to do
        self.assertTrue(self.record()["finished"])
        self.assertEqual(self.v2, self.info([name for name in self.copies() if self.info(name)["finished"]][-1])["version"])

    def test_a_failed_script_leaves_an_update_by_hand_unfinished_until_it_ran_again_and_worked(self):
        self.third('#!/bin/sh\necho x >> "$HOME/ran"\n[ -e "$HOME/works" ]\n')
        self.update(code=1)
        self.assertFalse(self.record()["finished"])
        self.update(code=1)   # chezmoi did not note the failed one as done
        self.assertEqual(("x\nx\n", False), ((self.home / "ran").read_text(), self.record()["finished"]))
        (self.home / "works").touch()
        self.update()
        self.assertEqual(("x\nx\nx\n", True), ((self.home / "ran").read_text(), self.record()["finished"]))

    def test_an_update_by_hand_cut_off_between_two_scripts_stays_unfinished_until_the_rest_ran(self):
        cut = '#!/bin/sh\n[ -e "$HOME/cut" ] || { touch "$HOME/cut"; kill -9 "$(ps -o ppid= -p "$PPID" | tr -d " ")"; }\n'
        write(self.src / "run_onchange_after_30_next.sh", '#!/bin/sh\necho x >> "$HOME/next"\n')
        self.third(cut)
        self.update(code=-9)
        self.assertEqual((False, False), ((self.home / "next").exists(), self.record()["finished"]))
        self.assertIn("did not finish", self.refused("unfinished"))
        self.update()
        self.assertEqual(("x\n", True), ((self.home / "next").read_text(), self.record()["finished"]))

    def test_an_update_by_hand_that_leaves_a_file_pending_is_not_finished(self):
        """A setup script changes a file that chezmoi manages: what is there is not what the version says."""
        self.third('#!/bin/sh\necho bad > "$HOME/.tool"\n')
        self.update()
        self.assertFalse(self.record()["finished"])

    def test_to_takes_no_guess(self):
        for given in ("2", ""):
            self.assertIn("more than one of these copies", self.refused("unclear", "--to", given))
        self.assertIn("no saved version is called nothing-like-it", self.refused("no-copy", "--to", "nothing-like-it"))
        self.assertIn("no saved version is called nothing-like-it", self.refused("no-copy", "--dry-run", "--to", "nothing-like-it"))
        self.ok()
        self.forward()
        self.ok("--to", self.v1)   # a save's copy and an undo's: the save's is the good one
        self.same(self.one, but=STAYS)
        self.assertIn("more than one of these copies", self.refused("unclear", "--to", self.v2))   # two copies of version two, both made by an undo
        self.ok("--to", [name for name in self.copies() if self.info(name)["version"] == self.v2][0])
        self.same(self.two)

    def test_a_commit_with_no_subject_is_fine(self):
        write(self.src / "dot_changed", "three\n")
        self.commit("")
        self.apply()
        self.ok()
        self.same(self.two)

    # --- the owner's own data -------------------------------------------------------------------------------------------------------------------

    def test_what_the_owner_changed_before_the_undo_is_replaced_and_in_the_copy(self):
        for name in (".changed", ".dropped", ".gitconfig", ".config/gh-wrapper/policy"):
            write(self.home / name, "mine\n")
        os.link(self.home / ".changed", self.home / "other-name")
        self.ok()
        self.same(self.one, but=[*STAYS, ".gitconfig", "other-name"])
        for name in (".changed", ".dropped", ".config/gh-wrapper/policy"):
            self.assertEqual("mine\n", self.in_copy(name).read_text())
        self.assertEqual(["mine\n"] * 2, [(self.home / name).read_text() for name in (".gitconfig", "other-name")])
        self.assertIn(".gitconfig", self.left())
        mine = self.picture()
        self.forward()
        self.assertEqual("mine\n", (self.home / ".changed").read_text())
        self.assertNotEqual(mine, self.picture())

    def test_a_shared_settings_file_goes_back_whole_and_is_named(self):
        write(self.home / ".gitconfig", "old\n")
        self.third()
        self.apply()
        write(self.home / ".gitconfig", "old\nand mine\n")
        self.assertIn("  put back: ~/.gitconfig\n", self.ok())
        self.assertEqual(("old\n", "old\nand mine\n"), ((self.home / ".gitconfig").read_text(), self.in_copy(".gitconfig").read_text()))

    def test_a_file_that_changes_while_the_undo_runs_is_left_and_named(self):
        done = self.at_write(4, 'open(home + "/.changed", "w").write("just now\\n")')
        self.assertEqual((1, {"~/.changed": "it changed while this ran"}), (done.returncode, self.log()[-1]["not_restored"]), done.stderr)
        self.assertEqual("just now\n", (self.home / ".changed").read_text())
        self.same(self.one, but=[*STAYS, ".changed"])
        self.assertFalse(self.record()["finished"])

    def test_the_owners_files_in_and_around_new_folders_stay(self):
        write(self.home / ".new/dir/mine", "mine\n")
        (self.home / ".new/dir/empty").mkdir()
        os.symlink("/somewhere", self.home / ".new/dir/link")
        for name in ("..changed.dotfiles-undo", ".dotfiles-undo-1", ".t3/userdata/state.sqlite-wal", ".config/gh-wrapper/mine", GENERATED + "mine", ".local/share/gh-wrapper/mine", ".claude/skills/own/SKILL.md"):
            write(self.home / name, "mine\n")
        os.symlink("/somewhere/mine", self.home / ".claude/skills/mine")
        kept = {rel: at for rel, at in self.picture().items() if rel not in self.two}
        for step in (self.ok, self.forward):
            step()
            self.assertEqual(kept, {rel: self.picture().get(rel) for rel in kept})
        self.same({**self.two, **kept})

    def test_the_owners_files_in_the_folders_of_a_script_stay_after_later_and_failed_installs(self):
        mine = (GENERATED + "mine", ".local/share/gh-wrapper/mine")
        for name in mine:
            write(self.home / name, "mine\n")
        self.failed_install()
        write(self.home / GENERATED / "later", "mine\n")
        self.ok("--to", self.v1)
        self.ok("--to", self.v2)
        self.assertEqual(["mine\n"] * 3, [(self.home / name).read_text() for name in (*mine, GENERATED + "later")])

    def test_create_files_are_the_owners_once_they_exist(self):
        for name in (".owner", ".owner2"):
            write(self.home / name, "mine\n")
        self.ok()
        self.assertEqual("mine\n", (self.home / ".owner").read_text())
        self.assertIn("it is yours once it exists", self.left()[".owner"])
        (self.home / ".owner").unlink()
        self.forward()
        self.assertEqual("mine\n", (self.home / ".owner").read_text(), "it was missing, so it comes back as it was saved")

    def test_a_create_file_stays_the_owners_when_a_version_drops_it_or_makes_it_a_normal_one(self):
        write(self.home / ".owner", "mine\n")
        write(self.home / ".owner2", "mine too\n")
        (self.src / "create_dot_owner").unlink()
        (self.src / "create_dot_owner2").rename(self.src / "dot_owner2")
        self.third()
        self.apply()
        self.ok()
        self.assertEqual(["mine\n", "mine too\n"], [(self.home / name).read_text() for name in (".owner", ".owner2")])

    def test_authorized_keys_are_left_alone_and_named_in_every_case(self):
        keys = self.home / KEYS
        for text in ("key-one\nkey-new\n", None):
            with self.subTest(text):
                self.setUp()
                keys.unlink()
                if text:
                    write(keys, text, 0o600)
                self.ok()
                self.assertIn(KEYS, self.left())
                self.assertEqual(text, keys.read_text() if keys.exists() else None)
        self.setUp()
        self.ok()
        self.assertNotIn(KEYS, self.left(), "the same keys are not named")

    def test_only_the_server_list_of_claudes_own_file_goes_back(self):
        claude = self.home / ".claude.json"
        claude.write_text(json.dumps({**json.loads(claude.read_text()), "sessions": 2}))
        during = 'import json; p = home + "/.claude.json"; d = json.load(open(p)); d["sessions"] = 7; json.dump(d, open(p, "w"))'
        done = self.at_write(4, during)   # a session writes its data while the undo runs
        self.assertEqual(0, done.returncode, done.stderr)
        after = json.loads(claude.read_text())
        self.assertEqual((7, "one"), (after["sessions"], after["mcpServers"]["memory"]["url"]))
        self.assertEqual({"memory": {"url": "two"}}, json.loads(self.in_copy(".claude.json").read_text()), "the copy has the server list and nothing else of it")

    def test_a_claude_file_that_cannot_be_read_is_named_and_the_rest_comes_back(self):
        write(self.home / ".claude.json", "{broken")
        self.part([".claude.json"])
        self.assertEqual("{broken", (self.home / ".claude.json").read_text())
        self.same(self.one, but=[*STAYS, ".claude.json"])

    def test_tokens_are_named_by_file_and_never_shown(self):
        old, new = "made-up-token-7f3a", "made-up-token-91bc"
        write(self.home / ".cursor/mcp.json", old + "\n", 0o600)
        self.third()
        self.apply()
        write(self.home / ".cursor/mcp.json", new + "\n", 0o600)
        done = self.undo()
        self.assertEqual((0, old + "\n"), (done.returncode, (self.home / ".cursor/mcp.json").read_text()))
        self.assertEqual(["~/.cursor/mcp.json"], self.log()[-1]["tokens"])
        self.ok("--to", self.v1)
        self.assertIn("~/.claude/settings.json", self.log()[-1]["tokens"], "others can read it by its mode, and the owner can still keep a token there")
        self.assertRegex(done.stdout, r"can hold a token, and an old copy can bring back one that was replaced since.*~/\.cursor/mcp\.json")
        for token in (old, new):
            self.assertNotIn(token, done.stdout + done.stderr + (self.store / "log.jsonl").read_text())

    # --- links and wrong types ------------------------------------------------------------------------------------------------------------------

    def test_nothing_behind_a_link_that_replaced_a_folder_is_touched(self):
        service, policy = ".config/systemd/user/a.service", ".config/gh-wrapper/policy"
        for folder, lost in ((self.home / ".config/gh-wrapper", [policy]), (self.home / ".config/systemd/user", [".config/systemd/user", service]), (self.db.parent, [str(self.db)]),
                             (self.home / ".config", [".config", ".config/systemd", ".config/systemd/user", service, policy])):
            with self.subTest(folder.name):
                self.setUp()
                unchanged = self.link_away(folder)
                reasons = self.part(lost)
                unchanged()
                self.assertTrue(all("is in the way" in why or "something else is there now (link)" in why for why in reasons.values()), reasons)
                self.assertIn("did not finish", self.refused("unfinished"))
                self.ok("--to", self.log()[-2]["copy"])   # what this one saw is there
                unchanged()
                folder.unlink()
                (self.home / "was").rename(folder)
                self.ok("--to", self.v1)   # with the link gone, all of it comes back
                self.same(self.one, but=[*STAYS, *(path for path in self.picture() if path.startswith("mine"))])

    def test_links_that_were_there_at_both_times_are_left(self):
        unchanged = self.link_away(self.home / ".config/gh-wrapper")
        self.third()
        self.apply()
        self.ok()
        unchanged()
        self.assertIn("is in the way", self.left()[".config/gh-wrapper/policy"])

    def test_a_chain_of_links_and_one_that_leads_nowhere(self):
        for target in ("hop", "nowhere"):
            with self.subTest(target):
                self.setUp()
                folder = self.home / ".config/gh-wrapper"
                folder.rename(self.home / "was")
                write(self.home / "mine/policy", "mine\n")
                os.symlink("mine", self.home / "hop")
                os.symlink("../" + target, folder)
                self.part([".config/gh-wrapper/policy"])
                self.assertEqual(("mine\n", False), ((self.home / "mine/policy").read_text(), (self.home / "nowhere").exists()))

    def test_something_else_where_a_setup_file_was_is_left_and_named(self):
        mine = self.home / "mine"
        write(mine, "mine\n")

        def folder(path):
            write(path / "mine", "mine\n")
        for name, make in (("folder", folder), ("link", lambda path: path.symlink_to(mine)), ("unreadable", os.mkfifo)):
            with self.subTest(name):
                self.setUp()
                write(mine, "mine\n")
                (self.home / ".changed").unlink()
                make(self.home / ".changed")
                before = self.picture()
                self.assertEqual({"~/.changed": "something else is there now (%s)" % name}, self.part([".changed"]))
                self.assertEqual({rel: at for rel, at in before.items() if rel.startswith((".changed", "mine"))},
                                 {rel: at for rel, at in self.picture().items() if rel.startswith((".changed", "mine"))})
                self.same(self.one, but=[*STAYS, ".changed", ".changed/mine", "mine"])

    def test_a_link_in_place_of_a_single_file_is_not_read(self):
        for name, path in ((".claude.json", self.home / ".claude.json"), (str(self.db), self.db)):
            with self.subTest(name):
                self.setUp()
                path.rename(self.home / "mine")
                path.symlink_to(self.home / "mine")
                self.part([name])
                self.assertTrue(path.is_symlink())
                copied = self.in_copy(path.name)
                self.assertFalse(os.path.lexists(copied), "what a link leads to was copied")

    def test_a_skill_link_of_the_setup_that_the_owner_replaced(self):
        both = self.home / ".claude/skills/both"
        both.unlink()
        write(both / "SKILL.md", "mine\n")
        self.part([".claude/skills/both"])
        self.assertEqual("mine\n", (both / "SKILL.md").read_text())
        self.setUp()
        both.unlink()
        both.symlink_to("/somewhere/mine")
        self.ok()
        self.assertEqual(("/somewhere/mine", True), (os.readlink(self.in_copy(".claude/skills/both")), "canonical/skills/both" in os.readlink(both)))
        self.forward()
        self.assertEqual("/somewhere/mine", os.readlink(both))

    def test_a_version_that_makes_a_link_of_a_file_or_a_file_of_a_link_is_undone(self):
        (self.src / "dot_changed").rename(self.src / "symlink_dot_changed")
        (self.src / "symlink_dot_link").rename(self.src / "dot_link")
        self.commit("Version three")
        self.apply()
        three = self.picture()
        self.assertEqual(("link", "file"), (three[".changed"][0], three[".link"][0]))
        self.ok()
        self.same(self.two)
        self.forward()
        self.same(three)

    def test_a_home_that_is_a_link_works(self):
        self.home.rename(self.work / "real")
        self.home.symlink_to(self.work / "real")
        self.ok()
        self.same(self.one, but=STAYS)

    def test_its_own_folder_behind_a_link_is_refused_before_anything_is_touched(self):
        mine = self.home / "mine"
        for name in ("", "saved", "lock", "log.jsonl", "installed.json", "../../../.local"):
            with self.subTest(name or "the folder"):
                self.setUp()
                self.third()
                path = Path(os.path.normpath(self.store / name))
                path.rename(mine)
                path.symlink_to(mine)
                own = [p for p in [mine, *mine.rglob("*")] if p.is_file() and "dotfiles-update" not in str(p)]   # (an update writes its own log)

                def look():
                    return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in own}, {rel: at for rel, at in self.picture().items() if "dotfiles-update" not in rel}
                before = look()
                for args in ((), ("save",), ("--list",)):
                    done = self.run_undo(*args)
                    self.assertEqual(1, done.returncode)
                    self.assertIn("is a link or not what it should be, so nothing was read, saved or changed, and this run is not logged", done.stderr)
                self.update(code=1)   # and an update by hand writes nothing without a copy
                self.assertEqual(before, look())

    # --- cut off, damaged, busy, full -----------------------------------------------------------------------------------------------------------

    def test_an_undo_killed_at_any_write_can_be_finished_or_turned_round(self):
        def cut():   # the file it was just making, private and under the command's own name
            return [path for path in self.picture() if os.path.basename(path).startswith(".dotfiles-undo-")]
        first, number, killed = None, 0, 0
        while True:
            number += 1
            done = self.at_write(number, "os._exit(9)")
            if done.returncode == 0:
                break
            self.assertEqual(9, done.returncode, done.stderr)
            killed += 1
            if not self.record()["finished"]:
                first = first or [name for name in self.copies() if name.startswith("2") and self.info(name)["finished"]][-1]
                self.assertIn("did not finish", self.refused("unfinished"))
                self.ok("--to", self.v1)   # by commit: the good copy, never the mixed state the killed one left
                self.same(self.one, but=[*STAYS, *cut()])
                self.ok("--to", first)
            self.same(self.two, but=cut())
        self.same(self.one, but=[*STAYS, *cut()])
        self.assertGreater(killed, 15)

    def test_a_save_that_is_cut_off_is_no_copy_and_nothing_was_installed(self):
        self.third()
        before, known = self.picture(), self.record()
        for number in (1, 2, 3):
            self.save(code=9, before=("-c", AT_WRITE, str(number), "os._exit(9)"))
            self.assertEqual((before, known), (self.picture(), self.record()))
        cut = [name for name in self.copies() if name.startswith("unfinished-")]
        self.assertEqual(3, len(cut))
        self.assertNotIn("unfinished-", self.undo("--list").stdout)
        self.assertIn("no saved version is called unfinished", self.undo("--to", "unfinished").stderr)
        self.apply()
        self.ok()
        self.same(self.two)

    def test_a_copy_that_is_damaged_stops_the_undo_before_it_changes_anything(self):
        copy = self.copies()[1]
        self.assertEqual(self.v1, self.info(copy)["version"])
        for name, damage in (("changed", lambda path: path.write_text("other\n")), ("gone", os.unlink), ("a link", lambda path: (path.unlink(), path.symlink_to(self.home / ".changed")))):
            with self.subTest(name):
                self.setUp()
                damage(self.in_copy(".changed", copy))
                self.assertIn("these files are damaged or gone in that copy, so nothing was changed:\n  ~/.changed\n", self.refused("damaged"))
                self.refused("damaged", "--dry-run")
                self.assertFalse(self.stop.exists())

    def test_one_damaged_copy_is_named_and_does_not_block_the_others(self):
        self.third()
        self.apply()
        bad = self.copies()[-1]
        (self.store / "saved" / bad / "info.json").write_text("{")
        said = self.undo("--list").stdout
        self.assertIn("Not used, because info.json is damaged or gone in them: " + bad, said)
        self.assertNotIn("Version two", said)
        self.assertIn("no saved version is called", self.refused("no-copy", "--to", bad))
        self.ok()
        self.same(self.one, but=STAYS)
        (self.store / "saved" / bad / "list.json").write_text("{")   # it says what a later version found, so nothing older can be judged without it
        self.assertIn("list.json is damaged or gone, so nothing was changed", self.refused("damaged", "--to", self.v1))
        self.stop.unlink()
        self.fourth()
        self.apply()   # saving and installing go on
        self.assertTrue(self.record()["finished"])

    def test_everything_is_read_again_after_it_was_put_back(self):
        done = self.at_write(-1, 'if args[1].endswith("/.changed"): open(args[0], "w").write("cut sho")')
        self.assertEqual((1, {"~/.changed": "it is not what was saved"}), (done.returncode, self.log()[-1]["not_restored"]))
        self.assertFalse(self.record()["finished"])
        self.ok("--to", self.v1)
        self.same(self.one, but=STAYS)

    def test_a_commit_means_its_good_copy_and_never_the_mix_that_a_cut_off_undo_left(self):
        self.third()
        self.apply()
        self.ok()
        self.assertEqual(9, self.at_write(9, "os._exit(9)").returncode)   # on its way from version two to version one
        self.ok("--to", self.v1)
        mixed = self.info(self.log()[-1]["copy"])
        self.assertEqual((self.v2, False), (mixed["version"], mixed["finished"]))
        self.ok("--to", self.v2)
        self.same(self.two, but=[path for path in self.picture() if ".dotfiles-undo-" in path])

    def test_a_folder_that_a_version_removes_comes_back_with_the_owners_files_in_it(self):
        write(self.home / ".old/dir/mine", "mine\n")
        before = self.picture()
        write(self.src / ".chezmoiremove", ".dropped\n.old\n")
        self.third()
        self.apply()
        self.assertFalse((self.home / ".old").exists())
        self.ok()
        self.same(before)

    def test_a_file_that_cannot_be_moved_or_written_is_named_and_the_same_command_finishes_it(self):
        done = self.at_write(-1, 'if name == "rename" and "/moved/" in args[1]: raise OSError(errno.EXDEV, "Invalid cross-device link")')
        self.assertEqual(1, done.returncode)
        self.assertEqual({"~/.claude/skills/two", "~/.new/dir/file"}, set(self.log()[-1]["not_restored"]))
        self.assertEqual("two\n", (self.home / ".new/dir/file").read_text())
        self.setUp()
        done = self.at_write(-1, 'if args[1].endswith("/.changed"): raise OSError(errno.ENOSPC, "No space left on device")')
        self.assertEqual({"~/.changed": "it could not be written or moved (No space left on device)"}, self.log()[-1]["not_restored"])
        self.assertIn("then run: dotfiles-undo --to " + self.copies()[1], done.stderr)
        self.ok("--to", self.v1)
        self.same(self.one, but=[*STAYS, *(path for path in self.picture() if ".dotfiles-undo-" in path)])

    def test_nothing_is_saved_or_changed_on_a_full_disk(self):
        full = ("-c", AT_WRITE, "0", "from collections import namedtuple; shutil.disk_usage = lambda path: namedtuple('u', 'free')(100 << 20)")
        self.assertIn("the disk is nearly full (100 MB free", self.refused("disk-full", before=full))
        self.third()
        before = self.copies(), self.record()
        self.assertIn("the disk is nearly full", self.save(code=1, before=full))
        self.assertEqual(before, (self.copies(), self.record()))

    def test_it_waits_for_no_other_run(self):
        busy = "chezmoi or another dotfiles-undo is running"
        for path, args in ((self.db, ()), (self.store / "lock", ()), (self.store / "lock", ("save",))):   # chezmoi waits for its own state, so `save` is not tried with that
            with open(path, "rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                before = self.picture(), self.record(), self.copies()
                done = self.run_undo(*args)
                self.assertEqual((1, "busy"), (done.returncode, self.log()[-1]["outcome"]))
                self.assertIn(busy, done.stderr)
                self.assertEqual(before, (self.picture(), self.record(), self.copies()))
                self.assertEqual(0, self.undo("--list").returncode)
        self.ok()

    # --- the stop file ----------------------------------------------------------------------------------------------------------------------------

    def test_an_undo_holds_the_next_install_by_hand_too(self):
        self.ok()
        before = self.picture()
        self.assertIn("an undo holds the next install, so nothing was saved", self.update(code=1))
        self.assertEqual(before, self.picture())
        self.stop.unlink()
        self.update()
        self.same(self.two)

    def test_a_whole_apply_that_an_undo_holds_goes_on_and_is_not_marked_as_finished(self):
        """A container starts with one, so it must not stay without its setup. The save says why it made no copy."""
        self.ok()
        said = self.apply()
        self.assertIn("an undo holds the next install", said)
        self.same(self.two)
        self.assertFalse(self.record()["finished"])
        self.refused("unfinished")

    def test_the_stop_file_of_someone_else_stays(self):
        for make in (lambda: write(self.stop, "mine\n"), lambda: (self.stop.parent.mkdir(), self.stop.symlink_to(self.home / "mine")), lambda: self.stop.parent.symlink_to(self.home / "mine")):
            with self.subTest():
                self.setUp()
                (self.home / "mine").mkdir()
                make()
                before = {str(p): p.lstat().st_mtime_ns for p in [self.stop.parent, *self.stop.parent.iterdir(), *(self.home / "mine").iterdir()]}
                said = self.ok()
                self.assertIn("is not this command's, so it is left as it is", said)
                self.forward()
                self.assertEqual(before, {str(p): p.lstat().st_mtime_ns for p in [self.stop.parent, *self.stop.parent.iterdir(), *(self.home / "mine").iterdir()]})

    # --- the store, the log and the setup's calls -------------------------------------------------------------------------------------------------

    def test_the_store_is_private_from_the_first_moment_and_every_run_is_logged(self):
        look = 'import stat\nfor at, folders, files in os.walk(home + "/.local/state/dotfiles-undo"):\n  for path, want in [(at, 0o700)] + [(at + "/" + file, 0o600) for file in files if "/moved" not in at]:\n' \
               '    mode = os.lstat(path)\n    if not stat.S_ISLNK(mode.st_mode) and stat.S_IMODE(mode.st_mode) != want: print("OPEN TO OTHERS", path)'
        old = os.umask(0)
        try:
            said = self.at_write(-1, look).stdout
            self.stop.unlink()
            self.third()
            said += self.save(before=("-c", AT_WRITE, "-1", look))
        finally:
            os.umask(old)
        self.assertNotIn("OPEN TO OTHERS", said)
        self.assertEqual(2, self.undo("--to").returncode)
        self.assertEqual(2, self.undo("--list", "--applied").returncode)
        self.assertEqual(["restored", "saved", "usage", "usage"], [row["outcome"] for row in self.log()][-4:])
        for row in self.log():
            self.assertLessEqual({"ts", "action", "outcome", "left", "target", "exit", "duration_ms", "store_bytes"}, set(row))
        self.assertGreater(self.log()[-1]["store_bytes"], 0)

    def test_modes_go_back(self):
        self.ok()
        self.assertEqual([0o755, 0o644, 0o600], [(self.home / name).stat().st_mode & 0o777 for name in (".tool", ".mode", ".cursor/mcp.json")])
        (self.home / ".tool").chmod(0o600)
        self.forward()
        self.assertEqual([0o755, 0o700], [(self.home / name).stat().st_mode & 0o777 for name in (".tool", ".mode")])

    def test_the_empty_store_of_an_earlier_version_is_left_as_it_is(self):
        for name in ("saved", "installed.json", "log.jsonl"):
            path = self.store / name
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        for name in ("blobs", "copies"):
            (self.store / name).mkdir()
        self.assertIn("nothing has been saved yet", self.undo().stderr)
        self.third()
        self.apply()
        self.ok("--to", self.copies()[0])
        self.same(self.two)
        self.assertEqual([[], []], [list((self.store / name).iterdir()) for name in ("blobs", "copies")])

    def test_the_two_scripts_are_the_first_and_the_last_and_the_work_computer_has_neither(self):
        order = sorted(path.name.removesuffix(".tmpl").replace("run_onchange_", "").replace("run_once_", "").replace("run_", "") for path in ROOT.glob("run_*"))
        self.assertEqual(("99_undo_installed.sh", "before_00_save_undo_copy.sh"), (max(name.removeprefix("after_") for name in order if name.startswith("after_")), min(name for name in order if name.startswith("before_"))))
        for profile, there in (("work", False), ("personal", True)):
            config = self.work / (profile + ".yaml")
            write(config, "data:\n  profile: %s\n" % profile)
            done = subprocess.run(["chezmoi", "--no-tty", "--config", str(config), "--source", str(self.src), "--destination", str(self.home), "execute-template", "--file", str(UPDATE)],
                                  env=self.env, capture_output=True, text=True, timeout=60)
            self.assertEqual((0, there), (done.returncode, "dotfiles-undo" in done.stdout), done.stderr)

    def test_this_suite_refuses_the_real_home(self):
        real = Path(pwd.getpwuid(os.getuid()).pw_dir)
        (self.work / "way-in").symlink_to(real)
        for work in (real, real / "below", self.work / "way-in"):
            with self.assertRaisesRegex(RuntimeError, "would be in the real home"):
                scratch_home.folders(work)
        self.assertFalse((real / "below").exists())


if __name__ == "__main__":
    unittest.main()

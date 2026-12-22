"""dotfiles-undo (dot_local/bin/executable_dotfiles-undo): one command puts the last installed setup back, and forward again.

Real chezmoi, real git and the real save script against a scratch source and HOME. Undo and forward run with `chezmoi`, `git`, `gh`, `curl`, `claude`,
`npm` and `op` replaced by programs that fail, so a round trip that passes needed no network, no chezmoi and no AI. One prepared machine is copied for each
test. Files are compared by type, mode and hash, so a failure names a path and never shows what is in it.
"""
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import gitcopy  # noqa: E402
import inproc  # noqa: E402

SCRIPT = ROOT / "dot_local/bin/executable_dotfiles-undo"
BEFORE = ROOT / "run_onchange_before_00_save_undo_copy.sh.tmpl"
AFTER = ROOT / "run_onchange_after_99_undo_installed.sh.tmpl"
UPDATE = ROOT / "dot_local/bin/executable_dotfiles-update"
GIT = ["-c", "user.name=dotfiles-undo tests", "-c", "user.email=dotfiles-undo-tests@localhost"]
NOT_SETUP = (".local/state", ".cache")   # the command's own store and logs, and chezmoi's cache
OWNER = (".owner2",)   # a create_ file is the owner's once it exists, so an undo leaves it
KEYS = ".ssh/authorized_keys"
GUARDS = [".claude/settings.json", ".codex/hooks.json", ".cursor/hooks.json", ".local/share/agent-harness/hooks/guard.py"]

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
# As the real one: the owner's keys stay, and a key the source names is added.
KEYS_SCRIPT = "#!/bin/sh\nold=$(cat)\ncase \"$old\" in *key-one*) ;; *) old=key-one ;; esac\nprintf '%s\\n' \"$old\"\n"
T3 = """#!/bin/sh
case "$*" in
  *"--status running"*) echo '[{"runId": "r1", "workflow": "land", "status": "running", "title": "x"}]' ;;
  *"--status paused"*) echo '[{"runId": "r2", "workflow": "change", "status": "paused", "title": null}]' ;;
  *) echo '[]' ;;
esac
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
        for name in ("dot_changed", "dot_dropped", "symlink_dot_link", "create_dot_owner", "dot_config/systemd/user/a.service", "dot_claude/settings.json",
                     "dot_codex/hooks.json", "dot_cursor/hooks.json", "dot_local/share/agent-harness/hooks/guard.py", "dot_t3/userdata/private_settings.json"):
            write(src / name, "one\n")
        write(src / "dot_mode", "same\n")
        write(src / "dot_t3/userdata/private_client-settings.json", "same\n")
        write(src / "modify_dot_settings", "#!/bin/sh\ncat > /dev/null\necho one\n")
        write(src / "private_dot_ssh/modify_private_authorized_keys", KEYS_SCRIPT)
        write(src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "one"))
        for name in ("one", "two"):
            write(src / "dot_local/share/agent-harness/canonical/skills" / name / "SKILL.md", name + "\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)

    @classmethod
    def version_two(cls):
        src = cls.src
        for name in ("dot_changed", "symlink_dot_link", "create_dot_owner2", "dot_new/dir/file", "dot_config/systemd/user/a.service", "dot_claude/settings.json",
                     "dot_codex/hooks.json", "dot_cursor/hooks.json", "dot_local/share/agent-harness/hooks/guard.py", "dot_t3/userdata/private_settings.json"):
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
    def apply(cls, *args, code=0):
        done = subprocess.run(["chezmoi", "--no-tty", *cls.args.split(), "apply", "--force", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=cls.env, timeout=120)
        assert done.returncode == code, done.stderr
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

    def run_undo(self, *args, real=False, **env):
        env = dict(self.env, **env)
        if real:
            return subprocess.run([sys.executable, str(SCRIPT), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=120)
        mask = os.umask(0o022)   # the command sets its own, and in this process that would outlive it
        try:
            return inproc.run_script(SCRIPT, *args, env=env, isolated=False)
        finally:
            os.umask(mask)

    def undo(self, *args, **options):
        """The command with no network, no chezmoi and no AI: the programs that would give it one fail."""
        return self.run_undo(*args, **{"PATH": "%s:%s" % (self.dead, self.env["PATH"]), **options})

    def ok(self, *args, **options):
        done = self.undo(*args, **options)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        return done.stdout

    def save(self, *args):
        """`save` as dotfiles-apply calls it, with the real chezmoi and git."""
        done = self.run_undo("save", *args)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        return self.log()[-1]

    def third(self, setup=None):
        write(self.src / "dot_changed", "three\n")
        if setup:
            write(self.src / "run_onchange_after_20_setup.sh", setup)
        return self.commit("Version three")

    def log(self):
        return [json.loads(line) for line in (self.store / "log.jsonl").read_text().splitlines()]

    def state(self):
        return json.loads((self.store / "state.json").read_text())

    def copies(self):
        return sorted(p.name for p in (self.store / "copies").iterdir())

    def same(self, want, but=OWNER):
        got = self.picture()
        self.assertEqual([], sorted(p for p in set(want) | set(got) if want.get(p) != got.get(p) and p not in but))

    # --- back and forward -----------------------------------------------------------------------------------------------------------------------

    def test_undo_then_forward_puts_every_path_back_with_no_network(self):
        said = self.ok(real=True)
        self.same(self.one)
        self.assertRegex(said, r"\d+ files compared, \d+ changed, 0 mismatched, 1 left alone")
        self.ok("--forward", real=True)
        self.same(self.two, but=())
        undone, forward = self.log()[-2:]
        self.assertEqual(("undo", "restored", self.v2, self.v1), (undone["action"], undone["outcome"], undone["left"], undone["restored"]))
        self.assertEqual(("forward", "restored", self.v1, self.v2), (forward["action"], forward["outcome"], forward["left"], forward["restored"]))
        for row in (undone, forward):
            self.assertGreater(row["compared"], row["changed"])
            self.assertEqual((0, row["changed"]), (row["mismatched"], len(row["paths"])))
            for path in ("~/.changed", "~/.cursor/mcp.json", "~/.claude.json", "~/.claude/skills/two", "~/.t3/userdata/settings.json"):
                self.assertIn(path, row["paths"])

    def test_the_agent_guards_an_undo_changes_are_named_and_forward_puts_the_newer_ones_back(self):
        shown = ["~/" + path for path in GUARDS]
        for args, want in (((), self.one), (("--forward",), self.two)):
            said = self.ok(*args)
            line = next(line for line in said.splitlines() if "agent guards" in line)
            self.assertEqual(shown, line.split(": ")[1].split(", "))
            self.assertEqual(shown, self.log()[-1]["guards"])
            self.assertEqual([want[path] for path in GUARDS], [self.picture()[path] for path in GUARDS])

    def test_two_steps_back_and_two_forward_and_a_named_version(self):
        self.third()
        self.apply()
        three = self.picture()
        self.ok()
        self.same(self.two, but=())
        self.ok()
        self.same(self.one)
        self.assertEqual("no-copy", self.fails())
        self.ok("--forward")
        self.same(self.two, but=())
        self.assertTrue(self.stop.exists(), "a newer version is still ahead")
        self.ok("--forward")
        self.same(three, but=())
        self.assertFalse(self.stop.exists())
        self.ok("--to", self.v1[:10])
        self.same(self.one)
        self.ok("--forward")
        self.same(three, but=())
        self.assertEqual("nothing-ahead", self.fails("--forward"))
        self.assertIn("Version one", self.ok("--list"))
        for want in (self.two, self.one):   # the jump and the way back lose no step
            self.ok()
            self.same(want, but=() if want is self.two else OWNER)

    def fails(self, *args, code=1, **options):
        """A refused run changes nothing outside the store and is logged. Returns its outcome."""
        before = self.picture()
        done = self.undo(*args, **options)
        self.assertEqual(code, done.returncode, done.stdout + done.stderr)
        self.assertEqual(before, self.picture())
        self.assertEqual(code, self.log()[-1]["exit"])
        return self.log()[-1]["outcome"]

    def test_the_setup_installs_again_after_an_undo(self):
        """chezmoi's own state went back too: a plain apply finds the new version pending and runs its setup script again."""
        self.ok()
        self.stop.unlink()
        self.apply()
        self.same(self.two, but=())
        self.assertEqual(self.v2, self.state()["installed"]["version"])
        self.ok()
        self.same(self.one)

    def test_a_dry_run_changes_nothing_and_says_what_it_would(self):
        before, state = self.picture(), self.state()
        said = self.ok("--dry-run")
        self.assertIn("would put back ~/.dropped", said)
        self.assertIn("would remove ~/.new/dir/file", said)
        self.assertEqual((before, state, False), (self.picture(), self.state(), self.stop.exists()))
        self.assertEqual(("dry-run", True), (self.log()[-1]["outcome"], self.log()[-1]["dry_run"]))

    # --- the owner's own data -------------------------------------------------------------------------------------------------------------------

    def test_a_token_changed_since_the_install_is_named_and_kept_and_never_shown(self):
        made_up = "made-up-token-7f3a"
        write(self.home / ".settings", made_up + "\n")
        done = self.undo()
        self.assertEqual(0, done.returncode, done.stderr)
        self.same(self.one)
        line = next(line for line in done.stdout.splitlines() if line.startswith("  ~/.settings: "))
        self.assertEqual(made_up + "\n", Path(line.split(": ")[1]).read_text())
        self.assertIn("your own later changes are in the copy", done.stdout)
        self.assertEqual(["~/.settings"], self.log()[-1]["edited"])
        self.assertNotIn(made_up, done.stdout + done.stderr + (self.store / "log.jsonl").read_text())
        self.ok("--forward")
        self.assertEqual(made_up + "\n", (self.home / ".settings").read_text())

    def test_what_no_setup_file_names_is_not_touched(self):
        """T3's database, a T3 settings file that is the same, a skill link of the owner's, and the rest of Claude's own file."""
        settings = self.home / ".t3/userdata/client-settings.json"
        os.symlink("/somewhere/mine", self.home / ".claude/skills/mine")
        claude = json.loads((self.home / ".claude.json").read_text())
        (self.home / ".claude.json").write_text(json.dumps({**claude, "sessions": 2}))
        kept = [(p, p.stat().st_ino) for p in (settings, self.home / ".t3/userdata/state.sqlite")]
        self.ok()
        self.assertEqual(kept, [(p, p.stat().st_ino) for p, _ in kept])
        self.assertEqual("/somewhere/mine", os.readlink(self.home / ".claude/skills/mine"))
        after = json.loads((self.home / ".claude.json").read_text())
        self.assertEqual((2, "one"), (after["sessions"], after["mcpServers"]["memory"]["url"]))

    def test_a_session_that_writes_claudes_file_during_an_undo_keeps_its_data(self):
        """The stop file is a pipe here: the undo reads it after it has looked at every file and before it writes one, and waits there until the session has written."""
        claude = self.home / ".claude.json"
        for servers in ("two", "one"):
            with self.subTest(servers):
                self.setUp()
                text = json.dumps({"sessions": 7, "mcpServers": {"memory": {"url": servers}}})

                self.stop.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(self.stop)

                def session():
                    with open(self.stop, "w") as pipe:   # opens when the undo does
                        claude.write_text(text)
                        pipe.write("the owner's\n")

                other = threading.Thread(target=session, daemon=True)
                other.start()
                self.ok(real=True)
                other.join(10)
                self.assertFalse(other.is_alive())
                after = json.loads(claude.read_text())
                self.assertEqual((7, "one"), (after["sessions"], after["mcpServers"]["memory"]["url"]))
                if servers == "one":
                    self.assertEqual(text, claude.read_text(), "the list was right already, so the file is not written")

    def test_a_create_file_stays_the_owners_when_a_version_drops_it_or_makes_it_a_normal_one(self):
        write(self.home / ".owner", "mine\n")
        (self.src / "create_dot_owner").rename(self.src / "dot_owner")
        (self.src / "create_dot_owner2").unlink()
        self.third()
        self.apply()
        self.assertNotEqual("mine\n", (self.home / ".owner").read_text())   # the new version manages it, so its apply replaced it
        managed = (self.home / ".owner").read_text()
        write(self.home / ".owner2", "mine too\n")
        self.ok()
        self.assertEqual(("mine\n", "mine too\n"), tuple((self.home / name).read_text() for name in (".owner", ".owner2")))
        self.assertEqual(["~/.owner2"], list(self.log()[-1]["left_alone"]))
        write(self.home / ".owner2", "mine, later\n")
        self.ok("--forward")
        self.assertEqual((managed, "mine, later\n"), tuple((self.home / name).read_text() for name in (".owner", ".owner2")))

    def test_authorized_keys_that_differ_are_left_alone_and_counted_apart(self):
        for name, keys in (("a key added since", "key-one\nkey-new\n"), ("a key removed since", "key-two\n")):
            with self.subTest(name):
                self.setUp()
                write(self.home / KEYS, keys)
                (self.home / ".dropped").mkdir()   # and a real mismatch beside it, which the exception must not hide
                write(self.home / ".dropped/in-the-way", "x")
                done = self.undo()
                row = self.log()[-1]
                self.assertEqual((1, "mismatched", 1), (done.returncode, row["outcome"], row["mismatched"]))
                self.assertIn("~/.dropped", done.stderr)
                self.assertRegex(done.stdout, r"1 mismatched, 2 left alone")   # the keys and the create_ file
                self.assertIn("  left alone: ~/%s: it differs" % KEYS, done.stdout)
                self.assertIn("~/" + KEYS, row["left_alone"])
                self.assertNotIn("~/" + KEYS, row["paths"])
                self.assertEqual(keys, (self.home / KEYS).read_text())

    def test_authorized_keys_that_are_missing_are_put_back_and_the_same_ones_are_compared(self):
        self.ok("--dry-run")
        compared = self.log()[-1]["compared"]
        (self.home / KEYS).unlink()
        self.ok()
        self.same(self.one)
        row = self.log()[-1]
        self.assertIn("~/" + KEYS, row["paths"])
        self.assertEqual((compared, ["~/.owner2"]), (row["compared"], list(row["left_alone"])))

    def test_a_file_the_owner_made_where_a_setup_script_could_write_stays(self):
        """Neither install wrote .gitconfig, and the owner took over a skill link. A later install, or the same one again, does not make them the setup's."""
        for later in (False, "again", True):
            with self.subTest(later=later):
                self.setUp()
                write(self.home / ".gitconfig", "mine\n")
                write(self.home / ".local/state/pi-mcp-lazy/mine", "mine\n")
                (self.home / ".claude/skills/two").unlink()
                os.symlink("/somewhere/mine", self.home / ".claude/skills/two")
                if later == "again":
                    self.save("--applied")
                elif later:
                    self.third()
                    self.apply()
                    self.ok()
                    self.assertEqual("two\n", (self.home / ".changed").read_text())
                self.ok()
                self.assertEqual("one\n", (self.home / ".changed").read_text())
                self.assertEqual(("mine\n", "mine\n", "/somewhere/mine"), ((self.home / ".gitconfig").read_text(), (self.home / ".local/state/pi-mcp-lazy/mine").read_text(),
                                                                         os.readlink(self.home / ".claude/skills/two")))
                self.assertLessEqual({"~/.gitconfig", "~/.local/state/pi-mcp-lazy/mine", "~/.claude/skills/two"}, set(self.log()[-1]["left_alone"]))

    def test_what_is_behind_a_link_that_replaced_a_folder_is_never_touched(self):
        """A new folder (.new/dir), one both versions have (systemd's), and one no version tracks (gh-wrapper's), each moved away and linked to the owner's own. The links stay."""
        self.third()
        self.apply()
        mine = self.home / "personal"
        for folder, name in ((".new/dir", "file"), (".config/systemd/user", "a.service"), (".config/gh-wrapper", "policy")):
            (self.home / folder).rename(self.home / ("moved-" + name))
            write(mine / name, "mine\n")
            os.symlink(mine, self.home / folder)
        for args in ((), (), ("--forward",), ("--forward",)):
            self.ok(*args)
            self.assertEqual(["mine\n"] * 3, [(mine / name).read_text() for name in ("file", "a.service", "policy")])
            self.assertEqual([str(mine)] * 3, [os.readlink(self.home / folder) for folder in (".new/dir", ".config/systemd/user", ".config/gh-wrapper")])
            for path in (".new/dir/file", ".config/systemd/user/a.service", ".config/gh-wrapper/policy"):
                self.assertIn("~/" + path, self.log()[-1]["left_alone"])

    def test_nothing_a_link_leads_to_is_touched_whoever_made_it_and_whenever(self):
        """A link at a folder, a folder further up, a file, and Claude's and chezmoi's own files, there before the last install or made after it."""
        state = str(self.work / "cfg/chezmoistate.boltdb")
        for place, named in ((".config/gh-wrapper", "~/.config/gh-wrapper/policy"), (".local/share/agent-harness/generated", None), (".config", "~/.config/gh-wrapper/policy"), (".changed", None),
                             (".claude.json", "~/.claude.json"), (state, state), (str(self.work / "cfg"), state)):
            for installed in (False, True):
                with self.subTest(place=place, installed=installed):
                    self.setUp()
                    link, mine = self.home / place, self.home / "mine"
                    link.rename(mine)
                    link.symlink_to(mine)
                    if installed:
                        self.third(SETUP.replace("VERSION", "three"))
                        self.apply()
                    there = {path: path.read_bytes() for path in (mine, *mine.rglob("*")) if path.is_file()}
                    for args in ((), ("--forward",)):
                        self.ok(*args)
                        self.assertEqual(there, {path: path.read_bytes() for path in (mine, *mine.rglob("*")) if path.is_file()})
                        if place != ".config" or not installed:   # that install made it a real folder again, so the undo gives the link back
                            self.assertEqual(bool(named), named in self.log()[-1]["left_alone"])
                    self.assertEqual("three\n" if installed else "two\n", (self.home / ".changed").read_text())

    def test_a_file_with_a_name_like_a_temporary_one_stays(self):
        names = ["..changed.dotfiles-undo", ".dotfiles-undo-mine"]
        for name in names:
            write(self.home / name, "mine\n")
        self.ok()
        self.assertEqual(sorted(names), sorted(str(path.relative_to(self.home)) for path in self.home.rglob("*dotfiles-undo*") if ".local" not in path.parts and "blobs" not in path.parts))
        self.assertEqual(["mine\n"] * 2, [(self.home / name).read_text() for name in names])

    # --- damaged ------------------------------------------------------------------------------------------------------------------------------

    def damage(self, path):
        blob = self.store / "blobs" / hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertTrue(blob.exists())
        blob.write_bytes(b"broken")

    def test_saved_content_that_is_damaged_is_saved_again_while_the_good_file_is_there(self):
        self.damage(self.home / ".changed")
        self.ok()
        self.ok("--forward")
        self.same(self.two, but=())

    def test_saved_content_that_is_damaged_stops_the_undo_before_it_changes_anything(self):
        blob = self.store / "blobs" / hashlib.sha256(b'{"server": "one"}\n').hexdigest()   # no other file has this content
        for damage in (lambda: blob.write_bytes(b"broken"), blob.unlink):
            damage()
            for args in (("--dry-run",), ()):
                self.assertEqual("damaged", self.fails(*args))
                self.assertIn("~/.cursor/mcp.json", self.log()[-1]["reason"])
        copy = self.store / "copies" / self.copies()[0]
        copy.write_text(copy.read_text()[:50])
        self.assertEqual("damaged", self.fails())

    def test_a_settings_file_that_cannot_be_read_is_named(self):
        write(self.home / ".claude.json", "{oops")
        done, row = self.undo(), self.log()[-1]
        self.assertEqual((1, "unreadable", "two\n"), (done.returncode, row["outcome"], (self.home / ".changed").read_text()))
        self.assertIn("/.claude.json is not valid JSON", row["reason"])
        self.assertEqual((None, self.v1), (row["restored"], row["target"]))

    # --- interrupted, blocked, held -----------------------------------------------------------------------------------------------------------

    def killed(self):
        """An undo killed after its writes and before its read-back, with one file taken back to the new version as if it had not been reached."""
        kill = self.bin / "systemctl"
        text = kill.read_text()
        kill.write_text("#!/bin/sh\nkill -9 $PPID\n")
        self.assertEqual(-9, self.undo(real=True).returncode)
        kill.write_text(text)
        write(self.home / ".changed", "two\n")
        self.assertTrue(self.state()["unfinished"])

    def test_a_killed_undo_is_finished_by_the_same_command_and_forward_still_works(self):
        self.killed()
        self.assertNotEqual(0, self.run_undo("save").returncode)   # half a version is not saved as a whole one
        self.assertEqual("unfinished", self.log()[-1]["outcome"])
        write(self.home / ".changed", "written while it was stopped\n")
        self.ok()
        self.same(self.one)
        kept = json.loads((self.store / "copies" / self.copies()[-1]).read_text())["paths"][".changed"]
        self.assertEqual("written while it was stopped\n", (self.store / "blobs" / kept[-1]).read_text())
        self.ok("--forward")
        self.same(self.two, but=())

    def test_a_killed_undo_can_be_turned_round(self):
        self.killed()
        self.ok("--forward")
        self.same(self.two, but=())
        self.assertFalse(self.stop.exists())
        self.ok()
        self.same(self.one)

    def test_a_file_that_cannot_be_put_back_is_named_and_the_same_command_finishes_it(self):
        write(self.home / ".dropped/in-the-way", "x")
        done = self.undo()
        self.assertEqual(1, done.returncode)
        self.assertIn("1 files are not back:\n  ~/.dropped\n", done.stderr)
        row = self.log()[-1]
        self.assertEqual(("mismatched", 1, len(row["paths"])), (row["outcome"], row["mismatched"], row["changed"]))
        self.assertIn("~/.changed", row["paths"])
        self.assertNotIn("~/.dropped", row["paths"])   # it is not back, so the log does not say it was changed
        shutil.rmtree(self.home / ".dropped")
        self.ok()
        self.same(self.one)

    def test_a_new_folder_with_the_owners_file_in_it_stays(self):
        write(self.home / ".new/dir/mine", "x")
        self.ok()
        self.assertTrue((self.home / ".new/dir/mine").exists())
        self.assertIn("~/.new/dir", self.log()[-1]["left_alone"])
        self.assertFalse((self.home / ".new/dir/file").exists())

    def test_a_new_folder_that_cannot_be_removed_is_a_file_not_back(self):
        """Only a folder that is not empty is left as the owner's. Any other error is a path that is not restored."""
        (self.home / ".new").chmod(0o555)   # nothing can be taken out of it
        done = self.undo()
        row = self.log()[-1]
        self.assertEqual((1, "mismatched", 2), (done.returncode, row["outcome"], row["mismatched"]))
        self.assertIn("2 files are not back:\n  ~/.new\n  ~/.new/dir\n", done.stderr)   # the folder above it holds only what the setup wrote
        self.assertEqual(["~/.owner2"], list(row["left_alone"]))
        (self.home / ".new").chmod(0o755)
        self.ok()
        self.same(self.one)

    def test_it_waits_for_no_chezmoi_run_and_changes_nothing_during_one(self):
        with open(self.work / "cfg/chezmoistate.boltdb", "rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual("busy", self.fails())

    def test_the_stop_file_of_someone_else_stays(self):
        write(self.stop, "held by the owner\n")
        self.ok()
        self.ok("--forward")
        self.assertEqual("held by the owner\n", self.stop.read_text())

    # --- T3 -----------------------------------------------------------------------------------------------------------------------------------

    def test_open_t3_runs_are_listed_and_never_hold_an_undo(self):
        write(self.bin / "t3", T3)
        said = self.ok()
        self.same(self.one)
        self.assertIn("  land  running  r1\n  change  paused  r2\n", said)
        self.assertIn("a step can fail", said)
        self.assertEqual(["r1", "r2"], [run["runId"] for run in self.log()[-1]["open_runs"]])

    def test_a_t3_that_is_down_slow_or_missing_is_said_and_never_holds_an_undo(self):
        cases = (("down", "#!/bin/sh\nexit 1\n", {}), ("slow", "#!/bin/sh\nexec sleep 60\n", {"DOTFILES_UNDO_T3_TIMEOUT": "0.2"}),
                 ("wrong", "#!/bin/sh\necho '{}'\necho x\n", {}), ("missing", None, {"PATH": str(self.dead)}))
        for name, text, env in cases:
            with self.subTest(name):
                self.setUp()
                if text:
                    write(self.bin / "t3", text)
                self.assertIn("Could not check for open T3 workflow runs", self.ok(**env))
                self.same(self.one)
                self.assertTrue(self.log()[-1]["open_runs_problem"])

    # --- what is saved, and when ----------------------------------------------------------------------------------------------------------------

    def test_a_version_is_saved_once_however_often_it_is_applied(self):
        copies = self.copies()
        write(self.home / ".changed", "a half-applied version\n")
        self.apply()
        self.assertEqual("unchanged", self.save("--from", self.v2)["outcome"])
        self.assertEqual(copies, self.copies())
        self.ok()
        self.same(self.one)

    def test_an_update_run_by_hand_can_be_undone(self):
        """dotfiles-update writes the files before any script runs, so the old version is taken from what its own install left, not from the disk."""
        write(self.home / ".cursor/mcp.json", "the owner's own later change\n")   # a script writes this one, and has not run when the copy is made
        three = self.third(SETUP.replace("VERSION", "three"))
        self.update_by_hand()
        self.assertEqual("three\n", (self.home / ".changed").read_text())
        self.assertEqual((three, True), (self.state()["installed"]["version"], self.state()["installed"]["finished"]))
        self.ok()
        self.same(self.two, but=(".cursor/mcp.json",))
        self.assertEqual("the owner's own later change\n", (self.home / ".cursor/mcp.json").read_text())
        self.ok()
        self.same(self.one)

    def test_an_update_by_hand_that_stopped_part_way_is_named_and_the_installed_version_can_be_asked_for(self):
        """dotfiles-update holds back a file the owner edited, writes the others and runs no script, so nothing was saved."""
        real = {"PATH": self.env["PATH"]}
        write(self.home / ".claude/settings.json", "edited\n")
        for name in ("dot_claude/settings.json", "dot_newer/file"):
            write(self.src / name, "three\n")
        three = self.third()
        self.ok("--dry-run", **real)
        self.assertEqual(self.v1, self.log()[-1]["target"])   # the checkout has only moved
        self.update_by_hand(code=3)
        half, copies = self.picture(), self.copies()
        for args in (("--dry-run",), ()):
            self.assertEqual("half-written", self.fails(*args, **real))
            self.assertIn("files of %s are here, but %s is the version installed last" % (three[:12], self.v2[:12]), self.log()[-1]["reason"])
            self.assertIn("dotfiles-undo --to " + self.v2[:12], self.log()[-1]["reason"])
        self.ok("--to", self.v2[:12], "--dry-run", **real)
        self.assertEqual((half, copies), (self.picture(), self.copies()))
        self.ok("--to", self.v2[:12], **real)
        self.same(self.two, but=())
        self.ok("--forward", **real)
        self.same(half, but=())
        self.ok(**real)
        self.same(self.two, but=())

    def test_a_save_after_an_update_by_hand_that_stopped_part_way_keeps_the_installed_version_and_the_owners_edit(self):
        """The part-way version changed a file, a mode and a link, made a folder, and removed a file and a folder with one in it."""
        for name in ("dot_old/sub/file", "dot_gone"):
            write(self.src / name, "three\n")
        three = self.third()
        self.apply()
        write(self.home / ".claude/settings.json", "the owner's edit\n")
        installed, chezmoi = self.picture(), self.state()["as_installed"][self.state()["db"]]
        shutil.rmtree(self.src / "dot_old")
        (self.src / "dot_gone").unlink()
        (self.src / "private_executable_dot_mode").rename(self.src / "dot_mode")
        write(self.src / ".chezmoiremove", ".dropped\n.old\n.gone\n")
        for name in ("dot_claude/settings.json", "dot_changed", "symlink_dot_link", "dot_newer/file"):
            write(self.src / name, "four\n")
        self.commit("Version four")
        self.update_by_hand(code=3)
        self.assertEqual("the owner's edit\n", (self.home / ".claude/settings.json").read_text())
        write(self.src / "dot_changed", "five\n")
        self.commit("Version five")
        self.apply()
        five = self.picture()
        self.ok()
        self.assertEqual(three, self.log()[-1]["restored"])
        self.same(installed, but=())
        self.assertEqual(chezmoi, self.state()["as_installed"][self.state()["db"]])
        self.ok("--forward")
        self.same(five, but=())

    # --- which version is good ----------------------------------------------------------------------------------------------------------------

    def test_a_version_whose_setup_script_failed_is_gone_past(self):
        for by_hand in (False, True):
            with self.subTest(by_hand=by_hand):
                self.setUp()
                bad = self.third(SETUP.replace("VERSION", "three") + "exit 1\n")
                if by_hand:
                    self.assertEqual(1, self.update_by_hand(code=1))
                else:
                    self.apply(code=1)
                self.assertIn("(its install did not finish)", self.ok("--list").splitlines()[0])
                self.ok("--dry-run")
                self.assertEqual(self.v2, self.log()[-1]["target"])
                write(self.src / "dot_changed", "four\n")
                write(self.src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "four"))
                self.commit("Version four")
                self.apply()
                said = self.ok()
                self.same(self.two, but=())
                self.assertIn("This goes past %s Version three: its install did not finish." % bad[:12], said)
                self.ok("--forward")
                self.assertEqual("four\n", (self.home / ".changed").read_text())
                self.ok("--to", bad[:12])
                self.assertEqual("three\n", (self.home / ".changed").read_text())
                self.assertIs(self.state()["installed"]["finished"], False)
                self.ok()
                self.same(self.two, but=())

    def test_a_failed_version_that_was_installed_over_by_hand_has_no_copy(self):
        """Its files were gone before anything could be saved; a copy under its name would hold the newer version's."""
        bad = self.third(SETUP.replace("VERSION", "three") + "exit 1\n")
        self.update_by_hand(code=1)
        write(self.src / "dot_changed", "four\n")
        write(self.src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "four"))
        self.commit("Version four")
        self.update_by_hand()
        self.assertEqual("no-copy", self.fails("--to", bad[:12]))
        self.ok()
        self.same(self.two, but=())

    def test_with_no_finished_version_it_says_so_and_names_the_way(self):
        for folder in (self.home, self.work / "cfg"):
            shutil.rmtree(folder)
        write(self.work / "cfg/chezmoi.yaml", "data:\n  profile: personal\n")
        self.home.mkdir()
        bad = self.third("#!/bin/sh\nexit 1\n")
        self.apply(code=1)
        write(self.src / "dot_changed", "four\n")
        write(self.src / "run_onchange_after_20_setup.sh", SETUP.replace("VERSION", "four"))
        self.commit("Version four")
        self.apply()
        self.assertEqual("none-finished", self.fails())
        self.assertIn("`dotfiles-undo --to %s`" % bad[:12], self.log()[-1]["reason"])
        self.ok("--to", bad[:12])
        self.assertEqual("three\n", (self.home / ".changed").read_text())

    def test_the_script_that_says_an_install_finished_is_the_last_and_trusts_no_keep_going(self):
        names = [re.sub(r"^run_(once_|onchange_)?after_", "", path.name.removesuffix(".tmpl")) for path in ROOT.glob("run_*after_*")]
        self.assertEqual("99_undo_installed.sh", max(names))
        self.third("#!/bin/sh\nexit 1\n")
        self.apply("--keep-going", code=1)
        self.assertIs(self.state()["installed"]["finished"], False)

    def update_by_hand(self, code=0):
        done = subprocess.run([sys.executable, str(UPDATE), "--no-pull"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(code, done.returncode, done.stdout + done.stderr)
        return done.returncode

    def test_an_update_by_hand_after_an_undo_can_be_undone(self):
        self.ok()
        self.update_by_hand()
        self.same(self.two)
        self.ok()
        self.same(self.one)

    def test_the_first_install_on_a_new_machine_is_not_something_to_undo(self):
        for folder in (self.home, self.work / "cfg"):
            shutil.rmtree(folder)
        write(self.work / "cfg/chezmoi.yaml", "data:\n  profile: personal\n")
        self.home.mkdir()
        self.apply()
        self.assertEqual((["nothing-to-keep", "recorded"], []), ([row["outcome"] for row in self.log()], self.copies()))
        self.assertEqual("no-copy", self.fails())
        self.third()
        self.apply()
        self.ok()
        self.assertEqual(("two\n", self.v2), ((self.home / ".changed").read_text(), self.log()[-1]["restored"]))

    def test_the_first_save_names_the_version_the_apply_came_from(self):
        for came_from, label in ((self.v1, self.v1), (self.v2, "unknown")):   # at v2 already: which version the files are is not known
            shutil.rmtree(self.store)
            self.assertEqual("saved", self.save("--from", came_from)["outcome"])
            self.assertEqual(label, json.loads((self.store / "copies" / self.copies()[-1]).read_text())["version"])

    def test_a_failed_save_is_loud_and_does_not_stop_a_plain_apply(self):
        self.third()
        shutil.rmtree(self.store)
        write(self.store, "not a folder")
        said = self.apply()
        self.assertIn("[save_undo_copy] ERROR: no copy", said)
        self.assertIn("[undo_installed] ERROR: this version was not marked", said)
        self.assertEqual("three\n", (self.home / ".changed").read_text())

    def test_old_saves_are_pruned_and_the_newest_the_recent_and_the_ones_an_undo_made_stay(self):
        self.ok()
        self.ok("--forward")
        kept = set(self.copies())
        first = json.loads((self.store / "copies" / min(kept)).read_text())
        lone = hashlib.sha256(b"only in an old save").hexdigest()
        (self.store / "blobs" / lone).write_bytes(b"only in an old save")
        for day in range(1, 13):
            write(self.store / "copies" / ("202001%02dT000000.000000Z.json" % day), json.dumps(
                {**first, "why": "undo" if day == 2 else "save", "paths": {".x": ["file", 384, lone]} if day == 1 else first["paths"]}))
        self.third()
        self.apply()
        left = self.copies()
        self.assertTrue(kept | {"20200102T000000.000000Z.json"} <= set(left))   # the old one an undo made is not among the newest 10
        self.assertEqual(11, len(left))
        self.assertFalse((self.store / "blobs" / lone).exists())
        self.assertIn(("prune", 5), [(row["action"], row.get("copies")) for row in self.log()])
        yesterday = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).strftime("%Y%m%d")
        recent = {"%sT0000%02d.000000Z.json" % (yesterday, second) for second in range(12)}
        for name in recent:
            write(self.store / "copies" / name, json.dumps(first))
        write(self.src / "dot_changed", "four\n")
        self.commit("Version four")
        self.apply()
        self.assertTrue(recent <= set(self.copies()))
        self.ok()
        self.ok()
        self.same(self.two, but=())

    def test_clean_up_keeps_what_the_next_undo_and_a_forward_need(self):
        yesterday = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).strftime("%Y%m%d")
        for undone in (False, True):
            with self.subTest(undone=undone):
                self.setUp()
                self.third()
                self.apply()
                three, saves = self.picture(), self.copies()
                if undone:   # and the source taken back to the version the undo put back, so an apply there keeps the way forward
                    self.ok("--to", self.v1)
                    subprocess.run(["git", "-C", str(self.src), "checkout", "-q", self.v1], check=True)
                for day, save in enumerate(saves, 1):
                    old = "2020010%dT000000.000000Z" % day
                    text = (self.store / "copies" / save).read_text()
                    (self.store / "copies" / save).rename(self.store / "copies" / (old + ".json"))
                    write(self.store / "state.json", (self.store / "state.json").read_text().replace(save[:-5], old))
                for second in range(12):   # so that it is not among the newest 10 copies
                    write(self.store / "copies" / ("%sT0000%02d.000000Z.json" % (yesterday, second)), text)
                self.save("--applied")
                if undone:
                    self.ok("--forward")
                    self.same(three, but=())
                self.ok()
                self.same(self.two, but=())
                self.ok()
                self.same(self.one)

    def test_clean_up_keeps_the_last_good_version_after_many_failed_ones(self):
        state = self.state()
        good = json.loads((self.store / "copies" / self.copies()[0]).read_text())
        (self.store / "copies" / self.copies()[0]).unlink()
        names = ["20200101T000000.000000Z", *("20200102T0000%02d.000000Z" % second for second in range(12))]
        for name in names:
            write(self.store / "copies" / (name + ".json"), json.dumps({**good, "finished": name == names[0]}))
        write(self.store / "state.json", json.dumps({**state, "back": names}))
        self.save("--applied")
        self.assertEqual(11, len(self.copies()))
        self.ok()
        self.same(self.one)

    def test_clean_up_counts_only_finished_versions_among_the_ten(self):
        good = json.loads((self.store / "copies" / self.copies()[0]).read_text())
        (self.store / "copies" / self.copies()[0]).unlink()
        names = ["20200101T0000%02d.000000Z" % second for second in range(12)]
        for name in names:
            write(self.store / "copies" / (name + ".json"), json.dumps({**good, "finished": name != names[8]}))
        write(self.store / "state.json", json.dumps({**self.state(), "back": names}))
        self.save("--applied")
        self.assertEqual([name + ".json" for name in names[1:]], self.copies())

    def test_the_store_is_private_and_every_run_is_logged(self):
        write(self.home / ".settings", "made-up-secret-91\n")
        self.ok()
        self.assertEqual("usage", self.fails("--no-such-flag", code=2))
        self.assertEqual("usage", self.fails("--applied", code=2))
        self.assertEqual("no-copy", self.fails("--to", "feedface"))
        self.assertEqual(["undo", "undo", "undo", "undo"], [row["action"] for row in self.log()][-4:])
        self.assertTrue(all({"ts", "outcome", "exit", "left", "restored", "caller", "duration_ms"} <= set(row) for row in self.log() if row["action"] != "prune"))
        self.assertNotIn("made-up-secret-91", (self.store / "log.jsonl").read_text())
        self.assertEqual(0o700, self.store.stat().st_mode & 0o777)
        loose = [str(p) for p in self.store.rglob("*") if p.stat().st_mode & 0o077]
        self.assertEqual([], loose)

    def test_the_store_holds_a_copy_of_the_command_that_works_when_the_installed_one_is_gone(self):
        (self.home / ".local/bin/dotfiles-undo").unlink()
        env = dict(self.env, PATH="%s:%s" % (self.dead, self.env["PATH"]))
        done = subprocess.run([sys.executable, str(self.store / "dotfiles-undo")], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.same(self.one)

    def test_a_machine_with_nothing_saved_says_so(self):
        shutil.rmtree(self.store)
        self.assertEqual("no-copy", self.fails())


if __name__ == "__main__":
    unittest.main()

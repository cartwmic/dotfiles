"""The kit's `workflows` and the intent CLI `change` win on PATH after an upgrade, in the shells agents use, started from a PATH that has a shims folder FIRST
(the shape of the agent harness's own PATH). On the personal profile nothing on PATH is named `lean-change`: the Rust program is not installed there.

Fresh Bash and zsh processes with inherited kit and shim paths in a throwaway HOME: the source's own zsh startup files, mise config and the personal-only agent-kit.toml rendered by
the real chezmoi, the complete zshrc and the real mise. Each case requires only the tools it runs.
"""
import ctypes
import errno
import hashlib
import itertools
import json
import os
import platform
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402

MISE = shutil.which("mise")
ZSH = shutil.which("zsh")
CHEZMOI = shutil.which("chezmoi")


class BackupPolicy(unittest.TestCase):
    def test_restore_requires_evidence_for_each_missing_backup(self):
        migrate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))
        decide = migrate["restore_decision"]
        for target, identity in ((migrate["SHARED"], {"sha256": "abc"}), (migrate["SHIM"], {"symlink": "/bin/mise"})):
            saved = migrate["BACKUPS"] / (target.name + ".bak.20261221T010203.000000Z")
            event = dict(path=str(target), backup=str(saved), identity=identity)
            self.assertEqual(decide(event, target, identity, occupied=False, completed=False), event)
            for occupied in (True, False):
                with self.subTest(target=target, occupied=occupied):
                    with self.assertRaisesRegex(migrate["Refused"], "Missing recorded backup"):
                        decide(event, target, None, occupied=occupied, completed=False)
                    self.assertIsNone(decide(event, target, None, occupied=occupied, completed=True))
                    with self.assertRaisesRegex(migrate["Refused"], "already restored"):
                        decide(event, target, identity, occupied=occupied, completed=True)
            with self.assertRaisesRegex(migrate["Refused"], "existing destination"):
                decide(event, target, identity, occupied=True, completed=False)

    def test_an_attempt_with_no_logged_result_is_judged_by_both_paths(self):
        migrate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))
        moved = migrate["cut_off_move"]
        other = {"sha256": "changed"}
        for target, identity in ((migrate["SHARED"], {"sha256": "abc"}), (migrate["SHIM"], {"symlink": "/bin/mise"})):
            event = dict(path=str(target), backup="/backups/saved", identity=identity, action_id="attempt-1")
            with self.subTest(target=target):
                self.assertTrue(moved(event, target, observed=identity, current=None))
                self.assertFalse(moved(event, target, observed=None, current=identity))
            for observed, current in ((None, None), (identity, identity), (identity, other), (other, None), (None, other)):
                with self.subTest(target=target, observed=observed, current=current):
                    with self.assertRaisesRegex(migrate["Refused"], "/backups/saved.*attempt-1"):
                        moved(event, target, observed, current)

    def test_a_restore_attempt_returned_a_backup_only_on_its_record_or_the_files_present_place(self):
        returned = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))["returned"]
        saved, other = "/backups/saved", "/backups/other"
        for identity in ({"sha256": "abc"}, {"symlink": "/bin/mise"}):
            event = dict(path="/live/file", backup=saved, identity=identity)
            changed = {"sha256": "changed"}
            for restored, expected in (({"/live/file": saved}, True), ({"/live/file": other}, False), ({"/live/other": saved}, False), ({}, False)):
                for outcome in ("restored", "error"):  # A failed restore still lists each file it returned.
                    with self.subTest(outcome=outcome, restored=restored):
                        self.assertIs(returned(dict(outcome=outcome, restored=restored), event, None, None), expected)
            for outcome in ("absent", "refused"):
                self.assertIs(returned(dict(outcome=outcome), event, None, identity), False)
            for backup, observed, current, expected in (
                    (saved, None, identity, True), (saved, identity, None, False), (saved, None, None, False),
                    (saved, identity, identity, False), (saved, None, changed, False), (other, None, identity, False)):
                with self.subTest(outcome="cut-off", backup=backup, observed=observed, current=current):
                    entry = dict(outcome="cut-off", moves=[dict(backup="/backups/first"), dict(backup=backup)])
                    self.assertIs(returned(entry, event, observed, current), expected)

    def test_a_log_line_is_an_event_only_when_it_was_written_whole(self):
        read = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))["read_event"]
        event = dict(action="restore-mise", outcome="restored", restored={"/live/file": "/backups/saved"})
        line = json.dumps(event).encode()
        self.assertEqual(read(line), event)
        for size in range(len(line)):
            with self.subTest(size=size):
                self.assertIsNone(read(line[:size]))
        self.assertIsNone(read(b"\0" * 8))
        self.assertIsNone(read(b'{"path": "\xff'))

    def test_only_the_recorded_file_at_the_owned_path_can_move(self):
        migrate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))
        check = migrate["check_backup"]
        config, shim = migrate["SHARED"], migrate["SHIM"]
        for target, identity in ((config, {"sha256": "abc"}), (shim, {"symlink": "/bin/mise"})):
            saved = migrate["BACKUPS"] / (target.name + ".bak.20261221T010203.000000Z")
            event = dict(path=str(target), backup=str(saved), identity=identity, personal_sha256="generated")
            self.assertEqual(check(event, target, identity, False), saved)
            for edits, observed, occupied in (
                    ({"path": "other"}, identity, False),
                    ({"backup": str(saved.parent.parent / saved.name)}, identity, False),
                    ({"backup": str(saved.with_name("unrelated"))}, identity, False),
                    ({}, identity, True), ({}, None, False), ({"identity": None}, identity, False),
                    ({}, {"symlink": "/bin/replaced"}, False), ({}, {"sha256": "changed"}, False)):
                with self.subTest(target=target, edits=edits, observed=observed, occupied=occupied):
                    with self.assertRaises(migrate["Refused"]):
                        check({**event, **edits}, target, observed, occupied)

    def test_a_move_never_replaces_what_is_already_at_the_destination(self):
        migrate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))
        move, facts = migrate["move_file"], migrate["identity"]
        makers = {"file": lambda path: path.write_text(path.name), "link": lambda path: path.symlink_to(path.name + "-target")}
        for (kind, make), (other, occupy) in itertools.product(makers.items(), makers.items()):
            with self.subTest(moved=kind, occupant=other), tempfile.TemporaryDirectory() as folder:
                source, dest = Path(folder, "source"), Path(folder, "dest")
                make(source)
                occupy(dest)
                before = facts(source), facts(dest)
                with self.assertRaisesRegex(migrate["Refused"], f"existing destination {dest}"):
                    move(source, dest)
                self.assertEqual((facts(source), facts(dest)), before)
                dest.unlink()
                move(source, dest)
                self.assertEqual((facts(source), facts(dest)), (None, before[0]))

    def test_a_move_the_system_cannot_make_safely_is_refused_and_other_errors_keep_their_kind(self):
        migrate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))
        for name, kind, words in (
                ("EEXIST", migrate["Refused"], "existing destination /to aside before moving /from"),
                ("EINVAL", migrate["Refused"], "Left /from in place.*overwriting /to"),
                ("ENOSYS", migrate["Refused"], "Left /from in place.*overwriting /to"),
                ("ENOTSUP", migrate["Refused"], "Left /from in place.*overwriting /to"),
                ("EACCES", PermissionError, "/from.*/to"), ("EXDEV", OSError, "/from.*/to")):
            with self.subTest(error=name):
                failure = migrate["move_failure"](getattr(errno, name), "/from", "/to")
                self.assertIs(type(failure), kind)
                self.assertRegex(str(failure), words)

    def test_a_missing_file_is_an_error_that_names_both_paths(self):
        move = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))["move_file"]
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(FileNotFoundError, "source.*dest"):
                move(Path(folder, "source"), Path(folder, "dest"))

    def test_only_a_known_settings_file_and_a_line_it_has_are_taken_from_a_message(self):
        locate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))["fault_location"]
        known = ROOT / "dot_config/mise/config.toml"
        size = len(known.read_bytes().splitlines())
        with tempfile.NamedTemporaryFile() as other:
            for message, expected in (
                    (f"chezmoi: invalid config: {known}: [3:10] could not find 'SECRET", f"{known}, line 3"),
                    (f"WARN Error loading {known}: TOML parse error\n  [{known}:2:23]\n 2 | T = 'SECRET", f"{known}, line 2"),
                    (f"fatal: bad config line 1 in file {known}", f"{known}, line 1"),
                    (f"fatal: bad value 'SECRET' for 'core.x' in file {known}: invalid unit", str(known)),
                    (f"cannot read {known}.", str(known)),
                    (f"{known}:{size + 1}:1", str(known)),  # A number that is not a line of the file could be a setting.
                    (f"{other.name}:1:1 SECRET", None), (f"{known.parent}: SECRET", None),
                    (f"{known}-SECRET", None), ("/SECRET ~/SECRET line 1 in file /SECRET", None), ("SECRET", None), ("", None)):
                with self.subTest(message=message):
                    self.assertEqual(locate(message), expected)


RENAMEAT2 = {"x86_64": 316, "aarch64": 276}


def block_renameat2():
    """Make the kernel answer "no such call" to renameat2 in this process and its children, as an old system would."""
    steps = ((0x20, 0, 0, 0), (0x15, 0, 1, RENAMEAT2[platform.machine()]), (0x06, 0, 0, 0x50000 | errno.ENOSYS), (0x06, 0, 0, 0x7FFF0000))
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *step) for step in steps))
    program = ctypes.create_string_buffer(struct.pack("HP", len(steps), ctypes.addressof(code)))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, program):  # No new privileges, then a system call filter.
        raise OSError(ctypes.get_errno(), "cannot filter system calls")


def commit_pins(source):
    subprocess.run(["git", "add", "dot_config/mise"], cwd=source, check=True)
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "pin"], cwd=source, check=True)


@unittest.skipUnless(CHEZMOI, "needs chezmoi")
class KitPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="kp-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        # Give the offline source a real pin history without writing to the shared fixture.
        cls.source = shutil.copytree(source_tree.source(), cls.root / "source", symlinks=True)
        subprocess.run(["git", "init", "-q", cls.source], check=True)
        commit_pins(cls.source)
        cls.home = cls.root / "home"
        (cls.root / "chezmoi.yaml").write_text("data:\n  profile: personal\n")
        targets = [cls.home / name for name in (".zshenv", ".zprofile", ".zshrc", ".config/mise")]
        for t in targets:
            t.parent.mkdir(parents=True, exist_ok=True)
        cls.apply(cls.home, targets)
        (cls.home / ".config/agent-harness").mkdir(parents=True)
        (cls.home / ".config/agent-harness/op-service-token").write_text("scratch")

    def setUp(self):
        # Keep mise data, cache and project files private even when reading the shared shell config.
        self.tmp = Path(tempfile.mkdtemp(dir=self.root))
        self.shims = self.tmp / "data/shims"
        self.shims.mkdir(parents=True)
        self.home = shutil.copytree(self.home, self.tmp / "home", symlinks=True)
        # The standalone rollback command must see the same state as the scratch apply.
        (self.home / ".config/chezmoi").mkdir()
        (self.home / ".config/chezmoi/chezmoi.yaml").write_text(f'persistentState: {self.home / ".chezmoi-state"}\n')

    def private_copies(self, run, cases):
        """Run each case at the same time as others, in a home of its own. Return each case with its result."""
        def alone(case):
            host = type(self)(self._testMethodName)
            host.setUp()
            return host, run(host, *case)
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(zip(cases, pool.map(alone, cases)))

    @property
    def bin(self):
        return self.home / ".local/share/agent-kit/bin"

    @classmethod
    def apply(cls, home, targets, *, scripts=False, source=None, **env):
        done = subprocess.run([CHEZMOI, "--source", str(source or cls.source), "--config", str(cls.root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                               "--persistent-state", str(home / ".chezmoi-state"), "apply",
                               "--exclude=externals" if scripts else "--exclude=scripts,externals", *map(str, targets)],
                              capture_output=True, text=True, env=source_tree.chezmoi_env(home, **env), timeout=300)
        if done.returncode:
            raise AssertionError(done.stderr)

    def install(self):
        self.bin.mkdir(parents=True)
        (self.home / ".local/bin").mkdir(parents=True)
        stale = self.bin / "change"
        stale.write_text("#!/bin/sh\n")
        stale.chmod(0o755)
        self.apply(self.home, [self.bin, self.bin.parent / "libexec", self.home / ".config/workflows",
                               self.home / ".local/bin/change", self.home / ".local/bin/workflows"])

    def shell_env(self):
        scratch = Path(tempfile.mkdtemp(dir=self.tmp))
        return {"HOME": str(self.home), "USER": os.environ.get("USER", "u"), "TERM": "dumb", "MISE_OFFLINE": "1",
               "PATH": os.pathsep.join(map(str, (self.shims, self.bin, Path(MISE or sys.executable).parent, "/usr/bin:/bin:/usr/sbin:/sbin"))),
               "MISE_DATA_DIR": str(self.tmp / "data"), "MISE_TRUSTED_CONFIG_PATHS": str(self.root),
               "MISE_SYSTEM_CONFIG_DIR": str(self.tmp / "system"),
               "MISE_STATE_DIR": str(scratch / "state"), "MISE_CACHE_DIR": str(scratch / "cache")}

    def zsh(self, flags, command):
        args = [ZSH, flags, command] if flags.endswith("c") else [ZSH, flags]
        done = subprocess.run(args, input=None if flags.endswith("c") else command + "\nexit\n",
                              capture_output=True, text=True, env=self.shell_env(), timeout=60, cwd=str(self.tmp))
        self.assertIn(done.returncode, (0, 1), done.stderr)
        return done.stdout.strip().splitlines() if done.stdout.strip() else []

    REFRESH = 'eval "$(mise hook-env -s zsh)"; '
    SHELLS = (("-c", ""), ("-lc", ""), ("-ic", ""), ("-lic", ""), ("-ic", REFRESH), ("-lic", REFRESH), ("-i", REFRESH), ("-il", REFRESH))

    def in_shells(self, command):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [pool.submit(self.zsh, flags, prefix + command) for flags, prefix in self.SHELLS]
            return [(mode, result.result()) for mode, result in zip(self.SHELLS, results)]

    def upgrade_shim(self):
        upgrade = self.home / ".config/mise/conf.d/67_retire_workflows_shim.sh"
        self.apply(self.home, [upgrade], scripts=True, MISE_DATA_DIR=str(self.shims.parent),
                   MISE_SYSTEM_CONFIG_DIR=str(self.tmp / "system"))

    def events(self, action):
        log = self.home / ".local/state/agent-harness" / (action + ".jsonl")
        return [json.loads(line) for line in log.read_text().splitlines()]

    def assert_log(self, outcome, action="retire-workflows-shim"):
        records = self.events(action)
        record = records[-1]
        if outcome in ("removed", "restored"):
            pending = records[-2]
            self.assertEqual(pending["outcome"], "pending")
            self.assertEqual(pending["action_id"], record["action_id"])
            self.assertEqual(pending["action"], action)
            self.assertEqual(datetime.fromisoformat(pending["ts"]).utcoffset().total_seconds(), 0)
            self.assertGreaterEqual(pending["duration_ms"], 0)
            for move in pending.get("moves", [pending]):
                self.assertIn("path", move)
                self.assertIn("backup", move)
                self.assertIn("identity", move)
        self.assertEqual(record["action"], action)
        self.assertEqual(record["outcome"], outcome, record.get("error"))
        UUID(record["action_id"])
        self.assertEqual(datetime.fromisoformat(record["ts"]).utcoffset().total_seconds(), 0)
        self.assertGreaterEqual(record["duration_ms"], 0)
        return record

    def test_one_apply_creates_the_drop_in_before_retiring_the_old_config(self):
        home = self.tmp / "upgrade"
        config = home / ".config/mise"
        config.mkdir(parents=True)
        old = config / "config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        self.apply(home, [config], scripts=True, MISE_DATA_DIR=str(self.shims.parent))
        self.assertFalse(old.exists())
        self.assertTrue((config / "conf.d/00-personal.toml").is_file())
        self.home = home
        self.assert_log("removed", "retire-shared-mise-config")
        self.assert_log("absent")

    def test_render_removes_only_the_kit_from_a_multi_entry_path(self):
        source = self.tmp / "source"
        mise = source / "dot_config/mise"
        (mise / "conf.d").mkdir(parents=True)
        shutil.copy(ROOT / "dot_config/mise/conf.d/00-personal.toml.tmpl", mise / "conf.d")
        other = "{{ env.HOME }}/.local/tools"
        paths = ["{{ env.HOME }}/.local/share/agent-kit/bin", other]
        task = "agent-kit/bin/workflows"
        (mise / "config.toml").write_text("[env]\n_.path = " + json.dumps(paths) + f'\n[tasks]\ncheck = "{task}"\n')
        personal = self.home / ".config/mise/conf.d/00-personal.toml"
        self.apply(self.home, [personal], source=source)
        self.assertEqual(tomllib.loads(personal.read_text()), {"env": {"_": {"path": [other]}}, "tasks": {"check": task}})

    def pin_source(self):
        source = self.tmp / "source"
        shutil.copytree(ROOT / "dot_config/mise", source / "dot_config/mise")
        shutil.copytree(ROOT / ".chezmoitemplates", source / ".chezmoitemplates")
        (source / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/mise-migrate.py", source / "scripts")
        subprocess.run(["git", "init", "-q", source], check=True)
        return source

    def bump_after_retiring(self, commit=True):
        """Retire the old config, then change a pin in the checkout and apply it. Return the checkout, config and drop-in."""
        source = self.pin_source()
        literal = source / "dot_config/mise/config.toml"
        commit_pins(source)
        old = self.home / ".config/mise/config.toml"
        shutil.copy(literal, old)
        personal = old.parent / "conf.d/00-personal.toml"
        self.apply(self.home, [old.parent / "conf.d/66_retire_shared_config.sh"], scripts=True, source=source)
        before = personal.read_bytes()
        literal.write_text(literal.read_text().replace('gh = "latest"', 'gh = "2.50.0"'))
        if commit:
            commit_pins(source)
        self.apply(self.home, [personal], source=source)
        self.assertNotEqual(before, personal.read_bytes())
        return source, old, personal

    def test_restore_accepts_a_fresh_render_after_a_pin_bump(self):
        source, old, personal = self.bump_after_retiring()
        bumped = personal.read_bytes()
        result = self.restore(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(old.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())
        self.assertEqual(Path(self.assert_log("restored", "restore-mise")["backup"]).read_bytes(), bumped)
        self.assertFalse(personal.exists())

    def test_restore_leaves_a_drop_in_that_matches_uncommitted_edits(self):
        source, old, personal = self.bump_after_retiring(commit=False)
        edited = personal.read_bytes()
        saved = Path(self.assert_log("removed", "retire-shared-mise-config")["backup"])
        self.assertEqual(self.restore(source).returncode, 1)
        refusal = self.assert_log("refused", "restore-mise")["error"]
        self.assertIn(str(personal), refusal)
        self.assertIn(f"uncommitted edits in {source / 'dot_config/mise/config.toml'}", refusal)
        self.assertEqual(personal.read_bytes(), edited)
        self.assertTrue(saved.is_file())
        self.assertFalse(old.exists())
        # Once the edit is committed it is safe in Git, so the same restore goes ahead.
        commit_pins(source)
        result = self.restore(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(self.assert_log("restored", "restore-mise")["backup"]).read_bytes(), edited)

    def test_restore_accepts_the_recorded_drop_in_whatever_the_checkout_holds(self):
        old = self.retire_config()
        personal = old.parent / "conf.d/00-personal.toml"
        recorded = personal.read_bytes()
        source = self.pin_source()  # Nothing is committed here.
        literal = source / "dot_config/mise/config.toml"
        literal.write_text(literal.read_text().replace('gh = "latest"', 'gh = "2.50.0"'))
        result = self.restore(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(self.assert_log("restored", "restore-mise")["backup"]).read_bytes(), recorded)
        self.assertFalse(personal.exists())

    def test_restore_leaves_a_drop_in_made_by_an_uncommitted_template(self):
        self.retire_config()
        source = self.pin_source()
        commit_pins(source)
        template = source / "dot_config/mise/conf.d/00-personal.toml.tmpl"
        template.write_text(template.read_text() + "\n# uncommitted edit\n")
        personal = self.home / ".config/mise/conf.d/00-personal.toml"
        self.apply(self.home, [personal], source=source)
        edited = personal.read_bytes()
        self.assertIn(b"# uncommitted edit", edited)
        self.assertEqual(self.restore(source).returncode, 1)
        self.assertIn(f"uncommitted edits in {template}", self.assert_log("refused", "restore-mise")["error"])
        self.assertEqual(personal.read_bytes(), edited)

    def test_restore_keeps_a_file_created_after_it_checked_the_destination(self):
        source, old, personal = self.bump_after_retiring()
        saved = Path(self.assert_log("removed", "retire-shared-mise-config")["backup"])
        before = saved.read_bytes()
        # Another program writes the old path while restore waits for chezmoi, after the path was seen to be free.
        slow = self.tmp / "chezmoi"
        slow.write_text(f"#!/bin/sh\necho '# made in between' > '{old}'\nexec '{CHEZMOI}' \"$@\"\n")
        slow.chmod(0o755)
        self.assertFalse(old.exists())
        self.assertEqual(self.migrate("restore", source, CHEZMOI_EXECUTABLE=str(slow)).returncode, 1)
        self.assertEqual(old.read_text(), "# made in between\n")
        self.assertEqual(saved.read_bytes(), before)
        refusal = self.assert_log("refused", "restore-mise")
        self.assertIn(f"existing destination {old}", refusal["error"])
        self.assertEqual(refusal["restored"], {})
        # Moving that file aside is all a second try needs.
        old.rename(self.tmp / "in-between.toml")
        result = self.restore(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(old.read_bytes(), before)
        self.assertFalse(personal.exists())

    @unittest.skipUnless(sys.platform == "linux" and platform.machine() in RENAMEAT2, "needs a Linux system call filter")
    def test_restore_refuses_when_the_system_cannot_move_without_overwriting(self):
        source, old, personal = self.bump_after_retiring()
        saved = Path(self.assert_log("removed", "retire-shared-mise-config")["backup"])
        before, drop_in = saved.read_bytes(), personal.read_bytes()
        result = self.migrate("restore", source, preexec_fn=block_renameat2)
        self.assertEqual(result.returncode, 1)
        refusal = self.assert_log("refused", "restore-mise")
        self.assertIn("cannot move it without the risk of overwriting", refusal["error"])
        self.assertIn(refusal["error"].split(": ", 1)[1], result.stderr)
        self.assertEqual(refusal["restored"], {})
        self.assertFalse(old.exists())
        self.assertEqual((saved.read_bytes(), personal.read_bytes()), (before, drop_in))
        self.assertEqual(self.restore(source).returncode, 0)
        self.assertEqual(old.read_bytes(), before)

    @unittest.skipUnless(MISE, "needs mise")
    def test_rollback_preserves_chezmoi_state(self):
        old = self.home / ".config/mise/config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.apply(self.home, [old.parent], scripts=True, MISE_DATA_DIR=str(self.shims.parent))
        self.assertFalse(old.exists())
        self.assertFalse(shim.is_symlink())
        state = self.home / ".chezmoi-state"
        before = state.read_bytes()
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state.read_bytes(), before)
        self.assertTrue(shim.samefile(MISE))
        self.assertTrue(old.is_file())
        self.assertFalse((old.parent / "conf.d/00-personal.toml").exists())

    def test_upgrade_logs_absent_files(self):
        self.apply(self.home, [self.home / ".config/mise/conf.d/66_retire_shared_config.sh"], scripts=True)
        self.upgrade_shim()
        self.assert_log("absent", "retire-shared-mise-config")
        self.assert_log("absent")

    @unittest.skipUnless(MISE, "needs mise")
    def test_active_provider_keeps_its_shim(self):
        self.check_provider("21.0.0")

    @unittest.skipUnless(MISE, "needs mise")
    def test_inactive_provider_keeps_its_shim(self):
        self.check_provider("20.0.0")

    def check_provider(self, active):
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        (self.home / ".config/mise/conf.d/zz-node.toml").write_text(f'[tools]\nnode = "{active}"\n')
        binary = self.shims.parent / "installs/node/21.0.0/bin/workflows"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        inventory = subprocess.run([MISE, "ls", "--installed", "--json"], cwd=self.home, env=self.shell_env(),
                                   text=True, capture_output=True, check=True, timeout=60)
        provider, = json.loads(inventory.stdout)["node"]
        self.assertEqual(provider["active"], active == "21.0.0")
        self.upgrade_shim()
        self.assert_log("skipped-provided-by-mise")
        self.assertTrue(shim.samefile(MISE))

    def test_provider_errors_name_the_failed_mise_operation(self):
        tool = self.tmp / "mise"
        shim = self.shims / "workflows"
        shim.symlink_to(tool)
        for operation in ("ls", "bin-paths"):
            with self.subTest(operation=operation):
                tool.write_text(f'#!/bin/sh\nif [ "$1" = "{operation}" ]; then exit 7; fi\n'
                                """echo '{"node":[{"version":"21.0.0"}]}'\n""")
                tool.chmod(0o755)
                with self.assertRaisesRegex(AssertionError, f"mise {operation} exited 7"):
                    self.apply(self.home, [self.home / ".config/mise/conf.d/67_retire_workflows_shim.sh"],
                               scripts=True, MISE_DATA_DIR=str(self.shims.parent),
                               PATH=str(self.tmp) + os.pathsep + os.environ["PATH"])
                self.assertIn(f"mise {operation} exited 7", self.assert_log("error")["error"])
                self.assertTrue(shim.samefile(tool))

    def test_upgrade_preserves_an_unrelated_executable(self):
        other = self.shims / "workflows"
        other.write_text("#!/bin/sh\nexit 7\n")
        other.chmod(0o755)
        self.upgrade_shim()
        self.assert_log("skipped-not-mise")
        self.assertEqual(subprocess.run([other]).returncode, 7)

    @unittest.skipUnless(MISE, "needs mise")
    def test_upgrade_logs_an_unresolvable_link_and_stops_without_removing_it(self):
        shim = self.shims / "workflows"
        shim.symlink_to(shim)
        with self.assertRaisesRegex(AssertionError, "retire-workflows-shim.*ERROR"):
            self.upgrade_shim()
        self.assertTrue(shim.is_symlink())
        self.assertIn("OSError", self.assert_log("error")["error"])

    @unittest.skipUnless(MISE, "needs mise")
    def test_upgrade_distinguishes_a_missing_target_from_a_link_loop(self):
        shim = self.shims / "workflows"
        shim.symlink_to(self.tmp / "missing-mise")
        with self.assertRaisesRegex(AssertionError, "retire-workflows-shim.*ERROR"):
            self.upgrade_shim()
        self.assertTrue(shim.is_symlink())
        self.assertIn("FileNotFoundError", self.assert_log("error")["error"])

    @unittest.skipIf(os.geteuid() == 0, "root bypasses file permissions")
    @unittest.skipUnless(MISE, "needs mise")
    def test_permission_denied_preserves_shim_and_logs_cause(self):
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.shims.chmod(0o500)
        self.addCleanup(self.shims.chmod, 0o700)
        with self.assertRaisesRegex(AssertionError, "Permission denied"):
            self.upgrade_shim()
        self.assertTrue(shim.samefile(MISE))
        self.assertIn("PermissionError", self.assert_log("error")["error"])
        pending, failed = self.events("retire-workflows-shim")
        self.assertEqual(pending["outcome"], "pending")
        self.assertEqual(pending["action_id"], failed["action_id"])
        self.assertEqual(pending["identity"], {"symlink": MISE})
        # A logged failure is a result, so restore must not read the attempt as cut off.
        self.assertEqual(self.restore().returncode, 0)
        self.assertNotIn("cut_off", self.assert_log("absent", "restore-mise"))
        self.assertTrue(shim.samefile(MISE))

    def restore(self, source=ROOT):
        return self.migrate("restore", source)

    def migrate(self, command, source=ROOT, preexec_fn=None, **extra):
        env = {**self.shell_env(), "CHEZMOI_EXECUTABLE": CHEZMOI, **extra}
        # CI's offline wrapper needs the real binary even on the isolated shell PATH.
        if "CI_OFFLINE_REAL_CHEZMOI" in os.environ:
            env["CI_OFFLINE_REAL_CHEZMOI"] = os.environ["CI_OFFLINE_REAL_CHEZMOI"]
        return subprocess.run([sys.executable, source / "scripts/mise-migrate.py", command],
                              cwd=self.tmp, env=env, capture_output=True, text=True, timeout=60, preexec_fn=preexec_fn)

    def test_restore_without_migration_keeps_unrelated_drop_in(self):
        personal = self.home / ".config/mise/conf.d/00-personal.toml"
        personal.write_text("# unrelated\n")
        saved = self.home / ".local/state/agent-harness/backups/mise/config.toml.bak.unrecorded"
        saved.parent.mkdir(parents=True)
        saved.write_text("# unrecorded\n")
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(personal.read_text(), "# unrelated\n")
        self.assertTrue(saved.exists())
        self.assertFalse((personal.parent.parent / "config.toml").exists())
        self.assert_log("absent", "restore-mise")

    def test_hook_and_restore_never_claim_an_unrelated_drop_in(self):
        config = self.home / ".config/mise"
        old = config / "config.toml"
        shared = (ROOT / "dot_config/mise/config.toml").read_bytes()
        old.write_bytes(shared)
        personal = config / "conf.d/00-personal.toml"
        personal.write_text("# unrelated\n")
        with self.assertRaisesRegex(AssertionError, "00-personal.toml"):
            self.apply(self.home, [config / "conf.d/66_retire_shared_config.sh"], scripts=True)
        refusal = self.assert_log("refused", "retire-shared-mise-config")
        self.assertIn(str(personal), refusal["error"])
        self.assertNotIn("personal_sha256", refusal)
        self.assertEqual(self.restore().returncode, 0)
        self.assert_log("absent", "restore-mise")
        self.assertEqual(old.read_bytes(), shared)
        self.assertEqual(personal.read_text(), "# unrelated\n")

    def test_restore_rechecks_a_legacy_record_that_claimed_an_unrelated_file(self):
        config = self.home / ".config/mise"
        personal = config / "conf.d/00-personal.toml"
        personal.write_text("# unrelated\n")
        state = self.home / ".local/state/agent-harness"
        saved = state / "backups/mise/config.toml.bak.20261221T010203.000000Z"
        saved.parent.mkdir(parents=True)
        shutil.copy(ROOT / "dot_config/mise/config.toml", saved)
        action = "retire-shared-mise-config"
        event = dict(action=action, outcome="backed-up", path=str(config / "config.toml"), backup=str(saved),
                     personal_sha256=hashlib.sha256(personal.read_bytes()).hexdigest())
        (state / (action + ".jsonl")).write_text(json.dumps(event) + "\n")
        self.assertEqual(self.restore().returncode, 1)
        self.assertIn(str(personal), self.assert_log("refused", "restore-mise")["error"])
        self.assertEqual(personal.read_text(), "# unrelated\n")
        self.assertTrue(saved.is_file())
        self.assertFalse((config / "config.toml").exists())

    def test_restore_refuses_a_replaced_drop_in_before_moving_either_file(self):
        config = self.home / ".config/mise"
        old = config / "config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        self.apply(self.home, [config / "conf.d/66_retire_shared_config.sh"], scripts=True)
        saved = Path(self.assert_log("removed", "retire-shared-mise-config")["backup"])
        personal = config / "conf.d/00-personal.toml"
        personal.write_text("# replacement\n")
        self.assertEqual(self.restore().returncode, 1)
        self.assertIn(str(personal), self.assert_log("refused", "restore-mise")["error"])
        self.assertEqual(personal.read_text(), "# replacement\n")
        self.assertFalse(old.exists())
        self.assertTrue(saved.is_file())

    def retire_config(self):
        config = self.home / ".config/mise"
        old = config / "config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        self.apply(self.home, [config / "conf.d/66_retire_shared_config.sh"], scripts=True)
        return old

    def test_retry_after_an_occupied_destination_logs_a_new_attempt(self):
        old = self.retire_config()
        old.write_text("# local edit\n")
        self.assertEqual(self.restore().returncode, 1)
        refused = self.assert_log("refused", "restore-mise")
        self.assertIn("existing destination", refused["error"])
        self.assertEqual(old.read_text(), "# local edit\n")
        self.assertTrue((old.parent / "conf.d/00-personal.toml").is_file())
        old.rename(self.tmp / "local.toml")
        self.assertEqual(self.restore().returncode, 0)
        restored = self.assert_log("restored", "restore-mise")
        self.assertNotEqual(refused["action_id"], restored["action_id"])
        self.assertEqual(old.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())

    def test_a_missing_config_backup_is_not_a_completed_restore(self):
        old = self.retire_config()
        personal = old.parent / "conf.d/00-personal.toml"
        before = personal.read_bytes()
        saved = Path(self.assert_log("removed", "retire-shared-mise-config")["backup"])
        saved.unlink()
        result = self.restore()
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(saved), self.assert_log("refused", "restore-mise")["error"])
        self.assertEqual(personal.read_bytes(), before)
        self.assertFalse(old.exists())

    @unittest.skipUnless(MISE, "needs mise")
    def test_either_missing_backup_stops_the_whole_batch(self):
        old = self.retire_config()
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.upgrade_shim()
        config_backup = Path(self.assert_log("removed", "retire-shared-mise-config")["backup"])
        shim_backup = Path(self.assert_log("removed")["backup"])
        personal = old.parent / "conf.d/00-personal.toml"
        before = personal.read_bytes()
        for saved, other in ((config_backup, shim_backup), (shim_backup, config_backup)):
            with self.subTest(missing=saved):
                hidden = saved.rename(self.tmp / saved.name)
                self.assertEqual(self.restore().returncode, 1)
                self.assertIn(str(saved), self.assert_log("refused", "restore-mise")["error"])
                self.assertTrue(os.path.lexists(other))
                self.assertFalse(old.exists())
                self.assertFalse(os.path.lexists(shim))
                self.assertEqual(personal.read_bytes(), before)
                hidden.rename(saved)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses file permissions")
    @unittest.skipUnless(MISE, "needs mise")
    def test_retry_after_a_failed_shim_move_finishes_the_restore(self):
        old = self.retire_config()
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.upgrade_shim()
        saved = Path(self.assert_log("removed")["backup"])
        personal = old.parent / "conf.d/00-personal.toml"
        self.shims.chmod(0o500)
        self.addCleanup(self.shims.chmod, 0o700)
        self.assertEqual(self.restore().returncode, 1)
        failed = self.assert_log("error", "restore-mise")
        self.assertIn("PermissionError", failed["error"])
        self.assertEqual(set(failed["restored"]), {str(old)})
        self.assertFalse(personal.exists())
        self.assertTrue(saved.is_symlink())
        returned = old.read_bytes()
        self.shims.chmod(0o700)
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.assert_log("restored", "restore-mise")["restored"]), {str(shim)})
        self.assertTrue(shim.samefile(MISE))
        self.assertFalse(os.path.lexists(saved))
        self.assertEqual(old.read_bytes(), returned)
        self.assertEqual(self.restore().returncode, 0)
        self.assert_log("absent", "restore-mise")

    def drop_last_event(self, action, outcome):
        """Leave the log as a process killed just before its last write would."""
        log = self.home / ".local/state/agent-harness" / (action + ".jsonl")
        lines = log.read_text().splitlines(keepends=True)
        self.assertEqual(json.loads(lines[-1])["outcome"], outcome)
        log.write_text("".join(lines[:-1]))
        return json.loads(lines[-2])

    @unittest.skipUnless(MISE, "needs mise")
    def test_restore_returns_files_whose_move_was_cut_off_before_its_result(self):
        for kind in ("config", "shim"):
            with self.subTest(kind=kind):
                if kind == "config":
                    target, action = self.retire_config(), "retire-shared-mise-config"
                else:
                    target, action = self.shims / "workflows", "retire-workflows-shim"
                    target.symlink_to(MISE)
                    self.upgrade_shim()
                attempt = self.drop_last_event(action, "removed")
                self.assertEqual(attempt["outcome"], "pending")
                self.assertFalse(os.path.lexists(target))
                if kind == "shim":
                    # A later run finds nothing to move. It must not hide the attempt that did.
                    (self.home / ".config/chezmoi/chezmoi.yaml").write_text("data:\n  profile: personal\n")
                    self.assertEqual(self.migrate(action).returncode, 0)
                    self.assert_log("absent")
                result = self.restore()
                self.assertEqual(result.returncode, 0, result.stderr)
                restored = self.assert_log("restored", "restore-mise")
                self.assertEqual(restored["restored"], {str(target): attempt["backup"]})
                self.assertEqual(restored["cut_off"], {attempt["action_id"]: "moved"})
                if kind == "config":
                    self.assertEqual(target.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())
                else:
                    self.assertEqual(os.readlink(target), MISE)
                self.assertFalse(os.path.lexists(attempt["backup"]))

    def test_restore_leaves_a_file_whose_move_was_cut_off_before_the_rename(self):
        old = self.retire_config()
        attempt = self.drop_last_event("retire-shared-mise-config", "removed")
        Path(attempt["backup"]).rename(old)
        before = old.read_bytes()
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.assert_log("absent", "restore-mise")["cut_off"], {attempt["action_id"]: "not moved"})
        self.assertEqual(old.read_bytes(), before)
        self.assertTrue((old.parent / "conf.d/00-personal.toml").is_file())

    @unittest.skipIf(os.geteuid() == 0, "root bypasses file permissions")
    @unittest.skipUnless(MISE, "needs mise")
    def test_retry_after_a_restore_was_cut_off_before_its_result(self):
        old = self.retire_config()
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.upgrade_shim()
        self.shims.chmod(0o500)
        self.addCleanup(self.shims.chmod, 0o700)
        self.assertEqual(self.restore().returncode, 1)
        self.drop_last_event("restore-mise", "error")
        self.shims.chmod(0o700)
        returned = old.read_bytes()
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.assert_log("restored", "restore-mise")["restored"]), {str(shim)})
        self.assertTrue(shim.samefile(MISE))
        self.assertEqual(old.read_bytes(), returned)

    def tear_last_event(self, action, outcome, keep):
        """Leave the log as a process killed partway through its last write would."""
        log = self.home / ".local/state/agent-harness" / (action + ".jsonl")
        *earlier, last = log.read_bytes().splitlines(keepends=True)
        self.assertEqual(json.loads(last)["outcome"], outcome)
        log.write_bytes(b"".join(earlier) + last[:keep(len(last))])
        return log

    @unittest.skipUnless(MISE, "needs mise")
    def test_a_half_written_last_line_does_not_block_restore(self):
        cuts = {"half": lambda size: size // 2, "newline only": lambda size: size - 1}

        def run(host, kind, cut):
            keep = cuts[cut]
            (host.home / ".config/chezmoi/chezmoi.yaml").write_text("data:\n  profile: personal\n")
            if kind == "config":
                target, action = host.home / ".config/mise/config.toml", "retire-shared-mise-config"
                shutil.copy(self.source / "dot_config/mise/config.toml", target)
            else:
                target, action = host.shims / "workflows", "retire-workflows-shim"
                target.symlink_to(MISE)
            host.assertEqual(host.migrate(action, self.source).returncode, 0)
            log = host.tear_last_event(action, "removed", keep)
            # The next event must start on its own line, or neither can be read.
            host.assertEqual(host.migrate(action, self.source).returncode, 0)
            host.assertEqual(json.loads(log.read_text().splitlines()[-1])["outcome"], "absent")
            result = host.restore(self.source)
            host.assertEqual(result.returncode, 0, result.stderr)
            host.assertTrue(os.path.lexists(target))
            log = host.tear_last_event("restore-mise", "restored", keep)
            for _ in range(2):
                result = host.restore(self.source)
                host.assertEqual(result.returncode, 0, result.stderr)
                host.assertEqual(json.loads(log.read_text().splitlines()[-1])["outcome"], "absent")
            host.assertTrue(os.path.lexists(target))
            return "restored"

        for case, (_, outcome) in self.private_copies(run, list(itertools.product(("config", "shim"), cuts))):
            with self.subTest(case=case):
                self.assertEqual(outcome, "restored")

    @unittest.skipUnless(MISE, "needs mise")
    def test_a_broken_settings_file_is_not_quoted_in_the_log(self):
        settings = self.home / ".config/chezmoi/chezmoi.yaml"
        action = "retire-workflows-shim"
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        good = "data:\n  profile: personal\n"
        broken = self.home / ".config/mise/conf.d/zz-broken.toml"
        for program, path, text, line in (("chezmoi", settings, good + "  token: 'FAKESECRET123\n", 3),
                                          ("mise", broken, "[env]\nTOKEN = 'FAKESECRET123\n", 2)):
            with self.subTest(program=program):
                settings.write_text(good)
                path.write_text(text)
                # The command itself does quote the line, so the log is where it has to stop.
                direct = subprocess.run([shutil.which(program), {"chezmoi": "dump-config", "mise": "ls"}[program]], cwd=self.home,
                                        env=self.shell_env() | {k: v for k, v in os.environ.items() if k.startswith("CI_OFFLINE")},
                                        capture_output=True, text=True, timeout=60)
                self.assertNotEqual(direct.returncode, 0)
                self.assertIn("FAKESECRET123", direct.stderr)
                result = self.migrate(action)
                self.assertEqual(result.returncode, 1)
                error = self.assert_log("error", action)["error"]
                self.assertRegex(error, rf"\b{program} \S+ exited \d+ while ")
                # Enough to find the fault from the log alone.
                self.assertIn(f"{path}, line {line}.", error)
                self.assertNotIn("FAKESECRET123", error + result.stdout + result.stderr)
                self.assertEqual(os.readlink(shim), MISE)

    def assert_not_written(self, secret, result):
        self.assertNotIn(secret, result.stdout + result.stderr)
        for path in (self.home / ".local/state").rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(secret.encode(), path.read_bytes(), path.name)

    def test_no_command_the_script_runs_can_put_its_text_in_the_log(self):
        """Every child call in turn prints a secret, so a call added later is covered without a change here."""
        secret, stubs = "FAKESECRET123", self.tmp / "stubs"
        stubs.mkdir()
        path = str(stubs) + os.pathsep + self.shell_env()["PATH"]
        inventory = """case $1 in ls) echo '{"node":[{"version":"21.0.0"}]}';; esac"""
        for name, real in (("chezmoi", f'exec "{CHEZMOI}" "$@"'), ("mise", inventory),
                           ("git", f'exec "{shutil.which("git", path=self.shell_env()["PATH"])}" "$@"')):
            (stubs / name).write_text(f"""#!/bin/sh
echo "{name} $1" >> "$CALLS"
if [ "$(($(wc -l < "$CALLS")))" = "$LEAK_AT" ]; then echo "$LEAK"; echo "$LEAK" >&2; exit "$LEAK_STATUS"; fi
{real}
""")
            (stubs / name).chmod(0o755)
        # Restore runs no command while the drop-in still has its recorded bytes, so bump a pin in between.
        bumped, old, personal = self.bump_after_retiring()
        generated = personal.read_bytes()

        def run(host, command, at, leak, status):
            (host.home / ".config/chezmoi/chezmoi.yaml").write_text("data:\n  profile: personal\n")
            shutil.copy(self.source / "dot_config/mise/config.toml", host.home / ".config/mise/config.toml")
            (host.shims / "workflows").symlink_to(stubs / "mise")
            if command == "restore":
                host.assertEqual(host.migrate("retire-shared-mise-config", self.source).returncode, 0)
                (host.home / ".config/mise/conf.d/00-personal.toml").write_bytes(generated)
            calls = host.tmp / "calls"
            calls.touch()
            result = host.migrate(command, bumped if command == "restore" else self.source, PATH=path,
                                  CHEZMOI_EXECUTABLE=str(stubs / "chezmoi"), CALLS=str(calls),
                                  LEAK=leak, LEAK_STATUS=str(status), LEAK_AT=str(at))
            return result, calls.read_text().splitlines()

        # A failure, and two successes whose output has the shape one of the readers expects.
        leaks = ((secret, 1), (":" + secret, 0), (json.dumps({secret: [{"version": secret}]}), 0))
        plain = [(command, 0, "", 0) for command in ("retire-shared-mise-config", "retire-workflows-shim", "restore")]
        cases = []
        for (command, *_), (_, (result, calls)) in self.private_copies(run, plain):
            with self.subTest(command=command):
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(calls)
            cases += [(command, at, *leak) for at in range(1, len(calls) + 1) for leak in leaks]
        for (command, at, leak, status), (host, (result, calls)) in self.private_copies(run, cases):
            with self.subTest(command=command, call=calls[at - 1], number=at, leak=leak, status=status):
                host.assert_not_written(secret, result)
                if status:
                    self.assertEqual(result.returncode, 1)
                    action = "restore-mise" if command == "restore" else command
                    self.assertIn(f"{calls[at - 1]} exited {status} while ", host.assert_log("error", action)["error"])

    @unittest.skipUnless(MISE, "needs mise")
    def test_no_setting_the_script_reads_is_written_anywhere(self):
        """The real programs, with a secret in each setting in turn."""
        secret = "FAKESECRET123"
        settings, git, mise = ".config/chezmoi/chezmoi.yaml", ".gitconfig", ".config/mise/conf.d/zz-broken.toml"
        good = "data:\n  profile: personal\n"
        cases = [(settings, good + f"  token: '{secret}\n"), (settings, f"{secret}\n"),
                 (settings, f"data:\n  profile: {secret}\n"), (settings, f"data:\n  profile: {secret}\n  container: {{enabled: true}}\n"),
                 (git, f"[core]\n\tbigFileThreshold = {secret}\n\tabbrev = {secret}\n"), (mise, f"[env]\nTOKEN = '{secret}\n")]
        # Each setting's own check once, and every shape a value can have for the one setting both tables share.
        for name, others in (("container", ("cliproxyUrl", "cliproxyKeyFile", "t3Next")), ("agentKit", ())):
            shapes = [secret, f"[{secret}]", f"{{{secret}: true}}"]
            shapes += [json.dumps({"enabled": value}) for value in (secret, [secret], {secret: secret})]
            shapes += [json.dumps({"enabled": True, key: secret}) for key in others]
            cases += [(settings, good + f"  {name}: {shape}\n") for shape in shapes]

        def run(host, name, text):
            (host.home / settings).write_text(good)
            (host.home / name).write_text(text)
            shutil.copy(self.source / "dot_config/mise/config.toml", host.home / ".config/mise/config.toml")
            (host.shims / "workflows").symlink_to(MISE)
            command = "retire-shared-mise-config" if name == git else "retire-workflows-shim"
            return command, host.migrate(command, self.source)

        for (name, text), (host, (command, result)) in self.private_copies(run, cases):
            with self.subTest(file=name, text=text):
                self.assertEqual(result.returncode, 1)
                host.assert_not_written(secret, result)
                self.assertIn(host.events(command)[-1]["outcome"], ("error", "refused"))

    def test_no_apply_diff_or_status_reaches_a_personal_desktop_with_the_kit_off(self):
        """docs/mise-path.md and docs/profiles.md say so. When this fails, correct both."""
        config = self.tmp / "chezmoi.yaml"
        for kit, stopped in (("true", False), ("false", True)):
            config.write_text(f"data:\n  profile: personal\n  agentKit: {{enabled: {kit}}}\n")
            for action, target in itertools.product((("apply", "--dry-run"), ("diff",), ("status",)), (".config/mise", ".config/mise/conf.d/agent-kit.toml", ".zshenv")):
                with self.subTest(kit=kit, action=action[0], target=target):
                    result = subprocess.run([CHEZMOI, "--source", str(self.source), "--config", str(config), "--destination", str(self.home),
                                             "--persistent-state", str(self.home / ".chezmoi-state"), *action, str(self.home / target)],
                                            env=source_tree.chezmoi_env(self.home), capture_output=True, text=True, timeout=60)
                    self.assertEqual("agentEvents.engine is ts but agentKit.enabled is false" in result.stderr, stopped, result.stderr)
                    self.assertEqual(result.returncode, int(stopped))

    def test_the_config_command_works_when_run_by_hand(self):
        (self.home / ".config/chezmoi/chezmoi.yaml").write_text("data:\n  profile: personal\n")
        old = self.home / ".config/mise/config.toml"
        literal = self.source / "dot_config/mise/config.toml"
        shutil.copy(literal, old)
        self.assertNotIn("CHEZMOI_SOURCE_DIR", self.shell_env())
        result = self.migrate("retire-shared-mise-config", self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_log("removed", "retire-shared-mise-config")
        self.assertFalse(old.exists())
        result = self.restore(self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(old.read_bytes(), literal.read_bytes())

    @unittest.skipUnless(MISE, "needs mise")
    def test_retire_run_by_hand_needs_a_personal_desktop_with_the_kit_on(self):
        settings = self.home / ".config/chezmoi/chezmoi.yaml"
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        old = self.home / ".config/mise/config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        # The drop-in is on disk throughout, as it is after someone turns the kit off.
        self.assertTrue((old.parent / "conf.d/00-personal.toml").is_file())
        hosts = ["profile: personal\n  agentKit: {enabled: false}", "profile: termux", "other: 1"]
        if sys.platform == "linux":  # The container setting is refused on any other system.
            hosts.append("profile: personal\n  container: {enabled: true}")
        for host in hosts:
            settings.write_text(f"data:\n  {host}\n")
            for command in ("retire-workflows-shim", "retire-shared-mise-config"):
                with self.subTest(host=host, command=command):
                    self.assertEqual(self.migrate(command).returncode, 1)
                    self.assertIn("agentKit.enabled", self.assert_log("refused", command)["error"])
                    self.assertEqual(os.readlink(shim), MISE)
                    self.assertTrue(old.is_file())
        settings.write_text("data:\n  profile: personal\n")
        self.assertEqual(self.migrate("retire-workflows-shim").returncode, 0)
        self.assert_log("removed")
        settings.write_text("data:\n  profile: personal\n  agentKit: {enabled: false}\n")
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(shim), MISE)

    @unittest.skipUnless(MISE, "needs mise")
    def test_replaced_shim_backup_stops_restore_before_any_rename(self):
        old = self.retire_config()
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.upgrade_shim()
        event = self.assert_log("removed")
        self.assertEqual(event["identity"], {"symlink": MISE})
        saved = Path(event["backup"])
        saved.unlink()
        saved.write_text("unrelated")
        for kind in ("regular", "symlink"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    saved.unlink()
                    saved.symlink_to("other-tool")
                self.assertEqual(self.restore().returncode, 1)
                self.assertIn(str(saved), self.assert_log("refused", "restore-mise")["error"])
                self.assertFalse(os.path.lexists(shim))
                self.assertFalse(old.exists())
                self.assertTrue((old.parent / "conf.d/00-personal.toml").is_file())
                if kind == "regular":
                    self.assertEqual(saved.read_text(), "unrelated")
                else:
                    self.assertEqual(os.readlink(saved), "other-tool")

    def test_matching_uncommitted_source_and_live_edits_are_not_owned(self):
        source = self.pin_source()
        commit_pins(source)
        literal = source / "dot_config/mise/config.toml"
        edited = literal.read_bytes() + b"# uncommitted edit\n"
        literal.write_bytes(edited)
        old = self.home / ".config/mise/config.toml"
        old.write_bytes(edited)
        with self.assertRaisesRegex(AssertionError, "Check local edits"):
            self.apply(self.home, [old.parent / "conf.d/66_retire_shared_config.sh"], scripts=True, source=source)
        self.assertEqual(old.read_bytes(), edited)
        self.assertIn("local edits", self.assert_log("refused", "retire-shared-mise-config")["error"])

    def test_upgrade_never_records_a_drop_in_that_matches_uncommitted_edits(self):
        source = self.pin_source()
        commit_pins(source)
        literal = source / "dot_config/mise/config.toml"
        old = self.home / ".config/mise/config.toml"
        shutil.copy(literal, old)
        committed = old.read_bytes()
        literal.write_text(literal.read_text().replace('gh = "latest"', 'gh = "2.50.0"'))
        personal = old.parent / "conf.d/00-personal.toml"
        self.apply(self.home, [personal], source=source)
        with self.assertRaisesRegex(AssertionError, "uncommitted edits"):
            self.apply(self.home, [old.parent / "conf.d/66_retire_shared_config.sh"], scripts=True, source=source)
        self.assertEqual(old.read_bytes(), committed)
        self.assertNotIn("personal_sha256", self.assert_log("refused", "retire-shared-mise-config"))

    def test_upgrade_keeps_local_mise_edits(self):
        config = self.home / ".config/mise/config.toml"
        edited = (ROOT / "dot_config/mise/config.toml").read_text() + "# local edit\n"
        config.write_text(edited)
        with self.assertRaisesRegex(AssertionError, "Check local edits"):
            self.apply(self.home, [config.parent / "conf.d/66_retire_shared_config.sh"], scripts=True)
        self.assertEqual(config.read_text(), edited)
        self.assertIn("local edits", self.assert_log("refused", "retire-shared-mise-config")["error"])

    @unittest.skipUnless(MISE, "needs mise")
    def test_upgrade_from_a_prior_pin_and_restore_both_backups(self):
        source = self.pin_source()
        shared = source / "dot_config/mise/config.toml"
        config = self.home / ".config/mise"
        old = config / "config.toml"
        personal = config / "conf.d/00-personal.toml"
        current = (ROOT / "dot_config/mise/config.toml").read_text()
        prior = current.replace('gh = "latest"', 'gh = "2.50.0"')
        self.assertNotEqual(prior, current)
        old.write_text(prior)
        for version in (prior, current):
            shared.write_text(version)
            commit_pins(source)
        self.apply(self.home, [config / "conf.d/66_retire_shared_config.sh"], scripts=True, source=source)
        self.assertFalse(old.exists())
        backup = Path(self.assert_log("removed", "retire-shared-mise-config")["backup"])
        self.assertEqual(backup.read_text(), prior)
        self.assertRegex(backup.name, r"^config\.toml\.bak\.\d{8}T\d{6}\.\d+Z$")
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.upgrade_shim()
        self.assertTrue(Path(self.assert_log("removed")["backup"]).is_symlink())
        self.assertFalse(shim.is_symlink())
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(old.read_text(), prior)
        self.assertTrue(shim.samefile(MISE))
        self.assertFalse(personal.exists())
        restored = self.assert_log("restored", "restore-mise")
        self.assertTrue(Path(restored["backup"]).is_file())
        self.assertEqual(set(restored["restored"]), {str(old), str(shim)})
        personal.write_text("# unrelated after restore\n")
        self.assertEqual(self.restore().returncode, 0)
        self.assertEqual(personal.read_text(), "# unrelated after restore\n")

    @unittest.skipUnless(ZSH and MISE, "needs zsh and mise")
    def test_the_wrappers_resolve_first_in_every_shell_agents_use(self):
        self.install()
        # A stale workflows shim wins in a shims-first shell until the upgrade runs.
        for name in ("workflows", "chezmoi"):
            (self.shims / name).symlink_to(MISE)
        self.assertEqual(self.zsh("-lic", "command -v workflows"), [str(self.shims / "workflows")])
        self.upgrade_shim()
        self.assertTrue(Path(self.assert_log("removed")["backup"]).samefile(MISE))
        self.assertFalse(os.path.lexists(self.shims / "workflows"))
        self.assertTrue((self.shims / "chezmoi").samefile(MISE))
        provider = self.bin / "change"
        self.assertTrue(os.access(provider, os.X_OK))
        self.assertTrue((self.home / ".local/bin/workflows").samefile(self.bin / "workflows"))
        settings = tomllib.loads((self.home / ".config/workflows/workflows.toml").read_text())
        self.assertEqual(settings["providers"]["change"]["command"], str(provider))
        for mode, found in self.in_shells("command -v workflows; command -v change; print -r -- $PATH"):
            with self.subTest(mode=mode):
                paths = found.pop().split(":")
                self.assertLess(paths.index(str(self.home / ".local/bin")), paths.index(str(self.bin)))
                self.assertEqual(found[-2:], [str(self.home / ".local/bin/workflows"), str(self.home / ".local/bin/change")])

    @unittest.skipUnless(ZSH and MISE, "needs zsh and mise")
    def test_full_activation_keeps_the_op_guard_and_pinned_chezmoi_ahead_of_local_copies(self):
        self.install()
        local = self.home / ".local/bin"
        guard = self.home / ".local/share/op-shim/op"
        config = self.home / ".config/mise"
        shared = tomllib.loads((ROOT / "dot_config/mise/config.toml").read_text())
        personal = tomllib.loads((config / "conf.d/00-personal.toml").read_text())
        self.assertEqual(shared["env"].pop("_"), {"path": ["{{ env.HOME }}/.local/share/agent-kit/bin"]})
        self.assertEqual(personal, shared)
        pin = personal["tools"]["chezmoi"]
        pinned = self.tmp / "data/installs/chezmoi" / pin / "chezmoi"
        for exe in (guard, pinned, local / "op", local / "chezmoi"):
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
        project = self.tmp / "project"
        project.mkdir()
        (project / "mise.toml").write_text('[env]\n_.path = ["./bin"]\n')
        expected = list(map(str, (guard, pinned, local / "change", local / "workflows")))
        lookup = "command -v op chezmoi change workflows; "
        found = self.zsh("-il", lookup + self.REFRESH + lookup + "cd project; " + lookup + "print -r -- $PATH")
        paths = found.pop().split(":")
        self.assertEqual(found, expected * 3)
        self.assertLess(paths.index(str(self.shims)), paths.index(str(local)))

        # Upgrade an old desktop, then activate mise from bash with no zsh startup files.
        old = config / "config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        self.apply(self.home, [config / "conf.d/66_retire_shared_config.sh"], scripts=True)
        self.assertFalse(old.exists())
        # Bash inherits both providers directly. Mise must preserve their relative order,
        # including the stale kit-first order that only a harness restart can correct.
        command = 'printf "%s\\n" "$PATH"; eval "$(mise env -s bash)" && command -v op chezmoi change workflows'
        for first, second in ((local, self.bin), (self.bin, local)):
            with self.subTest(first=first):
                env = self.shell_env()
                env["PATH"] = env["PATH"].replace(str(self.bin), os.pathsep.join(map(str, (first, second))))
                bash = subprocess.run(["bash", "--noprofile", "--norc", "-c", command], cwd=self.tmp,
                                      env=env, text=True, capture_output=True, check=True, timeout=60)
                inherited, *found = bash.stdout.splitlines()
                self.assertEqual(inherited, env["PATH"])
                self.assertIn(str(self.bin), inherited.split(os.pathsep))
                self.assertEqual(found, list(map(str, (guard, pinned, first / "change", first / "workflows"))), bash.stderr)

    @unittest.skipUnless(ZSH and MISE, "needs zsh and mise")
    def test_where_the_wrapper_folder_is_absent_change_is_not_found_and_workflows_is_not_the_kits(self):
        for mode, found in self.in_shells('print -r -- "change=$(command -v change)" "workflows=$(command -v workflows)"'):
            with self.subTest(mode=mode):
                self.assertTrue(found[-1].startswith("change= workflows="), found)
                self.assertNotIn(str(self.bin), found[-1])

    @unittest.skipUnless(ZSH and MISE, "needs zsh and mise")
    def test_personal_zsh_loads_the_mise_drop_ins_and_disables_the_rust_provider(self):
        disabled = tomllib.loads("tools = " + self.zsh("-c", "mise settings get disable_tools")[0])["tools"]
        self.assertIn("lean-change", disabled)
        if sys.platform == "linux":
            self.assertIn("rust", disabled)
            self.assertIn("pi", disabled)

        tools = self.zsh("-il", self.REFRESH + "mise config ls --json")
        configured = {tool for config in json.loads("\n".join(tools)) for tool in config["tools"]}
        for tool in ("chezmoi", "npm:@tobilu/qmd", "npm:@opencode/browse", "github:kenn-io/agentsview", "antigravity-cli"):
            self.assertIn(tool, configured)


if __name__ == "__main__":
    unittest.main()

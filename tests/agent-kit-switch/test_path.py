"""The kit's `workflows` and the intent CLI `change` win on PATH after an upgrade, in the shells agents use, started from a PATH that has a shims folder FIRST
(the shape of the agent harness's own PATH). On the personal profile nothing on PATH is named `lean-change`: the Rust program is not installed there.

Fresh Bash and zsh processes with inherited kit and shim paths in a throwaway HOME: the source's own zsh startup files, mise config and the personal-only agent-kit.toml rendered by
the real chezmoi, the complete zshrc and the real mise. Each case requires only the tools it runs.
"""
import hashlib
import json
import os
import runpy
import shutil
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

    def test_recovery_checks_both_ends_of_a_partly_completed_restore(self):
        migrate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))
        decide = migrate["recovery_decision"]
        config, shim = migrate["SHARED"], migrate["SHIM"]
        def move(path, identity):
            return dict(path=str(path), backup=str(migrate["BACKUPS"] / (path.name + ".bak.1")), identity=identity)
        old = move(config, {"sha256": "original"})
        link = move(shim, {"symlink": "/bin/mise"})
        first = (old, None, old["identity"])
        last = (link, link["identity"], None)
        outcome, details = decide("restore-mise", [first, last])
        self.assertEqual(outcome, "error")
        self.assertEqual(details["completed"], {str(config): old["backup"]})
        self.assertIn("Interrupted after 1 of 2", details["error"])
        self.assertEqual(decide("restore-mise", [first, (link, None, link["identity"])]),
                         ("restored", {"reconciled": True}))
        for source, dest in ((None, None), (link["identity"], link["identity"]), (None, {"symlink": "other"})):
            with self.subTest(source=source, dest=dest), self.assertRaises(migrate["Refused"]):
                decide("restore-mise", [first, (link, source, dest)])


class ExclusiveMove(unittest.TestCase):
    def test_exclusive_move_itself_cannot_replace_an_existing_destination(self):
        migrate = runpy.run_path(str(ROOT / "scripts/mise-migrate.py"))
        with tempfile.TemporaryDirectory() as directory:
            source, dest = Path(directory) / "source", Path(directory) / "dest"
            source.write_bytes(b"original")
            dest.write_bytes(b"concurrent")
            with self.assertRaisesRegex(migrate["Refused"], "overwrite"):
                migrate["move_exclusive"](source, dest)
            self.assertEqual(source.read_bytes(), b"original")
            self.assertEqual(dest.read_bytes(), b"concurrent")
            link = Path(directory) / "shim"
            link.symlink_to("mise")
            with self.assertRaisesRegex(migrate["Refused"], "overwrite"):
                migrate["move_exclusive"](link, dest)
            self.assertEqual(os.readlink(link), "mise")
            self.assertEqual(dest.read_bytes(), b"concurrent")


@unittest.skipUnless(CHEZMOI, "needs chezmoi")
class KitPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="kp-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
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

    @property
    def bin(self):
        return self.home / ".local/share/agent-kit/bin"

    @classmethod
    def apply(cls, home, targets, *, scripts=False, source=None, **env):
        done = subprocess.run([CHEZMOI, "--source", str(source or source_tree.source()), "--config", str(cls.root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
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
            if record.get("reconciled"):
                self.assertEqual(pending["action_id"], record["reconciles_action_id"])
                self.assertNotEqual(pending["action_id"], record["action_id"])
            else:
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
        (mise / "config.toml").write_text("[env]\n_.path = " + json.dumps(paths) + "\n")
        personal = self.home / ".config/mise/conf.d/00-personal.toml"
        self.apply(self.home, [personal], source=source)
        self.assertEqual(tomllib.loads(personal.read_text()), {"env": {"_": {"path": [other]}}})

    def test_restore_accepts_a_fresh_render_after_a_pin_bump(self):
        source = self.tmp / "source"
        mise = source / "dot_config/mise"
        shutil.copytree(ROOT / "dot_config/mise", mise)
        shutil.copytree(ROOT / ".chezmoitemplates", source / ".chezmoitemplates")
        (source / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/mise-migrate.py", source / "scripts")
        literal = mise / "config.toml"
        old = self.home / ".config/mise/config.toml"
        shutil.copy(literal, old)
        personal = old.parent / "conf.d/00-personal.toml"
        self.apply(self.home, [old.parent / "conf.d/66_retire_shared_config.sh"], scripts=True, source=source)
        before = personal.read_bytes()
        literal.write_text(literal.read_text().replace('gh = "latest"', 'gh = "2.50.0"'))
        self.apply(self.home, [personal], source=source)
        bumped = personal.read_bytes()
        self.assertNotEqual(before, bumped)
        result = self.restore(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(old.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())
        self.assertEqual(Path(self.assert_log("restored", "restore-mise")["backup"]).read_bytes(), bumped)
        self.assertFalse(personal.exists())

    @unittest.skipUnless(MISE, "needs mise")
    def test_rollback_rearms_both_hooks_for_reapply_with_the_same_state(self):
        old = self.home / ".config/mise/config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        personal = old.parent / "conf.d/00-personal.toml"
        for attempt in (1, 2):
            self.apply(self.home, [old.parent], scripts=True, MISE_DATA_DIR=str(self.shims.parent))
            self.assertFalse(old.exists())
            self.assertFalse(shim.is_symlink())
            self.assertTrue(personal.is_file())
            for action in ("retire-shared-mise-config", "retire-workflows-shim"):
                self.assertEqual(sum(e["outcome"] == "removed" for e in self.events(action)), attempt)
            if attempt == 1:
                result = self.restore()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(shim.samefile(MISE))
                self.assertTrue(old.is_file())
                self.assertFalse(personal.exists())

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

    def restore(self, source=ROOT):
        env = {**self.shell_env(), "CHEZMOI_EXECUTABLE": CHEZMOI}
        # CI's offline wrapper needs the real binary even on the isolated shell PATH.
        if "CI_OFFLINE_REAL_CHEZMOI" in os.environ:
            env["CI_OFFLINE_REAL_CHEZMOI"] = os.environ["CI_OFFLINE_REAL_CHEZMOI"]
        return subprocess.run([sys.executable, source / "scripts/mise-migrate.py", "restore"],
                              cwd=self.tmp, env=env, capture_output=True, text=True, timeout=60)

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

    def interrupt_after_pending(self, action):
        # Recreate the journal at a crash between the synced intent and the final log write.
        log = self.home / ".local/state/agent-harness" / (action + ".jsonl")
        pending, final = self.events(action)
        self.assertEqual(pending["outcome"], "pending")
        self.assertEqual(pending["action_id"], final["action_id"])
        log.write_text(json.dumps(pending) + "\n")
        return pending

    def retire_config(self):
        config = self.home / ".config/mise"
        old = config / "config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        self.apply(self.home, [config / "conf.d/66_retire_shared_config.sh"], scripts=True)
        return old

    def test_restore_reconciles_both_completed_moves_without_a_final_log_entry(self):
        old = self.retire_config()
        action = "retire-shared-mise-config"
        pending = self.interrupt_after_pending(action)
        self.assertEqual(pending["identity"]["sha256"], hashlib.sha256(Path(pending["backup"]).read_bytes()).hexdigest())
        self.assertEqual(self.restore().returncode, 0)
        self.assertTrue(self.assert_log("removed", action)["reconciled"])
        restored = self.interrupt_after_pending("restore-mise")
        self.assertEqual(self.restore().returncode, 0)
        self.assertTrue(self.assert_log("restored", "restore-mise")["reconciled"])
        for log in (action, "restore-mise"):
            self.assertEqual(len({entry["action_id"] for entry in self.events(log)}), 2)
        self.assertEqual(self.restore().returncode, 0)
        self.assert_log("absent", "restore-mise")
        self.assertEqual(old.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())
        self.assertTrue(Path(restored["backup"]).is_file())

    def test_torn_tail_preserves_the_journal_and_recovers_the_synced_pending_move(self):
        old = self.retire_config()
        action = "retire-shared-mise-config"
        self.interrupt_after_pending(action)
        state = self.home / ".local/state/agent-harness"
        journal = state / (action + ".jsonl")
        torn = journal.read_bytes() + b'{"action":"retire-shared-mise-config","outcome":"remo'
        journal.write_bytes(torn)
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.assert_log("removed", action)["reconciled"])
        archived, = (state / "backups/mise").glob(journal.name + ".bak.*")
        self.assertEqual(archived.read_bytes(), torn)
        self.assertEqual(old.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())

    def test_corrupt_interior_line_stops_restore_without_touching_the_journal(self):
        old = self.retire_config()
        action = "retire-shared-mise-config"
        saved = Path(self.assert_log("removed", action)["backup"])
        journal = self.home / ".local/state/agent-harness" / (action + ".jsonl")
        corrupt = journal.read_bytes().replace(b"\n", b'\n{"action":\n', 1)
        journal.write_bytes(corrupt)
        self.assertEqual(self.restore().returncode, 1)
        self.assertIn("Corrupt journal", self.assert_log("refused", "restore-mise")["error"])
        self.assertEqual(journal.read_bytes(), corrupt)
        self.assertTrue(saved.exists())
        self.assertFalse(old.exists())
        self.assertTrue((old.parent / "conf.d/00-personal.toml").exists())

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

    @unittest.skipUnless(MISE, "needs mise")
    def test_restore_resumes_after_the_config_has_already_returned(self):
        old = self.retire_config()
        shim = self.shims / "workflows"
        shim.symlink_to(MISE)
        self.upgrade_shim()
        self.assertEqual(self.restore().returncode, 0)
        pending = self.interrupt_after_pending("restore-mise")
        shim.rename(pending["restored"][str(shim)])
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(shim.samefile(MISE))
        self.assertEqual(old.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())
        self.assertEqual(self.events("restore-mise")[1]["completed"], {str(old): pending["restored"][str(old)]})
        self.assertEqual(self.assert_log("restored", "restore-mise")["restored"], {str(shim): pending["restored"][str(shim)]})
        self.assertEqual(self.restore().returncode, 0)
        self.assert_log("absent", "restore-mise")

    def test_restore_resumes_after_backing_up_only_the_drop_in(self):
        old = self.retire_config()
        self.assertEqual(self.restore().returncode, 0)
        pending = self.interrupt_after_pending("restore-mise")
        # The first rename happened, the second did not.
        old.rename(pending["restored"][str(old)])
        personal_backup = Path(pending["backup"])
        original = personal_backup.read_bytes()
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(old.read_bytes(), (ROOT / "dot_config/mise/config.toml").read_bytes())
        self.assertEqual(personal_backup.read_bytes(), original)
        self.assertIn("Interrupted after 1 of 2", self.events("restore-mise")[1]["error"])
        self.assert_log("restored", "restore-mise")

    def test_a_retry_before_the_first_rename_rechecks_local_edits(self):
        old = self.retire_config()
        action = "retire-shared-mise-config"
        pending = self.interrupt_after_pending(action)
        Path(pending["backup"]).rename(old)
        old.write_text("# local edit\n")
        result = self.restore()
        self.assertEqual(result.returncode, 1)
        self.assert_log("refused", "restore-mise")
        self.assertEqual(old.read_text(), "# local edit\n")
        self.assertTrue((old.parent / "conf.d/00-personal.toml").is_file())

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
        source = self.tmp / "source"
        mise = source / "dot_config/mise"
        mise.mkdir(parents=True)
        shared = mise / "config.toml"
        config = self.home / ".config/mise"
        old = config / "config.toml"
        personal = config / "conf.d/00-personal.toml"
        current = (ROOT / "dot_config/mise/config.toml").read_text()
        prior = current.replace('gh = "latest"', 'gh = "2.50.0"')
        self.assertNotEqual(prior, current)
        old.write_text(prior)
        subprocess.run(["git", "init", "-q", source], check=True)
        for version in (prior, current):
            shared.write_text(version)
            subprocess.run(["git", "add", "dot_config/mise/config.toml"], cwd=source, check=True)
            subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                            "-c", "commit.gpgsign=false", "commit", "-qm", "pin"], cwd=source, check=True)
        (source / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/mise-migrate.py", source / "scripts")
        script = "66_retire_shared_config.sh"
        (mise / "conf.d").mkdir()
        shutil.copy(ROOT / "dot_config/mise/conf.d" / ("run_once_after_" + script), mise / "conf.d")
        shutil.copy(ROOT / "dot_config/mise/conf.d/00-personal.toml.tmpl", mise / "conf.d")
        self.apply(self.home, [config / "conf.d" / script], scripts=True, source=source)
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
        self.assertIn(f'command = "{provider}"', (self.home / ".config/workflows/workflows.toml").read_text())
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

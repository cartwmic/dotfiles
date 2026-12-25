"""Drive the deployed preflight and the selected-suite entry point in disposable Git repositories."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT = Path("dot_local/share/agent-harness/workflow_clients/tier0-preflight.py")
CONFIG = Path("scripts/tier0-preflight.json")


class Preflight(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.repo = self.state / "repo with spaces"
        self.repo.mkdir()
        self.log = self.state / "logs/runs.jsonl"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.state), TIER0_PREFLIGHT_LOG=str(self.log),
                        GIT_CONFIG_GLOBAL=os.devnull, **({"GIT_CONFIG_SYSTEM": os.environ["GIT_CONFIG_SYSTEM"]} if os.environ.get("GIT_CONFIG_SYSTEM") else {"GIT_CONFIG_NOSYSTEM": "1"}))
        self.env.pop("TIER0_PREFLIGHT_SKIP", None)
        self.git("init", "-q", "-b", "main")
        (self.repo / "README").write_text("clean\n")
        self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                                       cwd=self.repo, env=self.env, text=True).strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "snapshot")

    def check(self, *args, caught=(), bypass=False, suite=False):
        cmd = ["scripts/ci-suite", "tests/absent"] if suite else [sys.executable, "-IB", ROOT / PREFLIGHT, *args]
        before = self.log.read_text().splitlines() if self.log.exists() else []
        env = dict(self.env)
        if bypass:
            env["TIER0_PREFLIGHT_SKIP"] = "1"
        result = subprocess.run(cmd, cwd=self.repo, env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, int(bool(caught)), result.stderr)
        after = self.log.read_text().splitlines()
        self.assertEqual(after[:-1], before)
        row = json.loads(after[-1])
        self.assertEqual(row["outcome"], "bypassed" if bypass else "failed" if caught else "passed")
        self.assertCountEqual(row["caught"], caught)
        self.assertIsInstance(row["elapsed_ms"], int)
        for name in caught:
            self.assertIn(name, result.stderr)
        return result.stderr

    def test_generic_repository_checks_the_whole_branch_and_logs_bypass(self):
        base = self.git("rev-parse", "HEAD")
        self.check("--base", base)
        (self.repo / "README").write_text("bad " + "\n")
        self.commit()
        (self.repo / "later").write_text("clean\n")
        self.commit()
        self.check("--base", base, caught=["git-diff"])
        self.check("--base", base, bypass=True)
        self.check("--base", base, caught=["git-diff"])

    def test_default_remote_branch_and_unresolved_conflict(self):
        # The default branch cleaned up whitespace after this feature forked.
        readme = self.repo / "README"
        readme.write_text("old " + "\n")
        self.commit()
        fork = self.git("rev-parse", "HEAD")
        self.git("switch", "-qc", "trunk")
        readme.write_text("cleaned upstream\n")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/trunk", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.git("switch", "-q", "main")
        (self.repo / "feature").write_text("new\n")
        self.commit()
        (self.repo / "feature").write_text("updated\n")
        self.commit()
        self.check()
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["base"], fork)

        readme.write_text("changed locally\n")
        self.commit()
        with self.assertRaises(subprocess.CalledProcessError) as failed:
            self.git("merge", "--no-edit", "trunk")
        self.assertEqual(failed.exception.returncode, 1)
        self.assertIn("README", self.git("ls-files", "--unmerged"))
        self.assertIn("Resolve the unmerged paths", self.check(caught=["git-diff"]))

    def test_git_checks_index_and_worktree_without_staging_anything(self):
        new = self.repo / "new file"
        new.write_text("bad " + "\n")
        self.check(caught=["git-diff"])
        new.unlink()
        path = self.repo / "README"
        path.write_text("bad " + "\n")
        self.check(caught=["git-diff"])
        self.git("add", "README")
        path.write_text("clean\n")
        self.check(caught=["git-diff"])
        self.assertEqual(self.git("status", "--porcelain"), "MM README")

    def test_real_selected_suite_stops_on_all_three_rules(self):
        # Copy tracked files, including the rulebook and its executable proofs.
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT, text=True)
        for name in names.split("\0")[:-1]:
            dest = self.repo / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, dest, follow_symlinks=False)
        self.git("add", "-A")
        self.git("commit", "--amend", "-qm", "initial checkout")
        self.check()
        (self.repo / "tests/test_wait.py").write_text("import time\ntime.s" "leep(2)\n")
        bad_id = "S-LEAD-" + "999999"
        with (self.repo / "dot_local/share/agent-harness/seats/lead.md").open("a") as f:
            f.write(f"\nSee {bad_id}.\n")
        (self.repo / "README").write_text("bad " + "\n")
        errors = self.check(suite=True, caught=["timing-waits", "seat-rules", "seat-policy", "git-diff"])
        self.assertIn("tests/test_wait.py", errors)
        self.assertIn(f"cites {bad_id}", errors)
        self.assertIn("cites a bare rule id", errors)
        self.assertIn("trailing whitespace", errors)

    def test_native_workers_only_run_their_assigned_tests(self):
        # The change workflow gates the whole head before either worker starts.
        # Use the real runner with an empty suite so discovery must fail on both legs.
        for name in (PREFLIGHT, Path("scripts/ci-suite"), Path("scripts/ci-par.py")):
            (self.repo / name.parent).mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, self.repo / name)
        suite = "tests/t3-workflows"
        (self.repo / suite).mkdir(parents=True)
        self.commit()
        (self.repo / "README").write_text("bad " + "\n")

        def run(*args):
            return subprocess.run(["scripts/ci-suite", *args], cwd=self.repo, env=self.env,
                                  capture_output=True, text=True, timeout=30)

        for leg in ("1/2", "2/2"):
            result = run("--change-shard", leg, suite)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(f"could not list tests in {suite}", result.stdout)
            self.assertIn(f"FAILED (change shard {leg}:", result.stdout)
            self.assertFalse(self.log.exists(), result.stderr)
        for args in ((suite,), ("--change-shard", "1/2", "tests/other"),
                     ("--change-shard", "3/3", suite), ("--change-shard", "1/2", suite, "extra")):
            result = run(*args)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("trailing whitespace", result.stderr)
            self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["caught"], ["git-diff"])

    def test_base_rules_cannot_disappear_or_escape_the_repo(self):
        (self.repo / CONFIG.parent).mkdir()
        (self.repo / CONFIG).write_text(json.dumps({"timing": ["scripts/lint-timing-waits"]}))
        shutil.copy2(ROOT / "scripts/lint-timing-waits", self.repo / "scripts")
        self.commit()
        base = self.git("rev-parse", "HEAD")
        (self.repo / CONFIG).write_text(json.dumps({"different": ["scripts/lint-timing-waits"]}))
        self.check("--base", base, caught=["config"])
        (self.repo / CONFIG).unlink()
        self.check("--base", base, caught=["config"])
        (self.repo / "outside").symlink_to(ROOT / "scripts/lint-timing-waits")
        (self.repo / CONFIG).write_text(json.dumps({"timing": ["scripts/lint-timing-waits"], "extra": ["outside"]}))
        self.check("--base", base, caught=["config"])

    def test_only_the_rulebook_check_can_replace_the_retired_command(self):
        (self.repo / CONFIG.parent).mkdir()
        config = self.repo / CONFIG
        config.write_text(json.dumps({"seat-rules": ["tests/vouch/rule_tiers.py", "check"]}))
        self.commit()
        base = self.git("rev-parse", "HEAD")
        (self.repo / "scripts/rules.py").write_text("raise SystemExit(0)\n")
        config.write_text(json.dumps({"seat-rules": ["scripts/rules.py", "check"]}))
        self.check("--base", base)
        config.write_text(json.dumps({"seat-rules": ["scripts/rules.py", "report"]}))
        self.check("--base", base, caught=["config"])

    def test_change_core_only_imports_inward(self):
        core = self.repo / "dot_local/share/agent-harness/change"
        core.mkdir(parents=True)
        review = core / "review.ts"
        review.write_text('import type { Intent } from "./intent.ts";\n')
        self.check()
        for text in ['import "node:fs"', 'import {\n appendAction\n} from "./actionlog.ts"',
                     'export * from "../seats/load-bars.ts"', 'const late = import(target)']:
            with self.subTest(text=text):
                review.write_text(text + "\n")
                self.assertIn("review.ts", self.check(caught=["boundaries"]))
        review.unlink()
        (core / "actionlog.py").write_text("from ..other import client\n")
        self.assertIn("..other", self.check(caught=["boundaries"]))

    def test_malformed_config_is_a_recorded_failure(self):
        (self.repo / CONFIG.parent).mkdir()
        (self.repo / CONFIG).write_text("{")
        self.check(caught=["config"])


if __name__ == "__main__":
    unittest.main()

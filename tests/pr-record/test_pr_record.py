"""Black-box test for dot_local/bin/executable_pr-record, the shim that prints a PR's agent record path and fills the record from a description.

The shim execs `node` on $HOME/git/coordinator/scripts/pr-record.ts. Here HOME is a scratch directory that holds that path,
`node` is a stand-in that calls `gh` the way the real command reads a PR, and `gh` records the environment it was started with.
Nothing reaches GitHub, the coordinator checkout or the real home directory.

    python3 -m unittest discover -s tests/pr-record -v
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHIM = ROOT / "dot_local/bin/executable_pr-record"

FAKE_GH = r'''#!/bin/sh
printf 'urgent=%s caller=%s\n' "${GH_URGENT-unset}" "${GH_CALLER-unset}" >> "$FAKE_GH_ENV_LOG"
exit 0
'''

FAKE_NODE = r'''#!/bin/sh
# Stands in for node. The real check reads the PR through gh, so this makes the same kind of gh call.
exec gh pr view 1 --repo cartwmic/dotfiles --json body
'''


class ShimGhEnvironment(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pr-record-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.bin / "agent-refuse").symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")  # the shims refuse through it
        for name, text in (("gh", FAKE_GH), ("node", FAKE_NODE)):
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        self.home = self.dir / "home"
        (self.home / "git/coordinator/scripts").mkdir(parents=True)
        (self.home / "git/coordinator/scripts/pr-record.ts").write_text("// stand-in: the fake node does not read it\n", encoding="utf-8")
        self.env_log = self.dir / "gh-env.log"

    def run_shim(self):
        # Built from scratch, so no GH_URGENT or GH_CALLER leaks in from the shell that runs the tests.
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.home), "FAKE_GH_ENV_LOG": str(self.env_log)}
        return subprocess.run(["sh", str(SHIM), "import", "dotfiles#1"], env=env, capture_output=True, text=True, timeout=60)

    def test_the_gh_call_made_under_the_shim_is_urgent_and_names_the_command(self):
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_log.read_text(encoding="utf-8").splitlines(), ["urgent=1 caller=pr-record"])

    def test_a_missing_coordinator_script_is_exit_2_with_the_fix(self):
        (self.home / "git/coordinator/scripts/pr-record.ts").unlink()
        result = self.run_shim()
        self.assertEqual(result.returncode, 2)
        self.assertIn("pr-record.ts is missing: pull ~/git/coordinator", result.stderr)


class PersonalProfile(unittest.TestCase):
    """On the personal profile `path` and `src-path` are answered by the shim itself, with no coordinator checkout and no node. The scratch home holds
    no git/coordinator, and the stand-in `node` fails the test if it is ever started."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pr-record-personal-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.bin / "agent-refuse").symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")
        self.tripwire = self.dir / "node-was-started"
        (self.bin / "node").write_text('#!/bin/sh\necho started > "%s"\nexit 99\n' % self.tripwire)
        (self.bin / "node").chmod(0o755)
        self.home = self.dir / "home"
        (self.home / ".local/share/agent-harness/hooks").mkdir(parents=True)
        (self.home / ".local/share/agent-harness/hooks/profile").write_text("personal\n")
        self.guard = self.dir / "guard.jsonl"

    def run_shim(self, *args, **extra):
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.home), "AGENT_HARNESS_GUARD_LOG": str(self.guard)}
        env.update(extra)
        return subprocess.run(["sh", str(SHIM), *args], env=env, capture_output=True, text=True, timeout=60)

    def rows(self):
        return [json.loads(line) for line in self.guard.read_text().splitlines()] if self.guard.exists() else []

    def default_dir(self):
        return str(self.home / ".local/share/agent-traces")

    def test_path_and_src_path_name_the_record_and_its_source_in_the_review_folder(self):
        for ref in ("dotfiles#1", "cartwmic/dotfiles#1", "https://github.com/cartwmic/dotfiles/pull/1", "https://github.com/cartwmic/dotfiles/pull/1/files?x=1#y"):
            with self.subTest(ref=ref):
                record = self.run_shim("path", ref)
                self.assertEqual((record.returncode, record.stdout), (0, self.default_dir() + "/emitted/review/dotfiles#1/pr-record.md\n"), record.stderr)
                source = self.run_shim("src-path", ref)
                self.assertEqual((source.returncode, source.stdout), (0, self.default_dir() + "/emitted/review/dotfiles#1/body.src.md\n"), source.stderr)
        self.assertFalse(self.tripwire.exists())

    def test_the_owner_is_dropped_from_the_item_name_and_a_foreign_owner_is_allowed(self):
        self.assertEqual(self.run_shim("path", "someone/else#12").stdout, self.default_dir() + "/emitted/review/else#12/pr-record.md\n")

    def test_the_traces_dir_comes_from_the_environment_with_trailing_slashes_stripped(self):
        done = self.run_shim("path", "dotfiles#3", AGENT_TRACES_DIR="/var/traces//")
        self.assertEqual(done.stdout, "/var/traces/emitted/review/dotfiles#3/pr-record.md\n")
        self.assertEqual(self.run_shim("src-path", "dotfiles#3", AGENT_TRACES_DIR="").stdout, self.default_dir() + "/emitted/review/dotfiles#3/body.src.md\n")

    def test_bad_input_is_exit_2_through_agent_refuse(self):
        cases = {"usage": [(), ("path",), ("path", "dotfiles#1", "extra"), ("frob", "dotfiles#1"), ("path", "--body-file", "f", "dotfiles#1"),
                           ("src-path", "dotfiles#1", "--body-file", "f")],
                 "bad-ref": [("path", "a/b/c#1"), ("path", "dotfiles"), ("path", "dotfiles#"), ("path", "https://github.com/o/r/pull/1x"), ("src-path", "x#1\ny")]}
        count = 0
        for rule, argvs in cases.items():
            for argv in argvs:
                with self.subTest(argv=argv):
                    done = self.run_shim(*argv)
                    self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
                    count += 1
                    self.assertEqual(self.rows()[-1]["rule"], rule)
                    self.assertEqual(self.rows()[-1]["exit"], 2)
        self.assertEqual(len(self.rows()), count)
        self.assertFalse(self.tripwire.exists())

    def test_import_is_unsupported_and_says_so(self):
        done = self.run_shim("import", "dotfiles#1")
        self.assertEqual(done.returncode, 2)
        self.assertIn("not supported on the personal profile", done.stderr)
        self.assertEqual([row["rule"] for row in self.rows()], ["import-unsupported"])
        self.assertFalse(self.tripwire.exists())

    def test_the_environment_profile_beats_the_file_both_ways(self):
        (self.home / ".local/share/agent-harness/hooks/profile").write_text("axon-work-computer\n")
        self.assertEqual(self.run_shim("path", "dotfiles#1", AGENT_HARNESS_PROFILE="personal").returncode, 0)  # personal, answered by the shim
        self.assertFalse(self.tripwire.exists())
        (self.home / ".local/share/agent-harness/hooks/profile").write_text("personal\n")
        done = self.run_shim("path", "dotfiles#1", AGENT_HARNESS_PROFILE="axon-work-computer")  # work: the coordinator checkout, which is missing here
        self.assertEqual(done.returncode, 2)
        self.assertIn("pr-record.ts is missing", done.stderr)

    def test_no_profile_file_is_the_work_behaviour(self):
        (self.home / ".local/share/agent-harness/hooks/profile").unlink()
        done = self.run_shim("path", "dotfiles#1")
        self.assertEqual(done.returncode, 2)
        self.assertIn("pr-record.ts is missing", done.stderr)


if __name__ == "__main__":
    unittest.main()

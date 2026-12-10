"""The personal profile of ci-main-status has no coordinator: no `coordinator` row in the table, no coordinator ledger, no journal read.

Each test runs the script as the personal profile (AGENT_HARNESS_PROFILE) in a scratch HOME that holds the coordinator's ledger as a tripwire: a stand-in that
writes a marker file when it is run. The same call as the work profile (the other value) is the contrast.

    python3 tests/ci-main-status/test_personal_profile.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import test_ci_main_status as base

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_ci-main-status"

FAKE_GH = """#!/bin/sh
echo "$@" >> "$FAKE_GH_LOG"
echo "gh: fake, no network" >&2
exit 1
"""


class PersonalProfile(unittest.TestCase):
    started = False   # has the script been started for real in this process?

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ci-main-status-personal-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.home = self.dir / "home"
        self.marker = self.dir / "ledger-ran"
        self.gh_log = self.dir / "gh.log"
        trap = '#!/bin/sh\necho "$0 $*" >> "%s"\necho "the ask does not name this PR"\nexit 1\n' % self.marker
        self.stub = self.dir / "stub-ledger"
        self.stub.write_text(trap)
        self.stub.chmod(0o755)
        self.state = self.dir / "coordinator-state"
        for ledger in (self.state / "pane-bin/ledger", self.home / ".local/share/coordinator/pane-bin/ledger"):
            ledger.parent.mkdir(parents=True)
            shutil.copy(self.stub, ledger)
        (self.dir / "bin").mkdir()
        (self.dir / "bin/gh").write_text(FAKE_GH)
        (self.dir / "bin/gh").chmod(0o755)
        self.owner_log = self.dir / "owner.jsonl"

    def run_script(self, *args, profile="personal", **extra):
        env = {k: v for k, v in os.environ.items() if k not in ("LEDGER_BIN", "COORDINATOR_STATE_DIR")}
        env.update(AGENT_HARNESS_PROFILE=profile, HOME=str(self.home), PATH="%s:/usr/bin:/bin" % (self.dir / "bin"), FAKE_GH_LOG=str(self.gh_log),
                   OWNER_APPROVED_LOG=str(self.owner_log), XDG_STATE_HOME=str(self.dir / "state"),
                   CI_MAIN_STATUS_JOURNAL=str(self.dir / "journal.jsonl"), CI_MAIN_STATUS_LOCK=str(self.dir / "lock.d"))
        env.update(extra)
        # The first call of the file starts the script as a new Python (a real start, `python3 SCRIPT`). The others run the same compiled script in this process, as
        # test_ci_main_status.py and test_unrelated_merge.py do: a start of this 3,000-line script is 0.3 s of CPU, and this file made a dozen. The ledger stand-in the
        # script runs is a shell script and a real process either way.
        if not PersonalProfile.started:
            PersonalProfile.started = True
            return subprocess.run(["python3", str(SCRIPT), *args], capture_output=True, text=True, timeout=120, env=env)
        return base.run_gate(SCRIPT, list(args), env)

    def owner_rows(self):
        return [json.loads(line) for line in self.owner_log.read_text().splitlines()] if self.owner_log.exists() else []

    def test_the_usage_line_names_coordinator_on_work_only(self):
        for profile, expected in (("axon-work-computer", True), ("personal", False)):
            with self.subTest(profile=profile):
                r = self.run_script(profile=profile)
                self.assertEqual(r.returncode, 1)
                repos = r.stderr.split("(REPO: ", 1)[1].split(")", 1)[0].split(", ")
                self.assertEqual("coordinator" in repos, expected, r.stderr)
                self.assertIn("dotfiles", repos)

    def test_coordinator_is_not_a_table_name_on_personal_and_is_on_work(self):
        r = self.run_script("--tip", "coordinator")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("usage: ci-main-status", r.stderr)
        r = self.run_script("--tip", "coordinator", profile="axon-work-computer")
        self.assertNotIn("usage: ci-main-status", r.stderr)  # the journal row answers (there is no journal here: the verdict is its own, not a usage error)

    def test_the_full_name_of_the_coordinator_takes_the_any_repo_path_not_the_journal(self):
        (self.dir / "journal.jsonl").write_text(json.dumps({"tip": "a" * 40, "verdict": "pass"}) + "\n")
        r = self.run_script("--merge-gate", "cartwmic/coordinator", "--pr", "3")
        self.assertNotIn("coordinator: GREEN", r.stdout)
        self.assertTrue(self.gh_log.exists(), "the any-repo path reads GitHub's required checks through gh")
        self.assertIn("cartwmic/coordinator", self.gh_log.read_text())

    def test_owner_approved_on_personal_is_a_clean_refusal_never_a_crash(self):
        r = self.run_script("--merge-gate", "cartwmic/some-repo", "--pr", "4", "--owner-approved", "12", COORDINATOR_STATE_DIR=str(self.state))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("--owner-approved 12 is refused: --owner-approved is not available on this profile", r.stdout)
        self.assertIn("merge-gate", r.stdout)
        self.assertNotIn("ledger", r.stdout.lower())
        self.assertFalse(self.marker.exists(), "the coordinator's ledger was run")
        self.assertEqual([(row["outcome"], row["ask"]) for row in self.owner_rows()], [("refused", "12")])

    def test_the_coordinator_ledger_by_state_dir_or_home_is_never_used_on_personal_but_is_on_work(self):
        for profile, runs in (("personal", False), ("axon-work-computer", True)):
            with self.subTest(profile=profile):
                self.marker.unlink(missing_ok=True)
                r = self.run_script("--merge-gate", "cartwmic/some-repo", "--pr", "4", "--owner-approved", "12", profile=profile, COORDINATOR_STATE_DIR=str(self.state))
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(self.marker.exists(), runs, r.stdout)
        self.marker.unlink(missing_ok=True)
        self.run_script("--merge-gate", "cartwmic/some-repo", "--pr", "4", "--owner-approved", "12")  # no state dir: HOME's ~/.local/share/coordinator
        self.assertFalse(self.marker.exists())

    def test_personal_owner_approved_never_looks_for_a_ledger(self):
        shutil.copy(self.stub, self.dir / "bin/ledger")  # a fake `ledger` on PATH that leaves a marker
        for extra in ({}, {"LEDGER_BIN": str(self.stub)}):
            with self.subTest(extra=extra):
                self.owner_log.unlink(missing_ok=True)
                self.marker.unlink(missing_ok=True)
                r = self.run_script("--merge-gate", "cartwmic/some-repo", "--pr", "4", "--owner-approved", "12", **extra)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertFalse(self.marker.exists(), "a ledger was run on the personal profile")
                self.assertIn("merge-gate", r.stdout)
                self.assertNotIn("ledger", r.stdout.lower())
                self.assertEqual([(row["outcome"], row["ask"]) for row in self.owner_rows()], [("refused", "12")])

    def test_ledger_bin_is_none_on_personal_whatever_the_environment(self):
        saved = os.environ.get("LEDGER_BIN")
        self.addCleanup(lambda: os.environ.pop("LEDGER_BIN", None) if saved is None else os.environ.__setitem__("LEDGER_BIN", saved))
        gate = self.load()
        shutil.copy(self.stub, self.dir / "bin/ledger")
        os.environ["LEDGER_BIN"] = str(self.stub)
        self.assertIsNone(gate.ledger_bin())

    def test_an_unknown_profile_or_none_is_the_work_behaviour(self):
        for profile in ("", "something-else"):
            with self.subTest(profile=profile):
                r = self.run_script(profile=profile)
                self.assertIn("coordinator", r.stderr.split("(REPO: ", 1)[1])

    def load(self):
        import importlib.machinery
        import importlib.util
        env = {"AGENT_HARNESS_PROFILE": "personal", "HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % (self.dir / "bin"), "FAKE_GH_LOG": str(self.gh_log),
               "CI_MAIN_STATUS_JOURNAL": str(self.dir / "journal.jsonl"), "CI_MAIN_STATUS_LOCK": str(self.dir / "lock.d"),
               "CI_MAIN_STATUS_HIDDEN_LOG": str(self.dir / "hidden.jsonl"), "XDG_STATE_HOME": str(self.dir / "state")}
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)

        def restore():
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.addCleanup(restore)
        loader = importlib.machinery.SourceFileLoader("ci_main_status_personal_sites", str(SCRIPT))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        return module

    def test_a_repo_the_profile_lacks_is_a_key_error_in_check_describe_and_green_containing(self):
        gate = self.load()
        for call in (lambda: gate.check("coordinator"), lambda: gate.describe("coordinator"), lambda: gate.green_containing("coordinator", "a" * 40)):
            with self.subTest(call=call):
                with self.assertRaises(KeyError) as caught:
                    call()
                self.assertEqual(caught.exception.args, ("coordinator",))  # the table lookup, not a later read of the journal row
        self.assertIn("dotfiles", gate.repos())

    def test_contains_does_not_map_the_coordinators_full_name_to_a_table_row_on_personal(self):
        self.run_script("--tip", "coordinator", "--contains", "a" * 40, CI_MAIN_STATUS_HIDDEN_LOG=str(self.dir / "hidden.jsonl"))
        row = json.loads((self.dir / "hidden.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["verdict"], row["repo"]), ("USAGE", None), row)  # the short name is no table row on personal: no spec, no repo in the log
        self.run_script("--tip", "cartwmic/coordinator", "--contains", "a" * 40, HOME=str(self.home), CI_MAIN_STATUS_HIDDEN_LOG=str(self.dir / "hidden.jsonl"))
        row = json.loads((self.dir / "hidden.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["verdict"], row["repo"]), ("USAGE", None), row)  # work maps it to the journal row and logs its slug
        self.run_script("--tip", "cartwmic/coordinator", "--contains", "a" * 40, profile="axon-work-computer", CI_MAIN_STATUS_HIDDEN_LOG=str(self.dir / "hidden.jsonl"))
        row = json.loads((self.dir / "hidden.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["verdict"], row["repo"]), ("USAGE", "cartwmic/coordinator"), row)


if __name__ == "__main__":
    unittest.main()

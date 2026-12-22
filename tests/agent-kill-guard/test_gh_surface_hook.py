"""gh_surface through the real hook: refuse_pattern_kill.py, run as a script from a temp copy of the hooks directory, the way every harness runs it.

test_gh_surface.py reads the module's own verdicts. This file runs a whole command line through the hook script (profile personal, the claims command present so the issue rule is
armed) and reads the exit code: 2 refused, 0 allowed. It holds the cases the wiring has to change (the holes that were open, reached by `gh api`, and `gh issue edit` text), the
cases that must not change (the sanctioned writers, state changes, comments, and every gh command in the two review skills), and a run with the table switched off, to show
the cases above can fail.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_bash_rules as base
import hooks_render
import inproc
from test_gh_surface import HOLES, ROWS, STAY_ALLOWED, Skills

HOOKS = hooks_render.hooks_dir("personal")  # the personal render: the profile this file tests
COMMANDS = {row[0]: row[1] for row in ROWS}
ENV_DROP = ("AGENT_HARNESS_CONTAINER", "AGENT_HARNESS_PROFILE", "AGENT_HARNESS_COORDINATOR_REPO", "AGENT_HARNESS_GUARD_LOG")

# Open in the hook this PR replaces (the hook on main refused S5 and B5 already: its title rule had landed), refused through gh_surface now.
FLIPPED = ["M5", "M6", "M7", "S5", "B5", "B8", "B9", "B10", "B11", "B15", "B16", "G1", "I8", "I12"]
# `gh issue edit` text: allowed while an issue's text had no checked route and issue-open could not edit; refused from this PR, until `issue-open --edit` (dotfiles issue 890).
ISSUE_EDIT_TEXT = ["I2", "I3", "I4", "I9"]
# The commands that must not change. O12 and O13 are `pr-open --edit` and `merge-pr.sh`.
UNCHANGED = ["P6", "P7", "P8", "S1", "S2", "S3", "S4", "S6", "B6", "C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9", "I5", "I6", "O12", "O13"]


class Runs:
    """The personal profile's rendered hooks in a container (the agent host pod, so the coordinator rules are armed: `container` is true), in a git checkout whose origin is GitHub,
    with a claims command for the issue rule and a stub `public-text-check` that says the repository is private, so a comment reaches the gh rules. `run(command)` is the hook's process."""

    def __init__(self, surface_source=None):
        self.tmp = tempfile.mkdtemp()
        self.hooks = Path(self.tmp) / "hooks"
        shutil.copytree(HOOKS, self.hooks, ignore=shutil.ignore_patterns("__pycache__"))
        (self.hooks / "profile").write_text("personal\n")
        (self.hooks / "container").write_text("true\n")
        if surface_source is not None:
            (self.hooks / "gh_surface.py").write_text(surface_source)
        self.bin = Path(self.tmp) / "bin"
        self.bin.mkdir()
        (self.bin / "public-text-check").write_text("#!/bin/sh\necho private\n")
        os.chmod(self.bin / "public-text-check", 0o755)
        self.repo = Path(self.tmp) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/o/r.git"], check=True)
        self.coordinator = Path(self.tmp) / "coordinator"
        (self.coordinator / "src/claims").mkdir(parents=True)
        (self.coordinator / "src/claims/cli.ts").write_text("// stub\n")
        self.guard_log = Path(self.tmp) / "guard.jsonl"

    def set_visibility(self, word):
        """Make the stub `public-text-check` answer `word` (private, public or unknown) to every call."""
        (self.bin / "public-text-check").write_text("#!/bin/sh\necho %s\n" % word)

    def logged(self):
        """The guard-log lines the hook wrote so far, as dicts."""
        return [json.loads(line) for line in self.guard_log.read_text().splitlines()] if self.guard_log.exists() else []

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run(self, command, real=False):
        env = {k: v for k, v in os.environ.items() if k not in ENV_DROP}
        env["LAND_RAW_MERGE"] = "0"  # Exercise the underlying merge gates and route-specific refusals.
        env.update(AGENT_HARNESS_GUARD_LOG=str(self.guard_log), AGENT_HARNESS_COORDINATOR_REPO=str(self.coordinator), PATH=f"{self.bin}{os.pathsep}{env.get('PATH', '')}")
        payload = {"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": command}}
        script = self.hooks / "refuse_pattern_kill.py"
        if real:
            return subprocess.run([sys.executable, str(script)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        return inproc.run_script(script, input=json.dumps(payload), env=env, isolated=False)


class Hook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hook = Runs()

    @classmethod
    def tearDownClass(cls):
        cls.hook.close()

    def test_the_rows_named_here_are_rows(self):
        for rid in FLIPPED + ISSUE_EDIT_TEXT + UNCHANGED:
            self.assertIn(rid, COMMANDS, rid)
        self.assertLessEqual(set(UNCHANGED) - {"O12", "O13"}, STAY_ALLOWED)
        self.assertLessEqual(set(FLIPPED) | set(ISSUE_EDIT_TEXT), HOLES)  # the module's own table calls every one of them a hole

    def test_every_hole_is_refused(self):
        for rid in FLIPPED:
            with self.subTest(row=rid):
                done = self.hook.run(COMMANDS[rid])
                self.assertEqual(done.returncode, 2, "%s was allowed: %s" % (rid, COMMANDS[rid]))
                self.assertTrue(done.stderr.strip(), "a refusal with no text")

    def test_the_rest_api_merge_is_refused_and_names_the_gated_ways(self):
        done = self.hook.run("gh api -X PUT repos/o/r/pulls/5/merge -f merge_method=merge", real=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn("gh pr merge", done.stderr)
        self.assertIn("merge-pr.sh", done.stderr)
        for command in ("gh api -X PUT repos/o/r/pulls/5/merge", "gh api --method=put https://api.github.com/repos/o/r/pulls/5/merge/", "gh api -X PUT repositories/1/pulls/5/merge", "gh api -XPUT repos/o/r/merges -f base=a -f head=b"):
            with self.subTest(command=command):
                self.assertEqual(self.hook.run(command).returncode, 2)
        self.assertEqual(self.hook.run("gh api repos/o/r/pulls/5/merge").returncode, 0)  # a GET asks whether it is merged

    def test_the_last_method_flag_decides_and_a_read_of_a_dotted_path_still_passes(self):
        """gh keeps the last repeated -X / --method, so `-X GET -X PUT` is a PUT. A GET writes nothing, so a GET whose path has `..` or `%` passes as it did on main; the same
        path with a write method is refused, because the table cannot read it."""
        for command in ("gh api -X GET -X PUT repos/o/r/pulls/5/merge", "gh api --method GET --method PUT repos/o/r/pulls/5/merge", "gh api -X PUT repos/o/r/pulls/5/%2e%2e/merge"):
            with self.subTest(command=command):
                self.assertEqual(self.hook.run(command).returncode, 2)
        self.assertEqual(self.hook.run("gh api -X PUT -X GET repos/o/r/pulls/5/merge").returncode, 0)
        self.assertEqual(self.hook.run("gh api repos/o/r/pulls/5/%2e%2e/merge").returncode, 0)

    def test_issue_edit_text_is_refused_and_points_at_issue_890(self):
        """Decision 6868 (leave `gh issue edit` bodies allowed until issue-open can edit) is reversed by decision 7032: the refusal stands until `issue-open --edit` lands."""
        for rid in ISSUE_EDIT_TEXT:
            with self.subTest(row=rid):
                done = self.hook.run(COMMANDS[rid])
                self.assertEqual(done.returncode, 2, COMMANDS[rid])
                self.assertIn("dotfiles issue 890", done.stderr)
        self.assertEqual(self.hook.run("gh issue edit 5 --add-label bug --add-assignee a").returncode, 0)  # a label is not text

    def test_every_refusal_the_hook_gives_says_refused_in_agent_sessions(self):
        """The Pi extension blocks a bash call only when the hook exits 2 and its stderr says this (dot_pi/private_agent/extensions/refuse-pattern-kill/index.ts). Each of these
        is refused by gh_surface, through a different route: a REST merge, a REST PATCH of a PR or an issue, `gh issue edit` text, an unknown flag, a flag before the subcommand, a revert, an issue delete."""
        commands = ["gh api -X PUT repos/o/r/pulls/5/merge", "gh api -X PATCH repos/o/r/pulls/5 -f body=hi", "gh api -X PATCH repos/o/r/issues/5 -f body=hi",
                    "gh issue edit 5 --body-file /tmp/b.md", "gh api user --newflag", "gh pr -t T edit 5", "gh pr revert 5", "gh issue delete 5"]
        commands += [COMMANDS[rid] for rid in FLIPPED + ISSUE_EDIT_TEXT]
        for command in commands:
            with self.subTest(command=command):
                done = self.hook.run(command)
                self.assertEqual(done.returncode, 2, command)
                self.assertIn("refused in agent sessions", done.stderr)

    def test_no_refusal_cites_a_ledger_id_or_an_owed_number(self):
        for rid in FLIPPED + ISSUE_EDIT_TEXT:
            text = self.hook.run(COMMANDS[rid]).stderr
            with self.subTest(row=rid):
                self.assertNotIn("owed", text)
                self.assertNotRegex(text, r"#\d{3,}")

    def test_the_commands_that_must_not_change_still_pass(self):
        for rid in UNCHANGED:
            with self.subTest(row=rid):
                done = self.hook.run(COMMANDS[rid])
                self.assertEqual(done.returncode, 0, "%s was refused: %s\n%s" % (rid, COMMANDS[rid], done.stderr))

    def test_every_gh_command_in_the_two_review_skills_passes(self):
        seen = []
        for name in Skills.SKILLS:
            for text in Skills.commands((base.ROOT / name).read_text()):
                for cmd in base.bash_rules.Walk(text).cmds:
                    if base.bash_rules._base(cmd.words[0]) == "gh":
                        command = shlex.join(cmd.words)
                        seen.append(command)
                        with self.subTest(skill=Path(name).parent.name, command=command[:80]):
                            done = self.hook.run(command)
                            self.assertEqual(done.returncode, 0, "refused: %s\n%s" % (command, done.stderr))
        self.assertGreaterEqual(len(seen), 3, seen)  # not vacuous: the thread query, the wait fallback, and the checks (writes use pr-thread-reply)
        self.assertTrue(any("graphql" in c for c in seen) and any("pr checks" in c for c in seen) and any("run watch" in c for c in seen), seen)

    def test_a_redirect_after_a_read_is_not_a_second_endpoint(self):
        for command in ("gh api repos/o/r/pulls/5 -q .title 2>/dev/null", "gh api repos/o/r/contents/a?ref=x -q .content 2>&1 | base64 -d", "gh api user > /tmp/out.json", "gh api user >/tmp/out.json 2>&1"):
            with self.subTest(command=command):
                self.assertEqual(self.hook.run(command).returncode, 0)
        gates = "ci-main-status --merge-gate o/r && pr-body-check o/r 5 && "
        self.assertEqual(self.hook.run(gates + "gh pr merge 5 -R o/r 2>&1").returncode, 0)
        self.assertEqual(self.hook.run("gh api -X PATCH repos/o/r/pulls/5 -f body=x 2>/dev/null").returncode, 2)

    def test_the_gates_on_a_cli_merge_are_unchanged(self):
        self.assertEqual(self.hook.run("gh pr merge 5 --squash").returncode, 2)
        self.assertEqual(self.hook.run("ci-main-status --merge-gate o/r && pr-body-check o/r 5 && gh pr merge 5 -R o/r --squash").returncode, 0)
        self.assertEqual(self.hook.run("ci-main-status --merge-gate o/r && pr-body-check o/r 5 && gh pr merge 6 -R o/r --squash").returncode, 2)
        self.assertEqual(self.hook.run("ci-main-status --merge-gate o/r && pr-body-check o/r 5 && gh pr merge 5 -R cartwmic/coordinator").returncode, 2)

    def test_an_unknown_gh_command_or_flag_on_the_surface_is_refused_naming_the_table(self):
        for command in ("gh pe 5 -b x", "gh pr frobnicate 5", "gh api user --newflag", "gh pr -t T edit 5", "gh issue create --newflag"):
            with self.subTest(command=command):
                done = self.hook.run(command)
                self.assertEqual(done.returncode, 2)
                self.assertIn("gh_surface.py", done.stderr)


class LogAndFixText(unittest.TestCase):
    """What the guard log records for a merge the table refuses (principle 14: the log replays what ran, so a REST or graphql merge is logged as its route), what a comment
    on a public repository does against a private one (the comment cases refuse on one side only), and the one fix an unknown flag shows."""

    @classmethod
    def setUpClass(cls):
        cls.hook = Runs()

    @classmethod
    def tearDownClass(cls):
        cls.hook.close()

    def test_a_rest_or_graphql_merge_is_logged_as_the_route_that_ran(self):
        for command, route in (("gh api -X PUT repos/o/r/pulls/5/merge -f merge_method=merge", "pulls/5/merge"),
                               ("gh api graphql -f query='mutation { mergePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'", "mergePullRequest")):
            with self.subTest(command=command):
                before = len(self.hook.logged())
                done = self.hook.run(command)
                self.assertEqual(done.returncode, 2, done.stderr)
                written = self.hook.logged()[before:]
                self.assertEqual(len(written), 1, written)
                self.assertIn(route, written[0]["matched"])
                self.assertNotIn("gh pr merge", json.dumps(written[0]))

    def test_the_comment_cases_refuse_on_a_public_repository_and_pass_on_a_private_one(self):
        command = "gh pr comment 5 --body hi"
        try:
            self.hook.set_visibility("public")
            done = self.hook.run(command, real=True)
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertIn("public-text-check --repo", done.stderr)
            self.hook.set_visibility("private")
            done = self.hook.run(command, real=True)
            self.assertEqual(done.returncode, 0, done.stderr)
        finally:
            self.hook.set_visibility("private")

    def test_an_unknown_flag_shows_its_one_fix_and_never_its_value(self):
        done = self.hook.run("gh api user --newflag=SECRETVALUE")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("FLAG_ROWS", done.stderr)
        self.assertNotIn("Add a row there for it", done.stderr)
        self.assertNotIn("SECRETVALUE", done.stderr)
        self.assertNotIn("SECRETVALUE", json.dumps(self.hook.logged()))


class TheChecksCanFail(unittest.TestCase):
    """The same commands, with gh_surface switched to allow everything and read nothing (the hook as it behaved before it asked the table): every hole passes, so the test above fails there."""

    @classmethod
    def setUpClass(cls):
        source = (HOOKS / "gh_surface.py").read_text() + "\n\ndef surface(gh):\n    return Surface(frozenset(), ALLOW, True, '', 'stub')\n"
        cls.hook = Runs(source)

    @classmethod
    def tearDownClass(cls):
        cls.hook.close()

    def test_with_the_table_off_every_hole_is_allowed(self):
        for rid in FLIPPED + ISSUE_EDIT_TEXT:
            with self.subTest(row=rid):
                self.assertEqual(self.hook.run(COMMANDS[rid]).returncode, 0, COMMANDS[rid])


class GhSurfaceIsInstalledWithTheRules(unittest.TestCase):
    """bash_rules imports gh_surface, so a hooks directory without gh_surface.py cannot run any rule from bash_rules. The hook fails open for everything else, but a command that runs gh is
    refused (fail closed), because the table that decides it is gone. The file must also travel with bash_rules.py everywhere that copies the hooks."""

    def test_a_hooks_directory_with_no_gh_surface_refuses_gh_commands_and_names_the_file(self):
        hook = Runs()
        try:
            (hook.hooks / "gh_surface.py").unlink()
            for i, command in enumerate(("gh api -X PUT repos/o/r/pulls/5/merge", "gh pr merge 5", "gh pr view 5", "cd /tmp && gh issue list", "env gh pr list", "/usr/bin/gh pr list",
                            'bash -c "gh pr merge 5"', "sh -c 'gh pr view 5'", "echo $(gh pr list)", 'g""h pr merge 5', "g\\h pr merge 5", '"gh" pr list', "xargs -n1 gh pr view")):
                with self.subTest(command=command):
                    done = hook.run(command, real=(i == 0))
                    self.assertEqual(done.returncode, 2, command)
                    self.assertIn("refused in agent sessions", done.stderr)
                    self.assertIn("gh_surface.py", done.stderr)
        finally:
            hook.close()

    def test_a_hooks_directory_with_no_gh_surface_still_runs_commands_that_do_not_run_gh(self):
        hook = Runs()
        try:
            (hook.hooks / "gh_surface.py").unlink()
            for command in ("ls -la", "git status", "echo ghost", "python3 --version", "echo github", "ls ~/.config/ghostty", "git log --grep=high"):
                with self.subTest(command=command):
                    self.assertEqual(hook.run(command).returncode, 0, command)
            self.assertEqual(hook.run("pkill -f x").returncode, 2)  # the pkill check does not need the rules
        finally:
            hook.close()

    def test_the_source_directory_has_the_module_beside_the_rules(self):
        self.assertTrue((HOOKS / "gh_surface.py").is_file())
        self.assertIn("import gh_surface", (HOOKS / "bash_rules.py").read_text())


if __name__ == "__main__":
    unittest.main()

"""The two personal-only comment-sync hooks: the write-time gate (hooks/comment_sync_gate.py) and the turn-start injector (hooks/comment_sync_inject.py).

Each test starts the real hook as a child process and feeds it the JSON Claude Code sends on stdin. The gate and the injector call the real comment-sync script,
which reads stand-in `gh` and `plane-page` commands (see test_plane_and_watch.py): no network. The hooks folder is the personal render (tests/support/hooks_render.py),
so bash_rules.py is beside the gate as it is on a machine.

Run directly: python3 tests/comment-sync/test_hooks.py
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import hooks_render  # noqa: E402
from test_plane_and_watch import Base, PAGE, PAGE_REF, PR, SCRIPT, SECRET, page  # noqa: E402

HOOKS = hooks_render.hooks_dir("personal")
GATE = HOOKS / "comment_sync_gate.py"
INJECT = HOOKS / "comment_sync_inject.py"
COMMENT = {"id": 1, "user": {"login": "owner"}, "created_at": "2026-12-03T01:02:03Z", "body": SECRET}


class HookBase(Base):
    def setUp(self):
        super().setUp()
        self.bin = self.dir / "comment-sync"  # the script has no executable bit in the source tree (chezmoi sets it): a wrapper stands in for the deployed one
        self.bin.write_text('#!/bin/sh\nexec %s -I %s "$@"\n' % (sys.executable, SCRIPT))
        self.bin.chmod(0o755)
        self.guard_log = self.dir / "guard.jsonl"
        self.set_gh(issue=[COMMENT])

    def hook_env(self, **extra):
        return self.env(**dict({"COMMENT_SYNC_BIN": str(self.bin), "AGENT_HARNESS_GUARD_LOG": str(self.guard_log)}, **extra))

    def gate(self, command=None, tool="Bash", cwd=None, tool_input=None, script=GATE, **env):
        payload = {"tool_name": tool, "tool_input": tool_input if tool_input is not None else {"command": command}, "cwd": str(cwd or self.work)}
        return subprocess.run([sys.executable, "-I", str(script)], input=json.dumps(payload), capture_output=True, text=True, timeout=60, env=self.hook_env(**env))

    def guard_rows(self):
        return [json.loads(line) for line in self.guard_log.read_text().splitlines()] if self.guard_log.exists() else []

    def repo_with_origin(self, url):
        repo = self.git_repo("feat")
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
        return repo


class Gate(HookBase):
    def test_unread_comments_deny_a_merge_and_name_what_to_read_and_the_ack_to_run(self):
        r = self.gate("gh pr merge 7 --repo octo/repo --squash")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("1 unread", r.stderr)
        self.assertIn("comment-sync ack --pr octo/repo#7", r.stderr)
        self.assertEqual([(row["action"], row["rule"], row["matched"]) for row in self.guard_rows()], [("deny", "comment-sync", "gh pr merge")])
        self.assertNotIn(SECRET, self.guard_log.read_text(), "the guard log never holds a comment")

    def test_after_the_comments_are_read_and_acked_the_merge_runs(self):
        self.assertEqual(self.gate("gh pr merge 7 -R octo/repo").returncode, 2)
        subprocess.run([str(self.bin), "ack", "--pr", PR], env=self.env(), check=True, capture_output=True)
        r = self.gate("gh pr merge 7 -R octo/repo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([row["action"] for row in self.guard_rows()], ["deny", "allow"])

    def test_every_pr_write_verb_is_guarded_and_reads_are_not(self):
        for verb in ("merge 7", "comment 7 --body hi", "review 7 --approve", "edit 7 --title t"):
            self.assertEqual(self.gate("gh pr %s -R octo/repo" % verb).returncode, 2, verb)
        calls_before = self.calls_text()
        for command in ("gh pr view 7 -R octo/repo", "gh pr list", "gh pr checks 7", "ls -la", "git status", "echo gh pr merge 7"):
            self.assertEqual(self.gate(command).returncode, 0, command)
        self.assertEqual(self.calls_text(), calls_before, "an unguarded command makes no comment-sync call")

    def test_a_guarded_command_inside_a_chain_is_found(self):
        self.assertEqual(self.gate("cd /tmp && echo ok && gh pr comment 7 -R octo/repo --body hi").returncode, 2)
        self.assertEqual(self.gate("bash -c 'gh pr merge 7 -R octo/repo'").returncode, 2)

    def test_the_repo_comes_from_the_folders_github_origin(self):
        for url in ("git@github.com:octo/repo.git", "https://github.com/octo/repo"):
            repo = self.repo_with_origin(url) if not (self.dir / "repo").exists() else self.dir / "repo"
            subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", url], check=True)
            r = self.gate("gh pr merge 7", cwd=repo)
            self.assertEqual(r.returncode, 2, url + r.stderr)
            self.assertIn("octo/repo#7", r.stderr)

    def test_a_pull_request_url_names_its_own_repo(self):
        r = self.gate("gh pr merge https://github.com/octo/repo/pull/7")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("octo/repo#7", r.stderr)

    def test_a_guarded_command_that_cannot_name_its_pull_request_is_denied_not_passed(self):
        for command in ("gh pr merge", "gh pr merge my-branch -R octo/repo", "gh pr comment --body hi"):
            r = self.gate(command)
            self.assertEqual(r.returncode, 2, command)
            self.assertIn("Name it", r.stderr)

    def test_no_git_origin_at_all_is_denied_but_a_gitea_origin_is_not_a_target(self):
        self.assertEqual(self.gate("gh pr merge 7").returncode, 2)
        repo = self.repo_with_origin("https://gitea.internal.example/octo/repo")
        r = self.gate("gh pr merge 7", cwd=repo)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_pr_open_edit_and_merge_pr_script_are_guarded(self):
        repo = self.repo_with_origin("git@github.com:octo/repo.git")
        self.assertEqual(self.gate("pr-open --edit 7 --body-file f.md", cwd=repo).returncode, 2)
        self.assertEqual(self.gate("pr-open --edit=7 --body-file f.md", cwd=repo).returncode, 2)
        self.assertEqual(self.gate("pr-open --title t --body-file f.md", cwd=repo).returncode, 0, "creating a pull request has no comments yet")
        scripts = repo / "scripts"
        scripts.mkdir()
        (scripts / "merge-pr.sh").write_text("#!/bin/sh\n")
        merged = self.gate("%s 7" % (scripts / "merge-pr.sh"))
        self.assertEqual(merged.returncode, 2, merged.stderr)
        self.assertIn("octo/repo#7", merged.stderr)
        rel = self.gate("./scripts/merge-pr.sh 7", cwd=str(scripts.parent))
        self.assertEqual(rel.returncode, 2, rel.stderr)
        self.assertIn("octo/repo#7", rel.stderr)
        self.assertEqual(self.gate("plane-page create --project WORK --name update --file new.md").returncode, 0)

    def test_a_plane_page_update_is_blocked_until_the_page_is_recorded_then_edits_block_again(self):
        update = "plane-page update --project WORK %s --file new.md" % PAGE
        self.assertEqual(self.gate(update).returncode, 2, "a page the agent never recorded is unread")
        self.run_script("record", "--plane-page", PAGE_REF, "--page-json", "-", stdin=json.dumps(page()))
        self.assertEqual(self.gate(update).returncode, 0)
        self.set_page(page(updated="2026-12-03T12:00:00Z", body="<p>owner edit</p>"))
        r = self.gate(update)
        self.assertEqual(r.returncode, 2)
        self.assertIn("plane-page:" + PAGE, r.stderr)
        self.assertIn("comment-sync ack --plane-page %s" % PAGE_REF, r.stderr)

    def test_a_plane_page_update_with_no_project_or_page_is_denied_and_reads_pass(self):
        self.assertEqual(self.gate("plane-page update %s --file a.md" % PAGE).returncode, 2)
        self.assertEqual(self.gate("plane-page update --project WORK --file a.md").returncode, 2)
        for read in ("plane-page get --project WORK %s" % PAGE, "plane-page list --project WORK", "plane-page create --project WORK --name n --file f.md"):
            self.assertEqual(self.gate(read).returncode, 0, read)

    def test_a_shartifacts_update_is_checked_by_page_and_archiving_many_is_not(self):
        stub = self.dir / "stub-sync"
        stub.write_text('#!/bin/sh\necho "$@" >> %s/stub.txt\necho "  c1  you  now  hi"\nexit 1\n' % self.dir)
        stub.chmod(0o755)
        r = self.gate(tool="mcp__shartifacts__update_artifact", tool_input={"id": "abc_1", "content": "x", "base_version": 2}, COMMENT_SYNC_BIN=str(stub))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual((self.dir / "stub.txt").read_text().strip(), "check --shartifact abc_1")
        many = self.gate(tool="mcp__shartifacts__update_artifact", tool_input={"ids": ["a", "b"], "archived": True}, COMMENT_SYNC_BIN=str(stub))
        self.assertEqual(many.returncode, 0, many.stderr)
        self.assertEqual(self.gate(tool="mcp__shartifacts__get_artifact", tool_input={"id": "abc_1"}, COMMENT_SYNC_BIN=str(stub)).returncode, 0)

    def test_a_target_that_cannot_be_read_is_denied_with_the_reason(self):
        r = self.gate("plane-page update --project WORK %s --file a.md" % PAGE, FAKE_PAGE_FAIL="1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("could not check", r.stderr)
        self.assertIn("exit 3", r.stderr)

    def test_a_missing_comment_sync_denies_a_guarded_command_and_passes_the_rest(self):
        r = self.gate("gh pr merge 7 -R octo/repo", COMMENT_SYNC_BIN=str(self.dir / "absent"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("is not installed", r.stderr)
        self.assertEqual(self.gate("ls", COMMENT_SYNC_BIN=str(self.dir / "absent")).returncode, 0)

    def test_a_crash_while_reading_a_guarded_looking_command_denies_and_any_other_allows(self):
        alone = self.dir / "alone"
        alone.mkdir()
        (alone / "comment_sync_gate.py").write_text(GATE.read_text())  # no bash_rules.py beside it: the import fails
        r = self.gate("gh pr merge 7 -R octo/repo", script=alone / "comment_sync_gate.py")
        self.assertEqual(r.returncode, 2)
        self.assertIn("could not read a command", r.stderr)
        self.assertEqual(self.gate("ls -la", script=alone / "comment_sync_gate.py").returncode, 0)

    def test_input_it_cannot_read_and_other_tools_pass(self):
        bad = subprocess.run([sys.executable, "-I", str(GATE)], input="not json", capture_output=True, text=True, env=self.hook_env())
        self.assertEqual(bad.returncode, 0)
        self.assertEqual(self.gate(tool="Edit", tool_input={"file_path": "x"}).returncode, 0)


class Inject(HookBase):
    def inject(self, cwd=None, stdin=None, **env):
        payload = stdin if stdin is not None else json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(cwd or self.work), "prompt": "go"})
        return subprocess.run([sys.executable, "-I", str(INJECT)], input=payload, capture_output=True, text=True, timeout=60, env=self.hook_env(**env), cwd=self.work)

    def context(self, run):
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)["hookSpecificOutput"] if run.stdout.strip() else None

    def test_nothing_watched_prints_nothing_and_makes_no_call(self):
        r = self.inject()
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertEqual(self.calls_text(), "")
        self.assertEqual(self.log_rows()[-1]["outcome"], "silent")

    def test_unread_owner_comments_are_injected_as_additional_context(self):
        self.run_script("watch", "--pr", PR)
        out = self.context(self.inject())
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        self.assertIn("pr:" + PR, out["additionalContext"])
        self.assertIn(SECRET[:30], out["additionalContext"])
        self.assertIn("comment-sync ack", out["additionalContext"])
        self.assertEqual(self.log_rows()[-1]["outcome"], "injected")
        self.assertNotIn(SECRET, self.log.read_text())

    def test_a_pull_request_the_agent_never_checked_is_still_found_from_the_branch(self):
        repo = self.git_repo("feat/new")
        out = self.context(self.inject(cwd=repo, FAKE_GH_PR_URL="https://github.com/octo/repo/pull/7"))
        self.assertIn(SECRET[:30], out["additionalContext"])

    def test_a_clean_target_prints_nothing_and_a_page_edit_is_injected(self):
        self.set_gh()
        self.run_script("watch", "--pr", PR)
        self.assertEqual(self.inject().stdout, "")
        self.run_script("watch", "--plane-page", PAGE_REF)
        self.assertIn("plane-page:" + PAGE, self.context(self.inject())["additionalContext"])

    def test_a_failure_is_said_never_silent(self):
        self.run_script("watch", "--plane-page", PAGE_REF)
        out = self.context(self.inject(FAKE_PAGE_FAIL="1"))
        self.assertIn("could not check plane-page:" + PAGE, out["additionalContext"])
        self.assertEqual(self.log_rows()[-1]["outcome"], "failed")

    def test_a_missing_or_broken_comment_sync_is_said(self):
        out = self.context(self.inject(COMMENT_SYNC_BIN=str(self.dir / "absent")))
        self.assertIn("could not check", out["additionalContext"])
        self.assertIn("is not installed", out["additionalContext"])
        broken = self.dir / "broken"
        broken.write_text("#!/bin/sh\necho oops >&2\nexit 2\n")
        broken.chmod(0o755)
        out = self.context(self.inject(COMMENT_SYNC_BIN=str(broken)))
        self.assertIn("exited 2 (oops)", out["additionalContext"])

    def test_a_run_past_the_budget_is_said(self):
        slow = self.dir / "slow"
        slow.write_text("#!/bin/sh\nsleep 30\n")
        slow.chmod(0o755)
        out = self.context(self.inject(COMMENT_SYNC_BIN=str(slow), COMMENT_SYNC_BUDGET="1"))
        self.assertIn("did not answer within 5 seconds", out["additionalContext"])

    def test_unreadable_hook_input_still_checks_the_current_folder(self):
        self.run_script("watch", "--pr", PR)
        out = self.context(self.inject(stdin="not json"))
        self.assertIn(SECRET[:30], out["additionalContext"])


if __name__ == "__main__":
    unittest.main(verbosity=1)

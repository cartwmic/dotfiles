"""The pre-push author guard and run_onchange_after_82_git_author_guard_linux.sh, which wires it into git. Everything runs in a private HOME with the real git.

Config hooks (hook.<name>.event / .command) need git 2.54 or newer. On an older git (the kgate pod and ubuntu-latest ship 2.43) the Probe and RealPush tests are
skipped with that reason, because no push there can run the guard. On git 2.54 or newer the Probe test fails, with a plain message, if this git does not run
config hooks or does not pass the pre-push lines on stdin; it is never skipped there, so a git that cannot run the guard is seen as red. The Refusal, WireScript
and Deployment tests run on every host.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "run_onchange_after_82_git_author_guard_linux.sh"
GUARD = ROOT / "dot_local/bin/executable_git-author-guard"
REFUSE = ROOT / "dot_local/bin/executable_agent-refuse"
ZERO = "0" * 40
PLACEHOLDER_EMAIL = "t@e.x"
REAL_EMAIL = "real@users.noreply.github.com"
NO_DOT_EMAIL = "proof@local"
COMMAND = "~/.local/bin/git-author-guard"
MIN_GIT = (2, 54)


def git_version():
    out = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=60).stdout
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


GIT_HAS_CONFIG_HOOKS = git_version() >= MIN_GIT
NEEDS_CONFIG_HOOKS = unittest.skipUnless(GIT_HAS_CONFIG_HOOKS, "this git is older than 2.54 and does not run config hooks (hook.<name>.event)")


class Scratch(unittest.TestCase):
    """A scratch HOME with the tracked guard and agent-refuse in ~/.local/bin, and a git that reads nothing outside it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        for src, name in ((GUARD, "git-author-guard"), (REFUSE, "agent-refuse")):
            shutil.copy(src, self.bin / name)
            (self.bin / name).chmod(0o755)
        self.guard_log = self.home / "guard.jsonl"
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_STATE_HOME": str(self.home / ".local/state"),
            "AGENT_HARNESS_GUARD_LOG": str(self.guard_log),
        }

    def git(self, *args, cwd=None, env=None):
        return subprocess.run(["git", *args], cwd=cwd, env=env or self.env, capture_output=True, text=True, timeout=60)

    def run_script(self, env=None):
        return subprocess.run(["/bin/sh", str(SCRIPT)], env=env or self.env, capture_output=True, text=True, timeout=60)

    def identity_env(self, name, email):
        return {**self.env, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}

    def work_repo(self, name, ident_name, ident_email):
        """A work repo with one commit made by the given identity (through the environment, never `git config user.*`)."""
        repo = self.home / name
        self.assertEqual(self.git("init", "-q", "-b", "main", str(repo)).returncode, 0)
        c = self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=repo, env=self.identity_env(ident_name, ident_email))
        self.assertEqual(c.returncode, 0, c.stderr)
        return repo

    def bare_repo(self, name):
        bare = self.home / name
        self.assertEqual(self.git("init", "-q", "--bare", "-b", "main", str(bare)).returncode, 0)
        return bare

    def head(self, repo):
        return self.git("rev-parse", "HEAD", cwd=repo).stdout.strip()

    def run_guard(self, repo, sha, env=None, remote_sha=ZERO, older=None, remote="origin", address="url"):
        """Run the guard as a push of `sha` to `remote` does: git gives it the address twice when it is not a named remote. `older` is the tip of a second branch in the same push, listed first."""
        stdin = f"refs/heads/older {older} refs/heads/older {ZERO}\n" if older else ""
        stdin += f"refs/heads/main {sha} refs/heads/main {remote_sha}\n"
        return subprocess.run([str(self.bin / "git-author-guard"), remote, address], cwd=repo, env=env or self.env, input=stdin, capture_output=True, text=True, timeout=60)

    def run_repair(self, repo, refusal):
        """Run the repair command for several commits exactly as the refusal text prints it, as a person with a real identity in their git settings."""
        for key, value in (("user.name", "Real Person"), ("user.email", REAL_EMAIL)):
            self.assertEqual(self.git("config", "--global", key, value).returncode, 0)
        commands = [line.strip() for line in refusal.splitlines() if " filter-branch " in line]
        self.assertEqual(len(commands), 1, refusal)
        fixed = subprocess.run(["sh", "-c", commands[0]], cwd=repo, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(fixed.returncode, 0, fixed.stderr)

    def commit_file(self, repo, name, email):
        """A commit that adds a file, so it survives a rebase and `git commit --amend` (which refuses an empty commit)."""
        (repo / name).write_text(name)
        self.assertEqual(self.git("add", name, cwd=repo).returncode, 0)
        c = self.git("commit", "-q", "-m", f"add {name}", cwd=repo, env=self.identity_env("Real Person", email))
        self.assertEqual(c.returncode, 0, c.stderr)

    def mark_pushed(self, repo, branch):
        """Record the branch as already on the remote, the way a push or fetch does."""
        r = self.git("update-ref", f"refs/remotes/origin/{branch}", f"refs/heads/{branch}", cwd=repo)
        self.assertEqual(r.returncode, 0, r.stderr)

    def branch_with_pushed_no_dot_commits(self):
        """A repo on `feature`, whose two proof@local commits are already pushed, while origin/main has moved on by one good commit."""
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        self.git("switch", "-q", "-c", "feature", cwd=repo)
        self.commit_file(repo, "old1", NO_DOT_EMAIL)
        self.commit_file(repo, "old2", NO_DOT_EMAIL)
        self.mark_pushed(repo, "feature")
        self.git("switch", "-q", "main", cwd=repo)
        self.commit_file(repo, "main1", REAL_EMAIL)
        self.mark_pushed(repo, "main")
        self.git("switch", "-q", "feature", cwd=repo)
        return repo

    def log_rows(self):
        if not self.guard_log.exists():
            return []
        return [json.loads(line) for line in self.guard_log.read_text().splitlines() if line.strip()]

    def config_values(self, key):
        r = self.git("config", "--global", "--get-all", key)
        return r.stdout.split("\n")[:-1] if r.returncode == 0 else []

    def push(self, repo, bare):
        return self.git("push", "-q", str(bare), "main", cwd=repo)

    def bare_has_main(self, bare):
        return self.git("--git-dir", str(bare), "rev-parse", "--verify", "-q", "refs/heads/main").returncode == 0


@NEEDS_CONFIG_HOOKS
class Probe(Scratch):
    def test_this_git_runs_config_hooks_and_passes_the_pre_push_lines_on_stdin(self):
        marker = self.home / "marker"
        self.git("config", "--global", "hook.probe.event", "pre-push")
        # git appends the remote name and url to a hook command, so the command ends with `true` to swallow them.
        self.git("config", "--global", "hook.probe.command", f"cat > {marker}; true")
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        self.push(repo, self.bare_repo("remote.git"))
        self.assertTrue(marker.exists() and "refs/heads/main" in marker.read_text(),
                        "this git does not run config hooks, or does not pass the pre-push lines on stdin")


class Refusal(Scratch):
    def test_a_commit_authored_by_a_placeholder_is_refused_with_exit_1_and_the_message(self):
        repo = self.work_repo("work", "t", PLACEHOLDER_EMAIL)
        sha = self.head(repo)
        r = self.run_guard(repo, sha)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"git-author-guard: commit {sha[:8]}: author name is blank or a placeholder ('t')", r.stderr)
        self.assertIn(f"author email is a placeholder ({PLACEHOLDER_EMAIL})", r.stderr)
        self.assertIn("push refused", r.stderr)
        rows = self.log_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]["action"], rows[0]["tool"], rows[0]["exit"]), ("refuse", "git-author-guard", 1))

    def test_the_refusal_is_still_exit_1_and_logged_when_the_bin_folder_is_not_on_path(self):
        repo = self.work_repo("work", "t", PLACEHOLDER_EMAIL)
        env = {**self.env, "PATH": "/usr/bin:/bin"}
        r = self.run_guard(repo, self.head(repo), env=env)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("push refused", r.stderr)
        self.assertEqual(len(self.log_rows()), 1)

    def test_a_missing_agent_refuse_still_refuses_and_still_explains(self):
        repo = self.work_repo("work", "t", PLACEHOLDER_EMAIL)
        (self.bin / "agent-refuse").unlink()
        env = {**self.env, "PATH": "/usr/bin:/bin"}
        r = self.run_guard(repo, self.head(repo), env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("author name is blank or a placeholder", r.stderr)
        self.assertIn("git-author-guard: push refused", r.stderr)

    def test_a_blank_committer_name_is_refused(self):
        # git itself refuses to make such a commit, so the commit object is written by hand.
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        tree = self.git("rev-parse", "HEAD^{tree}", cwd=repo).stdout.strip()
        raw = (f"tree {tree}\nauthor Real Person <{REAL_EMAIL}> 0 +0000\ncommitter  <{REAL_EMAIL}> 0 +0000\n\nz\n")
        made = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo, env=self.env, input=raw, capture_output=True, text=True)
        self.assertEqual(made.returncode, 0, made.stderr)
        r = self.run_guard(repo, made.stdout.strip())
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("committer name is blank", r.stderr)

    def test_a_real_identity_passes_with_no_output_and_no_log_row(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        r = self.run_guard(repo, self.head(repo))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(self.log_rows(), [])

    def test_an_address_with_no_dot_after_the_at_is_refused_as_author_and_as_committer(self):
        for role in ("author", "committer"):
            with self.subTest(role):
                repo = self.home / f"work-{role}"
                self.git("init", "-q", "-b", "main", str(repo))
                env = {**self.identity_env("Real Person", REAL_EMAIL), f"GIT_{role.upper()}_EMAIL": NO_DOT_EMAIL}
                c = self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=repo, env=env)
                self.assertEqual(c.returncode, 0, c.stderr)
                r = self.run_guard(repo, self.head(repo))
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertEqual(re.findall(r"(\w+) email is a placeholder \((.*)\)", r.stderr), [(role, NO_DOT_EMAIL)])
                row = self.log_rows()[-1]
                self.assertEqual((row["rule"], row["exit"]), ("placeholder-author", 1))
                self.assertEqual(row["reason"], f"push refused: {role} email {NO_DOT_EMAIL} in commit {self.head(repo)[:8]}")

    def test_the_log_row_names_every_refused_identity_once_with_a_commit_that_has_it(self):
        repo = self.work_repo("work", "t", PLACEHOLDER_EMAIL)
        first = self.head(repo)[:8]
        self.commit_file(repo, "a", NO_DOT_EMAIL)
        self.commit_file(repo, "b", NO_DOT_EMAIL)
        last = self.head(repo)[:8]
        r = self.run_guard(repo, self.head(repo))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(r.stderr.count(f"author email is a placeholder ({NO_DOT_EMAIL})"), 2, r.stderr)
        self.assertEqual([row["reason"] for row in self.log_rows()], ["push refused: " + "; ".join((
            f"author email {NO_DOT_EMAIL} in commit {last}", f"committer email {NO_DOT_EMAIL} in commit {last}",
            f"author name 't' in commit {first}", f"author email {PLACEHOLDER_EMAIL} in commit {first}",
            f"committer name 't' in commit {first}", f"committer email {PLACEHOLDER_EMAIL} in commit {first}"))])

    def test_two_branches_in_one_push_log_a_shared_bad_address_once_with_a_commit_that_has_it(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        self.commit_file(repo, "a", NO_DOT_EMAIL)
        older = self.head(repo)
        self.commit_file(repo, "b", NO_DOT_EMAIL)
        r = self.run_guard(repo, self.head(repo), older=older)
        self.assertEqual(r.returncode, 1, r.stderr)
        (row,) = self.log_rows()
        named = re.findall(rf"(author|committer) email {NO_DOT_EMAIL} in commit (\w+)", row["reason"])
        self.assertEqual([role for role, _ in named], ["author", "committer"], row)
        self.assertLessEqual({sha for _, sha in named}, {older[:8], self.head(repo)[:8]}, row)

    def test_every_address_refused_before_the_no_dot_rule_is_still_refused(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        old = ["t@e.x", "t@t", "a@example.com", "b@example.org", "c@example.net", "d@host.invalid"]
        for n, email in enumerate(old):
            self.commit_file(repo, f"old{n}", email)
        r = self.run_guard(repo, self.head(repo))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(sorted(re.findall(r"author email is a placeholder \((.*)\)", r.stderr)), sorted(old))

    def test_localhost_and_github_noreply_addresses_pass(self):
        for n, email in enumerate(("dotfiles-apply-tests@localhost", "12345+someone@users.noreply.github.com")):
            with self.subTest(email):
                repo = self.work_repo(f"work{n}", "Real Person", email)
                r = self.run_guard(repo, self.head(repo))
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_already_pushed_no_dot_commits_do_not_block_a_new_commit_or_a_merge_of_main(self):
        repo = self.branch_with_pushed_no_dot_commits()
        self.commit_file(repo, "new", REAL_EMAIL)
        r = self.run_guard(repo, self.head(repo))
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        m = self.git("merge", "-q", "--no-edit", "origin/main", cwd=repo, env=self.identity_env("Real Person", REAL_EMAIL))
        self.assertEqual(m.returncode, 0, m.stderr)
        self.assertTrue((repo / "main1").exists())
        r = self.run_guard(repo, self.head(repo))
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_a_push_that_only_deletes_a_branch_passes_in_silence(self):
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        for zero in (ZERO, "0" * 64):  # git sends as many zeros as the repo's ids are long
            r = self.run_guard(repo, zero, remote_sha=self.head(repo))
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_a_push_is_refused_when_git_cannot_list_the_new_commits(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        self.git("switch", "-q", "-c", "side", cwd=repo)
        self.commit_file(repo, "side", REAL_EMAIL)
        self.mark_pushed(repo, "side")
        side = self.head(repo)
        self.git("switch", "-q", "main", cwd=repo)
        self.commit_file(repo, "bad", PLACEHOLDER_EMAIL)
        damaged = repo / ".git/objects" / side[:2] / side[2:]
        damaged.chmod(0o644)
        damaged.write_bytes(b"damaged")
        r = self.run_guard(repo, self.head(repo))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("git could not list the new commits, so none was checked", r.stderr)
        (row,) = self.log_rows()
        self.assertEqual((row["rule"], row["exit"]), ("commits-not-listed", 1))
        self.assertIn(side, row["reason"], "the log row must hold git's own error, which names the damaged commit")

    def test_a_push_is_refused_when_this_repo_lost_the_commit_it_pushes(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        r = self.run_guard(repo, "1" * 40)
        self.assertEqual(r.returncode, 1, r.stderr)
        (row,) = self.log_rows()
        self.assertEqual((row["rule"], row["exit"]), ("commits-not-listed", 1))
        self.assertIn("1" * 40, row["reason"])

    def test_extra_output_from_git_neither_hides_its_error_nor_counts_as_a_commit(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        env = dict(self.env, GIT_TRACE_SETUP="1")  # five lines on stderr before git reads any commit
        r = self.run_guard(repo, self.head(repo), env=env)
        self.assertEqual((r.returncode, self.log_rows()), (0, []), r.stderr)
        r = self.run_guard(repo, "1" * 40, env=env)
        self.assertEqual(r.returncode, 1, r.stderr)
        (row,) = self.log_rows()
        self.assertIn("bad object " + "1" * 40, row["reason"])

    def test_a_git_error_after_more_output_than_one_argument_holds_is_still_logged(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        base = self.head(repo)
        self.commit_file(repo, "lost", REAL_EMAIL)
        lost = self.head(repo)
        self.commit_file(repo, "tip", REAL_EMAIL)
        (repo / ".git" / "objects" / lost[:2] / lost[2:]).unlink()
        limit = 32 * os.sysconf("SC_PAGE_SIZE")  # the most Linux takes as one argument: 128 KB, or 512 KB on a machine with 16 KB memory pages
        env = dict(self.env, GIT_TRACE_REFS="1")  # git writes one line for each of these branches, then its error
        names = ["refs/remotes/origin/%s-%06d" % ("é" * 100, n) for n in range(limit // 200)]
        for last in ("", "x"):  # one byte more at the end moves the place where the guard cuts the text: once between two letters, once through one
            (repo / ".git" / "packed-refs").write_text("".join("%s %s\n" % (base, name) for name in names[:-1] + [names[-1] + last]))
            traced = subprocess.run(["git", "rev-list", "HEAD", "--not", "--remotes"], cwd=repo, env=env, capture_output=True).stderr
            self.assertGreater(len(traced), limit, "this test must exceed the limit of one argument")
            if traced[-60000] & 0xC0 == 0x80:
                break
        else:
            self.fail("this test must cut through a letter")
        r = self.run_guard(repo, self.head(repo), env=env)
        self.assertEqual(r.returncode, 1, r.stderr[-500:])
        (row,) = self.log_rows()
        self.assertEqual(row["rule"], "commits-not-listed")
        self.assertIn(lost, row["reason"])

    def test_the_printed_fetch_command_names_a_remote_but_never_shows_an_address(self):
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        self.assertIn("  git fetch origin '", self.run_guard(repo, self.head(repo), address="https://someone:p@ss@host.example/o/r.git").stderr)
        for given in ("https://someone:p@ss@host.example/o/r.git", "ssh://someone@host.example/o/r.git", "someone@host.example:o/r.git"):
            with self.subTest(given):
                r = self.run_guard(repo, self.head(repo), remote=given, address=given)
                self.assertIn("  git fetch ADDRESS_YOU_PUSHED_TO '", r.stderr)
                self.assertNotIn("someone", r.stderr)
                self.assertNotIn("ss@", r.stderr)

    def test_a_remote_tip_this_repo_does_not_have_does_not_switch_the_guard_off(self):
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        r = self.run_guard(repo, self.head(repo), remote_sha="1" * 40)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"author email is a placeholder ({NO_DOT_EMAIL})", r.stderr)

    def test_a_rebase_of_no_dot_commits_is_refused_until_the_printed_repair_command_runs(self):
        repo = self.branch_with_pushed_no_dot_commits()
        env = self.identity_env("Real Person", REAL_EMAIL)
        # An empty commit too: the printed command must fix it and keep it.
        empty = self.git("commit", "-q", "--allow-empty", "-m", "empty old3", cwd=repo, env=self.identity_env("Real Person", NO_DOT_EMAIL))
        self.assertEqual(empty.returncode, 0, empty.stderr)
        rebase = self.git("rebase", "-q", "origin/main", cwd=repo, env=env)
        self.assertEqual(rebase.returncode, 0, rebase.stderr)
        refused = self.run_guard(repo, self.head(repo))
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertEqual(refused.stderr.count(f"author email is a placeholder ({NO_DOT_EMAIL})"), 3, refused.stderr)
        self.run_repair(repo, refused.stderr)
        self.assertEqual(self.git("log", "--format=%s %ae %ce", "origin/main..HEAD", cwd=repo).stdout.splitlines(),
                         [f"empty old3 {REAL_EMAIL} {REAL_EMAIL}", f"add old2 {REAL_EMAIL} {REAL_EMAIL}", f"add old1 {REAL_EMAIL} {REAL_EMAIL}"])
        r = self.run_guard(repo, self.head(repo))
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_the_refusal_text_covers_several_commits_and_the_force_push_after_a_rebase(self):
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        text = self.run_guard(repo, self.head(repo)).stderr
        self.assertIn("For several commits, or one that is not the last", text)
        self.assertIn("It puts your name only where one was refused", text)
        self.assertNotIn("no force push is needed", text)
        self.assertIn("Then push as usual. If you rebased or changed commits you had already pushed to your own branch: git push --force-with-lease\n", text)
        self.assertEqual(text.count("--force-with-lease"), 1, text)
        self.assertIn("Never force-push main.", text)

    def test_the_repair_changes_only_the_role_that_was_refused(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        self.mark_pushed(repo, "main")
        env = {**self.identity_env("Someone Else", "someone@else.dev"), "GIT_COMMITTER_EMAIL": NO_DOT_EMAIL}
        for name in ("a", "b"):
            c = self.git("commit", "-q", "--allow-empty", "-m", name, cwd=repo, env=env)
            self.assertEqual(c.returncode, 0, c.stderr)
        text = self.run_guard(repo, self.head(repo)).stderr
        self.assertIn("  git commit --amend --allow-empty --no-edit ", text)  # no --reset-author: the author is fine
        self.run_repair(repo, text)
        self.assertEqual(self.git("log", "--format=%s %an %ae %cn %ce", "origin/main..", cwd=repo).stdout.splitlines(),
                         [f"{name} Someone Else someone@else.dev Real Person {REAL_EMAIL}" for name in ("b", "a")])

    def test_the_repair_keeps_the_backups_of_earlier_repairs(self):
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        self.mark_pushed(repo, "main")
        earlier = self.head(repo)
        self.assertEqual(self.git("update-ref", "refs/original/refs/heads/other", earlier, cwd=repo).returncode, 0)
        self.commit_file(repo, "bad", NO_DOT_EMAIL)
        before = self.head(repo)
        self.run_repair(repo, self.run_guard(repo, before).stderr)
        backups = self.git("for-each-ref", "--format=%(objectname)", "refs/original*", "refs/original*/**", cwd=repo).stdout.split()
        self.assertEqual(sorted(backups), sorted([earlier, before]))

    def test_after_a_rebase_and_the_repair_the_push_needs_the_force_the_text_names(self):
        repo, bare = self.branch_with_pushed_no_dot_commits(), self.bare_repo("remote.git")
        self.git("remote", "add", "origin", str(bare), cwd=repo)
        self.assertEqual(self.git("push", "-q", "origin", "main", "feature", cwd=repo).returncode, 0)
        rebase = self.git("rebase", "-q", "origin/main", cwd=repo, env=self.identity_env("Real Person", REAL_EMAIL))
        self.assertEqual(rebase.returncode, 0, rebase.stderr)
        text = self.run_guard(repo, self.head(repo)).stderr
        self.run_repair(repo, text)
        self.assertEqual(self.run_script().returncode, 0)  # the guard is on for both pushes (on a git that runs config hooks)
        plain = self.git("push", "origin", "feature", cwd=repo)
        self.assertIn("non-fast-forward", plain.stderr)
        self.assertIn("If you rebased or changed commits you had already pushed to your own branch: git push --force-with-lease\n", text)
        forced = self.git("push", "--force-with-lease", "origin", "feature", cwd=repo)
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", "feature").stdout.strip(), self.head(repo))

    def test_after_the_repair_on_main_with_only_unpushed_bad_commits_a_plain_push_works(self):
        repo, bare = self.work_repo("work", "Real Person", REAL_EMAIL), self.bare_repo("remote.git")
        self.git("remote", "add", "origin", str(bare), cwd=repo)
        self.assertEqual(self.git("push", "-q", "origin", "main", cwd=repo).returncode, 0)
        self.commit_file(repo, "a", NO_DOT_EMAIL)
        self.commit_file(repo, "b", NO_DOT_EMAIL)
        self.run_repair(repo, self.run_guard(repo, self.head(repo)).stderr)
        self.assertEqual(self.run_script().returncode, 0)  # the guard is on for the last push (on a git that runs config hooks)
        pushed = self.git("push", "-q", "origin", "main", cwd=repo)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.git("rev-parse", "origin/main", cwd=repo).stdout.strip(), self.head(repo))

    def test_the_repair_keeps_merges_files_and_other_authors_and_needs_no_origin_main(self):
        repo, bare = self.work_repo("work", "Real Person", REAL_EMAIL), self.bare_repo("remote.git")
        self.assertEqual(self.push(repo, bare).returncode, 0)  # by path, so there is no origin/main
        base = self.head(repo)
        self.git("switch", "-q", "-c", "side", cwd=repo)
        self.commit_file(repo, "side", "someone@else.dev")
        side = self.head(repo)
        self.git("switch", "-q", "main", cwd=repo)
        self.commit_file(repo, "bad", NO_DOT_EMAIL)
        self.assertEqual(self.git("merge", "-q", "--no-commit", "--no-ff", "side", cwd=repo, env=self.identity_env("Real Person", REAL_EMAIL)).returncode, 0)
        self.commit_file(repo, "made-in-the-merge", NO_DOT_EMAIL)
        self.commit_file(repo, "later", "someone@else.dev")
        tree = lambda: self.git("rev-parse", "HEAD^{tree}", cwd=repo).stdout
        before = tree()
        refused = self.run_guard(repo, self.head(repo), remote_sha=base)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        (repo / "sub").mkdir()
        self.run_repair(repo / "sub", refused.stderr)
        self.assertEqual(tree(), before)
        self.assertEqual(self.git("log", "--first-parent", "--format=%s %ae %ce", cwd=repo).stdout.splitlines(), [
            "add later someone@else.dev someone@else.dev", f"add made-in-the-merge {REAL_EMAIL} {REAL_EMAIL}", f"add bad {REAL_EMAIL} {REAL_EMAIL}", f"x {REAL_EMAIL} {REAL_EMAIL}"])
        self.assertEqual(self.git("rev-parse", "HEAD~1^2", "HEAD~3", cwd=repo).stdout.split(), [side, base])
        r = self.run_guard(repo, self.head(repo), remote_sha=base)
        self.assertEqual((r.returncode, r.stderr), (0, ""))


class WireScript(Scratch):
    def test_two_runs_leave_exactly_one_event_and_one_command(self):
        first = self.run_script()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("set hook.authorguard.event", first.stdout)
        self.assertIn("set hook.authorguard.command", first.stdout)
        self.assertEqual(self.config_values("hook.authorguard.event"), ["pre-push"])
        self.assertEqual(self.config_values("hook.authorguard.command"), [COMMAND])
        config = self.home / ".config/git/config"
        before = (config if config.exists() else self.home / ".gitconfig").read_bytes()
        second = self.run_script()
        self.assertEqual((second.returncode, second.stdout + second.stderr), (0, ""))
        self.assertEqual(self.config_values("hook.authorguard.event"), ["pre-push"])
        self.assertEqual(self.config_values("hook.authorguard.command"), [COMMAND])
        self.assertEqual((config if config.exists() else self.home / ".gitconfig").read_bytes(), before)

    def test_it_records_one_line_per_key_set_and_none_on_the_second_run(self):
        record = self.home / ".local/state/agent-harness/git-author-guard-linux.jsonl"
        self.run_script()
        self.assertEqual(len(record.read_text().splitlines()), 2)
        self.run_script()
        self.assertEqual(len(record.read_text().splitlines()), 2)
        keys = {json.loads(line)["key"] for line in record.read_text().splitlines()}
        self.assertEqual(keys, {"hook.authorguard.event", "hook.authorguard.command"})

    def test_other_settings_are_untouched_and_a_wrong_command_is_replaced_not_duplicated(self):
        self.git("config", "--global", "alias.st", "status")
        self.git("config", "--global", "hook.other.event", "pre-commit")
        self.git("config", "--global", "hook.other.command", "true")
        self.git("config", "--global", "hook.authorguard.command", "/somewhere/else")
        self.run_script()
        self.assertEqual(self.config_values("alias.st"), ["status"])
        self.assertEqual(self.config_values("hook.other.event"), ["pre-commit"])
        self.assertEqual(self.config_values("hook.other.command"), ["true"])
        self.assertEqual(self.config_values("hook.authorguard.command"), [COMMAND])
        self.assertEqual(self.config_values("hook.authorguard.event"), ["pre-push"])

    def test_it_updates_the_config_git_already_uses_and_does_not_create_gitconfig(self):
        config = self.home / ".config/git/config"
        config.parent.mkdir(parents=True)
        config.write_text("[alias]\n\tst = status\n")
        self.run_script()
        self.assertFalse((self.home / ".gitconfig").exists())
        self.assertIn("pre-push", config.read_text())
        self.assertEqual(self.config_values("hook.authorguard.event"), ["pre-push"])

    def test_a_later_empty_entry_that_clears_the_hook_is_repaired(self):
        config = self.home / ".config/git/config"
        config.parent.mkdir(parents=True)
        config.write_text(f"[hook \"authorguard\"]\n\tevent = pre-push\n\tevent =\n\tcommand = {COMMAND}\n\tcommand =\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.config_values("hook.authorguard.event"), ["pre-push"])
        self.assertEqual(self.config_values("hook.authorguard.command"), [COMMAND])
        third = self.run_script()
        self.assertEqual(third.stdout + third.stderr, "")
        self.assertEqual(self.config_values("hook.authorguard.event"), ["pre-push"])

    def test_no_git_is_a_notice_and_exit_0(self):
        empty = self.home / "empty"
        empty.mkdir()
        sh_dir = empty
        for tool in ("uname", "sh", "date", "mkdir", "tr", "sed", "dirname"):
            found = shutil.which(tool)
            if found:
                (sh_dir / tool).symlink_to(found)
        r = self.run_script(env={**self.env, "PATH": str(sh_dir)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("git is not installed", r.stdout)


@NEEDS_CONFIG_HOOKS
class RealPush(Scratch):
    """A real `git push` to a local bare repo, with the hook configured by running script 82, not by hand."""

    def wire(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_push_with_a_placeholder_author_is_blocked(self):
        self.wire()
        repo = self.work_repo("work", "t", PLACEHOLDER_EMAIL)
        bare = self.bare_repo("remote.git")
        r = self.push(repo, bare)
        self.assertNotEqual(r.returncode, 0, "the push must be refused, but it was accepted")
        self.assertIn("git-author-guard", r.stderr)
        self.assertIn("push refused", r.stderr)
        self.assertFalse(self.bare_has_main(bare))

    def test_a_push_with_a_no_dot_address_is_blocked(self):
        self.wire()
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        bare = self.bare_repo("remote.git")
        r = self.push(repo, bare)
        self.assertNotEqual(r.returncode, 0, "the push must be refused, but it was accepted")
        self.assertIn(f"author email is a placeholder ({NO_DOT_EMAIL})", r.stderr)
        self.assertFalse(self.bare_has_main(bare))

    def test_pushes_by_path_do_not_judge_commits_the_remote_already_has(self):
        repo, bare = self.work_repo("work", "Real Person", REAL_EMAIL), self.bare_repo("remote.git")
        self.git("switch", "-q", "-c", "feature", cwd=repo)
        self.commit_file(repo, "old", NO_DOT_EMAIL)
        push = lambda: self.git("push", "-q", str(bare), "feature", cwd=repo)
        remote_tip = lambda: self.git("--git-dir", str(bare), "rev-parse", "refs/heads/feature").stdout.strip()
        self.assertEqual(push().returncode, 0)  # before the guard is wired, so the bad commit is on the remote
        self.wire()
        with self.subTest("a good commit"):
            self.commit_file(repo, "good", REAL_EMAIL)
            r = push()
            self.assertEqual((r.returncode, remote_tip()), (0, self.head(repo)), r.stderr)
        with self.subTest("a merge of main"):
            self.git("switch", "-q", "main", cwd=repo)
            self.commit_file(repo, "main1", REAL_EMAIL)
            self.git("switch", "-q", "feature", cwd=repo)
            m = self.git("merge", "-q", "--no-edit", "main", cwd=repo, env=self.identity_env("Real Person", REAL_EMAIL))
            self.assertEqual(m.returncode, 0, m.stderr)
            r = push()
            self.assertEqual((r.returncode, remote_tip()), (0, self.head(repo)), r.stderr)
        with self.subTest("a new bad commit is still refused"):
            before = remote_tip()
            self.commit_file(repo, "bad", NO_DOT_EMAIL)
            r = push()
            self.assertNotEqual(r.returncode, 0, "the push must be refused, but it was accepted")
            self.assertEqual(r.stderr.count("author email is a placeholder"), 1, r.stderr)
            self.assertEqual(remote_tip(), before)
        self.assertEqual(self.git("for-each-ref", "refs/remotes", cwd=repo).stdout, "", "this test must run with no tracking ref")

    def test_a_new_branch_pushed_by_path_judges_old_commits_again_until_the_printed_fetch_runs(self):
        repo, bare = self.work_repo("work", "Real Person", NO_DOT_EMAIL), self.bare_repo("remote.git")
        old = self.head(repo)
        self.assertEqual(self.push(repo, bare).returncode, 0)  # before the guard is wired, so the bad commit is on the remote
        self.wire()
        self.git("switch", "-q", "-c", "new", cwd=repo)
        self.commit_file(repo, "good", REAL_EMAIL)
        push = lambda: self.git("push", "-q", str(bare), "new", cwd=repo)
        refused = push()
        self.assertNotEqual(refused.returncode, 0, "the push must be refused, but it was accepted")
        self.assertEqual(re.findall(r"commit (\w+): author email is a placeholder", refused.stderr), [old[:8]], refused.stderr)
        self.assertLess(refused.stderr.index("change nothing: fetch, then push again"), refused.stderr.index("filter-branch"))
        (command,) = [line.strip() for line in refused.stderr.splitlines() if line.strip().startswith("git fetch ")]
        self.assertIn(" ADDRESS_YOU_PUSHED_TO ", command)
        fetched = subprocess.run(["sh", "-c", command.replace("ADDRESS_YOU_PUSHED_TO", str(bare))], cwd=repo, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        r = push()
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_in_a_partial_clone_the_guard_does_not_fetch_the_remote_tip_it_lacks(self):
        repo, bare = self.work_repo("work", "Real Person", REAL_EMAIL), self.bare_repo("remote.git")
        self.assertEqual(self.push(repo, bare).returncode, 0)
        self.assertEqual(self.git("--git-dir", str(bare), "config", "uploadpack.allowFilter", "true").returncode, 0)
        partial = self.home / "partial"
        cloned = self.git("clone", "-q", "--filter=blob:none", f"file://{bare}", str(partial))
        self.assertEqual(cloned.returncode, 0, cloned.stderr)
        self.commit_file(repo, "ahead", REAL_EMAIL)
        self.assertEqual(self.push(repo, bare).returncode, 0)
        ahead = self.head(repo)
        self.commit_file(partial, "bad", NO_DOT_EMAIL)
        self.wire()
        r = self.git("push", "-q", "--force", "origin", "main", cwd=partial)
        self.assertNotEqual(r.returncode, 0, "the push must be refused, but it was accepted")
        self.assertIn(f"author email is a placeholder ({NO_DOT_EMAIL})", r.stderr)
        have = self.git("cat-file", "--batch-all-objects", "--batch-check", cwd=partial).stdout
        self.assertIn(self.head(partial), have)
        self.assertNotIn(ahead, have, "the guard contacted the remote: it fetched the tip this repo lacked")

    def test_a_push_with_a_real_identity_is_allowed(self):
        self.wire()
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        bare = self.bare_repo("remote.git")
        r = self.push(repo, bare)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.bare_has_main(bare))

    def test_with_no_hook_configured_the_placeholder_push_goes_through(self):
        repo = self.work_repo("work", "t", PLACEHOLDER_EMAIL)
        bare = self.bare_repo("remote.git")
        r = self.push(repo, bare)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.bare_has_main(bare))


def ignored(profile, chezmoi_os):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("{}\n")
        r = subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(cfg), "execute-template", "--override-data",
                            json.dumps({"profile": profile, "chezmoi": {"os": chezmoi_os}})],
                           input=(ROOT / ".chezmoiignore").read_text(), capture_output=True, text=True, timeout=120, env={**os.environ, "HOME": tmp})
    assert r.returncode == 0, r.stderr
    return {line.strip() for line in r.stdout.splitlines() if line.strip() and not line.startswith("#")}


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
class Deployment(unittest.TestCase):
    NAMES = ("82_git_author_guard_linux.sh", ".local/bin/git-author-guard")

    def test_only_personal_linux_gets_the_script_and_the_guard(self):
        personal = ignored("personal", "linux")
        for name in self.NAMES:
            self.assertNotIn(name, personal)
        for profile, chezmoi_os in (("personal", "darwin"), ("axon-work-computer", "darwin"), ("axon-work-computer", "linux"), ("termux", "android")):
            got = ignored(profile, chezmoi_os)
            for name in self.NAMES:
                with self.subTest(name, profile=profile, os=chezmoi_os):
                    self.assertIn(name, got)


if __name__ == "__main__":
    unittest.main()

"""The pre-push author guard and run_onchange_after_82_git_author_guard_linux.sh, which wires it into git. Everything runs in a private HOME with the real git.

Config hooks (hook.<name>.event / .command) need git 2.54 or newer. On an older git (the kgate pod and ubuntu-latest ship 2.43) the Probe and RealPush tests are
skipped with that reason, because no push there can run the guard. On git 2.54 or newer the Probe test fails, with a plain message, if this git does not run
config hooks or does not pass the pre-push lines on stdin; it is never skipped there, so a git that cannot run the guard is seen as red. The Refusal, WireScript
and Deployment tests run on every host.
"""
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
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


class LoginNeeded(http.server.BaseHTTPRequestHandler):
    """A web server that answers every request with a login demand."""

    def do_GET(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="x"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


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
        if bare.exists():
            return bare
        self.assertEqual(self.git("init", "-q", "--bare", "-b", "main", str(bare)).returncode, 0)
        return bare

    def head(self, repo):
        return self.git("rev-parse", "HEAD", cwd=repo).stdout.strip()

    def run_guard(self, repo, sha, env=None, remote_sha=ZERO, older=None, url=None, timeout=60):
        """Run the guard as a push of `sha` to `url` does (default: an empty remote). `older` is the tip of a second branch in the same push, listed first."""
        url = url or self.bare_repo("empty.git")
        stdin = f"refs/heads/older {older} refs/heads/older {ZERO}\n" if older else ""
        stdin += f"refs/heads/main {sha} refs/heads/main {remote_sha}\n"
        return subprocess.run([str(self.bin / "git-author-guard"), "origin", str(url)], cwd=repo, env=env or self.env, input=stdin, capture_output=True, text=True, timeout=timeout)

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


class AskingTheRemote(Scratch):
    """Before it refuses, the guard asks the remote which commits it already has."""
    UNASKED = "the remote did not say what it already has"

    def silent_server(self):
        """A git:// URL where connections are taken and never answered, and the socket behind it."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        server.setblocking(False)
        return f"git://127.0.0.1:{server.getsockname()[1]}/x.git", server

    def assert_refused_unasked(self, r):
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"author email is a placeholder ({NO_DOT_EMAIL})", r.stderr)
        self.assertIn("The remote did not say what it already has.", r.stderr)
        self.assertTrue(self.log_rows()[-1]["reason"].endswith(f"; {self.UNASKED}"), self.log_rows())

    def test_a_remote_that_never_answers_is_a_refusal_not_a_hang(self):
        url, server = self.silent_server()
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        r = self.run_guard(repo, self.head(repo), url=url, timeout=10)  # a guard that waits longer than this fails here
        self.assert_refused_unasked(r)
        server.accept()[0].close()  # raises if the guard never asked

    def test_a_push_that_passes_does_not_ask_the_remote(self):
        url, server = self.silent_server()
        repo = self.work_repo("work", "Real Person", REAL_EMAIL)
        r = self.run_guard(repo, self.head(repo), url=url)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        with self.assertRaises(BlockingIOError):
            server.accept()

    def test_a_remote_with_none_of_the_commits_has_answered(self):
        repo, other = self.work_repo("work", "Real Person", NO_DOT_EMAIL), self.work_repo("other", "Someone Else", REAL_EMAIL)
        for name, url in (("an empty remote", self.bare_repo("empty.git")), ("a remote with another history", other)):
            with self.subTest(name):
                r = self.run_guard(repo, self.head(repo), url=url)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertNotIn("The remote did not say", r.stderr)
                self.assertNotIn(self.UNASKED, self.log_rows()[-1]["reason"])

    def test_a_push_that_passes_because_the_remote_was_asked_leaves_one_log_row_with_the_time_it_took(self):
        repo, bare = self.work_repo("work", "Real Person", NO_DOT_EMAIL), self.bare_repo("remote.git")
        self.assertEqual(self.push(repo, bare).returncode, 0)
        self.commit_file(repo, "good", REAL_EMAIL)
        r = self.run_guard(repo, self.head(repo), env={**self.env, "T3CODE_THREAD_ID": "thread-1"}, url=bare)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        (row,) = self.log_rows()
        self.assertEqual((row["action"], row["tool"], row["rule"], row["exit"], row["session"]), ("allow", "git-author-guard", "placeholder-author", 0, "thread-1"))
        self.assertGreater(row["duration_ms"], 0)

    def test_only_the_new_bad_commits_are_refused_when_the_remote_has_old_ones_on_several_branches(self):
        repo, bare = self.work_repo("work", "Real Person", REAL_EMAIL), self.bare_repo("remote.git")
        for branch in ("one", "two"):
            self.git("switch", "-q", "-c", branch, "main", cwd=repo)
            for n in range(20):  # more than git offers the remote in one go
                self.commit_file(repo, f"{branch}{n}", NO_DOT_EMAIL)
            self.assertEqual(self.git("push", "-q", str(bare), branch, cwd=repo).returncode, 0)
        m = self.git("merge", "-q", "--no-edit", "one", cwd=repo, env=self.identity_env("Real Person", REAL_EMAIL))
        self.assertEqual(m.returncode, 0, m.stderr)
        new = []
        for n in range(20):
            self.commit_file(repo, f"new{n}", NO_DOT_EMAIL)
            new.append(self.head(repo)[:8])
        r = self.run_guard(repo, self.head(repo), url=bare)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(sorted(re.findall(r"commit (\w+): author email", r.stderr)), sorted(new))

    def test_a_push_that_only_deletes_a_branch_passes_in_silence(self):
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        r = self.run_guard(repo, ZERO, remote_sha=self.head(repo))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_an_unreadable_answer_is_a_refusal(self):
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        stub = self.home / "stub"
        stub.mkdir()
        (stub / "git").write_text(f'#!/bin/sh\ncase " $* " in *" fetch "*) echo "Welcome to the login page"; exit 0 ;; esac\nexec {shutil.which("git")} "$@"\n')
        (stub / "git").chmod(0o755)
        r = self.run_guard(repo, self.head(repo), env={**self.env, "PATH": f"{stub}:{self.env['PATH']}"})
        self.assert_refused_unasked(r)

    def test_a_remote_that_wants_a_login_is_a_refusal_with_no_prompt(self):
        asked = self.home / "asked"
        askpass = self.home / "askpass"
        askpass.write_text(f"#!/bin/sh\necho \"$1\" >> {asked}\necho x\n")
        askpass.chmod(0o755)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LoginNeeded)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/x.git"
        env = {**self.env, "GIT_ASKPASS": str(askpass)}
        self.git("ls-remote", url, env=env)
        self.assertTrue(asked.exists(), "a plain git asks this remote for a login, or this test proves nothing")
        asked.unlink()
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        self.assert_refused_unasked(self.run_guard(repo, self.head(repo), env=env, url=url))
        self.assertFalse(asked.exists(), "the guard must not ask for a login")

    def test_the_printed_fetch_lets_a_push_through_when_the_remote_has_the_commit(self):
        repo, bare = self.work_repo("work", "Real Person", NO_DOT_EMAIL), self.bare_repo("remote.git")
        self.assertEqual(self.push(repo, bare).returncode, 0)
        gone = self.home / "gone.git"
        refused = self.run_guard(repo, self.head(repo), url=gone)
        self.assert_refused_unasked(refused)
        (command,) = [line.strip() for line in refused.stderr.splitlines() if line.strip().startswith("git fetch ")]
        fetched = subprocess.run(["sh", "-c", command.replace("URL", str(bare))], cwd=repo, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        r = self.run_guard(repo, self.head(repo), url=gone)
        self.assertEqual((r.returncode, r.stderr), (0, ""))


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

    def test_a_remote_tip_this_repo_does_not_have_does_not_switch_the_guard_off(self):
        repo = self.work_repo("work", "Real Person", NO_DOT_EMAIL)
        r = self.run_guard(repo, self.head(repo), remote_sha="1" * 40)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"author email is a placeholder ({NO_DOT_EMAIL})", r.stderr)

    def test_a_rebase_of_no_dot_commits_is_refused_until_the_printed_repair_command_runs(self):
        repo = self.branch_with_pushed_no_dot_commits()
        env = self.identity_env("Real Person", REAL_EMAIL)
        # An empty commit too: a plain amend stops on one, and the printed command must not.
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
        self.assertIn("makes you the author of the commits named above", text)
        self.assertNotIn("no force push is needed", text)
        self.assertIn("Then push as usual. Only if the repair rewrote commits you had already pushed to your own branch: git push --force-with-lease\n", text)
        self.assertEqual(text.count("--force-with-lease"), 1, text)
        self.assertIn("Never force-push main.", text)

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
        refused = self.run_guard(repo, self.head(repo), remote_sha=base, url=bare)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        (repo / "sub").mkdir()
        self.run_repair(repo / "sub", refused.stderr)
        self.assertEqual(tree(), before)
        self.assertEqual(self.git("log", "--first-parent", "--format=%s %ae %ce", cwd=repo).stdout.splitlines(), [
            "add later someone@else.dev someone@else.dev", f"add made-in-the-merge {REAL_EMAIL} {REAL_EMAIL}", f"add bad {REAL_EMAIL} {REAL_EMAIL}", f"x {REAL_EMAIL} {REAL_EMAIL}"])
        self.assertEqual(self.git("rev-parse", "HEAD~1^2", "HEAD~3", cwd=repo).stdout.split(), [side, base])
        r = self.run_guard(repo, self.head(repo), remote_sha=base, url=bare)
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

    def test_a_new_branch_pushed_by_path_does_not_judge_what_the_remote_has_on_other_branches(self):
        repo, bare = self.work_repo("work", "Real Person", NO_DOT_EMAIL), self.bare_repo("remote.git")
        self.assertEqual(self.push(repo, bare).returncode, 0)  # before the guard is wired, so main's bad commit is on the remote
        self.wire()
        push = lambda branch: self.git("push", "-q", str(bare), branch, cwd=repo)
        remote_has = lambda branch: self.git("--git-dir", str(bare), "rev-parse", "--verify", "-q", f"refs/heads/{branch}").stdout.strip()
        self.git("switch", "-q", "-c", "new", cwd=repo)
        self.commit_file(repo, "good", REAL_EMAIL)
        with self.subTest("a good commit"):
            r = push("new")
            self.assertEqual((r.returncode, r.stderr, remote_has("new")), (0, "", self.head(repo)))
        with self.subTest("a new bad commit is still refused"):
            self.git("switch", "-q", "-c", "bad", cwd=repo)
            self.commit_file(repo, "bad", NO_DOT_EMAIL)
            r = push("bad")
            self.assertNotEqual(r.returncode, 0, "the push must be refused, but it was accepted")
            self.assertEqual(re.findall(r"commit (\w+): author email is a placeholder", r.stderr), [self.head(repo)[:8]], r.stderr)
            self.assertNotIn("The remote did not say", r.stderr)
            self.assertEqual(remote_has("bad"), "")
        self.assertEqual(self.git("for-each-ref", "refs/remotes", cwd=repo).stdout, "", "this test must run with no tracking ref")

    def test_an_old_commit_is_not_judged_again_whatever_the_remote_calls_it(self):
        for name in ("tags/v1", "pull/1/head", "heads/moved-on"):
            with self.subTest(name):
                self.git("config", "--global", "--unset-all", "hook.authorguard.event")
                repo, bare = self.work_repo(f"work-{name[:4]}", "Real Person", NO_DOT_EMAIL), self.bare_repo(f"{name[:4]}.git")
                self.assertEqual(self.git("push", "-q", str(bare), f"HEAD:refs/{name}", cwd=repo).returncode, 0)
                if name == "heads/moved-on":  # another checkout has since pushed a commit that this repo does not have
                    other = self.home / "other"
                    self.assertEqual(self.git("clone", "-q", "-b", "moved-on", str(bare), str(other)).returncode, 0)
                    self.commit_file(other, "ahead", REAL_EMAIL)
                    self.assertEqual(self.git("push", "-q", "origin", "moved-on", cwd=other).returncode, 0)
                    self.assertNotEqual(self.git("cat-file", "-e", self.head(other), cwd=repo).returncode, 0)
                self.wire()
                self.commit_file(repo, "good", REAL_EMAIL)
                r = self.git("push", "-q", str(bare), "HEAD:refs/heads/topic", cwd=repo)
                self.assertEqual((r.returncode, r.stderr), (0, ""))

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

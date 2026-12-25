"""Proves copying a scratch git repo right after a commit fails on maintenance.lock
without scripts/ci-offline/gitconfig and passes with GIT_CONFIG_SYSTEM pointed at it."""
import os, shutil, subprocess, tempfile, time, unittest
from pathlib import Path


def wait_until(pred, what, timeout=30.0):
    # safety-deadline: bound wait for held git maintenance so a broken signal fails fast
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def release_fifo(fifo):
    try:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, b"go\n")
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def commit_and_copy(use_gitconfig):
    git = shutil.which("git")
    assert git, "git is required"
    with tempfile.TemporaryDirectory(prefix="ci-offline-git-") as tmp:
        w = Path(tmp)
        core = subprocess.check_output([git, "--exec-path"], text=True).strip()
        (w / "core").mkdir()
        for entry in os.listdir(core):
            if entry != "git":
                os.symlink(os.path.join(core, entry), w / "core" / entry)
        held, go = w / "held", w / "go"
        os.mkfifo(go)
        (w / "core/git").write_text(f'#!/bin/sh\ncase " $* " in *" commit-graph write "*) : > "{held}"; read -r _ < "{go}";; esac\nexec "{git}" "$@"\n')
        (w / "core/git").chmod(0o755)
        (w / "gitconfig").write_text('[maintenance "commit-graph"]\n\tenabled = true\n\tauto = -1\n[maintenance "gc"]\n\tenabled = false\n[maintenance]\n\tautoDetach = true\n[gc]\n\tautoDetach = true\n')
        cfg = os.environ.get("GIT_CONFIG_SYSTEM") or ""
        if use_gitconfig:
            assert cfg.endswith("scripts/ci-offline/gitconfig") and os.path.isfile(cfg), f"runner did not set GIT_CONFIG_SYSTEM: {cfg!r}"
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(w), "GIT_EXEC_PATH": str(w / "core"), "GIT_CONFIG_GLOBAL": str(w / "gitconfig"),
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0",
               **({"GIT_CONFIG_SYSTEM": cfg} if use_gitconfig else {"GIT_CONFIG_NOSYSTEM": "1"})}
        repo = w / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
        (repo / "a.txt").write_text("one\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
        commit = subprocess.Popen(["git", "commit", "-q", "-m", "seed"], cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        lock, orig_copy2, err = repo / ".git/objects/maintenance.lock", shutil.copy2, None
        try:
            if not use_gitconfig:
                wait_until(lambda: held.exists() and lock.exists(), "git maintenance.lock")
            else:
                assert commit.wait(timeout=30) == 0, commit.stderr.read()

            def copy_fn(src, dst, *, follow_symlinks=True):
                if str(src).endswith("maintenance.lock"):
                    wait_until(lambda: (not os.path.lexists(src)) or release_fifo(go), "maintenance release")
                    wait_until(lambda: not os.path.lexists(src), "maintenance.lock removal")
                return orig_copy2(src, dst, follow_symlinks=follow_symlinks)

            try:
                shutil.copytree(repo, w / "copy", symlinks=True, copy_function=copy_fn)
            except Exception as exc:
                err = exc
        finally:
            if held.exists() and lock.exists():
                wait_until(lambda: (not lock.exists()) or release_fifo(go), "maintenance cleanup")
            commit.wait(timeout=30)
            commit.stderr.close()
        return held.exists(), err


class CiOfflineGitTest(unittest.TestCase):
    def test_copy_right_after_commit_fails_without_setting_and_passes_with_it(self):
        started, err = commit_and_copy(use_gitconfig=False)
        self.assertTrue(started, "control: git did not start maintenance")
        self.assertIsInstance(err, shutil.Error)
        self.assertIn("maintenance.lock", str(err))
        started, err = commit_and_copy(use_gitconfig=True)
        self.assertFalse(started, "GIT_CONFIG_SYSTEM did not stop git maintenance")
        self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main()

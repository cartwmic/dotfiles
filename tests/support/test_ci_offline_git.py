"""Proves copying a scratch git repo right after a commit fails on maintenance.lock
without scripts/ci-offline/git and passes with the runner's wrapper even under a clean env
setting GIT_CONFIG_NOSYSTEM=1 or GIT_CONFIG_SYSTEM=/dev/null."""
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


def real_git():
    p = os.environ.get("CI_OFFLINE_REAL_GIT")
    if p and os.access(p, os.X_OK):
        return p
    clean = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep) if not d.rstrip("/").endswith(("scripts/ci-offline", "scripts/ci-offline/git-bin")))
    found = shutil.which("git", path=clean)
    assert found, "real git not found"
    return found


def commit_and_copy(use_wrapper, extra_env=None):
    rg = real_git()
    with tempfile.TemporaryDirectory(prefix="ci-offline-git-") as tmp:
        w = Path(tmp)
        core = subprocess.check_output([rg, "--exec-path"], text=True).strip()
        (w / "core").mkdir()
        for entry in os.listdir(core):
            if entry != "git":
                os.symlink(os.path.join(core, entry), w / "core" / entry)
        held, go = w / "held", w / "go"
        os.mkfifo(go)
        (w / "core/git").write_text(f'#!/bin/sh\ncase " $* " in *" commit-graph write "*) : > "{held}"; read -r _ < "{go}";; esac\nexec "{rg}" "$@"\n')
        (w / "core/git").chmod(0o755)
        (w / "gitconfig").write_text('[maintenance "commit-graph"]\n\tenabled = true\n\tauto = -1\n[maintenance "gc"]\n\tenabled = false\n[maintenance]\n\tautoDetach = true\n[gc]\n\tautoDetach = true\n')
        runner_path = os.environ.get("PATH", "")
        clean_path = os.pathsep.join(d for d in runner_path.split(os.pathsep) if not d.rstrip("/").endswith(("scripts/ci-offline", "scripts/ci-offline/git-bin")))
        if use_wrapper:
            assert any(d.rstrip("/").endswith(("scripts/ci-offline", "scripts/ci-offline/git-bin")) for d in runner_path.split(os.pathsep)), f"runner did not put scripts/ci-offline on PATH: {runner_path!r}"
        env = {"PATH": runner_path if use_wrapper else clean_path, "HOME": str(w), "GIT_EXEC_PATH": str(w / "core"), "GIT_CONFIG_GLOBAL": str(w / "gitconfig"),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0",
               **(extra_env or {})}
        repo = w / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
        (repo / "a.txt").write_text("one\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
        commit = subprocess.Popen(["git", "commit", "-q", "-m", "seed"], cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        lock, orig_copy2, err = repo / ".git/objects/maintenance.lock", shutil.copy2, None
        try:
            if not use_wrapper:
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
    def test_copy_right_after_commit_fails_without_wrapper_and_passes_with_it(self):
        started, err = commit_and_copy(use_wrapper=False)
        self.assertTrue(started, "control: git did not start maintenance")
        self.assertIsInstance(err, shutil.Error)
        self.assertIn("maintenance.lock", str(err))
        for extra in (None, {"GIT_CONFIG_SYSTEM": "/dev/null"}):
            started, err = commit_and_copy(use_wrapper=True, extra_env=extra)
            self.assertFalse(started, f"scripts/ci-offline/git did not stop maintenance ({extra})")
            self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main()

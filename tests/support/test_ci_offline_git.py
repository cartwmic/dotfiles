"""scripts/ci-offline/git: turns Git's automatic background maintenance off once for every test suite.

Many tests commit or push to a scratch repository and immediately copy it (shutil.copytree / gitcopy.copytree).
When git starts `maintenance run --auto` in the background, `.git/objects/maintenance.lock` appears and disappears
while the copy walks `objects/`, causing ENOENT. Putting `scripts/ci-offline/git` first on PATH stops that once for
every suite, without changing git outside tests and without preventing explicit maintenance tests.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OFFLINE = REPO / "scripts/ci-offline"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitcopy  # noqa: E402


def real_git():
    given = os.environ.get("CI_OFFLINE_REAL_GIT")
    if given and os.path.isfile(given) and os.access(given, os.X_OK):
        return given
    clean_path = os.pathsep.join(
        d for d in os.environ.get("PATH", "").split(os.pathsep)
        if not d.rstrip("/").endswith("scripts/ci-offline")
    )
    found = shutil.which("git", path=clean_path)
    if not found:
        raise RuntimeError("no real git found on PATH")
    return found


def clean_env(path, **extra):
    """A minimal environment like tests build when isolating git: no inherited GIT_CONFIG_COUNT or user config."""
    env = {
        "PATH": path,
        "HOME": extra.pop("HOME", tempfile.gettempdir()),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    env.update(extra)
    return env


def run_commit_and_copy_with_held_maintenance(use_wrapper):
    """Run a scratch commit + copy with git's real commit-graph maintenance configured to trigger on every commit
    and held open until the copy reaches maintenance.lock. Returns (maintenance_started, copy_error)."""
    rg = real_git()
    with tempfile.TemporaryDirectory(prefix="ci-offline-git-") as tmp:
        w = Path(tmp)
        core = subprocess.check_output([rg, "--exec-path"], text=True).strip()
        (w / "core").mkdir()
        for entry in os.listdir(core):
            if entry != "git":
                os.symlink(os.path.join(core, entry), w / "core" / entry)
        held = w / "held"
        go = w / "go"
        os.mkfifo(go)
        (w / "core/git").write_text(
            "#!/bin/sh\n"
            f'case " $* " in *" commit-graph write "*) : > "{held}"; read -r _ < "{go}";; esac\n'
            f'exec "{rg}" "$@"\n'
        )
        (w / "core/git").chmod(0o755)
        (w / "gitconfig").write_text(
            '[maintenance "commit-graph"]\n\tenabled = true\n\tauto = -1\n'
            '[maintenance "gc"]\n\tenabled = false\n'
            '[maintenance]\n\tautoDetach = true\n'
            '[gc]\n\tautoDetach = true\n'
        )
        base_path = os.pathsep.join(
            d for d in os.environ.get("PATH", "").split(os.pathsep)
            if not d.rstrip("/").endswith("scripts/ci-offline")
        )
        path = f"{OFFLINE}{os.pathsep}{base_path}" if use_wrapper else base_path
        env = clean_env(
            path,
            HOME=str(w),
            GIT_EXEC_PATH=str(w / "core"),
            GIT_CONFIG_GLOBAL=str(w / "gitconfig"),
        )
        if use_wrapper:
            env["CI_OFFLINE_REAL_GIT"] = rg
        repo = w / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
        (repo / "a.txt").write_text("one\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
        # Start commit asynchronously so if git detaches or blocks waiting for commit-graph, we can detect `held`
        # without hanging even on git versions where maintenance runs before commit returns.
        commit = subprocess.Popen(
            ["git", "commit", "-q", "-m", "seed"],
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Wait until either commit finishes or maintenance enters commit-graph write.
        while commit.poll() is None and not held.exists():
            time.sleep(0.01)
        if not use_wrapper:
            # Wait for detached background maintenance to reach commit-graph write while holding maintenance.lock.
            while not held.exists():
                time.sleep(0.01)
            while not (repo / ".git/objects/maintenance.lock").exists():
                time.sleep(0.01)
        else:
            commit.wait(timeout=30)
            if commit.returncode != 0:
                raise AssertionError(f"git commit failed with exit {commit.returncode}")

        copy_error = None
        orig_copy2 = shutil.copy2

        def release_on_lock(src, dst, *, follow_symlinks=True):
            if str(src).endswith("maintenance.lock"):
                with open(go, "w") as pipe:
                    pipe.write("go\n")
                while os.path.lexists(src):
                    time.sleep(0.01)
            return orig_copy2(src, dst, follow_symlinks=follow_symlinks)

        try:
            shutil.copytree(repo, w / "copy", symlinks=True, copy_function=release_on_lock)
        except Exception as exc:
            copy_error = exc
        finally:
            if held.exists():
                try:
                    fd = os.open(go, os.O_WRONLY | os.O_NONBLOCK)
                    try:
                        os.write(fd, b"go\n")
                    finally:
                        os.close(fd)
                except OSError:
                    pass
            commit.wait(timeout=30)
            while (repo / ".git/objects/maintenance.lock").exists():
                time.sleep(0.01)
        return held.exists(), copy_error


class CiOfflineGitTest(unittest.TestCase):
    def test_copy_right_after_commit_fails_without_wrapper_and_passes_with_it(self):
        """Example 1 & Done-when: holding git maintenance open during a copy fails without the wrapper and passes with it."""
        started_without, err_without = run_commit_and_copy_with_held_maintenance(use_wrapper=False)
        self.assertTrue(started_without, "control failed: real git did not start maintenance")
        self.assertIsInstance(err_without, shutil.Error, f"expected shutil.Error on vanished lock, got {err_without!r}")
        self.assertIn("maintenance.lock", str(err_without))

        started_with, err_with = run_commit_and_copy_with_held_maintenance(use_wrapper=True)
        self.assertFalse(started_with, "wrapper did not prevent git background maintenance")
        self.assertIsNone(err_with, f"copy failed even with wrapper: {err_with!r}")

    def test_new_test_in_clean_env_is_safe_without_knowing_about_maintenance(self):
        """Example 2: a brand-new test that builds a clean env and knows nothing about git maintenance is safe."""
        rg = real_git()
        with tempfile.TemporaryDirectory(prefix="ci-offline-new-") as tmp:
            w = Path(tmp)
            env = clean_env(f"{OFFLINE}{os.pathsep}{os.path.dirname(rg)}", HOME=str(w), CI_OFFLINE_REAL_GIT=rg)
            repo = w / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
            self.assertEqual(
                subprocess.check_output(["git", "config", "--get", "--type=bool", "maintenance.auto"], cwd=repo, env=env, text=True).strip(),
                "false",
            )
            self.assertEqual(
                subprocess.check_output(["git", "config", "--get", "gc.auto"], cwd=repo, env=env, text=True).strip(),
                "0",
            )
            (repo / "file.txt").write_text("hello\n")
            subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
            traced = subprocess.run(
                ["git", "commit", "-q", "-m", "init"],
                cwd=repo,
                env={**env, "GIT_TRACE": "1"},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertNotIn("maintenance", traced.stderr)
            self.assertNotIn("gc --auto", traced.stderr)
            gitcopy.copytree(repo, w / "copy")
            self.assertEqual((w / "copy/file.txt").read_text(), "hello\n")

    def test_bare_push_receiver_also_has_maintenance_off(self):
        """Pushing to a local bare origin runs git-receive-pack; GIT_CONFIG_COUNT covers the receiver too."""
        rg = real_git()
        with tempfile.TemporaryDirectory(prefix="ci-offline-push-") as tmp:
            w = Path(tmp)
            env = clean_env(f"{OFFLINE}{os.pathsep}{os.path.dirname(rg)}", HOME=str(w), CI_OFFLINE_REAL_GIT=rg)
            bare = w / "origin.git"
            repo = w / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], env=env, check=True)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
            (repo / "a.txt").write_text("a\n")
            subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=env, check=True)
            traced = subprocess.run(
                ["git", "push", "-q", str(bare), "main"],
                cwd=repo,
                env={**env, "GIT_TRACE": "1"},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertNotIn("maintenance", traced.stderr)
            self.assertNotIn("gc --auto", traced.stderr)

    def test_real_copy_errors_still_fail(self):
        """Keeping real copy errors fatal: a missing file during copytree still raises."""
        with tempfile.TemporaryDirectory(prefix="ci-offline-realerr-") as tmp:
            w = Path(tmp)
            src = w / "src"
            src.mkdir()
            victim = src / "real.txt"
            victim.write_text("data\n")
            orig_copy2 = shutil.copy2

            def vanish_real_file(s, d, *, follow_symlinks=True):
                if Path(s) == victim:
                    victim.unlink()
                return orig_copy2(s, d, follow_symlinks=follow_symlinks)

            with self.assertRaises(shutil.Error) as ctx:
                shutil.copytree(src, w / "dst", symlinks=True, copy_function=vanish_real_file)
            self.assertIn("real.txt", str(ctx.exception))

    def test_git_maintenance_can_still_be_tested_explicitly(self):
        """Tests that test maintenance itself can opt back in via repo config, -c, GIT_CONFIG_COUNT, or CI_OFFLINE_ALLOW_GIT_MAINTENANCE=1."""
        rg = real_git()
        base = clean_env(f"{OFFLINE}{os.pathsep}{os.path.dirname(rg)}", CI_OFFLINE_REAL_GIT=rg)
        cli = subprocess.check_output(["git", "-c", "maintenance.auto=true", "config", "--get", "--type=bool", "maintenance.auto"], env=base, text=True).strip()
        self.assertEqual(cli, "true")
        env_override = {**base, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "true"}
        got_env = subprocess.check_output(["git", "config", "--get", "--type=bool", "maintenance.auto"], env=env_override, text=True).strip()
        self.assertEqual(got_env, "true")
        with tempfile.TemporaryDirectory(prefix="ci-offline-local-") as tmp:
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp, env=base, check=True)
            subprocess.run(["git", "config", "maintenance.auto", "true"], cwd=tmp, env=base, check=True)
            got_local = subprocess.check_output(["git", "config", "--get", "--type=bool", "maintenance.auto"], cwd=tmp, env=base, text=True).strip()
            self.assertEqual(got_local, "true")
        allow_env = {**base, "CI_OFFLINE_ALLOW_GIT_MAINTENANCE": "1"}
        r = subprocess.run(["git", "config", "--get", "maintenance.auto"], env=allow_env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0, "CI_OFFLINE_ALLOW_GIT_MAINTENANCE=1 should leave maintenance.auto unset")

    def test_caller_git_config_count_entries_are_preserved(self):
        """Callers that pass their own GIT_CONFIG_COUNT entries (e.g. http.extraHeader) keep them alongside maintenance.auto=false."""
        rg = real_git()
        env = clean_env(
            f"{OFFLINE}{os.pathsep}{os.path.dirname(rg)}",
            CI_OFFLINE_REAL_GIT=rg,
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.extraHeader",
            GIT_CONFIG_VALUE_0="Authorization: token test-val",
        )
        self.assertEqual(
            subprocess.check_output(["git", "config", "--get", "http.extraHeader"], env=env, text=True).strip(),
            "Authorization: token test-val",
        )
        self.assertEqual(
            subprocess.check_output(["git", "config", "--get", "--type=bool", "maintenance.auto"], env=env, text=True).strip(),
            "false",
        )
        self.assertEqual(
            subprocess.check_output(["git", "config", "--get", "gc.auto"], env=env, text=True).strip(),
            "0",
        )

    def test_symlinked_wrapper_and_missing_real_git(self):
        """A test that symlinks git from PATH into a private bin/ works; a PATH with no git behind the wrapper exits 127."""
        rg = real_git()
        with tempfile.TemporaryDirectory(prefix="ci-offline-link-") as tmp:
            bare = Path(tmp) / "bin"
            bare.mkdir()
            (bare / "git").symlink_to(OFFLINE / "git")
            env = clean_env(str(bare), HOME=tmp, CI_OFFLINE_REAL_GIT=rg)
            out = subprocess.check_output([str(bare / "git"), "config", "--get", "--type=bool", "maintenance.auto"], env=env, text=True).strip()
            self.assertEqual(out, "false")

        bad = subprocess.run([str(OFFLINE / "git"), "--version"], capture_output=True, text=True, env={"PATH": f"{OFFLINE}:/nonexistent"})
        self.assertEqual(bad.returncode, 127)
        self.assertIn("no git on PATH", bad.stderr)

    def test_all_test_runners_put_ci_offline_git_on_path(self):
        """Every test runner (ci-linux.sh, ci-suite, test-changed, macOS mise-tests) wires CI_OFFLINE_REAL_GIT and scripts/ci-offline."""
        self.assertTrue(os.access(OFFLINE / "git", os.X_OK))
        for rel in ("scripts/ci-linux.sh", "scripts/ci-suite", "scripts/test-changed"):
            text = (REPO / rel).read_text()
            self.assertIn("CI_OFFLINE_REAL_GIT", text, rel)
            self.assertIn("scripts/ci-offline", text, rel)
        ci_yml = (REPO / ".github/workflows/ci.yml").read_text()
        job = ci_yml[ci_yml.index("\n  mise-tests:\n"):]
        self.assertIn('echo "CI_OFFLINE_REAL_GIT=$(command -v git)" >> "$GITHUB_ENV"', job)
        self.assertIn('echo "$PWD/scripts/ci-offline" >> "$GITHUB_PATH"', job)


if __name__ == "__main__":
    unittest.main()

"""scripts/ci-offline/git: turns Git's automatic background maintenance off once for every test suite.

Many tests commit or push to a scratch repository and then copy it (shutil.copytree / gitcopy.copytree).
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


def wait_until(predicate, what, timeout=30.0):
    """Wait until predicate() is truthy, raising AssertionError on expiry."""
    deadline = time.monotonic() + timeout
    # safety-deadline: bound wait if git maintenance never starts or fails to release maintenance.lock
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def release_fifo(fifo_path):
    """Try to unblock a reader waiting on fifo_path. Returns True once a reader accepts the byte."""
    try:
        fd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, b"go\n")
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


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
        commit = subprocess.Popen(
            ["git", "commit", "-q", "-m", "seed"],
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )

        def check_commit_healthy():
            rc = commit.poll()
            if rc is not None and rc != 0:
                err = commit.stderr.read() if commit.stderr else ""
                raise AssertionError(f"git commit failed with exit {rc}: {err}")
            return rc is not None

        copy_error = None
        orig_copy2 = shutil.copy2
        lock_file = repo / ".git/objects/maintenance.lock"
        try:
            wait_until(lambda: check_commit_healthy() or held.exists(), "git commit or maintenance start")
            if not use_wrapper:
                wait_until(lambda: (check_commit_healthy() and False) or held.exists(), "git maintenance to start")
                wait_until(lambda: lock_file.exists(), "maintenance.lock to appear")
            else:
                commit.wait(timeout=30)
                if commit.returncode != 0:
                    err = commit.stderr.read() if commit.stderr else ""
                    raise AssertionError(f"git commit failed with exit {commit.returncode}: {err}")

            def release_on_lock(src, dst, *, follow_symlinks=True):
                if str(src).endswith("maintenance.lock"):
                    wait_until(
                        lambda: (not os.path.lexists(src)) or release_fifo(go),
                        "reader to open maintenance release pipe",
                    )
                    wait_until(lambda: not os.path.lexists(src), "maintenance.lock to disappear")
                return orig_copy2(src, dst, follow_symlinks=follow_symlinks)

            try:
                shutil.copytree(repo, w / "copy", symlinks=True, copy_function=release_on_lock)
            except Exception as exc:
                copy_error = exc
        finally:
            if held.exists() and lock_file.exists():
                wait_until(
                    lambda: (not lock_file.exists()) or release_fifo(go),
                    "maintenance release cleanup",
                )
            try:
                commit.wait(timeout=30)
            except subprocess.TimeoutExpired:
                commit.kill()
                commit.wait()
            if commit.stderr:
                commit.stderr.close()
            if lock_file.exists():
                wait_until(lambda: not lock_file.exists(), "maintenance.lock cleanup")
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

    def test_new_test_run_through_ci_suite_is_safe_without_knowing_about_maintenance(self):
        """Example 2: a brand-new plain unittest run through scripts/ci-suite gets maintenance off automatically,
        even when the test builds a clean env with GIT_CONFIG_GLOBAL=/dev/null and GIT_CONFIG_SYSTEM=/dev/null."""
        with tempfile.TemporaryDirectory(prefix="ci-offline-new-") as tmp:
            root = Path(tmp) / "repo"
            (root / "scripts").mkdir(parents=True)
            for rel in (
                "scripts/ci-suite",
                "scripts/ci-par.py",
                "scripts/ci-par-suites.py",
                "scripts/ci-par-fork.py",
                "dot_local/share/agent-harness/workflow_clients/tier0-preflight.py",
            ):
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO / rel, dest)
            shutil.copytree(OFFLINE, root / "scripts/ci-offline")
            suite = root / "tests/brand-new"
            suite.mkdir(parents=True)
            (suite / "test_plain.py").write_text(
                "import os, shutil, subprocess, tempfile, unittest\n"
                "from pathlib import Path\n"
                "class PlainTest(unittest.TestCase):\n"
                "    def test_commit_and_copy(self):\n"
                "        with tempfile.TemporaryDirectory() as d:\n"
                "            repo = Path(d) / 'repo'\n"
                "            repo.mkdir()\n"
                "            env = {\n"
                "                'PATH': os.environ['PATH'], 'HOME': d,\n"
                "                'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.com',\n"
                "                'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.com',\n"
                "                'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null',\n"
                "                'GIT_TRACE': '1',\n"
                "            }\n"
                "            subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=repo, env=env, check=True)\n"
                "            self.assertEqual(subprocess.check_output(['git', 'config', '--get', '--type=bool', 'maintenance.auto'], cwd=repo, env=env, text=True).strip(), 'false')\n"
                "            self.assertEqual(subprocess.check_output(['git', 'config', '--get', 'gc.auto'], cwd=repo, env=env, text=True).strip(), '0')\n"
                "            (repo / 'f.txt').write_text('ok\\n')\n"
                "            subprocess.run(['git', 'add', '-A'], cwd=repo, env=env, check=True)\n"
                "            r = subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=repo, env=env, capture_output=True, text=True, check=True)\n"
                "            self.assertNotIn('maintenance', r.stderr)\n"
                "            self.assertNotIn('gc --auto', r.stderr)\n"
                "            shutil.copytree(repo, Path(d) / 'copy', symlinks=True)\n"
            )
            clean_path = os.pathsep.join(
                d for d in os.environ.get("PATH", "").split(os.pathsep)
                if not d.rstrip("/").endswith("scripts/ci-offline")
            )
            env = {k: v for k, v in os.environ.items() if k not in ("CI_OFFLINE_REAL_GIT", "CI_OFFLINE_REAL_CHEZMOI", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT")}
            env["PATH"] = clean_path
            env["TIER0_PREFLIGHT_LOG"] = str(Path(tmp) / "preflight.jsonl")
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, env=env, check=True)
            subprocess.run(["git", "add", "-A"], cwd=root, env=env, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "seed"], cwd=root, env=env, check=True)
            run = subprocess.run([str(root / "scripts/ci-suite"), "tests/brand-new"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("tests/brand-new: 1 ran, 0 skipped", run.stdout)

    def test_git_config_system_dev_null_still_disables_maintenance_while_custom_file_is_preserved(self):
        """Tests that isolate git with GIT_CONFIG_SYSTEM=/dev/null still get maintenance off; a custom file is kept."""
        rg = real_git()
        base = clean_env(f"{OFFLINE}{os.pathsep}{os.path.dirname(rg)}", CI_OFFLINE_REAL_GIT=rg)
        env_null = {**base, "GIT_CONFIG_SYSTEM": "/dev/null"}
        env_null.pop("GIT_CONFIG_NOSYSTEM", None)
        self.assertEqual(
            subprocess.check_output(["git", "config", "--get", "--type=bool", "maintenance.auto"], env=env_null, text=True).strip(),
            "false",
        )
        self.assertEqual(
            subprocess.check_output(["git", "config", "--get", "gc.auto"], env=env_null, text=True).strip(),
            "0",
        )
        self.assertEqual(
            subprocess.check_output(["git", "config", "--get", "--type=bool", "receive.autogc"], env=env_null, text=True).strip(),
            "false",
        )
        with tempfile.TemporaryDirectory(prefix="ci-offline-custom-") as tmp:
            custom = Path(tmp) / "sys.gitconfig"
            custom.write_text("[custom]\n\tmarker = kept\n")
            env_custom = {**base, "GIT_CONFIG_SYSTEM": str(custom)}
            env_custom.pop("GIT_CONFIG_NOSYSTEM", None)
            self.assertEqual(
                subprocess.check_output(["git", "config", "--get", "custom.marker"], env=env_custom, text=True).strip(),
                "kept",
            )

    def test_bare_push_receiver_also_has_maintenance_off(self):
        """Pushing to a local bare origin runs git-receive-pack; GIT_CONFIG_SYSTEM survives git push and covers the receiver too."""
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

    def test_git_maintenance_can_still_be_tested_explicitly(self):
        """Tests that test maintenance itself can opt back in via repo config, GIT_CONFIG_COUNT, or -c."""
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
        """Every test runner (ci-linux.sh, ci-suite, test-changed, kgate, macOS mise-tests) wires CI_OFFLINE_REAL_GIT and scripts/ci-offline."""
        self.assertTrue(os.access(OFFLINE / "git", os.X_OK))
        for rel in ("scripts/ci-linux.sh", "scripts/ci-suite", "scripts/test-changed", "dot_local/bin/executable_kgate.tmpl"):
            text = (REPO / rel).read_text()
            self.assertIn("CI_OFFLINE_REAL_GIT", text, rel)
            self.assertIn("scripts/ci-offline", text, rel)
        ci_yml = (REPO / ".github/workflows/ci.yml").read_text()
        job = ci_yml[ci_yml.index("\n  mise-tests:\n"):]
        self.assertIn('echo "CI_OFFLINE_REAL_GIT=$(command -v git)" >> "$GITHUB_ENV"', job)
        self.assertIn('echo "$PWD/scripts/ci-offline" >> "$GITHUB_PATH"', job)


    def test_sitecustomize_activates_only_on_unittest_without_test_opt_in(self):
        """Direct `python3 -m unittest` runs (with zero tests/support imports) turn git maintenance off via sitecustomize.py,
        while non-test Python scripts and repos outside dotfiles stay completely untouched."""
        base_path = os.pathsep.join(
            d for d in os.environ.get("PATH", "").split(os.pathsep)
            if not d.rstrip("/").endswith(("scripts/ci-offline", "scripts/ci-offline/git-bin"))
        )
        base_env = {
            k: v for k, v in os.environ.items()
            if k not in ("CI_OFFLINE_REAL_GIT", "CI_OFFLINE_REAL_CHEZMOI", "GIT_CONFIG_SYSTEM", "CI_OFFLINE_ROOT")
        }
        base_env["PATH"] = base_path
        base_env["PYTHONPATH"] = str(OFFLINE / "python")

        # 1. Non-test Python script: imports no extra modules and leaves PATH untouched.
        non_test = subprocess.run(
            [
                sys.executable, "-c",
                "import os, sys; "
                "print([m for m in ('traceback', 'unittest', 'importlib.util', 'importlib.abc') if m in sys.modules]); "
                "print('ci-offline' in os.environ.get('PATH', ''))",
            ],
            cwd=REPO,
            env=base_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(non_test.returncode, 0, non_test.stderr)
        self.assertEqual(non_test.stdout.splitlines(), ["[]", "False"])

        # 2. Brand-new plain unittest with zero tests/support imports, run directly via `python3 -m unittest`.
        with tempfile.TemporaryDirectory(prefix="ci-offline-direct-") as tmp:
            tfile = Path(tmp) / "test_plain.py"
            tfile.write_text(
                "import os, subprocess, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_quiet(self):\n"
                "        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')\n"
                "        self.assertEqual(subprocess.check_output(['git', 'config', '--get', '--type=bool', 'maintenance.auto'], env=env, text=True).strip(), 'false')\n"
                "        self.assertEqual(subprocess.check_output(['git', 'config', '--get', 'gc.auto'], env=env, text=True).strip(), '0')\n"
                "        self.assertEqual(subprocess.check_output(['git', 'config', '--get', '--type=bool', 'receive.autogc'], env=env, text=True).strip(), 'false')\n"
            )
            direct = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", tmp],
                cwd=REPO,
                env=base_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(direct.returncode, 0, direct.stdout + direct.stderr)

            # 3. Running unittest outside a repo with scripts/ci-offline is a no-op.
            outside = subprocess.run(
                [
                    sys.executable, "-c",
                    "import os, unittest; print('ci-offline' in os.environ.get('PATH', ''))",
                ],
                cwd=tmp,
                env=base_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(outside.returncode, 0, outside.stderr)
            self.assertEqual(outside.stdout.strip(), "False")

        # 4. Personal dot_zshenv wires scripts/ci-offline/python onto PYTHONPATH.
        self.assertIn("scripts/ci-offline/python", (REPO / "dot_zshenv.tmpl").read_text())


if __name__ == "__main__":
    unittest.main()

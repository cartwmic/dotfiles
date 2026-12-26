"""Thin real-caller journey for `main-audit.py live-hash` (Two-Lane rule, decision #6271).

The real CLI runs in a subprocess, from an unrelated folder, on a scratch git repo (with a bare origin) and a scratch
home that this test writes by hand. Nothing here runs `chezmoi apply`, and the scratch chezmoi config has a hook that
would write a marker file: the marker must never appear. Skipped, and it says so, where chezmoi is not installed.
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(os.path.dirname(HERE)), "scripts", "main-audit.py")
KEYS = {"ts", "ref", "checked", "drift", "exit", "duration_ms", "unreadable", "unreadable_paths",
        "skipped_count", "skipped_paths", "error"}
GIT = ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=test"]


def sh(args, cwd, check=True):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise AssertionError(f"{args}: exit {p.returncode}: {p.stderr}")
    return p


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed: the live-hash journey is skipped")
class LiveHashJourney(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="main-audit-journey-")
        cls.src = os.path.join(cls.root, "src")
        cls.origin = os.path.join(cls.root, "origin.git")
        cls.home = os.path.join(cls.root, "home")
        cls.log_root = os.path.join(cls.root, "log")
        cls.marker = os.path.join(cls.root, "hook-marker")
        cls.output_marker = os.path.join(cls.root, "output-marker")
        os.makedirs(cls.src)
        os.makedirs(cls.home)
        cls.config = os.path.join(cls.root, "chezmoi.yaml")
        with open(cls.config, "w") as fh:
            fh.write(f"hooks:\n  read-source-state:\n    pre:\n      command: touch {cls.marker}\n")
        files = {
            "dot_plain": "hello\n",
            "executable_dot_run": "#!/bin/sh\necho run\n",
            "symlink_dot_link": "target-x",
            "create_dot_seed": "seed\n",
            "modify_dot_mod.tmpl": '{{ output "touch" "' + cls.output_marker + '" }}\n',
            "dot_home.tmpl": "{{ .chezmoi.homeDir }}\n",
            "dot_empty.tmpl": "",
            ".chezmoiexternal.toml": ('[".ext"]\n    type = "archive"\n    url = "https://127.0.0.1:9/x.tar.gz"\n'
                                      '    include = ["*"]\n'),
        }
        for name, text in files.items():
            with open(os.path.join(cls.src, name), "w") as fh:
                fh.write(text)
        # The personal Blood guide has its own archive beside the skills.
        skills = os.path.join(cls.src, "dot_local/share/agent-harness/external-skills")
        os.makedirs(skills)
        with open(os.path.join(skills, ".chezmoiexternal.toml"), "w") as fh:
            fh.write(files[".chezmoiexternal.toml"].replace("x.tar.gz", "guide.tar.gz"))
        os.chmod(os.path.join(cls.src, "executable_dot_run"), 0o755)
        sh(["git", "init", "-q", "-b", "main", cls.src], cls.root)
        sh(["git", "init", "-q", "--bare", cls.origin], cls.root)
        sh(GIT + ["-C", cls.src, "add", "-A"], cls.root)
        sh(GIT + ["-C", cls.src, "commit", "-qm", "init"], cls.root)
        sh(["git", "-C", cls.src, "remote", "add", "origin", cls.origin], cls.root)
        # --no-verify: the user's global pre-push hook (git-author-guard, a config hook that core.hooksPath does not
        # disable) refuses the placeholder test identity on purpose, for real repos. This scratch push skips it.
        sh(["git", "-C", cls.src, "push", "--no-verify", "-q", "origin", "main"], cls.root)
        cls.write_clean_home()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    @classmethod
    def write_clean_home(cls):
        """The home a clean apply of `main` would leave: .empty is absent (its template renders nothing)."""
        shutil.rmtree(cls.home, ignore_errors=True)
        os.makedirs(cls.home)
        with open(os.path.join(cls.home, ".plain"), "w") as fh:
            fh.write("hello\n")
        run = os.path.join(cls.home, ".run")
        with open(run, "w") as fh:
            fh.write("#!/bin/sh\necho run\n")
        os.chmod(run, 0o755)
        os.symlink("target-x", os.path.join(cls.home, ".link"))
        with open(os.path.join(cls.home, ".home"), "w") as fh:
            fh.write(cls.home + "\n")

    def live(self, *extra):
        args = ["python3", "-I", SCRIPT, "live-hash", "--repo", self.src, "--home", self.home,
                "--config", self.config, "--log-root", self.log_root] + list(extra)
        p = sh(args, self.root, check=False)
        log = os.path.join(self.log_root, "live-hash.jsonl")
        with open(log) as fh:
            lines = [json.loads(line) for line in fh.read().splitlines()]
        for line in lines:
            self.assertEqual(set(line), KEYS)
        last = lines[-1]
        self.assertEqual(last["exit"], p.returncode)
        self.assertFalse(os.path.exists(self.marker), "the read-source-state hook ran")
        self.assertFalse(os.path.exists(self.output_marker), "a modify_ template or output() ran")
        return p, last

    def test_chezmoi_empty_template_behaviour_on_this_install(self):
        # If chezmoi changes this, the journey fails loudly rather than the check guessing.
        cfg = os.path.join(self.root, "empty.json")
        with open(cfg, "w") as fh:
            fh.write("{}\n")
        env = dict(os.environ, HOME=self.home, HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9")
        # A copy without the external: this checks template behaviour only, and chezmoi would fetch the external's URL.
        plain = os.path.join(self.root, "src-plain")
        shutil.copytree(self.src, plain, ignore=shutil.ignore_patterns(".git", ".chezmoiexternal.toml"))
        base = ["chezmoi", "--no-tty", "--config", cfg, "--config-format", "json",
                "--source", plain, "--destination", self.home,
                "--persistent-state", os.path.join(self.root, "j.boltdb"), "--cache", os.path.join(self.root, "jc")]
        managed = subprocess.run(base + ["managed", "--include", "files,symlinks", "--exclude", "externals",
                                         "--path-style", "all", "--format", "json"],
                                 cwd=self.root, env=env, capture_output=True, text=True, check=True)
        self.assertIn(".empty", json.loads(managed.stdout))
        target = os.path.join(self.home, ".empty")
        dump = subprocess.run(base + ["dump", "--format", "json", "--exclude", "scripts,externals,dirs", "--", target],
                              cwd=self.root, env=env, capture_output=True, text=True, check=True)
        self.assertNotIn(".empty", json.loads(dump.stdout))
        cat = subprocess.run(base + ["cat", "--", target], cwd=self.root, env=env, capture_output=True, check=True)
        self.assertEqual(cat.stdout, b"")

    def test_clean_home_exits_zero(self):
        self.write_clean_home()
        p, last = self.live("--ref", "main", "--no-fetch")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIsNone(last["error"])
        self.assertEqual(last["skipped_count"], 0)
        self.assertEqual(last["checked"], 5)

    def test_present_empty_target_is_type_changed(self):
        self.write_clean_home()
        with open(os.path.join(self.home, ".empty"), "w") as fh:
            fh.write("")
        p, _ = self.live("--ref", "main", "--no-fetch")
        self.assertEqual(p.returncode, 1)
        self.assertIn("type-changed\t" + os.path.join(self.home, ".empty"), p.stdout)
        os.remove(os.path.join(self.home, ".empty"))

    def test_one_changed_file_is_named(self):
        self.write_clean_home()
        with open(os.path.join(self.home, ".plain"), "a") as fh:
            fh.write("more\n")
        p, last = self.live("--ref", "main", "--no-fetch")
        self.assertEqual(p.returncode, 1)
        findings = [line for line in p.stdout.splitlines() if line.startswith("differs\t")]
        self.assertEqual(findings, ["differs\t" + os.path.join(self.home, ".plain")])
        self.assertEqual(last["drift"], 1)
        self.assertIsNone(last["error"])

    def test_create_target_is_not_drift(self):
        self.write_clean_home()
        with open(os.path.join(self.home, ".seed"), "w") as fh:
            fh.write("edited by hand\n")
        p, _ = self.live("--ref", "main", "--no-fetch")
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_missing_executable_is_named(self):
        self.write_clean_home()
        os.remove(os.path.join(self.home, ".run"))
        p, last = self.live("--ref", "main", "--no-fetch")
        self.assertEqual(p.returncode, 1)
        self.assertIn("missing\t" + os.path.join(self.home, ".run"), p.stdout)
        self.assertIsNone(last["error"])

    def test_fetch_recreates_the_remote_tracking_ref(self):
        self.write_clean_home()
        sha = sh(["git", "-C", self.src, "rev-parse", "main"], self.root).stdout.strip()
        sh(["git", "-C", self.src, "update-ref", "-d", "refs/remotes/origin/main"], self.root)
        p, last = self.live()   # no --no-fetch: the script fetches origin main itself
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(last["ref"], sha)
        self.assertIsNone(last["error"])

    def test_unresolved_ref_exits_two_and_the_log_says_why(self):
        self.write_clean_home()
        p, last = self.live("--ref", "deadbeef", "--no-fetch")
        self.assertEqual(p.returncode, 2)
        self.assertIsNone(last["ref"])
        self.assertEqual(last["error"]["stage"], "ref")
        self.assertIn("deadbeef", last["error"]["detail"])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read a chmod 000 file")
    def test_unreadable_target_exits_two_and_is_named(self):
        self.write_clean_home()
        target = os.path.join(self.home, ".plain")
        os.chmod(target, 0)
        try:
            p, last = self.live("--ref", "main", "--no-fetch")
        finally:
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(last["error"]["stage"], "unreadable")
        self.assertEqual(last["unreadable_paths"], [{"path": target, "reason": "PermissionError"}])

    def test_skipped_template_exits_two_and_never_runs(self):
        sh(["git", "-C", self.src, "checkout", "-q", "-b", "with-cmd"], self.root)
        with open(os.path.join(self.src, "dot_cmd.tmpl"), "w") as fh:
            fh.write('{{ output "touch" "' + self.output_marker + '" }}\n')
        sh(GIT + ["-C", self.src, "add", "-A"], self.root)
        sh(GIT + ["-C", self.src, "commit", "-qm", "cmd"], self.root)
        sh(["git", "-C", self.src, "checkout", "-q", "main"], self.root)
        sh(["git", "-C", self.src, "push", "--no-verify", "-q", "origin", "with-cmd"], self.root)
        self.write_clean_home()
        p, last = self.live("--ref", "origin/with-cmd")
        self.assertEqual(p.returncode, 2)
        self.assertIn("skipped\t" + os.path.join(self.home, ".cmd"), p.stdout)
        self.assertEqual(last["skipped_count"], 1)
        self.assertEqual(last["skipped_paths"], [os.path.join(self.home, ".cmd")])
        self.assertEqual(last["error"]["stage"], "skipped")
        self.assertFalse(os.path.exists(self.output_marker))

    def test_reviewed_skipped_templates_exit_zero_and_never_run(self):
        # The two templates the owner reviewed (EXPECTED_SKIPPED). Same source names as the repo's, so this
        # also proves the destination names chezmoi gives them. A clean home with only these skipped exits 0.
        sh(["git", "-C", self.src, "checkout", "-q", "-b", "with-reviewed"], self.root)
        reviewed = {
            "dot_pi/private_agent/private_models.json.tmpl": ".pi/agent/models.json",
            "dot_pi/private_agent/private_pi-sub-bar-settings.json.tmpl": ".pi/agent/pi-sub-bar-settings.json",
        }
        for src_name in reviewed:
            path = os.path.join(self.src, src_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write('{{ output "touch" "' + self.output_marker + '" }}\n')
        sh(GIT + ["-C", self.src, "add", "-A"], self.root)
        sh(GIT + ["-C", self.src, "commit", "-qm", "reviewed"], self.root)
        sh(["git", "-C", self.src, "checkout", "-q", "main"], self.root)
        sh(["git", "-C", self.src, "push", "--no-verify", "-q", "origin", "with-reviewed"], self.root)
        self.write_clean_home()
        p, last = self.live("--ref", "origin/with-reviewed")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        expected_paths = sorted(os.path.join(self.home, rel) for rel in reviewed.values())
        for path in expected_paths:
            self.assertIn("skipped\t" + path, p.stdout)
        self.assertEqual(last["skipped_count"], len(reviewed))
        self.assertEqual(last["skipped_paths"], expected_paths)
        self.assertIsNone(last["error"])
        self.assertFalse(os.path.exists(self.output_marker))

    def test_unexpected_error_exits_two_and_is_logged_as_internal(self):
        """A config that converts to a JSON list is an error the run does not expect. It must exit 2 and be logged,
        not end as a Python traceback (exit 1, which the unit and the journal read as drift)."""
        self.write_clean_home()
        bad = os.path.join(self.root, "config-is-a-list.json")
        with open(bad, "w") as fh:
            fh.write("[1]\n")
        p, last = self.live("--config", bad, "--ref", "main", "--no-fetch")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(last["error"]["stage"], "internal")
        self.assertIn("Traceback", p.stderr)   # the traceback is printed for the journal, not used as the exit

    def test_log_that_cannot_be_written_exits_two_without_a_traceback(self):
        self.write_clean_home()
        blocked = os.path.join(self.root, "log-is-a-file")
        with open(blocked, "w") as fh:
            fh.write("not a folder\n")
        p = sh(["python3", "-I", SCRIPT, "live-hash", "--repo", self.src, "--home", self.home, "--config", self.config,
                "--log-root", blocked, "--ref", "main", "--no-fetch"], self.root, check=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("live-hash: log:", p.stderr)
        self.assertNotIn("Traceback", p.stderr)


if __name__ == "__main__":
    unittest.main()

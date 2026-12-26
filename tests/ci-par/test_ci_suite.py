"""scripts/ci-suite: runs ci-par.py on a selected suite with the pod setup ci-linux.sh gives its pool. Checks that every variable ci-linux.sh exports
before its first ci-par.py call is set by ci-suite too, or is named here with the reason it is not needed, and that ci-suite's setup holds when run."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# Exported by ci-linux.sh before its first ci-par.py call and not set by scripts/ci-suite, with the reason.
NOT_NEEDED = {
    "CI_HOME_FALLBACK": "only-full: selected suites cannot provide the outage fallback",
    "CI_PAR_JOBS": "only-full: bound concurrency during the full home run",
    "USER": "only-full: run the fallback SSH tests as the job user",
    "LD_LIBRARY_PATH": "only-full: libraries for temporary fallback tools",
    "PYTHONDONTWRITEBYTECODE": "hosted Linux jobs alone disable bytecode writes after stdlib setup. Native runs keep the caller's setting.",
    "DOTFILES_TEST_SOURCE_DIR": "speed only: each suite builds its own source tree copy (tests/support/source_tree.py)",
    "NODE_PATH": "only-full: the Pi SDK for node and bun tests (apart folders, refused to the full check)",
    "npm_config_prefix": "only-full: the Pi SDK for node and bun tests (apart folders, refused to the full check)",
    "KGATE_SCRIPT": "only-full: rendered for tests/kgate, which only ci-linux.sh runs (apart)",
}


def exported_names(text):
    """Names the script exports (`export NAME ...`, and `NAME=value` that a later export line names) before its first ci-par.py call. Comments are skipped."""
    body = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "scripts/ci-par.py" in s and not s.startswith("export"):
            break
        body.append(s)
    names, body_text = set(), "\n".join(body)
    for s in body:
        m = re.match(r"export\s+(.*)", s)
        if m:
            for token in m.group(1).split("#")[0].split():
                n = re.match(r"([A-Za-z_]\w*)", token)
                if n:
                    names.add(n.group(1))
        m = re.match(r"([A-Za-z_]\w*)=", s)
        if m and re.search(r"^\s*export\s+[^\n]*\b%s\b" % m.group(1), body_text, re.M):
            names.add(m.group(1))
    return names


class TestCiSuiteSetup(unittest.TestCase):
    def test_every_export_before_the_pool_is_set_or_named(self):
        ci_linux = exported_names((REPO / "scripts/ci-linux.sh").read_text())
        ci_suite = exported_names((REPO / "scripts/ci-suite").read_text())
        missing = sorted(n for n in ci_linux if n not in ci_suite and n not in NOT_NEEDED)
        self.assertEqual(missing, [], "ci-linux.sh exports these before its ci-par call; set them in scripts/ci-suite or name them in NOT_NEEDED")
        self.assertIn("PYTHONPYCACHEPREFIX", ci_suite)
        self.assertIn("XDG_RUNTIME_DIR", ci_suite)
        self.assertIn("PATH", ci_suite)
        self.assertIn("CI_OFFLINE_REAL_CHEZMOI", ci_suite)
        self.assertIn("CI_OFFLINE_REAL_GIT", ci_suite)


class TestCiSuiteRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name) / "repo"
        (root / "scripts").mkdir(parents=True)
        preflight = Path("dot_local/share/agent-harness/workflow_clients/tier0-preflight.py")
        (root / preflight.parent).mkdir(parents=True)
        shutil.copy(REPO / preflight, root / preflight)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "-qm", "initial", "--allow-empty"], cwd=root, check=True)
        shutil.copy(REPO / "scripts/ci-suite", root / "scripts/ci-suite")
        shutil.copytree(REPO / "scripts/ci-offline", root / "scripts/ci-offline", symlinks=True)
        # A stand-in for ci-par.py: prints the setup it was given and the arguments, one per line.
        (root / "scripts/ci-par.py").write_text(
            "import json, os, subprocess, sys\n"
            "maint = subprocess.check_output(['git', 'config', '--get', '--type=bool', 'maintenance.auto'], env={**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null'}, text=True).strip()\n"
            "print(json.dumps({'argv': sys.argv[1:], 'xdg': os.environ.get('XDG_RUNTIME_DIR'), 'path': os.environ['PATH'].split(':')[0],\n"
            "  'real': os.environ.get('CI_OFFLINE_REAL_CHEZMOI'), 'real_git': os.environ.get('CI_OFFLINE_REAL_GIT'), 'git_cfg': os.environ.get('GIT_CONFIG_SYSTEM'), 'maint': maint, 'cache': os.environ.get('PYTHONPYCACHEPREFIX')}))\n")
        bin_dir = Path(cls.tmp.name) / "bin"
        bin_dir.mkdir()
        (bin_dir / "chezmoi").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "chezmoi").chmod(0o755)
        cls.root, cls.bin = root, bin_dir

    def run_suite(self, *args):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")
        env.pop("XDG_RUNTIME_DIR", None)
        env["TIER0_PREFLIGHT_LOG"] = str(Path(self.tmp.name) / "preflight.jsonl")
        return subprocess.run([str(self.root / "scripts/ci-suite"), *args], cwd=self.root, env=env, capture_output=True, text=True)

    def test_setup_and_arguments_arrive(self):
        import json
        got = self.run_suite("session-recap:test_*.py", "tests/agent-events")
        self.assertEqual(got.returncode, 0, got.stderr)
        # Native suite receipts merge stderr and reserve column one for ci-par.
        self.assertFalse([line for line in got.stderr.splitlines() if line and not line[0].isspace()], got.stderr)
        seen = json.loads(got.stdout)
        self.assertEqual(seen["argv"], ["session-recap:test_*.py", "tests/agent-events"])
        self.assertTrue(os.path.isdir(seen["xdg"]))
        self.assertEqual(oct(os.stat(seen["xdg"]).st_mode & 0o777), "0o700")
        self.assertTrue(seen["path"].endswith("scripts/ci-offline"), seen["path"])
        self.assertEqual(seen["real"], str(self.bin / "chezmoi"))
        self.assertTrue(seen["real_git"] and not seen["real_git"].endswith(("scripts/ci-offline/git", "scripts/ci-offline/git-bin/git")), seen["real_git"])
        self.assertTrue((seen["git_cfg"] or "").endswith("scripts/ci-offline/gitconfig"), seen["git_cfg"])
        self.assertEqual(seen["maint"], "false")
        self.assertTrue(seen["cache"])

    def test_kgate_git_bin_ahead_on_path_does_not_overwrite_real_git_or_loop(self):
        import json
        clean = ":".join(d for d in os.environ["PATH"].split(":") if not d.rstrip("/").endswith(("scripts/ci-offline", "scripts/ci-offline/git-bin")))
        real_git = shutil.which("git", path=clean)
        env = dict(os.environ, PATH=f"{self.root / 'scripts/ci-offline/git-bin'}:{self.bin}:{clean}", CI_OFFLINE_REAL_GIT=real_git)
        env.pop("XDG_RUNTIME_DIR", None)
        env["TIER0_PREFLIGHT_LOG"] = str(Path(self.tmp.name) / "preflight-kgate.jsonl")
        got = subprocess.run([str(self.root / "scripts/ci-suite"), "tests/support"], cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(got.returncode, 0, got.stderr)
        seen = json.loads(got.stdout)
        self.assertEqual(seen["real_git"], real_git)
        self.assertEqual(seen["maint"], "false")

    def test_missing_chezmoi_refuses(self):
        with tempfile.TemporaryDirectory() as runtime:
            for name, extra in (("unset", {}), ("set", {"XDG_RUNTIME_DIR": runtime})):
                with self.subTest(XDG_RUNTIME_DIR=name):
                    env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
                    env.update(extra, PATH="/nonexistent")
                    got = subprocess.run(["/bin/sh", str(self.root / "scripts/ci-suite"), "x"], cwd=self.root, env=env, capture_output=True, text=True)
                    self.assertNotEqual(got.returncode, 0)
                    self.assertEqual(got.stderr, "[ci-suite] ERROR: chezmoi is not on PATH\n")


if __name__ == "__main__":
    unittest.main()

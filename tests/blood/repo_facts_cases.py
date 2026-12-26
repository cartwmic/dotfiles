import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "dot_local/share/agent-harness/canonical/skills"
SCRIPTS = SKILLS / "designing-the-smallest-version/scripts"


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rust = load(ROOT / "tests/designing-the-smallest-version/test_rust_edges.py")
suite = load(SCRIPTS / "test_repo_facts.py")
python_cli = suite.run_script


def native(*args):
    return subprocess.run([os.environ["REPO_FACTS_BIN"], *args], text=True, capture_output=True,
                          env=dict(os.environ, REPO_FACTS_SKILLS=str(SKILLS)))


def normalize(text):
    return re.sub(r'(?m)^( *"generated_at": |generated_at +string +\d+ +)"[^"]+"', r'\1"TIME"', text)


def rust_facts(*args):
    result = native(*args)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class Parity(unittest.TestCase):
    maxDiff = None

    def compare(self, *args):
        old, new = python_cli(*args), native(*args)
        self.assertEqual(new.returncode, old.returncode, new.stderr)
        self.assertEqual(normalize(new.stdout), normalize(old.stdout))

    def test_revision_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            suite.git(repo, "init", "-q", "-b", "main")
            suite.git(repo, "commit", "--allow-empty", "-qm", "empty")
            suite.write(repo, "src/ledger.rs", "pub fn run() {}\n")
            suite.write(repo, "tests/helper/Cargo.toml", '[[bin]]\npath = "../../src/ledger.rs"\n')
            suite.commit(repo, "add test manifest")
            with self.subTest("empty revision"):
                self.compare(repo, "--rev", "HEAD~1")
            with self.subTest("manifest references"):
                self.compare(repo, "--scope", "src/**")
            (repo / "external").symlink_to("../outside")
            suite.commit(repo, "unsafe link")
            with self.subTest("rejected archive"):
                self.compare(repo)

    def test_help_before_and_after_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            for width in ("80", "52", "120"):
                with self.subTest(width=width):
                    env = dict(os.environ, HOME=tmp, COLUMNS=width)
                    if width == "80":
                        # Release verification runs without any installed skills.
                        env.pop("REPO_FACTS_SKILLS", None)
                    else:
                        env["REPO_FACTS_SKILLS"] = str(SKILLS)
                    outputs = []
                    for cmd in ([sys.executable, "-IB", SCRIPTS / "repo_facts.py"],
                                [env["REPO_FACTS_BIN"]]):
                        result = subprocess.run([*cmd, "--help"], env=env, cwd=tmp,
                                                capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        outputs.append(result.stdout)
                    self.assertEqual(*outputs)

    def test_wrapper_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills = root / ".local/share/agent-harness/canonical/skills"
            skills.parent.mkdir(parents=True)
            skills.symlink_to(SKILLS, target_is_directory=True)
            repo = root / "example"
            repo.mkdir()
            suite.build_refs_repo(repo)
            env = dict(os.environ, HOME=tmp, BLOOD_INSTALL_BIN=str(root / "absent"),
                       BLOOD_EXEC=str(ROOT / "dot_local/bin/executable_blood-exec"))
            for key in ("REPO_FACTS_SCRIPT", "BLOOD_INSTALL_NATIVE", "BLOOD_EXPECTED_STAMPS"):
                env.pop(key, None)
            result = subprocess.run([ROOT / "dot_local/bin/executable_repo-facts", repo],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(normalize(result.stdout), normalize(python_cli(repo).stdout))

    def test_scoped_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            suite.build_repo(repo)
            self.compare(repo)
            self.compare(repo, "--scope", "src/ledger/**", "src/core/**")
            self.compare(repo, "--scope", "src/ledger/**", "--summary")

    def test_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "example"
            repo.mkdir()
            suite.build_refs_repo(repo)
            suite.write(repo, "src/lib.rs", "mod sub;\npub fn hello() {}\n")
            suite.write(repo, "src/sub.rs", "use super::hello;\n")
            suite.write(repo, "Cargo.toml", '[package]\nname="sample"\n')
            suite.write(repo, "src/café.ts", "import '@abc/core';\n")
            (repo / "data").write_bytes(b"\0\xff")
            (repo / "link").symlink_to("data")
            suite.commit(repo, "split modules")
            parts = Path(tmp) / "parts.tsv"
            parts.write_text("src/**\tCore\n**/app/*\tApp\n")
            for args in [("--help",), ("-h",), (repo,), (repo, "--scope", "**"), (repo, "--summary"),
                         (repo, "--parts", parts), (repo, "--rev=HEAD~1", "--scope", "k8s/**",
                          "--scope", "scripts/*.py", "--summary"),
                         (repo, "--max-commit-files", "1", "--since-days=99"), (repo, "--rev", "unknown"),
                         (repo, "--parts", "missing"), (repo, "--out", parts), (repo, "--out", tmp, "--force")]:
                with self.subTest(args=args):
                    self.compare(*args)
            self.assertEqual(parts.read_text(), "src/**\tCore\n**/app/*\tApp\n")
            output = Path(tmp) / "report"
            output.write_text("old")
            self.assertEqual(native(repo, "--out", output, "--force").returncode, 0)
            record = Path(suite.STATE) / "designing-the-smallest-version/log.jsonl"
            self.assertTrue(json.loads(record.read_text().splitlines()[-1])["replaced"])
            self.assertEqual(normalize(output.read_text()), normalize(python_cli(repo).stdout))


def load_tests(loader, tests, pattern):
    suite.run_script = native
    rust.facts = rust_facts
    for cls in (suite.PathRefsTest, suite.RepoFactsTest, suite.RunLogTest, suite.TypeImportTest,
                suite.TestsCapTest, rust.RustEdges, rust.ModEdgesAndDirCycles, rust.NamedCases):
        for name in loader.getTestCaseNames(cls):
            if name != "test_help_documents_glob_rules":
                tests.addTest(cls(name))
    return tests


if __name__ == "__main__":
    unittest.main()

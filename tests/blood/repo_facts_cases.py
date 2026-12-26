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
            suite.write(repo, "scripts/run", "#!/bin/sh\necho hello\n")
            (repo / "alias").symlink_to("scripts/run")
            suite.commit(repo, "linked command")
            with self.subTest("linked entry point"):
                self.compare(repo)
            (repo / "external").symlink_to("../outside")
            suite.commit(repo, "unsafe link")
            with self.subTest("rejected archive"):
                self.compare(repo)

    def test_documented_output_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            suite.build_refs_repo(repo)
            suite.write(repo, "index.js", "module.exports = 1;")
            suite.write(repo, "smoke.test.js", "require('.');")
            suite.commit(repo, "root import")
            (root / "parts.tsv").write_text("*.js\tCore\n")
            (root / "invalid.tsv").write_bytes(b"\xff")
            (root / "sub").mkdir()
            for args in [
                ["--rev", "HEAD", "--out", "facts.json"],
                ["--out", "sub/report", "--summary", "--scope", "*.js", "--parts", "parts.tsv"],
                ["--parts", "invalid.tsv"],
                ["--since-days", "1_000", "--max-commit-files", "+2"],
                [],
            ]:
                with self.subTest(args=args):
                    results = []
                    for command in ([sys.executable, SCRIPTS / "repo_facts.py"], [os.environ["REPO_FACTS_BIN"]]):
                        out = root / args[args.index("--out") + 1] if "--out" in args else None
                        env = dict(os.environ, REPO_FACTS_SKILLS=str(SKILLS))
                        if "sub/report" in args:
                            env["TMPDIR"] = "sub"
                        r = subprocess.run([*command, "repo", *args], cwd=root, env=env, text=True, capture_output=True)
                        results.append((r.returncode, normalize(r.stdout), normalize(out.read_text()) if out and out.is_file() else None))
                        if out:
                            self.assertEqual(r.returncode, 0, r.stderr)
                            saved = out.read_bytes()
                            self.assertTrue(saved)
                            again = subprocess.run([*command, "repo", *args], cwd=root, env=env, capture_output=True)
                            self.assertEqual(again.returncode, 2)
                            self.assertEqual(out.read_bytes(), saved)
                        if out:
                            out.unlink(missing_ok=True)
                    self.assertEqual(results[0], results[1], r.stderr)

    def test_native_refuses_dangling_link_and_competing_writers(self):
        # Python follows a dangling link and replaces it. The native command must preserve it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            suite.build_refs_repo(repo)
            out = root / "facts.json"
            out.symlink_to("missing")
            refused = native(repo, "--out", out)
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertEqual(os.readlink(out), "missing")
            out.unlink()
            command = [os.environ["REPO_FACTS_BIN"], repo, "--out", out]
            env = dict(os.environ, REPO_FACTS_SKILLS=str(SKILLS))
            writers = [subprocess.Popen(command, env=env, stderr=subprocess.PIPE) for _ in range(3)]
            errors = [writer.communicate(timeout=60)[1] for writer in writers]
            self.assertEqual(sorted(writer.returncode for writer in writers), [0, 2, 2], errors)
            self.assertTrue(json.loads(out.read_text())["languages"])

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

    def test_help_uses_terminal_width_when_columns_is_unset(self):
        import pty
        import termios
        env = dict(os.environ, REPO_FACTS_SKILLS=str(SKILLS))
        env.pop("COLUMNS", None)
        outputs = []
        for cmd in ([sys.executable, "-IB", SCRIPTS / "repo_facts.py"], [env["REPO_FACTS_BIN"]]):
            master, slave = pty.openpty()
            try:
                termios.tcsetwinsize(slave, (24, 52))
                result = subprocess.run([*cmd, "--help"], stdout=slave, stderr=slave, env=env, timeout=10)
                self.assertEqual(result.returncode, 0)
                outputs.append(os.read(master, 65536))
            finally:
                os.close(slave)
                os.close(master)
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
            env = dict(os.environ, HOME=tmp, XDG_STATE_HOME=str(root / "state"), BLOOD_INSTALL_BIN=str(root / "absent"),
                       BLOOD_EXEC=str(ROOT / "dot_local/bin/executable_blood-exec"))
            for key in ("REPO_FACTS_SCRIPT", "BLOOD_INSTALL_NATIVE", "BLOOD_EXPECTED_STAMPS"):
                env.pop(key, None)
            result = subprocess.run([ROOT / "dot_local/bin/executable_repo-facts", repo],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(normalize(result.stdout), normalize(python_cli(repo).stdout))

            command = [ROOT / "dot_local/bin/executable_repo-facts", repo, "--out", root / "result"]
            out = root / "result"
            out.symlink_to("missing")
            refused = subprocess.run(command, env=env, capture_output=True)
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(os.readlink(out), "missing")
            out.unlink()
            writers = [subprocess.Popen(command, env=env, stderr=subprocess.PIPE) for _ in range(3)]
            errors = [writer.communicate(timeout=60)[1] for writer in writers]
            self.assertEqual(sorted(writer.returncode for writer in writers), [0, 2, 2], errors)
            self.assertTrue(json.loads(out.read_text())["languages"])
            out.unlink()
            (repo / "link.py").symlink_to("../outside.py")
            suite.commit(repo, "external link")
            log = root / "state/designing-the-smallest-version/log.jsonl"
            before = len(log.read_text().splitlines())
            result = subprocess.run(command, env=env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(out.exists())
            rows = log.read_text().splitlines()
            self.assertEqual(len(rows), before + 1)
            record = json.loads(rows[-1])
            self.assertEqual(record["exit"], result.returncode)
            self.assertIn("outside revision", record["reason"])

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

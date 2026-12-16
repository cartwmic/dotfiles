"""Calibration for check-proof-shape. No mocks: each case builds a scratch git repo from the fixture files, runs the real command on
the real diff, and reads its exit, its output and its log line. The repo is prepared once and copied per case (design-principles.md
section 15). Cases run in parallel."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
COMMAND = HERE.parents[1] / "dot_local" / "bin" / "executable_check-proof-shape"
REFUSE, ACCEPT = 1, 0
GIT = ["-c", "user.email=check@example.invalid", "-c", "user.name=check"]

# name, base fixture dir, head fixture dir, expected exit, text that must appear on stdout
CASES = [
    ("pi-9db3c89ad", None, "pi", REFUSE, ["dot_pi/private_agent/extensions/seat-guard/index.test.ts: port-stand-in"]),
    ("watchdog-68f365ce", None, "watchdog", REFUSE, ["tests/replays/obl-open/ledger_journey.py: foreign-store-write"]),
    ("seed-mock-py", None, "seed/mock-py", REFUSE, ["tests/test_mock_import.py: mock-import"]),
    ("seed-mock-ts", None, "seed/mock-ts", REFUSE, ["tests/mock_import.test.ts: mock-import"]),
    ("seed-mock-late-method", "seed/mock-late/base", "seed/mock-late/head", REFUSE, ["tests/mock_late.test.ts: mock-import"]),
    ("seed-port-ts", None, "seed/port-ts", REFUSE, ["tests/clock/clock.test.ts: port-stand-in"]),
    ("seed-port-py", None, "seed/port-py", REFUSE, ["src/runner/test_runner_fake.py: port-stand-in",
                                                     "src/runner/test_runner_annot.py: port-stand-in"]),
    ("seed-store-insert", None, "seed/store-insert", REFUSE, ["tests/store/test_store_write.py: foreign-store-write"]),
    ("seed-store-create", None, "seed/store-create", REFUSE, ["tests/store/test_store_schema.py: foreign-store-write"]),
    ("seed-build-gcc", None, "seed/build-gcc", REFUSE, ["tests/test_build_gcc.py: test-build-step"]),
    ("seed-build-curl-shell", None, "seed/build-curl", REFUSE, ["tests/test_shell_curl.py: test-build-step"]),
    ("seed-build-execfile", None, "seed/build-execfile", REFUSE, ["tests/fetch.test.ts: test-build-step"]),
    ("seed-build-sh", None, "seed/build-sh", REFUSE, ["tests/setup.sh: test-build-step"]),
    ("accept-pure", None, "accept/pure", ACCEPT, ["ACCEPTED"]),
    ("accept-journey", None, "accept/journey", ACCEPT, ["ACCEPTED"]),
    ("accept-prose", None, "accept/prose", ACCEPT, ["ACCEPTED"]),
    ("accept-doc-comments", None, "accept/doc", ACCEPT, ["ACCEPTED"]),
    ("accept-store-read", None, "accept/store", ACCEPT, ["ACCEPTED"]),
    ("accept-options-data-type", None, "accept/data", ACCEPT, ["ACCEPTED"]),
    ("accept-pure-function-type", None, "accept/sort", ACCEPT, ["ACCEPTED"]),
    ("accept-production-store-write", None, "accept/production", ACCEPT, ["ACCEPTED"]),
    ("accept-grandfathered-mock", "accept/grandfathered/base", "accept/grandfathered/head", ACCEPT, ["ACCEPTED"]),
    ("accept-self-new-files", None, "SELF", ACCEPT, ["ACCEPTED"]),
    ("seed-port-object-type", None, "seed/port-obj", REFUSE, ["src/store/handle.test.ts: port-stand-in"]),
    ("accept-format-parameter-type", None, "accept/format", ACCEPT, ["ACCEPTED"]),
    ("seed-lex-template-mock", None, "seed/lex-template", REFUSE, ["tests/lex/lex_template.test.ts: mock-import"]),
    ("seed-lex-regex-mock", None, "seed/lex-regex", REFUSE, ["tests/lex/lex_regex.test.ts: mock-import"]),
    ("accept-lex-literals", None, "accept/lex", ACCEPT, ["ACCEPTED"]),
]


def _fixture_files(rel):
    root = FIXTURES / rel
    for path in sorted(root.rglob("*.fixture")):
        inside = path.relative_to(root)
        yield inside.parent / inside.name[: -len(".fixture")], path


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *GIT, *args], capture_output=True, text=True, check=True).stdout.strip()


def _write_tree(repo, rel):
    if rel == "SELF":
        pairs = [(Path("tests/check-proof-shape") / p.name, p) for p in sorted(HERE.glob("test_*.py"))]
    else:
        pairs = list(_fixture_files(rel))
    for target, source in pairs:
        dest = repo / target
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(source.read_bytes())


def _run_case(template, scratch, case):
    name, base, head, expected, wanted = case
    repo = scratch / name
    shutil.copytree(template, repo, symlinks=True)
    if base:
        _write_tree(repo, base)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"base {name}")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _write_tree(repo, head)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"head {name}")
    head_sha = _git(repo, "rev-parse", "HEAD")
    state = scratch / f"{name}-state"
    env = dict(os.environ, XDG_STATE_HOME=str(state))
    proc = subprocess.run([str(COMMAND), "--base", base_sha, "--head", head_sha, str(repo)], capture_output=True, text=True, env=env)
    action = re.search(r"action_id=(\S+)", proc.stderr)
    log = state / "agent-harness" / "check-proof-shape.jsonl"
    records = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return {"name": name, "expected": expected, "wanted": wanted, "rc": proc.returncode, "stdout": proc.stdout,
            "action": action.group(1) if action else None, "records": records}


class CalibrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        scratch = Path(cls._tmp.name)
        template = scratch / "template"
        template.mkdir()
        _git(template, "init", "-q")
        _git(template, "commit", "-q", "--allow-empty", "-m", "empty base")
        cases_dir = scratch / "cases"
        cases_dir.mkdir()
        with ThreadPoolExecutor(max_workers=6) as pool:
            cls.results = list(pool.map(lambda case: _run_case(template, cases_dir, case), CASES))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_each_case_exit_and_output(self):
        for item in self.results:
            with self.subTest(case=item["name"]):
                self.assertEqual(item["rc"], item["expected"], item["stdout"])
                for text in item["wanted"]:
                    self.assertIn(text, item["stdout"])
                if item["expected"] == REFUSE:
                    self.assertTrue(all(line.startswith("REFUSED ") for line in item["stdout"].splitlines()), item["stdout"])

    def test_each_run_logs_one_line_with_its_action_id(self):
        for item in self.results:
            with self.subTest(case=item["name"]):
                self.assertIsNotNone(item["action"])
                matching = [r for r in item["records"] if r["action_id"] == item["action"]]
                self.assertEqual(len(matching), 1)
                self.assertEqual(matching[0]["exit"], item["rc"])


class UsageTest(unittest.TestCase):
    def test_missing_head_exits_2_and_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, XDG_STATE_HOME=tmp)
            proc = subprocess.run([str(COMMAND), "--base", "HEAD"], capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(len(proc.stdout.strip().splitlines()), 1)
            log = Path(tmp) / "agent-harness" / "check-proof-shape.jsonl"
            self.assertEqual(json.loads(log.read_text().splitlines()[-1])["outcome"], "usage")

    def test_unknown_sha_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, XDG_STATE_HOME=tmp)
            proc = subprocess.run([str(COMMAND), "--base", "0" * 40, "--head", "0" * 40, str(HERE.parents[1])],
                                  capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(json.loads((Path(tmp) / "agent-harness" / "check-proof-shape.jsonl").read_text().splitlines()[-1])["outcome"],
                             "git-error")


if __name__ == "__main__":
    unittest.main()

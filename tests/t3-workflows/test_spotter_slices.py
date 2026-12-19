#!/usr/bin/env python3
"""Real-Git contract tests for workflow_clients/spotter-slices.ts via tests/t3-workflows/ts_loader.js.

    python3 -B tests/t3-workflows/test_spotter_slices.py -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TS_LOADER = REPO / "tests/t3-workflows/ts_loader.js"
SLICE_TS = REPO / "dot_local/share/agent-harness/workflow_clients/spotter-slices.ts"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ask_ban  # noqa: E402
import node_worker  # noqa: E402

RUNNER = r"""
const { loadTs } = require(process.argv[1]);
const mod = loadTs(process.argv[2]);
globalThis.__scenarioDone = (async () => {
  try {
    const slices = await mod.semanticSlices(process.argv[3], process.argv[4], process.argv[5]);
    console.log(JSON.stringify({ ok: true, slices }));
  } catch (err) {
    console.log(JSON.stringify({ ok: false, error: String((err && err.message) || err) }));
  }
})();
"""


def setUpModule():
    unittest.addModuleCleanup(node_worker.close)


def run_slices(cwd: Path, base: str, head: str, env: dict[str, str] | None = None):
    if not shutil.which("node"):
        raise AssertionError("node executable is required")
    res = node_worker.run_node(RUNNER, [str(TS_LOADER), str(SLICE_TS), str(cwd), base, head], timeout=60, env=env)
    if res.returncode != 0:
        raise AssertionError(f"node failed (rc={res.returncode}): {res.stderr}\nstdout={res.stdout}")
    return json.loads(res.stdout)


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout


def init_repo(root: Path) -> Path:
    git(root, "init", "-q")
    git(root, "config", "user.email", "spotter-test@example.com")
    git(root, "config", "user.name", "Spotter Test")
    return root


def write_files(root: Path, files: dict[str, str | bytes]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")


def commit_all(root: Path, msg: str) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)
    return git(root, "rev-parse", "HEAD").strip()


class StaticContract(unittest.TestCase):
    def test_ts_loader_and_security_invariants(self):
        src = SLICE_TS.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"^\s*export\s+async\s+function\b", src, re.M), "ts_loader.js only rewrites `export function`")
        self.assertIn("export function semanticSlices", src)
        self.assertIn('from "node:child_process"', src)
        self.assertIn("execFile(", src)
        self.assertNotRegex(src, r"\b(?:execFileSync|execSync|spawnSync|readFileSync)\b")
        self.assertNotRegex(src, r"\bshell\s*:\s*true\b")
        self.assertEqual(ask_ban.violations(src), [], "must not contain standalone identifier `ask`")


class SemanticSlicesRealGit(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="spotter-slices-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        init_repo(self.tmp)

    def test_caller_outside_invoking_subdirectory_is_still_found(self):
        write_files(self.tmp, {"app/helper.py": "def validate(raw):\n    return raw\n",
                               "client/main.py": "result = validate(value)\n"})
        base = commit_all(self.tmp, "base")
        write_files(self.tmp, {"app/helper.py": "def validate(raw):\n    return raw.strip()\n"})
        head = commit_all(self.tmp, "edit")
        nested = run_slices(self.tmp / "app", base, head)
        self.assertEqual(nested, run_slices(self.tmp, base, head))
        self.assertIn("client/main.py:1:", nested["slices"][0]["context"])

    def test_only_an_immediate_caller_is_attached_to_the_changed_helper(self):
        write_files(self.tmp, {
            "app/guard.py": "def validate(raw):\n    return raw\n",
            "app/use.py": "result = validate(value)\n",
            "docs/manual.md": "mentions validate " * 20000 + "\n",
            "unrelated/example.py": "print(validate(x))\n",
        })
        base = commit_all(self.tmp, "base")
        write_files(self.tmp, {"app/guard.py": "def validate(raw):\n    return raw.strip()\n"})
        head = commit_all(self.tmp, "edit")
        result = run_slices(self.tmp, base, head)
        self.assertTrue(result["ok"], result)
        [item] = result["slices"]
        self.assertIn("app/use.py:1: result = validate(value)", item["context"])
        self.assertNotIn("docs/manual.md", item["context"])
        self.assertNotIn("unrelated/example.py", item["context"])

    def test_same_commit_returns_empty_and_invalid_shas_fail_closed(self):
        write_files(self.tmp, {"a.txt": "hello\n"})
        head = commit_all(self.tmp, "only")

        same = run_slices(self.tmp, head, head)
        self.assertTrue(same["ok"], same)
        self.assertEqual(same["slices"], [])

        blob_sha = git(self.tmp, "rev-parse", f"{head}:a.txt").strip()
        bad_inputs = [
            ("HEAD", head),
            (head, "main"),
            (head, "deadbeef"),
            ("-c core.pager=cat", head),
            ("0" * 40, head),
            (blob_sha, head),
        ]
        for b, h in bad_inputs:
            with self.subTest(base=b, head=h):
                r = run_slices(self.tmp, b, h)
                self.assertFalse(r["ok"], f"expected failure for {b}..{h}, got {r}")

if __name__ == "__main__":
    unittest.main(verbosity=2)

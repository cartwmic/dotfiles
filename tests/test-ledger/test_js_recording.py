"""JS recording (hook/jswrap.py, hook/bin/node, hook/bin/bun): the junit reader in ledger.py and the wrappers, run against fake node and bun."""
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHARE = ROOT / "dot_local/share/test-ledger"
sys.path.insert(0, str(SHARE))
import ledger  # noqa: E402

HOOK = SHARE / "hook"
WRAP_NODE = HOOK / "bin/executable_node"
WRAP_BUN = HOOK / "bin/executable_bun"

# What node 26's junit reporter wrote for one passing, one skipped and one failing test (captured on the host, paths trimmed).
NODE_JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
\t<testcase name="a" time="0.1" classname="test" file="/pod/tree/tests/x.test.cjs"/>
\t<testcase name="b" time="0.1" classname="test" file="/pod/tree/tests/x.test.cjs">
\t\t<skipped type="skipped" message="why"/>
\t</testcase>
\t<testcase name="c" time="0.1" classname="test" file="/pod/tree/tests/x.test.cjs" failure="boom">
\t\t<failure type="testCodeFailure" message="boom">Error: boom</failure>
\t</testcase>
</testsuites>
"""

FAKE_NODE = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"prog": "node", "argv": sys.argv[1:], "outer": os.environ.get("NOSKIP_JS_OUTER"), "pid": os.getpid()}) + "\n")
sys.exit(0)
'''

FAKE_INSTALL = r'''#!/bin/sh
printf '{"prog": "install", "argv": []}\n' >> "$FAKE_LOG"
printf '%s\n' '#!/usr/bin/env python3' 'import json, os, sys' 'with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as f:' \
  '    f.write(json.dumps({"prog": "bun", "argv": sys.argv[1:], "pid": os.getpid()}) + "\n")' > "$2/bun"
chmod 755 "$2/bun"
'''


def executable(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o755)


class JunitReader(unittest.TestCase):
    def test_node_junit_gives_one_row_per_case_with_root_relative_ids(self):
        rows = ledger.js_rows({"root": "/pod/tree", "files": ["tests/x.test.cjs"]}, NODE_JUNIT, "start")
        got = {row["test_id"]: (row["result"], row["reason"]) for row in rows}
        self.assertEqual(got, {"tests/x.test.cjs::test > a": ("passed", ""),
                               "tests/x.test.cjs::test > b": ("skipped", "why"),
                               "tests/x.test.cjs::test > c": ("failed", "boom")})

    def test_a_named_file_with_no_case_gets_a_no_test_cases_skip_row(self):
        xml = '<testsuites></testsuites>'
        rows = ledger.js_rows({"root": "/pod/tree", "files": ["tests/empty.test.mjs"]}, xml, "start")
        self.assertEqual([(r["test_id"], r["result"], r["reason"]) for r in rows],
                         [("tests/empty.test.mjs::(no test cases)", "skipped", "no test cases")])

    def test_missing_or_unparseable_junit_is_unrecorded_per_named_file(self):
        for text in (None, "<testsuites><testcase"):
            rows = ledger.js_rows({"root": "/pod/tree", "files": ["tests/a.test.ts", "tests/b.test.ts"]}, text, "start")
            self.assertEqual([(r["test_id"], r["result"]) for r in rows],
                             [("tests/a.test.ts::(no junit output)", "unrecorded"), ("tests/b.test.ts::(no junit output)", "unrecorded")])

    def test_a_failed_file_load_with_no_case_is_not_a_pass(self):
        xml = ('<testsuites><testcase name="(file)" classname="x" file="/pod/tree/tests/bad.test.mjs" failure="load">'
               '<failure message="load"/></testcase></testsuites>')
        rows = ledger.js_rows({"root": "/pod/tree", "files": ["tests/bad.test.mjs"]}, xml, "start")
        self.assertEqual([r["result"] for r in rows], ["failed"])

    def test_read_job_rows_pairs_each_start_file_with_its_xml_and_reads_py_rows_too(self):
        folder = tempfile.mkdtemp(prefix="js-rows-")
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, "js-41.start"), "w", encoding="utf-8") as f:
            json.dump({"root": "/pod/tree", "files": ["tests/x.test.cjs"]}, f)
        with open(os.path.join(folder, "js-41.xml"), "w", encoding="utf-8") as f:
            f.write(NODE_JUNIT)
        with open(os.path.join(folder, "js-42.start"), "w", encoding="utf-8") as f:
            json.dump({"root": "/pod/tree", "files": ["tests/gone.test.mjs"]}, f)   # no xml: unrecorded
        with open(os.path.join(folder, "py-1-1.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"test_id": "tests/p.py::T.t", "result": "passed"}) + "\n" + json.dumps({"kind": "totals", "rows": 1}) + "\n")
        rows = ledger.read_job_rows(folder)
        results = sorted((r["test_id"], r["result"]) for r in rows)
        self.assertEqual(results, [("tests/gone.test.mjs::(no junit output)", "unrecorded"), ("tests/p.py::T.t", "passed"),
                                   ("tests/x.test.cjs::test > a", "passed"), ("tests/x.test.cjs::test > b", "skipped"),
                                   ("tests/x.test.cjs::test > c", "failed")])

    def test_a_start_file_that_is_not_root_and_files_is_refused(self):
        folder = tempfile.mkdtemp(prefix="js-bad-")
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, "js-1.start"), "w", encoding="utf-8") as f:
            json.dump({"root": "/pod/tree"}, f)
        with self.assertRaises(ledger.Refused):
            ledger.read_js_rows(folder)


class Wrappers(unittest.TestCase):
    """The wrappers run as the pod runs them: the wrapper folder first on PATH, NOSKIP_ROOT and the output folder set."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jswrap-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tree = self.tmp / "tree"
        (self.tree / "scripts").mkdir(parents=True)
        (self.tree / "scripts/ci-tool-pins.txt").write_text("bun bun-v9.9.9 linux-amd64 oven-sh/bun x.zip deadbeef bun/bun\n", encoding="utf-8")
        executable(self.tree / "scripts/ci-install-tool.sh", FAKE_INSTALL)
        self.fake = self.tmp / "fake-bin"
        self.fake.mkdir()
        executable(self.fake / "node", FAKE_NODE)
        self.out = self.tmp / "out"
        self.log = self.tmp / "log.jsonl"
        self.cache = self.tmp / "cache"

    def env(self, path):
        env = {k: v for k, v in os.environ.items() if k not in ("NOSKIP_IN_TEST", "NOSKIP_RUNNER_PID", "NOSKIP_JS_OUTER")}
        env.update(PATH=path, NOSKIP_ROOT=str(self.tree), NOSKIP_OUT=str(self.out), FAKE_LOG=str(self.log), XDG_CACHE_HOME=str(self.cache))
        return env

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_a_node_test_run_gets_the_junit_reporter_and_a_start_file_with_its_files(self):
        path = f"{HOOK / 'bin'}:{self.fake}:/usr/bin:/bin"
        proc = subprocess.run([sys.executable, str(WRAP_NODE), "--experimental-strip-types", "--test", "tests/x.test.mjs"],
                              env=self.env(path), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (call,) = self.calls()
        self.assertEqual(call["outer"], "1")
        self.assertIn("--test-reporter=junit", call["argv"])
        xml = f"--test-reporter-destination={self.out / 'test-results' / ('js-%d.xml' % call['pid'])}"
        self.assertIn(xml, call["argv"])
        self.assertEqual(json.loads((self.out / "test-results" / ("js-%d.start" % call["pid"])).read_text(encoding="utf-8")),
                         {"root": str(self.tree), "files": ["tests/x.test.mjs"]})

    def test_a_node_call_that_is_not_a_test_run_passes_through_unchanged(self):
        path = f"{HOOK / 'bin'}:{self.fake}:/usr/bin:/bin"
        subprocess.run([sys.executable, str(WRAP_NODE), "--version"], env=self.env(path), capture_output=True, text=True, check=True)
        self.assertEqual(self.calls()[0]["argv"], ["--version"])
        self.assertFalse((self.out / "test-results").exists())

    def test_with_the_outer_flag_already_set_a_node_test_run_gets_no_reporter_and_no_start_file(self):
        path = f"{HOOK / 'bin'}:{self.fake}:/usr/bin:/bin"
        env = self.env(path)
        env["NOSKIP_JS_OUTER"] = "1"
        args = ["--experimental-strip-types", "--test", "tests/x.test.mjs"]
        subprocess.run([sys.executable, str(WRAP_NODE), *args], env=env, capture_output=True, text=True, check=True)
        (call,) = self.calls()
        self.assertEqual(call["argv"], args)
        self.assertFalse((self.out / "test-results").exists())

    def test_no_node_on_path_exits_127_with_a_plain_message(self):
        proc = subprocess.run([sys.executable, str(WRAP_NODE), "--test", "x.test.mjs"], env=self.env(f"{HOOK / 'bin'}:/nonexistent"),
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 127)
        self.assertIn("no node on PATH", proc.stderr)

    def test_with_no_bun_on_path_the_pinned_bun_is_installed_once_and_then_cached(self):
        path = f"{HOOK / 'bin'}:{self.fake}:/usr/bin:/bin"
        for _ in range(2):
            proc = subprocess.run([sys.executable, str(WRAP_BUN), "test", "tests/y.test.ts"], env=self.env(path), capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        installs = [c for c in self.calls() if c.get("prog") == "install"]
        self.assertEqual(len(installs), 1, "the install script runs once; the second run uses the cache")
        bun_calls = [c for c in self.calls() if c.get("prog") == "bun"]
        self.assertEqual(len(bun_calls), 2)
        self.assertEqual(bun_calls[0]["argv"][:1], ["test"])
        self.assertIn("--reporter=junit", bun_calls[0]["argv"])
        self.assertTrue((self.cache / "dotfiles-ci" / ("bun-bun-v9.9.9-%s" % platform.machine()) / "bun").exists())



if __name__ == "__main__":
    unittest.main()

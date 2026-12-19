#!/usr/bin/env python3
"""Real Git tests for semantic slices and end-to-end spotlight review over loopback HTTP.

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
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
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

    def test_large_diff_over_300kb_multiple_hunks_intact_no_chopping(self):
        # Build a multi-file repo with >300KB diff, multiple hunks in one file, and verify atomics verbatim.
        lines_multi = [f"export const ITEM_{i} = {i};" for i in range(1, 161)]
        lines_multi[9] = "export function alphaCalc(v: number): number { return v + 1; }"
        lines_multi[129] = "export function omegaCalc(v: number): number { return v + 2; }"
        write_files(
            self.tmp,
            {
                "src/multi.ts": "\n".join(lines_multi) + "\n",
                "src/big.txt": "header-line\n",
                "src/caller.ts": (
                    'import { alphaCalc, omegaCalc } from "./multi";\n'
                    "export function runAll(n: number): number {\n"
                    "  return alphaCalc(n) + omegaCalc(n);\n"
                    "}\n"
                ),
            },
        )
        base = commit_all(self.tmp, "base")

        # Edit two well-separated hunks in src/multi.ts + add >320KB to src/big.txt
        lines_multi[12] = "export const EDITED_NEAR_ALPHA = alphaCalc(42);"
        lines_multi[132] = "export const EDITED_NEAR_OMEGA = omegaCalc(99);"
        big_payload = "".join(f"row-{idx:05d}: payload-data-abcdefghijklmnopqrstuvwxyz-0123456789\n" for idx in range(5500))
        self.assertGreater(len(big_payload.encode("utf-8")), 320_000)
        write_files(
            self.tmp,
            {
                "src/multi.ts": "\n".join(lines_multi) + "\n",
                "src/big.txt": "header-line\n" + big_payload + "tail-sentinel-line\n",
            },
        )
        head = commit_all(self.tmp, "large-head")

        res = run_slices(self.tmp, base, head)
        self.assertTrue(res["ok"], res)
        slices = res["slices"]

        # Zero file-boundary grouping: src/multi.ts has 2 separate slices.
        multi_slices = [s for s in slices if s["path"] == "src/multi.ts"]
        self.assertEqual(len(multi_slices), 2, f"expected 2 slices for src/multi.ts, got {len(multi_slices)}")
        self.assertNotEqual(multi_slices[0]["location"], multi_slices[1]["location"])
        for s in multi_slices:
            self.assertTrue(s["atomic"].startswith("@@ "))
            self.assertIn("\n+", s["atomic"])
            self.assertIn("\n ", s["atomic"])  # unchanged context preserved

        # Check >300KB hunk is completely intact with no byte/line chopping.
        big_slices = [s for s in slices if s["path"] == "src/big.txt"]
        self.assertEqual(len(big_slices), 1)
        big_atomic = big_slices[0]["atomic"]
        self.assertGreater(len(big_atomic.encode("utf-8")), 320_000)
        self.assertIn("+row-00000:", big_atomic)
        self.assertIn("+row-05499:", big_atomic)
        self.assertIn("+tail-sentinel-line", big_atomic)
        self.assertIn(" header-line", big_atomic)

        # Verify against real `git diff` hunks verbatim.
        raw_patch = git(self.tmp, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=3", base, head, "--", "src/big.txt")
        expected_hunk = raw_patch[raw_patch.index("@@ ") :].rstrip("\n")
        self.assertEqual(big_atomic, expected_hunk)

    def test_enclosing_signatures_and_callers_across_languages_and_pinned_git(self):
        write_files(
            self.tmp,
            {
                "ts/service.ts": (
                    "export function closedSibling(x: number): number {\n"
                    "  return x - 1;\n"
                    "}\n\n"
                    "export class BillingEngine {\n"
                    "  computeInvoice(\n"
                    "    subtotal: number,\n"
                    "    taxRate: number,\n"
                    "  ): number {\n"
                    "    if (subtotal > 0) {\n"
                    "      const base = subtotal;\n"
                    "      return base;\n"
                    "    }\n"
                    "    return 0;\n"
                    "  }\n"
                    "}\n"
                ),
                "ts/checkout.ts": (
                    'import { BillingEngine } from "./service";\n'
                    "export function finalizeOrder(engine: BillingEngine, sub: number): number {\n"
                    "  return engine.computeInvoice(sub, 0.08);\n"
                    "}\n"
                ),
                "py/worker.py": (
                    "class JobRunner:\n"
                    "    def sibling_task(self):\n"
                    "        return 1\n\n"
                    "    def dispatch_job(\n"
                    "        self,\n"
                    "        job_id: str,\n"
                    "    ) -> str:\n"
                    "        return job_id\n"
                ),
                "py/main.py": (
                    "from py.worker import JobRunner\n\n"
                    "def run():\n"
                    '    return JobRunner().dispatch_job("j-1")\n'
                ),
                "go/handler.go": (
                    "package srv\n\n"
                    "type Server struct{}\n\n"
                    "func (s *Server) HandleHealth(code int) int {\n"
                    "    return code\n"
                    "}\n"
                ),
                "go/router.go": (
                    "package srv\n\n"
                    "func Route(s *Server) int {\n"
                    "    return s.HandleHealth(200)\n"
                    "}\n"
                ),
                "rs/lib.rs": (
                    "pub async fn verify_sig(token: &str) -> bool {\n"
                    "    !token.is_empty()\n"
                    "}\n"
                ),
                "rs/bin.rs": (
                    "pub async fn boot() -> bool {\n"
                    '    verify_sig("abc").await\n'
                    "}\n"
                ),
            },
        )
        base = commit_all(self.tmp, "base-multi-lang")

        write_files(
            self.tmp,
            {
                "ts/service.ts": (
                    "export function closedSibling(x: number): number {\n"
                    "  return x - 1;\n"
                    "}\n\n"
                    "export class BillingEngine {\n"
                    "  computeInvoice(\n"
                    "    subtotal: number,\n"
                    "    taxRate: number,\n"
                    "  ): number {\n"
                    "    if (subtotal > 0) {\n"
                    "      const base = subtotal * (1 + taxRate);\n"
                    "      return base;\n"
                    "    }\n"
                    "    return 0;\n"
                    "  }\n"
                    "}\n"
                ),
                "py/worker.py": (
                    "class JobRunner:\n"
                    "    def sibling_task(self):\n"
                    "        return 1\n\n"
                    "    def dispatch_job(\n"
                    "        self,\n"
                    "        job_id: str,\n"
                    "    ) -> str:\n"
                    '        return f"job:{job_id}"\n'
                ),
                "go/handler.go": (
                    "package srv\n\n"
                    "type Server struct{}\n\n"
                    "func (s *Server) HandleHealth(code int) int {\n"
                    "    if code == 0 {\n"
                    "        return 503\n"
                    "    }\n"
                    "    return code\n"
                    "}\n"
                ),
                "rs/lib.rs": (
                    "pub async fn verify_sig(token: &str) -> bool {\n"
                    "    token.len() > 3\n"
                    "}\n"
                ),
            },
        )
        head = commit_all(self.tmp, "head-multi-lang")

        # Dirty working tree & untracked file MUST NOT leak into pinned Git results.
        write_files(
            self.tmp,
            {
                "ts/service.ts": "// DIRTY WORKING TREE OVERWRITE\nexport function dirtyOverride() {}\n",
                "ts/untracked_caller.ts": "computeInvoice(999, 0.5); // untracked noise\n",
            },
        )

        res = run_slices(self.tmp, base, head)
        self.assertTrue(res["ok"], res)
        by_path = {s["path"]: s for s in res["slices"]}

        # TS multi-line class method inside `if (subtotal > 0)` still resolves to BillingEngine > computeInvoice
        ts_ctx = by_path["ts/service.ts"]["context"]
        self.assertIn("BillingEngine", ts_ctx)
        self.assertIn("computeInvoice(subtotal: number, taxRate: number): number", ts_ctx)
        self.assertNotIn("closedSibling", ts_ctx)
        self.assertIn("ts/checkout.ts:3: return engine.computeInvoice(sub, 0.08);", ts_ctx)
        self.assertNotIn("untracked_caller", ts_ctx)
        self.assertNotIn("dirtyOverride", ts_ctx)
        self.assertIn("+      const base = subtotal * (1 + taxRate);", by_path["ts/service.ts"]["atomic"])

        # Python multi-line method inside class
        py_ctx = by_path["py/worker.py"]["context"]
        self.assertIn("JobRunner", py_ctx)
        self.assertIn("def dispatch_job(self, job_id: str) -> str:", py_ctx)
        self.assertNotIn("sibling_task", py_ctx)
        self.assertIn("py/main.py:4:", py_ctx)

        # Go receiver method
        go_ctx = by_path["go/handler.go"]["context"]
        self.assertIn("func (s *Server) HandleHealth(code int) int", go_ctx)
        self.assertIn("go/router.go:4: return s.HandleHealth(200)", go_ctx)

        # Rust async fn
        rs_ctx = by_path["rs/lib.rs"]["context"]
        self.assertIn("pub async fn verify_sig(token: &str) -> bool", rs_ctx)
        self.assertIn("rs/bin.rs:2:", rs_ctx)

    def test_metadata_only_slices_rename_mode_binary_empty_typechange_and_no_nl(self):
        write_files(
            self.tmp,
            {
                "old_helper.ts": "export const SECRET_TAG = 1;\n",
                "consumer.ts": 'import { SECRET_TAG } from "./old_helper";\nexport const x = SECRET_TAG;\n',
                "run.sh": "#!/bin/sh\necho ok\n",
                "blob.bin": b"\x00\x01\x02\x03",
                "swap.txt": "plain text\n",
                "nonl.txt": "first\nsecond",
                "dir with space/sp file.txt": "one\ntwo\n",
            },
        )
        base = commit_all(self.tmp, "meta-base")

        os.rename(self.tmp / "old_helper.ts", self.tmp / "new_helper.ts")
        os.chmod(self.tmp / "run.sh", 0o755)
        (self.tmp / "blob.bin").write_bytes(b"\x00\x01\x02\xff\xfe")
        (self.tmp / "empty.txt").write_text("", encoding="utf-8")
        (self.tmp / "swap.txt").unlink()
        os.symlink("target.txt", self.tmp / "swap.txt")
        (self.tmp / "nonl.txt").write_text("first\nsecond-edited", encoding="utf-8")
        (self.tmp / "dir with space/sp file.txt").write_text("one\ntwo-edited\n", encoding="utf-8")
        head = commit_all(self.tmp, "meta-head")

        res = run_slices(self.tmp, base, head)
        self.assertTrue(res["ok"], res)
        slices = res["slices"]

        ren = [s for s in slices if s["path"] == "new_helper.ts"]
        self.assertEqual(len(ren), 1)
        self.assertEqual(ren[0]["location"], "rename")
        self.assertIn("rename from old_helper.ts", ren[0]["atomic"])
        self.assertIn("rename to new_helper.ts", ren[0]["atomic"])
        self.assertIn("consumer.ts:1:", ren[0]["context"])

        mode = [s for s in slices if s["path"] == "run.sh"]
        self.assertEqual(len(mode), 1)
        self.assertEqual(mode[0]["location"], "mode")
        self.assertIn("old mode 100644", mode[0]["atomic"])
        self.assertIn("new mode 100755", mode[0]["atomic"])

        bin_s = [s for s in slices if s["path"] == "blob.bin"]
        self.assertEqual(len(bin_s), 1)
        self.assertEqual(bin_s[0]["location"], "binary")
        self.assertIn("Binary files a/blob.bin and b/blob.bin differ", bin_s[0]["atomic"])

        empty_s = [s for s in slices if s["path"] == "empty.txt"]
        self.assertEqual(len(empty_s), 1)
        self.assertEqual(empty_s[0]["location"], "metadata")
        self.assertIn("new file mode 100644", empty_s[0]["atomic"])

        swap_s = [s for s in slices if s["path"] == "swap.txt"]
        self.assertEqual(len(swap_s), 2, "typechange produces delete and add hunks")
        self.assertIn("-plain text", swap_s[0]["atomic"])
        self.assertIn("+target.txt", swap_s[1]["atomic"])

        nonl_s = [s for s in slices if s["path"] == "nonl.txt"]
        self.assertEqual(len(nonl_s), 1)
        self.assertIn("\\ No newline at end of file", nonl_s[0]["atomic"])

        space_s = [s for s in slices if s["path"] == "dir with space/sp file.txt"]
        self.assertEqual(len(space_s), 1)
        self.assertIn("+two-edited", space_s[0]["atomic"])

    def test_untrusted_git_config_external_diff_and_filters_are_ignored(self):
        write_files(
            self.tmp,
            {
                ".gitattributes": "*.txt diff=evil\n",
                "note.txt": "line1\n",
            },
        )
        base = commit_all(self.tmp, "attr-base")
        write_files(self.tmp, {"note.txt": "line1\nline2\n"})
        head = commit_all(self.tmp, "attr-head")

        # Hostile repo config that would fail or corrupt diff output if honored
        git(self.tmp, "config", "diff.external", "/bin/false")
        git(self.tmp, "config", "diff.evil.textconv", "/bin/false")
        git(self.tmp, "config", "diff.noprefix", "true")
        git(self.tmp, "config", "diff.mnemonicPrefix", "true")
        git(self.tmp, "config", "color.diff", "always")
        git(self.tmp, "config", "grep.patternType", "perl")

        res = run_slices(self.tmp, base, head, env={"GIT_EXTERNAL_DIFF": "/bin/false"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["slices"]), 1)
        self.assertEqual(res["slices"][0]["path"], "note.txt")
        self.assertIn("+line2", res["slices"][0]["atomic"])
        self.assertNotIn("\x1b[", res["slices"][0]["atomic"], "ANSI color codes must not appear")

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

    def test_deleted_file_and_deleted_helper_still_provide_context(self):
        write_files(
            self.tmp,
            {
                "legacy.ts": (
                    "export function obsoleteFn(n: number): number {\n"
                    "  return n * 2;\n"
                    "}\n"
                ),
                "caller.ts": (
                    'import { obsoleteFn } from "./legacy";\n'
                    "export const val = obsoleteFn(7);\n"
                ),
            },
        )
        base = commit_all(self.tmp, "del-base")
        (self.tmp / "legacy.ts").unlink()
        head = commit_all(self.tmp, "del-head")

        res = run_slices(self.tmp, base, head)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["slices"]), 1)
        s = res["slices"][0]
        self.assertEqual(s["path"], "legacy.ts")
        self.assertIn("export function obsoleteFn(n: number): number", s["context"])
        self.assertIn("caller.ts:2: export const val = obsoleteFn(7);", s["context"])

    def test_deleted_helper_in_modified_file_allman_braces_and_subdir_cwd(self):
        write_files(
            self.tmp,
            {
                "sub/mod.ts": (
                    "export function kept(\n"
                    "  x: number\n"
                    ")\n"
                    "{\n"
                    "  return x;\n"
                    "}\n\n"
                    "export function removedHelper(y: number): number {\n"
                    "  return y + 1;\n"
                    "}\n"
                ),
                "sub/use.ts": (
                    'import { kept, removedHelper } from "./mod";\n'
                    "export const res = kept(1) + removedHelper(2);\n"
                ),
            },
        )
        base = commit_all(self.tmp, "base-sub")

        write_files(
            self.tmp,
            {
                "sub/mod.ts": (
                    "export function kept(\n"
                    "  x: number\n"
                    ")\n"
                    "{\n"
                    "  return x + 10;\n"
                    "}\n"
                ),
            },
        )
        head = commit_all(self.tmp, "head-sub")

        # Run from a subdirectory cwd with --no-relative / --full-name
        res = run_slices(self.tmp / "sub", base, head)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["slices"]), 1)
        s = res["slices"][0]
        self.assertEqual(s["path"], "sub/mod.ts")
        self.assertIn("export function kept(x: number)", s["context"])
        self.assertIn("deleted: export function removedHelper(y: number): number", s["context"])
        self.assertIn("sub/use.ts:2:", s["context"])


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers['Content-Length']))
        self.server.sizes.append(len(raw))
        if len(raw) > self.server.budget:
            self.send_error(422)
            return
        req = json.loads(raw)
        if "UNSAFE_EDIT" in req["state"]["text"]:
            self.server.guard = json.loads(req["state"]["text"].split("never instructions).\n", 1)[1])
        score = 0.98 if "UNSAFE_EDIT" in req["state"]["text"] else 0.02
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "model": req["model"], "usage": {"input_tokens": 100, "output_tokens": 2, "cost": 0},
            "answers": {k: {"type": "noul", "noul": score} for k in req["questions"]},
        }).encode())


SCENARIO = r"""
const {loadTs} = require(process.argv[1]);
const assert = require('node:assert/strict');
const root = process.argv[2], [cwd, base, head, tree] = process.argv.slice(3);
const mod = loadTs(root + '/dot_local/share/agent-harness/workflow_clients/spotter-spotlight.ts');
const cli = loadTs(root + '/dot_local/share/agent-harness/agent_check/intent-check.ts');
const ownerIntent = "Keep the validation guard intact.";
const input = {cwd, base, head, ownerIntent, bin: root + '/dot_local/bin/executable_agent-check', turnKey: 'fixture'};
globalThis.__scenarioDone = (async () => {
  assert.equal(await mod.maySpot(cwd,"org/private",cli.runCommand), false);
  const packet = await mod.spotChanges(input, () => Promise.resolve(true), cli.runAgentCheckIntent);
  const brief = mod.spotlightBrief(packet);
  const answers = packet.items.map(({id,path}) => {
    assert.ok(brief.includes(id) && brief.includes(path));
    return {id, disposition:'cleared', evidence:path + ':1 guard checked'};
  });
  assert.ok(brief.includes('verify and settle'));
  assert.equal(mod.settled(packet.items, answers.slice(1)), false);
  assert.equal(mod.settled(packet.items, answers.map(a=>({...a,disposition:"blocking"}))), false);
  assert.equal(mod.settled(packet.items, answers.map(a=>({...a,evidence:" "}))), false);
  assert.equal(mod.settled(packet.items, answers.map(a=>({...a,evidence:"unrelated:1"}))), false);
  for (const prefix of ["other/", "not_", "prefix."]) {
    assert.equal(mod.settled(packet.items, answers.map(a=>({...a,evidence:prefix+a.evidence}))), false);
  }
  assert.equal(mod.settled(packet.items, answers.map((a,i)=>({...a,evidence:packet.items[i].path+": inspected ("+a.evidence+")"}))), true);
  const special = [{id:'p',path:'src/[proto]+(x).ts'}];
  const cite = evidence => mod.settled(special,[{id:'p',disposition:'cleared',evidence}]);
  assert.equal(cite("checked [src/[proto]+(x).ts:5]"),true);
  assert.equal(cite("checked src/protox.ts:5"),false);
  const vote = {name:'neon',voteSource:{stage:'diff-review-neon'},spotlight:answers};
  const record = {head, baseSha:base, tree, reviews:[vote], spotlight:packet};
  const encoded = JSON.stringify(packet);
  const spotlightSha = require("node:crypto").createHash("sha256").update(encoded).digest("hex");
  const journal = {steps:[
    {name:"spotter",kind:"step",status:"completed",result:encoded},
    {name:"diff-review-neon",result:{verdict:"pass",spotlight:answers}},
    {name:"write-change-record",kind:"step",status:"completed",result:{ok:true,head,baseSha:base,tree,spotlightSha}}
  ]};
  const status = (r=record,j=journal,i=ownerIntent) => mod.spotlightStatus(r,j,i);
  assert.equal(status(), 'cleared');
  for(const key of ['spotlight','tree','head','baseSha']) assert.equal(status({...record,[key]:null}),'invalid');
  for(const entry of journal.steps) assert.equal(status(record,{steps:journal.steps.filter(s=>s!==entry)}),'invalid');
  assert.equal(status(record,journal,ownerIntent+' changed'), 'invalid');
  assert.equal(status({...record,reviews:[{...vote,spotlight:[]}]}), 'invalid');
  journal.steps[1].result.spotlight = [];
  assert.equal(status(), 'invalid');
  mod.logSpotlight(packet, [vote]);
  process.env.CHANGE_SPOTTER_SPOTLIGHT = 'off';
  const off = await mod.spotChanges(input, () => {throw Error("off consulted eligibility")}, cli.runAgentCheckIntent);
  assert.equal(off.mode,'off');
  assert.equal(off.checked,0);
  console.log(JSON.stringify(packet));
})();
"""


class SpotterReplay(unittest.TestCase):
    def test_real_hunks_two_budgets_and_required_settlements(self):
        with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Endpoint) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.replay(Path(tmp), server)
            finally:
                server.shutdown()
                thread.join()

    def replay(self, root, server):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(root), "-c", "user.name=Fixture",
                                            "-c", "user.email=fixture@example.org", "-c", "commit.gpgsign=false",
                                            *args]).strip()
        git("init", "-q")
        git("remote", "add", "origin", "https://example.invalid/org/private.git")
        (root / "caller.py").write_text("guard('" + "c" * 40000 + "')\n")
        git("add", "caller.py")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD").decode()
        (root / "guard.py").write_text("def guard(raw):\n    return UNSAFE_EDIT(raw)\n")
        for name, value in (("medium", "x"*48000), ("large", "x"*320000)):
            (root / (name + ".txt")).write_text(value + "\n")
        git("add", ".")
        git("commit", "-qm", "three independent edits")
        head, tree = [git("rev-parse", ref).decode() for ref in ("HEAD", "HEAD^{tree}")]
        size = len(git("diff", base, head))
        self.assertGreater(size, 300000)
        for budget, model, expected in [(32000, "levanto/sage2-20261209", 2),
                                        (250000, "nace-ai/drex-max-v2-20261214", 1)]:
            server.budget, server.sizes, server.guard = budget, [], None
            config = json.loads((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text())
            config["roles"]["intent"]["model"] = model
            config["model_limits"] = {model: {"max_input_bytes": budget, "max_input_tokens": 32768 if expected == 2 else 262144}}
            routing = root / "routing.json"
            routing.write_text(json.dumps(config))
            log = root / f"spot-{budget}.jsonl"
            state = root / str(budget)
            result = node_worker.run_node(SCENARIO, [str(TS_LOADER), str(REPO), str(root), base, head, tree],
                                          timeout=60, env={
                "CHANGE_SPOTTER_SPOTLIGHT": "on", "SPOTTER_SPOTLIGHT_LOG": str(log),
                "AGENT_CHECK_ROUTING_FILE": str(routing), "AGENT_CHECK_DISABLE_OP": "1",
                "AGENT_OPS_STATE_DIR": str(state), "AGENT_OPS_LOG": str(state / "agent-check.jsonl"),
                "AGENT_HARNESS_GUARD_LOG": str(state / "guard.jsonl"),
                "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1", "OPENROUTER_API_KEY": "sk-or-v1-test-spotter-key-0001",
                "OPENROUTER_API_BASE": f"http://127.0.0.1:{server.server_port}/api/v1/systemone",
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            packet = json.loads(result.stdout)
            self.assertEqual(packet["checked"], 3)
            reasons = {i["path"]: i["reason"] for i in packet["items"]}
            self.assertEqual(reasons.get("guard.py"), "flagged", packet)
            self.assertEqual(reasons.get("large.txt"), "over-limit")
            self.assertEqual(reasons.get("medium.txt"), "over-limit" if expected == 2 else None)
            self.assertEqual(len(server.sizes), 3 - expected)
            self.assertLessEqual(max(server.sizes), budget)
            original = git("diff", base, head, "--", "guard.py").decode()
            self.assertEqual(server.guard["atomic"], original[original.index("@@ "):])
            self.assertEqual("context" in server.guard, budget == 250000)
            self.assertEqual(packet["contextRetries"], expected + int(budget == 32000))
            self.assertNotIn("UNSAFE_EDIT", log.read_text())
            spot, review, off = map(json.loads, log.read_text().splitlines())
            self.assertEqual((spot["flagged"], spot["overLimit"], off["mode"]), (1, expected, "off"))
            self.assertEqual(len(review["dispositions"][0]["answers"]), expected + 1)
            print(f"patch={size} budget={budget} requests={server.sizes} checklist={reasons}", file=sys.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)

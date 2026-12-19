#!/usr/bin/env python3
"""Real-git tests for workflow_clients/review-radius.ts via Node and ts_loader.js.

    python3 -B tests/t3-workflows/test_review_radius.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOADER = REPO / "tests/t3-workflows/ts_loader.js"
HELPER = REPO / "dot_local/share/agent-harness/workflow_clients/review-radius.ts"

RUNNER = r"""
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', async () => {
  const req = JSON.parse(inp);
  const { loadTs } = require(req.loader);
  const mod = loadTs(req.helper);
  const out = await Promise.all(req.cases.map(async (c) => {
    try {
      return { ok: true, value: await mod.reviewRadius(c) };
    } catch (e) {
      return { ok: false, error: String((e && e.message) || e) };
    }
  }));
  process.stdout.write(JSON.stringify(out));
});
"""


def run_cases(cases: list[dict]) -> list[dict]:
    node = shutil.which("node")
    if not node:
        raise AssertionError("node executable is required")
    proc = subprocess.run(
        [node, "-e", RUNNER],
        input=json.dumps({"loader": str(LOADER), "helper": str(HELPER), "cases": cases}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"node failed: {proc.stderr}")
    rows = json.loads(proc.stdout)
    out = []
    for row in rows:
        if not row["ok"]:
            raise AssertionError(row["error"])
        out.append(row["value"])
    return out


class GitSandbox:
    def __init__(self, root: Path):
        self.root = root
        self.env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test Author",
            "GIT_AUTHOR_EMAIL": "author@example.com",
            "GIT_COMMITTER_NAME": "Test Committer",
            "GIT_COMMITTER_EMAIL": "committer@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test Author")
        self.git("config", "user.email", "author@example.com")

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
        return proc.stdout.strip()

    def write(self, rel: str, content: str | bytes) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")

    def commit(self, files: dict[str, str | bytes], msg: str) -> str:
        for rel, content in files.items():
            self.write(rel, content)
        self.git("add", "-A")
        self.git("-c", "maintenance.auto=false", "commit", "-m", msg, "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def tree(self, ref: str) -> str:
        return self.git("rev-parse", f"{ref}^{{tree}}")


class ReviewRadiusTests(unittest.TestCase):
    GUIDE = "docs/guide.md"
    SOURCE = "src/calc.py"
    TEST = "tests/test_calc.py"
    JS = "src/calc.ts"
    SPEC = "src/calc.test.ts"
    reviewed = {
        GUIDE: "Updated usage notes.\n",
        SOURCE: 'def add(a, b):\n    "Add two numbers."\n    return a + b\n',
        TEST: ("import unittest\nfrom src.calc import add\nclass TestCalc(unittest.TestCase):\n"
               "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"),
        JS: "export function add(a: number, b: number) {\n  // sum\n  return a + b;\n}\n",
        SPEC: ("import { add } from './calc.ts';\nfunction run() {\n"
               "  if (add(2, 3) !== 5) throw new Error('bad');\n}\n"),
        "src/auth.ts": "// verify session\nexport const verify = () => true;\n",
        "src/other.ts": "// multiply\nexport const mul = (x,y) => x*y;\n",
        "tsconfig.json": '{}\n', "package.json": '{}\n', "data.unknown": "alpha\n",
        "AGENTS.md": "Project policy\n",
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = GitSandbox(Path(tmp.name))
        base = self.repo.commit({"README.md": "base\n"}, "base")
        head = self.repo.commit(self.reviewed, "reviewed head")
        self.pins = dict(cwd=tmp.name, priorBase=base, priorHead=head,
                         priorTree=self.repo.tree(head), base=base, head=head, force=False)

    def delta(self, files):
        self.repo.git("checkout", "-q", "--detach", self.pins["priorHead"])
        return dict(self.pins, head=self.repo.commit(files, "fix"))

    def test_reuse_and_force(self):
        clean, forced, *invalid = run_cases([
            self.pins, dict(self.pins, force=True), dict(self.pins, head="HEAD"),
            dict(self.pins, head="f" * 40), dict(self.pins, priorTree=self.repo.tree(self.pins["base"])),
        ])
        self.assertEqual((clean["mode"], clean["paths"]), ("reuse", []))
        self.assertEqual((forced["mode"], forced["reason"]), ("full", "forced"))
        self.assertEqual([r["mode"] for r in invalid], ["full"] * 3)

    def test_actual_rebase_clean_same_tree_vs_moved_base_tree(self):
        def rebase(upstream):
            self.repo.git("checkout", "-q", "--detach", self.pins["base"])
            base = self.repo.commit(upstream, "new base")
            self.repo.git("checkout", "-q", "--detach", self.pins["head"])
            self.repo.git("rebase", "--onto", base, self.pins["base"])
            head = self.repo.git("rev-parse", "HEAD")
            self.assertNotEqual(head, self.pins["head"])
            return dict(self.pins, base=base, head=head)

        clean = rebase({})
        moved = rebase({"README.md": "upstream\n"})
        absorbed = rebase({self.GUIDE: self.reviewed[self.GUIDE]})
        self.assertEqual(self.repo.tree(absorbed["head"]), self.pins["priorTree"])
        results = run_cases([clean, moved, absorbed])
        self.assertEqual([r["mode"] for r in results], ["reuse", "full", "full"])

    def test_scoping_depends_on_semantics_not_line_count(self):
        examples = "".join(f"    def test_case_{i}(self):\n        self.assertEqual(add({i}, 1), {i + 1})\n" for i in range(70))
        edits = {
            self.GUIDE: "Usage notes.\n" * 130,
            self.JS: "/**\n" + " * More detail.\n" * 130 + " */\n" + self.reviewed[self.JS],
            self.SOURCE: '"Calculator."\n' + self.reviewed[self.SOURCE].replace("Add two numbers.", "Sum.") + "# More info\n",
            self.TEST: self.reviewed[self.TEST] + examples,
            self.SPEC: self.reviewed[self.SPEC].replace("\n}", "\n  if (add(0, 0) !== 0) throw new Error('zero');\n}"),
        }
        results = run_cases([self.delta({path: text}) for path, text in edits.items()])
        for name, result in zip(edits, results, strict=True):
            self.assertEqual((result["mode"], result["paths"]), ("scoped", [name]), result)

    def test_full_for_unknown_dependency_api_unsafe_and_multiple_modules(self):
        src, test, js = (self.reviewed[k] for k in (self.SOURCE, self.TEST, self.JS))
        cases = {
            "new path": {"docs/new.md": "hello\n"},
            "unknown": {"data.unknown": "beta\n"},
            "binary": {self.GUIDE: b"\0\1"},
            "dependency": {"package.json": '{"version": "2"}\n'},
            "import": {self.TEST: "import os\n" + test},
            "api": {self.JS: js.replace("b: number", "b: number, c = 0")},
            "export": {self.SPEC: self.reviewed[self.SPEC] + "export const k = 1;\n"},
            "security": {"src/auth.ts": self.reviewed["src/auth.ts"].replace("session", "login")},
            "governance": {"AGENTS.md": "New rule\n"},
            "config": {"tsconfig.json": '{"strict":false}\n'},
            "skip": {self.TEST: test.replace("    def", "    @unittest.skip('later')\n    def")},
            "directive": {self.JS: js.replace("sum", "@ts-ignore")},
            "unknown syntax": {self.JS: js.replace("// sum", "/* unclosed")},
            "expression": {self.SOURCE: src.replace('"Add two numbers."', 'f"Add {a}"')},
            "different call": {self.TEST: test.replace("add(2", "sub(2")},
            "lost assertion": {self.TEST: test.replace("self.assertEqual(add(2, 3), 5)", "pass")},
            "new fixture": {self.TEST: test.replace("add(2, 3)", "add('private.json', 3)")},
            "multi": {self.JS: "// sum\n" + js, "src/other.ts": "// docs\n" + self.reviewed["src/other.ts"]},
        }
        results = run_cases([self.delta(files) for files in cases.values()])
        for name, result in zip(cases, results, strict=True):
            self.assertEqual(result["mode"], "full", (name, result))
            self.assertTrue(result["reason"])


class ResumeWorkflowTests(unittest.TestCase):
    def test_change_reconciles_trusted_prior_and_always_records_fresh_votes(self):
        # Exercise change.ts, review-reconcile.ts and the normal acceptance
        # path in the existing workflow harness, with a real Git remote.
        from test_t3_workflows import ADOPT_FIXTURE, run_harness
        result = run_harness("review-resume", ADOPT_FIXTURE + r"""
runScenario(async () => {
const log = path.join(tmpRoot, 'resume.jsonl');
process.env.REVIEW_RECONCILE_LOG = log;
const put = text => {
  fs.writeFileSync(path.join(wtDir, 'calc.py'), text);
  gitIn(wtDir, 'add', 'calc.py');
  gitIn(wtDir, 'commit', '-qm', 'adjust calculation');
};
const body = '    return a + b\n';
put('def add(a, b):\n    "Add two numbers."\n' + body);
const first = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', ownerIntent: 'Add two numbers.' });
const original = await runAsync('change', first);
same(original.result.outcome, 'completed', 'prior review');
const prior = recordOf(original.result);
const next = async (mode, extra = {}) => {
  setPlaneItem(first.planeItem, { state: 'Todo', group: 'unstarted' });
  const payload = changePayload(repo, { bar: 'shared', adoptBranch: 'feat', planeItem: first.planeItem, priorRecord: recordFileFor(first.name), ...extra });
  const run = await runAsync('change', payload);
  same(run.result.outcome, 'completed', 'resume completed: ' + run.result.summary);
  const rec = recordOf(run.result);
  same(rec.reviewReconciliation.mode, mode, 'scope ' + JSON.stringify(rec.reviewReconciliation));
  same(rec.checkin.head, rec.head, 'check-in on current head');
  same(names(run.calls).filter(n => n.startsWith('checkin-')).length, mode === 'reuse' ? 0 : 2, 'check-in evidence');
  same(rec.reviews.map(v => v.name).sort(), ['neon', 'opus'], 'both independent votes');
  for (const vote of rec.reviews) {
    const brief = run.calls.find(c => c.name === vote.voteSource.stage).opts.brief;
    if (!brief.includes('diff ' + (mode === 'full' ? rec.baseSha : prior.head) + '..HEAD')) fail('wrong review range');
    if (prior.reviews.some(v => v.voteSource.threadId === vote.voteSource.threadId)) fail('copied vote');
  }
  const row = JSON.parse(fs.readFileSync(log, 'utf8').trim().split('\n').pop());
  same([row.mode, row.head, row.base, row.prior, row.checkinReused, row.proof],
    [mode, rec.head, rec.baseSha, prior.head, mode === 'reuse', 'shell'], 'telemetry');
  if (!row.reason || JSON.stringify(row).includes('calc.py')) fail('bad telemetry');
};
gitIn(repo, 'commit', '-q', '--allow-empty', '-m', 'same base tree');
gitIn(repo, 'push', '-q', remote, 'main');
gitIn(wtDir, 'rebase', 'main');
await next('reuse');
process.env.CHANGE_FORCE_FULL_REVIEW = '1';
await next('full');
delete process.env.CHANGE_FORCE_FULL_REVIEW;
await next('full', { verifyCommand: 'git diff --check HEAD' });
put('def add(a, b):\n    "Return the sum."\n' + body);
await next('scoped');
put('def add(a, b, c=0):\n    return a + b + c\n');
await next('full');
const rows = fs.readFileSync(log, 'utf8').trim().split('\n').map(JSON.parse);
console.log(JSON.stringify({ modes: rows.map(r => r.mode) }));
});
""")
        self.assertEqual(result["modes"], ["full", "reuse", "full", "full", "scoped", "full"])


if __name__ == "__main__":
    unittest.main()

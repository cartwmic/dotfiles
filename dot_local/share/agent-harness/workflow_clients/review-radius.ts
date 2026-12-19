// Only a previously reviewed regular file on an identical base tree can be
// scoped. Unknown syntax, unreadable evidence and new dependencies go full.
import { execFile } from "node:child_process";

type Pins = { cwd: string; priorBase: string; priorHead: string; priorTree: string; base: string; head: string; force: boolean };
type Radius = { mode: "reuse" | "scoped" | "full"; reason: string; paths: string[] };
const full = (reason: string): Radius => ({ mode: "full", reason, paths: [] });

function read(cwd: string, bin: string, args: string[], input?: string): Promise<string> {
  return new Promise((resolve, reject) => {
    const child = execFile(bin, args, { cwd, timeout: 15_000, maxBuffer: 64 * 1024 * 1024, encoding: "buffer" }, (error, data) => {
      const text = data.toString("utf8");
      if (error || !Buffer.from(text).equals(data)) reject(new Error("unreadable evidence"));
      else resolve(text);
    });
    child.stdin?.on("error", reject);
    child.stdin?.end(input);
  });
}

// Parse, never execute, Python. Only discard true docstrings in docstring
// positions. In tests allow new local test methods and literal changes to
// existing assertions. Import, decorator, fixture and helper changes survive.
const PYTHON_SHAPE = `
import ast, collections, json, sys
before, after, tests = json.load(sys.stdin)

def assertions(method):
    if not (isinstance(method, ast.FunctionDef) and method.name.startswith("test_")
            and not method.decorator_list and ast.unparse(method.args) == "self"
            and not method.returns and not getattr(method, "type_params", [])):
        return False
    return all(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
               and ast.unparse(stmt.value.func).startswith("self.assert")
               for stmt in method.body)

def shape(text):
    root = ast.parse(text, type_comments=True)
    cases = collections.Counter()
    for obj in ast.walk(root):
        if not isinstance(obj, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if ast.get_docstring(obj, clean=False) is not None:
            obj.body.pop(0)
        if tests and isinstance(obj, ast.ClassDef):
            for fn in list(obj.body):
                if assertions(fn) and len(fn.body) == 1:
                    for node in ast.walk(fn):
                        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
                            node.value = type(node.value).__name__
                    cases[obj.name, fn.name, ast.dump(fn.body[0].value)] += 1
                    obj.body.remove(fn)
    if len({(cls, name) for cls, name, _ in cases}) != sum(cases.values()):
        raise ValueError("ambiguous test names")
    return ast.dump(root), cases

left, old = shape(before)
right, new = shape(after)
# Only additional examples of a previously reviewed assertion shape, or
# changed literals. Deleting a test or introducing a new call needs full review.
known = {(cls, expr) for cls, _, expr in old}
safe = old <= new and all((cls, expr) in known for cls, _, expr in new)
print("same" if left == right and safe else "changed")
`;

const sensitive = /(?:^|\/)(?:\.|AGENTS\b|CODEOWNERS\b|LICENSE\b|CLAUDE\b|CONTRIBUTING\b)|auth|token|secret|access|polic|secur|crypto|session|roles|safety|vault|signing|cert|sandbox|escala|deploy|guard|harness|release|privacy|credential|permission|privilege|password|govern|approval|workflow|review|schema|contract|interface|config|manifest|(?:^|[\/._-])(?:api|ci|hooks|acl|iam|ssh|keys|deps|infra|gate)(?:[\/._-]|$)/i;
const unsafe = /@ts-|ignore\b|skip\b|xfail|pragma|coding[:=]|doctest|>>>|eslint|coverage|no-check|istanbul|noqa|nosec|^#!|^<{7}|^>{7}|\b(?:import|export|require|eval|exec|subprocess|fetch|open|process|global|unsafe|sudo|password|auth\w*|secret|token|security|permission|credential|private key|include)\b/im;

async function classify(cwd: string, file: string, old: string, next: string, lines: string[]) {
  if (unsafe.test(lines.join("\n")) || !lines.length || old.includes("\0") || next.includes("\0")) return "";
  if (/\.(?:md|rst|adoc)$|^docs\/.*\.txt$/i.test(file) && !/[<>{}]|^\s*\.\.\s+\w+::/m.test(lines.join("\n"))) return "documentation";
  if (/\.py$/.test(file)) {
    const test = /(?:^|\/)(?:test_[^/]+|[^/]+_test)\.py$/.test(file);
    const result = await read(cwd, "python3", ["-I", "-S", "-c", PYTHON_SHAPE], JSON.stringify([old, next, test]));
    if (result.trim() === "same") return test ? "isolated test assertions" : "comments or docstrings";
  }
  if (/\.[jt]sx?$/.test(file) && !/[\x60]|\\\r?\n/.test(old + next)) {
    // Standalone prose only. Preserve line breaks and executable tokens.
    const prose = (s: string) => s.replace(/^\s*\/\*\*[\w\s*.,:()-]*?\*\/\s*$/gm, "").replace(/^[ \t]*\/\/[\w \t.,:()-]*$/gm, "").trim();
    if (prose(old) === prose(next)) return "standalone comments";
    if (/\.(test|spec)\.[jt]s$/.test(file)) {
      // Accept extra examples of already-reviewed single-line assertions.
      // No new names, calls, control flow, imports or removed assertions.
      const example = (line: string) => line.replace(/throw new Error\((?:'[\w ]*'|"[\w ]*")\);$/, "throw new Error();").replace(/\b\d+\b/g, "_");
      const before = old.split("\n");
      const examples = new Set(before.filter(l => /^\s*(?:assert[.(]|expect\(|if \(.+\) throw new Error\()/.test(l)).map(example));
      let i = 0;
      for (const line of next.split("\n")) {
        if (line === before[i]) i++;
        else if (!examples.has(example(line))) return "";
      }
      if (i === before.length) return "isolated test assertions";
    }
  }
  return "";
}

export function reviewRadius(input: Pins): Promise<Radius> {
  return decide(input).catch(() => full("unreadable git or syntax evidence"));
}

async function decide({ cwd, priorBase, priorHead, priorTree, base, head, force }: Pins): Promise<Radius> {
  if (force) return full("forced");
  const commits = [priorBase, priorHead, base, head];
  if (![...commits, priorTree].every(s => /^[a-f0-9]{40}$/.test(s))) return full("invalid pins");
  const git = (...args: string[]) => read(cwd, "git", ["--no-replace-objects", ...args]);
  const trees = (await git("rev-parse", ...commits.map(c => c + "^{commit}^{tree}"))).trim().split("\n");
  if (trees.length !== 4 || trees[1] !== priorTree) return full("prior tree mismatch");
  if (trees[0] !== trees[2]) return full("base tree changed");
  await git("merge-base", "--is-ancestor", priorBase, priorHead);
  await git("merge-base", "--is-ancestor", base, head);
  // The two ordered tree pairs uniquely specify every mode, path and blob.
  if (trees[3] === priorTree) return { mode: "reuse", reason: "identical base and head trees and patch", paths: [] };
  const diff = (...args: string[]) => git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=none", "--no-color", ...args, "--");
  const raw = await diff("--raw", "--no-abbrev", "-z", priorHead, head);
  const match = /^:(100644|100755) \1 ([a-f0-9]{40}) ([a-f0-9]{40}) M\0([^\0]+)\0$/.exec(raw);
  if (!match) return full("multiple paths or structural change");
  const [, , a, b, file] = match;
  const reviewed = await diff("--name-only", "-z", priorBase, priorHead);
  if (!reviewed.split("\0").includes(file) || reviewed !== await diff("--name-only", "-z", base, head)) return full("unreviewed path or changed file set");
  if (sensitive.test(file)) return full("sensitive or governed path");
  const [old, next, patch] = await Promise.all([git("cat-file", "blob", a), git("cat-file", "blob", b), diff("-U0", a, b)]);
  const hunks = patch.split(/^@@ .*?@@.*$/m).slice(1);
  const lines = hunks.flatMap(h => h.split("\n").filter(l => /^[+-]/.test(l)).map(l => l.slice(1)));
  const reason = await classify(cwd, file, old, next, lines);
  return reason ? { mode: "scoped", reason, paths: [file] } : full("interface, dependency or ambiguous content");
}

#!/usr/bin/env python3
"""Run from a Git checkout before proof. Exit 0 on success or explicit bypass, 1 on refusal.

Check Git hygiene and enforce inward dependencies in change/. A repository can add deterministic Python checks in
scripts/tier0-preflight.json, mapping rule names to [relative script, ...arguments].
Each runs with the current interpreter, no shell, and must exit zero.
--base pins the comparison for a workflow. Otherwise use the branch point
with origin/HEAD (falling back to origin/main), then the tip's parent.
A change may add rules but cannot silently remove or replace a base rule.
TIER0_PREFLIGHT_LOG overrides the JSONL destination. TIER0_PREFLIGHT_SKIP=1
bypasses this invocation and leaves a bypassed record.
"""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

CONFIG = Path("scripts/tier0-preflight.json")


# Change domain modules have no host, transport or storage dependencies.
# The two action log adapters are leaves. Only composition roots import both.
CHANGE = Path("dot_local/share/agent-harness/change")
DEPENDENCIES = {
    "intent.ts": {"node:crypto"},
    "units.ts": set(),
    "review.ts": {"./intent.ts", "./units.ts"},
    "override.ts": {"./intent.ts"},
    "closeout.ts": {"./intent.ts"},
    "actionlog.ts": {"node:fs", "node:os", "node:path"},
    "actionlog.py": {"datetime", "decimal", "json", "os", "pathlib", "re", "sys"},
}
# Include side-effect imports, type imports, re-exports and multiline declarations.
TS_IMPORT = re.compile(r"""\b(?:from\s*|import\s*)["']([^"']+)["']""")
DYNAMIC = re.compile(r"\b(?:require|import)\s*\(")


def boundary_errors(name, source):
    if name not in DEPENDENCIES:
        return ["declare its inward dependencies in tier0-preflight.py"]
    if name.endswith(".py"):
        tree = ast.parse(source)
        imports = {item.name for node in ast.walk(tree) if isinstance(node, ast.Import) for item in node.names}
        imports.update("." * node.level + (node.module or "") for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))
    else:
        if DYNAMIC.search(source):
            return ["use static imports so the boundary check can see them"]
        imports = set(TS_IMPORT.findall(source))
    return [f"move {dep} to the workflow or CLI adapter" for dep in sorted(imports - DEPENDENCIES[name])]


def check_boundaries():
    violations = []
    for file in sorted(CHANGE.rglob("*")):
        if file.suffix in (".ts", ".py"):
            for problem in boundary_errors(file.relative_to(CHANGE).as_posix(), file.read_text(encoding="utf-8")):
                violations.append(f"{file}: {problem}")
    return "\n".join(violations)


def git(*args, check=True):
    result = subprocess.run(["git", *args], capture_output=True, text=True, errors="replace")
    if check and result.returncode:
        raise ValueError(result.stderr.strip() or f"git {args[0]} failed")
    return result


def comparison_base(requested, head):
    if requested and requested != "0" * 40:
        commit = git("rev-parse", "--verify", "--end-of-options", requested + "^{commit}").stdout.strip()
        return git("merge-base", head, commit).stdout.strip()
    default = git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False).stdout.strip()
    fork = git("merge-base", head, default or "origin/main", check=False)
    if not fork.returncode and fork.stdout.strip() != head:
        return fork.stdout.strip()
    parent = git("rev-parse", "--verify", "--quiet", "HEAD^", check=False)
    return parent.stdout.strip() or head


def configured_checks(base):
    inherited = git("ls-tree", base, "--", str(CONFIG)).stdout
    if not inherited and not CONFIG.exists():
        return {}
    declarations = json.loads(CONFIG.read_text(encoding="utf-8"))
    if not isinstance(declarations, dict) or not declarations:
        raise ValueError(f"{CONFIG} must map rule names to Python scripts and arguments")
    if inherited:
        original = json.loads(git("show", f"{base}:{CONFIG}").stdout)
        if not isinstance(original, dict):
            raise ValueError(f"invalid base rules in {CONFIG}")
        for name, args in original.items():
            # The old checker has been retired. Only its exact successor is equivalent.
            if name == "seat-rules" and args == ["tests/vouch/rule_tiers.py", "check"]:
                args = ["scripts/rules.py", "check"]
            if declarations.get(name) != args:
                raise ValueError(f"restore the base rule {name} in {CONFIG}")
    for name, args in declarations.items():
        if (not re.fullmatch(r"[a-z][a-z0-9-]*", name) or name in ("git-diff", "boundaries", "config")
                or not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args)
                or not args[0] or Path(args[0]).is_absolute() or ".." in Path(args[0]).parts
                or not Path(args[0]).resolve().is_relative_to(Path.cwd()) or not Path(args[0]).is_file()):
            raise ValueError(f"invalid rule in {CONFIG}: {name!r}")
    return declarations


def git_hygiene(base):
    # Check the committed delta separately so local edits cannot hide a bad commit.
    if git("ls-files", "--unmerged").stdout:
        return "Resolve the unmerged paths shown by git status."
    for args in [(base, "HEAD"), ("--cached",), ()]:
        diff = git("diff", "--check", *args, "--", check=False)
        if diff.returncode:
            return (diff.stdout + diff.stderr).strip() or "git diff --check failed"
    # A new, unstaged file is invisible to git diff. Compare against an empty file without touching the index.
    for path in git("ls-files", "-z", "--others", "--exclude-standard").stdout.split("\0"):
        if path and Path(path).is_file() and not Path(path).is_symlink():
            diff = git("diff", "--no-index", "--check", "--", os.devnull, path, check=False)
            # --no-index returns 1 for an ordinary difference, even with --check.
            if diff.returncode not in (0, 1):
                return (diff.stdout + diff.stderr).strip() or f"git diff --check failed for {path}"
    return ""


def run_rule(item):
    name, args = item
    try:
        if name == "boundaries":
            return check_boundaries()
        if name == "git-diff":
            return git_hygiene(args[0])
        result = subprocess.run([sys.executable, "-IB", "--", *args], capture_output=True, text=True, errors="replace")
        if result.returncode:
            return (result.stdout + result.stderr).strip() or f"{args[0]} exited {result.returncode}"
        return ""
    except (OSError, ValueError, SyntaxError) as exc:
        return str(exc)


def main():
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base")
    args = parser.parse_args()
    row = {"ts": datetime.now(timezone.utc).isoformat(), "action": "tier0-preflight", "repo": str(Path.cwd())}
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    log = Path(os.environ.get("TIER0_PREFLIGHT_LOG") or state / "agent-ops/tier0-preflight.jsonl").absolute()
    failures = {}
    bypass = os.environ.get("TIER0_PREFLIGHT_SKIP") == "1"
    if not bypass:
        try:
            os.chdir(git("rev-parse", "--show-toplevel").stdout.rstrip("\n"))
            row["repo"] = str(Path.cwd())
            row["head"] = git("rev-parse", "--verify", "HEAD").stdout.strip()
            row["base"] = comparison_base(args.base, row["head"])
            checks = {"git-diff": [row["base"]], "boundaries": [], **configured_checks(row["base"])}
            row["rules"] = list(checks)
            with ThreadPoolExecutor(max_workers=len(checks)) as pool:
                for rule, detail in zip(checks, pool.map(run_rule, checks.items())):
                    if detail:
                        failures[rule] = detail.strip()
        except (ValueError, OSError) as exc:
            failures["config"] = str(exc)
    outcome = "bypassed" if bypass else "failed" if failures else "passed"
    row.update(outcome=outcome, caught=list(failures), elapsed_ms=round((time.monotonic() - started) * 1000))
    # Native suite receipts reserve column one for their three protocol lines, including on merged stderr.
    reason = "TIER0_PREFLIGHT_SKIP=1" if bypass else ", ".join(failures)
    print(f"  Tier 0 {outcome} ({row['elapsed_ms']} ms) {reason}".rstrip(), file=sys.stderr)
    for rule, detail in failures.items():
        print(f"[{rule}] {detail}", file=sys.stderr)
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
    except OSError as exc:
        print(f"Cannot record preflight at {log}: {exc}. Set TIER0_PREFLIGHT_LOG to a writable file.", file=sys.stderr)
        return 1
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())

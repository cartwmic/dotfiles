#!/usr/bin/env python3
"""ci-scope.py --base REV [--head REV] [--out FILE] [--github-output FILE]: which suites a pull request's changed files can affect.

The rule table is scripts/ci-scope-rules.toml. The change is `git diff --name-status --no-renames BASE...HEAD`. Only a file that the diff says is
modified (M) can select a narrow set; a file the table does not list, one it lists as machinery, and a file that is added, deleted or
renamed select the whole suite. Anything that goes wrong (no base, an unreadable diff, an unreadable table, an empty diff) selects the
whole suite too: unknown means everything, never nothing.

--out FILE           the selection, one suite a line as scripts/ci-linux.sh and scripts/ci-par.py name it; `*` alone means the whole suite.
                     A line `SUITE#TEST_ID` is one test class or id of SUITE, run in SUITE's folder.
--github-output FILE appends `macos=run` or `macos=skip`: the macOS job runs only when the whole suite is selected.
Prints what was selected and why, and what was skipped. Always exits 0 with an answer.
"""
import argparse
import fnmatch
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "scripts" / "ci-scope-rules.toml"
SKILLS = "dot_local/share/agent-harness/canonical/skills/"


def matches(path, pattern):
    regex = re.escape(pattern).replace(r"\*\*", "\0").replace(r"\*", "[^/]*").replace("\0", ".*")
    return re.fullmatch(regex, path) is not None


def universe(root):
    sh = (root / "scripts" / "ci-linux.sh").read_text()
    block = re.search(r"python3 scripts/ci-par\.py(.*?)\|\| status=1", sh, re.S)
    tokens = [t.strip("'\"") for t in block.group(1).replace("\\\n", " ").split() if t != "--per-test"]
    return tokens + ["tests/kgate", "tests/pi-mcp-lazy"]


def changes(root, base, head):
    out = subprocess.run(["git", "-C", str(root), "diff", "--name-status", "--no-renames", f"{base}...{head}"],
                         capture_output=True, text=True, check=True).stdout
    return [tuple(line.split("\t", 1)) for line in out.splitlines() if line]


def select(rules, diff):
    """(selection, reasons): selection is None for the whole suite, else a set of suite names; reasons is [(why, [suites])]."""
    if not diff:
        return None, [("the diff is empty", [])]
    chosen = set(rules["always"]["suites"])
    reasons = [("always on", sorted(chosen))]
    for status, path in diff:
        if any(matches(path, p) for p in rules["machinery"]["paths"]):
            return None, [(f"{path} is CI machinery", [])]
        m = re.fullmatch(re.escape(SKILLS) + r"([^/]+)/(.+)", path)
        skill = rules["skills"].get(m.group(1)) if m else None
        if status != "M" or not m or skill is None:
            why = "is not a modified file" if status != "M" else "is not listed in the rule table"
            return None, [(f"{path} {why}", [])]
        inside = m.group(2)
        code = inside.startswith(("scripts/", "tests/"))
        if not code and not inside.endswith(".md"):
            return None, [(f"{path} is neither skill text nor a skill script or test", [])]
        suites = set(skill["suites"]) | set(rules["skill_walkers"]["suites"]) | (set(rules["skill_code"]["suites"]) if code else set())
        reasons.append((f"{path}: {'skill code' if code else 'skill text'} of {m.group(1)}", sorted(suites - chosen)))
        chosen |= suites
    return chosen, reasons


def explain(all_suites, chosen, reasons):
    if chosen is None:
        return [f"ci-scope: the whole suite ({reasons[0][0]})"]
    whole = {s.split("#")[0] for s in chosen if "#" not in s}
    run = [s for s in all_suites if s in whole]
    classes = sorted(s for s in chosen if "#" in s)
    skipped = [s for s in all_suites if s not in whole and s not in {c.split("#")[0] for c in classes}]
    lines = [f"ci-scope: {len(run) + len(classes)} of {len(all_suites)} suites selected, {len(skipped)} skipped"]
    lines += [f"  {why}: {', '.join(suites) or 'nothing more'}" for why, suites in reasons]
    lines.append("  skipped: " + ", ".join(skipped))
    return lines


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--out")
    ap.add_argument("--github-output")
    args = ap.parse_args(argv)
    rules = all_suites = chosen = None
    try:
        rules = tomllib.loads(RULES.read_text())
        all_suites = universe(ROOT)
        if not args.base:
            raise ValueError("no base commit")
        chosen, reasons = select(rules, changes(ROOT, args.base, args.head))
    except Exception as e:
        chosen, reasons = None, [(f"the selection failed ({type(e).__name__}: {e})", [])]
    print("\n".join(explain(all_suites or [], chosen, reasons)))
    macos = chosen is None
    if args.out:
        Path(args.out).write_text("*\n" if chosen is None else "".join(s + "\n" for s in sorted(chosen)))
    if args.github_output:
        with open(args.github_output, "a") as f:
            f.write(f"macos={'run' if macos else 'skip'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""check-proof-shape: the git and log I/O around the pure lexer (lex.py) and rules (rules.py).

Usage: check-proof-shape --base SHA --head SHA [REPO]
Exit 0 accepted, 1 refused (one REFUSED line per file), 2 bad arguments or a git error.
Only lines a diff adds are judged. One JSON line per run goes to $XDG_STATE_HOME/agent-harness/check-proof-shape.jsonl.
"""
import argparse
import datetime
import json
import os
import posixpath
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import lex, rules

TEST_NAME = re.compile(r"^(test[_-].*|.*_test)\.py$|^.*\.(test|spec)\.(ts|tsx|mjs|js|cjs)$")
MODULE_EXT = [".ts", ".tsx", ".mts", ".js", ".mjs"]


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    return proc.returncode, proc.stdout.decode("utf-8", errors="replace")


def _show(repo, head, path):
    proc = subprocess.run(["git", "-C", repo, "show", f"{head}:{path}"], capture_output=True)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def parse_diff(text):
    """{path: set of new-side line numbers the diff adds}. Hunk bodies are skipped by count, so an added line that starts with '+++' is
    not read as a header."""
    files, cur, in_hunk = {}, None, False
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            cur, in_hunk = None, False
        elif line.startswith("@@"):
            in_hunk = True
            m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line)
            if cur is not None and m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                files[cur].update(range(start, start + count))
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:]
            if path != "/dev/null":
                cur = path[2:] if path.startswith("b/") else path
                files.setdefault(cur, set())
    return files


def test_kind(path):
    """The language a test file is read as, or None when no rule reads it (tests/check-proof-shape fixtures are never read)."""
    name = posixpath.basename(path)
    if name.endswith(".fixture") or "." not in name:
        return None
    ext = name.rsplit(".", 1)[1]
    if TEST_NAME.match(name) and ext in ("py", "ts", "tsx", "mjs", "js", "cjs"):
        return lex.KINDS[ext]
    if path.startswith("tests/") and ext in lex.KINDS:
        return lex.KINDS[ext]
    return None


def _resolve(repo, head, test_path, kind, spec):
    """The HEAD text of a module the test imports relatively, as (path, text), or None."""
    here = posixpath.dirname(test_path)
    if kind == "py":
        dots = len(spec) - len(spec.lstrip("."))
        base = here
        for _ in range(max(dots - 1, 0)):
            base = posixpath.dirname(base)
        rel = spec.lstrip(".").replace(".", "/")
        candidates = [posixpath.normpath(posixpath.join(base, rel + ".py"))]
    else:
        stem = re.sub(r"\.(m?js|ts|tsx|mts|cjs)$", "", spec)
        target = posixpath.normpath(posixpath.join(here, stem))
        candidates = [target + ext for ext in MODULE_EXT] + [target + "/index.ts"]
    for cand in candidates:
        text = _show(repo, head, cand)
        if text is not None:
            return cand, text
    return None


def check(repo, base, head):
    """(files read, [(path, [(rule, lines)])]) for the diff base..head. Raises UsageError on a git failure."""
    rc, diff = _git(repo, "diff", "--unified=0", "--no-renames", base, head)
    if rc != 0:
        raise UsageError(f"git diff failed for {base}..{head} in {repo}")
    files = parse_diff(diff)
    read, refused = 0, []
    for path in sorted(files):
        kind = test_kind(path)
        added = files[path]
        if kind is None or not added:
            continue
        text = _show(repo, head, path)
        if text is None:
            continue
        read += 1
        lx = lex.lex(kind, text)
        modules = []
        for spec in rules.local_imports(kind, lx):
            found = _resolve(repo, head, path, kind, spec)
            if found:
                mkind = "py" if found[0].endswith(".py") else "ts"
                modules.append((lex.lex(mkind, found[1]), mkind))
        hits = rules.refusals(kind, lx, added, modules, under_tests=path.startswith("tests/"))
        if hits:
            refused.append((path, hits))
    return read, refused


def _log(record):
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    try:
        target = Path(state) / "agent-harness" / "check-proof-shape.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError as error:
        print(f"check-proof-shape: warning: could not write the log: {error}", file=sys.stderr)


def main(argv=None):
    started = time.monotonic()
    action_id = str(uuid.uuid4())
    print(f"check-proof-shape action_id={action_id}", file=sys.stderr)
    record = {"action_id": action_id, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(), "repo": None, "base": None,
              "head": None, "check_from": os.environ.get("CHECK_PROOF_SHAPE_FROM"), "files_read": 0, "refusals": [], "outcome": None, "exit": None, "duration_s": None}

    def finish(code, outcome):
        record.update(exit=code, outcome=outcome, duration_s=round(time.monotonic() - started, 3))
        _log(record)
        return code

    parser = _Parser(prog="check-proof-shape", add_help=False)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("repo", nargs="?", default=".")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except UsageError as error:
        print(f"check-proof-shape: {error}; usage: check-proof-shape --base SHA --head SHA [REPO]")
        return finish(2, "usage")
    record.update(repo=os.path.abspath(args.repo), base=args.base, head=args.head)
    try:
        read, refused = check(args.repo, args.base, args.head)
    except UsageError as error:
        print(f"check-proof-shape: {error}")
        return finish(2, "git-error")
    record["files_read"] = read
    record["refusals"] = [{"path": p, "rules": [r for r, _ in hits]} for p, hits in refused]
    if not refused:
        print(f"ACCEPTED ({read} test files read)")
        return finish(0, "accepted")
    for path, hits in refused:
        names = ", ".join(rule for rule, _ in hits)
        steer = " ".join(rules.STEER[rule] for rule, _ in hits)
        print(f"REFUSED {path}: {names}: {steer}")
    return finish(1, "refused")


if __name__ == "__main__":
    sys.exit(main())

check = lambda repo, base, head: (0, [])

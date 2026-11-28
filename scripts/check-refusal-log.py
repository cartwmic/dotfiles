#!/usr/bin/env python3
"""check-refusal-log.py [--root DIR] [--baseline FILE] [--base REF]: fail when a shell command in dot_local/bin refuses with a literal non-zero `exit` and leaves no record.

The mistake (design principle 14): a command refuses with `echo "..." >&2; exit 2`. The refusal is on the screen and nowhere else, so no log can say how
often it happened. Reviewers raised it again and again (dotfiles#898, then #1044). The one way to refuse is `agent-refuse`:

    exec agent-refuse COMMAND RULE CODE MESSAGE...

It prints `COMMAND: MESSAGE` on stderr, appends one JSON line to the guard log and exits with CODE. This check reads every shell command (a #! line naming sh,
bash, dash or zsh) under DIR/dot_local/bin, strips what is not code (comments, quoted text, heredoc bodies, `trap` lines), and counts the `exit N` left, N a
literal non-zero number. A code passed on (`exit $?`, `exit "$code"`) is not counted: the command it came from has already said what it said.

Python commands are not read: each logs from its own code, and exits before its logger opens are a separate case.

The commands that already had such exits when this check was written are listed in the baseline (scripts/refusal-log-baseline.txt, `FILE: COUNT`, FILE as named
in the source tree). The list may only shrink:
  - a command not in the baseline, or one with more literal exits than its count, fails (a new addition);
  - a command with fewer than its count fails too: lower the number, or delete the line at 0;
  - with --base REF (CI passes the pull request's base commit), the baseline file is also compared with its copy at the merge base of REF and HEAD: a new
    line, or a count above the one it had there, fails. Without that, a change could add an exit and raise the count in the same commit. A base that has no
    baseline file yet means this change creates it, and every count stands. A REF that does not resolve is an error (exit 2): CI must fetch the history.

Exit 0 clean, 1 a problem, 2 the root or the baseline cannot be read.
"""
import argparse
import os
import re
import subprocess
import sys

SHEBANG = re.compile(r"#!\s*(?:/usr/bin/env\s+(?:-S\s+)?|/\S*/)?(?:ba|da|z)?sh\b")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
LITERAL_EXIT = re.compile(r"(?:^|[\s;&|({])exit\s+[1-9][0-9]*(?![0-9$\w\"'])")
FIX = 'use `exec agent-refuse COMMAND RULE CODE MESSAGE...` (dot_local/bin/executable_agent-refuse): it says the message and logs the refusal'
BASELINE = "scripts/refusal-log-baseline.txt"


def code_only(text):
    """TEXT with comments, quoted text and heredoc bodies blanked (newlines kept), so a line's `exit N` is code.

    Quotes nest the way the shell nests them: `"$(printf '%s' "$x")"` is one double-quoted string with a command inside it, and that command
    has strings of its own. A stack of contexts holds what is open: "sq", "dq", or an int (the paren depth of a `$(...)` command)."""
    out = []
    i, n = 0, len(text)
    stack = []
    comment = False
    heredocs = []  # delimiters waiting for their body, which starts on the next line

    def blank():
        return any(s in ("sq", "dq") for s in stack)

    def put(ch):
        out.append(ch if ch == "\n" or not blank() else " ")

    while i < n:
        c = text[i]
        top = stack[-1] if stack else None
        if comment:
            if c == "\n":
                comment = False
                out.append(c)
            else:
                out.append(" ")
        elif top == "sq":
            if c == "'":
                stack.pop()
            put(c)
            out[-1] = "\n" if c == "\n" else " "
        elif top == "dq":
            if c == "\\" and i + 1 < n:
                out.append(" ")
                out.append("\n" if text[i + 1] == "\n" else " ")
                i += 2
                continue
            if c == '"':
                stack.pop()
            elif c == "$" and text.startswith("$(", i):
                stack.append(0)
                out.append(" ")
                out.append(" ")
                i += 2
                continue
            out.append("\n" if c == "\n" else " ")
        else:  # normal code, at top level or inside a $( ) command
            if c == "\\" and i + 1 < n:
                out.append(c if not blank() else " ")
                out.append(text[i + 1] if not blank() and text[i + 1] != "\n" else ("\n" if text[i + 1] == "\n" else " "))
                i += 2
                continue
            if c == "'":
                stack.append("sq")
                out.append(" ")
            elif c == '"':
                stack.append("dq")
                out.append(" ")
            elif c == "#" and (i == 0 or text[i - 1] in " \t\n;&|"):
                comment = True
                out.append(" ")
            elif isinstance(top, int) and c == "(":
                stack[-1] = top + 1
                put(c)
            elif isinstance(top, int) and c == ")":
                if top == 0:
                    stack.pop()
                else:
                    stack[-1] = top - 1
                put(c)
            elif c == "$" and text.startswith("$(", i):
                stack.append(0)
                put(c)
                put("(")
                i += 2
                continue
            else:
                put(c)
                if c == "<" and text.startswith("<<", i) and not text.startswith("<<<", i):
                    m = HEREDOC.match(text, i)
                    if m:
                        heredocs.append(m.group(2))
                if c == "\n" and heredocs:
                    # skip the body: the lines up to the line that is the delimiter alone (leading tabs allowed)
                    for delim in heredocs:
                        while i + 1 < n:
                            j = text.find("\n", i + 1)
                            j = n if j < 0 else j
                            line = text[i + 1:j]
                            out.append(" " * len(line) + ("\n" if j < n else ""))
                            i = j
                            if line.strip("\t") == delim:
                                break
                    heredocs = []
        i += 1
    return "".join(out)


def literal_exits(text):
    """[(line number, line as written)] for each line of a shell script that holds a literal non-zero `exit N` in code."""
    raw = text.split("\n")
    code = code_only(text).split("\n")
    found = []
    for n, line in enumerate(code, 1):
        if line.lstrip().startswith("trap ") or line.lstrip().startswith("trap\t"):
            continue
        if LITERAL_EXIT.search(line):
            found.append((n, raw[n - 1].strip() if n - 1 < len(raw) else line.strip()))
    return found


def is_shell(text):
    return bool(SHEBANG.match(text.split("\n", 1)[0]))


def read_baseline(path):
    counts = {}
    for n, line in enumerate(open(path).read().splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, count = line.rpartition(": ")
        if not sep or not count.strip().isdigit() or not name.strip():
            raise ValueError("%s:%d: expected `FILE: COUNT`, got %r" % (path, n, line))
        counts[name.strip()] = int(count)
    return counts


def baseline_at_merge_base(root, ref):
    """({file: count}, merge base commit) of the baseline as it was at the merge base of REF and HEAD, or (None, commit) when that commit has no baseline file.

    Raises ValueError, with what to do, when REF or the merge base cannot be read."""
    def git(*args):
        try:
            return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            raise ValueError("--base %s: cannot run git in %s: %s" % (ref, root, e))
    merge_base = git("merge-base", ref, "HEAD")
    if merge_base.returncode:
        raise ValueError("--base %s: git cannot find a merge base of %s and HEAD in %s (%s). Fetch the base branch and enough history first "
                         "(CI: actions/checkout with fetch-depth: 0)" % (ref, ref, root, merge_base.stderr.strip() or "no common history"))
    commit = merge_base.stdout.strip()
    shown = git("show", "%s:%s" % (commit, BASELINE))
    if shown.returncode:
        if git("cat-file", "-e", "%s:%s" % (commit, BASELINE)).returncode:  # the commit exists but the file is not in it
            return None, commit
        raise ValueError("--base %s: git show %s:%s failed: %s" % (ref, commit, BASELINE, shown.stderr.strip()))
    counts = {}
    for line in shown.stdout.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name, sep, count = line.rpartition(": ")
            if sep and count.strip().isdigit():
                counts[name.strip()] = int(count)
    return counts, commit


def check_not_raised(baseline_path, ref, root):
    """Problems for each line the baseline gained, or each count it raised, since the merge base of REF and HEAD."""
    old, commit = baseline_at_merge_base(root, ref)
    if old is None:
        return []
    new = read_baseline(baseline_path)
    problems = []
    for name in sorted(new):
        if name not in old:
            problems.append("%s: %s is new in the baseline (%d), which has no line for it at %s: the baseline only shrinks. Make the new refusals go through "
                            "`exec agent-refuse COMMAND RULE CODE MESSAGE...` and leave it out" % (BASELINE, name, new[name], commit[:8]))
        elif new[name] > old[name]:
            problems.append("%s: %s was %d at %s and is %d here: the baseline only shrinks. Make the new refusal go through "
                            "`exec agent-refuse COMMAND RULE CODE MESSAGE...` and put the number back to %d" % (BASELINE, name, old[name], commit[:8], new[name], old[name]))
    return problems


def check(root, baseline_path, base_ref=None):
    base = read_baseline(baseline_path)
    problems = check_not_raised(baseline_path, base_ref, root) if base_ref else []
    seen = set()
    bin_dir = os.path.join(root, "dot_local", "bin")
    for name in sorted(os.listdir(bin_dir)):
        path = os.path.join(bin_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        text = open(path, errors="replace").read()
        if not is_shell(text):
            continue
        found = literal_exits(text)
        allowed = base.get(name, 0)
        seen.add(name)
        if len(found) > allowed:
            where = "is not in the baseline" if name not in base else "has %d, the baseline allows %d" % (len(found), allowed)
            problems.append("dot_local/bin/%s: %d literal non-zero exit(s), a command that %s: each refuses with no log line. %s" % (name, len(found), where, FIX))
            problems.extend("  dot_local/bin/%s:%d: %s" % (name, n, line) for n, line in found)
        elif len(found) < allowed:
            problems.append("%s: %s lists %d literal exit(s) for %s, the file has %d: lower the number to %d%s" % (
                BASELINE, os.path.basename(baseline_path), allowed, name, len(found), len(found), " (delete the line)" if not found else ""))
    for name in sorted(set(base) - seen):
        problems.append("%s lists %s, which is not a shell command in dot_local/bin: delete the line" % (BASELINE, name))
    return problems


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--root", default=os.path.dirname(here))
    ap.add_argument("--baseline", default=None)
    ap.add_argument("--base", default=None, metavar="REF", help="compare the baseline with its copy at the merge base of REF and HEAD: it may not gain a line or raise a count")
    args = ap.parse_args(argv)
    baseline = args.baseline or os.path.join(args.root, BASELINE)
    try:
        problems = check(args.root, baseline, args.base)
    except (OSError, ValueError) as e:
        print("check-refusal-log: %s" % e, file=sys.stderr)
        return 2
    if problems:
        print("\n".join(problems))
        print("check-refusal-log: FAIL (%d line(s) above)" % len(problems))
        return 1
    print("check-refusal-log: OK" + ("" if args.base else " (the baseline was not compared with a base: pass --base REF)"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

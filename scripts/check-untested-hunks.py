#!/usr/bin/env python3
"""check-untested-hunks.py BASE HEAD: fail when a pull request changes what a Python script does and no test notices.

The mistake: a fix for a review finding changes a script's behaviour, adds a test for the case the finding named, and not one for
the line it rewrote. The next review round finds a regression there (dotfiles#641: 5af9ab94 and 6b44e819 changed the loop rule of
early_exits.py, which decides when a continue/break counts as an exit; both commits added tests, none about that rule; round 2
found that the rule dropped exits the old one listed). A check that only asks "did the change touch a test file?" passes both
commits. This one asks it of every changed hunk.

It takes the pull request's own change (BASE's merge-base with HEAD, to HEAD) and, for each hunk that changes the code of a
Python script (not a test file), undoes that one hunk in a copy of HEAD. It runs the test files that name the script: the script's own
folder (tests/<script name>/) first, then the others. The first file that fails catches the hunk. If they all still pass, no test
depends on the hunk, and the check fails. A script the pull request adds is one hunk, the whole file: it is undone by emptying it, so a new
script that no test that names it depends on fails the check (dotfiles#908 added a 536-line script and the check said "0 changed code
hunks"). A new script that no test file names at all fails too, unless it is declared. A hunk that changes only comments, docstrings or
layout is skipped: the syntax tree is the same with or without it. It judges the pull request as it stands, so a later commit that adds
the test clears an earlier commit's hunk.

A hunk that no test can see on purpose (a refactor, a rename) is declared in the message of a commit of the pull request (first
parents only), in any paragraph, with the script's path (or its file name) before the reason:

    Untested-change: <path of the script>: <why no test can see it, in one line>

The declaration excuses the hunks that commit already holds, not later changes to the script: a later hunk needs its own line. A
declared hunk passes and is printed, so the CI log and the reviewer see each one.

A Python script is a .py file, a .py.tmpl file or a file whose first line is a python shebang. A chezmoi template of one (any .tmpl that is a
Python script, such as `executable_kgate.tmpl`) is rendered for the work profile and for the personal profile before it is compared, so a hunk
inside a profile gate counts when either render changes. A template that does not render or parse counts as a change, never as unchanged. Tests are chosen by name: the test files (test_*.py,
*_test.py) that mention the script's file name as a whole word, with or without chezmoi's source prefixes and without ".tmpl" or ".py"
(`kgate` or `executable_kgate.tmpl`).
A changed script that no test mentions, or whose tests fail, all skip or hang (see TIMEOUT) before anything is undone, prints NOT CHECKED
and never fails; those are other mistakes. (A new script that no test mentions is the exception above.) Only Python is read, and only
unittest-style files (python3 -m unittest). Hunks that depend on each other (a changed signature and its callers) count as seen when
undoing one breaks the tests; the check names a hunk only when the tests pass without it.

Time: a test file's run is killed after TIMEOUT (600 s, UNTESTED_HUNKS_TIMEOUT); a hang after a hunk is undone counts as caught. The
whole run stops at BUDGET (1500 s, UNTESTED_HUNKS_BUDGET), under the CI step's 30 minutes. A test run still going then is killed, and
each hunk not yet checked prints NOT CHECKED with the reason "time budget". The run ends with its exit code as usual. SIGTERM kills the
test runs the same way and removes the scratch worktrees.

Exit 0 clean, 1 an undeclared hunk, 2 BASE or HEAD does not resolve (a shallow checkout: fetch the history first).

Scratch room: each worker holds a copy of HEAD's tree under TMPDIR, and the test runs write their own temp files there too. The check opens
no more workers than half of the folder's free space holds copies (fit_workers), so a small folder (the kgate pod's 256 MiB memory-backed
/kgate-scratch, dotfiles#1791) keeps room for the tests under check; a disk gets all WORKERS.

--reached [--strict] BASE HEAD: the cheap pass, for every pull request. Without --strict it only reports (UNREACHED lines, a GitHub annotation
on each range, the record; the exit stays 0): measured on past pull requests, a blocking version stopped about half of those it could judge. With
--strict an undeclared statement is a FAIL and the exit is 1, which is what a builder or a reviewer runs on a fix round. The mistake it names: a fix adds a branch (a lookup step, a fallback) and its test
never gets there, so the test passes with the branch deleted (dotfiles#1405 round 2: a fake `ledger` first on PATH meant the state-folder
step never ran; the reviewer emptied its loop and the test still passed). Undoing a whole hunk misses it, because undoing the hunk breaks
something else. This pass runs the tests that name the script once, on a copy of HEAD whose script records which of its lines ran, and fails
when a statement this pull request added was never run by any of them. Judged: every leaf statement (not a def, class, if, for, while, try or
with line itself; not pass, global, nonlocal, raise, a docstring, or anything inside an except handler: an error path) that starts on an added line, a new script whole. A statement counts as run when
any of its lines ran. Not judged, and printed NOT CHECKED: a `.tmpl` template (its line numbers are not the rendered ones), a script whose
tests fail first, a script none of the tests ran at all (the full pass says whether a test depends on it). A statement no test can reach (a
defence for a state that cannot happen) is declared with the same `Untested-change:` line as above, and the declaration excuses the hunk it
was made for. The record gets "mode": "reached".

Record: every run appends one JSON line (ts in UTC, script, action, outcome ok, failed, refused or error, exit, duration_ms, range, the
counts hunks, scripts, fail, not_checked and declared, and the paths behind them: fail_paths, declared_paths, and not_checked_paths as
{path, reason}) to the file ${XDG_STATE_HOME:-~/.local/state}/check-untested-hunks/log.jsonl on the machine that runs the check. A CI runner
is thrown away, so there the record goes two more places: the CI step sets XDG_STATE_HOME and uploads that file as the workflow artifact
`check-untested-hunks-log` (.github/workflows/ci.yml), and the check appends the line, in a code fence, to the file named by
GITHUB_STEP_SUMMARY when that is set, so it shows on the run's page. A record that cannot be written never changes the verdict.
"""
import ast
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from commit_range import git, hunks, is_test_file

TRAILER = "Untested-change"
WORKERS = min(8, os.cpu_count() or 2)
# The whole run. The CI step that runs this has timeout-minutes: 30, so the budget ends the run with a verdict before the step is killed.
BUDGET = int(os.environ.get("UNTESTED_HUNKS_BUDGET", "1500"))
# One test file's run. A hang is an outside limit, not a judgement: undoing a hunk may bring one back (that counts as caught: the tests
# noticed); a hang before anything is undone prints NOT CHECKED. A suite slower than this (tests/heavy-gate) is not checked either.
TIMEOUT = int(os.environ.get("UNTESTED_HUNKS_TIMEOUT", "600"))
POLL = 0.5  # how often a running test file is checked against the budget and TIMEOUT
STARTED = time.monotonic()
STATS = {"range": None, "hunks": 0, "scripts": 0, "fail": 0, "not_checked": 0, "declared": 0,
         "fail_paths": [], "not_checked_paths": [], "declared_paths": []}  # what the run's log record counts
UNREACHED = []  # --reached without --strict: the scripts with a statement no test ran, one entry per hunk
COUNTED = {"judged": 0, "unreached": 0}  # --reached: the statements judged, and those no test ran
DEADLINE = float("inf")  # monotonic time the run stops at. main() sets it; the end of main() sets it to 0, so every run stops at its next check


class Hang(Exception):
    pass


def fit_workers(free, tree, workers=None):
    """How many scratch copies of the tree to hold at once: no more than the free space in their folder allows, with half of it left for the
    test runs' own temp files (dotfiles#1791: eight 30 MB copies filled the pod's 256 MiB TMPDIR, and the tests that write there then
    failed with ENOSPC before anything was undone). At least one: a folder too small for one copy fails on its own, loudly."""
    workers = WORKERS if workers is None else workers
    return max(1, min(workers, free // 2 // tree)) if tree > 0 else workers


def workers_for(parent, head):
    """The worker count for scratch copies of HEAD's tree under parent: WORKERS, or fewer when parent is too small for that many."""
    try:
        tree = 0
        for line in git("ls-tree", "-r", "-l", head).splitlines():
            size = line.split("\t")[0].split()[3]
            if size.isdigit():
                tree += -(-int(size) // 4096) * 4096  # a file takes whole pages in a memory folder and whole blocks on a disk
        return fit_workers(shutil.disk_usage(parent).free, tree)
    except (OSError, RuntimeError, IndexError):
        return WORKERS  # the size is a guard, not a verdict: when it cannot be read, run as before


class OutOfTime(Exception):
    """The budget is spent, or the run was stopped, before this test file or hunk was checked."""


def strip_docstrings(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                node.body = node.body[1:]
    return tree


# The profiles a chezmoi template of a script is rendered for. A profile gate only ever leaves lines out of one of them, so a hunk that
# sits inside a personal-only gate is invisible in the work render and the other way round: the check reads both.
PROFILES = ("axon-work-computer", "personal")


def rendered(path, text, profile):
    """`text` as it is to be parsed for `profile`: a chezmoi template of a Python script (any `*.tmpl` that is_python accepts: a `.py.tmpl`
    or one with a python shebang, such as `executable_kgate.tmpl`) is rendered first. None when the template does not render."""
    if not path.endswith(".tmpl"):
        return text
    done = subprocess.run(["chezmoi", "execute-template", "--override-data", json.dumps({"profile": profile})], input=text,
                          capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def shape(text, path=""):
    """The syntax trees of Python text without docstrings, as a tuple of strings: one for a script, one per profile (work, then personal) for
    a template. An entry is None when the text does not parse (or, for a template, render)."""
    out = []
    for profile in (PROFILES if path.endswith(".tmpl") else (None,)):
        text_for = rendered(path, text, profile)
        if text_for is None:
            out.append(None)
            continue
        try:
            out.append(ast.dump(strip_docstrings(ast.parse(text_for))))
        except (SyntaxError, ValueError, RecursionError):
            out.append(None)
    return tuple(out)


def differs(before, after):
    """Do two shape() results differ in what they do. A tree that did not parse (None) always counts as a change: comparing the tuples
    whole would read (None, None) == (None, None) as unchanged and silently skip an unparseable template."""
    return any(b is None or b != a for b, a in zip(before, after))


def undo(text, removed, added, start, count):
    """`text` (the file after the commit) with one hunk put back as it was before."""
    lines = text.splitlines(keepends=True)
    first = start if count == 0 else start - 1  # a pure deletion's start is the line above it
    return "".join(lines[:first] + [line + "\n" for line in removed] + lines[first + count:])


PREFIX = r"(?:(?:executable|private|readonly|dot)_)"


def script_name(path):
    """What tests call a script: its file name without chezmoi's source prefixes, ".tmpl" and ".py" (executable_kgate.tmpl: kgate)."""
    return re.sub(r"^" + PREFIX + "+", "", Path(path).name).removesuffix(".tmpl").removesuffix(".py")


def name_pattern(path):
    """Matches the script's name as a whole word, with or without its chezmoi source prefixes (`kgate`, `executable_kgate.tmpl`), and
    not inside a longer name (`my-kgate`, `kgate_helper`)."""
    return re.compile(r"(?<![A-Za-z0-9_-])" + PREFIX + "*" + re.escape(script_name(path)) + r"(?![A-Za-z0-9_-])")


def is_python(path, text):
    return path.endswith((".py", ".py.tmpl")) or re.match(r"#!.*\bpython", text) is not None


def python_by_path_or_shebang(rev, path):
    """Is the file at `rev` a Python script: its name ends in .py, or its first line is a python shebang. A path that is not .py has its
    blob read as bytes to get that line; it is never decoded or parsed."""
    if path.endswith((".py", ".py.tmpl")):
        return True
    done = subprocess.run(["git", "cat-file", "blob", "%s:%s" % (rev, path)], capture_output=True)
    return done.returncode == 0 and re.match(rb"#!.*\bpython", done.stdout.split(b"\n", 1)[0]) is not None


def tests_naming(commit, path):
    """The test files of the commit's tree that mention the script by name."""
    pattern = name_pattern(path)
    found = []
    for name in git("ls-tree", "-r", "--name-only", commit).splitlines():
        if name.endswith(".py") and is_test_file(name) and re.match(r"(test_.*|.*_test)\.py$", Path(name).name):
            if pattern.search(git("show", "%s:%s" % (commit, name))):
                found.append(name)
    return found


def tests_for(commit, path):
    """tests_naming, with the script's own folder (tests/<script name>/) first: a hunk that its own suite catches stops there."""
    own = "tests/%s/" % script_name(path)
    return sorted(tests_naming(commit, path), key=lambda name: not name.startswith(own))


def wait_for_run(proc, name):
    """The run's stderr. Raises Hang when the run passes TIMEOUT, OutOfTime when the budget ends first. Whatever stops the wait (a SIGTERM
    too), the run's process group is killed and reaped before the exception goes on. A run that starts after the budget ends is stopped
    at its first check, POLL seconds in."""
    started = time.monotonic()
    try:
        while True:
            try:
                return proc.communicate(timeout=POLL)[1]
            except subprocess.TimeoutExpired:
                if time.monotonic() >= DEADLINE:
                    raise OutOfTime(name)
                if time.monotonic() - started >= TIMEOUT:
                    raise Hang(name)
    except BaseException:
        os.killpg(proc.pid, signal.SIGKILL)  # the whole group: a test may have started children
        proc.communicate()
        raise


def run_tests(root, files):
    """(failed, ran): the first test file whose unittest run failed (None when all passed), and how many tests ran and did not skip, summed."""
    ran = 0
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    for name in files:
        proc = subprocess.Popen([sys.executable, "-m", "unittest", "discover", "-s", str(Path(name).parent), "-p", Path(name).name],
                                cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
        stderr = wait_for_run(proc, name)
        done = subprocess.CompletedProcess(proc.args, proc.returncode, "", stderr)
        total = re.search(r"^Ran (\d+) tests?", done.stderr, re.MULTILINE)
        skipped = re.search(r"skipped=(\d+)", done.stderr)
        ran += int(total.group(1)) - int(skipped.group(1) if skipped else 0) if total else 0
        if done.returncode != 0:
            first = re.search(r"^((?:FAIL|ERROR): \S+)", stderr, re.MULTILINE)
            return name + (" (" + first.group(1) + ")" if first else ""), ran
    return None, ran


class Checkout:
    """A scratch copy of one commit's tree; closing it removes it."""

    def __init__(self, commit, parent):
        self.root = tempfile.mkdtemp(prefix="untested-hunks-", dir=parent)
        git("worktree", "add", "--detach", "--force", self.root, commit)

    def close(self):
        git("worktree", "remove", "--force", self.root)
        shutil.rmtree(self.root, ignore_errors=True)


def baseline(head, parent, lock, files):
    """run_tests on an unchanged copy of HEAD."""
    with lock:
        base = Checkout(head, parent)
    try:
        return run_tests(base.root, files)
    finally:
        with lock:
            base.close()


def survives(commit, path, hunk, files, parent, lock):
    """True when the tests still pass with this one hunk undone in a fresh copy of the tree. A hang counts as caught. Raises OutOfTime
    when the budget ends while it runs."""
    with lock:
        copy = Checkout(commit, parent)
    try:
        target = Path(copy.root) / path
        target.write_text(undo(target.read_text(), *hunk))
        return run_tests(copy.root, files)[0] is None
    except Hang:
        return False
    finally:
        with lock:
            copy.close()


def added_files(old, new):
    """{path: lines} of the Python scripts that `new` adds to `old`. The patch reader skips added files (nothing existing was edited), so
    this reads them whole: a new script is one hunk, the whole file, and undoing it leaves an empty file. Any other added file (an image,
    a font) is not read."""
    out = {}
    for path in git("diff", "--name-only", "--no-renames", "--diff-filter=A", old, new).splitlines():
        try:
            if python_by_path_or_shebang(new, path):
                out[path] = git("show", "%s:%s" % (new, path)).splitlines()
        except RuntimeError:
            continue
    return out


def code_hunks(merge_base, head):
    """(hunks, new): the hunks of the pull request that change what a non-test Python script does, as (path, (removed, added, start,
    count)), and the paths of the scripts it adds. A script the pull request adds counts as one hunk, the whole file: a new script that no
    test depends on is as untested as a changed line."""
    patch = git("diff", "-U0", "--no-renames", "--no-color", merge_base, head)
    after = {}
    out = []
    new = set()
    for path, lines in added_files(merge_base, head).items():
        if is_test_file(path) or not lines:
            continue
        after[path] = "".join(line + "\n" for line in lines)
        if shape(after[path], path) != shape("", path):
            out.append((path, ([], lines, 1, len(lines))))
            new.add(path)
    after_shape = {}
    for path, removed, added, start, count in hunks(patch):
        if not path or is_test_file(path):
            continue
        try:
            after.setdefault(path, git("show", "%s:%s" % (head, path)))
        except RuntimeError:
            continue  # the file is gone at HEAD
        if not is_python(path, after[path]):
            continue
        if path not in after_shape:
            after_shape[path] = shape(after[path], path)
        hunk = (removed, added, start, count)
        if differs(shape(undo(after[path], *hunk), path), after_shape[path]):
            out.append((path, hunk))
    return out, new


def declarations(merge_base, head):
    """[(script, reason, commit)] from every `Untested-change: <script>: <why>` line in the messages of the pull request's own commits
    (first parents only: a main merged in brings no declarations)."""
    found = []
    for entry in git("log", "--first-parent", "--format=%H%x01%B%x00", merge_base + ".." + head).split("\0"):
        commit, _, message = entry.strip().partition("\x01")
        for m in re.finditer(r"^" + TRAILER + r":\s*(\S+?):\s*(\S.*)$", message, re.MULTILINE | re.IGNORECASE):
            found.append((m.group(1), m.group(2).strip(), commit))
    return found


def declared_reason(path, hunk, found, merge_base):
    """The reasons that excuse this hunk: from declarations naming the script, in a commit whose own change already holds the same hunk.
    A later change to the script is a different hunk and needs its own declaration."""
    removed, added = hunk[0], hunk[1]
    reasons = []
    for script, why, commit in found:
        if path == script or path.endswith("/" + script):
            seen = [(r, a) for p, r, a, _start, _count in hunks(git("diff", "-U0", "--no-renames", "--no-color", merge_base, commit)) if p == path]
            seen += [([], lines) for new, lines in added_files(merge_base, commit).items() if new == path]
            if (removed, added) in seen:
                reasons.append(why)
    return "; ".join(reasons)


def where(start, count):
    return "after line %d" % start if count == 0 else "line %d" % start if count == 1 else "lines %d-%d" % (start, start + count - 1)


def not_checked(path, hunk):
    return "NOT CHECKED %s %s: time budget (%d s) ran out before this change was checked" % (path, where(hunk[2], hunk[3]), BUDGET)


def say(line, counter=None, path=None, reason=None):
    """Print one verdict line and count it, with the script's path (and for NOT CHECKED the reason), for the run's record."""
    if counter:
        STATS[counter] += 1
        if counter == "not_checked":
            STATS["not_checked_paths"].append({"path": path, "reason": reason})
        elif path not in STATS[counter + "_paths"]:
            STATS[counter + "_paths"].append(path)
    print(line)


def stop_on_term(signum, frame):
    raise SystemExit(128 + signum)  # unwinds main(): the test runs in flight are killed and the scratch worktrees removed


def log_path():
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "check-untested-hunks", "log.jsonl")


def log_run(outcome, code, **extra):
    """Append one JSON line for this run (design principle 14). A log that cannot be written never changes the verdict."""
    record = {"ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "script": "check-untested-hunks.py",
              "action": "check", "outcome": outcome, "exit": code, "duration_ms": round((time.monotonic() - STARTED) * 1000),
              "range": STATS["range"], **{k: STATS[k] for k in ("hunks", "scripts", "fail", "not_checked", "declared",
                                                            "fail_paths", "not_checked_paths", "declared_paths")}, **extra}
    line = json.dumps(record, sort_keys=True)
    try:
        path = log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass  # the log is a record, not a dependency of the verdict
    if os.environ.get("GITHUB_STEP_SUMMARY"):  # the run's page on GitHub: the CI runner and its log file are thrown away
        try:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write("check-untested-hunks record:\n\n```json\n" + line + "\n```\n")
        except Exception:
            pass


def report_untested(path, hunk, files, found, merge_base, new):
    """Print the verdict for a hunk no test depends on: DECLARED when a commit's message excuses it, else FAIL."""
    removed, added, start, count = hunk
    reason = declared_reason(path, (removed, added), found, merge_base)
    if reason:
        say("DECLARED untested change: %s %s: %s" % (path, where(start, count), reason), "declared", path)
        return
    declare = "  %s: %s: <why no test can see it, in one line>" % (TRAILER, path)
    if new and not files:
        say("FAIL untested change: %s is a new script and no test file names it.\n"
            "  Add a test that depends on it (a test_*.py file that names `%s` and fails when the script is emptied), or, if no test can\n"
            "  see it, add a line to a commit message of the pull request:\n%s" % (path, script_name(path), declare), "fail", path)
        return
    say("FAIL untested change: %s changes at %s and every test that names it still passes with that change undone.\n"
        "    now:    %s\n    before: %s\n"
        "  Add a test that fails when this change is undone (tests that name it: %s); a later commit may add it.\n"
        "  If no test can see it (a refactor), add a line to a commit message of the pull request:\n%s"
        % (path, where(start, count), (added[0].strip() if added else "(nothing: lines were removed)")[:100],
           (removed[0].strip() if removed else "(nothing: lines were added)")[:100], ", ".join(files), declare), "fail", path)

JUDGED_NOT = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try,
              ast.Match, ast.Pass, ast.Global, ast.Nonlocal)
if hasattr(ast, "TryStar"):
    JUDGED_NOT += (ast.TryStar,)

# What goes into the copy of the script: it records each line the first time it runs, straight to a file (O_APPEND, one small write), so a
# script that execs or calls os._exit loses nothing and the processes of one test run all add to the one file.
TRACER = """import os as _reach_os, sys as _reach_sys, threading as _reach_threading
_reach_file, _reach_fd, _reach_seen = __file__, _reach_os.open(%r, _reach_os.O_WRONLY | _reach_os.O_APPEND | _reach_os.O_CREAT), set()
def _reach_trace(frame, event, arg):
    if frame.f_code.co_filename != _reach_file: return None
    if event == "line" and frame.f_lineno not in _reach_seen: _reach_seen.add(frame.f_lineno); _reach_os.write(_reach_fd, b"%%d\\n" %% frame.f_lineno)
    return _reach_trace
_reach_sys.settrace(_reach_trace); _reach_threading.settrace(_reach_trace); _reach_sys._getframe().f_trace = _reach_trace
"""


def instrument(text, out):
    """(text with the tracer inserted, the 1-based line it starts on, how many lines it is), or None when the text does not parse. It goes
    before the first statement that is not a docstring or a `from __future__` import."""
    try:
        body = ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    i = 0
    while i < len(body) and ((isinstance(body[i], ast.Expr) and isinstance(body[i].value, ast.Constant) and isinstance(body[i].value.value, str))
                             or (isinstance(body[i], ast.ImportFrom) and body[i].module == "__future__")):
        i += 1
    lines = text.splitlines(keepends=True)
    at = (min([body[i].lineno] + [d.lineno for d in getattr(body[i], "decorator_list", [])]) if i < len(body) else len(lines) + 1)
    tracer = TRACER % out
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines[at - 1:at - 1] = [tracer]
    return "".join(lines), at, tracer.count("\n")


def type_checking(test):
    """Whether an `if` test is `TYPE_CHECKING` or `typing.TYPE_CHECKING`: its body is for type checkers and never runs."""
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def judged_lines(text, added):
    """{first line: (first, last)} of the leaf statements of `text` that start on a line in `added` (a set of line numbers)."""
    out = {}
    tree = ast.parse(text)
    on_error_path = {id(inner) for handler in ast.walk(tree) if isinstance(handler, ast.ExceptHandler) for inner in ast.walk(handler)}
    on_error_path |= {id(inner) for guard in ast.walk(tree) if isinstance(guard, ast.If) and type_checking(guard.test) for stmt in guard.body for inner in ast.walk(stmt)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt) or isinstance(node, JUDGED_NOT) or node.lineno not in added:
            continue
        if isinstance(node, ast.Raise) or id(node) in on_error_path:
            continue  # an error path: it runs when something fails, and tests rarely make it (measured: five of seven judged pull requests had one); and `if TYPE_CHECKING:` bodies, which never run
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue  # it runs first, above the tracer, so no line of it is ever recorded
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and (isinstance(node.value.value, str) or node.value.value is Ellipsis):
            continue
        out[node.lineno] = (node.lineno, node.end_lineno or node.lineno)
    return out


def ran_lines(raw, at, size):
    """The lines of the original script that the tracer saw, from the recorded lines of the copy (the tracer's own lines left out)."""
    seen = set()
    for word in raw.split():
        n = int(word)
        if n >= at + size:  # the tracer starts at line `at`, so nothing before it is ever recorded
            seen.add(n - size)
    return seen


def reach(commit, path, files, parent, lock):
    """(unreached, ran, ok): the judged lines no test ran as {first line: (first, last)}, the number of lines seen, and the failing test file
    (None when the tests passed). Raises OutOfTime when the budget ends while it runs."""
    with lock:
        copy = Checkout(commit, parent)
    try:
        target = Path(copy.root) / path
        out = os.path.join(parent, "reach-%s.lines" % os.path.basename(copy.root))
        made = instrument(target.read_text(), out)
        if made is None:
            return None, 0, "the script does not parse"
        target.write_text(made[0])
        failed, _ran = run_tests(copy.root, files)
        raw = Path(out).read_text() if os.path.exists(out) else ""
        return ran_lines(raw, made[1], made[2]), len(raw.split()), failed
    finally:
        with lock:
            copy.close()


def report_unreached(path, hunk, missing, files, found, merge_base, strict):
    """The verdict for the added statements of one hunk that no test ran: DECLARED when a commit's message excuses the hunk, else FAIL (with
    --strict) or UNREACHED (a note: the run's exit stays 0). On GitHub each range is also an annotation on the pull request's changed line."""
    removed, added, start, count = hunk
    spans = sorted(missing.values())
    COUNTED["unreached"] += len(spans)
    where_text = ", ".join(where(a, b - a + 1) for a, b in spans[:6]) + (" and %d more" % (len(spans) - 6) if len(spans) > 6 else "")
    reason = declared_reason(path, (removed, added), found, merge_base)
    if reason:
        say("DECLARED unreached change: %s %s: %s" % (path, where_text, reason), "declared", path)
        return
    plural = len(spans) > 1
    body = ("%s %s %s added by this pull request, and no test that names the script ever runs %s (tests that name it: %s).\n"
            "  A test that passes with them deleted proves nothing about them. Make a test reach them: the step may be hidden behind an earlier one\n"
            "  that always answers first (a fake on PATH, a default that is always set), so take that one away in the test.\n"
            "  If no test can reach them (a defence for a state that cannot happen), add a line to a commit message of the pull request:\n"
            "  %s: %s: <why no test can reach it, in one line>"
            % (path, where_text, "are" if plural else "is", "them" if plural else "it", ", ".join(files), TRAILER, path))
    if os.environ.get("GITHUB_ACTIONS"):
        for a, b in spans:
            print("::%s file=%s,line=%d,endLine=%d::%s" % ("error" if strict else "warning", path, a, b,
                                                           "added, and no test that names this script runs it (check-untested-hunks --reached)"))
    if strict:
        say("FAIL unreached change: " + body, "fail", path)
    else:
        UNREACHED.append(path)
        say("UNREACHED change: " + body, None, path)


def reached_pass(head, merge_base, changed, new, found, strict):
    """The --reached pass over the pull request's changed code hunks. Returns the exit code."""
    global DEADLINE
    by_path = {}
    for path, hunk in changed:
        by_path.setdefault(path, []).append(hunk)
    STATS["hunks"], STATS["scripts"] = len(changed), len(by_path)
    print("check-untested-hunks --reached: %d changed code hunks in %d scripts, %s..%s" % (len(changed), len(by_path), merge_base[:8], head[:8]))
    lock = threading.Lock()
    jobs = []
    with tempfile.TemporaryDirectory(prefix="untested-hunks-") as parent, ThreadPoolExecutor(workers_for(parent, head)) as pool:
        try:
            for path, hunks_here in by_path.items():
                files = tests_for(head, path)
                if not files:
                    if path in new and strict:
                        report_untested(path, hunks_here[0], files, found, merge_base, True)
                    else:
                        say("NOT CHECKED %s: no test file names it" % path, "not_checked", path, "no test file names it")
                    continue
                if path.endswith(".tmpl"):
                    say("NOT CHECKED %s: a template (its line numbers are not the rendered script's)" % path, "not_checked", path, "a template")
                    continue
                jobs.append((path, hunks_here, files, pool.submit(reach, head, path, files, parent, lock)))
            for path, hunks_here, files, future in jobs:
                try:
                    ran, seen, failed = future.result()
                except OutOfTime:
                    for hunk in hunks_here:
                        say(not_checked(path, hunk), "not_checked", path, "time budget")
                    continue
                except Hang as hang:
                    say("NOT CHECKED %s: %s ran longer than %d s" % (path, hang, TIMEOUT), "not_checked", path, "a test ran too long")
                    continue
                except Exception as err:  # a script that cannot be copied or read: the pass is a note, so it never fails the job for one script
                    why = "it could not be run under the recorder (%s: %s)" % (type(err).__name__, str(err)[:120])
                    say("NOT CHECKED %s: %s" % (path, why), "not_checked", path, why)
                    continue
                if ran is None or failed or seen == 0:
                    why = failed if ran is None else "its tests fail in %s with the script recording its lines" % failed if failed else "no test ran a line of it (the full pass says whether a test depends on it)"
                    say("NOT CHECKED %s: %s" % (path, why), "not_checked", path, why)
                    continue
                text = git("show", "%s:%s" % (head, path))
                for hunk in hunks_here:
                    added = set(range(hunk[2], hunk[2] + hunk[3]))
                    judged = judged_lines(text, added)
                    COUNTED["judged"] += len(judged)
                    missing = {n: span for n, span in judged.items() if not any(line in ran for line in range(span[0], span[1] + 1))}
                    if missing:
                        report_unreached(path, hunk, missing, files, found, merge_base, strict)
        finally:
            DEADLINE = 0.0
            pool.shutdown(wait=True, cancel_futures=True)
    code = 1 if STATS["fail"] else 0
    print("check-untested-hunks --reached: %d added statements judged, %d never run by a test of their script (%d scripts not checked)"
          % (COUNTED["judged"], COUNTED["unreached"], STATS["not_checked"]))
    log_run("failed" if code else "ok", code, mode="reached", strict=strict, judged=COUNTED["judged"], unreached_statements=COUNTED["unreached"], unreached=len(UNREACHED),
            unreached_paths=sorted(set(UNREACHED)))
    return code


def main(argv):
    global DEADLINE
    reached = "--reached" in argv
    strict = "--strict" in argv
    argv = [a for a in argv if a not in ("--reached", "--strict")]
    if len(argv) != 3 or (strict and not reached):
        print("usage: check-untested-hunks.py [--reached [--strict]] BASE HEAD", file=sys.stderr)
        log_run("refused", 2, reason="usage")
        return 2
    STATS["range"] = "%s..%s" % (argv[1], argv[2])
    try:
        head = git("rev-parse", "--verify", "--quiet", argv[2] + "^{commit}").strip()
        merge_base = git("merge-base", argv[1], head).strip()
        changed, new = code_hunks(merge_base, head)
        found = declarations(merge_base, head)
    except RuntimeError as err:
        print("check-untested-hunks: cannot read %s..%s (%s); fetch the full history (fetch-depth: 0)" % (argv[1], argv[2], err), file=sys.stderr)
        log_run("refused", 2, reason="range does not resolve")
        return 2
    DEADLINE = time.monotonic() + BUDGET
    signal.signal(signal.SIGTERM, stop_on_term)
    if reached:
        return reached_pass(head, merge_base, changed, new, found, strict)
    by_path = {}
    for path, hunk in changed:
        by_path.setdefault(path, []).append(hunk)
    STATS["hunks"], STATS["scripts"] = len(changed), len(by_path)
    print("check-untested-hunks: %d changed code hunks in %d scripts, %s..%s" % (len(changed), len(by_path), merge_base[:8], head[:8]))
    lock = threading.Lock()
    jobs = []
    with tempfile.TemporaryDirectory(prefix="untested-hunks-") as parent, ThreadPoolExecutor(workers_for(parent, head)) as pool:
        try:
            for path, found_hunks in by_path.items():
                files = tests_for(head, path)
                if not files:
                    if path in new:
                        report_untested(path, found_hunks[0], files, found, merge_base, True)
                    else:
                        say("NOT CHECKED %s: no test file names it" % path, "not_checked", path, "no test file names it")
                    continue
                try:
                    failed_file, ran = baseline(head, parent, lock, files)
                except Hang as hang:
                    reason = "%s ran longer than %d s before anything was undone" % (hang, TIMEOUT)
                    say("NOT CHECKED %s: %s" % (path, reason), "not_checked", path, reason)
                    continue
                except OutOfTime:
                    for hunk in found_hunks:
                        say(not_checked(path, hunk), "not_checked", path, "time budget")
                    continue
                if failed_file or ran == 0:
                    state = "fail in " + failed_file if failed_file else "all skip"
                    reason = "its tests %s before anything was undone (%s)" % (state, ", ".join(files))
                    say("NOT CHECKED %s: %s" % (path, reason), "not_checked", path, reason)
                    continue
                for hunk in found_hunks:
                    jobs.append((path, hunk, files, pool.submit(survives, head, path, hunk, files, parent, lock)))
            for path, hunk, files, future in jobs:
                try:
                    survived = future.result()
                except OutOfTime:
                    say(not_checked(path, hunk), "not_checked", path, "time budget")
                    continue
                if survived:
                    report_untested(path, hunk, files, found, merge_base, False)
        finally:
            # Stop (SIGTERM, a crash, or the end): every run still going is killed at its next check, POLL seconds at most; queued hunks are cancelled.
            DEADLINE = 0.0
            pool.shutdown(wait=True, cancel_futures=True)
    code = 1 if STATS["fail"] else 0
    log_run("failed" if code else "ok", code)
    return code


def run(argv):
    """main(), with the run recorded however it ends: a SIGTERM or a crash writes an error record before it goes on."""
    try:
        return main(argv)
    except SystemExit as stop:
        log_run("error", stop.code, reason="stopped by signal" if isinstance(stop.code, int) and stop.code > 128 else "exit")
        raise
    except BaseException as err:
        log_run("error", 1, reason=type(err).__name__)
        raise


if __name__ == "__main__":
    sys.exit(run(sys.argv))

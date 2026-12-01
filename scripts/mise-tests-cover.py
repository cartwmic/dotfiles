#!/usr/bin/env python3
"""Check that the macOS pool step in .github/workflows/ci.yml runs every test of its suites exactly once.

The pool lists its commands by file (-p) and by class (-k) so they can run at once. A test file or class added later that no command
names would silently not run on macOS. This loads (does not run) every test id of each suite the pool covers, and every id each pool
command selects, and fails on an id that no command selects (other than the ones run alone in a later step) or that two select.
"""
import contextlib
import io
import shlex
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ALONE = ("test_no_focus_steal.",)  # run alone after the pool (they read the one frontmost app)
ALONE_STEP = "-s tests/agent-browser -p test_no_focus_steal.py"  # the arguments of the unittest discover line that runs it alone
# The suites the macOS job runs. A suite whose every pool line is deleted would otherwise drop out of this check too.
SUITES = ("tests/agent-browser", "tests/agent-docker", "tests/agent-events", "tests/agent-scratch", "tests/hub", "tests/instances",
          "tests/launchd-reload", "tests/mise", "tests/pnpm-store", "tests/profiles", "tests/spotlight-workshop", "tests/t3-hub",
          "tests/work-mac-instances")


def pool_commands():
    ci = (REPO / ".github/workflows/ci.yml").read_text()
    blk = ci[ci.index("scripts/mise-tests-par.py <<'EOF'"):]
    blk = blk[:blk.index("          EOF\n")]
    return [shlex.split(l.strip()) for l in blk.splitlines()[1:] if l.strip()]


def ids(start, pattern="test*.py", ks=()):
    loader = unittest.TestLoader()
    if ks:
        loader.testNamePatterns = ["*%s*" % k for k in ks]
    out = []

    def walk(s):
        for t in s:
            walk(t) if isinstance(t, unittest.TestSuite) else out.append(t.id())
    with contextlib.redirect_stderr(io.StringIO()):
        walk(loader.discover(start, pattern=pattern, top_level_dir=start))
    sys.path[:] = [p for p in sys.path if p != start]
    for m in [m for m in sys.modules if m.startswith("test")]:
        del sys.modules[m]
    return out


def main():
    cmds = pool_commands()
    dirs = sorted(set(SUITES) | {a[a.index("-s") + 1] for a in cmds})
    bad = 0
    ci = (REPO / ".github/workflows/ci.yml").read_text()
    pool = ci[ci.index("scripts/mise-tests-par.py <<'EOF'"):]
    outside = ci.replace(pool[:pool.index("          EOF\n")], "")
    if not any("unittest discover" in l and ALONE_STEP in l and not l.lstrip().startswith("#") for l in outside.splitlines()):
        print("NOT RUN: the step that runs test_no_focus_steal.py alone after the pool is missing")
        bad += 1
    for d in dirs:
        start = str(REPO / d)
        want = [i for i in ids(start) if not i.startswith(ALONE)]
        got = []
        for a in cmds:
            if a[a.index("-s") + 1] == d:
                got += ids(start, a[a.index("-p") + 1] if "-p" in a else "test*.py", [a[i + 1] for i, x in enumerate(a) if x == "-k"])
        missing = sorted(set(want) - set(got))
        twice = sorted({i for i in got if got.count(i) > 1})
        for i in missing:
            print("NOT RUN by any pool command: %s %s" % (d, i))
        for i in twice:
            print("RUN TWICE by the pool: %s %s" % (d, i))
        bad += len(missing) + len(twice)
        print("%s: %d tests, every one in the pool once" % (d, len(want)) if not (missing or twice) else "%s: %d problems" % (d, len(missing) + len(twice)))
    sys.exit(1 if bad else 0)


main()

#!/usr/bin/env python3
"""`python3 -m unittest discover` for the macOS pool, less the test classes the Linux `tests` job already runs with the same result.

usage: scripts/unittest-except.py LIST discover -s DIR [-p PATTERN] [-k NAME]... [-v]
LIST is tests/macos-linux-covered.txt: one `<suite dir> <module.Class>` per line, # comments. A class is listed only when its suite runs in
scripts/ci-linux.sh, it passes there, every frozen mutant it kills on macOS the Linux job kills too, and it does not depend on the host OS
(it renders with injected chezmoi data, not with the machine's own OS). Those classes do not run here; everything else runs as unittest would
run it, and the exit code is unittest's. scripts/mise-tests-cover.py counts a listed class as run and fails on a stale or wrongly placed line.
The way back: set MISE_TESTS_EXCEPT to an empty value in ci.yml's pool step (scripts/mise-tests-par.py then runs the plain discover lines).
"""
import sys
import unittest
from pathlib import Path


def listed(path):
    """{suite dir: {module.Class}} from LIST."""
    out = {}
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            suite, cls = line.split()
            out.setdefault(suite.rstrip("/"), set()).add(cls)
    return out


def main():
    lst, args = sys.argv[1], sys.argv[2:]
    if not args or args[0] != "discover" or "-s" not in args:
        sys.exit("usage: unittest-except.py LIST discover -s DIR [-p PATTERN] [-k NAME]... [-v]")
    start = args[args.index("-s") + 1].rstrip("/")
    pattern = args[args.index("-p") + 1] if "-p" in args else "test*.py"
    ks = [args[i + 1] for i, a in enumerate(args) if a == "-k"]
    drop = listed(lst).get(start, set())
    loader = unittest.TestLoader()
    if ks:
        loader.testNamePatterns = ["*%s*" % k for k in ks]   # what unittest's -k does
    left, gone = unittest.TestSuite(), []

    def walk(s):
        for t in s:
            if isinstance(t, unittest.TestSuite):
                walk(t)
            elif t.id().rsplit(".", 1)[0] in drop:
                gone.append(t.id())
            else:
                left.addTest(t)
    walk(loader.discover(start, pattern=pattern, top_level_dir=start))
    print("unittest-except: %d tests of %s run in the Linux tests job instead (%s)" % (len(gone), start, lst), file=sys.stderr)
    if not left.countTestCases() and gone:
        sys.exit(0)
    r = unittest.TextTestRunner(verbosity=2 if "-v" in args else 1).run(left)
    sys.exit(0 if r.wasSuccessful() and r.testsRun else 1)   # unittest itself fails a run of no tests (exit 5)


main()

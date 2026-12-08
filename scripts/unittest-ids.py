#!/usr/bin/env python3
"""unittest-ids.py ARGS...: `python3 -m unittest ARGS...` that also writes the test ids it discovered and ran into $CI_IDS_DIR (see scripts/ci_ids.py).

Same arguments, same output (`-v` lines, `Ran N tests`, `FAILED (...)`, skip reasons) and same exit code as `python3 -m unittest`: the guards and parsers that read
those (ci-par.py's counts(), ci-main-status, mise-tests-cover.py) see no difference. Without CI_IDS_DIR it is plain unittest.
"""
import os
import sys
import unittest

sys.path[0] = os.path.dirname(os.path.abspath(__file__))
import ci_ids  # noqa: E402

REPO = os.path.dirname(sys.path[0])


def unit_of(argv, cwd):
    """The suite folder of a command, relative to the repo: the `-s` folder of `discover`, else the working directory (kgate's parts name ids and run in their folder)."""
    base = os.path.relpath(cwd, REPO)
    if "-s" in argv and argv.index("-s") + 1 < len(argv):
        return os.path.normpath(os.path.join(base, argv[argv.index("-s") + 1]))
    return os.path.normpath(base)


def main():
    argv = sys.argv[1:]
    ids_dir = ci_ids.take_dir()   # before any test module is imported
    cwd = os.getcwd()
    sys.path[0] = cwd             # `python3 -m unittest` puts the working directory first
    sys.argv = ["python3 -m unittest"] + argv
    if not ids_dir:
        unittest.main(module=None, argv=sys.argv)
        return 0
    result, records = ci_ids.make_recorder()
    runner = type("Runner", (unittest.TextTestRunner,), {"resultclass": result})
    prog = ci_ids.Program(module=None, argv=sys.argv, testRunner=runner, exit=False)
    ci_ids.write(ids_dir, unit_of(argv, cwd), ["python3 -m unittest"] + argv, prog.discovered, records)
    return 0 if prog.result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())

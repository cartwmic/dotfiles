"""Run unittest with /proc hidden, as on a Mac, which has none: any open() or os.listdir() of a path under /proc fails.

    python3 tests/qmd/no_proc.py tests.qmd.test_refresh.SignalTest            (from the repo root)
    python3 tests/qmd/no_proc.py discover -s <folder> -p <test file>          (a copy of a test file somewhere else)

It only keeps the test code off /proc: ps and the shell still read it on Linux, as they would not on a Mac.
"""
import builtins
import os
import sys
import unittest

_real_open, _real_listdir = builtins.open, os.listdir


def _no_proc(path):
    if isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path).startswith("/proc"):
        raise FileNotFoundError(2, "no /proc on this platform", os.fsdecode(path))


def _open(path, *a, **k):
    _no_proc(path)
    return _real_open(path, *a, **k)


def _listdir(path="."):
    _no_proc(path)
    return _real_listdir(path)


if __name__ == "__main__":
    builtins.open, os.listdir = _open, _listdir
    sys.path.insert(0, os.getcwd())
    unittest.main(module=None, argv=["no_proc"] + sys.argv[1:])

"""Two hooks a test switches on with environment variables, for the Python processes it starts (put this folder first on PYTHONPATH).

FAKE_MONOTONIC=<file>: time.monotonic() returns the number in that file (the real clock while the file is missing or empty). run-and-wake takes the
length of a job from time.monotonic(), so a test sets the clock to 1000 before the job starts and to 1002 before it ends, and the job "ran for 2 s"
with no waiting.

FAKE_SLEEPING=<file>: time.sleep() creates that file the first time it is called. A polling loop (run-and-wake --wait checks once a second) is
then seen to have started, and a test waits for the file instead of for time.
"""
import os
import time

_clock = os.environ.get("FAKE_MONOTONIC")
if _clock:
    _real = time.monotonic

    def _monotonic():
        try:
            with open(_clock) as f:
                return float(f.read())
        except (OSError, ValueError):
            return _real()

    time.monotonic = _monotonic

_mark = os.environ.get("FAKE_SLEEPING")
if _mark:
    _sleep = time.sleep

    def _sleeping(seconds):
        open(_mark, "a").close()
        _sleep(seconds)

    time.sleep = _sleeping

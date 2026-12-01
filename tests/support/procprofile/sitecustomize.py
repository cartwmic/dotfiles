"""Diag only: log every process a test starts. Loaded through PYTHONPATH in each unittest process of the pool.
One JSON line per Popen in $PROC_PROFILE_DIR/<pid>.jsonl: test id, argv[0] basename, first arg, wall, and the cpu of the
children it waited for (rusage delta around wait, so a process's own children count to it)."""
import json
import os
import resource
import subprocess
import time
import unittest

DIR = os.environ.get("PROC_PROFILE_DIR")
CURRENT = ["(no test)"]

if DIR:
    os.makedirs(DIR, exist_ok=True)
    # a process started while a test runs inherits PROC_PROFILE_IN_TEST, so its records are nested (already in that test's cpu);
    # the pool runner and setUpClass are outside any test, so the unittest processes they start are not
    NESTED = "PROC_PROFILE_IN_TEST" in os.environ
    _out = open(os.path.join(DIR, "%d.jsonl" % os.getpid()), "a", buffering=1)
    _run = unittest.TestCase.run

    def run(self, result=None):
        CURRENT[0] = self.id()
        os.environ["PROC_PROFILE_IN_TEST"] = "1"
        t0, s0, c0 = time.monotonic(), resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
        try:
            return _run(self, result)
        finally:
            s1, c1 = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
            _out.write(json.dumps({"kind": "test", "nested": NESTED, "test": self.id(), "wall": round(time.monotonic() - t0, 4),
                                   "self_cpu": round((s1.ru_utime - s0.ru_utime) + (s1.ru_stime - s0.ru_stime), 4),
                                   "child_cpu": round((c1.ru_utime - c0.ru_utime) + (c1.ru_stime - c0.ru_stime), 4)}) + "\n")
            CURRENT[0] = "(no test)"
            os.environ.pop("PROC_PROFILE_IN_TEST", None)

    unittest.TestCase.run = run

    _init, _wait = subprocess.Popen.__init__, subprocess.Popen.wait

    def init(self, args, *a, **k):
        self._prof = (time.monotonic(), CURRENT[0], args)
        return _init(self, args, *a, **k)

    def wait(self, timeout=None):
        r0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        rc = _wait(self, timeout)
        p = getattr(self, "_prof", None)
        if p is not None and self.returncode is not None:
            self._prof = None
            r1 = resource.getrusage(resource.RUSAGE_CHILDREN)
            args = p[2]
            argv = [args] if isinstance(args, (str, bytes)) else list(args)
            argv = [a.decode() if isinstance(a, bytes) else str(a) for a in argv]
            first = os.path.basename(argv[0].split()[0]) if argv and argv[0] else "?"
            _out.write(json.dumps({"nested": NESTED, "test": p[1], "cmd": first, "arg": (argv[1] if len(argv) > 1 else "")[:60],
                                   "wall": round(time.monotonic() - p[0], 4),
                                   "cpu": round((r1.ru_utime - r0.ru_utime) + (r1.ru_stime - r0.ru_stime), 4)}) + "\n")
        return rc

    subprocess.Popen.__init__ = init
    subprocess.Popen.wait = wait

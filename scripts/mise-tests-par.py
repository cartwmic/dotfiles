#!/usr/bin/env python3
"""Run the macOS suites of job `mise-tests` at once, one unittest process per command line on stdin, MISE_TESTS_JOBS at a time (default: the CPUs; most of these tests wait, so the job sets more).

usage: scripts/mise-tests-par.py < commands.txt      one shell command per line, slowest first (a worker takes the next line when it is free)
Prints each command's whole output as one group when it ends, then a table (seconds, exit code). Repeats unittest failures after the table. Exits 1 if any command exited non-zero.
Each suite already keeps its state in its own scratch HOME or temp dir, so the suites do not share anything on disk.
"""
import concurrent.futures as cf
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time


TIME = shutil.which("time") if os.path.exists("/usr/bin/time") else None
STDLIB_MODULES = (
    "argparse", "calendar", "concurrent.futures", "contextlib", "copy", "csv", "dataclasses", "datetime",
    "difflib", "email", "enum", "fnmatch", "functools", "glob", "gzip", "hashlib", "http.client",
    "http.server", "importlib.machinery", "importlib.util", "inspect", "io", "json", "logging", "math",
    "os", "pathlib", "pprint", "queue", "random", "re", "secrets", "select", "shlex", "shutil", "signal",
    "socket", "sqlite3", "ssl", "stat", "string", "struct", "subprocess", "tarfile", "tempfile",
    "textwrap", "threading", "time", "tomllib", "typing", "unittest", "unittest.mock", "urllib.error",
    "urllib.parse", "urllib.request", "uuid", "xml.etree.ElementTree", "zipfile",
)


def _warm_stdlib_pycache(folder):
    """Compile common stdlib modules into `folder` once so child python3 processes read warm .pyc files without writing into the checkout."""
    r = subprocess.run(
        [sys.executable, "-I", "-S", "-X", "pycache_prefix=" + folder, "-c",
         "import importlib, sys\nfor m in sys.argv[1:]: importlib.import_module(m)\n", *STDLIB_MODULES],
        cwd=folder, capture_output=True, text=True, timeout=60,
    )
    return r.returncode == 0


def run(cmd, env=None):
    """Returns (command, exit code, seconds, output, CPU seconds or None). /usr/bin/time -p adds its real, user and sys lines at the end
    of the output; all three are cut, so a command's group holds only what the command printed."""
    t = time.time()
    argv = [TIME, "-p", "sh", "-c", cmd] if TIME else cmd
    p = subprocess.run(argv, shell=not TIME, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", env=env)
    out, cpu = p.stdout, None
    m = re.search(r"^(?:real [\d.]+\n)?user ([\d.]+)\nsys ([\d.]+)\n\Z", out, re.M)
    if m:
        cpu = float(m.group(1)) + float(m.group(2))
        out = out[:m.start()]
    return cmd, p.returncode, time.time() - t, out, cpu


def main():
    cmds = [line.strip() for line in sys.stdin if line.strip()]
    jobs = int(os.environ.get("MISE_TESTS_JOBS") or os.cpu_count() or 2)
    env = dict(os.environ)
    owned = []
    try:
        if not env.get("DOTFILES_TEST_SOURCE_DIR"):
            source_dir = tempfile.mkdtemp(prefix="mise-tests-source-")
            owned.append(source_dir)
            env["DOTFILES_TEST_SOURCE_DIR"] = source_dir
        if len(cmds) >= 4 and not env.get("PYTHONPYCACHEPREFIX"):
            pycache_dir = tempfile.mkdtemp(prefix="mise-tests-pycache-")
            owned.append(pycache_dir)
            if _warm_stdlib_pycache(pycache_dir):
                env["PYTHONPYCACHEPREFIX"] = pycache_dir
                env["PYTHONDONTWRITEBYTECODE"] = "1"
        t0 = time.time()
        rows = []
        failures = []
        with cf.ThreadPoolExecutor(jobs) as ex:
            futs = [ex.submit(run, c, env) for c in cmds]
            for f in cf.as_completed(futs):
                cmd, rc, secs, out, cpu = f.result()
                print("::group::%s (exit %d, %.0f s, cpu %s s)" % (cmd, rc, secs, "?" if cpu is None else "%.0f" % cpu))
                print(out, end="" if out.endswith("\n") else "\n")
                print("::endgroup::", flush=True)
                rows.append((secs, rc, cmd, cpu))
                # Later passing suites can push an early traceback out of the visible log tail.
                if rc:
                    report = re.search(r"^(?:FAIL|ERROR): ", out, re.M)
                    if report:
                        failures.append((cmd, out[report.start():]))
        total = sum(r[3] or 0 for r in rows)
        print("--- %d commands, %d at a time, %.0f s wall, %.0f cpu-s" % (len(cmds), jobs, time.time() - t0, total))
        for secs, rc, cmd, cpu in sorted(rows, reverse=True):
            print("%6.0f s  cpu %5s  exit %d  %s" % (secs, "?" if cpu is None else "%.0f" % cpu, rc, cmd))
        for cmd, report in failures:
            print(f"Failed tests from {cmd}\n{report}")
        sys.exit(1 if any(r[1] for r in rows) else 0)
    finally:
        for d in owned:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()

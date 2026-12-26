"""Shared process cleanup for tests/qmd (both refresh and scheduled-refresh suites)."""
import os
import signal
import subprocess
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "support"))
import procscan  # noqa: E402


def cleanup_procs(clock, procs, root, fake_dir, extra_pid_files=()):
    """Resume/close the virtual clock and stop every child or detached descendant from one test env."""
    clock.resume()
    for p in procs:
        if p.poll() is None:
            p.kill()
    for pid in procscan.with_environment("FAKE=%s" % fake_dir):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for pid_file in extra_pid_files:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
            except (ProcessLookupError, ValueError, OSError):
                pass
    procscan.kill_matching(str(root))
    for p in procs:
        for stream in (p.stdout, p.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=5)
    clock.close()

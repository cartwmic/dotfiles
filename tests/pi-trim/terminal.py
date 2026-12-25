"""Measure Pi startup through the terminal, up to its own timing report."""
import os
import pty
import subprocess
import sys
import time

master, slave = pty.openpty()
start = time.monotonic()
with subprocess.Popen([*sys.argv[1:], "--no-session"], stdin=slave, stdout=slave, stderr=slave,
                      env=dict(os.environ, PI_TIMING="1", TERM="xterm-256color")) as pi:
    os.close(slave)
    try:
        output = bytearray()
        while b"--- Startup Timings: extensions ---" not in output or output.count(b"TOTAL:") < 2:
            chunk = os.read(master, 65536)
            if not chunk:
                raise RuntimeError("Pi exited before reporting startup")
            output.extend(chunk)
        print(round(1000 * (time.monotonic() - start)))
    finally:
        os.close(master)
        pi.terminate()

"""Time Pi until its terminal editor displays text, without sending a turn."""
import os
import pty
import subprocess
import sys
import time

master, slave = pty.openpty()
start = time.monotonic()
with subprocess.Popen([*sys.argv[1:], "--no-session"], stdin=slave, stdout=slave, stderr=slave,
                      env=dict(os.environ, TERM="xterm-256color")) as pi:
    os.close(slave)
    try:
        # Pi enables bracketed paste after entering raw mode. Wait until its
        # editor renders our input so terminal echo cannot fake readiness.
        for marker in (b"\x1b[?2004h", b"probe322"):
            output = bytearray()
            while marker not in output:
                chunk = os.read(master, 65536)
                if not chunk:
                    raise RuntimeError("Pi exited before showing its prompt")
                output.extend(chunk)
            if marker != b"probe322":
                os.write(master, b"probe322")
        print(round(1000 * (time.monotonic() - start)))
    finally:
        os.close(master)
        pi.terminate()

"""One message to the Coordinator thread, for the jobs that no thread started: t3-nightly and agent-host-sync. Standard library only; it runs on Python 3.9."""
import os
import re
import subprocess
from pathlib import Path

SEND_S = 30


def t3_send(thread, text):
    """None when T3 took the message, else why not."""
    try:
        done = subprocess.run(["t3", "thread", "send", thread, "-"], input=text, capture_output=True, text=True, errors="replace", timeout=SEND_S)
    except subprocess.TimeoutExpired:
        return "t3 thread did not answer in %d s" % SEND_S
    except OSError as error:
        return "t3 did not start: %s" % error.strerror
    if done.returncode == 0:
        return None
    said = (done.stderr or done.stdout).strip().splitlines() or ["no output"]
    return "t3 thread: exit %d: %s" % (done.returncode, said[-1][:200])


def send(home, text):
    """None when T3 took the message, else why not. T3 may name the full id of the thread; it is tried once with that."""
    thread = os.environ.get("AGENT_COORDINATOR_THREAD_ID", "").strip()
    try:
        thread = thread or (Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / "agent-ops/coordinator-thread-id").read_text().strip()
    except OSError:
        pass
    if not thread:
        return "no Coordinator thread id"
    text = text.rstrip("\n") + "\nJob: checks\nSeat: as " + thread
    why = t3_send(thread, text)
    other = re.search(r"Did you mean `([\w:.-]+)`\?", why or "")
    return t3_send(other.group(1), text) if other and other.group(1) != thread else why

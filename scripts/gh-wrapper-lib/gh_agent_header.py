"""The agent-written header of a GitHub comment, and how to tell that an agent is running. docs/gh-wrapper.md, The agent-written header.

The header is the text pr-thread-reply puts first: a note block that says for whom the agent writes, a blank line, then the comment. This is the one copy of its form
in this repository; what counts as a harness marker is in gh_policy.py. The gh wrapper's check (gh_comment_check.py) reads it, and so do the two tools that write closing notes.

    python3 gh_agent_header.py TEXT      print TEXT, under the header when an agent's marker is in the environment

The login in the header is the account gh is signed in with. It is read only when a header is needed, so without a marker nothing calls gh.
"""
import os
import re
import subprocess
import sys

from gh_policy import marked

HEADER = "> [!NOTE]\n> 🤖 Agent-assisted reply for @%s"
LOGIN_COMMAND = ("gh", "api", "user", "--jq", ".login")
_EOL = r"[ \t]*(?:\r?\n|\Z)"
_FORM = re.compile(r"> \[!NOTE\]" + _EOL + r"> 🤖 Agent-assisted reply for @[\w.-]+(?:\[bot\])?" + _EOL + _EOL, re.ASCII)


def starts_with_header(text):
    """True when the text starts with the header, for any login, and a blank line (or nothing) follows it."""
    return _FORM.match(text) is not None


def signed_in_login():
    done = subprocess.run(LOGIN_COMMAND, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    login = done.stdout.strip()
    if done.returncode != 0 or not login:
        raise RuntimeError("cannot read the signed-in login for the agent-written header: %s" % ((done.stderr.strip().splitlines() or ["gh printed no login"])[0]))
    return login


def note(text, environ=os.environ, login=signed_in_login):
    """The text to post: under the header when an agent runs this, as it is otherwise."""
    return "%s\n\n%s" % (HEADER % login(), text) if marked(environ) else text


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: gh_agent_header.py TEXT")
    try:
        print(note(sys.argv[1]))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        sys.exit("gh_agent_header: %s" % error)

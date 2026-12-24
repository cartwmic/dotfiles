#!/usr/bin/env python3
"""Browse-only guard hook CLI: the one adapter entry every harness wiring runs.

Usage: python3 -I browse_only_hook.py --harness claude|codex|cursor|pi|antigravity
stdin:  the harness's PreToolUse JSON ({"tool_name": ..., "tool_input": {...}}).

Refusal: the message on stderr, exit 2. Allow: exit 0, no output. Exit 2 means a refusal and
nothing else - the Claude and Antigravity adapters read exit 2 as "deny" - so no argparse here
(argparse exits 2 on bad usage and would deny every command): --harness is parsed by hand, any
value is accepted and logged as given, and every parse or runtime error - including a missing
or unreadable core - exits 0 (fail open) after writing one "error" line to the log.
A check that hangs is refused: after DEADLINE_S, by guard_deadline.py, which writes its own line to guard.jsonl.

Log: one JSON line per refusal or error, appended to
    ${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness/browse-only.log
    {"ts": UTC ISO, "harness", "tool", "rule", "fragment" (<=80 chars; for an error, the exception class name; for an
    allowed profile-count row, the whole fixed PROFILE_COUNT_COMMAND), "outcome": "refused"|"allowed"|"error"}
A tamper row also has "why": how the command reaches the file (the words are in check_files.py).
No command text is logged except the fixed profile-count constant, and no secret is logged. A log write that fails is ignored.

The decision core is browse_only.py beside this file (the one rule table), loaded by path (load), and check_files.py (what a
command does to the files of the checks); this file is the adapter: it reads stdin, supplies the read_text port, HOME and the
list check_files.json, and answers in exit codes. A list that cannot be read: check_files.py uses its own short one.
"""
import json
import os
import sys
import types
from datetime import datetime, timezone


CHECK = "browse-only check"
DEADLINE_S = 15  # the slowest honest run seen on a busy computer took 4.5 s


def load(name):
    """A module compiled from its file beside this one and run as a module of its own.

    Not `import browse_only`: the import system prefers a folder or an extension module of that name
    over the .py file, and an agent can write to this folder, so a planted browse_only/__init__.py
    or browse_only.*.so would replace the guard. No sys.path change and no compiled-copy lookup.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    with open(path, "rb") as f:
        source = f.read()
    module = types.ModuleType(name)
    module.__file__ = path
    sys.modules[name] = module
    exec(compile(source, path, "exec"), module.__dict__)
    return module


if __name__ == "__main__":  # before the core loads, so a slow load counts too
    try:
        load("guard_deadline").arm(CHECK, DEADLINE_S)
    except (OSError, SyntaxError):
        pass  # no limit of its own then; the limits around this hook still hold

try:
    browse_only = load("browse_only")
except Exception:
    browse_only = None
try:
    check_files = load("check_files")
except Exception:
    check_files = None

LOG_SUBDIR = "agent-harness"
LOG_NAME = "browse-only.log"
MAX_SCRIPT_BYTES = 2 * 1024 * 1024


def read_text(path):
    """The port the core uses to read a script file a command would run; None if unreadable."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(MAX_SCRIPT_BYTES)
    except (OSError, ValueError):
        return None


def real_path(path):
    """The port check_files.py uses to follow links; the path as it is when it cannot be a path."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return path


def protected(home):
    """The files of the checks, from check_files.json beside this file; the short built-in list when that is missing or not a list of paths."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "check_files.json"), encoding="utf-8") as f:
            entries = json.load(f)
    except (OSError, ValueError):
        entries = None
    if not isinstance(entries, list) or not all(isinstance(e, str) and e.strip("/*") for e in entries):
        entries = None
    return check_files.CheckFiles(home, entries, real_path)


def log_path(home):
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(home, ".local", "state")
    return os.path.join(base, LOG_SUBDIR, LOG_NAME)


def write_log(home, harness, tool, rule, fragment, outcome, limit=80, why=""):
    try:
        path = log_path(home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        line = json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "harness": harness,
            "tool": tool,
            "rule": rule,
            "fragment": (fragment or "")[:limit],
            "outcome": outcome,
            **({"why": why} if why else {}),
        })
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def harness_flag(argv):
    """--harness VALUE (or --harness=VALUE) from argv; None when absent. Never an error."""
    i = 0
    while i < len(argv):
        if argv[i] == "--harness" and i + 1 < len(argv):
            return argv[i + 1]
        if argv[i].startswith("--harness="):
            return argv[i].split("=", 1)[1]
        i += 1
    return None


def main(argv):
    harness = harness_flag(argv) or "unknown"
    home = os.environ.get("HOME") or os.path.expanduser("~")
    tool = ""
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
        tool_name = data.get("tool_name")
        tool_input = data.get("tool_input")
        tool = tool_name if isinstance(tool_name, str) else ""
        if browse_only is None:
            write_log(home, harness, tool, "error", "core unavailable", "error")
            return 0
        if browse_only.is_profile_count(tool_name, tool_input):
            command = browse_only.PROFILE_COUNT_COMMAND
            write_log(home, harness, tool, browse_only.PROFILE_COUNT_RULE, command, "allowed", limit=len(command))
            return 0
        if check_files is None:  # the other rules still hold
            write_log(home, harness, tool, "error", "check_files unavailable", "error")
        refusal = browse_only.decide(tool_name, tool_input, read_text, home, protected(home) if check_files else None)
    except Exception as error:
        write_log(home, harness, tool, "error", type(error).__name__, "error")  # the class name, never the message: it may hold command text
        return 0
    if refusal:
        rule, fragment, message, why = refusal
        write_log(home, harness, tool, rule, fragment, "refused", why=why)
        sys.stderr.write(message + "\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""plane_sync_gate: the `--scheduled` approval gate. A small stdlib reader that mirrors isScheduleEnabledInText in dot_t3/workflows/stewards.ts.

It reads ~/.config/agent-harness/schedule-approvals.yaml (PLANE_SYNC_APPROVALS names another file): the entry `  plane-sync:` at two-space indent, its `enabled:` and its
`hosts:` (inline `[a, b]` or `- a` lines; hostnames compared case-insensitively; none means any host). `enabled: false` or another host: disabled. A missing or
unreadable file, or one with no `plane-sync:` entry, is "unreadable": the caller fails closed.
"""
import os
import re
from pathlib import Path

KEY = "plane-sync"


class Unreadable(Exception):
    pass


def approvals_path():
    return Path(os.environ.get("PLANE_SYNC_APPROVALS") or Path.home() / ".config/agent-harness/schedule-approvals.yaml")


def hostname():
    return (os.environ.get("STEWARD_HOSTNAME") or os.uname().nodename).strip().lower()


def _unquote(text):
    return re.sub(r"^([\"'])(.*)\1$", r"\2", text.strip()).strip().lower()


def entry_hosts(entry):
    """None when the entry has no `hosts:` key, else the (possibly empty) list."""
    at = next((i for i, line in enumerate(entry) if re.match(r"^\s+hosts:", line)), None)
    if at is None:
        return None
    inline = re.match(r"^\s+hosts:\s*(.*?)\s*(?:#.*)?$", entry[at]).group(1)
    if inline.startswith("[") and inline.endswith("]"):
        return [h for h in (_unquote(x) for x in inline[1:-1].split(",")) if h]
    if inline != "":
        return []
    listed = []
    for line in entry[at + 1:]:
        item = re.match(r"^\s+-\s+(\S.*?)\s*(?:#.*)?$", line)
        if not item:
            break
        listed.append(_unquote(item.group(1)))
    return [h for h in listed if h]


def is_enabled(text, host=None, name=KEY):
    """True when the entry is enabled for the host. Raises Unreadable when the text has no such entry."""
    entry, found, inside = [], False, False
    for line in text.splitlines():
        header = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if header:
            if inside:
                break
            inside = header.group(1) == name
            found = found or inside
            continue
        if inside and re.match(r"^\S", line):
            break
        if inside:
            entry.append(line)
    if not found:
        raise Unreadable("no %s entry" % name)
    if not any(re.match(r"^\s+enabled:\s*true\s*$", line) for line in entry):
        return False
    hosts = entry_hosts(entry)
    return hosts is None or (host or hostname()).lower() in hosts


def check(path=None, host=None):
    """True when approved to run here. Raises Unreadable when the file cannot be read or has no entry."""
    try:
        text = Path(path or approvals_path()).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(type(exc).__name__)
    return is_enabled(text, host)

"""plane_sync_gate: the `--scheduled` approval gate. A small stdlib reader that mirrors scheduleApproval in dot_t3/workflows/stewards.ts.

It reads ~/.config/agent-harness/schedule-approvals.yaml (PLANE_SYNC_APPROVALS names another file): the entry `  plane-sync:` at two-space indent, its `enabled:` and its
`hosts:` (inline `[a, b]` or `- a` lines; hostnames compared case-insensitively; none means any host). `enabled: false` or another host: disabled. An entry that is
enabled for this host but has no `approved_by`, or an `approved_at` that is not a YYYY-MM-DD date, is disabled too (reason `approval-incomplete`). A missing or
unreadable file, or one with no `plane-sync:` entry, is "unreadable": the caller fails closed.

`approval()` and `check_reason()` return the reason as well: ok | host-mismatch | disabled | approval-incomplete (checked in that order). `is_enabled()` and `check()`
keep returning a bool.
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


def scalar(rest):
    """One YAML scalar: quoted is its inside; unquoted stops at a ` #` comment; `null` and `~` are empty."""
    rest = rest.strip()
    quoted = re.match(r"^([\"'])(.*?)\1\s*(?:#.*)?$", rest)
    if quoted:
        return quoted.group(2).strip()
    bare = re.sub(r"(^|\s)#.*$", "", rest).strip()
    return "" if bare in ("null", "~") else bare


def entry_scalar(entry, key):
    for line in entry:
        m = re.match(r"^\s+%s:(.*)$" % key, line)
        if m:
            return scalar(m.group(1))
    return ""


APPROVED_AT = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")


def approval(text, host=None, name=KEY):
    """(ok, reason) for the entry: ok | host-mismatch | disabled | approval-incomplete. Raises Unreadable when the text has no such entry."""
    entry, found, inside = [], False, False
    for line in text.splitlines():
        header = re.match(r"^  ([A-Za-z0-9_-]+):(?:\s+#.*|\s*)$", line)
        if header:
            if inside:
                break
            inside = header.group(1) == name
            found = found or inside
            continue
        if inside and re.match(r"^ {0,2}[^ \t#]", line):
            break
        if inside:
            entry.append(line)
    if not found:
        raise Unreadable("no %s entry" % name)
    hosts = entry_hosts(entry)
    if not (hosts is None or (host or hostname()).lower() in hosts):
        return False, "host-mismatch"
    if not any(re.match(r"^\s+enabled:\s*true\s*(?:#.*)?$", line) for line in entry):
        return False, "disabled"
    if entry_scalar(entry, "approved_by") == "" or not APPROVED_AT.match(entry_scalar(entry, "approved_at")):
        return False, "approval-incomplete"
    return True, "ok"


def is_enabled(text, host=None, name=KEY):
    """True when the entry is enabled for the host and fully approved. Raises Unreadable when the text has no such entry."""
    return approval(text, host, name)[0]


def check_reason(path=None, host=None):
    """(ok, reason) as approval() says. Raises Unreadable when the file cannot be read or has no entry."""
    try:
        text = Path(path or approvals_path()).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(type(exc).__name__)
    return approval(text, host)


def check(path=None, host=None):
    """True when approved to run here. Raises Unreadable when the file cannot be read or has no entry."""
    return check_reason(path, host)[0]

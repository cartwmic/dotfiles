#!/usr/bin/env python3
"""PreToolUse hook (personal profile only): Lock 3 on shartifacts publishing, and "Plane Pages are retired".

Registered in dot_claude/modify_settings.json.tmpl on `mcp__shartifacts__create_artifact`, `mcp__shartifacts__update_artifact`, `mcp__plane__page`, `Bash` and `Write|Edit|NotebookEdit`.
The rule itself (what a sign-off title is, the marker, the hash binding, `vouch verify`) is hooks/shartifact_vouch.py, shared with the publisher and the Stop rule.

  create_artifact   a sign-off-class, non-draft title needs the marker line plus a vouched file's exact bytes (see `shartifact-publish --sign-off`). `kind: file` is denied: a /media/ URL
                    carries no marker, so publish a markdown version.
  update_artifact   the stored artifact is fetched (a failed fetch denies). The effective title is the new one, else the stored one; the effective content is the call's own, else the stored one.
                    If the effective title is sign-off class and not draft, the effective content must pass the same check. An `edits` call on such an artifact is denied (edits cannot be
                    hash-checked: republish the full content). Calls that add no revision (archiving, `ids`, `share` alone) pass.
  Bash              a `curl` write (POST, PUT, PATCH, or a body flag) to /api/artifacts or /api/artifacts/<id> is refused: use `shartifact-publish` or the MCP tool. Comments, storage and /api/media are not touched. Not seen: a `python3`, `wget` or `node` script that POSTs there (a known limit, docs/gate-coverage.md).
  mcp__plane__page  only `list`, `retrieve` and `list_workitem_pages` pass (rule `plane-page-deny`): agents publish artifacts only on shartifacts, and Plane is Work Items & Boards only.
                    Existing pages are left alone.
  Write, Edit      a write to the kill-switch file ~/.config/agent-harness/disable-shartifact-vouch is refused (the switch is the operator's; the Bash side is in bash_rules.py).

Fail closed: a missing `vouch`, an unreadable file, a timeout, a failed fetch, a hash mismatch or a crash while reading one of the tools above denies (exit 2, reason on stderr).
A crash on any other Bash command passes. Kill switch (vouch rule only; `plane-page-deny` stays): the file ~/.config/agent-harness/disable-shartifact-vouch; every decision then logs `kill-switch`.
Every decision is one JSON line in ~/.local/state/agent-harness/guard.jsonl (AGENT_HARNESS_GUARD_LOG moves it): {ts, action allow|deny, rule shartifact-vouch|plane-page-deny, tool, cwd, matched, reason}. Never content.
Environment (the tests use these): the ones of shartifact_vouch.py, AGENT_HARNESS_GUARD_LOG.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import shartifact_vouch as sv  # noqa: E402

CREATE = "mcp__shartifacts__create_artifact"
UPDATE = "mcp__shartifacts__update_artifact"
PLANE_PAGE = "mcp__plane__page"
PLANE_READS = ("list", "retrieve", "list_workitem_pages")
PLANE_REASON = "agents publish artifacts only on shartifacts; Plane is Work Items & Boards only (the Plane Pages tool is read-only for agents)"
LOOKS_GUARDED = re.compile(r"\bcurl\b.*/api/artifacts", re.DOTALL)
ARTIFACT_PATH = re.compile(r"/api/artifacts(?:/([^/?#\s]+))?/?(?:[?#].*)?$")
WRITE_METHODS = {"POST", "PUT", "PATCH"}
LONG_BODY_FLAGS = ("--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii", "--json", "--form", "--form-string", "--upload-file")
BODY_SHORT = "dFT"  # curl short options whose value is a request body or an uploaded file
VALUE_SHORT = "AbcCDeEHKmoPQrtuUwxyYz"  # the other short options that take a value (their value is not a URL)
REVISION_FIELDS = ("title", "content", "edits", "kind", "files", "description", "icon", "tags", "capabilities")


class Deny(Exception):
    def __init__(self, message, rule="shartifact-vouch", matched=""):
        super().__init__(message)
        self.rule, self.matched = rule, matched


def log(action, rule, tool, cwd, matched, reason):
    path = Path(os.environ.get("AGENT_HARNESS_GUARD_LOG") or Path.home() / ".local/state/agent-harness/guard.jsonl")
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "action": action, "rule": rule, "tool": tool, "cwd": cwd, "matched": matched, "reason": reason}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def refuse(why, matched):
    return Deny("shartifact-vouch gate: %s is refused: %s.\nA sign-off document (closeout, sign-off, audit, report, plan, intent, design doc, vouched) reaches shartifacts only when it is vouched: "
                "run `vouch add FILE --level sign-off` with its three checks, then `shartifact-publish --title T --sign-off FILE`. Mark an unvouched document `[DRAFT]` to publish it as a draft." % (matched, why), matched=matched)


def effective(tool_input):
    """(title, kind, content, edits) of an update as it would stand after the call: the call's own fields, else the stored ones. A failed fetch denies."""
    art_id = tool_input.get("id")
    try:
        stored = sv.fetch_artifact(art_id)
    except sv.Unreadable as exc:
        raise refuse("the stored artifact could not be read (%s)" % exc, "update_artifact")
    title = tool_input["title"] if isinstance(tool_input.get("title"), str) else stored["title"]
    kind = tool_input["kind"] if isinstance(tool_input.get("kind"), str) else stored["kind"]
    content = tool_input["content"] if isinstance(tool_input.get("content"), str) else stored["content"]
    return title, kind, content


def check_shartifact(tool, tool_input):
    """Returns (matched, reason) for an allowed call; raises Deny."""
    if tool == CREATE:
        title, kind, content = str(tool_input.get("title") or ""), str(tool_input.get("kind") or ""), tool_input.get("content")
        matched = "create_artifact"
        if not sv.requires_vouch(title):
            return matched, "draft or not a sign-off title"
    else:
        matched = "update_artifact"
        if not tool_input.get("id") or not any(tool_input.get(f) is not None for f in REVISION_FIELDS):
            return matched, "no revision is added (archive, ids or share alone)"
        if sv.kill_switch_on():  # checked before the fetch: a shartifacts outage must not hold the switch hostage
            return matched, "kill-switch"
        title, kind, content = effective(tool_input)
        if not sv.requires_vouch(title):
            return matched, "draft or not a sign-off title"
    if sv.kill_switch_on():
        return matched, "kill-switch"
    if tool == UPDATE and tool_input.get("edits"):
        raise refuse("edits cannot be hash-checked against the vouched file; republish the full content", matched)
    if kind == "file":
        raise refuse("a `file` artifact carries a /media/ URL and no vouched marker; publish a markdown version", matched)
    ok, reason = sv.check_content(content)
    if not ok:
        raise refuse(reason, matched)
    return matched, "vouched"


def long_body_flag(word):
    """True for `--data-binary`, `--data-binary=@f` and curl's unambiguous abbreviations (`--dat`, `--upload`)."""
    name = word.partition("=")[0]
    return len(name) >= 4 and name.startswith("--") and any(flag.startswith(name) for flag in LONG_BODY_FLAGS)


def short_cluster(word, nxt):
    """Reads a curl short-option cluster (`-sSd'{}'`, `-XPOST`, `-Ffile=@x`, `-Tfile`). Returns (method or None, body flag seen)."""
    for i, char in enumerate(word[1:], 1):
        rest = word[i + 1:]
        if char == "X":
            return (rest or nxt or "").upper() or None, False
        if char in BODY_SHORT:
            return None, True
        if char in VALUE_SHORT:
            return None, False
    return None, False


def curl_writes(command, cwd):
    """True when a `curl` in the command writes to /api/artifacts or /api/artifacts/<id>."""
    import bash_rules
    for cmd in bash_rules.Walk(command, cwd=cwd).cmds:
        if os.path.basename(cmd.words[0]) != "curl":
            continue
        words, method, body, hit = cmd.words[1:], None, False, False
        for i, word in enumerate(words):
            nxt = words[i + 1] if i + 1 < len(words) else None
            if word in ("-X", "--request") and nxt:
                method = nxt.upper()
            elif word.startswith("--request="):
                method = word.partition("=")[2].upper()
            elif word.startswith("--") and long_body_flag(word):
                body = True
            elif word.startswith("-") and not word.startswith("--") and len(word) > 1:
                found_method, found_body = short_cluster(word, nxt)
                method = found_method or method
                body = body or found_body
            else:
                url = word.partition("=")[2] if word.startswith("--url=") else (nxt if word == "--url" and nxt else word)
                found = ARTIFACT_PATH.search(re.sub(r"^[a-z]+://[^/]+", "", url)) if "/api/artifacts" in url else None
                hit = hit or bool(found)
        if hit and (method in WRITE_METHODS or (method is None and body)):
            return True
    return False


def kill_switch_path(path):
    return isinstance(path, str) and os.path.basename(path.rstrip("/")) == "disable-shartifact-vouch"


def decide(data):
    """Returns (rule, matched, denial or None, reason) or None when the call is not one of this hook's."""
    tool, tool_input = data.get("tool_name"), data.get("tool_input") or {}
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else os.getcwd()
    if tool == PLANE_PAGE:
        action = tool_input.get("action")
        if action in PLANE_READS:
            return "plane-page-deny", "page " + action, None, "a read"
        return "plane-page-deny", "page %s" % (action if isinstance(action, str) else "unknown"), "plane-page-deny: %s." % PLANE_REASON, PLANE_REASON
    if tool in ("Write", "Edit", "NotebookEdit"):
        if kill_switch_path(tool_input.get("notebook_path") if tool == "NotebookEdit" else tool_input.get("file_path")):
            why = "the vouch kill switch is the operator's: an agent does not create it"
            return "shartifact-vouch", "kill-switch write", "shartifact-vouch gate: %s." % why, why
        return None
    if tool == "Bash":
        command = str((tool_input or {}).get("command", ""))
        if not LOOKS_GUARDED.search(command):
            return None
        if curl_writes(command, cwd):
            why = "a raw `curl` write to /api/artifacts bypasses the vouch check: use `shartifact-publish` or the shartifacts MCP tool"
            return "shartifact-vouch", "curl write", "shartifact-vouch gate: %s." % why, why
        return None
    if tool in (CREATE, UPDATE):
        try:
            matched, reason = check_shartifact(tool, tool_input)
        except Deny as exc:
            return exc.rule, exc.matched, str(exc), str(exc).split("\n")[0][:300]
        return "shartifact-vouch", matched, None, reason
    return None


def main():
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        return 0
    if not isinstance(data, dict):
        return 0
    tool = data.get("tool_name")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    try:
        found = decide(data)
    except Exception as exc:  # a bug while deciding must not let a publish through
        command = str((data.get("tool_input") or {}).get("command", "")) if tool == "Bash" else ""
        if tool == "Bash" and not LOOKS_GUARDED.search(command):
            return 0
        if tool not in (CREATE, UPDATE, PLANE_PAGE, "Bash", "Write", "Edit", "NotebookEdit"):
            return 0
        reason = "failed while checking (%s)" % type(exc).__name__
        log("deny", "shartifact-vouch", tool, cwd, "crash", reason)
        print("shartifact-vouch gate: %s; the call is refused." % reason, file=sys.stderr)
        return 2
    if found is None:
        return 0
    rule, matched, denial, reason = found
    log("deny" if denial else "allow", rule, tool, cwd, matched, reason)
    if denial:
        print(denial, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

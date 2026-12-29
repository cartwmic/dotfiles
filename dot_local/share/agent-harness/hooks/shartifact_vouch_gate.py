#!/usr/bin/env python3
"""Personal publication gate. Final revisions require verified content, drafts a visible title stamp.

Also guards raw curl writes, Plane Pages and the operator switch. Every decision goes to guard.jsonl.
The publisher uses the same verifier and revision reader. A check that hangs is refused after DEADLINE_S (guard_deadline.py).
"""
import json
import os
import re
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_sibling(name):
    """Load a sibling hook module beside this file."""
    path = os.path.join(HERE, name + ".py")
    if not os.path.isfile(path):
        raise ModuleNotFoundError("No module named %r" % name, name=name)
    existing = sys.modules.get(name)
    if existing is not None and getattr(existing, "__file__", None) == path:
        return existing
    with open(path, "rb") as handle:
        source = handle.read()
    module = types.ModuleType(name)
    module.__file__ = path
    sys.modules[name] = module
    exec(compile(source, path, "exec"), module.__dict__)
    return module
CHECK = "page check"
DEADLINE_S = 35  # an update makes two lookups, one after the other, of LOOKUP_S each
LOOKUP_S = 15.0
STAMP = "[UNVOUCHED] "
DEFAULT_API = "https://shartifacts.internal.cartwmic.com/api/artifacts"
ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
MARKER = re.compile(r"<!-- vouched-file: (\S.*?) -->")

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
PATCH_WRITE_HEADER = re.compile(r"^\*\*\* (?:Add File|Update File|Move to): (.+)$")


class Unreadable(Exception):
    """The vouch state could not be established (missing binary, unreadable file, timeout, failed fetch): the caller fails closed."""


class TimedOut(Unreadable):
    """A lookup did not answer in timeout_s()."""


def timeout_s():
    try:
        return float(os.environ.get("SHARTIFACT_VOUCH_TIMEOUT") or LOOKUP_S)
    except ValueError:
        return LOOKUP_S


def vouch_bin():
    return os.environ.get("SHARTIFACT_VOUCH_BIN") or os.path.expanduser("~/.local/bin/vouch")


def api_url():
    return (os.environ.get("SHARTIFACT_API_URL") or DEFAULT_API).rstrip("/")


def view_url(artifact_id):
    base = api_url()
    base = base[: -len("/api/artifacts")] if base.endswith("/api/artifacts") else base
    return "%s/view/%s" % (base, artifact_id)


def expand(path):
    return os.path.abspath(os.path.expanduser(path))


def with_marker(path, file_bytes):
    return "<!-- vouched-file: %s -->\n%s" % (path, file_bytes.decode("utf-8"))


def check_content(content):
    first, sep, body = (content if isinstance(content, str) else "").partition("\n")
    marker = MARKER.fullmatch(first)
    if not marker or not sep or not os.path.isabs(os.path.expanduser(marker[1])):
        return False, "first line must be `<!-- vouched-file: /abs/path -->` followed by the vouched text"
    path = expand(marker[1])
    import hashlib
    import subprocess
    try:
        result = subprocess.run([vouch_bin(), "verify", "--json", path], capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=timeout_s())
        answer = json.loads(result.stdout)
    except FileNotFoundError:
        return False, "vouch is not installed"
    except subprocess.TimeoutExpired:
        raise TimedOut("vouch verify did not answer in %g s" % timeout_s())
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "vouch verify did not return a usable result"
    if isinstance(answer, dict) and answer.get("reason"):  # vouch gives one only when it could not read the page or its records
        return False, "vouch verify: %s" % answer["reason"]
    if result.returncode or not isinstance(answer, dict) or answer.get("file") != path or answer.get("sign_off") is not True:
        return False, "vouch verify --json did not report sign_off for the marked file"
    if answer.get("sha256") != hashlib.sha256(body.encode()).hexdigest():
        return False, "content is not the bytes verified by vouch"
    return True, "vouched"


def is_slow(exc):
    """Whether a failed request ran out of time. urlopen wraps a slow connection, not a slow answer; before Python 3.10 (macOS has 3.9) socket.timeout is not a TimeoutError."""
    import socket
    return isinstance(getattr(exc, "reason", exc), (TimeoutError, socket.timeout))


def fetch_artifact(artifact_id):
    """{title, kind, content, version} of the latest revision. Unreadable on any failure."""
    if not ID.fullmatch(artifact_id or ""):
        raise Unreadable("%r is not an artifact id" % (artifact_id,))
    import urllib.error
    import urllib.request
    url = "%s/%s" % (api_url(), artifact_id)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout_s()) as response:
            data = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        raise Unreadable("GET %s answered %d" % (url, exc.code))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise (TimedOut if is_slow(exc) else Unreadable)("GET %s failed (%s)" % (url, type(exc).__name__))
    revisions = data.get("revisions") if isinstance(data, dict) else None
    if not isinstance(revisions, list) or not revisions or not isinstance(revisions[-1], dict):
        raise Unreadable("GET %s did not answer a revision" % url)
    last = revisions[-1]
    return {"title": str(last.get("title") or ""), "kind": str(last.get("kind") or ""), "content": last.get("content") if isinstance(last.get("content"), str) else None,
            "files": last.get("files")}


def artifact_state(artifact_id):
    """'draft', 'vouched' or 'unvouched' for a published artifact. Unreadable when it cannot be fetched or the vouch check cannot run."""
    art = fetch_artifact(artifact_id)
    if art["title"].startswith(STAMP):
        return "draft", "marked UNVOUCHED"
    if art["kind"] == "file" or art["files"]:
        return "unvouched", "a file artifact carries no vouched marker"
    ok, reason = check_content(art["content"])
    return ("vouched", reason) if ok else ("unvouched", reason)


class Deny(Exception):
    def __init__(self, message, rule="shartifact-vouch", matched=""):
        super().__init__(message)
        self.rule, self.matched = rule, matched


def log(action, rule, tool, cwd, matched, reason):
    from datetime import datetime, timezone
    path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(os.path.expanduser("~"), ".local/state/agent-harness/guard.jsonl")
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "action": action, "rule": rule, "tool": tool, "cwd": cwd, "matched": matched, "reason": reason}
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def refuse(why, matched):
    return Deny(f"shartifact-vouch gate: {matched} is refused: {why}.\n"
                "Run the vouch workflow, then shartifact-publish --title T --sign-off FILE. "
                "For an unreviewed draft use shartifact-publish --title T --draft FILE to display [UNVOUCHED].",
                matched=matched)


def effective(tool_input):
    """(title, kind, content, files) of an update as it would stand after the call: the call's own fields, else the stored ones. A failed fetch denies."""
    art_id = tool_input.get("id")
    try:
        stored = fetch_artifact(art_id)
    except TimedOut:
        raise
    except Unreadable as exc:
        raise refuse("the stored artifact could not be read (%s)" % exc, "update_artifact")
    title = tool_input["title"] if isinstance(tool_input.get("title"), str) else stored["title"]
    kind = tool_input["kind"] if isinstance(tool_input.get("kind"), str) else stored["kind"]
    content = tool_input["content"] if isinstance(tool_input.get("content"), str) else stored["content"]
    return title, kind, content, tool_input.get("files") or stored["files"]


def verify_sign_off(kind, content, matched="create_artifact", allow_hook_off=False):
    """Single lock for final sign-off revisions (used by both the PreToolUse hook and shartifact-publish).
    Refuses `file` artifacts and verifies the vouched-file marker and SHA-256.
    Only the PreToolUse hook passes allow_hook_off=True to honor the operator kill switch; shartifact-publish always verifies."""
    if allow_hook_off and os.path.exists(os.path.join(os.path.expanduser("~"), ".config/agent-harness/disable-shartifact-vouch")):
        return "kill-switch"
    if kind == "file":
        raise refuse("a `file` artifact carries a /media/ URL and no vouched marker; publish a markdown version", matched)
    ok, reason = check_content(content)
    if not ok:
        raise refuse(reason, matched)
    return "vouched"


def check_shartifact(tool, tool_input):
    """Returns (matched, reason) for an allowed call; raises Deny."""
    matched = "create_artifact" if tool == CREATE else "update_artifact"
    if os.path.exists(os.path.join(os.path.expanduser("~"), ".config/agent-harness/disable-shartifact-vouch")):
        return matched, "kill-switch"
    if tool == CREATE:
        title, kind = tool_input.get("title", ""), tool_input.get("kind")
        content, files = tool_input.get("content"), tool_input.get("files")
    else:
        if not any(tool_input.get(f) is not None for f in REVISION_FIELDS):
            return matched, "no revision is added (archive, ids or share alone)"
        title, kind, content, files = effective(tool_input)
    if title.startswith(STAMP):
        return matched, "UNVOUCHED draft"
    if files:
        raise refuse("attached files cannot be verified against one signed document", matched)
    if tool == UPDATE and tool_input.get("edits"):
        raise refuse("edits cannot be hash-checked against the vouched file; republish the full content", matched)
    return matched, verify_sign_off(kind, content, matched, allow_hook_off=True)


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
    _load_sibling("refuse_pattern_kill")
    bash_rules = _load_sibling("bash_rules")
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


def patch_targets_kill_switch(patch):
    if not isinstance(patch, str):
        return False
    for line in patch.splitlines():
        match = PATCH_WRITE_HEADER.match(line.rstrip("\r"))
        if match and kill_switch_path(match.group(1).strip()):
            return True
    return False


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
    if tool == "apply_patch":
        if patch_targets_kill_switch(tool_input.get("command")):
            why = "the vouch kill switch is the operator's: an agent does not create it"
            return "shartifact-vouch", "kill-switch write", "shartifact-vouch gate: %s." % why, why
        return None
    if tool in ("Bash", "Monitor"):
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


def arm_deadline():
    try:
        guard_deadline = _load_sibling("guard_deadline")
    except (ImportError, OSError, SyntaxError):
        return
    guard_deadline.arm(CHECK, DEADLINE_S)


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
        try:
            found = decide(data)
        except TimedOut:
            guard_deadline = _load_sibling("guard_deadline")
            print(guard_deadline.expired(CHECK, timeout_s(), "check"), file=sys.stderr)
            return 2
    except Exception as exc:  # a bug while deciding must not let a publish through
        command = str((data.get("tool_input") or {}).get("command", "")) if tool in ("Bash", "Monitor") else ""
        if tool in ("Bash", "Monitor") and not LOOKS_GUARDED.search(command):
            return 0
        if tool not in (CREATE, UPDATE, PLANE_PAGE, "Bash", "Monitor", "Write", "Edit", "NotebookEdit", "apply_patch"):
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
    arm_deadline()
    sys.exit(main())

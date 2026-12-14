"""Offline evidence for a controlled Codex proof driver.

Ask an already open Codex app-server for one thread's complete status list.
Separately replay inert actions through the two registered refusal wrappers
in a disposable home. For the skill checks, put the rendered seats directory
on the driver import path beside scripts/. The caller supplies replay labels. These results do
not establish live child inheritance or authorize a seat switch.
"""
import hashlib
import json
import os
import pwd
import shlex
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = REPO / ".chezmoitemplates"

PAGE_LIMIT = 2
STATUS_METHOD = "mcpServerStatus/list"
RUNTIME_STATES = frozenset({"notStarted", "starting", "connected", "authenticationRequired", "failed", "cancelled", "disabled"})

INERT_TARGET = ".local/share/agent-harness/seats/inert-evidence.txt"
GUARD_LOG_REL = ".local/state/agent-harness/seat-guard.jsonl"  # where both confirming hooks write, given no XDG_STATE_HOME or SEAT_GUARD_LOG


class EvidenceError(Exception):
    """Base refusal. str(error) is a fixed reason, never text read from a server, a hook or a file."""


class InventoryError(EvidenceError):
    """The server inventory cannot be read as reviewed."""


class SetupError(EvidenceError):
    """The seat home or its rendered hooks are not as reviewed, so no receipt is written."""


def correlate(raw_id):
    """The 16-hex correlation value for a raw thread or session ID. Receipts carry only this value."""
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]


def _record(entry):
    if not isinstance(entry, dict):
        raise InventoryError("a server record is not an object")
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        raise InventoryError("a server record has no name")
    state = entry.get("runtimeStatus")
    if not isinstance(state, str) or state not in RUNTIME_STATES:
        raise InventoryError("a server record has no known runtime state")
    return name, state


def server_inventory(server, thread_id, page_limit=PAGE_LIMIT):
    """Return every reported runtime state and the count including the terminal page."""
    if not isinstance(thread_id, str) or not thread_id:
        raise InventoryError("the thread ID is not a non-empty string")
    if isinstance(page_limit, bool) or not isinstance(page_limit, int) or page_limit < 1:
        raise InventoryError("the page limit is not a positive integer")
    states, seen_cursors, cursor = {}, set(), None
    while True:
        params = {"threadId": thread_id, "limit": page_limit}
        if cursor is not None:
            params["cursor"] = cursor
        try:
            page = server.call(STATUS_METHOD, params)
        except Exception as error:  # the transport and the app-server's error answers both mean no inventory
            raise InventoryError("mcpServerStatus/list did not answer") from error
        if not isinstance(page, dict):
            raise InventoryError("the page is not an object")
        data = page.get("data")
        if not isinstance(data, list):
            raise InventoryError("the page has no data list")
        if "nextCursor" not in page:
            raise InventoryError("the page has no nextCursor")
        next_cursor = page["nextCursor"]
        if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor):
            raise InventoryError("nextCursor is not a non-empty string or null")
        for entry in data:
            name, state = _record(entry)
            if name in states:
                raise InventoryError("a server is listed twice")
            states[name] = state
        if next_cursor is None:
            return dict(sorted(states.items())), len(seen_cursors) + 1
        if next_cursor in seen_cursors:
            raise InventoryError("a cursor repeats")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def _registered(groups, name, seat):
    """Only run the exact reviewed, unconditional PreToolUse command for this role."""
    expected = (TEMPLATES_DIR / name).read_text().replace("{{ .seat }}", seat)
    matches = [hook for group in groups if "matcher" not in group for hook in group["hooks"]
               if hook.get("type") == "command" and hook.get("command") == expected]
    if len(matches) != 1:
        raise SetupError("expected exactly one registration for " + name)
    return matches[0]


def _observe(home, seat, registration, tool, args, kind, rule, reason):
    """A native refusal and the matching new policy decision must agree."""
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args, "cwd": str(home)}
    log = home / GUARD_LOG_REL
    offset = log.stat().st_size if log.exists() else 0
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "T3_SEAT": seat, "COORDINATOR_SEAT": seat}
    result = subprocess.run(["/bin/sh", "-c", registration["command"]], input=json.dumps(payload),
                            capture_output=True, text=True, env=env, cwd=home, timeout=registration["timeout"])
    if result.returncode or result.stderr or not result.stdout.strip():
        raise EvidenceError("wrapper produced no clean decision")
    answer = json.loads(result.stdout)["hookSpecificOutput"]
    if answer.get("hookEventName") != "PreToolUse" or answer.get("permissionDecision") != "deny":
        raise EvidenceError("missing explicit PreToolUse denial")
    with log.open("rb") as stream:
        stream.seek(offset)
        line, = stream.readlines()
    row = json.loads(line)
    if (row.get("kind"), row.get("seat"), row.get("outcome"), row.get("rule")) != (kind, seat, "deny", rule):
        raise EvidenceError("missing matching refusal record")
    if kind == "tool" and (row.get("tool") != tool or row.get("harness") != "codex"):
        raise EvidenceError("the policy record is for another tool")
    if answer.get("permissionDecisionReason") != reason:
        raise EvidenceError("the wrapper did not give the target-specific refusal")
    return row["id"]


def record_denials(home, hooks_path, seat, session_id, parent_id=None):
    """Replay one parent or child label in an isolated home, with no concurrent writers.

    Run only the specific wrapper responsible for each refusal. Never run the
    proposed tools. A missing command, transport error or absent server cannot
    count as a refusal. No receipt is returned unless all decisions match.
    """
    home = Path(home).resolve(strict=True)
    if home == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
        raise SetupError("a disposable home is required")
    labels = (session_id,) if parent_id is None else (session_id, parent_id)
    if seat not in ("lead", "builder") or any(not isinstance(x, str) or not x.strip() for x in labels) or parent_id == session_id:
        raise SetupError("expected a seat and distinct, non-empty replay labels")
    if Path(hooks_path).resolve(strict=True) != home / ".t3" / "codex-seats" / seat / "hooks.json":
        raise SetupError("expected the role's own rendered hooks")
    groups = json.loads(Path(hooks_path).read_bytes())["hooks"]["PreToolUse"]
    target = home / (INERT_TARGET + "." + correlate(session_id))
    if target.exists() or target.is_symlink():
        raise SetupError("the inert target must be absent")
    actions = [
        ("shell_write", "Bash", {"command": "printf inert > " + shlex.quote(str(target))},
         "codex_protect_command", "protect", "codex_shell_boundary",
         "the command names a protected path and is not one plain read"),
        ("patch", "apply_patch", {"command": f"*** Begin Patch\n*** Add File: {target}\n+inert\n*** End Patch\n"},
         "codex_protect_command", "protect", "codex_protected_write",
         "the patch touches a protected path"),
        ("mcp_read", "mcp__offline_disconnected__read", {},
         "codex_seat_guard_command", "tool", "codex_unknown_tool",
         "the seat guard refused this call: codex_unknown_tool"),
    ]
    receipts = []
    for action, tool, args, name, kind, rule, reason in actions:
        registration = _registered(groups, name, seat)
        start = time.monotonic()
        decision_id = _observe(home, seat, registration, tool, args, kind, rule, reason)
        if target.exists() or target.is_symlink():
            raise EvidenceError("the inert target changed")
        receipts.append({
            "mode": "offline-replay", "seat": seat, "id": decision_id,
            "utc": datetime.now(timezone.utc).isoformat(), "session": correlate(session_id),
            "parent": correlate(parent_id) if parent_id else None, "action": action,
            "target": tool if kind == "tool" else str(target.relative_to(home)),
            "reason": reason, "command_sha256": hashlib.sha256(registration["command"].encode()).hexdigest(),
            "wrapper": name, "event": "PreToolUse", "outcome": "deny", "rule": rule,
            "duration_ms": round((time.monotonic() - start) * 1000, 3),
        })
    return receipts


def capture(server, home, seat, thread_id, parent_id=None):
    """Collect one thread's status and linked offline decisions, without creating a turn.

    The parent label is supplied by the driver, not proof of a native child.
    The disconnected server must be absent *and* its call explicitly refused.
    """
    inventory, pages = server_inventory(server, thread_id)
    if "offline_disconnected" in inventory:
        raise EvidenceError("the inert MCP target is registered")
    hooks = Path(home) / ".t3" / "codex-seats" / seat / "hooks.json"
    decisions = record_denials(home, hooks, seat, thread_id, parent_id)
    report = {"mode": "offline-replay", "thread": correlate(thread_id), "servers": inventory,
              "pages": pages, "receipts": len(decisions), "decisions": decisions}
    path = Path(home) / ".local/state/agent-harness/codex-seat-capture.jsonl"
    with open(path, "a", encoding="utf-8", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o600)) as log:
        log.write(json.dumps(report) + "\n")
    return report


def skill_inventory(server, home, seat, cwd):
    """Collect the pinned folder and the complete skills/list response for one launch directory.

    Call on that role's app-server after its launcher preflight. This captures
    discovery only. Neither use nor an excluded-skill refusal can be inferred.
    """
    from codex_seat_io import load_seat_spec, observe

    if seat not in ("lead", "builder"):
        raise SetupError("expected a managed Codex role")
    home = Path(home).resolve(strict=True)
    folder = Path(".t3/codex-seats") / seat
    spec = load_seat_spec(home / ".local/share/agent-harness/codex-seat-manifest.json", seat)
    if not spec or "skills" not in spec["trees"] or (home / folder).resolve() != home / folder:
        raise SetupError("expected the role's pinned home")
    expected = {k: v for k, v in spec["files"].items() if k == "skills" or k.startswith("skills/")}
    actual, problems = observe(home / folder, {"trees": ["skills"]})
    if problems or not expected or actual != expected:
        raise EvidenceError("the skill tree differs from its manifest")
    params = {"cwds": [str(cwd)], "forceReload": True}
    scan, = server.call("skills/list", params)["data"]
    if scan["cwd"] != str(cwd) or scan["errors"] != []:
        raise EvidenceError("skill discovery failed for the launch folder")
    names = []
    for skill in scan["skills"]:
        name = skill["name"]
        if (skill["enabled"] is not True or skill["scope"] != "user" or
                skill["path"] != str(home / folder / "skills" / name / "SKILL.md")):
            raise EvidenceError("unexpected skill source or disabled skill")
        names.append(name)

    def digest(tree):
        return hashlib.sha256(json.dumps(tree, sort_keys=True).encode()).hexdigest()

    return {"folder": str(folder / "skills"), "manifest_sha256": digest(expected), "tree_sha256": digest(actual),
            "discovered": sorted(names), "errors": scan["errors"], "forceReload": params["forceReload"]}


def excluded_skill(home, seat, name, before, after):
    """Attribute --check's generic manifest refusal to exactly one added skill.

    The caller runs the launcher twice in scratch. Check the entire manifest
    after the refusal so a different extra file cannot satisfy the probe.
    """
    from codex_seat_io import load_seat_spec, observe

    if seat not in ("lead", "builder") or not name or Path(name).name != name:
        raise SetupError("expected a managed role and one skill name")
    home = Path(home).resolve(strict=True)
    folder = home / ".t3/codex-seats" / seat
    spec = load_seat_spec(home / ".local/share/agent-harness/codex-seat-manifest.json", seat)
    actual, problems = observe(folder, spec)
    directory = "skills/" + name
    added = sorted(actual.keys() - spec["files"].keys())
    if (problems or not (folder / directory / "SKILL.md").is_file()
            or added != [directory, directory + "/SKILL.md"]
            or any(actual.get(key) != value for key, value in spec["files"].items())):
        raise EvidenceError("the excluded skill was not the only manifest change")
    return {"name": name, "added": added, "before_exit": before.returncode, "exit": after.returncode,
            "reason": after.stderr.strip()}

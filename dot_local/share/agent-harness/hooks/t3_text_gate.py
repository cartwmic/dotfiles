#!/usr/bin/env python3
"""Check the public text in T3's own pull request and issue tools before the call leaves this machine. Personal profile only.

    t3_text_gate.py --harness claude|codex|cursor|antigravity|pi        (the harness's hook payload on stdin)

T3's server posts these texts itself, so `pr-open`, `issue-open` and the Bash hook never see them. TEXT_TOOLS names the tools and the fields that hold text. Agent starts also pass through the assignment check. It records assignment-level changes, unresolved selections,
skipped destinations, forks and explicit clears in the guard log. Direct chat selections do not pass through this check.

Checks. CHECKS lists them by name, each with the tools it reads, the log it writes to and, if it has one, its switch. The check NAME is the file t3_text_NAME.py beside this one, with one function:

    check(call) -> (refusal, details)     refusal: None to pass, else the text the agent reads. details: a dict for the log row.

To add a check: write its file and add its name to CHECKS. A check runs, and can refuse, only for its own tools. `call` is a Call (below). A check that raises, or whose file is missing, refuses the call: nothing is
sent unchecked. A check bounds its own run time; all of them together must stay under DEADLINE_S, after which the call is refused (guard_deadline.py), and that
under the 60 s the harnesses give this hook.
Off switch: T3_TEXT_NAME_OFF="reason" in the environment the harness starts with (T3_TEXT_LEAK_OFF for `leak`). Each call it lets through is logged.

Log: one row per check and call in the guard log (vouch_adapter.log_row), or for `header` in the gh wrapper's policy.jsonl (policy_row): {ts, action (allow|refuse|error|off), rule: "t3-text-NAME", tool, harness, cwd, duration_s,
reason, ...details}. A call that cannot be read is one row with rule "t3-text-gate". No row and no refusal holds the text.

Successful start rewrites print JSON with the updated arguments. Cursor and Antigravity return 0 for these updates, other harnesses return 10.
Exit status: 10 the call may go; 2 refused, with the reason on stderr; for Cursor and Antigravity a refusal is their JSON answer with exit 0. Any other status, and for these two also
the 2 of a run past DEADLINE_S, means this script did not finish, and the hook command (.chezmoitemplates/t3_text_gate_command) or the Pi extension then refuses the calls that carry text, each with
one row: action "error", rule "t3-text-gate", reason "did not run".
"""
import datetime
import shutil
import sqlite3
import importlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections import namedtuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python -I leaves it out
import guard_deadline  # noqa: E402
import vouch_adapter  # noqa: E402

PASS = 10
DEADLINE_S = 40  # one check: 5 s to ask git for the repository, then 25 s for public-text-check (t3_text_leak.py)
def _report_older_adapter():
    harness = sys.argv[sys.argv.index("--harness") + 1] if "--harness" in sys.argv and sys.argv.index("--harness") + 1 < len(sys.argv) else None
    reason = "vouch_adapter.py is older than t3_text_gate.py (missing log_row; incomplete install or revert)"
    path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(os.path.expanduser("~"), ".local/state/agent-harness/guard.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "action": "error",
                "rule": "t3-text-gate",
                "tool": None,
                "harness": harness,
                "cwd": None,
                "reason": reason,
            }) + "\n")
    except OSError:
        pass
    sys.stderr.write(
        "t3-text-gate: warning: %s; skipping T3 text checks. Run chezmoi apply and ~/.local/user_scripts/verify_dotfiles.sh.\n" % reason
    )
    sys.stderr.flush()


# Reverted or cut-off install: an older vouch_adapter.py has log_failure and no log_row; an empty or cut-off file has neither, and is refused like any other failure.
# Step aside so a revert still lets calls through, but warn on stderr and write a guard-log row so an incomplete first apply is not silent.
if hasattr(vouch_adapter, "log_failure") and not hasattr(vouch_adapter, "log_row"):
    _report_older_adapter()
    sys.exit(PASS)

SERVER = "t3-code"
STARTS = {"t3_thread_launch", "create_threads", "delegate_task"}


def has_local_reading():
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    try:
        with open(os.path.join(state, "steward-checks/allowances/history.jsonl"), encoding="utf-8") as history:
            damaged = False
            for raw in history:
                if not raw.strip():
                    continue
                damaged = True
                try:
                    row = json.loads(raw)
                    if isinstance(row, dict) and isinstance(row.get("account"), str) and isinstance(row.get("at"), str):
                        datetime.datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
                        return True
                except ValueError:
                    continue
            if damaged:
                raise ValueError("no valid allowance reading")
    except FileNotFoundError:
        pass
    return False


# tool: the fields that hold text other people will read. `comments[].body` is the body of each entry of `comments`.
TEXT_TOOLS = {
    "pull_request_create": ("title", "body"),
    "pull_request_update": ("title", "body"),
    "pull_request_respond": ("body",),
    "pull_request_review": ("body", "comments[].body"),
    "create_issue": ("title", "body"),
    "comment_on_issue": ("body",),
}


def policy_row(row):
    """One line in the gh wrapper's log, in that log's form (scripts/gh-wrapper-lib/gh_policy.py), so that one count covers both routes a comment can take. It also
    has the harness and the duration. `failed` is a call that was refused because the check broke. A log that cannot be written never changes the answer."""
    outcome = {"allow": "allowed", "refuse": "refused", "error": "failed", "override": "off"}[row["action"]]
    line = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rule": "agent-header", "outcome": outcome, "class": row["tool"], "kind": None, "pr": None,
            "who": os.environ.get("GH_CALLER"), "reason": row.get("reason"), "marker": True, "harness": row["harness"], "duration_s": row["duration_s"]}
    state = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local/state"), "gh-wrapper")
    try:
        os.makedirs(state, mode=0o700, exist_ok=True)
        with open(os.path.join(state, "policy.jsonl"), "a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError:
        pass


def policy_on():
    """The gh wrapper's switch (gh_policy.enabled), read here so that `off` also works when the header check or the wrapper cannot be loaded."""
    try:
        with open(os.path.join(os.path.expanduser("~"), ".config/gh-wrapper/policy")) as handle:
            return handle.read().strip() == "on"
    except OSError:
        return False


# name: the tools the check reads, where its rows go, and whether it is on.
Check = namedtuple("Check", "tools log on", defaults=(lambda: True,))
CHECKS = {
    "leak": Check(tuple(TEXT_TOOLS), vouch_adapter.log_row),
    "header": Check(("pull_request_respond", "pull_request_review", "comment_on_issue"), policy_row, policy_on),
}

# tool: a TEXT_TOOLS name. texts: [(field, text)], never empty, e.g. ("comments[0].body", "..."). args: the tool's arguments as sent. cwd: the harness's folder.
Call = namedtuple("Call", "harness tool texts args cwd")


def find_texts(tool, args):
    """[(field, text)] for the non-empty text fields. ValueError when a text field does not hold text: it cannot be read, so it cannot be passed."""
    found = []
    for field in TEXT_TOOLS[tool]:
        outer, listed, inner = field.partition("[].")
        if listed:
            entries = args.get(outer) or []
            if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
                raise ValueError("%s is not a list of comments" % outer)
            found += [("%s[%d].%s" % (outer, i, inner), entry.get(inner)) for i, entry in enumerate(entries)]
        else:
            found.append((field, args.get(field)))
    if not all(text is None or isinstance(text, str) for _, text in found):
        raise ValueError("a text field does not hold text")
    return [(field, text) for field, text in found if text]


def read_call(harness, raw):
    """The Call, or None when there is no public text in it. ValueError when a T3 text call cannot be read."""
    try:
        payload = vouch_adapter.parse_payload(harness, raw, dict.fromkeys([*TEXT_TOOLS, *STARTS, "t3_thread_send"], SERVER))
    except (ValueError, RecursionError):
        if any(tool in raw for tool in TEXT_TOOLS) and ("MCP:" in raw or SERVER in raw.replace("_", "-")):
            raise ValueError("the hook payload is not a complete JSON tool call")
        return None
    if harness == "claude" and payload and payload["tool_name"] == "Agent":
        return Call(harness, "Agent", [], payload["tool_input"], payload.get("cwd"))
    prefix, _, tool = (payload or {}).get("tool_name", "").rpartition("__")
    if tool in STARTS and prefix.replace("_", "-") in ("mcp--t3-code", "mcp--t3-code-direct"):
        return Call(harness, tool, [], payload["tool_input"], payload.get("cwd"))
    if tool == "t3_thread_send" and prefix.replace("_", "-") == "mcp--" + SERVER:
        args = payload["tool_input"]
        if args.get("threadId") and args.get("message") and not args.get("environmentId"):
            return Call(harness, tool, [], args, payload.get("cwd"))
        return None
    if tool not in TEXT_TOOLS or prefix.replace("_", "-") != "mcp--" + SERVER:  # Codex writes the server as t3_code
        return None
    texts = find_texts(tool, payload["tool_input"])
    return Call(harness, tool, texts, payload["tool_input"], payload.get("cwd")) if texts else None


def _check_leak_classes_table():
    """Refuse when an existing public-text-classes.json lacks the personal-profile key class (incomplete first apply)."""
    path = os.path.expanduser(os.environ.get("PUBLIC_TEXT_CLASSES_FILE") or "~/.local/share/agent-harness/public-text-classes.json")
    try:
        with open(path, encoding="utf-8") as handle:
            table = json.load(handle)
    except (OSError, ValueError):
        return  # missing or unreadable table is refused by public-text-check with exit 2
    classes = table.get("classes") if isinstance(table, dict) else None
    if isinstance(classes, list) and not any(isinstance(row, dict) and row.get("name") == "key or token" for row in classes):
        raise CheckBroken('public-text-classes.json is missing the "key or token" class (incomplete install; apply the dotfiles)')


def run_check(name, call, write=vouch_adapter.log_row, on=lambda: True):
    """The refusal text, or None. Always writes one log row, with WRITE."""
    rule, switch = "t3-text-" + name, "T3_TEXT_%s_OFF" % name.upper()
    row = {"rule": rule, "tool": call.tool, "harness": call.harness, "cwd": call.cwd}
    started = time.monotonic()

    def log(action, **more):
        write({"action": action, **row, "duration_s": round(time.monotonic() - started, 3), **more})
    off = os.environ.get(switch, "").strip()
    if off:
        log("override", reason=off)
        return None
    if not on():
        log("allow", reason="switched-off")
        return None
    try:
        if name == "leak":
            _check_leak_classes_table()
        refusal, details = importlib.import_module("t3_text_" + name).check(call)
    except Exception as exc:  # a check that breaks refuses. Only the kind of error is told: its message could hold the text.
        why = str(exc) if isinstance(exc, CheckBroken) else type(exc).__name__
        log("error", reason=why)
        return "%s: %s was not sent, because the check broke: %s. A person can switch it off: start the harness with %s=\"reason\"." % (rule, call.tool, why, switch)
    log("refuse" if refusal else "allow", **details)
    return "%s: %s was not sent. %s" % (rule, call.tool, refusal) if refusal else None


class CheckBroken(Exception):
    """A check could not run. Its message is shown and logged, so it never holds the text."""


def personal_targets():
    rows = json.loads(subprocess.check_output(["t3", "environment", "list", "--json"], timeout=5, stderr=subprocess.DEVNULL))
    with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "agents.json"), encoding="utf-8") as source:
        hosts = {row["host"].removeprefix("own-pod:") for row in json.load(source)["agents"]}
    return {row["environmentId"] for row in rows if row["label"].lower().replace(" ", "-") in hosts}


def parent_selection(call, raw):
    import caller_limits
    thread = caller_limits.codex_thread_id(raw) if call.harness == "codex" else os.environ.get("T3CODE_THREAD_ID")
    if not thread:
        return {}
    db = caller_limits.open_record()
    try:
        row = db.execute("SELECT json_extract(payload_json, '$.modelSelection') FROM orchestration_v2_projection_runs "
                         "WHERE thread_id=? ORDER BY ordinal DESC LIMIT 1", (thread,)).fetchone()
        return json.loads(row[0]) if row and row[0] else {}
    finally:
        db.close()


def assignment_targets(call):
    if call.tool == "Agent":
        return [(call.args, None)]
    if call.tool == "create_threads":
        return [(row, "target") for row in call.args["threads"]]
    return [(call.args, "modelSelection" if call.tool == "t3_thread_launch" else "target")]


def provider(target):
    return target.get("driverKind") or target.get("providerInstanceId") or target.get("instanceId")


def model_catalog(instance):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", instance):
        return {}
    home = os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3")
    base = {"claude": "claudeAgent", "claude-hub": "claudeAgent", "codex-hub": "codex"}.get(instance)
    folder = os.path.join(home, "caches")
    path = os.path.join(folder, instance + ".json")
    if base and not os.path.isfile(path):
        path = os.path.join(folder, base + ".json")
    try:
        with open(path, encoding="utf-8") as source:
            models = json.load(source)["models"]
        return {m["slug"]: m.get("capabilities", {}).get("optionDescriptors") or [] for m in models}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def assignment_level(target, native, seats):
    model = target.get("model")
    if not isinstance(model, str):
        return None
    parts = re.split("[-/]", model.lower())
    efforts = seats["personal_efforts"]
    family = next((name for name in parts if name in efforts), None)
    if not family:
        return None
    if native:
        return ("effort", efforts[family]) if family == "opus" else None
    descriptors = seats["catalogs"].get(provider(target), {}).get(model, [])
    for descriptor in descriptors:
        if descriptor["id"] in ("effort", "reasoning_effort", "reasoning", "thought_level", "reasoningEffort", "thinking") and any(
                choice["id"] == efforts[family] for choice in descriptor.get("options", [])):
            return descriptor["id"], efforts[family]
    return None


def apply_assignment(row, field, parent, seats, record, index, linked_delegate=False):
    native = field is None
    target = row.get(field, {}) if field else row
    if native and target.get("subagent_type") == "fork":
        record.setdefault("fork_inherits_effort", []).append(index)
        return
    driver = provider(target) or parent.get("instanceId")
    model = target.get("model")
    if not model or model == "inherit":
        if driver != parent.get("instanceId") or (native and target.get("subagent_type") not in (None, "general-purpose")):
            record.setdefault("unresolved", []).append(index)
            return
        model = parent.get("model")
    if not model or (not native and not driver):
        record.setdefault("unresolved", []).append(index)
        return
    level = assignment_level({"model": model, "driverKind": driver}, native, seats)
    if not level:
        if not native and model not in seats["catalogs"].get(driver, {}):
            record.setdefault("unresolved", []).append(index)
        return
    key, value = level
    options = target if native else target.get("options", {})
    if field == "target" and not linked_delegate and "options" in target and options in ({}, []):
        record.setdefault("cleared_options", []).append(index)
        return
    if options == []:
        options = {}
    inherited_launch = field == "modelSelection" and not target.get("model")
    if linked_delegate and "options" not in target and not parent:
        record.setdefault("unresolved", []).append(index)
        return
    if inherited_launch or (linked_delegate and "options" not in target and
                            driver == parent.get("instanceId") and model == parent.get("model")):
        held = {o["id"]: o["value"] for o in parent.get("options", [])}
        if "_t3/session-mode" in held:
            record.setdefault("unresolved", []).append(index)
            return
        options = {**held, **options}
    if isinstance(options, dict) and options.get(key) != value:
        record["changes"].append({"index": index, "model": model, "option": key, "from": options.get(key), "to": value})
        options[key] = value
        if field:
            if inherited_launch:
                target.update(model=model, instanceId=driver)
            row[field] = {**target, "options": options}


def assignment_input(call, raw, record):
    policy = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "seats", "seats.json")
    with open(policy, encoding="utf-8") as source:
        seats = json.load(source)
    seats["catalogs"] = {}
    remote = parent = None
    for index, (row, field) in enumerate(assignment_targets(call)):
        target = row.get(field, {}) if field else row
        if not isinstance(target, dict):
            continue
        env = call.args.get("environmentId") or target.get("environmentId")
        if env:
            if remote is None:
                try:
                    remote = personal_targets()
                except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
                    remote = set()
                    record["lookup_failed"] = True
            if env not in remote:
                record.setdefault("remote_skipped", []).append(index)
                continue
        linked = bool(env and call.tool == "delegate_task")
        if parent is None and (not target.get("model") or target.get("model") == "inherit" or
                               (field and not provider(target)) or (linked and "options" not in target)):
            try:
                parent = parent_selection(call, raw)
            except (ImportError, sqlite3.Error, OSError, ValueError):
                parent = {}
        instance = provider(target) or (parent or {}).get("instanceId")
        if field and instance and instance not in seats["catalogs"]:
            seats["catalogs"][instance] = model_catalog(instance)
        apply_assignment(row, field, parent or {}, seats, record, index, linked)


JOB_LINE = re.compile(r"^Job: (?:[A-Z]{2,}-\d|as |checks)", re.M)
ITEM_LINE = re.compile(r"^(?:Board )?item:.*[A-Z]{2,}-\d.*", re.M | re.I)
SEAT_LINE = re.compile(r"(?:.*\n){0,4}?Seat:", re.I)   # as role-cost reads it


def write_job(call, raw, record):
    """Gives a new top-level chat, which has no parent to inherit from, the one board item its item lines or else its title name, and the Lead seat when the Coordinator starts it
    without one. Never a refusal, and never a guess: several items, or none, give no line. A chat on a computer that is not personal stays as written."""
    if call.tool == "delegate_task" or call.tool == "Agent":
        return
    import caller_limits
    caller = caller_limits.codex_thread_id(raw) if call.harness == "codex" else os.environ.get("T3CODE_THREAD_ID")
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    try:
        with open(os.path.join(state, "agent-ops/coordinator-thread-id"), encoding="utf-8") as saved:
            coordinator = bool(caller) and saved.read().strip().removeprefix("mcp:") == caller.removeprefix("mcp:")
    except OSError:
        coordinator = False
    rows, field = (call.args["threads"], "prompt") if call.tool == "create_threads" else ([call.args], "message")
    for index, row in enumerate(rows):
        text = row.get(field)
        if not isinstance(text, str) or not text.strip() or index in record.get("remote_skipped", []):
            continue
        lines = [] if SEAT_LINE.match(text) or not coordinator else ["Seat: Lead"]
        named = "\n".join(ITEM_LINE.findall(text)) or str(row.get("title") or "")
        keys = set(re.findall(r"(?<![\w-])[A-Z]{2,}-\d+(?!\w)", named))
        several = re.search(r"[A-Z]{2,}-\d+(?:/|,\s*)\d", named)
        if len(keys) == 1 and not several and not JOB_LINE.search(text):
            lines.append("Job: " + keys.pop())
        if lines:
            first, _, rest = text.partition("\n")
            row[field] = "\n".join([first, *lines, rest] if first.lower().startswith("seat:") else [*lines, text])
            record["changes"].append({"index": index, "wrote": lines})


def cursor_input(raw, updated):
    payload = json.loads(raw)
    if payload["tool_name"] != "CallDynamicTool":
        return updated
    outer = payload["tool_input"]
    return {**outer, "arguments": json.dumps(updated) if isinstance(outer["arguments"], str) else updated}


def overwrite_args(raw, updated):
    call = json.loads(raw)["toolCall"]
    args = call["args"]
    outer = call["name"] == "call_mcp_tool"
    wrapper = args.get("ToolName") == "tool_call" if outer else call["name"] == "mcp_t3-code_tool_call"
    def replace(parent, key, value):
        return {**parent, key: json.dumps(value) if isinstance(parent[key], str) else value}
    if wrapper:
        inner = args["Arguments"] if outer else args
        updated = replace(json.loads(inner) if isinstance(inner, str) else inner, "arguments", updated)
    return replace(args, "Arguments", updated) if outer else updated


def check_start(call, action_id, started):
    def decision(action, reason, refusal=None):
        vouch_adapter.log_row({"action_id": action_id, "action": action, "rule": "lead-next", "tool": call.tool, "harness": call.harness,
                               "reason": reason, "duration_s": round(time.monotonic() - started, 3)})
        return refusal

    picker = os.path.expanduser("~/.local/share/blood/bin/lead-next")
    command = shutil.which("lead-next")
    try:
        if not command or not os.path.samefile(command, picker):
            return decision("allow", "picker unavailable")
        if not has_local_reading():
            return decision("allow", "no local reading")
        state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        manual = os.path.exists(os.path.join(state, "steward-checks/allowances/manual"))
        out = subprocess.check_output(
            [picker, "--check-launch", call.tool],
            input=json.dumps(call.args).encode("utf-8"),
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return decision("error", "check failed")
    reason = out.decode("utf-8", "replace").strip()
    if reason:
        return decision("refuse", "redirect", reason)
    if manual:
        return decision("override", "manual")
    return decision("allow", "permitted")


def decide(harness, raw, updates):
    try:
        call = read_call(harness, raw)
    except ValueError as exc:
        vouch_adapter.log_row({"action": "error", "rule": "t3-text-gate", "tool": None, "harness": harness, "cwd": None, "reason": str(exc)})
        return "t3-text-gate: the call was not sent, because its text could not be read: %s. Send it again with plain text in the title and body fields." % exc
    if call is None:
        return None
    if call.tool in STARTS or call.tool == "Agent":
        started = time.monotonic()
        action_id = str(uuid.uuid4())
        if call.tool in STARTS:
            refusal = check_start(call, action_id, started)
            if refusal:
                return refusal
        record = {"action_id": action_id, "rule": "assignment-level", "tool": call.tool, "harness": harness, "changes": []}
        try:
            assignment_input(call, raw, record)
            write_job(call, raw, record)
            updated = call.args if record["changes"] else None
            if updated:
                if harness == "antigravity":
                    updates["overwrite"] = overwrite_args(raw, updated)
                elif harness == "cursor":
                    updates["updated_input"] = cursor_input(raw, updated)
                elif harness == "pi":
                    updates["input"] = updated
                else:
                    output = {"hookEventName": "PreToolUse", "updatedInput": updated}
                    if harness == "codex":
                        output["permissionDecision"] = "allow"
                    updates["hookSpecificOutput"] = output
            record["action"] = "rewrite" if updated else "unchanged"
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
            record.update(action="error", reason=type(exc).__name__)
        vouch_adapter.log_row({**record, "duration_s": round(time.monotonic() - started, 3)})
        return None
    if call.tool == "t3_thread_send":
        folder = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "workflow_clients")
        if not os.path.isfile(os.path.join(folder, "notice_delivery.py")):
            return None
        sys.path.insert(0, folder)
        import notice_delivery
        return notice_delivery.route(call.args)
    return "\n".join(filter(None, (run_check(name, call, check.log, check.on) for name, check in CHECKS.items() if call.tool in check.tools))) or None


def main(argv):
    guard_deadline.arm("T3 text check", DEADLINE_S)
    harness = argv[argv.index("--harness") + 1]
    updates = {}
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    if harness == "antigravity":
        try:
            import caller_limits
            caller_limits.adopt_antigravity_thread(raw)
        except Exception:
            pass  # without the chat the checks below work as they do without a thread
    refusal = decide(harness, raw, updates)
    if not refusal:
        if updates:
            print(json.dumps(updates))
            if harness in ("antigravity", "cursor"):
                return 0
        return PASS
    text, code = vouch_adapter.answer_gate(harness, refusal)
    if text:
        print(text)
    return code


if __name__ == "__main__":
    sys.modules["t3_text_gate"] = sys.modules["__main__"]  # one CheckBroken for this script and the checks that import it
    sys.exit(main(sys.argv[1:]))

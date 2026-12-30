"""Single table of checks, tools, modes and gaps across all five agent programs."""
import argparse
import ast
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

MODES = ("t3", "standalone")
ACCEPTED_CARD = "4c28954e"
BOARD_ITEM_RE = re.compile(r"^[A-Z][A-Z0-9]*-[1-9]\d*$")
OPEN_GROUPS = frozenset({"backlog", "unstarted", "started"})
CLOSED_GROUPS = frozenset({"completed", "cancelled"})


@dataclass(frozen=True)
class Gap:
    reason: str
    item: str | None = None
    card: str | None = None


GUARDS = {
    "refuse-pattern-kill": ("pretooluse", ("refuse_pattern_kill.py", "shell_guard.py", "antigravity_guard.py"), ("shell", "search")),
    "shartifact-vouch": ("pretooluse", ("shartifact_vouch_gate.py", "vouch_adapter.py"), ("shell", "edit", "page")),
    "t3-text-gate": ("pretooluse", ("t3_text_gate.py",), ("public-text", "job-start", "chat", "native-helper")),
    "caller-limits": ("pretooluse", ("caller_limits.py",), "*"),
    "agent-check": ("stop", ("bin/agent-check", "cursor_agent_check.py", "antigravity_agent_check.py"), "*"),
    "role-reminder": ("sessionstart", ("caller_limits.py",), "compact"),
}

CHECK_MODES = {
    "refuse-pattern-kill": MODES,
    "shartifact-vouch": MODES,
    "t3-text-gate/leak": MODES,
    "t3-text-gate/header": MODES,
    "t3-text-gate/job-start": MODES,
    "t3-text-gate/chat": MODES,
    "caller-limits": ("t3",),
    "role-reminder": ("t3",),
    "agent-check/unverified-assertion": MODES,
    "agent-check/cursor-reply-handoff": ("t3",),
}

BEHAVIORAL_CHECKS = tuple(CHECK_MODES)
STOP_RULES = tuple(
    key.removeprefix("agent-check/")
    for key in CHECK_MODES
    if key.startswith("agent-check/") and key != "agent-check/cursor-reply-handoff"
)
T3_TEXT_CHECKS = tuple(
    key.removeprefix("t3-text-gate/")
    for key in CHECK_MODES
    if key.startswith("t3-text-gate/") and key not in ("t3-text-gate/job-start", "t3-text-gate/chat")
)

HOOK_SUPPORT_FILES = frozenset({
    "antigravity_payload.py",
    "bash_rules.py",
    "gh_surface.py",
    "guard_deadline.py",
    "homelab_chat_allowlist.py",
    "parity_table.py",
    "pr_plane_key.py",
    "stop_running_jobs.py",
})

SERVER_TOOLS = {
    "server": (("any-server", "any_tool"),),
    "page": (("shartifacts", "create_artifact"), ("shartifacts", "update_artifact"), ("plane", "page")),
    "job-start": tuple(("t3-code", tool) for tool in ("t3_thread_launch", "create_threads", "delegate_task")),
    "chat": (("t3-code", "t3_thread_send"),),
    "public-text": tuple(("t3-code", tool) for tool in ("pull_request_create", "pull_request_update", "pull_request_respond", "pull_request_review", "create_issue", "comment_on_issue")),
}


def server_tools(form, *others):
    return {kind: (*(form.format(server, tool) for server, tool in tools), *others) for kind, tools in SERVER_TOOLS.items()}


TOOLS = {
    "claude": {"native-helper": ("Agent",), "shell": ("Bash", "Monitor"), "search": ("Glob", "Grep"), "read": ("Read",), "edit": ("Write", "Edit", "NotebookEdit"), **server_tools("mcp__{}__{}")},
    "codex": {"shell": ("Bash",), "edit": ("apply_patch",), **server_tools("mcp__{}__{}"),
              "job-start": (*("mcp__t3_code__" + tool for _, tool in SERVER_TOOLS["job-start"]), "mcp__t3_code_direct__delegate_task"),
              "chat": ("mcp__t3_code__t3_thread_send",),
              "public-text": tuple("mcp__t3_code__" + tool for _, tool in SERVER_TOOLS["public-text"])},
    "cursor": {"shell": ("Shell",), "search": ("Grep",), "read": ("Read",), "edit": ("Write",), **server_tools("MCP:{1}", "CallDynamicTool")},
    "gemini": {
        "shell": ("run_command",),
        "search": ("grep_search", "find_by_name"),
        "read": ("read_file",),
        "edit": ("write_file", "edit_file"),
        **server_tools("mcp_{}_{}", "call_mcp_tool"),
        "job-start": (*("mcp_t3-code_" + tool for _, tool in SERVER_TOOLS["job-start"]), "call_mcp_tool", "mcp_t3-code_tool_call"),
        "chat": ("mcp_t3-code_t3_thread_send", "call_mcp_tool", "mcp_t3-code_tool_call"),
        "public-text": (*("mcp_t3-code_" + tool for _, tool in SERVER_TOOLS["public-text"]), "call_mcp_tool", "mcp_t3-code_tool_call"),
    },
    "pi": {"shell": ('"bash"',), "read": ('"read"',), "edit": ('"write"', '"edit"'), **server_tools("mcp__{}__{}"), "server": ('"mcp__"',),
           "job-start": tuple(tool for _, tool in SERVER_TOOLS["job-start"]),
           "chat": ("t3_thread_send",),
           "public-text": tuple(tool for _, tool in SERVER_TOOLS["public-text"])},
}
HARNESSES = tuple(TOOLS)
PI_TOOLS = {name for names in TOOLS["pi"].values() for name in names}
NO_TOOL = {"cursor": {"Edit"}}

NO_JOBS = "Read-only jobs never start here: the job starter takes only Claude Code and Antigravity for them."

ACCEPTED_GAPS = frozenset({
    ("codex", "caller-limits"),
    ("cursor", "caller-limits"),
    ("pi", "caller-limits"),
    ("cursor", "role-reminder"),
    ("gemini", "role-reminder"),
})

LACKS = {
    "claude": {},
    "codex": {
        "caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),
    },
    "cursor": {
        "caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),
        "role-reminder": Gap(
            reason="Cursor's hook for a shortened history shows the user a message; its text never reaches the agent.",
            card=ACCEPTED_CARD,
        ),
    },
    "gemini": {
        "role-reminder": Gap(
            reason="Antigravity documents no hook that says a history was shortened.",
            card=ACCEPTED_CARD,
        ),
    },
    "pi": {
        "caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),
    },
}

NOT_GUARDS = {
    "pace-check": "personal-only turn-start allowance pacing for the three T3 lead harnesses",
    "passages": "personal-only record-only passage tagging for Main (zero authority)",
    "lead-turn-end": "belongs to a role, on the work computer only",
    "lead_turn_end.py": "the same, in Claude Code",
    "afteragentresponse cursor_agent_check.py": "keeps the reply for the check at the end of the turn, which does not get it in Cursor",
    "coordinator-helper-gate": "the work computer's coordinator only",
    "axon-playbook": "the work computer's coordinator only",
    "playbook-context": "the same, in Claude Code",
    "hook.ts": "the coordinator's own hooks, where its checkout is",
    "hindsight": "recalls memory by itself; elsewhere the agent calls the memory tools, as the instructions say",
    "claude-compat-guard": "for the way Pi reaches Claude models",
    "catalog-overlay-nudge": "for Pi's own model list",
    "auto-compact": "Pi's own way to shorten a history",
    "bash-default-timeout": "Pi's shell has no time limit of its own",
    "goal": "a command for Pi", "inspect-prompt": "a command for Pi", "passage-review": "a command for Pi",
    "learnings-monitor": "off unless asked for", "subagent": "settings of a Pi package", "system-one": "notes on a Pi package",
    "web-search": "a tool Pi does not bring along", "winnow-local": "a tool for Pi",
}


def is_behavioral_key(key):
    return "@" in key


def wiring_lacks(lacks=LACKS):
    return {
        harness: {key: gap for key, gap in entries.items() if not is_behavioral_key(key)}
        for harness, entries in lacks.items()
    }


def behavioral_gap(harness, check, mode, lacks=LACKS):
    entries = lacks.get(harness, {})
    return entries.get(f"{check}@{mode}") or entries.get(check)


def board_items(lacks=LACKS):
    return {gap.item for entries in lacks.values() for gap in entries.values() if isinstance(gap, Gap) and gap.item}


def validate_gaps(lacks=LACKS, *, item_states=None, tools=TOOLS, check_modes=CHECK_MODES):
    problems = []
    for harness, entries in sorted(lacks.items()):
        if harness not in tools:
            problems.append(dict(kind="gap-policy", harness=harness, item="*", detail="unknown harness in LACKS"))
            continue
        for key, gap in sorted(entries.items()):
            if is_behavioral_key(key):
                check, _, mode = key.partition("@")
                if check not in check_modes or mode not in check_modes[check]:
                    problems.append(dict(kind="gap-policy", harness=harness, item=key, detail="behavioral gap key does not match any check@mode in CHECK_MODES"))
                    continue
            if not isinstance(gap, Gap) or not isinstance(gap.reason, str) or not gap.reason.strip():
                problems.append(dict(kind="gap-policy", harness=harness, item=key, detail="gap entry must be a Gap with a non-empty reason"))
                continue
            if gap.card is not None:
                if gap.card != ACCEPTED_CARD or gap.item is not None or (harness, key) not in ACCEPTED_GAPS:
                    problems.append(dict(kind="gap-policy", harness=harness, item=key, detail="only the five accepted gaps from card 4c28954e may omit a board item"))
                continue
            if not isinstance(gap.item, str) or not BOARD_ITEM_RE.fullmatch(gap.item):
                problems.append(dict(kind="gap-policy", harness=harness, item=key, detail="gap requires an open board item key (e.g. AGENT-724)"))
                continue
            if item_states is not None:
                state = item_states.get(gap.item)
                if state == "open":
                    continue
                if state == "closed":
                    problems.append(dict(kind="gap-item-closed", harness=harness, item=key, detail=f"board item {gap.item} is closed; remove or update this gap"))
                elif state == "missing":
                    problems.append(dict(kind="gap-item-missing", harness=harness, item=key, detail=f"board item {gap.item} does not exist"))
                else:
                    problems.append(dict(kind="gap-item-unknown", harness=harness, item=key, detail=f"board item {gap.item} state not known: no answer from Plane"))
    return problems


PARITY_TABLE_REPO_PATH = "dot_local/share/agent-harness/hooks/parity_table.py"


def check_board_items(keys, *, plane_bin=None, timeout_s=90):
    """Query Plane for each board item key. Returns {key: 'open'|'closed'|'missing'|'not known'}."""
    binary = plane_bin or os.environ.get("PLANE_ITEM_BIN") or "plane-item"
    results = {}
    for key in sorted(keys):
        try:
            done = subprocess.run([binary, "show", key, "--no-comments"], capture_output=True, text=True, timeout=timeout_s)
        except (OSError, subprocess.SubprocessError):
            results[key] = "not known"
            continue
        if done.returncode == 3:
            results[key] = "missing"
            continue
        if done.returncode != 0:
            results[key] = "not known"
            continue
        try:
            group = json.loads(done.stdout).get("group")
        except (ValueError, AttributeError):
            results[key] = "not known"
            continue
        if group in OPEN_GROUPS:
            results[key] = "open"
        elif group in CLOSED_GROUPS:
            results[key] = "closed"
        else:
            results[key] = "not known"
    return results


def _eval_string_node(node, env):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in env and isinstance(env[node.id], str):
        return env[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_string_node(node.left, env)
        right = _eval_string_node(node.right, env)
        if left is not None and right is not None:
            return left + right
    return None


def _parse_gap_node(node, env):
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Gap"):
        return None, "gap entry must be a literal Gap(...) call"
    if node.args:
        return None, "Gap(...) in LACKS must use keyword arguments"
    kwargs = {}
    for kw in node.keywords:
        if kw.arg not in ("reason", "item", "card"):
            return None, f"unexpected Gap keyword {kw.arg!r}"
        if isinstance(kw.value, ast.Constant) and kw.value.value is None:
            kwargs[kw.arg] = None
        else:
            val = _eval_string_node(kw.value, env)
            if val is None:
                return None, f"Gap.{kw.arg} must be a string literal or string constant"
            kwargs[kw.arg] = val
    if "reason" not in kwargs or not isinstance(kwargs["reason"], str):
        return None, "Gap(...) must specify a string reason"
    return Gap(reason=kwargs["reason"], item=kwargs.get("item"), card=kwargs.get("card")), None


def _eval_string_tuple(node, env):
    if isinstance(node, ast.Name) and node.id in env and isinstance(env[node.id], tuple):
        return env[node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        items = []
        for elt in node.elts:
            val = _eval_string_node(elt, env)
            if val is None:
                return None
            items.append(val)
        return tuple(items)
    return None


def _references_name(node, target_name):
    return any(isinstance(sub, ast.Name) and sub.id == target_name for sub in ast.walk(node))


def _is_main_guard(stmt):
    if not isinstance(stmt, ast.If) or stmt.orelse:
        return False
    test = stmt.test
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _has_call(node):
    return any(isinstance(sub, ast.Call) for sub in ast.walk(node))


def _parse_lacks_from_source(source_text):
    """Parse LACKS (plus TOOLS keys and CHECK_MODES when present) using AST only (never executes candidate code)."""
    try:
        tree = ast.parse(source_text, filename="parity_table.py")
    except SyntaxError as exc:
        return None, None, None, [dict(kind="gap-policy", harness="*", item="parity_table.py", detail=f"syntax error in parity_table.py: {exc}")]
    env = {}
    lacks_node = None
    tools_node = None
    check_modes_node = None
    problems = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) or _is_main_guard(stmt):
            continue
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            if name == "LACKS":
                if lacks_node is not None:
                    problems.append(dict(kind="gap-policy", harness="*", item="LACKS", detail="LACKS must be assigned once as a literal dict"))
                lacks_node = stmt.value
                continue
            if _references_name(stmt.value, "LACKS") or (lacks_node is not None and _has_call(stmt.value)):
                problems.append(dict(kind="gap-policy", harness="*", item="LACKS", detail="top-level statements after LACKS must not reference LACKS or call functions"))
                continue
            if name == "TOOLS":
                tools_node = stmt.value
                continue
            if name == "CHECK_MODES":
                check_modes_node = stmt.value
                continue
            val = _eval_string_node(stmt.value, env)
            if val is None:
                val = _eval_string_tuple(stmt.value, env)
            if val is not None:
                env[name] = val
        elif lacks_node is not None or _references_name(stmt, "LACKS"):
            problems.append(dict(kind="gap-policy", harness="*", item="LACKS", detail="top-level statements after LACKS must be literal assignments, defs, classes, or __main__"))
    if not isinstance(lacks_node, ast.Dict):
        return None, None, None, problems + [dict(kind="gap-policy", harness="*", item="LACKS", detail="parity_table.py does not define a literal LACKS dict")]
    candidate_lacks = {}
    for h_key, h_val in zip(lacks_node.keys, lacks_node.values):
        harness = _eval_string_node(h_key, env)
        if harness is None or not isinstance(h_val, ast.Dict):
            problems.append(dict(kind="gap-policy", harness="*", item="LACKS", detail="each LACKS harness entry must be a literal string key mapped to a dict"))
            continue
        entries = {}
        for g_key, g_val in zip(h_val.keys, h_val.values):
            key = _eval_string_node(g_key, env)
            if key is None:
                problems.append(dict(kind="gap-policy", harness=harness, item="*", detail="gap key in LACKS must be a string literal"))
                continue
            gap, err = _parse_gap_node(g_val, env)
            if err:
                problems.append(dict(kind="gap-policy", harness=harness, item=key, detail=err))
                continue
            entries[key] = gap
        candidate_lacks[harness] = entries

    candidate_tools = None
    if isinstance(tools_node, ast.Dict):
        parsed_tools = {}
        for k in tools_node.keys:
            name = _eval_string_node(k, env)
            if name is not None:
                parsed_tools[name] = {}
        if parsed_tools:
            candidate_tools = parsed_tools

    candidate_check_modes = None
    if isinstance(check_modes_node, ast.Dict):
        parsed_modes = {}
        for k, v in zip(check_modes_node.keys, check_modes_node.values):
            check_name = _eval_string_node(k, env)
            modes = _eval_string_tuple(v, env)
            if check_name is not None and modes is not None:
                parsed_modes[check_name] = modes
        if parsed_modes:
            candidate_check_modes = parsed_modes

    return candidate_lacks, candidate_tools, candidate_check_modes, problems


def check_table_source_board_items(source_text, *, plane_bin=None, timeout_s=90):
    """Parse a parity_table.py source string without executing it and verify gap board items in Plane."""
    candidate_lacks, candidate_tools, candidate_check_modes, parse_problems = _parse_lacks_from_source(source_text)
    if candidate_lacks is None:
        return {}, parse_problems
    keys = board_items(candidate_lacks)
    item_states = check_board_items(keys, plane_bin=plane_bin, timeout_s=timeout_s) if keys else {}
    problems = parse_problems + validate_gaps(
        candidate_lacks,
        item_states=item_states,
        tools=candidate_tools if candidate_tools is not None else TOOLS,
        check_modes=candidate_check_modes if candidate_check_modes is not None else CHECK_MODES,
    )
    return item_states, problems


def _read_git_table(git_dir, ref):
    verify = subprocess.run(["git", "-C", str(git_dir), "rev-parse", "--verify", f"{ref}^{{commit}}"], capture_output=True, text=True)
    if verify.returncode != 0:
        return None, f"invalid git ref {ref!r} in {git_dir}"
    exists = subprocess.run(["git", "-C", str(git_dir), "cat-file", "-e", f"{ref}:{PARITY_TABLE_REPO_PATH}"], capture_output=True, text=True)
    if exists.returncode != 0:
        return None, None
    shown = subprocess.run(["git", "-C", str(git_dir), "show", f"{ref}:{PARITY_TABLE_REPO_PATH}"], capture_output=True, text=True)
    if shown.returncode != 0:
        return None, f"could not read {ref}:{PARITY_TABLE_REPO_PATH}"
    return shown.stdout, None


def _log_gate_row(ref, outcome, item_states, problems, duration_ms):
    log_env = os.environ.get("PARITY_BOARD_GATE_LOG")
    if log_env:
        log_path = Path(log_env)
    else:
        state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        log_path = state_home / "agent-harness/parity-board-gate.jsonl"
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "id": uuid.uuid4().hex,
        "ref": ref,
        "outcome": outcome,
        "duration_ms": duration_ms,
        "board_items": item_states,
        "problems": [{"kind": p["kind"], "harness": p["harness"], "item": p["item"], "detail": p["detail"]} for p in problems],
    }
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify board items named as gap exceptions in parity_table.py.")
    parser.add_argument("--check-board-items", action="store_true", required=True)
    parser.add_argument("--git-dir", type=Path, required=True)
    parser.add_argument("--ref", required=True)
    args = parser.parse_args(argv)
    started = time.monotonic()

    source_text, err = _read_git_table(args.git_dir, args.ref)
    if err:
        problem = dict(kind="git-read", harness="*", item=PARITY_TABLE_REPO_PATH, detail=err)
        _log_gate_row(args.ref, "refused", {}, [problem], int((time.monotonic() - started) * 1000))
        print(f"parity_table.py: {err}", file=sys.stderr)
        return 1
    if source_text is None:
        return 0

    item_states, problems = check_table_source_board_items(source_text)
    _log_gate_row(args.ref, "refused" if problems else "ok", item_states, problems, int((time.monotonic() - started) * 1000))
    for problem in problems:
        print(f"parity_table.py: {problem['harness']}/{problem['item']} ({problem['kind']}): {problem['detail']}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())

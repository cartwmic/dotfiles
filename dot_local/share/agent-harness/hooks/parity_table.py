"""Single table of checks, tools, modes and gaps across all five agent programs."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys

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
    "t3-text-gate": ("pretooluse", ("t3_text_gate.py",), ("public-text", "job-start", "chat")),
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
    "claude": {"shell": ("Bash", "Monitor"), "search": ("Glob", "Grep"), "read": ("Read",), "edit": ("Write", "Edit", "NotebookEdit"), **server_tools("mcp__{}__{}")},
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


def check_table_source_board_items(source_text, *, plane_bin=None, timeout_s=90):
    """Load a parity_table.py source string and verify all referenced gap board items in Plane."""
    ns = {}
    try:
        exec(compile(source_text, "parity_table.py", "exec"), ns)
    except Exception as exc:
        return {}, [dict(kind="gap-policy", harness="*", item="parity_table.py", detail=f"could not load parity_table.py: {type(exc).__name__}: {exc}")]
    raw_lacks = ns.get("LACKS")
    if not isinstance(raw_lacks, dict):
        return {}, [dict(kind="gap-policy", harness="*", item="LACKS", detail="parity_table.py does not define a LACKS dict")]
    gap_cls = ns.get("Gap")
    candidate_lacks = {}
    for harness, entries in raw_lacks.items():
        if not isinstance(entries, dict):
            return {}, [dict(kind="gap-policy", harness=str(harness), item="*", detail="LACKS harness entry must be a dict")]
        candidate_lacks[harness] = {
            key: Gap(reason=gap.reason, item=gap.item, card=gap.card)
            if isinstance(gap_cls, type) and isinstance(gap, gap_cls) else gap
            for key, gap in entries.items()
        }
    keys = board_items(candidate_lacks)
    item_states = check_board_items(keys, plane_bin=plane_bin, timeout_s=timeout_s) if keys else {}
    candidate_tools = ns.get("TOOLS") if isinstance(ns.get("TOOLS"), dict) else TOOLS
    candidate_check_modes = ns.get("CHECK_MODES") if isinstance(ns.get("CHECK_MODES"), dict) else CHECK_MODES
    return item_states, validate_gaps(candidate_lacks, item_states=item_states, tools=candidate_tools, check_modes=candidate_check_modes)


def _read_git_table(git_dir, ref, repo_path):
    verify = subprocess.run(["git", "-C", str(git_dir), "rev-parse", "--verify", f"{ref}^{{commit}}"], capture_output=True, text=True)
    if verify.returncode != 0:
        return None, f"invalid git ref {ref!r} in {git_dir}"
    exists = subprocess.run(["git", "-C", str(git_dir), "cat-file", "-e", f"{ref}:{repo_path}"], capture_output=True, text=True)
    if exists.returncode != 0:
        return None, None
    shown = subprocess.run(["git", "-C", str(git_dir), "show", f"{ref}:{repo_path}"], capture_output=True, text=True)
    if shown.returncode != 0:
        return None, f"could not read {ref}:{repo_path}"
    return shown.stdout, None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify board items named as gap exceptions in parity_table.py.")
    parser.add_argument("--check-board-items", action="store_true", required=True)
    parser.add_argument("--git-dir", type=Path)
    parser.add_argument("--ref")
    parser.add_argument("--repo-path", default=PARITY_TABLE_REPO_PATH)
    parser.add_argument("--file")
    args = parser.parse_args(argv)

    if args.file is not None:
        try:
            source_text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"parity_table.py: could not read {args.file}: {exc}", file=sys.stderr)
            return 1
    elif args.git_dir is not None and args.ref is not None:
        source_text, err = _read_git_table(args.git_dir, args.ref, args.repo_path)
        if err:
            print(f"parity_table.py: {err}", file=sys.stderr)
            return 1
        if source_text is None:
            return 0
    else:
        parser.error("provide either --file PATH or both --git-dir DIR and --ref SHA")

    _, problems = check_table_source_board_items(source_text)
    for problem in problems:
        print(f"parity_table.py: {problem['harness']}/{problem['item']} ({problem['kind']}): {problem['detail']}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())

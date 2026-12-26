"""Single table of checks, tools, modes and gaps across all five agent programs."""
from dataclasses import dataclass
import re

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
    "agent-check/quantitative-show-work": MODES,
    "agent-check/empty-promise": MODES,
    "agent-check/empty-promise-backed": ("t3",),
    "agent-check/cursor-reply-handoff": ("t3",),
}

BEHAVIORAL_CHECKS = tuple(CHECK_MODES)
STOP_RULES = tuple(
    key.removeprefix("agent-check/")
    for key in CHECK_MODES
    if key.startswith("agent-check/") and key not in ("agent-check/empty-promise-backed", "agent-check/cursor-reply-handoff")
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
SEARCH = "Open, small. Its own search tool is not shown to the check, so a search over the whole home folder can slow the computer."

ACCEPTED_GAPS = frozenset({
    ("codex", "caller-limits"),
    ("cursor", "caller-limits"),
    ("pi", "caller-limits"),
    ("cursor", "role-reminder"),
    ("gemini", "role-reminder"),
})

LACKS = {
    "claude": {
        "shartifact-vouch/Monitor": Gap(
            reason="Open, small. The Monitor tool also runs commands, and the page check is shown only the Bash tool. Its script skips Monitor too, so both need the change.",
            item="AGENT-566",
        ),
    },
    "codex": {
        "shartifact-vouch/apply_patch": Gap(
            reason="Open. Its edit tool can make the file that switches the page check off.",
            item="AGENT-566",
        ),
        "caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),
        "agent-check/empty-promise@standalone": Gap(
            reason="Standalone Codex only counts empty promises until same-turn edits can be verified.",
            item="AGENT-724",
        ),
    },
    "cursor": {
        "refuse-pattern-kill/Grep": Gap(reason=SEARCH, item="AGENT-566"),
        "caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),
        "role-reminder": Gap(
            reason="Cursor's hook for a shortened history shows the user a message; its text never reaches the agent.",
            card=ACCEPTED_CARD,
        ),
        "agent-check/empty-promise@t3": Gap(
            reason="Cursor inside T3 only counts empty promises until edit evidence and reply handoff are verified.",
            item="AGENT-724",
        ),
        "agent-check/empty-promise@standalone": Gap(
            reason="Standalone Cursor only counts empty promises until same-turn edits can be verified.",
            item="AGENT-724",
        ),
        "agent-check/cursor-reply-handoff@t3": Gap(
            reason="Cursor live turns can reach Stop with no saved reply file (no-reply-file), silencing all Stop rules.",
            item="AGENT-724",
        ),
    },
    "gemini": {
        "refuse-pattern-kill/grep_search": Gap(reason=SEARCH, item="AGENT-566"),
        "refuse-pattern-kill/find_by_name": Gap(reason=SEARCH, item="AGENT-566"),
        "role-reminder": Gap(
            reason="Antigravity documents no hook that says a history was shortened.",
            card=ACCEPTED_CARD,
        ),
    },
    "pi": {
        "caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),
        "agent-check/empty-promise@standalone": Gap(
            reason="Standalone Pi only counts empty promises until same-turn edits can be verified.",
            item="AGENT-724",
        ),
        "agent-check/empty-promise-backed@t3": Gap(
            reason="Pi inside T3 records file_change without diffStr, so backed edits are wrongly refused.",
            item="AGENT-724",
        ),
    },
}

NOT_GUARDS = {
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


def validate_gaps(lacks=LACKS, *, item_states=None):
    problems = []
    for harness, entries in sorted(lacks.items()):
        if harness not in TOOLS:
            problems.append(dict(kind="gap-policy", harness=harness, item="*", detail="unknown harness in LACKS"))
            continue
        for key, gap in sorted(entries.items()):
            if is_behavioral_key(key):
                check, _, mode = key.partition("@")
                if check not in CHECK_MODES or mode not in CHECK_MODES[check]:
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

"""Checked launch for the dedicated personal Codex seats (lead and builder). AGENT-41 run 4, Slice 1.

This is the decision core. It is pure: no file, environment or process access. The launcher adapter gathers the facts (environment,
seat home, the recorded binary and its digest, manifest, the pinned app-server's hook list, the reviewed capability file, the reviewed role policy,
the trust record) and passes them in. Only reviewed names may appear in a refusal reason. Untrusted text (an event name from hooks/list,
a path in the candidate home, a seat name given on the command line) is never echoed.

The checks run in order and stop at the first failure. A missing or unknown fact is a refusal, never a pass. Nothing is cached across
launches: each call decides from the facts it is given.

#1562 (accepted for the personal Astra lead and builder only): hook integrity is checked here at launch. A hook changed or removed
after a successful launch, in an already running process, is not detected. Every allow reports that limit.
"""
import dataclasses
import os
import re
from typing import Callable, Dict, FrozenSet, Mapping, Optional, Sequence, Tuple

SEATS = ("lead", "builder")
REFUSED_EXIT = 78
POST_LAUNCH_LIMIT = (
    "hook integrity after a successful launch is not checked (#1562, accepted for personal Astra lead and builder): "
    "a hook changed or removed in an already running process is not detected"
)

# Reviewed role policy: the controls a generated Codex seat must prove at LAUNCH (Coordinator #5801). These are the six binary hook
# checks, each observed from the hook's own decision. The adapter reads this constant, never the capability file, so a capability file
# cannot declare its own requirements. Each name is a control in the reviewed capability file.
REQUIRED_CONTROLS = frozenset({
    "shell_pre_tool_use", "patch_pre_tool_use", "mcp_pre_tool_use",
    "prompt_refuse", "stop_block", "session_start",
})
# Required before merge and before switch, for both roles, and NOT at launch: they can only be observed in the session a launch starts,
# so requiring them at launch would make the launch depend on its own result. Not read by the launch decision.
PRE_SWITCH_CONTROLS = frozenset({"tool_classes", "mcp_scope", "skills", "effort"})

SHA256_HOOK_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


@dataclasses.dataclass(frozen=True)
class Registration:
    """One reviewed hook registration, the requirement it fills. `key` is a reviewed label, unique per requirement (two PreToolUse
    registrations have two labels). `matcher` is None only where the reviewed registration is unfiltered; it is never read as "*".
    `source` is the reviewed path of the seat's hooks.json."""
    key: str
    event_name: str
    matcher: Optional[str]
    command: str
    source: str


@dataclasses.dataclass(frozen=True)
class Facts:
    """Plain values gathered by the adapter. None means the adapter could not establish the value."""
    seat: str
    t3_seat: Optional[str]
    coordinator_seat: Optional[str]
    generated: FrozenSet[str]
    codex_home: Optional[str]
    expected_home: str
    lock_seat: Optional[str]
    binary_sha256: Optional[str]
    trust_sha256: Optional[str]
    reviewed_shas: FrozenSet[str]
    manifest_problems: Tuple[str, ...]
    hooks_problems: Tuple[str, ...]
    proven: FrozenSet[str]
    required: FrozenSet[str]


@dataclasses.dataclass(frozen=True)
class Decision:
    allowed: bool
    check: str
    reason: str
    post_launch_limit: Optional[str] = None


def _refuse(check: str, reason: str) -> Decision:
    return Decision(False, check, reason)


def pre_hooks(f: Facts) -> Optional[Decision]:
    """Identity, home, binary and manifest. The adapter runs these before it starts the pinned app-server: a refusal here means no
    process is started and no hook is read. Returns None when all four pass."""
    if f.seat not in SEATS:
        return _refuse("identity", "not a dedicated seat")
    if f.t3_seat != f.seat:
        return _refuse("identity", "T3_SEAT does not name the seat")
    if f.coordinator_seat != f.seat:
        return _refuse("identity", "COORDINATOR_SEAT does not name the seat")
    if f.seat not in f.generated:
        return _refuse("identity", "no rendered enabled instance for the seat")

    if f.codex_home != f.expected_home:
        return _refuse("home", "CODEX_HOME is not the seat's home")
    if f.lock_seat != f.seat:
        return _refuse("home", "seat.lock does not name the seat")

    if f.binary_sha256 is None:
        return _refuse("pin", "pinned binary is missing")
    if f.trust_sha256 != f.binary_sha256:
        return _refuse("pin", "trust state does not name the pinned binary")
    if f.binary_sha256 not in f.reviewed_shas:
        return _refuse("pin", "pinned digest is not in the reviewed capability file")

    if f.manifest_problems:
        return _refuse("manifest", f.manifest_problems[0])
    return None


def decide(f: Facts) -> Decision:
    refusal = pre_hooks(f)
    if refusal is not None:
        return refusal
    if f.hooks_problems:
        return _refuse("hooks", f.hooks_problems[0])

    if not f.required:
        return _refuse("capabilities", "no required controls declared")
    missing = sorted(f.required - f.proven)
    if missing:
        return _refuse("capabilities", "required control %s is not proven for this digest" % missing[0])

    return Decision(True, "ok", "all checks passed", POST_LAUNCH_LIMIT)


# Reviewed role policy: what every generated Codex seat's manifest must name (AGENT-41 run 4, Slice 1). Files and trees are checked
# by name here, so a manifest that leaves one out refuses even when the home it describes matches. The skills tree and config.toml
# are required. Both are rendered: the skills tree by run_after_92_codex_seat_skills.sh.tmpl, config.toml by .chezmoitemplates/codex_seat_config. Whether a live session loads them is not yet observed (see CONTRACT.md).
REQUIRED_FILES = ("AGENTS.md", "config.toml", "hooks.json", "rules/agent-guard.rules", "seat.lock")
REQUIRED_TREES = ("rules", "skills")

# The dependencies each seat needs (AGENT-41 run 4): installed paths relative to the account home. There is no list here. The manifest
# carries each seat's list, rendered from the one inventory (dot_local/share/agent-harness/seats/codex-seat-dependencies.json), so this
# module never maps source names and never reads the source tree. A listed dependency the manifest does not name at its absolute path
# refuses the launch.
def dependency_problems(required, files: Dict[str, str], home: str) -> Tuple[str, ...]:
    """Each dependency the manifest's own list names that the manifest does not name at its absolute path under `home`. The reason is
    fixed and names only the installed path. A manifest with no list refuses: nothing is passed on an empty list."""
    if not isinstance(required, (list, tuple)) or not required:
        return ("the manifest names no dependency list",)
    return tuple(
        "required dependency missing from the manifest: %s" % rel
        for rel in required
        if os.path.join(home, rel) not in files
    )


# The argument lists the seat route execs (AGENT-41 run 4). Only T3's own forms, each exact, by parity's ruling. Evidence: the installed T3
# runtime, byte 129673867 (the --version and `app-server --help` probes) and byte 124650312 (codexAppServerArgs: `app-server`, then
# `-c thread_unload_delay_secs=0`, then the instance's launch args; a seat instance has none). The operator --check is read by the
# wrapper and never forwarded. One-shot `exec` is refused: it turns the hook features off, so no managed seat may run it.
ROUTE_ARGS = frozenset({
    ("--version",),
    ("app-server", "--help"),
    ("app-server",),
    ("app-server", "-c", "thread_unload_delay_secs=0"),
})


def argument_refused(args: Sequence[str]) -> bool:
    """True unless the argument list is exactly one of the seat route's forms. No argument is refused: it would start the interactive
    TUI. An extra token, a second -c, another subcommand or any other flag is refused."""
    return tuple(args) not in ROUTE_ARGS


def required_problems(files: Dict[str, str], trees) -> Tuple[str, ...]:
    """The required files and trees a manifest does not name. Fixed reasons that echo only reviewed names."""
    out = []
    for name in REQUIRED_FILES:
        if name not in files:
            out.append("required file missing from the manifest: %s" % name)
    for name in REQUIRED_TREES:
        if name not in trees:
            out.append("required tree missing from the manifest: %s" % name)
    return tuple(out)


def manifest_problems(expected: Dict[str, str], actual: Dict[str, str]) -> Tuple[str, ...]:
    """Compare the reviewed manifest with what was found. Each value is content and mode together, so a mode change is a mismatch.
    Expected names are reviewed; a file found but not expected is reported without its name."""
    if not expected:
        return ("the manifest has no entries",)
    out = []
    for path in sorted(expected):
        if path not in actual:
            out.append("missing %s" % path)
        elif actual[path] != expected[path]:
            out.append("digest or mode mismatch %s" % path)
    if set(actual) - set(expected):
        out.append("unexpected file in a managed tree")
    return tuple(out)


def _text(value, resolve: Callable[[str], str]) -> Optional[str]:
    return resolve(value) if isinstance(value, str) else None


def same_registration(r: Registration, h: dict, resolve: Callable[[str], str]) -> bool:
    """True when hook h is the reviewed registration r: the same event, command, matcher, source file and key location. Nothing else
    decides identity, so two correct registrations for one event stay two."""
    if h.get("eventName") != r.event_name or h.get("command") != r.command or h.get("matcher") != r.matcher:
        return False
    if _text(h.get("sourcePath"), resolve) != resolve(r.source):
        return False
    key = h.get("key")
    return isinstance(key, str) and key.startswith(resolve(r.source) + ":")


def _attributes(r: Registration, h: dict, recorded: Optional[Mapping[str, Tuple[str, str]]]) -> Tuple[str, ...]:
    """Checks on a hook already matched to r. Trust is "trusted" only; "managed" is refused. The hash must be sha256 with 64 lowercase
    hex digits. When a trust record is given, the key and hash must be exactly the ones recorded for r at trust time."""
    out = []
    if h.get("handlerType") != "command" or h.get("enabled") is not True or h.get("isManaged") is not False:
        out.append("handler is not an enabled user command %s" % r.key)
    current = h.get("currentHash")
    if not isinstance(current, str) or not SHA256_HOOK_HASH.match(current):
        out.append("registration hash is not a sha256 %s" % r.key)
    if h.get("trustStatus") != "trusted":
        out.append("registration is not trusted %s" % r.key)
    if recorded is not None:
        want = recorded.get(r.key)
        if want is None:
            out.append("no trusted record for registration %s" % r.key)
        elif want != (h.get("key"), h.get("currentHash")):
            out.append("registration differs from its trusted record %s" % r.key)
    return tuple(out)


def hooks_problems(expected: Sequence[Registration], entries, cwd: str,
                   resolve: Callable[[str], str] = lambda path: path,
                   recorded: Optional[Mapping[str, Tuple[str, str]]] = None) -> Tuple[str, ...]:
    """Check the pinned app-server's hooks/list against the reviewed registrations, one to one, before any normalisation.

    Each reviewed registration must match exactly one listed hook, by event, command, matcher, source file and key location. A hook
    may serve one requirement only. A requirement with no match is missing, one with two is duplicated, a hook serving two is reused,
    and a listed hook that serves none is unexpected. Then each matched hook is checked for handler, enabled, not managed, trust
    "trusted", a sha256 hash and, when `recorded` is given (the launch path), the key and hash recorded at trust time. The core does no
    file access: `resolve` is the adapter's realpath, and `recorded` maps a registration key to (key, currentHash).

    Problems name reviewed keys only, never untrusted text."""
    if not expected:
        return ("no expected registrations",)
    if not isinstance(entries, (list, tuple)) or not entries:
        return ("hooks/list returned no entries",)
    want_cwd = resolve(cwd)
    hooks = []
    problems = []
    for entry in entries:
        if not isinstance(entry, dict):
            return ("malformed hooks/list entry",)
        if _text(entry.get("cwd"), resolve) != want_cwd:
            problems.append("hooks/list entry is for another folder")
        if entry.get("errors") or entry.get("warnings"):
            problems.append("hooks/list reports errors or warnings")
        listed = entry.get("hooks") or []
        if not isinstance(listed, list) or not all(isinstance(h, dict) for h in listed):
            return ("malformed hooks/list entry",)
        hooks.extend(listed)

    matches = {}
    for r in expected:
        matched = [h for h in hooks if same_registration(r, h, resolve)]
        matches[r.key] = matched
        if not matched:
            problems.append("missing registration %s" % r.key)
        elif len(matched) > 1:
            problems.append("duplicate registration %s" % r.key)

    served = {}
    for r in expected:
        if len(matches[r.key]) == 1:
            served.setdefault(id(matches[r.key][0]), []).append(r.key)
    for keys in served.values():
        if len(keys) > 1:
            problems.append("reused registration %s" % keys[0])
    if any(id(h) not in served for h in hooks):
        problems.append("unexpected registration")

    for r in expected:
        if len(matches[r.key]) == 1:
            problems.extend(_attributes(r, matches[r.key][0], recorded))
    return tuple(problems)


def is_sha256_hex(value) -> bool:
    return isinstance(value, str) and SHA256_HEX.match(value) is not None


def log_record(record_id: str, utc: str, decision: Decision, seat: str, binary_sha256: Optional[str], duration_ms: int) -> dict:
    allowed = decision.allowed
    return {
        "id": record_id,
        "utc": utc,
        "action": "launch",
        "seat": seat,
        "binary_sha256": binary_sha256,
        "outcome": "allow" if allowed else "refuse",
        "reason": "ok" if allowed else "%s: %s" % (decision.check, decision.reason),
        "exit": 0 if allowed else REFUSED_EXIT,
        "duration_ms": duration_ms,
    }


def refusal_line(decision: Decision) -> str:
    return "codex-seat-launch: refused: %s: %s" % (decision.check, decision.reason)

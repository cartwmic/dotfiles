#!/usr/bin/env python3
"""Seat guard: allow or deny one tool call for a seat, from seats.json (the seat policy, read by seat_policy.py beside this file).

Hook use: python3 -I seat_guard.py --harness claude|cursor|codex|pi [--seat S]   (the harness's payload on stdin)
Codex (AGENT-41 run 4): a Codex seat home passes --seat lead or --seat builder as a literal, so the role is bound by the home, not by the
environment alone; an unknown tool name fails closed through the policy kernel. The answer is one line, seat-guard:allow or seat-guard:deny
<fixed rule token>, which codex_seat_guard_command reads; that wrapper writes Codex's native deny JSON itself (exit 0).
Replay:   python3 -I seat_guard.py --replay ID   (re-decides one logged call from its log line; exit 0 same, 1 differs, 2 unknown id,
          3 policy changed since the call, 4 not replayable)
The seat is COORDINATOR_SEAT. With --seat S the env value must be exactly S (else seat_mismatch). With no seat at all this is an owner session: allow.
Fails closed: with a seat set, anything that goes wrong denies (rule crash, or policy_problem when seats.json does not check).
Log: one JSON line per decision to $SEAT_GUARD_LOG or $XDG_STATE_HOME/agent-harness/seat-guard.jsonl. Tool input and bodies are never logged.
Mappers (mappers/<harness>.py) turn a harness payload into a tool name and answer in the harness's shape. Unknown names pass through unchanged.
"""
import sys

sys.dont_write_bytecode = sys.pycache_prefix is None  # bytecode is written only under the hook's -X pycache_prefix (outside the deployed folder)

import json
import os
import re
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:  # python3 -I drops the script folder from sys.path; the kernel and the mappers load from here
    sys.path.insert(0, HERE)

HARNESSES = ("claude", "cursor", "codex", "pi")
REPLAYABLE = ("unknown_seat", "allowed_class", "not_allowed_class", "deny_class", "default_allow", "codex_unknown_tool", "mcp_scope")
CODEX_SEATS = ("lead", "builder")  # the only literal seats a Codex home is built for
CODEX_ALLOW = "seat-guard:allow"  # the one-line protocol the Codex wrapper checks; anything else is a refusal
CODEX_DENY = "seat-guard:deny "
CODEX_RULE = re.compile(r"[a-z_]{1,40}")  # a fixed rule token, never free text
CTX = {"logged": False, "written": False, "code": None, "env_seat": "", "t3_seat": "", "seat_flag": None, "harness": None, "seat": None}


def log_path():
    return os.environ.get("SEAT_GUARD_LOG") or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
                                                           "agent-harness", "seat-guard.jsonl")


def wall_ms():
    """Milliseconds since the hook shell started (SEAT_GUARD_T0, epoch ns from `date +%s%N`), or None when it is missing or not GNU date output."""
    t0 = os.environ.get("SEAT_GUARD_T0") or ""
    if not t0.isdigit():
        return None
    value = (time.time_ns() - int(t0)) / 1e6
    return round(value, 3) if 0 <= value <= 3600000 else None


def write_log(record):
    """One JSON line in one os.write on an O_APPEND descriptor, so parallel hooks never interleave. A write error never changes the outcome."""
    try:
        data = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
        path = log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception:
        pass


def _answer(harness, outcome, reason):
    """The deny writer this file carries, used when the mapper is not loaded: the same shapes as mappers/*.py answer()."""
    if harness == "codex":  # Codex's one-line protocol (codex_line); the wrapper writes Codex's native deny itself
        return codex_answer(outcome, reason.split(":", 1)[0])
    if harness == "cursor":
        if outcome == "deny":
            return json.dumps({"permission": "deny", "user_message": reason, "agent_message": reason}) + "\n", "", 0
        return "", "", 1
    if outcome == "deny":
        return "", "seat guard: " + reason + "\n", 2
    return "", "", 0


def codex_line(outcome, rule):
    """The one line the Codex wrapper reads. Only a decision of allow writes the allow marker. Any other decision, whatever the mapper or the
    kernel returned, writes the deny marker and a fixed rule token. The rule text stays in the log, so no guard text reaches Codex."""
    if outcome == "allow":
        return CODEX_ALLOW + "\n"
    token = rule if isinstance(rule, str) and CODEX_RULE.fullmatch(rule) else "refused"
    return CODEX_DENY + token + "\n"


def codex_answer(outcome, rule):
    """Codex's answer: the one-line protocol the wrapper reads, exit 0. The wrapper, not this file, writes Codex's native deny JSON."""
    return codex_line(outcome, rule), "", 0


def emit(out, err, code):
    if not CTX["written"]:
        CTX["written"], CTX["code"] = True, code
        if out:
            sys.stdout.write(out)
            sys.stdout.flush()
        if err:
            sys.stderr.write(err)
            sys.stderr.flush()
    return CTX.get("code", code)


def record(harness, seat, outcome, rule, reason, raw, mapped, cls, sha, started):
    line = {"id": str(uuid.uuid4()), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": "tool", "seat": seat,
            "harness": harness, "tool": raw, "mapped": mapped, "class": cls, "outcome": outcome, "rule": rule,
            "reason": reason[:512], "policy_sha": sha, "duration_ms": round((time.monotonic() - started) * 1000, 3), "wall_ms": wall_ms()}
    write_log(line)
    CTX["logged"] = True
    return line


def parse_args(argv):
    opts = {"harness": None, "seat": None}
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag not in ("--harness", "--seat") or i + 1 >= len(argv):
            raise ValueError("usage: seat_guard.py --harness claude|cursor|codex|pi [--seat S] | --replay ID")
        opts[flag[2:]] = argv[i + 1]
        i += 2
    return opts


def peek_name(text):
    """The tool_name field only, for the log of a call that is not decided (never the input)."""
    try:
        data = json.loads(text)
        name = data.get("tool_name") if isinstance(data, dict) else None
        return name if isinstance(name, str) else None
    except Exception:
        return None


def kernel():
    import seat_policy  # the deployed kernel beside this file (REPO is None there)
    return seat_policy


def mcp_in_scope(policy, seat, name):
    """An MCP name whose server the seat's MCP scope lists (mcp__<server>__<tool>). Only this server check is made; the tool itself is not classed."""
    parts = name.split("__")
    if len(parts) < 3 or parts[0] != "mcp" or not parts[1]:
        return False
    scope = policy["mcp_scopes"].get(policy["seats"][seat]["mcp_scope"]) or {}
    return parts[1] in (scope.get("servers") or [])


def judge_codex(policy_module, policy, seat, mapped):
    """The Codex decision for one mapped name: the shared kernel first. A name no class covers is refused, except an MCP tool of a server in
    the seat's MCP scope (scoped hindsight, shartifacts and Plane calls). The kernel's default_allow is never the Codex answer for an
    unclassified name."""
    outcome, cls, reason = policy_module.decide(policy, seat, "codex", mapped)
    if outcome == "allow" and cls is None:
        if mcp_in_scope(policy, seat, mapped):
            return "allow", None, "mcp_scope: %s is an MCP server in %s's scope" % (mapped, seat)
        return "deny", None, "codex_unknown_tool: %s is not classified for %s, so it is refused" % (mapped, seat)
    return outcome, cls, reason


def judge(harness, policy_module, policy, seat, mapped):
    """The one decision for a call. Replay calls it too, so a logged Codex call is re-decided by the same rule."""
    if harness == "codex":
        return judge_codex(policy_module, policy, seat, mapped)
    return policy_module.decide(policy, seat, harness, mapped)


def load_mapper(harness):
    import importlib.util
    path = os.path.join(HERE, "mappers", harness + ".py")
    spec = importlib.util.spec_from_file_location("seat_guard_mapper_" + harness, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def owner(harness, started, raw_text):
    """No seat set: allow. The call is logged with its tool name (rule owner)."""
    name = peek_name(raw_text)
    record(harness, "", "allow", "owner", "owner: no seat is set (COORDINATOR_SEAT is empty)", name, name, None, None, started)
    out, err, code = _answer(harness or "claude", "allow", "")
    return emit(out, err, code)


def deny(harness, seat, rule, reason, raw, mapped, cls, sha, started, mod):
    record(harness, seat, "deny", rule, reason, raw, mapped, cls, sha, started)
    if harness == "codex":  # never a mapper's JSON: the Codex answer is the one-line protocol, even when a mapper is loaded
        out, err, code = codex_answer("deny", rule)
    else:
        out, err, code = mod.answer("deny", reason) if mod else _answer(harness, "deny", reason)
    return emit(out, err, code)


def run_codex(seat, raw_text, started):
    """A Codex call. The seat is the home's literal seat, and both COORDINATOR_SEAT and T3_SEAT must name it exactly. A missing seat, an
    unknown seat or a mismatch is a refusal; so is any name the policy does not classify."""
    name = peek_name(raw_text)
    if seat not in CODEX_SEATS:
        return deny("codex", seat or "", "unknown_seat", "unknown_seat: the Codex seat is lead or builder, not %r" % (seat,), name, name,
                    None, None, started, None)
    if CTX["env_seat"] != seat or CTX["t3_seat"] != seat:
        return deny("codex", seat, "seat_mismatch", "seat_mismatch: --seat %s but COORDINATOR_SEAT is %r and T3_SEAT is %r"
                    % (seat, CTX["env_seat"], CTX["t3_seat"]), name, name, None, None, started, None)
    CTX["seat"] = seat
    mod = load_mapper("codex")
    payload = json.loads(raw_text)
    raw, mapped = mod.read(payload)
    policy_module = kernel()
    try:
        policy = policy_module.check(policy_module.load(os.path.join(HERE, "seats.json")))
    except Exception as error:  # a missing, unparsable or inconsistent seats.json
        return deny("codex", seat, "policy_problem", "policy_problem: %s" % type(error).__name__ + ": " + str(error)[:300],
                    raw, mapped, None, None, started, mod)
    try:
        sha = policy_module.policy_sha(os.path.join(HERE, "seats.json"))
    except Exception:
        sha = None
    outcome, cls, reason = judge_codex(policy_module, policy, seat, mapped)
    if outcome == "allow":
        refusal = mod.browse_rule(payload, mapped)
        if refusal:
            return deny("codex", seat, refusal, refusal, raw, mapped, cls, sha, started, mod)
    rule = reason.split(":", 1)[0]
    record("codex", seat, outcome, rule, reason, raw, mapped, cls, sha, started)
    out, err, code = codex_answer(outcome, rule)  # the decision alone sets the answer; the mapper's output never does
    return emit(out, err, code)


def run(argv, started):
    opts = parse_args(argv)
    harness = opts["harness"]
    CTX["harness"], CTX["seat_flag"] = harness, opts["seat"]
    env_seat = CTX["env_seat"]
    raw_text = sys.stdin.read() if not sys.stdin.isatty() else ""
    if harness == "codex":  # no owner fallback: a Codex home always names its literal seat
        return run_codex(opts["seat"], raw_text, started)
    if opts["seat"] is None and env_seat == "":
        return owner(harness, started, raw_text)
    seat = opts["seat"] if opts["seat"] is not None else env_seat
    CTX["seat"] = seat
    if opts["seat"] is not None and env_seat != opts["seat"]:
        name = peek_name(raw_text)
        return deny(harness, seat, "seat_mismatch", "seat_mismatch: --seat %s but COORDINATOR_SEAT is %r" % (opts["seat"], env_seat),
                    name, name, None, None, started, None)
    if harness not in HARNESSES:
        raise ValueError("unknown harness %r" % harness)
    mod = load_mapper(harness)
    raw, mapped = mod.read(json.loads(raw_text))
    policy_module = kernel()
    try:
        policy = policy_module.check(policy_module.load(os.path.join(HERE, "seats.json")))  # this folder's file, whichever kernel loaded
    except Exception as error:  # a missing, unparsable or inconsistent seats.json
        return deny(harness, seat, "policy_problem", "policy_problem: %s" % type(error).__name__ + ": " + str(error)[:300],
                    raw, mapped, None, None, started, mod)
    try:
        sha = policy_module.policy_sha(os.path.join(HERE, "seats.json"))
    except Exception:
        sha = None
    outcome, cls, reason = policy_module.decide(policy, seat, harness, mapped)
    rule = reason.split(":", 1)[0]
    record(harness, seat, outcome, rule, reason, raw, mapped, cls, sha, started)
    out, err, code = mod.answer(outcome, reason)
    return emit(out, err, code)


def replay(rid):
    found = None
    try:
        with open(log_path(), encoding="utf-8") as f:
            for text in f:
                try:
                    line = json.loads(text)
                except ValueError:
                    continue
                if isinstance(line, dict) and line.get("id") == rid:
                    found = line
    except OSError:
        found = None
    if found is None:
        print("unknown id: %s" % rid, file=sys.stderr)
        return 2
    rule = found.get("rule")
    if found.get("kind") != "tool" or rule not in REPLAYABLE or not found.get("policy_sha"):
        print("not replayable: %s" % rule, file=sys.stderr)
        return 4
    policy_module = kernel()
    path = os.path.join(HERE, "seats.json")
    if policy_module.policy_sha(path) != found["policy_sha"]:
        print("policy changed since the call", file=sys.stderr)
        return 3
    policy = policy_module.check(policy_module.load(path))
    outcome, _, reason = judge(found["harness"], policy_module, policy, found["seat"], found["mapped"])
    print("logged:   %s (%s)" % (found["outcome"], rule))
    print("replayed: %s (%s)" % (outcome, reason.split(":", 1)[0]))
    return 0 if outcome == found["outcome"] else 1


def crash(error):
    """Anything that raised: deny when a seat is set (rule crash), else the owner answer. Only the exception's type is written, never its text."""
    harness = CTX["harness"] if CTX["harness"] in HARNESSES else "claude"
    seat = CTX["seat"] if CTX["seat"] is not None else (CTX["seat_flag"] or CTX["env_seat"])
    started = CTX.get("started") or time.monotonic()
    if CTX["written"]:
        return CTX.get("code", 2)  # the decision was already written; its exit code stands
    if CTX["harness"] == "codex":  # a Codex fault is always a refusal, never the owner answer
        reason = "crash: %s" % type(error).__name__
        record("codex", seat or "", "deny", "crash", reason, None, None, None, None, started)
        out, err, code = codex_answer("deny", "crash")
        return emit(out, err, code)
    if not seat:
        out, err, code = _answer(harness, "allow", "")
        return emit(out, err, code)
    reason = "crash: %s" % type(error).__name__
    record(harness, seat, "deny", "crash", reason, None, None, None, None, started)
    out, err, code = _answer(harness, "deny", reason)
    return emit(out, err, code)


def main(argv):
    # Replay is a diagnostic command. Only a matching decision can return success.
    if any(arg == "--replay" or arg.startswith("--replay=") for arg in argv):
        if len(argv) != 2 or argv[0] != "--replay" or not argv[1].strip() or argv[1].startswith("--"):
            print("usage: seat_guard.py --replay ID", file=sys.stderr)
            return 4
        try:
            return replay(argv[1])
        except Exception as error:
            print("cannot replay decision: %s" % type(error).__name__, file=sys.stderr)
            return 4
    CTX["started"] = time.monotonic()
    CTX["env_seat"] = os.environ.get("COORDINATOR_SEAT") or ""
    CTX["t3_seat"] = os.environ.get("T3_SEAT") or ""
    try:
        return run(argv, CTX["started"])
    except BaseException as error:  # fail closed from here on: any fault decides by crash()
        return crash(error)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

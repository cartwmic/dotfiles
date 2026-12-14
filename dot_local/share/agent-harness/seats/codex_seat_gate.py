"""Launch gate for the Codex seats (AGENT-41 run 4, Slice 1). Gathers the facts for one seat, decides with codex_seat_launch, and execs
the resolved Codex binary that the trust state records, with the same arguments. There is no fallback to plain codex.

Entry point: dot_local/bin/executable_codex-seat-launch, called by the per-seat wrappers (codex-seat-launch-lead, -builder).
A refusal exits 78, prints one stderr line and writes one log record. `--check` runs every check and exits 0 without exec.

Order: environment and argument overrides, then the seat, then identity, home, pin and manifest (no process is started until these pass),
then the pinned app-server's hooks for the folder the seat will run in, then the controls. The folder is the launch folder, not the seat
home: the hooks a project folder adds are part of what is checked.
"""
import dataclasses
import os
import sys
import time

import codex_seat_io as io
import codex_seat_launch as core

MANIFEST_MISSING = "manifest is missing or unreadable for the seat"
HOOKS_NOT_CHECKED = "hooks were not checked after an earlier refusal"
HOOKS_UNAVAILABLE = io.SERVER_REFUSAL
BAD_SPEC = "a reviewed registration is malformed"
ENV_OVERRIDE = "launch environment overrides a seat path"
ARGS_OVERRIDE = "launch arguments are not on the seat route"
NOT_A_SEAT = "not a dedicated seat"
EXEC_FAILED = "the pinned binary could not be run"
LAUNCH_FAILED = "a check could not be completed"
USAGE = "usage is --seat lead|builder [--check] [-- ARGS]"
LAYOUT = "the launcher is not installed in the fixed layout .local/share/agent-harness/seats"


def manifest_check(spec, seat_home, home):
    """The required files and trees the manifest must name first, then the dependencies its own list names. Then every reviewed file,
    tree root and tree member of the seat, compared with what the seat home holds now, plus every symlink. A dependency is an absolute
    path under `home`, the account home, and is checked on disk here like any other file."""
    required = core.required_problems(spec["files"], spec.get("trees") or [])
    missing = core.dependency_problems(spec.get("dependencies"), spec["files"], home)
    actual, problems = io.observe(seat_home, spec)
    return required + missing + problems + core.manifest_problems(spec["files"], actual)


def _recorded(trust, seat):
    """The key and hash recorded for each requirement when this seat was trusted. Absent record: an empty map, so every requirement
    is refused as having no trusted record."""
    seats = trust.get("seats")
    entry = seats.get(seat) if isinstance(seats, dict) else None
    raw = entry.get("hooks") if isinstance(entry, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {k: (v[0], v[1]) for k, v in raw.items() if isinstance(v, list) and len(v) == 2}


def _hooks_check(spec, seat_home, cwd, binary, env, recorded, argv_for, timeout, home):
    try:
        regs = io.registrations(spec, seat_home)
    except io.BadSpec:
        return (BAD_SPEC,)
    try:
        entries = io.hooks_list(argv_for(binary), io.server_env(seat_home, home, env.get("PATH")), cwd, timeout)
    except io.HooksUnavailable:
        return (HOOKS_UNAVAILABLE,)
    return core.hooks_problems(regs, entries, cwd, resolve=os.path.realpath, recorded=recorded)


def facts_for(seat, env, p, cwd, argv_for=None, timeout=io.HOOKS_TIMEOUT):
    """Facts for one launch in folder `cwd`, and the recorded binary path (None when the trust state names none). The app-server is started
    only when identity, home, binary and manifest have passed. `argv_for(binary)` is the app-server command; the default runs the binary.
    Tests inject a stub here, since a stub cannot be a Codex binary."""
    argv_for = argv_for or (lambda binary: [binary, "app-server"])
    seat_home = os.path.join(p["codex_homes"], seat)
    trust = io.read_trust(p["trust"])
    digest = trust.get("sha256")
    binary = io.recorded_binary(trust)
    binary_sha = None
    if binary and os.path.isfile(binary) and not os.path.islink(binary):
        binary_sha = io.sha256_file(binary)
    caps = io.load_capabilities(p["capabilities"])
    entry = caps.get(binary_sha) if binary_sha else None
    spec = io.load_seat_spec(p["manifest"], seat)
    lock = io.read_first_line(os.path.join(seat_home, "seat.lock"))
    manifest = (MANIFEST_MISSING,) if spec is None else manifest_check(spec, seat_home, p["home"])

    facts = core.Facts(
        seat=seat,
        t3_seat=env.get("T3_SEAT"),
        coordinator_seat=env.get("COORDINATOR_SEAT"),
        generated=io.generated_seats(p["policy"]),
        codex_home=env.get("CODEX_HOME"),
        expected_home=seat_home,
        lock_seat=lock,
        binary_sha256=binary_sha,
        trust_sha256=digest if isinstance(digest, str) else None,
        reviewed_shas=frozenset(caps),
        manifest_problems=manifest,
        hooks_problems=(HOOKS_NOT_CHECKED,),
        proven=entry["proven"] if entry else frozenset(),
        required=core.REQUIRED_CONTROLS,
    )
    if core.pre_hooks(facts) is None:
        hooks = _hooks_check(spec, seat_home, cwd, binary, env, _recorded(trust, seat), argv_for, timeout, p["home"])
        facts = dataclasses.replace(facts, hooks_problems=hooks)
    return facts, binary


def _decide(seat, args, env, p, cwd, argv_for, timeout, check_only=False):
    """(decision, binary digest, binary path). Overrides are refused before anything is read; the seat name is checked before any path
    is built from it. The seat route applies to every launch and to a --check that names arguments; a bare --check execs nothing,
    so it runs the checks without the route."""
    if io.override_names(env):
        return core.Decision(False, "identity", ENV_OVERRIDE), None, None
    if (args or not check_only) and core.argument_refused(args):
        return core.Decision(False, "identity", ARGS_OVERRIDE), None, None
    if seat not in core.SEATS:
        return core.Decision(False, "identity", NOT_A_SEAT), None, None
    facts, binary = facts_for(seat, env, p, cwd, argv_for, timeout)
    return core.decide(facts), facts.binary_sha256, binary


def run(seat, args, env, p, check_only=False, argv_for=None, execve=os.execve, out=sys.stdout, err=sys.stderr,
        timeout=io.HOOKS_TIMEOUT, cwd=None):
    """Decide one launch, log it, and either refuse (exit 78) or exec the recorded binary. Returns the exit code when it does not exec.
    Any failure inside a check refuses the launch with a fixed reason; nothing falls back to plain codex."""
    started = time.monotonic()
    cwd = cwd or os.getcwd()
    try:
        decision, binary_sha, binary = _decide(seat, list(args), env, p, cwd, argv_for, timeout, check_only)
    except Exception:  # fail closed: an unexpected failure in any check is a refusal, with no detail echoed
        decision, binary_sha, binary = core.Decision(False, "launch", LAUNCH_FAILED), None, None

    logged_seat = seat if seat in core.SEATS else "other"
    rec = core.log_record(io.new_id(), io.utc_now(), decision, logged_seat, binary_sha,
                          int((time.monotonic() - started) * 1000))
    rec["action"] = "check" if check_only else "launch"
    try:
        io.append_log(p["log"], rec)
    except OSError:
        pass  # a log failure does not change the decision

    if not decision.allowed:
        print(core.refusal_line(decision), file=err)
        return core.REFUSED_EXIT
    if check_only:
        print("codex-seat-launch: ok: %s" % logged_seat, file=out)
        print("codex-seat-launch: %s" % decision.post_launch_limit, file=out)
        return 0
    print("codex-seat-launch: allowed; %s" % decision.post_launch_limit, file=err)
    # The checks ran with HOME set to the checked account home (io.server_env, and every manifest and registration check). The inherited
    # hooks read $HOME, so the pinned process gets that same home, whatever HOME the wrapper was started with.
    try:
        execve(binary, [binary] + list(args), dict(env, HOME=p["home"]))
    except OSError:
        print(core.refusal_line(core.Decision(False, "pin", EXEC_FAILED)), file=err)
        return core.REFUSED_EXIT
    return 0  # not reached after a successful exec


def parse(argv):
    """(seat, check_only, args) or None for a usage error. Launcher options come first: `--seat SEAT` (once) and `--check`, then an
    optional `--`. Every token after them is the pinned executable's own argv, passed on unchanged, so `app-server` and `--version`
    reach it as T3 gives them. A second `--seat` is an argument, and _decide refuses it as an override."""
    seat, check_only = None, False
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--seat" and i + 1 < len(argv) and seat is None:
            seat = argv[i + 1]
            i += 2
        elif token == "--check":
            check_only = True
            i += 1
        elif token == "--":
            i += 1
            break
        else:
            break
    if seat is None:
        return None
    return seat, check_only, list(argv[i:])


def main(argv, env=None, p=None, argv_for=None, cwd=None):
    env = os.environ if env is None else env
    parsed = parse(argv)
    if parsed is None or parsed[0] is None:
        print(core.refusal_line(core.Decision(False, "identity", USAGE)), file=sys.stderr)
        return core.REFUSED_EXIT
    seat, check_only, args = parsed
    if p is None:
        try:
            p = io.default_paths()
        except io.BadLayout:
            # No account home can be derived, so no trust state, pin or log is read or written: one refusal line, nothing else.
            print(core.refusal_line(core.Decision(False, "home", LAYOUT)), file=sys.stderr)
            return core.REFUSED_EXIT
    return run(seat, args, env, p, check_only, argv_for=argv_for, cwd=cwd)

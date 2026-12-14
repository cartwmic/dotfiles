"""Pin and trust helper for the checked Codex seats (AGENT-41 run 4, Slice 1). The only writer of the runtime trust state.

    codex-seat-trust --pin [--binary P]     resolve one Codex binary and record its path and digest; no seat is trusted yet
    codex-seat-trust --all                  trust the reviewed hooks of each generated seat with the recorded binary
    codex-seat-trust --pin --all            pin, then trust every generated seat with the new binary; the new one is recorded only if
                                            every seat trusts, so a failure keeps the previous binary and its records

Pinning records the resolved binary's real path and its digest in the trust state. The digest must be in the reviewed capability file,
and the binary must report the reviewed version, before anything is written. Launch runs that recorded path after checking its digest
again; the active selector is read here and nowhere else. Trusting checks the manifest and every registration before the first write.
With no generated seat there is no success: nothing is pinned, trusted or written.
"""
import os
import subprocess
import sys
import time

import codex_seat_gate as gate
import codex_seat_io as io
import codex_seat_launch as core

REFUSED_EXIT = core.REFUSED_EXIT
NO_SEATS = "no generated seat to trust"
NO_PIN = "no verified pin; run --pin first"
STATE_WRITE = "trust state could not be written"
TRUST_FAILED = "a check could not be completed"
USAGE = "usage is --pin [--binary P] [--all] or --all"


class Refused(Exception):
    """A pin or trust step refused. The message is a fixed reviewed reason."""


def active_binary(home):
    """The Codex binary T3 has marked active: ~/.t3/tools/codex/active.json names a version, and the binary is
    ~/.t3/tools/codex/<version>/bin/codex (the lookup the settings template uses). None when there is no active.json."""
    data = io.read_json(os.path.join(home, ".t3", "tools", "codex", "active.json"))
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not version or "/" in version or version in (".", ".."):
        return None
    return os.path.join(home, ".t3", "tools", "codex", version, "bin", "codex")


def resolve_source(binary, home):
    """The Codex binary to pin: the one --binary names, else the one T3 marks active. Nothing else is searched. A missing file is refused.
    A script or shim has no reviewed digest, so pin refuses it at the digest check."""
    candidate = binary or active_binary(home)
    if not candidate:
        raise Refused("no codex binary found")
    real = os.path.realpath(candidate)
    if not os.path.isfile(real):
        raise Refused("source is not a file")
    return real


def codex_version(path):
    """The first line of `--version`, from the copy and with no inherited environment. Only ever run after its digest is reviewed."""
    try:
        done = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=io.VERSION_TIMEOUT,
                              env={"PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.TimeoutExpired):
        raise Refused("version run failed")
    lines = done.stdout.strip().splitlines()
    if done.returncode != 0 or not lines:
        raise Refused("version run failed")
    return lines[0].strip()


def pin(binary, p):
    """Resolve and check one binary. Returns (path, sha256, version). Raises Refused; nothing is changed on refusal. The pin is not
    recorded or made active here. The digest is checked against the reviewed file before the binary is run for its version."""
    caps = io.load_capabilities(p["capabilities"])
    source = resolve_source(binary, p["home"])
    digest = io.sha256_file(source)
    entry = caps.get(digest)
    if entry is None:
        raise Refused("pinned digest is not in the reviewed capability file")
    version = codex_version(source)
    if not version or version != entry["version"]:
        raise Refused("version is not the reviewed version")
    return source, digest, version


def trust_seat(seat, p, binary, env, argv_for):
    """Trust one seat. Returns (problems, recorded). Nothing is written to the seat's config unless the manifest and every
    registration check first."""
    seat_home = os.path.join(p["codex_homes"], seat)
    spec = io.load_seat_spec(p["manifest"], seat)
    if spec is None:
        return (gate.MANIFEST_MISSING,), None
    problems = gate.manifest_check(spec, seat_home, p["home"])
    if problems:
        return (problems[0],), None
    try:
        regs = io.registrations(spec, seat_home)
    except io.BadSpec:
        return (gate.BAD_SPEC,), None
    return io.trust_registrations(argv_for(binary), io.server_env(seat_home, p["home"], env.get("PATH")), seat_home, regs,
                                  os.path.realpath)


def _log(p, action, seat, digest, outcome, reason, started):
    try:
        io.append_log(p["log"], io.record(action, seat, digest, outcome, reason, 0 if outcome == "allow" else REFUSED_EXIT, started))
    except OSError:
        pass  # a log failure does not change the outcome


def _refuse(p, action, digest, message, started, detail=None):
    print("codex-seat-trust: refused: %s" % message if detail is None else detail, file=sys.stderr)
    _log(p, action, "other", digest, "refuse", message, started)
    return REFUSED_EXIT


def trust_all(p, env, argv_for=None, new=None):
    """Trust every generated seat with one binary. Without `new`, the binary the trust state records is used: a seat that fails loses its
    own record and the others keep theirs. With `new` (the pin from --pin --all), the new binary is recorded only when every seat trusts;
    otherwise the trust state is left as it was. Returns the exit code."""
    argv_for = argv_for or (lambda binary: [binary, "app-server"])
    started = time.monotonic()
    combined = new is not None
    state = io.read_trust(p["trust"])
    binary, active = (new[0], new[1]) if combined else (io.recorded_binary(state), state.get("sha256"))
    caps = io.load_capabilities(p["capabilities"])
    if (not binary or not os.path.isfile(binary) or os.path.islink(binary) or active not in caps
            or io.sha256_file(binary) != active):
        return _refuse(p, "trust", active, NO_PIN, started)
    generated = io.generated_seats(p["policy"])
    if not generated:
        return _refuse(p, "trust", active, NO_SEATS, started)

    old = state.get("seats") if isinstance(state.get("seats"), dict) else {}
    seats = {} if combined else dict(old)
    code = 0
    for seat in core.SEATS:
        if seat not in generated:
            continue
        seat_started = time.monotonic()
        try:
            problems, recorded = trust_seat(seat, p, binary, env, argv_for)
        except Exception:  # fail closed: the seat is refused with a fixed reason
            problems, recorded = (TRUST_FAILED,), None
        stamp = io.utc_now()
        if problems:
            code = REFUSED_EXIT
            seats[seat] = {"result": "refused", "reason": problems[0], "checked_utc": stamp}
            _log(p, "trust", seat, active, "refuse", problems[0], seat_started)
            print("codex-seat-trust: refused for %s: %s" % (seat, problems[0]), file=sys.stderr)
        else:
            seats[seat] = {"result": "trusted", "reason": "", "checked_utc": stamp,
                           "hooks": {k: list(v) for k, v in recorded.items()}}
            _log(p, "trust", seat, active, "allow", "trust: ok", seat_started)
            print("codex-seat-trust: trusted %s" % seat, file=sys.stdout)

    if code and combined:
        print("codex-seat-trust: refused: the new pin is not made active; the previous pin and its trust stay", file=sys.stderr)
        return code
    new_state = dict(state, seats=seats)
    if combined:
        new_state.update({"version": 1, "sha256": active, "codex_version": new[2], "binary": binary, "pinned_utc": io.utc_now()})
    try:
        io.write_trust(p["trust"], new_state)
    except OSError:
        print("codex-seat-trust: refused: %s" % STATE_WRITE, file=sys.stderr)
        return REFUSED_EXIT
    return code


def main(argv, p=None, env=None, argv_for=None):
    if p is None:
        try:
            p = io.default_paths()
        except io.BadLayout:
            print("codex-seat-trust: refused: %s" % gate.LAYOUT, file=sys.stderr)
            return REFUSED_EXIT
    env = os.environ if env is None else env
    started = time.monotonic()
    if io.override_names(env):
        print("codex-seat-trust: refused: environment overrides a seat path", file=sys.stderr)
        return REFUSED_EXIT
    do_pin = "--pin" in argv
    do_all = "--all" in argv
    binary = None
    if "--binary" in argv:
        i = argv.index("--binary")
        if i + 1 >= len(argv) or not do_pin:
            print("codex-seat-trust: refused: %s" % USAGE, file=sys.stderr)
            return REFUSED_EXIT
        binary = argv[i + 1]
    if not do_pin and not do_all:
        print("codex-seat-trust: refused: %s" % USAGE, file=sys.stderr)
        return REFUSED_EXIT
    if not io.generated_seats(p["policy"]):
        return _refuse(p, "trust", None, NO_SEATS, started)

    if not do_pin:
        return trust_all(p, env, argv_for)
    try:
        path, digest, version = pin(binary, p)
    except Refused as refusal:
        return _refuse(p, "pin", None, str(refusal), started)
    _log(p, "pin", "other", digest, "allow", "pin: ok", started)
    if do_all:
        return trust_all(p, env, argv_for, new=(path, digest, version))
    try:
        io.write_trust(p["trust"], {"version": 1, "sha256": digest, "codex_version": version, "binary": path,
                                    "pinned_utc": io.utc_now(), "seats": {}})
    except OSError:
        print("codex-seat-trust: refused: %s" % STATE_WRITE, file=sys.stderr)
        return REFUSED_EXIT
    print("codex-seat-trust: pinned %s" % digest, file=sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""I/O for the checked Codex seat launcher and its trust helper (AGENT-41 run 4, Slice 1).

Files, processes and the clock are used here only. The decision is codex_seat_launch.pre_hooks() and decide(). Paths come from the
launcher's own installed path (install_root), never from the environment or the account database: a seat that could set HOME could
point the launcher at its own trust state. Tests pass explicit paths built by paths_for.

Every refusal this module produces is one of the fixed reasons below, never text read from a seat, a hook or the app-server.
"""
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from datetime import datetime, timezone

import codex_seat_launch as core

HERE = os.path.dirname(os.path.realpath(__file__))
HOOKS_TIMEOUT = 15.0
VERSION_TIMEOUT = 30.0
OVERRIDE_PREFIXES = ("CODEX_SEAT_",)
OVERRIDE_NAMES = ("SEATS_POLICY_PATH",)

SERVER_REFUSAL = "hooks/list did not answer in time or answered malformed output"
MALFORMED_REFUSAL = "hooks/list returned malformed data"
ESCAPE = "symlink escapes a managed tree"
SYMLINK = "symlink in a managed tree"


class BadSpec(Exception):
    """A manifest or a seat spec that cannot be read as reviewed."""


class HooksUnavailable(Exception):
    """The pinned app-server did not answer in time, or answered something that is not the expected JSON-RPC."""


FIXED_LAYOUT = (".local", "share", "agent-harness", "seats")


class BadLayout(Exception):
    """The launcher is not in the fixed installed layout, so it has no account home to derive."""


def install_root(seats_dir):
    """The account home this launcher is installed in: the folder four levels above its own folder, which must end in the fixed layout
    .local/share/agent-harness/seats. Only the launcher's own path is read. $HOME and the account database are not, so nothing a caller
    or a seat's environment sets can move the trust state, the pins or the manifest."""
    parts = os.path.normpath(seats_dir).split(os.sep)
    if len(parts) <= len(FIXED_LAYOUT) or tuple(parts[-len(FIXED_LAYOUT):]) != FIXED_LAYOUT:
        raise BadLayout(seats_dir)
    return os.sep.join(parts[:-len(FIXED_LAYOUT)]) or os.sep


def paths_for(home, seats_dir):
    """The fixed paths under an account home, with the launcher's own reviewed files taken from seats_dir."""
    share = os.path.join(home, ".local", "share", "agent-harness")
    state = os.path.join(home, ".local", "state", "agent-harness")
    return {
        "home": home,
        "manifest": os.path.join(share, "codex-seat-manifest.json"),
        "trust": os.path.join(state, "codex-seat-trust.json"),
        "log": os.path.join(state, "codex-seat-launch.jsonl"),
        "capabilities": os.path.join(seats_dir, "codex-capabilities.json"),
        "policy": os.path.join(seats_dir, "seats.json"),
        "codex_homes": os.path.join(home, ".t3", "codex-seats"),
    }


def default_paths():
    """The paths of this installed launcher: its home is derived from its own folder (install_root). Raises BadLayout elsewhere."""
    return paths_for(install_root(HERE), HERE)


def override_names(env):
    """Environment names that try to set a seat path. The launcher refuses a launch that carries any of them."""
    return sorted(k for k in env if k.startswith(OVERRIDE_PREFIXES) or k in OVERRIDE_NAMES)


def inside(path, root):
    return path == root or path.startswith(root + os.sep)


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def read_first_line(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline().strip()
    except (OSError, UnicodeDecodeError):
        return None


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(path, data, mode):
    """Write bytes to a temporary file in the same directory, sync it, set its mode and rename it over path."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    fsync_dir(directory)


def append_log(path, record):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def new_id():
    return uuid.uuid4().hex


def record(action, seat, binary_sha256, outcome, reason, exit_code, started):
    """One log row with the contracted fields. `started` is a time.monotonic() value from the caller."""
    return {
        "id": new_id(), "utc": utc_now(), "action": action, "seat": seat, "binary_sha256": binary_sha256,
        "outcome": outcome, "reason": reason, "exit": exit_code, "duration_ms": int((time.monotonic() - started) * 1000),
    }


def generated_seats(policy_path):
    """The seats the signed policy generates a Codex instance for. The one membership source is t3_adapters.codex.seats: an explicit
    list, read only when Codex is enabled on Linux. Each listed seat must be a dedicated seat and a base seat the policy defines. A
    seat left off the list gets no instance. A list with a duplicate, a variant (other spelling or case, padding) or an extra
    entry is refused whole, so nothing is generated from it."""
    policy = read_json(policy_path)
    if not isinstance(policy, dict):
        return frozenset()
    adapters = policy.get("t3_adapters")
    codex = adapters.get("codex") if isinstance(adapters, dict) else None
    seats = policy.get("seats")
    if not isinstance(codex, dict) or codex.get("enabled") is not True or not isinstance(seats, dict):
        return frozenset()
    oses = codex.get("os")
    if not isinstance(oses, list) or "linux" not in oses or not sys.platform.startswith("linux"):
        return frozenset()
    members = codex.get("seats")
    if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
        return frozenset()
    if len(set(members)) != len(members) or any(m not in core.SEATS for m in members):
        return frozenset()
    return frozenset(s for s in members if isinstance(seats.get(s), dict))


def load_capabilities(path):
    """sha256 -> {"version", "proven"} from the reviewed capability file. A file that does not parse reviews nothing. Its own
    "required" key is ignored: required controls come from core.REQUIRED_CONTROLS."""
    data = read_json(path)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("binaries"), dict):
        return {}
    out = {}
    for sha, entry in data["binaries"].items():
        if not core.is_sha256_hex(sha) or not isinstance(entry, dict) or not isinstance(entry.get("version"), str):
            continue
        proven = entry.get("proven")
        out[sha] = {
            "version": entry["version"],
            "proven": frozenset(p for p in proven if isinstance(p, str)) if isinstance(proven, list) else frozenset(),
        }
    return out


def load_seat_spec(manifest_path, seat):
    data = read_json(manifest_path)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("seats"), dict):
        return None
    spec = data["seats"].get(seat)
    if not isinstance(spec, dict) or not isinstance(spec.get("files"), dict):
        return None
    return spec


def canonical_config_digest(path):
    """sha256 of config.toml parsed and re-serialised with [hooks.state] removed, so Codex's own trust writes do not change it.
    None when the file does not parse."""
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        return None
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        hooks.pop("state", None)
        if not hooks:
            data.pop("hooks", None)
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _value(full, rel):
    """The value for one entry: a symlink is its target; a directory is its mode; a file is its content and mode together. The
    config.toml at the seat home root is compared through its canonical digest."""
    if os.path.islink(full):
        return "symlink:" + os.readlink(full)
    mode = stat.S_IMODE(os.lstat(full).st_mode)
    if os.path.isdir(full):
        return "dir:%04o" % mode
    if rel == "config.toml":
        digest = canonical_config_digest(full) or "unparseable"
    else:
        digest = sha256_file(full)
    return "%s:%04o" % (digest, mode)


def _link_reason(full, base):
    """ESCAPE when a symlink leads outside `base`, SYMLINK otherwise. Every symlink in a managed area is refused."""
    return ESCAPE if not inside(os.path.realpath(full), os.path.realpath(base)) else SYMLINK


def observe(home, spec):
    """(actual, problems) for the seat home now. `actual` has a value for each managed tree root, each member of every tree (walked
    whole; symlinks are not followed) and each named file, keyed as the manifest keys them. `problems` holds fixed reasons: every symlink
    in a managed area is refused, and one that leads outside is an escape. A missing root or file is simply absent from `actual`."""
    trees = spec.get("trees") if isinstance(spec.get("trees"), list) else []
    actual, problems = {}, []

    def note(reason):
        if reason not in problems:
            problems.append(reason)

    for tree in trees:
        root = os.path.join(home, tree)
        if os.path.islink(root):
            actual[tree] = _value(root, tree)
            note(_link_reason(root, home))
            continue
        if not os.path.isdir(root):
            continue
        actual[tree] = _value(root, tree)
        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames + filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, home)
                actual[rel] = _value(full, rel)
                if os.path.islink(full):
                    note(_link_reason(full, root))
    for key in spec.get("files", {}):
        if key in actual:
            continue
        full = key if os.path.isabs(key) else os.path.join(home, key)
        if os.path.islink(full):
            actual[key] = _value(full, key)
            note(_link_reason(full, home))
        elif os.path.lexists(full):
            actual[key] = _value(full, key)
    return actual, tuple(problems)


def registrations(spec, home):
    """The reviewed registrations of a seat as core.Registration, with sources under the seat home."""
    try:
        return tuple(
            core.Registration(key=r["key"], event_name=r["event_name"], matcher=r.get("matcher"), command=r["command"],
                              source=os.path.join(home, r["source"]))
            for r in spec["registrations"]
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise BadSpec("a reviewed registration is malformed") from error


def recorded_binary(trust):
    """The path of the resolved Codex binary the trust state names, or None when it names none or the path is not absolute. Written by
    codex-seat-trust --pin; launch reads this path and never the active selector."""
    path = trust.get("binary")
    return path if isinstance(path, str) and os.path.isabs(path) else None


def read_trust(path):
    data = read_json(path)
    return data if isinstance(data, dict) else {}


def write_trust(path, state):
    write_atomic(path, (json.dumps(state, indent=1, sort_keys=True) + "\n").encode("utf-8"), 0o600)


def server_env(seat_home, home, path_env):
    """The environment for the pinned app-server: CODEX_HOME is the seat home, and no other CODEX_ name is passed."""
    return {"CODEX_HOME": seat_home, "HOME": home, "PATH": path_env or "/usr/bin:/bin"}


class AppServer:
    """Minimal client for `app-server` over stdio: newline-delimited JSON-RPC. A timer kills the process after `timeout` seconds, so
    an app-server that never answers ends the call with HooksUnavailable instead of hanging it."""

    def __init__(self, argv, env, timeout):
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         text=True, env=env)
        except OSError as error:
            raise HooksUnavailable() from error
        self.n = 0
        self.timer = threading.Timer(timeout, self.proc.kill)
        self.timer.daemon = True
        self.timer.start()
        try:
            self.call("initialize", {"clientInfo": {"name": "codex_seat_launch", "version": "1"}, "capabilities": {}})
            self.proc.stdin.write(json.dumps({"method": "initialized"}) + "\n")
            self.proc.stdin.flush()
        except HooksUnavailable:
            self.close()
            raise

    def call(self, method, params):
        self.n += 1
        try:
            self.proc.stdin.write(json.dumps({"id": self.n, "method": method, "params": params}) + "\n")
            self.proc.stdin.flush()
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    raise HooksUnavailable()
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("id") != self.n:
                    continue
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise HooksUnavailable()
                return message["result"]
        except (OSError, ValueError) as error:
            raise HooksUnavailable() from error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        self.timer.cancel()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        try:
            self.proc.stdout.close()
        except OSError:
            pass


def hooks_list(argv, env, cwd, timeout=HOOKS_TIMEOUT):
    """The hooks/list data for one folder, in one app-server session. Raises HooksUnavailable on any failure."""
    server = AppServer(argv, env, timeout)
    try:
        data = server.call("hooks/list", {"cwds": [cwd]}).get("data")
        if not isinstance(data, list):
            raise HooksUnavailable()
        return data
    finally:
        server.close()


def _list_on(server, cwd):
    data = server.call("hooks/list", {"cwds": [cwd]}).get("data")
    if not isinstance(data, list):
        raise HooksUnavailable()
    return data


def _same_one(entries, r, resolve):
    """The one listed hook that is reviewed registration r. ValueError unless exactly one listed hook matches (the one-to-one rule)."""
    found = [h for entry in entries if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
             for h in entry["hooks"] if isinstance(h, dict) and core.same_registration(r, h, resolve)]
    if len(found) != 1:
        raise ValueError("registration does not match exactly one listed hook")
    return found[0]


def _trusted_view(entries):
    """Copies of the listing with every hook marked trusted, so the first check verifies identity and not trust."""
    out = []
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
            out.append(dict(entry, hooks=[dict(h, trustStatus="trusted") if isinstance(h, dict) else h for h in entry["hooks"]]))
        else:
            out.append(entry)
    return out


def trust_registrations(argv, env, cwd, expected, resolve, timeout=HOOKS_TIMEOUT):
    """Trust the reviewed registrations. Returns (problems, recorded). problems is empty only when the exact set is trusted; recorded maps
    each requirement key to (hook key, currentHash) as they were before the write, and is None when there is any problem.

      1. session 1 (one app-server process) lists, and checks identity with trust forced on (core.hooks_problems) before any write;
         each reviewed registration must match exactly one listed hook, and its key and hash are kept as the pre-write pair;
      2. session 1 then writes hooks.state for each reviewed hook that is not trusted yet;
      3. session 2, a new app-server process, lists again and checks the exact trusted set, and refuses any key or hash that differs
         from its pre-write pair.
    Every refusal is a fixed reason or a reviewed key; no text from the app-server is echoed."""
    try:
        with AppServer(argv, env, timeout) as server:
            entries = _list_on(server, cwd)
            pre = core.hooks_problems(expected, _trusted_view(entries), cwd, resolve)
            if pre:
                return pre, None
            pairs, writes = {}, []
            for r in expected:
                hook = _same_one(entries, r, resolve)
                pairs[r.key] = (hook["key"], hook["currentHash"])
                if hook.get("trustStatus") != "trusted":
                    writes.append((hook["key"], hook["currentHash"]))
            for key, trusted_hash in writes:
                server.call("config/value/write", {
                    "keyPath": "hooks.state", "mergeStrategy": "upsert", "value": {key: {"trusted_hash": trusted_hash}},
                })
        # Session 2 is a new app-server process. Its listing must be the reviewed set, trusted, with each key and hash equal to its pre-write pair.
        entries = hooks_list(argv, env, cwd, timeout)
        post = core.hooks_problems(expected, entries, cwd, resolve, recorded=pairs)
        if post:
            return post, None
        return (), pairs
    except HooksUnavailable:
        return (SERVER_REFUSAL,), None
    except (KeyError, TypeError, ValueError, AttributeError):
        return (MALFORMED_REFUSAL,), None

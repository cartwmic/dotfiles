"""Back up the superseded personal mise files. Run with restore before reverting the migration."""
import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
CHEZMOI = os.environ.get("CHEZMOI_EXECUTABLE") or "chezmoi"
HOME = Path.home()
DATA = Path(os.getenv("XDG_DATA_HOME") or HOME / ".local/share")
STATE = Path(os.getenv("XDG_STATE_HOME") or HOME / ".local/state") / "agent-harness"
BACKUPS = STATE / "backups/mise"
SHARED = HOME / ".config/mise/config.toml"
PERSONAL = SHARED.parent / "conf.d/00-personal.toml"
SHIM = Path(os.getenv("MISE_DATA_DIR") or DATA / "mise") / "shims/workflows"
PINS = "dot_config/mise/config.toml"
TEMPLATE = "dot_config/mise/conf.d/00-personal.toml.tmpl"
TARGETS = {"retire-shared-mise-config": SHARED, "retire-workflows-shim": SHIM}


class Refused(Exception):
    """A file needs inspection before it can be moved."""


def fault_location(message):
    """The settings file a failed command blames, and its line. Returns only a file that exists and a line it has."""
    roots = [Path(os.getenv("XDG_CONFIG_HOME") or HOME / ".config"), HOME / ".config", SOURCE, Path("/etc")]
    location = None
    # Git writes "line 3 in file PATH", mise "PATH:3:10" and chezmoi "PATH: [3:10]".
    for found in re.finditer(r"""(?:line (\d+) in file )?((?:~/|/)[^\s:'"\[\]]+)(?::(?: \[)?(\d+):\d+)?""", message):
        path = Path(found[2].rstrip(".,")).expanduser()
        if not os.path.isfile(path) or not (path.parent == HOME or any(path.is_relative_to(root) for root in roots)):
            continue
        line = int(found[1] or found[3] or 0)
        if line and line <= len(path.read_bytes().splitlines()):
            return f"{path}, line {line}"
        location = location or str(path)
    return location


def query(purpose, *args, **options):
    """Run a command for its output. Every child of this script starts here, so none can put its own text in the log."""
    result = subprocess.run(args, capture_output=True, env={**os.environ, "MISE_OFFLINE": "1"},
                            **{"cwd": HOME, "text": True, **options})
    if result.returncode:
        # Chezmoi, mise and git all quote a setting they reject, and it can hold a secret. Errors are logged.
        location = fault_location(os.fsdecode(result.stderr))
        blamed = f"It blames {location}" if location else "Its message names no settings file this script knows"
        raise RuntimeError(f"{Path(args[0]).name} {args[1]} exited {result.returncode} while {purpose}. {blamed}. "
                           "Its message can quote your settings, so it is not logged. Run it by hand to see it")
    return result.stdout


def require_kit_desktop():
    """Refuse unless this host's chezmoi settings select the migration, however the command was started."""
    # dump-config reads the settings without the host's hooks or state lock, so this also works inside an apply.
    config = os.environ.get("CHEZMOI_CONFIG_FILE")
    dump = json.loads(query("reading the chezmoi settings", CHEZMOI, "dump-config", "--format", "json",
                            *(["--config", config] if config else [])))
    data = dump.get("data") or {}
    settings = {key: data[key] for key in ("profile", "agentKit", "container") if key in data}
    # The gate stays in one place: this file ignores config.toml only where chezmoi runs the two hooks.
    gate = (SOURCE / "dot_config/mise/.chezmoiignore").read_text()
    ignored = query("checking the profile, agentKit and container settings", CHEZMOI, "execute-template", "--source", SOURCE,
                    "--config", os.devnull, "--config-format", "yaml", "--override-data", json.dumps({"profile": "", **settings}), gate)
    if "config.toml" not in ignored.splitlines():
        raise Refused("Only a personal desktop with agentKit.enabled retires these files. Nothing was moved")


def uncommitted(files):
    """Which of these files match no committed version of the source path each is paired with."""
    if not (SOURCE / ".git").exists():
        return list(files)
    # Check the exact blob at each path, including older pins, without checking out any revisions.
    blobs = query("hashing the mise files", "git", "hash-object", "--no-filters", *files, cwd=SOURCE).split()
    history = query("listing the committed versions of the mise files",
                    "git", "log", "--format=", "--raw", "--no-abbrev", "--no-renames", "--", *files.values(), cwd=SOURCE)
    # Each line is ":<old mode> <new mode> <old blob> <new blob> <status>", a tab and the path.
    known = {(line.split()[3], line.split("\t")[1]) for line in history.splitlines() if line.startswith(":")}
    return [file for (file, path), blob in zip(files.items(), blobs, strict=True) if (blob, path) not in known]


def backup_path(path):
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return BACKUPS / f"{path.name}.bak.{stamp}"


def provides_workflows(mise):
    # A stale shim alone makes "mise which" report an inactive provider. Ask about every installed version.
    try:
        installed = json.loads(query("listing the installed tools", mise, "ls", "--installed", "--json"))
    except json.JSONDecodeError as error:
        raise RuntimeError(f"mise ls returned invalid JSON: {error}") from error
    tools = [f"{name}@{item['version']}" for name, versions in installed.items() for item in versions]
    return bool(tools) and "workflows" in query("listing the commands those tools supply",
                                                mise, "bin-paths", "--bin-names", *tools).splitlines()


def mode_of(path):
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None


def personal_digest(recorded=None):
    """The digest of the drop-in, once it is shown to be generated: the recorded bytes, or a render of committed files."""
    if not stat.S_ISREG(PERSONAL.lstat().st_mode):
        raise Refused(f"Inspect {PERSONAL} before retrying. Expected a regular file")
    content = PERSONAL.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest == recorded:
        return digest
    # The drop-in depends only on the literal pin file. Render without the host's hooks or state lock.
    template = SOURCE / TEMPLATE
    rendered = query(f"rendering {template}", CHEZMOI, "execute-template", "--source", SOURCE,
                     "--config", os.devnull, "--config-format", "yaml", input=template.read_bytes(), text=False)
    if content != rendered:
        raise Refused(f"Inspect {PERSONAL} before retrying. It differs from the generated configuration")
    # The same edit made in the checkout and at home also matches, and it exists nowhere else.
    edited = uncommitted({SOURCE / path: path for path in (PINS, TEMPLATE)})
    if edited:
        raise Refused(f"Inspect {PERSONAL} before retrying. It matches uncommitted edits in {', '.join(map(str, edited))}")
    return digest


def identity(path):
    mode = mode_of(path)
    if mode is None:
        return None
    if stat.S_ISLNK(mode):
        return {"symlink": os.readlink(path)}
    if stat.S_ISREG(mode):
        return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    raise Refused(f"Inspect {path} before retrying. Unexpected file type")


def log_event(record, outcome, start):
    event = dict(record, outcome=outcome, ts=datetime.now(timezone.utc).isoformat(),
                 duration_ms=(time.monotonic_ns() - start) // 1_000_000)
    with (STATE / f"{record['action']}.jsonl").open("a+b") as stream:
        # A process killed while writing leaves a partial line. Never join this event to it.
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        stream.write(json.dumps(event).encode() + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def read_event(line):
    """The event on this line, or None if its write was cut off."""
    try:
        return json.loads(line)
    except ValueError:
        return None


def events(action):
    """The logged events, newest first. A pending event whose attempt has no result comes back as cut-off."""
    log = STATE / f"{action}.jsonl"
    try:
        lines = log.read_bytes().splitlines()
    except FileNotFoundError:
        return
    finished = set()
    for line in reversed(lines):
        event = read_event(line)
        if event is None:
            # The pending event is on disk before any rename, so a lost result leaves its attempt cut off.
            print(f"[{action}] WARN: skipped a partly written line in {log}", file=sys.stderr)
            continue
        if event.get("action") == action:
            if event["outcome"] == "pending" and event["action_id"] not in finished:
                event["outcome"] = "cut-off"
            finished.add(event.get("action_id"))
            yield event


def recorded_path(move, target):
    saved = Path(move["backup"])
    if (target not in (SHARED, PERSONAL, SHIM) or move["path"] != str(target)
            or saved.parent != BACKUPS or not saved.name.startswith(target.name + ".bak.")):
        raise Refused(f"Check the recorded backup for {target}")
    return saved


def check_backup(move, target, observed, occupied):
    """Decide ownership from recorded and observed facts, without following a link or reading a file."""
    saved = recorded_path(move, target)
    if occupied:
        raise Refused(f"Move the existing destination aside before moving {target} and {saved}")
    key = "symlink" if target == SHIM else "sha256"
    if not observed or key not in observed or observed != move.get("identity"):
        raise Refused(f"Inspect {saved} before retrying. The recorded identity of {target} does not match")
    return saved


def move_failure(code, source, dest):
    """The error for a move the system turned down: a refusal when moving could overwrite, else the system's own error."""
    if code == errno.EEXIST:
        return Refused(f"Move the existing destination {dest} aside before moving {source}")
    if code in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
        return Refused(f"Left {source} in place. This disk or system cannot move it without the risk of overwriting {dest}")
    return OSError(code, os.strerror(code), str(source), None, str(dest))


def move_file(source, dest):
    """Rename a file or link in one step that fails if the destination exists, so nothing is ever overwritten."""
    names = os.fsencode(source), os.fsencode(dest)
    # os.rename replaces a file created since the last check, and a link and unlink could be cut off with both names present.
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin":
            failed = libc.renamex_np(*names, 4)  # RENAME_EXCL
        else:
            failed = libc.renameat2(-100, names[0], -100, names[1], 1)  # AT_FDCWD, RENAME_NOREPLACE
        code = ctypes.get_errno()
    except AttributeError:  # The C library is too old to have the call.
        failed, code = True, errno.ENOSYS
    if failed:
        raise move_failure(code, source, dest)


def retire(path, record, start):
    record["path"] = str(path)
    require_kit_desktop()
    mode = mode_of(path)
    if mode is None:
        return "absent"
    if path == SHARED:
        if mode_of(PERSONAL) is None:
            raise Refused(f"Generate {PERSONAL} before retiring {path}")
        if not stat.S_ISREG(mode):
            raise Refused(f"Expected a regular file at {path}")
        original = identity(path)
        if uncommitted({path: PINS}):
            raise Refused(f"Check local edits in {path} against {PINS} before retrying")
        record["personal_sha256"] = personal_digest()
    else:
        if not stat.S_ISLNK(mode):
            return "skipped-not-mise"
        original = identity(path)
        mise = shutil.which("mise")
        if not mise:
            raise FileNotFoundError("mise is missing from PATH")
        if not path.samefile(mise):
            return "skipped-not-mise"
        if provides_workflows(mise):
            return "skipped-provided-by-mise"
    saved = backup_path(path)
    record.update(backup=str(saved), identity=original)
    log_event(record, "pending", start)
    check_backup(record, path, identity(path), occupied=False)  # move_file refuses an occupied destination.
    move_file(path, saved)
    return "removed"


def cut_off_move(event, target, observed, current):
    """Decide whether an attempt with no logged result moved the file, from what is at the backup and target now."""
    if (observed, current) == (event["identity"], None):
        return True
    if (observed, current) == (None, event["identity"]):
        return False
    raise Refused(f"Inspect {event['backup']} and {target}. Attempt {event['action_id']} was cut off and they do not match its record")


def restore_decision(event, target, observed, occupied, completed):
    """Only a confirmed return of this particular backup makes a missing file safe."""
    saved = recorded_path(event, target)
    if completed:
        if observed is not None:
            raise Refused(f"Inspect {saved}. This backup was already restored")
        return None
    if observed is None:
        raise Refused(f"Missing recorded backup {saved} for {target}. No completed restore was logged")
    check_backup(event, target, observed, occupied)
    return event


def returned(entry, event, observed, current):
    """Whether a restore attempt put this backup back, by its record or, if it was cut off, by where the file is now."""
    if entry["outcome"] == "cut-off":
        return (any(move["backup"] == event["backup"] for move in entry["moves"])
                and (observed, current) == (None, event.get("identity")))
    return entry.get("restored", {}).get(event["path"]) == event["backup"]


def latest_backup(action, target, record):
    # Never fall through to an older migration after the latest one has been restored.
    for event in events(action):
        if event["outcome"] not in ("removed", "backed-up", "cut-off") or event["path"] != str(target):
            continue
        saved = recorded_path(event, target)
        observed, current = identity(saved), identity(target)
        # A failed restore still records each file it returned.
        completed = any(returned(entry, event, observed, current) for entry in events("restore-mise"))
        if event["outcome"] == "cut-off" and not completed:
            moved = cut_off_move(event, target, observed, current)
            record.setdefault("cut_off", {})[event["action_id"]] = "moved" if moved else "not moved"
            if not moved:
                continue
        digest = None
        if observed is not None and target == SHARED and mode_of(PERSONAL) is not None:
            # Pin bumps change the recorded bytes. Whichever bytes are accepted, pin their digest for this move.
            # A record with no identity is from a version that did not check the drop-in before recording it.
            digest = personal_digest(event.get("personal_sha256") if event.get("identity") else None)
            if not event.get("personal_sha256"):
                raise Refused(f"No recorded ownership of {PERSONAL}")
        return restore_decision(event, target, observed, current is not None, completed), digest
    return None, None


def restore(record, start):
    # Preflight the entire batch, including the shim, before moving the drop-in.
    moves = []
    for action, target in TARGETS.items():
        event, digest = latest_backup(action, target, record)
        if event is not None:
            if digest is not None:
                record["backup"] = str(backup_path(PERSONAL))
                moves.append(dict(path=str(PERSONAL), backup=record["backup"], identity={"sha256": digest}))
            moves.append({key: event[key] for key in ("path", "backup", "identity")})
    if not moves:
        return "absent"
    record["moves"] = moves
    log_event(record, "pending", start)
    record["restored"] = {}
    for move in moves:
        target, saved = Path(move["path"]), Path(move["backup"])
        source, dest = (target, saved) if target == PERSONAL else (saved, target)
        dest.parent.mkdir(parents=True, exist_ok=True)
        check_backup(move, target, identity(source), occupied=False)  # move_file refuses an occupied destination.
        move_file(source, dest)
        if dest == target:
            record["restored"][str(target)] = str(saved)
    return "restored"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=[*TARGETS, "restore"])
    command = parser.parse_args().action
    action = "restore-mise" if command == "restore" else command
    start = time.monotonic_ns()
    record = dict(action=action, action_id=str(uuid.uuid4()))
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (STATE / "restore-mise.jsonl").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                outcome = restore(record, start) if command == "restore" else retire(TARGETS[command], record, start)
            except Exception as error:
                outcome = "refused" if isinstance(error, Refused) else "error"
                record["error"] = f"{type(error).__name__}: {error}"
                print(f"[{action}] ERROR: {error}", file=sys.stderr)
            log_event(record, outcome, start)
    except OSError as error:
        print(f"[{action}] WARN: cannot write migration state in {STATE}: {error}", file=sys.stderr)
        return 1
    return int("error" in record)


if __name__ == "__main__":
    sys.exit(main())

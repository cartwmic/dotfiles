"""Back up the superseded personal mise files. Run with restore before reverting the migration."""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
DATA = Path(os.getenv("XDG_DATA_HOME") or HOME / ".local/share")
STATE = Path(os.getenv("XDG_STATE_HOME") or HOME / ".local/state") / "agent-harness"
BACKUPS = STATE / "backups/mise"
SHARED = HOME / ".config/mise/config.toml"
PERSONAL = SHARED.parent / "conf.d/00-personal.toml"
SHIM = Path(os.getenv("MISE_DATA_DIR") or DATA / "mise") / "shims/workflows"
TARGETS = {"retire-shared-mise-config": SHARED, "retire-workflows-shim": SHIM}


class Refused(Exception):
    """A file needs inspection before it can be moved."""


def query(*args):
    result = subprocess.run(args, cwd=HOME, text=True, capture_output=True, env={**os.environ, "MISE_OFFLINE": "1"})
    if result.returncode:
        raise RuntimeError(f"{args[0]} exited {result.returncode}: {result.stderr.strip()}")
    return result.stdout


def known_config():
    source = Path(os.environ["CHEZMOI_SOURCE_DIR"])
    path = "dot_config/mise/config.toml"
    if SHARED.read_bytes() == (source / path).read_bytes():
        return True
    if not (source / ".git").exists():
        return False
    # Check the exact blob at this path, including older pins, without checking out any revisions.
    git = ["git", "-C", str(source)]
    blob = query(*git, "hash-object", "--no-filters", SHARED).strip()
    history = query(*git, "log", "--format=", "--raw", "--no-abbrev", "--no-renames", "--", path)
    return any(line.split()[3] == blob for line in history.splitlines() if line.startswith(":"))


def backup_path(path):
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return BACKUPS / f"{path.name}.bak.{stamp}"


def provides_workflows(mise):
    # A stale shim alone makes "mise which" report an inactive provider. Ask about every installed version.
    installed = json.loads(query(mise, "ls", "--installed", "--json"))
    tools = [f"{name}@{item['version']}" for name, versions in installed.items() for item in versions]
    return bool(tools) and "workflows" in query(mise, "bin-paths", "--bin-names", *tools).splitlines()


def mode_of(path):
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None


def personal_digest():
    if not stat.S_ISREG(PERSONAL.lstat().st_mode):
        raise Refused(f"Inspect {PERSONAL} before retrying. Expected a regular file")
    # The drop-in depends only on the literal pin file. Render without the host's hooks or state lock.
    source = Path(__file__).resolve().parents[1]
    template = source / "dot_config/mise/conf.d/00-personal.toml.tmpl"
    rendered = subprocess.run([os.environ.get("CHEZMOI_EXECUTABLE") or "chezmoi", "--source", source,
                               "--config", os.devnull, "--config-format", "yaml", "execute-template"],
                              input=template.read_bytes(), capture_output=True)
    if rendered.returncode:
        raise RuntimeError(f"Cannot render {template}: {rendered.stderr.decode(errors='replace').strip()}")
    if PERSONAL.read_bytes() != rendered.stdout:
        raise Refused(f"Inspect {PERSONAL} before retrying. It differs from the generated configuration")
    return hashlib.sha256(rendered.stdout).hexdigest()


def identity(path):
    mode = mode_of(path)
    if mode is None:
        return None
    if stat.S_ISLNK(mode):
        return {"symlink": os.readlink(path)}
    if stat.S_ISREG(mode):
        return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    raise Refused(f"Inspect {path} before retrying. Unexpected file type")


def log_event(record, outcome, start, **extra):
    event = dict(record, **extra, outcome=outcome, ts=datetime.now(timezone.utc).isoformat(),
                 duration_ms=(time.monotonic_ns() - start) // 1_000_000)
    with (STATE / f"{record['action']}.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(event), file=stream, flush=True)
        os.fsync(stream.fileno())


def events(action):
    try:
        lines = (STATE / f"{action}.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    for line in reversed(lines):
        event = json.loads(line)
        if event["action"] == action:
            yield event


def recorded_path(move, target):
    saved = Path(move["backup"])
    if move["path"] != str(target) or saved.parent != BACKUPS or not saved.name.startswith(target.name + ".bak."):
        raise Refused(f"Check the recorded backup for {target}")
    return saved


def check_backup(move, target, observed, occupied, personal_sha256=None):
    """Decide ownership from recorded and observed facts, without following a link or reading a file."""
    saved = recorded_path(move, target)
    if occupied:
        raise Refused(f"Move the existing destination aside before moving {target} and {saved}")
    if target == SHARED and personal_sha256 is not None and personal_sha256 != move.get("personal_sha256"):
        raise Refused(f"Move the changed {PERSONAL} aside before restoring {saved}")
    key = "symlink" if target == SHIM else "sha256"
    if not observed or key not in observed or observed != move.get("identity"):
        raise Refused(f"Inspect {saved} before retrying. The recorded identity of {target} does not match")
    return saved


def endpoints(move, restoring):
    path = Path(move["path"])
    saved = recorded_path(move, path)
    return (saved, path) if restoring and path != PERSONAL else (path, saved)


def reconcile(action, start, attempt_id):
    """Close an interrupted journal entry. Re-plan unfinished moves through the normal gates."""
    # A refusal while inspecting an earlier interruption must not hide that pending entry.
    closed = set()
    for event in events(action):
        if event["outcome"] == "pending" and event["action_id"] not in closed:
            break
        closed.add(event.get("action_id"))
        closed.add(event.get("reconciles_action_id"))
    else:
        return False
    restoring = action == "restore-mise"
    moves = event["moves"] if restoring else [event]
    completed = 0
    returned = {}
    for move in moves:
        target = Path(move["path"])
        if target not in (SHARED, PERSONAL, SHIM) or (not restoring and target != TARGETS[action]):
            raise Refused(f"Unexpected migration target {target}")
        source, dest = endpoints(move, restoring)
        moved = mode_of(source) is None
        check_backup(move, target, identity(dest if moved else source), not moved and mode_of(dest) is not None)
        completed += moved
        if moved and restoring and target != PERSONAL:
            returned[str(target)] = move["backup"]
    retry = dict(event, action_id=attempt_id, reconciles_action_id=event["action_id"])
    if completed == len(moves):
        log_event(retry, "restored" if restoring else "removed", start, reconciled=True)
        return True
    log_event(retry, "error", start, completed=returned,
              error=f"Interrupted after {completed} of {len(moves)} moves. Rechecking remaining files")
    return False


def retire(path, record, start):
    record["path"] = str(path)
    mode = mode_of(path)
    if mode is None:
        return "absent"
    if path == SHARED:
        if mode_of(PERSONAL) is None:
            raise Refused(f"Generate {PERSONAL} before retiring {path}")
        if not stat.S_ISREG(mode):
            raise Refused(f"Expected a regular file at {path}")
        original = identity(path)
        if not known_config():
            raise Refused(f"Check local edits in {path} against dot_config/mise/config.toml before retrying")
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
    check_backup(record, path, identity(path), mode_of(saved) is not None)
    path.rename(saved)
    return "removed"


def restore_decision(event, target, observed, occupied, completed, personal_sha256=None):
    """Only a confirmed return of this particular backup makes a missing file safe."""
    saved = recorded_path(event, target)
    if completed:
        if observed is not None:
            raise Refused(f"Inspect {saved}. This backup was already restored")
        return None
    if observed is None:
        raise Refused(f"Missing recorded backup {saved} for {target}. No completed restore was logged")
    check_backup(event, target, observed, occupied, personal_sha256)
    return event


def latest_backup(action, target):
    # Never fall through to an older migration after the latest one has been restored.
    for event in events(action):
        if event["outcome"] not in ("removed", "backed-up") or event["path"] != str(target):
            continue
        saved = recorded_path(event, target)
        completed = any(
            entry.get("restored" if entry["outcome"] == "restored" else "completed", {}).get(str(target)) == str(saved)
            for entry in events("restore-mise") if entry["outcome"] in ("restored", "error", "refused")
        )
        observed = identity(saved)
        digest = None
        if observed is not None and target == SHARED and mode_of(PERSONAL) is not None:
            digest = personal_digest()
        return restore_decision(event, target, observed, mode_of(target) is not None, completed, digest)
    return None


def restore(record, start):
    # Preflight the entire batch, including the shim, before moving the drop-in.
    moves = []
    for action, target in TARGETS.items():
        reconcile(action, start, record["action_id"])
        event = latest_backup(action, target)
        if event is not None:
            if target == SHARED and mode_of(PERSONAL) is not None:
                record["backup"] = str(backup_path(PERSONAL))
                moves.append(dict(path=str(PERSONAL), backup=record["backup"], identity={"sha256": event["personal_sha256"]}))
            moves.append({key: event[key] for key in ("path", "backup", "identity")})
    if not moves:
        return "absent"
    record["restored"] = {move["path"]: move["backup"] for move in moves if move["path"] != str(PERSONAL)}
    record["moves"] = moves
    log_event(record, "pending", start)
    # A later rename may fail. Record exactly which backups already reached their targets.
    record["completed"] = {}
    for move in moves:
        source, dest = endpoints(move, restoring=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        check_backup(move, Path(move["path"]), identity(source), mode_of(dest) is not None)
        source.rename(dest)
        if dest == Path(move["path"]):
            record["completed"][str(dest)] = str(source)
    del record["completed"]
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
                if reconcile(action, start, record["action_id"]):
                    return 0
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

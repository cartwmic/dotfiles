"""Back up the superseded personal mise files. Run with restore before reverting the migration."""
import argparse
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


def backup(path):
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return path.rename(BACKUPS / f"{path.name}.bak.{stamp}")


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


def retire(path, record):
    record["path"] = str(path)
    mode = mode_of(path)
    if mode is None:
        return "absent"
    if path == SHARED:
        if mode_of(PERSONAL) is None:
            raise Refused(f"Generate {PERSONAL} before retiring {path}")
        if not stat.S_ISREG(mode) or not known_config():
            raise Refused(f"Check local edits in {path} against dot_config/mise/config.toml before retrying")
        record["personal_sha256"] = personal_digest()
    else:
        if not stat.S_ISLNK(mode):
            return "skipped-not-mise"
        mise = shutil.which("mise")
        if not mise:
            raise FileNotFoundError("mise is missing from PATH")
        if not path.samefile(mise):
            return "skipped-not-mise"
        if provides_workflows(mise):
            return "skipped-provided-by-mise"
    record["backup"] = str(backup(path))
    return "backed-up"


def latest_backup(action, target):
    # Only the last successful move for this destination can still be pending.
    try:
        lines = (STATE / f"{action}.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    for line in reversed(lines):
        event = json.loads(line)
        if event["action"] == action and event["outcome"] == "backed-up" and event["path"] == str(target):
            saved = Path(event["backup"])
            if saved.parent != BACKUPS or not saved.name.startswith(target.name + ".bak."):
                raise Refused(f"Check the recorded backup for {target} in {action}.jsonl")
            if mode_of(saved) is None:  # already restored
                return None
            if mode_of(target) is not None:
                raise Refused(f"Move {target} aside before restoring {saved}")
            if target == SHARED and mode_of(PERSONAL) is not None and personal_digest() != event.get("personal_sha256"):
                raise Refused(f"Move the changed {PERSONAL} aside before restoring {saved}")
            return saved
    return None


def restore(record):
    # Preflight both moves before changing either destination.
    moves = {}
    for action, target in TARGETS.items():
        saved = latest_backup(action, target)
        if saved is not None:
            moves[target] = saved
    record["restored"] = {}
    if SHARED in moves and mode_of(PERSONAL) is not None:
        record["backup"] = str(backup(PERSONAL))
    for target, saved in moves.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        saved.rename(target)
        record["restored"][str(target)] = str(saved)
    return "restored" if moves else "absent"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=[*TARGETS, "restore"])
    command = parser.parse_args().action
    action = "restore-mise" if command == "restore" else command
    start = time.monotonic_ns()
    record = dict(action=action, action_id=str(uuid.uuid4()), ts=datetime.now(timezone.utc).isoformat())
    log = STATE / f"{action}.jsonl"
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            try:
                record["outcome"] = restore(record) if command == "restore" else retire(TARGETS[command], record)
            except Exception as error:  # The hook boundary records the cause before failing the apply.
                record["outcome"] = "refused" if isinstance(error, Refused) else "error"
                record["error"] = f"{type(error).__name__}: {error}"
                print(f"[{action}] ERROR: {error}", file=sys.stderr)
            record["duration_ms"] = (time.monotonic_ns() - start) // 1_000_000
            print(json.dumps(record), file=stream, flush=True)
            os.fsync(stream.fileno())
    except OSError as error:
        print(f"[{action}] WARN: cannot write {log}: {error}", file=sys.stderr)
        return 1
    return int("error" in record)


if __name__ == "__main__":
    sys.exit(main())

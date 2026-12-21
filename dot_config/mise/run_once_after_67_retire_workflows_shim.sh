#!/bin/sh
# No pinned tool supplies workflows. Only retire a link to the installed mise executable.
set -eu
exec python3 - <<'PY'
import json
import os
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

home = Path.home()
data = Path(os.getenv("XDG_DATA_HOME") or home / ".local/share")
shim = Path(os.getenv("MISE_DATA_DIR") or data / "mise") / "shims/workflows"
log = Path(os.getenv("XDG_STATE_HOME") or home / ".local/state") / "agent-harness/retire-workflows-shim.jsonl"
start = time.monotonic_ns()
if not os.path.lexists(shim):
    sys.exit(0)

try:
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        outcome = "error"
        try:
            mise = shutil.which("mise")
            if shim.is_symlink() and mise and shim.samefile(mise):
                shim.unlink()
                outcome = "removed"
            else:
                outcome = "skipped-not-mise"
        except OSError as error:
            print(f"[retire_workflows_shim] ERROR: {error}", file=sys.stderr)
        record = dict(action_id=str(uuid.uuid4()), ts=datetime.now(timezone.utc).isoformat(),
                      duration_ms=(time.monotonic_ns() - start) // 1_000_000, outcome=outcome)
        print(json.dumps(record), file=stream)
except OSError as error:
    print(f"[retire_workflows_shim] WARN: cannot write {log}: {error}", file=sys.stderr)
    sys.exit(1)
sys.exit(1 if outcome == "error" else 0)
PY

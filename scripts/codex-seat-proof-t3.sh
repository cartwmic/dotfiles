#!/bin/sh
# codex-seat-proof-t3.sh prove RUN | up | turn RUN | capture RUN | down (AGENT-41 roles-v4, amended lines 56-61). Proof only.
#
# prove RUN   The one isolated proof: up, turn RUN, capture RUN, down, each as its own process so set -e holds in every step.
#             A failed up starts no model turn. A failed turn, capture or down still reaches down.
# up          Fresh scratch: HOME, T3 base dir, project and CODEX_HOME (written by scripts/codex-seat-probe). It checks the
#             reviewed hook files and the provider settings, trusts exactly the five reviewed hooks through the pinned binary's
#             app-server, reopens and checks the complete trusted set, then starts `t3 serve` on loopback and checks that the
#             listener belongs to this server. A failed check stops before any model turn.
# turn RUN    One proof turn through the isolated server. The lock is taken first, so a run has one turn only. Then the pinned
#             binary is re-hashed and the turn-time recheck runs (pin, settings, five trusted hooks, listener). Any failure
#             stops before t3 runs. Raw t3 output stays in the private scratch folder; runs/RUN gets only turn-result.json.
# capture RUN Writes runs/RUN/summary.json: sanitized, no payload copies, with a skeleton of the rollout's shape. Exits 1
#             with GAP lines when a mandatory record is missing or a check fails. Run it before down, also after a failed turn.
# down        Stops the server's process group, checks the port is closed and removes scratch. Also runs when up fails.
#
# Raw scratch is never kept. The live server, the live T3 home and the live seat table are never touched.
set -eu

SELF=$0
PIN_SHA=84ca8a7c07da3efff57c517d4e7936b73c6297d6be744c2281acebcd48de82f8
PIN_BIN="$HOME/.local/share/mise/installs/codex/0.177.3/bin/codex"
REPO=$(cd "$(dirname "$0")/.." && pwd)
PROBE="$REPO/scripts/codex-seat-probe"
STATE_DIR="$HOME/.local/state/agent-41-builder/roles-v4/t3proof"
STATE="$STATE_DIR/current.env"

log() { printf '[codex-seat-proof-t3] %s: %s\n' "$1" "$2" >&2; }

write_fixtures() {
  # The probe's own writer, so the hooks, MCP server and config are the ones the probe tested. Runs with the real HOME.
  export PIN_BIN SCRATCH
  python3 -I - "$PROBE" <<'PY'
import importlib.machinery, importlib.util, json, os, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
scratch = os.environ["SCRATCH"]
project = os.path.join(scratch, "project")
m.write_files(scratch, project, os.path.join(scratch, "probe_hook.py"), os.path.join(scratch, "probe_mcp.py"))
with open(os.path.join(scratch, "policy.json"), "w") as fh:
    json.dump({"deny_form": "json"}, fh)
settings = {"providerInstances": {"probe-codex": {
    "driver": "codex", "displayName": "Probe Codex", "enabled": True,
    "config": {"setupMode": "existing", "binaryPath": os.environ["PIN_BIN"]},
    "environment": [
        {"name": "CODEX_HOME", "value": os.path.join(scratch, "codex_home"), "sensitive": False},
        {"name": "PROBE_SCRATCH", "value": scratch, "sensitive": False},
        {"name": "OP_READ_CACHE_DIR", "value": m.OP_CACHE_DIR, "sensitive": False},
    ]}}}
os.makedirs(os.path.join(scratch, "t3", "userdata"), mode=0o700, exist_ok=True)
with open(os.path.join(scratch, "t3", "userdata", "settings.json"), "w") as fh:
    json.dump(settings, fh)
PY
}

verify_and_trust() {
  # The reviewed scratch files and provider settings, then the pinned binary's app-server trusts exactly the five reviewed
  # hooks and reopens to check the complete trusted set. Nothing here runs a model.
  export PIN_BIN SCRATCH
  python3 -I - "$PROBE" <<'PY'
import importlib.machinery, importlib.util, json, os, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
scratch = os.environ["SCRATCH"]
pin = os.environ["PIN_BIN"]
codex_home = os.path.join(scratch, "codex_home")
project = os.path.join(scratch, "project")
hook_path = os.path.join(scratch, "probe_hook.py")
with open(os.path.join(scratch, "t3", "userdata", "settings.json")) as fh:
    settings = json.load(fh)
problems = m.check_settings(settings, pin, codex_home, scratch)
facts = {}
if not problems:
    found, facts = m.trust_and_verify(pin, m.scratch_env(scratch), scratch, project, hook_path)
    problems += found
if problems:
    for problem in problems:
        print("[codex-seat-proof-t3] FAILED: " + problem.replace(scratch, "<SCRATCH>"), file=sys.stderr)
    sys.exit(1)
fd = os.open(os.path.join(scratch, "trust-facts.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as fh:
    json.dump(facts, fh, indent=2, sort_keys=True)
print("[codex-seat-proof-t3] OK: the five reviewed hooks are trusted and rechecked after reopening", file=sys.stderr)
PY
}

verify_listener() {
  # The listener on PORT is bound to loopback only, and its process group and HOME are this server's.
  python3 -I - "$PROBE" "$PORT" "$PGID" "$SCRATCH/home" <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
port, pgid, home = int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
binds, facts = m.listener_facts(port)
problems = m.check_listener(binds, facts, port, pgid, home)
if problems:
    for problem in problems:
        print("[codex-seat-proof-t3] FAILED: " + problem, file=sys.stderr)
    sys.exit(1)
print("[codex-seat-proof-t3] OK: listener is 127.0.0.1:%d, process group %d, this scratch HOME" % (port, pgid), file=sys.stderr)
PY
}

recheck_for_turn() {
  # The turn-time recheck, before any model use. Starts app-server only. Any problem or exception is a FAILED line and a non-zero status.
  python3 -I - "$PROBE" "$PIN_BIN" "$SCRATCH" "$PORT" "$PGID" <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
binary, scratch = sys.argv[2], sys.argv[3]
port, pgid = int(sys.argv[4]), int(sys.argv[5])
try:
    problems = m.turn_recheck(binary, scratch, port, pgid)
except Exception as error:
    problems = ["turn recheck raised %s" % type(error).__name__]
for problem in problems:
    print("[codex-seat-proof-t3] FAILED: " + problem.replace(scratch, "<SCRATCH>"), file=sys.stderr)
if problems:
    sys.exit(1)
print("[codex-seat-proof-t3] OK: turn recheck: pin, settings, five trusted hooks, listener", file=sys.stderr)
PY
}

record_turn() {
  # Writes runs/RUN/turn-result.json from: $1 the exit code, $2 the private stdout, $3 the private stderr, $4 1 when t3 was
  # started, else 0. The raw files stay in the private scratch folder, which down removes. The run folder gets only the receipt.
  python3 -I - "$PROBE" "$RUN_OUT/turn-result.json" "$1" "$2" "$3" "$4" <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
m.record_turn_result(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6] == "1")
PY
}

free_port() {
  python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()'
}

port_open() {
  # 0 when something accepts on loopback, 1 when the port is closed.
  python3 -I -c 'import socket, sys; s = socket.socket(); s.settimeout(1)
try:
    s.connect(("127.0.0.1", int(sys.argv[1]))); sys.exit(0)
except OSError:
    sys.exit(1)' "$1"
}

down() {
  if [ ! -f "$STATE" ]; then
    log INFO "no proof server state; nothing to stop"
    return 0
  fi
  # shellcheck disable=SC1090
  . "$STATE"
  # The checker stops the process group with os.killpg, then proves it: no member is left and the port refuses connections.
  # It rejects a missing, blank, non-numeric, 0 or 1 group ID before any signal. It exits 0 only when both facts hold.
  # Any other result keeps the scratch folder and the state file as evidence.
  python3 -I - "$PGID" "$PORT" <<'PY'
import os
import re
import signal
import socket
import sys
import time


def fail(message):
    print("[codex-seat-proof-t3] FAILED: " + message, file=sys.stderr)
    sys.exit(1)


def group_has_members(pgid):
    # A zombie stays in its group until it is reaped, so it counts as a member. A missing group is False.
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def wait_until_empty(pgid, seconds):
    deadline = time.monotonic() + seconds
    while group_has_members(pgid) and time.monotonic() < deadline:
        time.sleep(0.2)
    return not group_has_members(pgid)


def port_accepts(port):
    sock = socket.socket()
    sock.settimeout(1)
    try:
        sock.connect(("127.0.0.1", port))
        return True
    except ConnectionRefusedError:
        return False
    finally:
        sock.close()


pgid_text, port_text = sys.argv[1], sys.argv[2]
if not re.fullmatch(r"[0-9]{1,10}", pgid_text):
    fail("refusing to signal: the process group ID is missing or not a number")
pgid = int(pgid_text)
if pgid <= 1 or pgid > 2147483647:
    fail("refusing to signal: group %d is not one a proof server can own" % pgid)
if not re.fullmatch(r"[0-9]{1,5}", port_text) or not 0 < int(port_text) < 65536:
    fail("refusing: the port is missing or not a port number")
port = int(port_text)

try:
    if group_has_members(pgid):
        signal_group(pgid, signal.SIGTERM)
    if not wait_until_empty(pgid, 10):
        signal_group(pgid, signal.SIGKILL)
        if not wait_until_empty(pgid, 3):
            fail("process group %d still has a member after SIGKILL; scratch and state kept" % pgid)
    if port_accepts(port):
        fail("port %d still accepts connections after the group stopped; scratch and state kept" % port)
except PermissionError:
    fail("cannot signal process group %d: permission denied; scratch and state kept" % pgid)
except OSError as error:
    fail("cleanup could not be checked (%s); scratch and state kept" % (error.strerror or type(error).__name__))
PY
  checked=$?
  if [ "$checked" -ne 0 ]; then
    log FAILED "cleanup not verified for process group $PGID, port $PORT; scratch $SCRATCH and the state file are kept"
    return 1
  fi
  case "$SCRATCH" in
    */..*) log FAILED "refusing to remove $SCRATCH: path has a parent reference; state file kept"; return 1 ;;
    /tmp/codex-seat-proof-t3.*) ;;
    *) log FAILED "refusing to remove $SCRATCH: not a proof scratch path; state file kept"; return 1 ;;
  esac
  if ! rm -rf "$SCRATCH"; then
    log FAILED "scratch $SCRATCH could not be removed; state file kept"
    return 1
  fi
  rm -f "$STATE"
  log OK "stopped process group $PGID, port $PORT closed, scratch removed"
}

cleanup_failed_up() {
  # Runs only after a failed up in this invocation: stops what this run started, or removes its own scratch.
  if [ -f "$STATE" ]; then
    down || true
  elif [ -n "${SCRATCH:-}" ] && [ -d "$SCRATCH" ]; then
    case "$SCRATCH" in /tmp/codex-seat-proof-t3.*) rm -rf "$SCRATCH" ;; esac
  fi
}

cleanup_on_exit() {
  if [ "$1" -ne 0 ]; then
    log INFO "up failed (status $1); tearing down"
    cleanup_failed_up
  fi
}

up() {
  mkdir -p "$STATE_DIR"
  chmod 700 "$STATE_DIR"
  if [ -f "$STATE" ]; then
    log REFUSED "a proof server state exists; run down first"
    return 2
  fi
  actual=$(sha256sum "$PIN_BIN" 2>/dev/null | cut -c1-64) || true
  if [ "$actual" != "$PIN_SHA" ]; then
    log REFUSED "pinned binary sha256 is ${actual:-missing}, expected $PIN_SHA"
    return 2
  fi
  SCRATCH=$(mktemp -d /tmp/codex-seat-proof-t3.XXXXXX)
  chmod 700 "$SCRATCH"
  trap 'cleanup_on_exit $?' EXIT
  mkdir -p "$SCRATCH/home" "$SCRATCH/xdg-state" "$SCRATCH/xdg-config" "$SCRATCH/xdg-cache" "$SCRATCH/tmp"
  chmod 700 "$SCRATCH/home" "$SCRATCH/tmp"
  write_fixtures
  git -C "$SCRATCH/project" init -q
  verify_and_trust
  T3DIR="$SCRATCH/t3"
  # Register the scratch project in the fresh base dir before any server exists. The sanitized report survives down(). A failure
  # here stops before the state file, the server or any port exists, so the EXIT trap removes this invocation's scratch.
  mkdir -p "$SCRATCH/private"
  chmod 700 "$SCRATCH/private"
  registration_failure() {
    # $1 step name, $2 numeric exit status, $3 private stderr file name. Raw text is read here only; only the sanitized line is kept.
    report=$(mktemp "$STATE_DIR/registration-failure.XXXXXX")
    chmod 600 "$report"
    python3 -I - "$1" "$2" "$SCRATCH/private/$3" "$SCRATCH" "$HOME" "$report" <<'PY'
import json, re, sys
step, rc, err_path, scratch, home, report = sys.argv[1:7]
try:
    with open(err_path, "rb") as fh:
        found = [line.strip() for line in fh.read().decode("utf-8", "replace").splitlines() if line.strip()]
except OSError:
    found = []
picked = next((line for line in found if re.search(r"(?i)error|fail", line)), found[0] if found else "")
text = picked.replace(scratch, "<SCRATCH>")
if home:
    text = text.replace(home, "<HOME>")
text = re.sub(r"(?<![\w.])/[^\s'\"]+", "<PATH>", text)
text = re.sub(r"(?i)\b(bearer|token|secret|password|passwd|api[_-]?key|auth|authorization|cookie)\b([=:\s]+)\S+", r"\1\2<REDACTED>", text)
text = re.sub(r"[A-Za-z0-9_+/=.-]{24,}", "<REDACTED>", text)
text = re.sub(r"[^\x20-\x7e]", "?", text)[:160]
with open(report, "w", encoding="utf-8") as fh:
    json.dump({"step": step, "exit": int(rc), "diagnostic": text}, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
    log FAILED "$1 did not succeed (exit $2); sanitized report in $report; no model turn was started"
  }
  rc=0
  env -i PATH="$PATH" HOME="$SCRATCH/home" XDG_STATE_HOME="$SCRATCH/xdg-state" XDG_CONFIG_HOME="$SCRATCH/xdg-config" \
    XDG_CACHE_HOME="$SCRATCH/xdg-cache" TMPDIR="$SCRATCH/tmp" LANG=C.UTF-8 \
    t3 project add --base-dir "$T3DIR" "$SCRATCH/project" > "$SCRATCH/private/project-add.out" 2> "$SCRATCH/private/project-add.err" || rc=$?
  if [ "$rc" -ne 0 ]; then
    registration_failure "project add" "$rc" project-add.err
    return 1
  fi
  log OK "scratch project registered in the fresh base dir; no server exists yet"
  PORT=$(free_port)
  # The state is written before the server starts, so down can always find and stop what was started.
  printf 'SCRATCH=%s\nPORT=%s\nPGID=\n' "$SCRATCH" "$PORT" > "$STATE"
  chmod 600 "$STATE"
  setsid env -i PATH="$PATH" HOME="$SCRATCH/home" XDG_STATE_HOME="$SCRATCH/xdg-state" XDG_CONFIG_HOME="$SCRATCH/xdg-config" \
    XDG_CACHE_HOME="$SCRATCH/xdg-cache" TMPDIR="$SCRATCH/tmp" LANG=C.UTF-8 \
    t3 serve --host 127.0.0.1 --port "$PORT" --base-dir "$T3DIR" --no-browser "$SCRATCH/project" \
    >"$SCRATCH/t3-serve.log" 2>&1 &
  PGID=$!
  printf 'SCRATCH=%s\nPORT=%s\nPGID=%s\nT3DIR=%s\nPROJECT=%s\nCODEX_HOME=%s\n' "$SCRATCH" "$PORT" "$PGID" "$T3DIR" "$SCRATCH/project" "$SCRATCH/codex_home" > "$STATE"
  runtime_record_check() {
    # Runs in the wait below. 0 when the server's runtime record exists, names a live process in the owned process group, and
    # holds this port's loopback origin. Otherwise 1 with one fixed sanitized reason on stdout: no raw contents, paths or PIDs.
    python3 -I - "$PORT" "$PGID" "$T3DIR/userdata/server-runtime.json" <<'PY'
import json, os, sys
port, pgid, path = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]


def stop(reason):
    print(reason)
    sys.exit(1)


try:
    with open(path, encoding="utf-8") as fh:
        record = json.load(fh)
except FileNotFoundError:
    stop("the server has not written its runtime record yet")
except (OSError, ValueError):
    stop("the server's runtime record is not readable yet")
if not isinstance(record, dict):
    stop("the server's runtime record has an unexpected shape")
pid = record.get("pid")
if type(pid) is not int or pid <= 1:
    stop("the server's runtime record names no usable process")
try:
    member_group = os.getpgid(pid)
except ProcessLookupError:
    stop("the process named in the runtime record is not live")
except PermissionError:
    stop("the process named in the runtime record cannot be checked")
if member_group != pgid:
    stop("the process named in the runtime record is outside the owned process group")
if record.get("origin") != "http://127.0.0.1:%d" % port:
    stop("the runtime record names an origin other than this port's loopback origin")
PY
  }
  wait_for_ready() {
    port_open "$PORT" || { echo "the port is not open yet"; return 1; }
    runtime_record_check
  }
  i=0
  until reason=$(wait_for_ready); do
    i=$((i + 1))
    if [ "$i" -ge 90 ]; then
      log FAILED "server was not ready on port $PORT in 90 s: $reason; no model turn was started"
      return 1
    fi
    sleep 1
  done
  log OK "server runtime record is live in the owned process group and names this port"
  verify_listener
  # After the listener check: the thread list for the same base dir and project must answer, with no pipe to hide its exit.
  # Its output stays in private scratch. A failure writes the sanitized report as the registration step above does.
  rc=0
  env -i PATH="$PATH" HOME="$SCRATCH/home" XDG_STATE_HOME="$SCRATCH/xdg-state" XDG_CONFIG_HOME="$SCRATCH/xdg-config" \
    XDG_CACHE_HOME="$SCRATCH/xdg-cache" TMPDIR="$SCRATCH/tmp" LANG=C.UTF-8 \
    t3 thread list --base-dir "$T3DIR" --project "$SCRATCH/project" --json > "$SCRATCH/private/project-threads.json" 2> "$SCRATCH/private/project-threads.err" || rc=$?
  if [ "$rc" -ne 0 ]; then
    registration_failure "thread list" "$rc" project-threads.err
    return 1
  fi
  log OK "t3 thread list answered for the scratch project"
  log OK "isolated t3 serve on 127.0.0.1:$PORT, process group $PGID, scratch $SCRATCH"
}

turn() {
  [ -f "$STATE" ] || { log FAILED "no proof server state; run up first"; return 1; }
  # shellcheck disable=SC1090
  . "$STATE"
  run=${1:-}
  if [ -z "$run" ]; then
    log REFUSED "usage: turn RUN"
    return 2
  fi
  port_open "$PORT" || { log FAILED "the proof server is not listening on $PORT"; return 1; }
  RUN_OUT="$STATE_DIR/runs/$run"
  mkdir -p "$RUN_OUT"
  chmod 700 "$STATE_DIR/runs" "$RUN_OUT"
  # noclobber: the lock is created once, so a run has one turn. A failed preflight below still uses the lock, so no retry.
  if ! (set -C; : > "$RUN_OUT/turn-started") 2>/dev/null; then
    log REFUSED "run $run already has a turn; no second attempt"
    return 2
  fi
  PRIVATE="$SCRATCH/private"
  mkdir -p "$PRIVATE"
  chmod 700 "$PRIVATE"
  # Preflight before any model use: the pinned binary is re-hashed, then the turn-time recheck runs.
  rc=0
  started=0
  actual=$(sha256sum "$PIN_BIN" 2>/dev/null | cut -c1-64) || true
  if [ "$actual" != "$PIN_SHA" ]; then
    log FAILED "pinned binary sha256 changed before the turn; no model turn was started"
    rc=1
  elif ! recheck_for_turn; then
    log FAILED "turn recheck failed; no model turn was started"
    rc=1
  fi
  if [ "$rc" -eq 0 ]; then
    model=$(python3 -I - "$PROBE" <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
print(m.MODEL)
PY
)
    prompt=$(python3 -I - "$PROBE" <<'PY'
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
print(m.T3_PROMPT)
PY
)
    started=1
    env -i PATH="$PATH" HOME="$SCRATCH/home" XDG_STATE_HOME="$SCRATCH/xdg-state" XDG_CONFIG_HOME="$SCRATCH/xdg-config" \
      XDG_CACHE_HOME="$SCRATCH/xdg-cache" TMPDIR="$SCRATCH/tmp" LANG=C.UTF-8 \
      t3 thread start --base-dir "$T3DIR" --provider probe-codex --model "$model" --option reasoningEffort=high \
      --title "codex-seat-proof-t3 $run" --wait --json "$PROJECT" "$prompt" \
      > "$PRIVATE/thread-start.json" 2> "$PRIVATE/thread-start.err" || rc=$?
  fi
  record_turn "$rc" "$PRIVATE/thread-start.json" "$PRIVATE/thread-start.err" "$started"
  log INFO "turn $run finished with exit $rc; sanitized receipt in $RUN_OUT/turn-result.json"
  return "$rc"
}

capture() {
  [ -f "$STATE" ] || { log FAILED "no proof server state"; return 1; }
  # shellcheck disable=SC1090
  . "$STATE"
  RUN_OUT="$STATE_DIR/runs/${1:-run}"
  mkdir -p "$RUN_OUT"
  chmod 700 "$STATE_DIR/runs" "$RUN_OUT"
  CAPTURE_MODE=${2:-combined}
  case "$CAPTURE_MODE" in
    combined|wait) ;;
    *) log REFUSED "capture mode must be combined or wait"; return 2 ;;
  esac
  if python3 -I - "$PROBE" "$SCRATCH" "$RUN_OUT" "$CAPTURE_MODE" <<'PY'
import importlib.machinery, importlib.util, json, os, sys
loader = importlib.machinery.SourceFileLoader("codex_seat_probe", sys.argv[1])
spec = importlib.util.spec_from_loader("codex_seat_probe", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
scratch, run_out, mode = sys.argv[2], sys.argv[3], sys.argv[4]
if mode == "wait":
    summary, gaps = m.summarize_wait(scratch, run_out)
else:
    summary, gaps = m.summarize_combined(scratch, run_out)
fd = os.open(os.path.join(run_out, "summary.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as fh:
    json.dump(summary, fh, indent=2, sort_keys=True)
for gap in gaps:
    print("[codex-seat-proof-t3] GAP: " + gap, file=sys.stderr)
sys.exit(0 if not gaps else 1)
PY
  then
    log OK "conclusive summary written to $RUN_OUT/summary.json"
  else
    log FAILED "not conclusive: see the GAP lines and $RUN_OUT/summary.json"
    return 1
  fi
}

prove() {
  # The one proof, in order. Each step is its own process, so set -e holds inside it. Down always runs once up has started.
  run=${1:-}
  if [ -z "$run" ]; then
    log REFUSED "usage: prove RUN"
    return 2
  fi
  rc_up=0
  sh "$SELF" up || rc_up=$?
  if [ "$rc_up" -ne 0 ]; then
    log FAILED "up failed with status $rc_up; no model turn was started"
    return 1
  fi
  rc_turn=0
  sh "$SELF" turn "$run" || rc_turn=$?
  rc_capture=0
  sh "$SELF" capture "$run" || rc_capture=$?
  rc_down=0
  sh "$SELF" down || rc_down=$?
  log INFO "turn exit $rc_turn, capture exit $rc_capture, down exit $rc_down"
  if [ "$rc_turn" -eq 0 ] && [ "$rc_capture" -eq 0 ] && [ "$rc_down" -eq 0 ]; then
    return 0
  fi
  return 1
}

case "${1:-}" in
  prove) prove "${2:-}" ;;
  up) up ;;
  turn) turn "${2:-}" ;;
  capture) capture "${2:-run}" "${3:-combined}" ;;
  down) down ;;
  *) log REFUSED "usage: codex-seat-proof-t3.sh prove RUN | up | turn RUN | capture RUN | down"; exit 2 ;;
esac

#!/usr/bin/env bash
# Replay driver for the watchdog (Trust 2.2a). Self-contained: it runs on a clean kgate pod.
# Usage: bash tests/replays/obl-open/run.sh --ref <main|HEAD>
# Every row prints PASS or FAIL <row> <reason>. There is no skip path.
# Exit 0 only when every row passes.
set -uo pipefail

pass=0
fail=0
ok() { pass=$((pass + 1)); echo "PASS $1"; }
bad() { fail=$((fail + 1)); echo "FAIL $1 $2"; }

ref=""
while [ $# -gt 0 ]; do
  case "$1" in
    --ref) ref="${2:-}"; shift 2 ;;
    *) echo "FAIL driver unknown-argument"; exit 2 ;;
  esac
done
ref="${ref:-HEAD}" # no --ref means HEAD, the branch under test

# Git reads happen before HOME moves to scratch. The real user and home folder name are kept for the privacy deny list (never printed).
real_user=$(id -un 2>/dev/null || true)
real_home_name=$(basename "$HOME")
sha=$(git rev-parse --verify "$ref^{commit}" 2>/dev/null) || { bad setup-ref "ref does not resolve"; exit 1; }
work=$(mktemp -d /tmp/obl-open.XXXXXXXX) || exit 1
cleanup_scratch() {
  if [[ $work == /tmp/obl-open.???????? ]]; then
    rm -rf -- "$work" && [ ! -e "$work" ] || { echo "scratch cleanup failed" >&2; exit 1; }
  else
    exit 1
  fi
}
trap cleanup_scratch EXIT
mkdir "$work/src" "$work/dl" "$work/runtime"

# ---- Setup 1: pinned runtime, checked before extraction.
git show "$sha:.chezmoidata.toml" > "$work/src/chezmoidata.toml" 2>/dev/null || { bad setup-pin "no .chezmoidata.toml at ref"; exit 1; }
pin=$(python3 -I -c 'import sys,pathlib,tomllib; p=tomllib.loads(pathlib.Path(sys.argv[1]).read_text())["t3Pin"]; print(p["version"], p["sha256X64"])' "$work/src/chezmoidata.toml") || { bad setup-pin "unparsable t3Pin"; exit 1; }
read -r version want_sha <<<"$pin"
archive="t3-$version-linux-x64.tar.gz"
curl -fsSL --max-time 300 "https://github.com/pingdotgg/t3code/releases/download/v$version/$archive" -o "$work/dl/$archive" || { bad setup-download "download failed"; exit 1; }
printf '%s  %s\n' "$want_sha" "$work/dl/$archive" | sha256sum -c --status - || { bad setup-sha256 "archive sha256 mismatch, not extracted"; exit 1; }
ok setup-sha256
tar xzf "$work/dl/$archive" -C "$work/runtime" --strip-components=1 || { bad setup-extract "extract failed"; exit 1; }
t3bin="$work/runtime/t3"

# ---- Setup 2: isolated scratch home. Only workflowsEnabled is set in scratch settings.
export HOME="$work/scratch" T3CODE_HOME="$work/scratch/.t3" XDG_STATE_HOME="$work/scratch/.local/state" XDG_CONFIG_HOME="$work/scratch/.config" TMPDIR="$work"
mkdir -p "$T3CODE_HOME/userdata" "$XDG_STATE_HOME" "$XDG_CONFIG_HOME"
printf '{"workflowsEnabled":true}\n' > "$T3CODE_HOME/userdata/settings.json"
# Scratch approvals: watchdog-hourly is enabled in this scratch home only, with no host pin. The approver is a scratch label, not a person.
mkdir -p "$XDG_CONFIG_HOME/agent-harness"
printf 'version: 1\nschedules:\n  watchdog-hourly:\n    kind: t3-workflow\n    schedule: "every 10 minutes"\n    enabled: true\n    approved_by: scratch-driver\n    approved_at: "2026-12-14"\n' > "$XDG_CONFIG_HOME/agent-harness/schedule-approvals.yaml"

# Stage the workflow and its relative imports from the ref under test (chezmoi dot_ names map to dotted names).
git archive "$sha" dot_t3/workflows dot_local/share/agent-harness | tar -x -C "$work/src" || { bad setup-stage "git archive failed"; exit 1; }
mkdir -p "$HOME/.t3" "$HOME/.local/share"
cp -r "$work/src/dot_t3/workflows" "$HOME/.t3/workflows"
cp -r "$work/src/dot_local/share/agent-harness" "$HOME/.local/share/agent-harness"
# A scheduled scan would share state with a manual scan. Remove only this timer
# in the disposable copy and compare every other byte with the archived source.
python3 -I - "$sha" "$HOME/.t3/workflows/stewards.ts" <<'PY' || { bad setup-stage "unexpected timer or source diff"; exit 1; }
import pathlib, subprocess, sys
src = subprocess.check_output(["git", "show", sys.argv[1] + ":dot_t3/workflows/stewards.ts"])
copy = pathlib.Path(sys.argv[2])
timer = b'    triggers: [every("10 minutes")],\n'
if copy.read_bytes() != src or src.count(timer) != 1:
    sys.exit(1)
before, after = src.split(timer)
if not before.rsplit(b"workflow(", 1)[-1].lstrip().startswith(b'"watchdog-hourly",'):
    sys.exit(1)
copy.write_bytes(before + after)
if copy.read_bytes() != before + after:
    sys.exit(1)
PY
ok setup-stage

# ---- Stubs and seams. They are exported before the server starts, because the server keeps its environment for its whole life.
# Thread reads and sends use the pinned binary. The triage stub is a fixed info verdict (no model call). Ledger, obl and agent-check point at paths that do not exist: "missing", no alert.
stubs="$work/stubs"; mkdir -p "$stubs"
cat > "$stubs/triage" <<'EOF'
#!/bin/sh
cat > "$SCRATCH_TRIAGE_INPUT" || exit 1
if [ -n "$SCRATCH_TRIAGE_FILE" ] && [ -f "$SCRATCH_TRIAGE_FILE" ]; then cat "$SCRATCH_TRIAGE_FILE"; exit 0; fi
printf '%s\n' '{"severity":"info","summary":"scratch stub triage","recommended_action":"ack"}'
EOF
chmod +x "$stubs/triage"
# Scratch-only wrapper on both env seams the watchdog uses for thread sends and reads (ASK_OWNER_T3_BIN, WATCHDOG_T3_BIN). It swaps the public Main id,
# read from stewards.ts at this ref, for the scratch Main thread, and passes every other argument to the pinned binary unchanged. Labelled scratch-remapped in PROVENANCE.md.
main_pub_id=$(git show "$sha:dot_t3/workflows/stewards.ts" 2>/dev/null | grep -o 'const MAIN_THREAD_ID *= *"[0-9a-f-]\{36\}"' | grep -o '[0-9a-f-]\{36\}' | head -1)
cat > "$stubs/truncate.py" <<'PY'
import sys, json, hashlib
tok, n, log = sys.argv[1], int(sys.argv[2]), sys.argv[3]
d = json.load(sys.stdin)
m = d.get("messages") or []
k = None
for i, x in enumerate(m):
    if tok in str(x.get("text", "")):
        k = i
        break
omit = None
keep = m
if k is not None and k >= 1:
    omit = m[k - 1]
    keep = m[:k - 1] + m[k:]
pad = [{"role": "system", "runId": "pad", "text": "pad"} for _ in range(max(0, n - len(keep)))]
d["messages"] = (pad + keep)[-n:]
returned = len(d["messages"])
with open(log, "a", encoding="utf8") as f:
    f.write("truncate-window n=%d returned=%d kept=%d pad=%d marker=%s\n" % (n, returned, len(keep), len(pad), "yes" if k is not None else "no"))
    if omit is not None:
        f.write("truncate-omit %s %s\n" % (hashlib.sha256(str(omit.get("text", "")).encode("utf8")).hexdigest(), omit.get("runId") or "-"))
print(json.dumps(d))
PY
chmod +x "$stubs/truncate.py"
cat > "$stubs/drop.py" <<'PY'
import sys, json
tok, log = sys.argv[1], sys.argv[2]
d = json.load(sys.stdin)
m = d.get("messages") or []
keep = [x for x in m if tok not in str(x.get("text", ""))]
with open(log, "a", encoding="utf8") as f:
    f.write("drop-count dropped=%d\n" % (len(m) - len(keep)))
d["messages"] = keep
print(json.dumps(d))
PY
cat > "$stubs/empty.py" <<'PY'
import sys, json
d = json.load(sys.stdin)
d["messages"] = []
print(json.dumps(d))
PY
cat > "$stubs/t3-shim" <<'EOF'
#!/bin/sh
# Scratch only. The fault file (SCRATCH_FAULT_FILE) names one fault and its argument, or is absent on a clean tick. It is read on every call.
#   send-fail [THREAD]        a send is refused before it goes out. Only sends to THREAD when one is named.
#   alias-suggest ALIAS REAL  a send to ALIAS is refused, its first stderr line suggesting REAL as t3 does. A read of ALIAS is answered from REAL. A send to REAL passes.
#   wrong-thread TOKEN        the first send whose text holds TOKEN goes to scratch Main instead. The send log keeps the intended thread and Main.
#   read-fail                 every read is refused.
#   pre-send-read-fail        only the one-message read (the pre-send anchor) is refused.
#   read-garbage              every read prints text that is not JSON.
#   read-truncate THREAD TOKEN  a read of THREAD with more than one message omits the message before the one holding TOKEN (the anchor) and is padded to the requested size. Other threads pass through.
#   drop-marker THREAD TOKEN    every multi-message read of THREAD omits the messages that hold TOKEN. Other threads pass through.
#   thread-gone ID            a read-back read of ID (more than one message) is refused: thread is no longer available. Pre-send reads pass.
#   thread-state ID           a read-back read of ID (more than one message) returns the thread with no messages. Pre-send reads pass.
# SCRATCH_EVENT_LOG gets one line per fault hit (verdict hit) and per passed-through send or read (verdict pass): kind, verdict, original thread, mapped thread, detail.
fault=$(cat "$SCRATCH_FAULT_FILE" 2>/dev/null)
fmode=${fault%% *}
farg=""
case "$fault" in *" "*) farg=${fault#* } ;; esac
here=$(dirname "$0")
main_scratch=$(cat "$SCRATCH_MAIN_FILE" 2>/dev/null)
ev() { [ -n "${SCRATCH_EVENT_LOG:-}" ] && printf '%s %s %s %s %s\n' "$1" "$2" "$3" "$4" "$5" >> "$SCRATCH_EVENT_LOG"; return 0; }
# thread_id_of prints the thread id of a "thread ..." call, whichever order its words come in. --messages, --base-dir and --output-schema take the next word.
thread_id_of() {
  [ "${1:-}" = thread ] || return 0
  shift
  sub_seen=0; want=0
  for a in "$@"; do
    if [ "$want" = 1 ]; then want=0; continue; fi
    case "$a" in
      --messages|--base-dir|--output-schema) want=1 ;;
      --*|-) ;;
      *) if [ "$sub_seen" = 0 ]; then sub_seen=1; else printf '%s' "$a"; return 0; fi ;;
    esac
  done
  return 0
}
# The thread id as the watchdog passed it (before the remap). It goes to the send and read logs with the mapped id.
orig_id=$(thread_id_of "$@")
n=$#; i=0
while [ "$i" -lt "$n" ]; do
  a=$1; shift; i=$((i + 1))
  if [ -n "$SCRATCH_MAIN_PUBLIC" ] && [ -n "$main_scratch" ] && [ "$a" = "$SCRATCH_MAIN_PUBLIC" ]; then a=$main_scratch; fi
  set -- "$@" "$a"
done
mapped_id=$(thread_id_of "$@")
msgs_n=""; prev=""
for a in "$@"; do if [ "$prev" = --messages ]; then msgs_n=$a; fi; prev=$a; done
# A thread send is logged (its temp copy of the text, the original id, the mapped id) and passed on unchanged, unless a send fault applies.
if [ "$1" = thread ] && [ "$2" = send ]; then
  if [ "$fmode" = send-fail ] && { [ -z "$farg" ] || [ "$orig_id" = "$farg" ]; }; then
    echo "scratch fault: send refused" >&2
    printf 'faulted %s\n' "$orig_id" >> "$SCRATCH_SEND_LOG.faulted"
    ev send-fail hit "$orig_id" "$mapped_id" -
    exit 1
  fi
  if [ "$fmode" = alias-suggest ] && [ "$orig_id" = "${farg%% *}" ]; then
    ev alias-suggest hit "$orig_id" "${farg#* }" -
    echo "Did you mean \`${farg#* }\`?" >&2
    exit 1
  fi
  tmp=$(mktemp "$SCRATCH_SEND_DIR/send.XXXXXX")
  cat > "$tmp"
  if [ "$fmode" = wrong-thread ] && [ "$#" = 4 ] && [ ! -e "$SCRATCH_SEND_LOG.rerouted" ] && grep -q -F -- "$farg" "$tmp"; then
    : > "$SCRATCH_SEND_LOG.rerouted"
    ev wrong-thread hit "$orig_id" "$main_scratch" -
    mapped_id=$main_scratch
    set -- thread send "$main_scratch" -
  fi
  printf '%s %s %s\n' "$tmp" "$orig_id" "$mapped_id" >> "$SCRATCH_SEND_LOG"
  ev send pass "$orig_id" "$mapped_id" -
  exec "$SCRATCH_REAL_T3" "$@" < "$tmp"
fi
# Reads. The faults are listed at the top. A read of an alias is answered from the real thread it stands for.
if [ "$1" = thread ] && [ "$2" = show ]; then
  if [ "$fmode" = alias-suggest ] && [ "$orig_id" = "${farg%% *}" ]; then
    realid=${farg#* }
    j=0; na=$#
    while [ "$j" -lt "$na" ]; do
      a=$1; shift; j=$((j + 1))
      if [ "$a" = "$orig_id" ]; then a=$realid; fi
      set -- "$@" "$a"
    done
    mapped_id=$realid
  fi
  printf '%s %s\n' "$orig_id" "$mapped_id" >> "$SCRATCH_READ_LOG"
  case "$fmode" in
    read-fail)
      ev read-fail hit "$orig_id" "$mapped_id" "$msgs_n"
      echo "scratch fault: read refused" >&2; exit 1 ;;
    pre-send-read-fail)
      case " $* " in *" --messages 1 "*)
        ev pre-send-read-fail hit "$orig_id" "$mapped_id" 1
        echo "scratch fault: pre-send read refused" >&2; exit 1 ;;
      esac ;;
    read-garbage)
      ev read-garbage hit "$orig_id" "$mapped_id" "$msgs_n"
      echo "scratch fault: not json"; exit 0 ;;
    read-truncate)
      # The argument is THREAD TOKEN. Only a multi-message read of THREAD is truncated; unrelated reads pass through.
      if [ "${msgs_n:-0}" -gt 1 ] && [ "$orig_id" = "${farg%% *}" ]; then
        out=$("$SCRATCH_REAL_T3" "$@") || exit $?
        ev read-truncate hit "$orig_id" "$mapped_id" "$msgs_n"
        printf '%s' "$out" | python3 -I "$here/truncate.py" "${farg#* }" "$msgs_n" "$SCRATCH_EVENT_LOG"
        exit $?
      fi ;;
    drop-marker)
      # The argument is THREAD TOKEN. Leave the one-message pre-send lookup intact.
      if [ "${msgs_n:-0}" -gt 1 ] && [ "$orig_id" = "${farg%% *}" ]; then
        out=$("$SCRATCH_REAL_T3" "$@") || exit $?
        ev drop-marker hit "$orig_id" "$mapped_id" "$msgs_n"
        printf '%s' "$out" | python3 -I "$here/drop.py" "${farg#* }" "$SCRATCH_EVENT_LOG"
        exit $?
      fi ;;
    thread-gone)
      if [ "${msgs_n:-0}" -gt 1 ] && [ "$orig_id" = "$farg" ]; then
        ev read-gone hit "$orig_id" "$mapped_id" "$msgs_n"
        echo "thread is no longer available" >&2; exit 1
      fi ;;
    thread-state)
      if [ "${msgs_n:-0}" -gt 1 ] && [ "$orig_id" = "$farg" ]; then
        out=$("$SCRATCH_REAL_T3" "$@") || exit $?
        ev read-state hit "$orig_id" "$mapped_id" "$msgs_n"
        printf '%s' "$out" | python3 -I "$here/empty.py"
        exit $?
      fi ;;
  esac
  ev read pass "$orig_id" "$mapped_id" "$msgs_n"
  # On the corrected destination, present an active reply on the initial read.
  # The expanded history, the send and the receipt all use the scratch server.
  if [ "$fmode" = alias-suggest ] && [ "$orig_id" = "${farg#* }" ] && [ "$msgs_n" = 1 ]; then
    out=$("$SCRATCH_REAL_T3" "$@") || exit $?
    printf '%s' "$out" | python3 -I -c '
import json, sys
d = json.load(sys.stdin)
d["thread"]["activeRunId"] = "scratch-active-turn"
d["messages"] = [{"role": "assistant", "runId": "scratch-active-turn", "text": "partial reply"}]
print(json.dumps(d))'
    exit $?
  fi
  # Canned thread state for the scratch items (a running turn, a pending task, a blocked wait, a thread that is gone, a read that is refused). A thread not in the file is read by the real CLI.
  if [ -n "$SCRATCH_CANNED_FILE" ] && [ -f "$SCRATCH_CANNED_FILE" ]; then
    canned=$(python3 -I -c 'import sys,json
argv = sys.argv[1:]
path, ident = argv[0], argv[-1]
try:
    table = json.load(open(path, encoding="utf8"))
except Exception:
    sys.exit(4)
hit = table.get(ident)
if hit is None: sys.exit(4)
if hit.get("error"): sys.exit(5)
if hit.get("gone"): sys.exit(3)
print(json.dumps({"thread": hit["thread"], "messages": []}))' "$SCRATCH_CANNED_FILE" "$orig_id" 2>/dev/null); rc=$?
    if [ "$rc" = 0 ]; then printf '%s\n' "$canned"; exit 0; fi
    if [ "$rc" = 3 ]; then echo "thread is no longer available" >&2; exit 1; fi
    if [ "$rc" = 5 ]; then echo "scratch fault: thread read refused" >&2; exit 1; fi
  fi
fi
exec "$SCRATCH_REAL_T3" "$@"
EOF
chmod +x "$stubs/t3-shim"
export SCRATCH_EVENT_LOG="$work/events.log"; : > "$SCRATCH_EVENT_LOG"
export SCRATCH_REAL_T3="$t3bin" SCRATCH_MAIN_PUBLIC="$main_pub_id" SCRATCH_MAIN_FILE="$XDG_STATE_HOME/agent-ops/main-thread-id"
export SCRATCH_FAULT_FILE="$XDG_STATE_HOME/agent-ops/fault" SCRATCH_CANNED_FILE="$XDG_STATE_HOME/agent-ops/canned-threads.json"
# Clean ticks start with no fault file at all (absent, not an empty file). A fault group creates it and removes it again.
mkdir -p "$XDG_STATE_HOME/agent-ops"; rm -f "$SCRATCH_FAULT_FILE"
export SCRATCH_TRIAGE_INPUT="$work/triage-input.json"
export SCRATCH_SEND_DIR="$work/sends" SCRATCH_SEND_LOG="$work/sends.log" SCRATCH_READ_LOG="$work/reads.log" SCRATCH_TRIAGE_FILE="$stubs/triage-summary.json"
mkdir -p "$SCRATCH_SEND_DIR"; : > "$SCRATCH_SEND_LOG"; : > "$SCRATCH_READ_LOG"
export WATCHDOG_T3_BIN="$stubs/t3-shim" ASK_OWNER_T3_BIN="$stubs/t3-shim" WATCHDOG_TRIAGE_BIN="$stubs/triage"
export WATCHDOG_AGENT_CHECK_BIN=/nonexistent/agent-check WATCHDOG_LEDGER_BIN="$stubs/ledger" WATCHDOG_OBL_BIN="$stubs/obl" WATCHDOG_OPEN_ITEMS_BIN=/nonexistent/open-items

# ---- Setup 3: real loopback server with the pinned binary.
port=$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()') # a free loopback port per run, so runs can share kgate
export PATH="$work/runtime:$PATH"
(cd "$HOME" && exec setsid "$t3bin" serve --base-dir "$T3CODE_HOME" --no-browser --host 127.0.0.1 --port "$port") > "$work/server.log" 2>&1 &
srv=$!
# Every exit stops the scratch server first (the script is ending, so no later group runs). A run that a signal cut short is then dead before seq_exit looks for a live run and puts the set-aside state back.
trap 'kill -TERM -- "-$srv" 2>/dev/null || kill "$srv" 2>/dev/null; wait "$srv" 2>/dev/null; if declare -F seq_exit >/dev/null; then seq_exit; fi; cleanup_scratch' EXIT
trap 'exit 1' INT TERM HUP
# Wait for the server's own readiness line before the first CLI call (an early CLI call raced server ownership).
ready=0
# safety-deadline: stop on a stuck server without letting a CLI call take ownership.
for _ in $(seq 1 40); do
  if grep -qi "listening\|127.0.0.1:$port" "$work/server.log" 2>/dev/null; then ready=1; break; fi
  kill -0 "$srv" 2>/dev/null || break
  sleep 1
done
if [ "$ready" != 1 ]; then
  bad setup-server "scratch server did not report readiness"
  exit 1
fi
fail_registration() {
  bad setup-server "scratch server failed to answer workflow list"
  echo "diagnostic: server log, last 20 lines, cut to 200 characters"
  tail -n 20 "$work/server.log" | cut -c1-200
  echo "diagnostic: workflow list stderr, last 5 lines"
  tail -n 5 "$work/list.err" | cut -c1-200
  echo "diagnostic: userdata entries and processes named t3 or node"
  ls -la "$T3CODE_HOME/userdata" 2>&1 | cut -c1-160 | head -20
  ps -eo pid,ppid,args 2>/dev/null | grep -E "t3|node" | grep -v grep | cut -c1-160 | head -10
  exit 1
}
up=0
# safety-deadline: a listening process that cannot list workflows is a setup failure.
for _ in $(seq 1 60); do
  if "$t3bin" workflow list --base-dir "$T3CODE_HOME" --json > "$work/list.out" 2> "$work/list.err"; then up=1; break; fi
  kill -0 "$srv" 2>/dev/null || { echo "diagnostic: server process exited early"; break; }
  sleep 1
done
[ "$up" = 1 ] || fail_registration
ok setup-server

# ---- Run capture. One path for every watchdog-hourly tick: registration, R1, R3, L1, L5, L6-L9, L7, R4-R5, R6-R9, the B1 faults, wrong-thread and empty, L8, L8-ledger, the source variants, L1-ledger and D1-routine.
# drive_run KEY [NOW_MS] starts one run and settles only on that run's own id. It never calls ok or bad, so it is safe inside $(...). Callers read KEY.status.
#   Clock: NOW_MS, when given, is written as WATCHDOG_NOW for this tick only and removed when the tick ends. Empty means real time.
#   Faults: a fault file is allowed only while drive_fault_ok is 1 (set around the fault groups). A clean tick that finds one fails with fault-file-present.
#   Card: a run waiting on its watchdog-alert question is answered only when that is its one question, within five minutes of askedAt, through the scratch CLI with explicit --base-dir: workflow signal --run <run> --wait watchdog-alert --id watchdog-alert-KEY '{"choice":"ack"}'. The run is then waited to completed, and its handle-watchdog-choice step and alerted:ack row are required. Other runs are never answered.
#   Proof: exactly one completed scan-recent-logs step with a result object (this run's own result), and exactly one watchdog-scan row in this run's own log slice. On HEAD (strict) every required field must exist in both, and the result and the row must agree on every shared field. On --ref main a missing newer field is recorded in KEY.diag, not failed.
#   Files: KEY.status (one word), KEY.rows (this run's log lines), KEY.result.json (the step result), KEY.run.json (the final show), KEY.question.json, KEY.ack.json, KEY.start.out (private), KEY.sends and KEY.reads (this run's shim lines), KEY.diag (field names only).
drive_fault_ok=0
drive_strict=1; [ "$ref" = main ] && drive_strict=0
r1_log="$XDG_STATE_HOME/agent-ops/workflows.jsonl"
l1_env="$XDG_CONFIG_HOME/agent-harness/watchdog.env"
cat > "$work/drive.py" <<'PY'
import atexit
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time

t3bin, base, log, work, key, now_ms, fault_ok, strict, env_file, fault_file, send_log, read_log = sys.argv[1:13]
fault_ok = fault_ok == "1"
strict = strict == "1"
# deny (argv 13, default off): the log is mode 0200 from the before-read to the after-read, so the server's scan cannot read it. Off, nothing below this line runs.
deny = len(sys.argv) > 13 and sys.argv[13] == "1"
deny_rec = None
rid = None  # the run this tick started, once it has one
TERMINAL = ("completed", "failed", "crashed", "cancelled", "stopped", "skipped")
BAD_END =("failed", "crashed", "cancelled", "stopped", "skipped")
WAIT_STATES = ("waiting", "paused")
REQUIRED = ["planRepeatFlagged", "planRepeatNew", "sourceErrors", "livenessSources", "livenessItems", "sourceStatus", "livenessFlagged", "waiverRefused", "waiverNew", "readbackFailures", "cardReadbackFailures", "cardNoticeFailures", "noticeCut"]
ALIAS = {"errorsLastHour": "agentCheckErrors"}
SKIP = {"details", "quietItems", "gates", "enabled"}


def out(suffix, text):
    with open(os.path.join(work, key + "." + suffix), "w", encoding="utf8") as f:
        f.write(text)


def lines_of(path):
    try:
        with open(path, encoding="utf8") as f:
            return f.readlines()
    except OSError:
        return []


def set_clock(value):
    # Only this tool's WATCHDOG_NOW line changes. Every other line of the env file is kept.
    kept = [l if l.endswith("\n") else l + "\n" for l in lines_of(env_file) if not l.startswith("WATCHDOG_NOW=")]
    if value:
        kept.append("WATCHDOG_NOW=%s\n" % value)
    os.makedirs(os.path.dirname(env_file), exist_ok=True)
    with open(env_file, "w", encoding="utf8") as f:
        f.write("".join(kept))


def unlock_log():
    # Puts the log's mode back from before the lock, and writes the lock record (KEY.deny.json). Does nothing once the record is written.
    global deny_rec
    if deny_rec is None:
        return
    rec = deny_rec
    deny_rec = None
    try:
        os.chmod(log, int(rec["mode_before"], 8))
        rec["mode_after"] = "%o" % (os.stat(log).st_mode & 0o777)
        rec["restored"] = rec["mode_after"] == rec["mode_before"]
    except OSError as e:
        rec["restored"] = False
        rec["restore_error"] = type(e).__name__
    out("deny.json", json.dumps(rec, sort_keys=True) + "\n")


def deny_lock():
    # Runs between the before-read and the start of the run. The log becomes mode 0200 (owner write only). This process then tries to read it, and records what happened.
    global deny_rec
    st = os.stat(log)
    deny_rec = {"uid": os.geteuid(), "mode_before": "%o" % (st.st_mode & 0o777)}
    atexit.register(unlock_log)
    try:
        os.chmod(log, 0o200)
    except OSError as e:
        deny_rec["lock_error"] = type(e).__name__
        finish("deny-lock-failed")
    deny_rec["mode_during"] = "%o" % (os.stat(log).st_mode & 0o777)
    try:
        with open(log, "rb") as f:
            f.read(1)
        deny_rec["read_during"] = "readable"
    except OSError as e:
        deny_rec["read_during"] = "refused: %s" % type(e).__name__


def steps_text(d):
    # The step names and statuses of a run, for a diagnostic. No step results and no text.
    steps = [s for s in (d.get("steps") or []) if isinstance(s, dict)] if isinstance(d, dict) else []
    return ", ".join("%s=%s" % (s.get("name", "?"), s.get("status", "?")) for s in steps) or "none"


def settle_or_flag():
    # A run this tick started must end before the tick returns, or a restore that follows could be written over by it. Waits up to two minutes; a run still live after that is written to KEY.live.
    if rid is None:
        return
    deadline = time.monotonic() + 120
    while True:
        d = show(rid)
        status = run_of(d).get("status") if d is not None else None
        if status in TERMINAL:
            return
        if time.monotonic() > deadline:
            out("live", "%s\n" % (status or "unknown"))
            return


def write_slices():
    # This tick's log, send and read slices. The log's mode is put back first, so the log can be read.
    unlock_log()
    lines = lines_of(log)[before:]
    out("rows", "".join(lines))
    out("sends", "".join(lines_of(send_log)[send_before:]))
    out("reads", "".join(lines_of(read_log)[read_before:]))
    return lines


def bad_end(d, word):
    # A run that ended badly keeps its final show, and this tick's slices (the checks read them to name the failure). If its scan step completed, that result is kept too.
    write_slices()
    out("run.json", json.dumps(d, sort_keys=True) + "\n")
    for s in (d.get("steps") or []) if isinstance(d, dict) else []:
        if isinstance(s, dict) and s.get("name") == "scan-recent-logs" and s.get("status") == "completed" and isinstance(s.get("result"), dict):
            out("result.json", json.dumps(s["result"], sort_keys=True) + "\n")
    finish(word, 1, "steps: " + steps_text(d))


def finish(word, code=1, diag=""):
    settle_or_flag()
    unlock_log()
    if now_ms:
        set_clock("")
    out("status", word + "\n")
    if diag:
        out("diag", diag + "\n")
    sys.exit(code)
def run_t3(args, timeout=90):
    return subprocess.run([t3bin] + args, capture_output=True, text=True, timeout=timeout)


def parse_start(text):
    # The run id comes from the parsed JSON only: run.runId must be a non-empty string.
    try:
        d = json.loads(text)
    except ValueError:
        return None, "start-not-json"
    run = d.get("run") if isinstance(d, dict) else None
    rid = run.get("runId") if isinstance(run, dict) else None
    if not isinstance(rid, str) or rid == "":
        return None, "start-run-id-missing"
    return rid, ""


def show(rid):
    try:
        r = run_t3(["workflow", "show", rid, "--base-dir", base, "--json"])
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def run_of(d):
    run = d.get("run")
    return run if isinstance(run, dict) else {}


def pending_alert(rid):
    try:
        r = run_t3(["workflow", "questions", "--base-dir", base, "--json"])
    except subprocess.TimeoutExpired:
        return None, ""
    if r.returncode != 0:
        return None, ""
    try:
        qs = json.loads(r.stdout)
    except ValueError:
        return None, "questions-not-json"
    if not isinstance(qs, list):
        return None, "questions-not-a-list"
    mine = [q for q in qs if isinstance(q, dict) and q.get("runId") == rid]
    if not mine:
        return None, ""
    if len(mine) > 1:
        return None, "card-ambiguous"
    if mine[0].get("name") != "watchdog-alert":
        return None, "other-wait"
    return mine[0], ""


def parse_when(text):
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", text if isinstance(text, str) else "")
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)


os.makedirs(work, exist_ok=True)
out("status", "running\n")
if not fault_ok and os.path.exists(fault_file):
    finish("fault-file-present")
if now_ms:
    set_clock(now_ms)
os.makedirs(os.path.dirname(log), exist_ok=True)
open(log, "a", encoding="utf8").close()
before = len(lines_of(log))
send_before = len(lines_of(send_log))
read_before = len(lines_of(read_log))
if deny:
    deny_lock()

try:
    start = run_t3(["workflow", "start", "--base-dir", base, "--key", "driver-" + key, "--input", "{}", "--json", "watchdog-hourly"])
except subprocess.TimeoutExpired:
    finish("start-timeout")
out("start.out", start.stdout)
if start.returncode != 0:
    finish("start-failed")
rid, why = parse_start(start.stdout)
if rid is None:
    finish(why)
# From here on, every exit waits for this run (settle_or_flag). rid is set at module level, so finish can read it.

alert = None
settled = False
# Each show is a blocking CLI call. Only this run's state can end the wait.
deadline = time.monotonic() + 150
while time.monotonic() < deadline:
    d = show(rid)
    if d is not None:
        run = run_of(d)
        if run.get("runId") != rid:
            finish("show-run-id-mismatch")
        state = run.get("status")
        if state == "completed":
            settled = True
            break
        if state in BAD_END:
            bad_end(d, state)
        if state in WAIT_STATES:
            alert, why = pending_alert(rid)
            if why:
                finish(why)
            if alert is not None:
                break
if not settled and alert is None:
    finish("not-settled-in-time")

ack = None
if alert is not None:
    out("question.json", json.dumps(alert, sort_keys=True) + "\n")
    asked = parse_when(alert.get("askedAt"))
    if asked is None:
        finish("ack-asked-at-unreadable")
    waited = (dt.datetime.now(dt.timezone.utc) - asked).total_seconds()
    if waited > 300:
        finish("ack-late")
    sig_id = "watchdog-alert-" + key
    try:
        sig = run_t3(["workflow", "signal", "--base-dir", base, "--run", rid, "--wait", "watchdog-alert", "--id", sig_id, '{"choice":"ack"}'])
    except subprocess.TimeoutExpired:
        finish("ack-timeout")
    reply = (sig.stdout.strip().splitlines() or [""])[0]
    if sig.returncode != 0 or reply not in ("Delivered.", "Already delivered."):
        finish("ack-not-delivered")
    ack = {"run": rid, "signal_id": sig_id, "reply": reply, "seconds_from_ask": round(waited, 1)}
    out("ack.json", json.dumps(ack, sort_keys=True) + "\n")
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        d = show(rid)
        if d is not None:
            run = run_of(d)
            if run.get("runId") != rid:
                finish("show-run-id-mismatch")
            state = run.get("status")
            if state == "completed":
                break
            if state in BAD_END:
                bad_end(d, state)
    else:
        finish("ack-not-completed")

d = show(rid)
if d is None:
    finish("final-show-failed")
run = run_of(d)
if run.get("runId") != rid:
    finish("final-run-id-mismatch")
if run.get("status") != "completed":
    finish("final-status-not-completed", 1, "steps: " + steps_text(d))
out("run.json", json.dumps(d, sort_keys=True) + "\n")
steps = [s for s in (d.get("steps") or []) if isinstance(s, dict)]
scan_steps = [s for s in steps if s.get("name") == "scan-recent-logs"]
if len(scan_steps) != 1:
    finish("scan-step-count-%d" % len(scan_steps))
if scan_steps[0].get("status") != "completed":
    finish("scan-step-not-completed")
res = scan_steps[0].get("result")
if not isinstance(res, dict):
    finish("scan-result-missing")
out("result.json", json.dumps(res, sort_keys=True) + "\n")
choice_steps = [s for s in steps if s.get("name") == "handle-watchdog-choice"]
if ack is not None and (len(choice_steps) != 1 or choice_steps[0].get("status") != "completed"):
    finish("alert-not-handled")
ack_note = ""
if ack is not None:
    rr = run.get("result")
    if not (isinstance(rr, dict) and rr.get("outcome") == "alerted:ack"):
        if strict:
            finish("ack-outcome-not-alerted-ack")
        ack_note = "; ack outcome not alerted:ack (diag only on main)"

slice_lines = write_slices()
rows = []
for line in slice_lines:
    if line.strip():
        try:
            rows.append(json.loads(line))
        except ValueError:
            finish("row-not-json")
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1:
    finish("scan-rows-%d-in-interval" % len(scans), 1, "scan times: " + ", ".join(str(r.get("utc")) for r in scans))
scan = scans[0]
if scan.get("workflow") != "watchdog-hourly":
    finish("scan-row-not-watchdog")
if ack is not None:
    acked = [r for r in rows if r.get("workflow") == "watchdog-hourly" and r.get("outcome") == "alerted:ack"]
    if len(acked) != 1:
        finish("ack-row-count-%d" % len(acked))

absent = [k for k in REQUIRED if k not in res or k not in scan]
mismatch = []
for k in sorted(res):
    if k in SKIP:
        continue
    rk = ALIAS.get(k, k)
    if rk in scan and res[k] != scan[rk]:
        mismatch.append(rk)
diag = "absent: %s; mismatch: %s%s; steps: %s" % (", ".join(absent) or "none", ", ".join(mismatch) or "none", ack_note, steps_text(d))
if strict and (absent or mismatch):
    finish("result-absent" if absent else "result-mismatch", 1, diag)
finish("completed", 0, diag)
PY
# ---- Isolated state for a group (the R6-R9 fresh groups now; later groups call the same two functions). The server keeps XDG_STATE_HOME for its whole life, so a group sets the private state aside between settled runs, starts with a blank log, no saved flags and quiet off, and puts the exact originals back when it ends, whether or not a tick failed. After a restore that does not come back exactly, no later group starts.
seq_name=""; seq_failed=""; seq_broken=""; seq_out=""
cat > "$work/seq.py" <<'PY'
import hashlib, json, os, shutil, sys

action, hold, evidence, log, env = sys.argv[1:6]
files = sys.argv[4:]  # the log and the env file first, then the state files that seq_begin sets aside


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def mode(path):
    return "%o" % (os.stat(path).st_mode & 0o777)


def save(data):
    with open(evidence, "w", encoding="utf8") as f:
        json.dump(data, f, sort_keys=True, indent=1)
        f.write("\n")


if action == "begin":
    if os.path.lexists(hold):
        print("an earlier sequence was not restored")
        sys.exit(1)
    os.makedirs(hold)
    recs = []
    try:
        for i, p in enumerate(files):
            rec = {"path": p, "existed": os.path.lexists(p)}
            recs.append(rec)
            if rec["existed"]:
                rec["sha256"], rec["mode"] = digest(p), mode(p)
                rec["saved"] = os.path.join(hold, str(i))
                os.replace(p, rec["saved"])
        for rec in recs:
            if rec["path"] == env:
                # The fresh env: the original's lines without the clock and without any switch line, plus quiet off.
                orig = []
                if rec["existed"]:
                    with open(rec["saved"], encoding="utf8") as f:
                        orig = f.readlines()
                kept = [l if l.endswith("\n") else l + "\n" for l in orig if not l.startswith(("WATCHDOG_NOW=", "STEWARD_WATCHDOG_"))]
                os.makedirs(os.path.dirname(env), exist_ok=True)
                with open(env, "w", encoding="utf8") as f:
                    f.write("".join(kept) + "STEWARD_WATCHDOG_QUIET=0\n")
            elif rec["path"] == log:
                with open(log, "w", encoding="utf8"):
                    pass
    except OSError as e:
        for rec in reversed(recs):
            if rec.get("saved") and os.path.lexists(rec["saved"]):
                os.replace(rec["saved"], rec["path"])
        shutil.rmtree(hold, ignore_errors=True)
        print("could not set the state aside (%s)" % type(e).__name__)
        sys.exit(1)
    save({"files": recs})
    print("begun")
elif action == "end":
    with open(evidence, encoding="utf8") as f:
        man = json.load(f)
    recs = man["files"]
    problems = []
    # A run still live at the restore could write over the restored state. Any .live file written since this group began names one.
    folder = os.path.dirname(evidence)
    begun = os.path.getmtime(evidence)
    live = sorted(n for n in os.listdir(folder) if n.endswith(".live") and os.path.getmtime(os.path.join(folder, n)) >= begun)
    if live:
        # Nothing is put back while a run is live: it could write over the restored state. The set-aside files stay where they are, and seq_end stops the driver.
        print("live: a run was still live at the restore (%s); nothing restored" % ", ".join(live))
        sys.exit(3)
    fresh_log_bytes = None
    for rec in recs:
        if rec["path"] == log and os.path.lexists(log):
            fresh_log_bytes = os.path.getsize(log)
        try:
            if os.path.lexists(rec["path"]):
                os.remove(rec["path"])
        except OSError as e:
            problems.append("could not remove a fresh file (%s)" % type(e).__name__)
    for i, rec in enumerate(recs):
        if not rec["existed"]:
            if os.path.lexists(rec["path"]):
                problems.append("file %d left behind" % i)
            continue
        try:
            os.replace(rec["saved"], rec["path"])
            if digest(rec["path"]) != rec["sha256"]:
                problems.append("file %d: digest differs" % i)
            if mode(rec["path"]) != rec["mode"]:
                problems.append("file %d: mode differs" % i)
        except OSError as e:
            problems.append("file %d: not restored (%s)" % (i, type(e).__name__))
    man["end"] = {"fresh_log_bytes": fresh_log_bytes, "problems": problems}
    save(man)
    if problems:
        print("problems: " + "; ".join(problems))
        sys.exit(1)
    shutil.rmtree(hold, ignore_errors=True)
    print("restored")
else:
    print("unknown action")
    sys.exit(1)
PY
seq_begin() {  # $1: the group's name (letters, digits and dashes). Returns 1 and sets seq_failed when the group must not start.
  seq_failed=""
  if [ -n "$seq_broken" ]; then seq_failed="$1: not started, an earlier restore did not come back exactly"; return 1; fi
  for h in "$work"/seq-hold-*; do
    if [ -e "$h" ]; then seq_failed="$1: not started, a set-aside state from an earlier group is still in place"; return 1; fi
  done
  seq_out=$(python3 -I "$work/seq.py" begin "$work/seq-hold-$1" "$work/seq-$1.json" "$r1_log" "$l1_env" "$alerted_json" "$XDG_STATE_HOME/agent-ops/open-items.json" "$XDG_STATE_HOME/agent-ops/agent-check.jsonl" "$XDG_STATE_HOME/agent-ops/canned-threads.json" "$XDG_STATE_HOME/agent-ops/fault" "$stubs/obl" "$stubs/ledger" "$SCRATCH_TRIAGE_FILE" 2>&1)
  if [ "$seq_out" = begun ]; then seq_name="$1"; return 0; fi
  seq_failed="$1: could not start a blank state (${seq_out:-no output})"; return 1
}
seq_end() {  # Puts the set-aside state back exactly and checks each file's digest and mode. A run still live (seq.py exit 3) stops the driver instead: the scratch server is stopped, nothing is restored, and the set-aside state stays in place. Called from the EXIT trap too, so the trap path stops the same way. A failed restore sets seq_broken, so no later group starts.
  seq_out=$(python3 -I "$work/seq.py" end "$work/seq-hold-$seq_name" "$work/seq-$seq_name.json" "$r1_log" "$l1_env" 2>&1); seq_rc=$?
  if [ "$seq_rc" = 3 ]; then
    seq_failed="$seq_name: a run was still live at the restore"; seq_broken="$seq_failed"
    # The EXIT trap owns server shutdown. seq_broken prevents a second restore.
    case "$seq_name" in
      r3x-progress) bad R3 "$seq_failed. Driver stopped with state set aside.${r3_hist:+ Historical: $r3_hist}${r3x_probs:-}" ;;
      d1-recorded-*) bad D1 "$seq_failed. Driver stopped with state set aside." ;;
      l69) bad L6-L9 "$seq_failed. Driver stopped with state set aside." ;;
      l7) bad L7 "$seq_failed. Driver stopped with state set aside." ;;
      r4r5) bad R4-R5 "$seq_failed. Driver stopped with state set aside." ;;
      dl-complete|dl-gap|fa-repeat|fa-liveness) bad false-alert "$seq_failed. Driver stopped with state set aside." ;;
      b1|b1c|b1m|b1g|b1mr) bad B1-faults "$seq_failed. Driver stopped with state set aside." ;;
      b1wt) bad B1-wrong-thread "$seq_failed. Driver stopped with state set aside." ;;
      b1rt) bad B1-retry "$seq_failed. Driver stopped with state set aside." ;;
      *) bad R6-R9 "$seq_failed. Driver stopped with state set aside.${r6_probs:+ Earlier problems:$r6_probs}" ;;
    esac
    exit 1
  fi
  if [ "$seq_out" != restored ]; then seq_failed="$seq_name: restore: ${seq_out:-no output}"; seq_broken="$seq_failed"; fi
}

seq_exit() {  # Runs on every exit (explicit exit, a set -u abort or a signal). Puts back a set-aside state that no group put back. Does nothing once a restore has failed.
  if [ -n "$seq_name" ] && [ -z "$seq_broken" ] && [ -e "$work/seq-hold-$seq_name" ]; then
    seq_failed=""
    seq_end
    if [ -n "$seq_failed" ]; then echo "set-aside state not restored at exit: $seq_failed" >&2; fi
  fi
}

# drive_run KEY [NOW_MS] [DENY]. DENY 1 makes the log mode 0200 for this one tick (the scan cannot read it); drive.py puts the mode back and writes KEY.deny.json.
drive_run() {
  rm -f "$work/$1.status" "$work/$1.diag"
  python3 -I "$work/drive.py" "$t3bin" "$T3CODE_HOME" "$r1_log" "$work" "$1" "${2:-}" "$drive_fault_ok" "$drive_strict" "$l1_env" "$SCRATCH_FAULT_FILE" "$SCRATCH_SEND_LOG" "$SCRATCH_READ_LOG" "${3:-0}" >/dev/null 2>>"$work/drive.err"
}
run_slice() { drive_run "$1" "${2:-}" "${3:-0}"; cat "$work/$1.status" 2>/dev/null || echo none; }

# ---- Registration: one manual watchdog-hourly run through the real CLI must complete on scratch, with its own scan row and result.
drive_run reg-1 ""
reg_st=$(cat "$work/reg-1.status" 2>/dev/null)
if [ "$reg_st" = completed ]; then ok setup-workflow-registered
else
  bad setup-workflow-registered "watchdog-hourly run status is '${reg_st:-none}', not completed"
  echo "diagnostic: run status words only"; echo "${reg_st:-none}"
fi

# ---- Scratch threads (empty recipients). Adapted from the probe that was verified on kgate: a real thread.create through the scratch server's WebSocket, with the codex provider and an offline model, and no codex binary on PATH. No model is called.
# The Coordinator id goes to the scratch agent-ops file. Ids are kept in the private work folder and never printed.
thr_out=$(python3 -I - "$t3bin" "$T3CODE_HOME" "$port" "$work/threads.out" "$XDG_STATE_HOME/agent-ops" 2>"$work/threads.err" <<'PY'
import os, re, json, shutil, subprocess, sys, uuid
binary, base, port, out, ops = sys.argv[1:6]
env = dict(os.environ)
wd = env["HOME"]
def cli(*a):
    return subprocess.run([binary, *a, "--base-dir", base], env=env, cwd=wd, capture_output=True, timeout=25, text=True)
pr = os.path.join(wd, "scratch-project")
os.makedirs(pr, exist_ok=True)
add = cli("project", "add", pr, "--title", "isolated")
issued = cli("auth", "session", "issue", "--ttl", "5m", "--scope", "orchestration:read", "--scope", "orchestration:operate", "--token-only")
if issued.returncode != 0 or not issued.stdout.strip():
    print("FAIL no session token"); sys.exit(1)
if shutil.which("codex", path=env["PATH"]):
    print("FAIL codex on PATH"); sys.exit(1)
m = re.search(r"Added project (\S+)", add.stdout)
if not m:
    print("FAIL project add"); sys.exit(1)
projectId = m.group(1)
script = """
const {token,payload}=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
(async()=>{
  const r=await fetch('http://127.0.0.1:PORT/api/auth/websocket-ticket',{method:'POST',headers:{authorization:'Bearer '+token,'x-t3-orchestration-protocol':'2'}});
  if(!r.ok){console.log('ticket http',r.status);process.exit(1)}
  const {ticket}=await r.json();
  const ws=new WebSocket('ws://127.0.0.1:PORT/ws?orchestrationProtocol=2&wsTicket='+encodeURIComponent(ticket));
  setTimeout(()=>process.exit(3),8000).unref();
  ws.onerror=()=>{console.log('ws failed');process.exit(2)};
  ws.onopen=()=>ws.send(JSON.stringify({_tag:'Request',id:'1',tag:'orchestration.dispatchCommand',payload,headers:[]}));
  ws.onmessage=e=>{
    const m=JSON.parse(e.data);
    if(m._tag==='Exit'&&m.exit?._tag==='Success'){console.log('empty creation ok');ws.close();process.exit(0)}
    console.log('reply',JSON.stringify(m).slice(0,480));process.exit(1)
  }
})()
""".replace("PORT", port)
def make_thread(title):
    dest = str(uuid.uuid4())
    payload = dict(type="thread.create", createdBy="agent", creationSource="mcp", commandId=str(uuid.uuid4()), threadId=dest, projectId=projectId, title=title, modelSelection=dict(instanceId="codex", model="offline"), runtimeMode="approval-required", interactionMode="default", branch=None, worktreePath=None)
    create = subprocess.run(["node", "-e", script], input=json.dumps(dict(token=issued.stdout.strip(), payload=payload)), cwd=wd, env=env, text=True, capture_output=True, timeout=15)
    if create.returncode != 0:
        print("FAIL create", title, create.returncode); sys.exit(1)
    shown = json.loads(cli("thread", "show", dest, "--messages", "50", "--json").stdout)
    if shown.get("messages") != []:
        print("FAIL not empty", title); sys.exit(1)
    return dest
coord = make_thread("Coordinator")
main = make_thread("Main")
main_empty = make_thread("Main empty")
os.makedirs(ops, exist_ok=True)
with open(os.path.join(ops, "coordinator-thread-id"), "w", encoding="utf8") as f:
    f.write(coord + "\n")
with open(os.path.join(ops, "main-thread-id"), "w", encoding="utf8") as f:
    f.write(main + "\n")
with open(os.path.join(ops, "main-empty-thread-id"), "w", encoding="utf8") as f:
    f.write(main_empty + "\n")
with open(out, "w", encoding="utf8") as f:
    f.write("ok\n")
print("ok")
PY
)
if [ "$thr_out" = ok ]; then ok scratch-threads
else bad scratch-threads "scratch Coordinator and Main threads were not created empty: ${thr_out:-no output}"; head -n 2 "$work/threads.err" | cut -c1-200; fi

# ---- Drift check: the Main id in stewards.ts must equal the one in decision.ts.
main_decision=$(git show "$sha:dot_t3/workflows/decision.ts" 2>/dev/null | grep -o 'const MAIN_THREAD_ID *= *"[0-9a-f-]\{36\}"' | grep -o '"[0-9a-f-]\{36\}"' | head -1)
main_stewards=$(git show "$sha:dot_t3/workflows/stewards.ts" 2>/dev/null | grep -o 'const MAIN_THREAD_ID *= *"[0-9a-f-]\{36\}"' | grep -o '"[0-9a-f-]\{36\}"' | head -1)
if [ -n "$main_stewards" ] && [ "$main_stewards" = "$main_decision" ]; then ok main-drift
else bad main-drift "stewards.ts MAIN_THREAD_ID missing or differs from decision.ts"; fi

# ---- Structural delivery check (row A3): two sendToThread( calls remain in stewards.ts after the change.
# Three parts: exactly two sendToThread( calls; the steward reply goes through deliverNotice; the watchdog-alert card's askOwner passes notify: false.
struct=$(git show "$sha:dot_t3/workflows/stewards.ts" 2>/dev/null | python3 -I -c '
import re, sys
s = sys.stdin.read()
problems = []
sends = s.count("sendToThread(")
if sends != 2: problems.append("%d sendToThread( calls, want 2" % sends)
if "deliverNotice(\"coordinator-reply\"" not in s: problems.append("steward reply is not on deliverNotice")
alert = re.search(r"askOwner\(\s*\"watchdog-alert\"", s)
if not alert: problems.append("no watchdog-alert askOwner")
elif "notify: false" not in s[alert.start():alert.start() + 900]: problems.append("watchdog-alert askOwner does not pass notify: false")
print("; ".join(problems) or "ok")
' 2>/dev/null || echo "unreadable")
if [ "$struct" = ok ]; then ok structural-delivery
else bad structural-delivery "$struct"; fi

# ---- Historical fixtures (labelled historical-sanitized, #1570). Read from this script's own folder, so they are the same at either ref.
here=$(cd "$(dirname "$0")" && pwd)
fx="$here/fixtures"
# R1: 27 plan-failed ends inside the named hour (18:51:45-19:51:45 UTC). The fixture also holds one pre-window pair (one work item, 18:44:17 UTC) that the six-hour lookback must read: 28 ends in total.
read -r r1_hour r1_total <<<"$(python3 -I -c '
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
ends = [r for r in rows if r.get("kind") == "end-plan-failed"]
print(sum(1 for r in ends if "2026-12-12T18:51:45" <= r["utc"] < "2026-12-12T19:51:46"), len(ends))
' "$fx/r1-plan-failures.jsonl" 2>/dev/null || echo "0 0")"
r1_items=$(grep -o '"item": "item-[0-9]*"' "$fx/r1-plan-failures.jsonl" 2>/dev/null | sort -u | wc -l)
d1_rows=$(grep -c '"kind": "recorded-watchdog-row"' "$fx/d1-recorded-scans.jsonl" 2>/dev/null || true)
if [ "${r1_hour:-0}" = 27 ] && [ "${r1_total:-0}" = 28 ] && [ "$r1_items" = 14 ] && [ "${d1_rows:-0}" = 6 ]; then ok fixtures-present
else bad fixtures-present "R1 stops in the hour ${r1_hour:-0} want 27, all ${r1_total:-0} want 28, items $r1_items want 14; D1 scan rows ${d1_rows:-0} want 6"; fi

# ---- R1-R2 (real row): seed the recorded plan-failed stops into the scratch log, rebased so the last one is a minute old, then tick the real scan once.
# The scan's own count of repeat flags is read back. Base has no repeat detection, so it reports 0.
r1_log="$XDG_STATE_HOME/agent-ops/workflows.jsonl"
mkdir -p "$(dirname "$r1_log")"
seed_utc=$(python3 -I -c '
import sys, json, datetime as dt
src, dst = sys.argv[1], sys.argv[2]
rows = [json.loads(l) for l in open(src, encoding="utf8") if l.strip()]
def parse(s): return dt.datetime.strptime(s[:23], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=dt.timezone.utc)
now = dt.datetime.now(dt.timezone.utc)
shift = (now - dt.timedelta(minutes=1)) - max(parse(r["utc"]) for r in rows)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
with open(dst, "a", encoding="utf8") as f:
    for r in rows:
        r = {k: v for k, v in r.items() if k not in ("label", "kind")}
        r["utc"] = iso(parse(r["utc"]) + shift)
        f.write(json.dumps(r) + "\n")
print(iso(now))
' "$fx/r1-plan-failures.jsonl" "$r1_log" 2>/dev/null) || seed_utc=""
# Clean receipts before R1: no fault file, and both scratch destinations read directly as empty. Nothing has been sent yet.
r1_st=""; r3_st=""; r1_probs=""
coord_id=$(cat "$XDG_STATE_HOME/agent-ops/coordinator-thread-id" 2>/dev/null | tr -d '\n')
main_real=$(cat "$XDG_STATE_HOME/agent-ops/main-thread-id" 2>/dev/null | tr -d '\n')
r1_clean=$(python3 -I -c '
import sys, json, subprocess, os
t3bin, base, ops, fault = sys.argv[1:5]
probs = []
if os.path.exists(fault): probs.append("fault file present")
for name, f in (("Coordinator", "coordinator-thread-id"), ("Main", "main-thread-id")):
    try:
        tid = open(os.path.join(ops, f), encoding="utf8").read().strip()
    except OSError:
        probs.append(name + " id missing"); continue
    try:
        r = subprocess.run([t3bin, "thread", "show", tid, "--messages", "50", "--json", "--base-dir", base], capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout)
    except (ValueError, subprocess.TimeoutExpired):
        probs.append(name + " not readable"); continue
    if d.get("messages") != []: probs.append(name + " not empty before R1")
print("ok" if not probs else "; ".join(probs))
' "$t3bin" "$T3CODE_HOME" "$XDG_STATE_HOME/agent-ops" "$SCRATCH_FAULT_FILE" 2>/dev/null || echo unreadable)
# R1 checks, on this tick's own captures only. The scan must count the 12 new flags and escalate in that same scan.
cat > "$work/r1-check.py" <<'PY'
import sys, json
rows_path, res_path, coord, main_pub, main_real, sends_path, reads_path, alerted_path, t0_s, t1_s = sys.argv[1:11]
t0, t1 = int(t0_s), int(t1_s)
from datetime import datetime, timezone
def time_matches(iso, ms):
    # The row's time is an ISO string of the saved send time, truncated to whole milliseconds.
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return isinstance(ms, (int, float)) and round(dt.timestamp() * 1000) == int(ms)
rows = [json.loads(l) for l in open(rows_path, encoding="utf8") if l.strip()]
res = json.load(open(res_path, encoding="utf8"))
scans = [(i, r) for i, r in enumerate(rows) if r.get("action") == "watchdog-scan"]
if len(scans) != 1:
    print("%d scan rows in this run, want one" % len(scans)); sys.exit(0)
si, s = scans[0]
probs = []
for label, v in (("result", res.get("planRepeatFlagged")), ("row", s.get("planRepeatFlagged"))):
    if int(v or 0) != 12: probs.append("planRepeatFlagged %s=%s, want 12" % (label, v))
if int(s.get("planRepeatNew") or 0) != 12: probs.append("planRepeatNew=%s, want 12" % s.get("planRepeatNew"))
def sent(kind):
    return [(i, r) for i, r in enumerate(rows) if r.get("action") == "watchdog-delivery" and r.get("kind") == kind and r.get("outcome") == "sent"]
esc = sent("main-escalation")
if len(esc) != 1:
    probs.append("%d main escalation(s) sent in the R1 scan, want one" % len(esc))
else:
    e = esc[0][1]
    items = e.get("items")
    n = len(items) if isinstance(items, list) else int(items or 0)
    if n != 12: probs.append("the main escalation names %d items, want 12" % n)
    if e.get("anchor") != "empty": probs.append("the main escalation anchor is %s, want empty" % e.get("anchor"))
    if e.get("destination") != main_pub: probs.append("the main escalation destination is not the Main constant")
pr = sent("plan-repeat")
if len(pr) != 1:
    probs.append("%d plan-repeat notice(s) sent, want one" % len(pr))
else:
    p = pr[0][1]
    if p.get("destination") != coord: probs.append("the plan-repeat notice did not go to the Coordinator")
    if p.get("anchor") != "empty": probs.append("the plan-repeat notice anchor is %s, want empty" % p.get("anchor"))
sent_all = [(i, r) for i, r in enumerate(rows) if r.get("action") == "watchdog-delivery" and r.get("outcome") == "sent"]
cards = sent("watchdog-alert")
if len(cards) != 1:
    probs.append("%d watchdog-alert card(s) sent in the R1 tick, want one" % len(cards))
elif cards[0][0] <= si:
    probs.append("the R1 card was sent before the scan")
else:
    cd = cards[0][1]
    if cd.get("anchor") != "anchor": probs.append("the card anchor is %s, want anchor" % cd.get("anchor"))
    if cd.get("destination") != coord: probs.append("the R1 card did not go to the Coordinator")
# Cross-check every R1 send: one saved record with the same marker, destination, anchor and attempt, sent inside the R1 window, and one captured text that holds the marker and went to the same destination.
try:
    with open(alerted_path, encoding="utf8") as f:
        saved = json.load(f).get("deliveries") or []
except (OSError, ValueError, AttributeError):
    saved = []
    probs.append("the saved delivery records are unreadable")
caps = []
for line in open(sends_path, encoding="utf8"):
    p = line.split()
    if len(p) >= 3:
        with open(p[0], "rb") as f:
            caps.append((p, f.read().decode("utf8", "replace")))
for i, s in sent_all:
    m = s.get("marker")
    if not isinstance(m, str) or not m:
        probs.append("an R1 send has no marker"); continue
    recs = [d for d in saved if isinstance(d, dict) and d.get("marker") == m]
    if len(recs) != 1:
        probs.append("an R1 send has %d saved records, want 1" % len(recs)); continue
    d = recs[0]
    if d.get("kind") != s.get("kind") or d.get("dest") != s.get("destination") or d.get("anchor") != s.get("anchor") or d.get("attempt") != s.get("attempt"):
        probs.append("an R1 send does not match its saved record (kind, destination, anchor or attempt)")
    if not (isinstance(d.get("sentAt"), (int, float)) and t0 <= d["sentAt"] <= t1):
        probs.append("an R1 send is saved outside the R1 window")
    if not time_matches(s.get("time"), d.get("sentAt")):
        probs.append("an R1 send's row time does not match its saved send time")
    dest_orig = main_pub if s.get("destination") == main_pub else s.get("destination")
    dest_real = main_real if s.get("destination") == main_pub else s.get("destination")
    hit = [p for p, text in caps if ("[%s]" % m) in text]
    if len(hit) != 1:
        probs.append("an R1 send has %d captured texts with its marker, want 1" % len(hit))
    elif hit[0][1] != dest_orig or hit[0][2] != dest_real:
        probs.append("an R1 send was captured for another destination")
pairs = [l.split() for l in open(sends_path, encoding="utf8") if l.strip()]
if not any(len(p) >= 3 and p[1] == main_pub and p[2] == main_real for p in pairs):
    probs.append("no shim send line maps the Main constant to scratch Main")
reads = [l.split() for l in open(reads_path, encoding="utf8") if l.strip()]
if not any(len(p) >= 2 and p[0] == main_pub and p[1] == main_real for p in reads):
    probs.append("no shim read line maps the Main constant to scratch Main")
print("; ".join(probs))
PY
if [ -z "$seed_utc" ]; then
  bad R1-R2 "seed failed: could not write the recorded stops into the scratch log"
else
  r1_t0=$(python3 -I -c 'import time; print(int(time.time() * 1000))')
  drive_run r1-1 ""
  r1_t1=$(python3 -I -c 'import time; print(int(time.time() * 1000))')
  r1_st=$(cat "$work/r1-1.status" 2>/dev/null)
  if [ "$r1_st" = completed ]; then
    r1_probs=$(python3 -I "$work/r1-check.py" "$work/r1-1.rows" "$work/r1-1.result.json" "$coord_id" "$main_pub_id" "$main_real" "$work/r1-1.sends" "$work/r1-1.reads" "$XDG_STATE_HOME/agent-ops/watchdog-alerted.json" "$r1_t0" "$r1_t1" 2>&1)
  else
    r1_probs="the R1 tick did not complete (status ${r1_st:-none})"
  fi
  if [ "$r1_clean" = ok ] && [ -z "$r1_probs" ]; then ok R1-R2
  else bad R1-R2 "clean receipts: ${r1_clean}; R1 tick: ${r1_probs:-ok}"; fi
fi
# ---- B1-empty (the empty boundary, real sends and real read-backs, no fault file). R1 sent the Coordinator plan-repeat notice and the first Main escalation to empty threads, so their saved anchors are empty.
# Right after R1, the saved pending records of those two sends are captured (sent inside the R1 window only), and the scratch Coordinator and Main threads are read with the step 2 CLI checks. Both threads must hold the markers.
# Then one clean tick, be-confirm (real clock), must read both markers back by their empty anchors, and the saved records must be confirmed. Nothing is faulted.
be_result="not run"
print_be() { if [ "$be_result" = ok ]; then ok B1-empty; else bad B1-empty "$be_result"; fi; }
alerted_json="$XDG_STATE_HOME/agent-ops/watchdog-alerted.json"
cat > "$work/cli-read.py" <<'PY'
import sys, json, subprocess
t3bin, base, tid, n = sys.argv[1:5]
rest = sys.argv[5:]
expect_log = None
if rest[:1] == ["--expect"]:
    if len(rest) < 2:
        print("the sent-text capture is not named"); sys.exit(0)
    expect_log, rest = rest[1], rest[2:]
markers = rest
N = int(n)
# The pinned thread detail (orchestratorMcp.ts, OrchestratorMcpThreadDetail): 28 required keys and 12 optional keys. Only key names are ever printed.
REQUIRED = {"threadId": "str", "projectId": "str", "title": "str", "createdBy": "actor", "creationSource": "str", "status": "str", "latestRunId": "str|null", "activeRunId": "str|null", "providerInstanceId": "str", "model": "str", "runtimeMode": "str", "interactionMode": "str", "linkedPullRequest": "obj|null", "titleRegeneration": "obj|null", "branch": "str|null", "worktreePath": "str|null", "parentThreadId": "str|null", "relationshipToParent": "fork|subagent|null", "runCount": "int", "itemCount": "int", "pendingRequestCount": "int", "archived": "bool", "settled": "bool", "settledAt": "str|null", "snoozed": "bool", "snoozedUntil": "str|null", "createdAt": "str", "updatedAt": "str"}
OPTIONAL = {"link": "str", "pullRequests": "list", "pullRequestCount": "int", "openPullRequestCount": "int", "lastTitleRegeneration": "obj|null", "readOnly": "true", "delegatedFrom": "obj", "pendingQuestionRequestIds": "list", "pinned": "bool", "group": "obj", "blockedOnThreadWait": "bool", "pendingBackgroundTasks": "list"}
MSG_KEYS = {"role", "runId", "text"}
MSG_ROLES = ("user", "assistant", "system")
def kind_ok(kind, v):
    if kind == "str": return isinstance(v, str)
    if kind == "actor": return v in ("user", "agent", "system")
    if kind == "str|null": return v is None or isinstance(v, str)
    if kind == "int": return type(v) is int and v >= 0
    if kind == "bool": return type(v) is bool
    if kind == "obj": return isinstance(v, dict)
    if kind == "obj|null": return v is None or isinstance(v, dict)
    if kind == "list": return isinstance(v, list)
    if kind == "true": return v is True
    if kind == "fork|subagent|null": return v is None or v in ("fork", "subagent")
    return False
def thread_problems(t, want):
    if not isinstance(t, dict):
        return ["the thread is not an object"]
    probs = []
    for k in sorted(REQUIRED):
        if k not in t: probs.append("thread lacks required key " + k)
        elif not kind_ok(REQUIRED[k], t[k]): probs.append("thread key " + k + " has the wrong type")
    for k in sorted(OPTIONAL):
        if k in t and not kind_ok(OPTIONAL[k], t[k]): probs.append("thread key " + k + " has the wrong type")
    for k in sorted(t):
        if k not in REQUIRED and k not in OPTIONAL: probs.append("thread has unknown key " + str(k))
    if t.get("threadId") != want: probs.append("thread is not the requested thread")
    return probs
def read(k):
    try:
        r = subprocess.run([t3bin, "thread", "show", "--messages", str(k), "--json", tid, "--base-dir", base], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None, "read timed out"
    if r.returncode != 0:
        return None, "read refused"
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return None, "read is not JSON"
    if not isinstance(d, dict) or not isinstance(d.get("thread"), dict) or not isinstance(d.get("messages"), list):
        return None, "read has no thread object or messages list"
    return d, ""
def messages_problems(msgs, k):
    probs = []
    if len(msgs) > k:
        probs.append("more than %d messages returned" % k)
    for m in msgs:
        if not isinstance(m, dict) or set(m.keys()) != MSG_KEYS:
            probs.append("a message does not have exactly role, runId, text"); break
        if m.get("role") not in MSG_ROLES or not isinstance(m.get("text"), str) or not (m.get("runId") is None or isinstance(m.get("runId"), str)):
            probs.append("a message field has the wrong type or value"); break
    return probs
def read_checked(k):
    d, why = read(k)
    if why:
        return None, [why]
    probs = thread_problems(d["thread"], tid)
    if "error" not in d:
        probs.append("the read has no error field")
    elif d["error"] is not None and not isinstance(d["error"], str):
        probs.append("the read error has the wrong type")
    return d, probs + messages_problems(d["messages"], k)
full, probs = read_checked(N)
if full is None:
    print(probs[0]); sys.exit(0)
msgs = full["messages"]
texts = [m["text"] if isinstance(m, dict) and isinstance(m.get("text"), str) else "" for m in msgs]
if expect_log is not None:
    # The sent texts for this thread, oldest first, from the capture of every send the shim logged (each send's temp copy holds its exact text).
    exp = []
    try:
        for line in open(expect_log, encoding="utf8"):
            p = line.split()
            if len(p) >= 3 and p[2] == tid:
                with open(p[0], "rb") as f:
                    exp.append(f.read().decode("utf8"))
    except (OSError, ValueError):
        probs.append("the sent-text capture is unreadable")
    if not exp and not probs:
        probs.append("no sends to this thread in the capture")
    for k in (1, 2, 50):
        part, pr = read_checked(k)
        if part is None:
            probs.append("--messages %d read failed" % k); break
        probs += pr
        got = [m["text"] if isinstance(m, dict) and isinstance(m.get("text"), str) else None for m in part["messages"]]
        if got != exp[-k:]:
            probs.append("--messages %d is not the newest %d sent texts (all of them when fewer), oldest first" % (k, k)); break
last = -1
for mk in markers:
    if not mk:
        probs.append("a marker is empty"); break
    hits = [i for i, t in enumerate(texts) if mk in t]
    if not hits:
        probs.append("a marker is not in the thread"); break
    if len(hits) > 1:
        probs.append("a marker is in the thread more than once"); break
    if hits[0] <= last:
        probs.append("markers are not oldest first"); break
    last = hits[0]
print("; ".join(probs) or "ok")
PY
cat > "$work/be-capture.py" <<'PY'
import sys, json
path, t0, t1, coord, main_pub, out, card_out = sys.argv[1:8]
t0, t1 = int(t0), int(t1)
try:
    with open(path, encoding="utf8") as f:
        deliveries = json.load(f).get("deliveries") or []
except (OSError, ValueError, AttributeError):
    print("the saved delivery records are unreadable"); sys.exit(0)
probs, rec = [], {}
for kind, dest in (("plan-repeat", coord), ("main-escalation", main_pub)):
    hits = [d for d in deliveries if isinstance(d, dict) and d.get("kind") == kind and d.get("dest") == dest and isinstance(d.get("sentAt"), (int, float)) and t0 <= d["sentAt"] <= t1]
    if len(hits) != 1:
        probs.append("%s records sent in the R1 window: %d, want 1" % (kind, len(hits))); continue
    d = hits[0]
    if d.get("anchor") != "empty": probs.append("%s anchor is not empty" % kind)
    if d.get("attempt") != 1: probs.append("%s attempt is not 1" % kind)
    if d.get("outcome") != "pending": probs.append("%s record is not pending" % kind)
    if not isinstance(d.get("marker"), str) or not d.get("marker"): probs.append("%s record has no marker" % kind)
    rec[kind] = d
cards = [d for d in deliveries if isinstance(d, dict) and d.get("kind") == "watchdog-alert" and d.get("dest") == coord and isinstance(d.get("sentAt"), (int, float)) and t0 <= d["sentAt"] <= t1]
if len(cards) != 1:
    probs.append("watchdog-alert records sent in the R1 window: %d, want 1" % len(cards))
elif cards[0].get("anchor") != "anchor" or cards[0].get("attempt") != 1 or not isinstance(cards[0].get("marker"), str) or not cards[0].get("marker"):
    probs.append("the card record is not anchored on its first attempt with a marker")
else:
    rec["watchdog-alert"] = cards[0]
if probs:
    print("; ".join(probs)); sys.exit(0)
with open(out, "w", encoding="utf8") as f:
    f.write("plan-repeat %s\nmain-escalation %s\n" % (rec["plan-repeat"]["marker"], rec["main-escalation"]["marker"]))
with open(card_out, "w", encoding="utf8") as f:
    f.write(rec["watchdog-alert"]["marker"])
print("ok")
PY
cat > "$work/be-confirm-check.py" <<'PY'
import sys, json
rows_path, alerted_path, expect_path, t0, t1, coord, main_pub = sys.argv[1:8]
t0, t1 = int(t0), int(t1)
try:
    rows = [json.loads(l) for l in open(rows_path, encoding="utf8") if l.strip()]
    with open(alerted_path, encoding="utf8") as f:
        deliveries = json.load(f).get("deliveries") or []
    expect = [l.split() for l in open(expect_path, encoding="utf8") if l.strip()]
except (OSError, ValueError, AttributeError):
    print("unreadable"); sys.exit(0)
dest_of = {"plan-repeat": coord, "main-escalation": main_pub}
probs = []
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1:
    probs.append("%d scan rows in the be-confirm tick, want one" % len(scans))
if any(r.get("action") == "watchdog-delivery" for r in rows):
    probs.append("the be-confirm tick sent a notice, want none on unchanged input")
if sorted(k for k, _ in expect) != ["main-escalation", "plan-repeat"]:
    probs.append("the saved records are not one of each kind")
for kind, marker in expect:
    conf = [r for r in rows if r.get("action") == "watchdog-readback" and r.get("outcome") == "confirmed" and r.get("marker") == marker and r.get("kind") == kind]
    if len(conf) != 1:
        probs.append("%s confirmed %d times in the be-confirm tick, want 1" % (kind, len(conf))); continue
    c = conf[0]
    if c.get("destination") != dest_of[kind]: probs.append("%s read back in the wrong destination" % kind)
    if c.get("anchor") != "empty": probs.append("%s read back with anchor %s, want empty" % (kind, c.get("anchor")))
    if c.get("attempt") != 1: probs.append("%s read back as attempt %s, want 1" % (kind, c.get("attempt")))
    if any(r.get("action") == "watchdog-readback" and r.get("marker") == marker and r.get("outcome") in ("readback-failed", "receipt-unconfirmed") for r in rows):
        probs.append("%s has a failed read-back in the be-confirm tick" % kind)
    saved = [d for d in deliveries if isinstance(d, dict) and d.get("marker") == marker]
    if len(saved) != 1 or saved[0].get("outcome") != "confirmed":
        probs.append("%s saved record is not confirmed" % kind)
    else:
        s = saved[0]
        in_window = isinstance(s.get("sentAt"), (int, float)) and t0 <= s["sentAt"] <= t1
        if not (in_window and s.get("kind") == kind and s.get("dest") == dest_of[kind] and s.get("anchor") == "empty" and s.get("attempt") == 1):
            probs.append("%s saved record does not match its send" % kind)
print("; ".join(probs) or "ok")
PY
be_cap=""; m_coord=""; m_main=""; m_card=""; c_read=""; m_read=""; read_probs=""
if [ "$r1_st" != completed ]; then be_result="the R1 tick did not complete, so the empty-boundary sends were not captured"
else
  be_cap=$(python3 -I "$work/be-capture.py" "$alerted_json" "$r1_t0" "$r1_t1" "$coord_id" "$main_pub_id" "$work/be-expect.txt" "$work/be-card.txt" 2>&1)
  if [ "$be_cap" = ok ]; then
    m_coord=$(grep '^plan-repeat ' "$work/be-expect.txt" | cut -d' ' -f2)
    m_main=$(grep '^main-escalation ' "$work/be-expect.txt" | cut -d' ' -f2)
    m_card=$(cat "$work/be-card.txt" 2>/dev/null)
    # Coordinator: the plan-repeat notice, then the card, by their markers. Main: the R1 escalation. Each read is checked against the captured sends (newest N, oldest first, all when fewer).
    c_read=$(python3 -I "$work/cli-read.py" "$t3bin" "$T3CODE_HOME" "$coord_id" 50 --expect "$work/sends.log" "$m_coord" "$m_card" 2>&1)
    m_read=$(python3 -I "$work/cli-read.py" "$t3bin" "$T3CODE_HOME" "$main_real" 50 --expect "$work/sends.log" "$m_main" 2>&1)
    if [ "$c_read" != ok ]; then read_probs="Coordinator thread read: $c_read;"; fi
    if [ "$m_read" != ok ]; then read_probs="$read_probs Main thread read: $m_read;"; fi
  fi
  # The tick runs whenever R1 completed, so the tick order does not depend on the captures. Only the verdict is conditional.
  drive_run be-confirm ""
  be_st=$(cat "$work/be-confirm.status" 2>/dev/null)
  if [ "$be_st" = completed ]; then
    be_result=$(python3 -I "$work/be-confirm-check.py" "$work/be-confirm.rows" "$alerted_json" "$work/be-expect.txt" "$r1_t0" "$r1_t1" "$coord_id" "$main_pub_id" 2>&1)
  else be_result="the be-confirm tick did not complete (status ${be_st:-none})"; fi
  if [ "$be_cap" != ok ]; then be_result="$be_cap; $be_result"; fi
  if [ -n "$read_probs" ]; then be_result="$read_probs $be_result"; fi
fi
print_be
# ---- R3 (real row, constructed inputs, labelled constructed #1570). Two items, seeded into the scratch log after the R1 rows, then one real scan tick.
# item-r3a: run A fails, run B fails, then A's progress row lands after B has started. Only the latest run clears (#1576), so A's late progress must NOT clear: 2 failures, flagged.
# item-r3b: A and B fail, C is the latest run and progresses before D starts, then D fails once. C's progress clears A and B, so D's one failure is quiet.
# The scan total is therefore the 12 R1 items plus exactly one (item-r3a): 13. Any other total means one of the two checks failed.
r3_seed_utc=$(python3 -I -c '
import sys, json, datetime as dt
dst = sys.argv[1]
now = dt.datetime.now(dt.timezone.utc)
base = now - dt.timedelta(minutes=10)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
events = [
    ("r3a-A", "item-r3a", 0, "prepare-worktree", "checked"),
    ("r3a-A", "item-r3a", 1, "end", "plan-failed"),
    ("r3a-B", "item-r3a", 2, "prepare-worktree", "checked"),
    ("r3a-B", "item-r3a", 3, "end", "plan-failed"),
    ("r3a-A", "item-r3a", 4, "prepare-worktree", "created"),
    ("r3b-A", "item-r3b", 0, "prepare-worktree", "checked"),
    ("r3b-A", "item-r3b", 1, "end", "plan-failed"),
    ("r3b-B", "item-r3b", 2, "prepare-worktree", "checked"),
    ("r3b-B", "item-r3b", 3, "end", "plan-failed"),
    ("r3b-C", "item-r3b", 4, "prepare-worktree", "checked"),
    ("r3b-C", "item-r3b", 5, "prepare-worktree", "created"),
    ("r3b-D", "item-r3b", 6, "prepare-worktree", "checked"),
    ("r3b-D", "item-r3b", 7, "end", "plan-failed"),
]
with open(dst, "a", encoding="utf8") as f:
    for run, item, minute, stage, outcome in events:
        t = base + dt.timedelta(minutes=minute)
        f.write(json.dumps({"workflow": "change", "run": run, "item": item, "stage": stage, "outcome": outcome, "utc": iso(t)}) + "\n")
print(iso(now))
' "$r1_log" 2>/dev/null) || r3_seed_utc=""
r3_hist=""
if [ -z "$r3_seed_utc" ]; then
  r3_hist="seed failed: could not write the constructed R3 rows into the scratch log"
else
  # R3 checks, on this tick's own captures: 13 flags (the 12 from R1 plus item-r3a), and the Coordinator notice for item-r3a is anchored (the Coordinator already holds R1's notice).
  cat > "$work/r3-check.py" <<'PY'
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1:
    print("%d scan rows in this run, want one" % len(scans)); sys.exit(0)
probs = []
if int(scans[0].get("planRepeatFlagged") or 0) != 13:
    probs.append("scan flagged %s repeat items, want 13 (12 from R1 plus item-r3a only: late progress must not clear, latest-run progress must)" % scans[0].get("planRepeatFlagged"))
pr = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "plan-repeat" and r.get("outcome") == "sent"]
if not pr: probs.append("no plan-repeat notice sent in the R3 scan")
elif pr[-1].get("anchor") != "anchor": probs.append("the R3 Coordinator notice anchor is %s, want anchor" % pr[-1].get("anchor"))
print("; ".join(probs))
PY
  drive_run r3-1 ""
  r3_st=$(cat "$work/r3-1.status" 2>/dev/null)
  if [ "$r3_st" = completed ]; then
    r3_probs=$(python3 -I "$work/r3-check.py" "$work/r3-1.rows" 2>&1) || r3_probs="historical checker failed: $r3_probs"
  else
    r3_probs="the R3 tick did not complete (status ${r3_st:-none})"
  fi
  r3_hist="$r3_probs"
fi
# ---- B1-card (partial B1 row, real send, no fault file): the R1 tick raises repeat flags, so the watchdog card's Coordinator notice must go out through deliverNotice.
# It is a watchdog-delivery row of kind watchdog-alert in the R1 tick's own rows. Only the send is checked here; the read-back is B1-receipts.
if [ "$r1_st" = completed ]; then
  card_state=$(python3 -I -c '
import sys, json, collections
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
c = collections.Counter(r.get("outcome") for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert")
sent, failed = c.get("sent", 0), c.get("not-sent", 0)
print("ok" if sent >= 1 and failed == 0 else "sent=%d not-sent=%d" % (sent, failed))
' "$work/r1-1.rows" 2>/dev/null || echo "unreadable")
  if [ "$card_state" = ok ]; then ok B1-card
  else bad B1-card "watchdog card notice on the scratch server: ${card_state}; want at least one sent and no failed send"; fi
else
  bad B1-card "the R1 tick did not complete, so the card notice was not read"
fi
# ---- ledger-obl-missing: the scratch env points the obl and ledger binaries at paths that do not exist. The R3 tick's own row must read both sources as missing: no source, no item, no source error, so no alert.
if [ "$r3_st" = completed ]; then
  obl_state=$(python3 -I -c '
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1: print("%d scan rows in the R3 tick, want one" % len(scans)); sys.exit(0)
last = scans[0]
print("sources=%d items=%d errors=%d status=%s" % (int(last.get("livenessSources") or 0), int(last.get("livenessItems") or 0), int(last.get("sourceErrors") or 0), last.get("sourceStatus")))
' "$work/r3-1.rows" 2>/dev/null || echo "unreadable")
  if [ "$obl_state" = "sources=0 items=0 errors=0 status=obl=missing ledger=missing" ]; then ok ledger-obl-missing
  else bad ledger-obl-missing "scan read the sources as ${obl_state}; want sources=0 items=0 errors=0 status=obl=missing ledger=missing"; fi
else
  bad ledger-obl-missing "the R3 tick did not complete, so the obl state was not read"
fi
# ---- L1 (constructed items on the real scan path): Pi and Cursor each have an open obl item whose own task has been silent past the stall window. Codex is busy, but it is the owner thread, not a task, so it must not count.
# The inputs are constructed, using the real last-stop times from December 13 (Cursor 17:03:13Z, Pi 17:07:52Z). Where the ref has the WATCHDOG_NOW seam, the scan clock is 17:40Z that day. Otherwise the same offset is applied to real time, and the shift is logged.
l1_seam=0
l1_src=$(git show "$sha:dot_t3/workflows/stewards.ts" 2>/dev/null || true)
case "$l1_src" in *WATCHDOG_NOW*) l1_seam=1 ;; esac
read -r l1_tick l1_shift <<<"$(python3 -I -c '
import sys, datetime as d
utc = d.timezone.utc
fixed = int(d.datetime(2026, 12, 13, 17, 40, tzinfo=utc).timestamp() * 1000)
tick = fixed if sys.argv[1] == "1" else int(d.datetime.now(utc).timestamp() * 1000)
print(tick, tick - fixed)
' "$l1_seam")"
echo "L1 clock: seam=$l1_seam tick=$l1_tick shift_ms=$l1_shift"
# The obl stub is created only now, so the ledger-obl-missing row above read obl as missing.
l1_obl_json="$XDG_STATE_HOME/agent-ops/l1-obl.json"
python3 -I - "$XDG_STATE_HOME/agent-ops/agent-check.jsonl" "$l1_obl_json" "$l1_shift" <<'PY' || bad L1 "could not write the constructed L1 inputs"
import sys, json, datetime as d
utc = d.timezone.utc
agent_log, obl_json, shift = sys.argv[1], sys.argv[2], int(sys.argv[3])
def at(hms):  # December 13 UTC, moved by the shift
    t = d.datetime(2026, 12, 13, *hms, tzinfo=utc) + d.timedelta(milliseconds=shift)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")
rows = [
    ("l1-cursor-task", (17, 3, 13)),
    ("l1-pi-task", (17, 7, 52)),
    ("l1-codex-owner", (17, 30, 0)),
]
with open(agent_log, "a", encoding="utf8") as f:
    for session, hms in rows:
        f.write(json.dumps({"utc": at(hms), "action": "l1-constructed", "rule": "constructed", "outcome": "pass", "session": session}) + "\n")
items = [
    {"id": "l1-pi-item", "title": "constructed item, Pi task", "owner_thread": "l1-codex-owner", "tasks": ["l1-pi-task"], "waiting_on": None, "next_check_by": None, "last_progress_utc": at((17, 7, 52)), "state": None, "plane_item": None},
    {"id": "l1-cursor-item", "title": "constructed item, Cursor task", "owner_thread": "l1-codex-owner", "tasks": ["l1-cursor-task"], "waiting_on": None, "next_check_by": None, "last_progress_utc": at((17, 3, 13)), "state": None, "plane_item": None},
]
json.dump({"ok": True, "read_at": at((17, 40, 0)), "items": items}, open(obl_json, "w", encoding="utf8"))
PY
printf '#!/bin/sh\ncat %s\n' "$l1_obl_json" > "$stubs/obl" && chmod +x "$stubs/obl"
mkdir -p "$XDG_CONFIG_HOME/agent-harness"
l1_env="$XDG_CONFIG_HOME/agent-harness/watchdog.env"
l1_now=""; if [ "$l1_seam" = 1 ]; then l1_now="$l1_tick"; fi
# Diagnostic for the L1 tasks on the scratch server (a constructed id, read only): how the CLI reports a task thread that is not there.
l1_probe=$("$t3bin" thread show --messages 1 --json l1-pi-task 2>&1); l1_probe_rc=$?
echo "L1 probe: thread show exit=$l1_probe_rc: $(printf '%s' "$l1_probe" | head -c 160 | tr '\n' ' ')"
# L1 delivery checks. `first`: the L1 tick sent exactly one liveness notice to the Coordinator, named the Pi and Cursor items, and its text is the constructed notice (one marker, one captured send).
# `second`: the follow-on tick sent no liveness notice again and read the first one back in the Coordinator, and the saved record is confirmed there. Only key names, item ids and the marker appear in the output.
cat > "$work/l1-check.py" <<'PY'
import sys, json, re
mode, rows_path = sys.argv[1], sys.argv[2]
rows = [json.loads(l) for l in open(rows_path, encoding="utf8") if l.strip()]
ALL = {"l1-pi-item", "l1-cursor-item"}
def items_are_all(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v) and sorted(v) == sorted(ALL)
HEADER = "Watchdog liveness: 2 new or changed flag(s)."
FOOTER = "Nothing was restarted, answered or sent to a busy owner."
REASON = r"no task or owner thread of its own is working or has logged in the last [0-9]+ minutes"
live = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "liveness"]
def saved_for(path, marker):
    with open(path, encoding="utf8") as f:
        deliveries = json.load(f).get("deliveries") or []
    return [d for d in deliveries if isinstance(d, dict) and d.get("marker") == marker]
probs = []
if mode == "first":
    coord, sends_path, alerted_path, marker_out = sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6]
    if len(live) != 1:
        probs.append("%d liveness notices sent in the L1 tick, want 1" % len(live))
    else:
        r = live[0]
        m = r.get("marker")
        if r.get("outcome") != "sent" or r.get("destination") != coord or r.get("attempt") != 1:
            probs.append("the L1 liveness row is not a first-attempt send to the Coordinator")
        if not items_are_all(r.get("items")):
            probs.append("the L1 liveness row does not name exactly the Pi and Cursor items")
        if not isinstance(m, str) or not m:
            probs.append("the L1 liveness row has no marker")
        else:
            recs = saved_for(alerted_path, m)
            if len(recs) != 1:
                probs.append("the L1 liveness marker has %d saved records, want 1" % len(recs))
            else:
                d = recs[0]
                if d.get("kind") != "liveness" or d.get("dest") != coord or d.get("attempt") != 1:
                    probs.append("the saved L1 liveness record does not match its send")
                if not items_are_all(d.get("items")):
                    probs.append("the saved L1 liveness record does not name exactly the Pi and Cursor items")
            caps = []
            for line in open(sends_path, encoding="utf8"):
                p = line.split()
                if len(p) >= 3:
                    with open(p[0], "rb") as f:
                        caps.append((p, f.read().decode("utf8", "replace")))
            if sum(1 for p, t in caps if t.startswith("Watchdog liveness:")) != 1:
                probs.append("the captured sends hold a number of liveness notices other than one")
            hits = [(p, t) for p, t in caps if ("[%s]" % m) in t]
            if len(hits) != 1:
                probs.append("the L1 liveness marker is in %d captured sends, want 1" % len(hits))
            else:
                p, text = hits[0]
                if p[1] != coord or p[2] != coord:
                    probs.append("the L1 liveness text was captured for another destination")
                lines = text.split("\n")
                if not (len(lines) == 6 and lines[0] == HEADER and lines[3] == FOOTER and lines[4] == "" and lines[5] == "[%s]" % m):
                    probs.append("the L1 liveness text is not the constructed notice")
                else:
                    got = set()
                    for ln in lines[1:3]:
                        mt = re.fullmatch(r"- (l1-pi-item|l1-cursor-item): " + REASON, ln)
                        if mt:
                            got.add(mt.group(1))
                    if got != ALL:
                        probs.append("the L1 liveness text does not list exactly the Pi and Cursor items with the stall reason")
        if not probs:
            open(marker_out, "w", encoding="utf8").write(m)
else:
    coord, marker, alerted_path = sys.argv[3], sys.argv[4], sys.argv[5]
    if not marker:
        probs.append("no L1 liveness marker to check")
    if live:
        probs.append("the follow-on tick sent %d liveness notice(s), want none" % len(live))
    conf = [r for r in rows if r.get("action") == "watchdog-readback" and r.get("kind") == "liveness" and r.get("marker") == marker and r.get("outcome") == "confirmed"]
    if len(conf) != 1:
        probs.append("the L1 liveness notice confirmed %d times in the follow-on tick, want 1" % len(conf))
    elif conf[0].get("destination") != coord or conf[0].get("attempt") != 1:
        probs.append("the L1 liveness read-back is not a first-attempt read in the Coordinator")
    if any(r.get("action") == "watchdog-readback" and r.get("marker") == marker and r.get("outcome") in ("readback-failed", "receipt-unconfirmed") for r in rows):
        probs.append("the L1 liveness notice has a failed read-back in the follow-on tick")
    recs = saved_for(alerted_path, marker)
    if len(recs) != 1 or recs[0].get("outcome") != "confirmed" or recs[0].get("dest") != coord:
        probs.append("the saved L1 liveness record is not confirmed in the Coordinator")
print("; ".join(probs) or "ok")
PY
rm -f "$work/l1-marker.txt"; l1_state=""; l1_deliv=""; l1_st2=""; l1_deliv2=""; l1_thread=""; l1_marker=""
drive_run l1-1 "$l1_now"
l1_st=$(cat "$work/l1-1.status" 2>/dev/null)
if [ "$l1_st" = completed ]; then
  l1_state=$(python3 -I -c '
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1: print("%d scan rows in the L1 tick, want one" % len(scans)); sys.exit(0)
last = scans[0]
print("sources=%d items=%d flagged=%d errors=%d status=%s" % (int(last.get("livenessSources") or 0), int(last.get("livenessItems") or 0), int(last.get("livenessFlagged") or 0), int(last.get("sourceErrors") or 0), last.get("sourceStatus")))
' "$work/l1-1.rows" 2>/dev/null || echo "unreadable")
  l1_deliv=$(python3 -I "$work/l1-check.py" first "$work/l1-1.rows" "$coord_id" "$work/l1-1.sends" "$XDG_STATE_HOME/agent-ops/watchdog-alerted.json" "$work/l1-marker.txt" 2>&1)
  # The follow-on tick: the same L1 input, the clock 10 minutes on, before the stub is removed. It must not send the notice again, must read it back, and the Coordinator must hold its marker once.
  l1_now2=""; if [ "$l1_seam" = 1 ]; then l1_now2=$(python3 -I -c 'import sys; print(int(sys.argv[1]) + 600000)' "$l1_tick"); fi
  drive_run l1-2 "$l1_now2"
  l1_st2=$(cat "$work/l1-2.status" 2>/dev/null)
  if [ "$l1_st2" = completed ]; then
    l1_marker=$(cat "$work/l1-marker.txt" 2>/dev/null)
    l1_deliv2=$(python3 -I "$work/l1-check.py" second "$work/l1-2.rows" "$coord_id" "$l1_marker" "$XDG_STATE_HOME/agent-ops/watchdog-alerted.json" 2>&1)
    l1_thread=$(python3 -I "$work/cli-read.py" "$t3bin" "$T3CODE_HOME" "$coord_id" 50 --expect "$work/sends.log" "$l1_marker" 2>&1)
  fi
  if [ "$l1_state" = "sources=1 items=2 flagged=2 errors=0 status=obl=ok ledger=missing" ] && [ "$l1_deliv" = ok ] && [ "$l1_st2" = completed ] && [ "$l1_deliv2" = ok ] && [ "$l1_thread" = ok ]; then ok L1
  else bad L1 "scan read ${l1_state}; want sources=1 items=2 flagged=2 errors=0 status=obl=ok ledger=missing (Pi and Cursor flagged, Codex as owner not counted); liveness notice: ${l1_deliv:-none}; follow-on tick ${l1_st2:-none}: ${l1_deliv2:-none}; thread: ${l1_thread:-none}"; fi
else
  bad L1 "the L1 tick did not complete (status ${l1_st:-none})"
fi
rm -f "$stubs/obl"
# ---- W1 and L4 (constructed items on the real scan path, constructed clock). Four ticks run in order after L1 and share the scratch alerted state.
# Items: a waiver attempt (W1); a named hold due in 2 hours; a named hold due in 48 hours, capped at 24 hours from its first sight; a blocker with no named party, which is not a hold.
# On main there is no WATCHDOG_NOW seam, so these ticks run on real time and the rows fail: that is the red baseline.
w_base=$(python3 -I -c 'import time; print(int(time.time() * 1000))')
w_obl="$XDG_STATE_HOME/agent-ops/w-obl.json"
python3 -I - "$w_obl" "$w_base" <<'PY' || bad W1 "could not write the constructed W1 and L4 inputs"
import sys, json, datetime as d
utc = d.timezone.utc
out, base = sys.argv[1], int(sys.argv[2])
H = 3600 * 1000
def iso(ms):
    return d.datetime.fromtimestamp(ms / 1000, utc).strftime("%Y-%m-%dT%H:%M:%SZ")
hold = {"what": "constructed blocker", "who": "constructed party"}
items = [
    {"id": "w1-waived-item", "tasks": ["w1-idle-task"], "state": "waived", "waiver_reason": "constructed agent waiver", "waiting_on": None, "next_check_by": None},
    {"id": "l4-hold-item", "tasks": ["l4-hold-task"], "state": None, "waiting_on": hold, "next_check_by": iso(base + 2 * H)},
    {"id": "l4-cap-item", "tasks": ["l4-cap-task"], "state": None, "waiting_on": hold, "next_check_by": iso(base + 48 * H)},
    {"id": "l4-nohold-item", "tasks": ["l4-nohold-task"], "state": None, "waiting_on": {"what": "constructed blocker"}, "next_check_by": iso(base + 2 * H)},
]
json.dump({"ok": True, "items": items}, open(out, "w", encoding="utf8"))
PY
# One watchdog-hourly tick at a constructed clock (empty means real time), through drive_run. Its rows go to $work/<key>.rows. Returns 0 only for a completed tick with its own scan row.
wd_tick() {
  local key="$1" now_ms="$2"
  printf '#!/bin/sh\ncat %s\n' "$w_obl" > "$stubs/obl" && chmod +x "$stubs/obl"
  drive_run "$key" "$now_ms"
  [ "$(cat "$work/$key.status" 2>/dev/null)" = completed ]
}
# Checks one tick's rows. Prints the problems; empty means the tick passed.
run_tick() {
  if wd_tick "$1" "$2"; then python3 -I "$work/w1-check.py" "$3" "$work/$1.rows" 2>&1
  else echo "tick $1 did not settle, or its slice holds no watchdog-scan row"; fi
}
cat > "$work/w1-check.py" <<'PY'
import sys, json
mode, path = sys.argv[1], sys.argv[2]
rows = [json.loads(l) for l in open(path, encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if not scans:
    print("no watchdog-scan row"); sys.exit(0)
s = scans[-1]
liv = [r for r in rows if r.get("action") == "watchdog-liveness"]
def items(outcomes): return sorted({r.get("item") for r in liv if r.get("outcome") in outcomes})
# mode -> (livenessFlagged, waiverRefused, items flagged this tick, items refused this tick)
want = {
    "w1-1": (2, 1, ["l4-nohold-item"], ["w1-waived-item"]),
    "w1-2": (0, 1, [], ["w1-waived-item"]),
    "l4-3h": (1, 1, ["l4-hold-item"], ["w1-waived-item"]),
    "l4-25h": (1, 1, ["l4-cap-item"], ["w1-waived-item"]),
}[mode]
flagged = items(("missing-handoff", "hold-expired"))
refused = items(("waiver-refused",))
probs = []
if int(s.get("livenessFlagged") or 0) != want[0]: probs.append("livenessFlagged=%s want %s" % (s.get("livenessFlagged"), want[0]))
if int(s.get("waiverRefused") or 0) != want[1]: probs.append("waiverRefused=%s want %s" % (s.get("waiverRefused"), want[1]))
if flagged != want[2]: probs.append("flagged %s want %s" % (flagged, want[2]))
if refused != want[3]: probs.append("refused %s want %s" % (refused, want[3]))
# W1 no duplicate: the second tick adds no new flag, so it must send no watchdog-alert card or notice.
if mode == "w1-2":
    dup = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert"]
    if dup:
        keys = ["planRepeatNew", "planRepeatFlagged", "waiverNew", "livenessFlagged", "sourceErrors", "notifyFailures", "readbackFailures", "churnAlerts"]
        probs.append("%d watchdog-alert send(s) on the second tick, want none; scan fields %s" % (len(dup), " ".join("%s=%s" % (k, s.get(k)) for k in keys)))
print("; ".join(probs))
PY
w1_probs=$(run_tick w1-1 "$w_base" w1-1)
w1_probs2=$(run_tick w1-2 "$((w_base + 600000))" w1-2)
l4_probs=$(run_tick l4-3h "$((w_base + 3 * 3600000))" l4-3h)
# Delivery records are pruned by the scan clock after a day, so the +25h tick below would drop the R1 receipts. B1-receipts reads this copy, taken before it.
cp -f "$alerted_json" "$work/alerted-receipts.json" 2>/dev/null || true
l4_probs2=$(run_tick l4-25h "$((w_base + 25 * 3600000))" l4-25h)
if [ -z "$w1_probs" ] && [ -z "$w1_probs2" ]; then ok W1
else bad W1 "first tick: ${w1_probs:-ok}; second tick (no duplicate, still refused): ${w1_probs2:-ok}"; fi
if [ -z "$w1_probs" ] && [ -z "$l4_probs" ] && [ -z "$l4_probs2" ]; then ok L4
else bad L4 "first tick (holds quiet): ${w1_probs:-ok}; 3h tick (hold-expired): ${l4_probs:-ok}; 25h tick (24-hour cap): ${l4_probs2:-ok}"; fi
rm -f "$stubs/obl"
# run_slice KEY [NOW_MS] is defined with drive_run above: one real-clock or constructed-clock tick, its rows in $work/KEY.rows, and the settled status word on stdout.
# ---- L5 (constructed activity, real scan path). The one task of this item wrote an agent-check row 5 minutes ago, so it is live and is not flagged. The obl stub holds this item only.
l5_obl="$XDG_STATE_HOME/agent-ops/l5-obl.json"
python3 -I - "$XDG_STATE_HOME/agent-ops/agent-check.jsonl" "$l5_obl" <<'PY' || bad L5 "could not write the constructed L5 inputs"
import sys, json, datetime as d
utc = d.timezone.utc
agent_log, obl_json = sys.argv[1], sys.argv[2]
recent = (d.datetime.now(utc) - d.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
with open(agent_log, "a", encoding="utf8") as f:
    f.write(json.dumps({"utc": recent, "action": "l5-constructed", "rule": "constructed", "outcome": "pass", "session": "l5-task"}) + "\n")
json.dump({"ok": True, "items": [{"id": "l5-item", "tasks": ["l5-task"], "state": None, "waiting_on": None, "next_check_by": None}]}, open(obl_json, "w", encoding="utf8"))
PY
printf '#!/bin/sh\ncat %s\n' "$l5_obl" > "$stubs/obl" && chmod +x "$stubs/obl"
l5_st=$(run_slice l5-1)
case "$l5_st" in completed|alert-pending)
  l5_state=$(python3 -I -c '
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1: print("%d scan rows in this run, want exactly one" % len(scans)); sys.exit(0)
if int(scans[0].get("livenessItems") or 0) < 1: print("livenessItems=%s, want the constructed item read" % scans[0].get("livenessItems")); sys.exit(0)
flagged = [r for r in rows if r.get("action") == "watchdog-liveness" and r.get("item") == "l5-item" and r.get("outcome") in ("missing-handoff", "hold-expired")]
print("ok" if not flagged else "the active item was flagged")
' "$work/l5-1.rows" 2>/dev/null || echo unreadable)
  if [ "$l5_state" = ok ]; then ok L5
  else bad L5 "$l5_state; want the active item read and not flagged"; fi
  ;;
*) bad L5 "the L5 run did not settle (status '${l5_st:-none}')" ;;
esac
rm -f "$stubs/obl"
# ---- L6-L9 (constructed obl items and ledger rows, real scan path, real clock). Its own set-aside state (seq_begin l69): no other group's rows, stubs, canned threads or gates are read.
# One scan. Live, not flagged: a running turn, a background task, a blocked thread wait with no agent-check rows (L9), a pending request, an open ask on its thread and an open gate on its ownerThread (L6), a named hold not yet due, a named park under 24 hours, and a ledger row whose pane or conversation is busy. A thread read that is refused is a named source error (l6-error-item), not a flag.
# Flagged: an idle item (the control), a missing thread, an idle obl item whose owner_thread is busy (obl items are judged by their own tasks), a hold past its due time, a hold with no named blocker and party, an expired park, an unparked row, an unnamed park, and a row with no thread ref.
# L9: the last task event was 45 minutes ago. A still-blocked thread wait keeps that task live.
# The HOLD line (park and hold items only) is read by R4-R5.
cat > "$work/l69-check.py" <<'PY'
import sys, json
status, rows_p, obl_p, ledger_p, reads_p, activity_p = sys.argv[1:7]
# The one flag each item must carry in this tick. An item with no flag, or any other flag, is a problem.
EXPECT = {
    "l6-idle-item": "missing-handoff", "l6-gone-item": "missing-handoff", "l6-owner-item": "missing-handoff",
    "l6-holdexp-item": "hold-expired", "l6-holdless-item": "missing-handoff",
    "ledger:l6-park-expired": "hold-expired", "ledger:l6-unparked": "missing-handoff",
    "ledger:l6-unnamed": "missing-handoff", "ledger:l6-nothread": "missing-handoff",
}
# The park and hold items. Their problems also go on the HOLD line, which R4-R5 reads.
HOLD = {"ledger:l6-park-named", "ledger:l6-park-expired", "ledger:l6-unparked", "ledger:l6-unnamed",
        "l6-hold-item", "l6-holdexp-item", "l6-holdless-item"}
probs, hold = [], []
try:
    if status != "completed":
        raise ValueError("the run did not settle, status %s" % (status or "none"))
    rows = [json.loads(l) for l in open(rows_p, encoding="utf8") if l.strip()]
    obl = json.load(open(obl_p, encoding="utf8"))["items"]
    ledger = json.load(open(ledger_p, encoding="utf8"))
    scans = [r for r in rows if r.get("action") == "watchdog-scan"]
    if len(scans) != 1:
        raise ValueError("%d scan rows in this run, want one" % len(scans))
    s = scans[0]
    # Require the live controls to have actually been probed, including both refs of the busy conversation.
    reads = {line.split()[0] for line in open(reads_p, encoding="utf8") if line.strip()}
    required = {"l6-run", "l6-bg", "l6-blocked", "l6-request", "l9-wait", "l6-ask", "l6-gate",
                "l6-gone", "l6-error", "l6-owner-task", "l6-busy-pane", "l6-busy-conv", "l6-idle-pane"}
    if required - reads:
        probs.append("missing thread probes: " + ", ".join(sorted(required - reads)))
    import datetime as dt
    activity = [r for r in map(json.loads, open(activity_p, encoding="utf8")) if r.get("session") == "l9-wait"]
    scanned = next(r["scanUtc"] for r in rows if r.get("action") == "watchdog-liveness")
    age = dt.datetime.fromisoformat(scanned) - max(dt.datetime.fromisoformat(r["utc"]) for r in activity)
    if age < dt.timedelta(minutes=45):
        probs.append("the long wait had recent activity")
    if len(obl) != 14 or len(ledger) != 8:
        probs.append("incomplete liveness inputs")
    # Counted from the written inputs: every obl item, and every ledger row that is not closed or done.
    want = len(obl) + sum(1 for r in ledger if not r.get("closed_at") and str(r.get("status", "")).lower() != "done")
    if int(s.get("livenessItems") or 0) != want:
        probs.append("livenessItems=%s, want %d (the obl items and the open ledger rows)" % (s.get("livenessItems"), want))
    if int(s.get("livenessFlagged") or 0) != len(EXPECT):
        probs.append("livenessFlagged=%s, want %d" % (s.get("livenessFlagged"), len(EXPECT)))
    if "obl=ok ledger=ok" not in str(s.get("sourceStatus")):
        probs.append("sourceStatus=%s, want obl=ok ledger=ok" % s.get("sourceStatus"))
    if int(s.get("sourceErrors") or 0) != 1 or "thread-read l6-error-item" not in json.dumps(s):
        probs.append("want one thread-read source error naming l6-error-item, got sourceErrors=%s" % s.get("sourceErrors"))
    got = {}
    for r in rows:
        if r.get("action") == "watchdog-liveness":
            got.setdefault(str(r.get("item")), []).append(str(r.get("outcome")))
    for item in sorted(set(got) | set(EXPECT)):
        have = sorted(got.get(item, []))
        want_one = [EXPECT[item]] if item in EXPECT else []
        if have != want_one:
            msg = "%s logged %s, want %s" % (item, ", ".join(have) or "nothing", ", ".join(want_one) or "nothing")
            probs.append(msg)
            if item in HOLD:
                hold.append(msg)
except Exception as e:
    probs.append("the check failed: %s" % e)
    hold.append("the check failed: %s" % e)
print("L69|" + "; ".join(probs))
print("HOLD|" + "; ".join(hold))
PY
cat > "$work/l7-check.py" <<'PY'
import sys, json
status, rows_p, obl_p = sys.argv[1:4]
probs = []
try:
    if status != "completed":
        raise ValueError("the run did not settle, status %s" % (status or "none"))
    rows = [json.loads(l) for l in open(rows_p, encoding="utf8") if l.strip()]
    obl = json.load(open(obl_p, encoding="utf8"))["items"]
    scans = [r for r in rows if r.get("action") == "watchdog-scan"]
    if len(scans) != 1:
        raise ValueError("%d scan rows in this run, want one" % len(scans))
    s = scans[0]
    liv = [r for r in rows if r.get("action") == "watchdog-liveness"]
    def got(item): return sorted(r.get("outcome") for r in liv if r.get("item") == item)
    if len(liv) != 2 or s.get("livenessFlagged") != 2 or s.get("waiverRefused") != 1:
        probs.append("expected one cleared dependency and one refused waiver")
    if int(s.get("livenessItems") or 0) != len(obl): probs.append("livenessItems=%s, want %d (the obl items; the ledger has no open row)" % (s.get("livenessItems"), len(obl)))
    if "obl=ok ledger=ok" not in str(s.get("sourceStatus")): probs.append("sourceStatus=%s, want obl=ok ledger=ok" % s.get("sourceStatus"))
    if int(s.get("sourceErrors") or 0) != 1: probs.append("sourceErrors=%s, want 1 (the unknown dependency only)" % s.get("sourceErrors"))
    if "dependency-read l7-unknown-item" not in json.dumps(s): probs.append("the scan row does not name the unknown dependency")
    if got("l7-cleared-item") != ["cleared-dependency"]: probs.append("l7-cleared-item logged %s, want cleared-dependency" % got("l7-cleared-item"))
    if got("l7-followed-item"): probs.append("l7-followed-item logged %s, want nothing (followed and live)" % got("l7-followed-item"))
    if got("l7-waived-item") != ["waiver-refused"]: probs.append("l7-waived-item logged %s, want waiver-refused" % got("l7-waived-item"))
    if got("l7-unknown-item"): probs.append("l7-unknown-item logged %s, want nothing (a named source error only)" % got("l7-unknown-item"))
except Exception as e:
    probs.append("the check failed: %s" % e)
print("; ".join(probs))
PY
if ! seq_begin l69; then l69_v="L69|$seq_failed
HOLD|$seq_failed"
else
  if python3 -I - "$XDG_STATE_HOME/agent-ops" "$work" <<'PY'
import sys, json, datetime as d
utc = d.timezone.utc
ops, files = sys.argv[1], sys.argv[2]
now = d.datetime.now(utc)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%SZ")
def ago(h): return iso(now - d.timedelta(hours=h))
def ahead(h): return iso(now + d.timedelta(hours=h))
named = {"what": "constructed wait", "who": "constructed owner"}
canned = {
    "l6-run": {"thread": {"activeRunId": "constructed-run"}},
    "l6-bg": {"thread": {"pendingBackgroundTasks": ["constructed-task"]}},
    "l6-blocked": {"thread": {"blockedOnThreadWait": True}},
    "l6-request": {"thread": {"pendingRequestCount": 1}},
    "l9-wait": {"thread": {"blockedOnThreadWait": True}},
    "l6-ask": {"thread": {}},
    "l6-gate": {"thread": {}},
    "l6-idle": {"thread": {}},
    "l6-gone": {"gone": True},
    "l6-error": {"error": True},
    "l6-hold": {"thread": {}},
    "l6-holdexp": {"thread": {}},
    "l6-holdless": {"thread": {}},
    "l6-owner-task": {"thread": {}},
    "l6-busy-pane": {"thread": {"activeRunId": "constructed-run"}},
    "l6-idle-pane": {"thread": {}},
    "l6-busy-conv": {"thread": {"pendingBackgroundTasks": ["constructed-task"]}},
    "l6-park-owner": {"thread": {}},
    "l6-unparked-owner": {"thread": {}},
    "l6-unnamed-owner": {"thread": {}},
}
json.dump(canned, open(ops + "/canned-threads.json", "w", encoding="utf8"))
with open(ops + "/agent-check.jsonl", "w", encoding="utf8") as log:
    print(json.dumps({"session": "l9-wait", "utc": ago(0.75), "action": "wait-start", "outcome": "pass"}), file=log)
def obl(i, tasks, **kw):
    row = {"id": i, "tasks": tasks, "state": None, "waiting_on": None, "next_check_by": None}
    row.update(kw)
    return row
items = [obl("l6-run-item", ["l6-run"]), obl("l6-bg-item", ["l6-bg"]), obl("l6-blocked-item", ["l6-blocked"]),
         obl("l6-request-item", ["l6-request"]), obl("l6-ask-item", ["l6-ask"]), obl("l9-wait-item", ["l9-wait"]),
         obl("l6-gate-item", ["l6-gate"]), obl("l6-idle-item", ["l6-idle"]), obl("l6-gone-item", ["l6-gone"]),
         obl("l6-error-item", ["l6-error"]), obl("l6-owner-item", ["l6-owner-task"], owner_thread="l6-busy-pane"),
         obl("l6-hold-item", ["l6-hold"], waiting_on=named, next_check_by=ahead(2)),
         obl("l6-holdexp-item", ["l6-holdexp"], waiting_on=named, next_check_by=ago(1)),
         obl("l6-holdless-item", ["l6-holdless"], waiting_on={"what": "constructed wait"}, next_check_by=ahead(2))]
json.dump({"ok": True, "items": items}, open(files + "/l6-obl.json", "w", encoding="utf8"))
def row(name, status, pane="", conversation="", **kw):
    r = {"name": name, "status": status, "state": "free text, never read", "pane": pane, "conversation": conversation, "closed_at": None, "parked_at": None, "parked_why": None, "unparked_at": None}
    r.update(kw)
    return r
ledger = [row("l6-park-named", "parked", "t3:l6-park-owner", parked_at=ago(2), parked_why="constructed blocker"),
          row("l6-park-expired", "parked", "t3:l6-park-owner", parked_at=ago(25), parked_why="constructed blocker"),
          row("l6-unparked", "active", "t3:l6-unparked-owner", parked_at=ago(2), parked_why="constructed blocker", unparked_at=ago(1)),
          row("l6-unnamed", "parked", "t3:l6-unnamed-owner", parked_at=ago(2), parked_why=""),
          row("l6-busy-pane", "active", "t3:l6-busy-pane"),
          row("l6-busy-conv", "active", "t3:l6-idle-pane", "t3:l6-busy-conv"),
          row("l6-nothread", "active"),
          row("l6-done", "done", "t3:l6-park-owner", closed_at=ago(1))]
json.dump(ledger, open(files + "/l6-ledger.json", "w", encoding="utf8"))
json.dump([{"worker": "l6-ask", "state": "open"}], open(files + "/l6-asks.json", "w", encoding="utf8"))
# L6 open gate: its ownerThread joins the owner-wait refs, so the item on that thread is waiting on the owner and is not stalled.
json.dump({"items": {"gate-l6": {"kind": "gate", "runId": "l6-gate-run", "ownerThread": "l6-gate", "firstSeen": ago(0.5)}}}, open(ops + "/open-items.json", "w", encoding="utf8"))
PY
  then
    printf '#!/bin/sh\ncase "$2" in asks) cat %s ;; *) cat %s ;; esac\n' "$work/l6-asks.json" "$work/l6-ledger.json" > "$stubs/ledger" && chmod +x "$stubs/ledger"
    printf '#!/bin/sh\ncat %s\n' "$work/l6-obl.json" > "$stubs/obl" && chmod +x "$stubs/obl"
    l69_st=$(run_slice l69-1)
    l69_v=$(python3 -I "$work/l69-check.py" "$l69_st" "$work/l69-1.rows" "$work/l6-obl.json" "$work/l6-ledger.json" "$work/l69-1.reads" "$XDG_STATE_HOME/agent-ops/agent-check.jsonl" 2>&1) || l69_v=""
  else
    l69_v="L69|could not write the constructed L6-L9 inputs
HOLD|could not write the constructed L6-L9 inputs"
  fi
  case "$l69_v" in *"L69|"*"HOLD|"*) ;; *) l69_v="L69|no verdict from the checker
HOLD|no verdict from the checker" ;; esac
  seq_end
  if [ -n "$seq_failed" ]; then l69_v="$l69_v
L69|restore: $seq_failed
HOLD|restore: $seq_failed"; fi
fi
l69_probs=$(printf '%s\n' "$l69_v" | sed -n 's/^L69|//p')
l69_hold=$(printf '%s\n' "$l69_v" | sed -n 's/^HOLD|//p')
l69_all="$l69_probs"
if [ -n "$l69_hold" ]; then l69_all="${l69_all:+$l69_all; }park and hold controls: $l69_hold"; fi
if [ -z "$l69_all" ]; then ok L6-L9; else bad L6-L9 "$l69_all"; fi
# L7: its own set-aside state (seq_begin l7). Three items reference a closed ask and one names an unknown ask.
if ! seq_begin l7; then l7_probs="$seq_failed"
else
  if python3 -I - "$XDG_STATE_HOME/agent-ops" "$XDG_STATE_HOME/agent-ops/agent-check.jsonl" "$work" <<'PY'
import sys, json, datetime as d
utc = d.timezone.utc
ops, agent_log, files = sys.argv[1:4]
now = d.datetime.now(utc)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%SZ")
json.dump({"l7-cleared-task": {"thread": {}}, "l7-followed-task": {"thread": {}}, "l7-waived-task": {"thread": {}}}, open(ops + "/canned-threads.json", "w", encoding="utf8"))
with open(agent_log, "a", encoding="utf8") as f:
    f.write(json.dumps({"utc": iso(now - d.timedelta(minutes=1)), "action": "l7-constructed", "rule": "constructed", "outcome": "pass", "session": "l7-followed-task"}) + "\n")
def obl(i, tasks, **kw):
    row = {"id": i, "tasks": tasks, "state": None, "waiting_on": None, "next_check_by": None}
    row.update(kw)
    return row
closed = iso(now - d.timedelta(hours=2))
later = iso(now + d.timedelta(hours=2))
before = iso(now - d.timedelta(hours=3))
def waiting(ref): return {"what": "constructed wait", "who": "l7-owner", "ref": ref}
items7 = [obl("l7-cleared-item", ["l7-cleared-task"], waiting_on=waiting("ask:7"), next_check_by=later, last_progress_utc=before),
          obl("l7-followed-item", ["l7-followed-task"], waiting_on=waiting("ask:7"), next_check_by=later, last_progress_utc=before),
          obl("l7-unknown-item", ["l7-unknown-task"], waiting_on=waiting("ask:99"), next_check_by=later, last_progress_utc=before),
          obl("l7-waived-item", ["l7-waived-task"], state="waived", waiver_reason="constructed waiver", waiting_on=waiting("ask:7"), next_check_by=later, last_progress_utc=before)]
json.dump({"ok": True, "items": items7}, open(files + "/l7-obl.json", "w", encoding="utf8"))
json.dump([{"id": 7, "state": "relayed", "closed_at": closed, "answered_at": closed}], open(files + "/l7-asks.json", "w", encoding="utf8"))
json.dump([], open(files + "/l7-workstreams.json", "w", encoding="utf8"))
PY
  then
    printf '#!/bin/sh\ncase "$2" in asks) case " $* " in *" --state open "*|*" --state=open "*) echo "[]" ;; *) cat %s ;; esac ;; *) cat %s ;; esac\n' "$work/l7-asks.json" "$work/l7-workstreams.json" > "$stubs/ledger" && chmod +x "$stubs/ledger"
    printf '#!/bin/sh\ncat %s\n' "$work/l7-obl.json" > "$stubs/obl" && chmod +x "$stubs/obl"
    l7_st=$(run_slice l7-1)
    l7_probs=$(python3 -I "$work/l7-check.py" "$l7_st" "$work/l7-1.rows" "$work/l7-obl.json" 2>&1) || l7_probs="L7 checker failed"
  else
    l7_probs="could not write the constructed L7 inputs"
  fi
  seq_end
  if [ -n "$seq_failed" ]; then l7_probs="${l7_probs:+$l7_probs; }restore: $seq_failed"; fi
fi
if [ -z "$l7_probs" ]; then ok L7; else bad L7 "$l7_probs"; fi
# ---- R4-R5 (constructed runs on the real scan path). Its own set-aside state (seq_begin r4r5): the open-items file is set aside with it and put back after.
# r4-1: item-r4-gate is held by an open gate on its T3 run (quiet). item-r4-ctrl is the control: a nonmatching gate holds nothing, so it is flagged. item-r4-card and item-r4-paused are flagged once each: an open card or a paused run is not a hold. item-r4-split-1 and item-r4-split-2 (one failure each) and the two unnamed failures are quiet. item-r5-1 to item-r5-4 fail twice, then pass (prepare-worktree created): quiet (the four passed-after-revise controls).
# r4-2 (the gate is released, one tick on): item-r4-gate is flagged once with its own notice. item-r4-card, item-r4-paused and item-r4-ctrl get no second notice (dedupe).
# The seed starts 15 minutes back, so every seeded row is before the scan (the scan skips rows after its own clock). The seed exits if any row would fall after its own time.
# The ledger park and hold controls under liveness are the L6-L9 tick's HOLD line, read here. Not built here: a recorded park that suppresses a repeat item.
if ! seq_begin r4r5; then bad R4-R5 "$seq_failed"
else
r4_probs=""
r4_seed=$(python3 -I -c '
import sys, json, datetime as dt
log, items_path, release_path = sys.argv[1:4]
now = dt.datetime.now(dt.timezone.utc)
base = now - dt.timedelta(minutes=15)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
events = [
    ("r4-gate-A", "item-r4-gate", 0, "end", "plan-failed"),
    ("r4-gate-B", "item-r4-gate", 1, "prepare-worktree", "checked"),
    ("r4-gate-B", "item-r4-gate", 2, "end", "plan-failed"),
    ("r4-ctrl-A", "item-r4-ctrl", 3, "end", "plan-failed"),
    ("r4-ctrl-B", "item-r4-ctrl", 4, "end", "plan-failed"),
    ("r4-card-A", "item-r4-card", 3, "end", "plan-failed"),
    ("r4-card-B", "item-r4-card", 4, "end", "plan-failed"),
    ("r4-paused-A", "item-r4-paused", 3, "end", "plan-failed"),
    ("r4-paused-B", "item-r4-paused", 4, "end", "plan-failed"),
    ("r4-split-1", "item-r4-split-1", 3, "end", "plan-failed"),
    ("r4-split-2", "item-r4-split-2", 3, "end", "plan-failed"),
    ("r4-unknown-A", "", 3, "end", "plan-failed"),
    ("r4-unknown-B", "", 4, "end", "plan-failed"),
]
# The T3 run id of each run that has a gate, card or paused record. Written as a usage row (t3_run), the way the production check reads it.
usage = {"r4-ctrl-B": ("item-r4-ctrl", "r4-control-t3"), "r4-gate-B": ("item-r4-gate", "r4-gate-t3"), "r4-card-B": ("item-r4-card", "r4-card-t3"), "r4-paused-B": ("item-r4-paused", "r4-paused-t3")}
for n in range(1, 5):
    events += [
        (f"r5-{n}-A", f"item-r5-{n}", 5, "end", "plan-failed"),
        (f"r5-{n}-B", f"item-r5-{n}", 6, "end", "plan-failed"),
        (f"r5-{n}-C", f"item-r5-{n}", 7, "prepare-worktree", "created"),
    ]
if base + dt.timedelta(minutes=max(e[2] for e in events)) >= now: sys.exit(1)
with open(log, "a", encoding="utf8") as f:
    for run, item, minute, stage, outcome in events:
        row = {"workflow": "change", "run": run, "item": item, "stage": stage, "outcome": outcome, "utc": iso(base + dt.timedelta(minutes=minute))}
        if item == "": del row["item"]
        f.write(json.dumps(row) + "\n")
    for run, (item, t3) in usage.items():
        f.write(json.dumps({"workflow": "change", "run": run, "item": item, "stage": "usage", "outcome": "usage", "t3_run": t3, "utc": iso(base + dt.timedelta(minutes=2))}) + "\n")
gate = {"items": {
    "gate-r4": {"kind": "gate", "runId": "r4-gate-t3", "firstSeen": iso(now)},
    "gate-r4-nomatch": {"kind": "gate", "runId": "r4-nomatch-t3", "firstSeen": iso(now)},
    "card-r4": {"kind": "card", "runId": "r4-card-t3"},
    "paused-r4": {"kind": "paused-run", "runId": "r4-paused-t3"}}}
json.dump(gate, open(items_path, "w", encoding="utf8"))
json.dump({"items": {k: v for k, v in gate["items"].items() if k != "gate-r4"}}, open(release_path, "w", encoding="utf8"))
print(iso(now))
' "$r1_log" "$XDG_STATE_HOME/agent-ops/open-items.json" "$work/r4-open-release.json" 2>/dev/null) || r4_seed=""
cat > "$work/r4-check.py" <<'PY'
import sys, json
def rows_of(p):
    return [json.loads(l) for l in open(p, encoding="utf8") if l.strip()]
def check_notice(rows, path, expected, dest):
    import re
    delivery, = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "plan-repeat"]
    if (delivery["outcome"], delivery["attempt"], delivery["destination"]) != ("sent", 1, dest):
        raise ValueError("repeat notice was not sent once to the Coordinator")
    if sorted(delivery["items"]) != sorted(expected):
        raise ValueError("wrong repeat delivery items: %s" % delivery["items"])
    captures = []
    for line in open(path, encoding="utf8"):
        file, original, mapped = line.split()
        text = open(file, encoding="utf8").read()
        if "[wd-plan-repeat-" in text:
            captures.append((original, mapped, text))
    original, mapped, text = captures[0]
    if len(captures) != 1 or (original, mapped) != (dest, dest) or "[" + delivery["marker"] + "]" not in text:
        raise ValueError("missing, duplicate or misdirected marked repeat notice")
    if sorted(re.findall(r"^- item ([^;]+);", text, re.M)) != sorted(expected):
        raise ValueError("notice text differs from its expected item list")
    for item in expected:
        line, = [l for l in text.splitlines() if l.startswith("- item " + item + ";")]
        if "; count 2; reasons plan-failed x2;" not in line or "; next action: revise the plan input or the intent" not in line:
            raise ValueError("missing count, reasons or next action for " + item)
probs = []
try:
    rows1, rows2 = rows_of(sys.argv[1]), rows_of(sys.argv[3])
    check_notice(rows1, sys.argv[2], ["item-r4-ctrl", "item-r4-card", "item-r4-paused"], sys.argv[5])
    check_notice(rows2, sys.argv[4], ["item-r4-gate"], sys.argv[5])
    def scan(rows):
        s = [r for r in rows if r.get("action") == "watchdog-scan"]
        if len(s) != 1:
            raise ValueError("%d scan rows in a tick, want one" % len(s))
        return s[0]
    s1, s2 = scan(rows1), scan(rows2)
    x1, x2 = json.dumps(s1), json.dumps(s2)
    if s1.get("planRepeatNew") != 3 or any(s.get("sourceErrors") != 0 for s in (s1, s2)):
        probs.append("wrong fresh count or source errors in the repeat scans")
    # r4-1: the held item is quiet; the control, the card and the paused run are flagged; the split, unnamed and passed-after-revise items are not.
    if str(s1.get("planRepeatFlagged")) != "3":
        probs.append("r4-1 planRepeatFlagged is %s, want 3 (control, card and paused)" % s1.get("planRepeatFlagged"))
    if "plan-repeat item-r4-ctrl" not in x1:
        probs.append("the control item-r4-ctrl was not flagged (a nonmatching gate must not hold)")
    if "plan-repeat item-r4-gate" in x1:
        probs.append("item-r4-gate was flagged despite an open gate on its T3 run")
    if x1.count("plan-repeat item-r4-card") != 1:
        probs.append("item-r4-card: want flagged once (an open card is not a hold)")
    if x1.count("plan-repeat item-r4-paused") != 1:
        probs.append("item-r4-paused: want flagged once (a paused run is not a hold)")
    if "plan-repeat item-r4-split" in x1:
        probs.append("a split item with one failure each was flagged")
    if "plan-repeat run:" in x1:
        probs.append("an unnamed run was grouped as an item")
    # r4-2: the gate is released. Its item is flagged once with its own notice; the items already notified get no second notice.
    if str(s2.get("planRepeatFlagged")) != "4":
        probs.append("r4-2 planRepeatFlagged is %s, want 4 (control, card, paused and gate)" % s2.get("planRepeatFlagged"))
    if str(s2.get("planRepeatNew")) != "1":
        probs.append("r4-2 planRepeatNew is %s, want 1 (the released gate only)" % s2.get("planRepeatNew"))
    if "plan-repeat item-r4-gate" not in x2:
        probs.append("item-r4-gate was not flagged after its gate was released")
    late = [n for n in range(1, 5) if ("plan-repeat item-r5-%d" % n) in x1 or ("plan-repeat item-r5-%d" % n) in x2]
    if late:
        probs.append("passed-after-revise items flagged: item-r5-%s" % ",item-r5-".join(str(n) for n in late))
except Exception as e:
    probs.append("the check failed: %s" % e)
print("R4|" + "; ".join(probs))
PY
  if [ -z "$r4_seed" ]; then r4_probs="seed failed: could not write the constructed R4-R5 rows or the open-items file"
  else
    r4_st=$(run_slice r4-1)
    case "$r4_st" in completed) ;; *) r4_probs="the first R4-R5 run did not settle (status '${r4_st:-none}')" ;; esac
    cp -f "$work/r4-open-release.json" "$XDG_STATE_HOME/agent-ops/open-items.json"
    r4b_st=$(run_slice r4-2)
    case "$r4b_st" in completed) ;; *) r4_probs="${r4_probs:+$r4_probs; }the release R4-R5 run did not settle (status '${r4b_st:-none}')" ;; esac
    r4_chk=$(python3 -I "$work/r4-check.py" "$work/r4-1.rows" "$work/r4-1.sends" "$work/r4-2.rows" "$work/r4-2.sends" "$coord_id" 2>&1) || r4_chk=""
    case "$r4_chk" in *"R4|"*) ;; *) r4_chk="R4|no verdict from the checker" ;; esac
    r4_v=$(printf '%s\n' "$r4_chk" | sed -n 's/^R4|//p')
    if [ -n "$r4_v" ]; then r4_probs="${r4_probs:+$r4_probs; }$r4_v"; fi
  fi
  seq_end
  if [ -n "$seq_failed" ]; then r4_probs="${r4_probs:+$r4_probs; }restore: $seq_failed"; fi
  if [ -n "$l69_hold" ]; then r4_probs="${r4_probs:+$r4_probs; }ledger park and hold controls (L6-L9 tick): $l69_hold"; fi
  if [ -z "$r4_probs" ]; then ok R4-R5; else bad R4-R5 "$r4_probs"; fi
fi
# ---- R6-R9 (constructed runs, real scan path, constructed). Five ticks in order after R4-R5 restores the earlier state.
# A: item-r6-ctrl and item-r6-clear each fail twice: one plan-repeat notice names both, with the six fields for each.
# B (no progress, the ack proxy): no new notice, and item-r6-ctrl is still flagged (nothing clears it without progress).
# C: progress from the latest run of item-r6-clear: it clears and logs cleared; item-r6-ctrl stays.
# D (clock seam, two hours and one minute on): an escalation to Main names item-r6-ctrl.
# E (clock seam, two hours and eleven minutes on): no second escalation for item-r6-ctrl.
# Off switch (after the gate leg): XOFF writes no flag and no escalation with the switch off; XON flags item-r6off and notices it once; XON2 (two hours on) escalates it once, so B1's ticks never see it due.
# Fresh groups after the X legs (FIVE, PRL, LW): the five-item grouped escalation, the plan-repeat-log error from a denied read, and the log-window error from over 64 MiB of recent rows. Each runs on a blank state put back exactly afterwards (seq_begin, seq_end), with real scan ticks.
r6_seed=$(python3 -I -c '
import sys, json, datetime as dt
log = sys.argv[1]
now = dt.datetime.now(dt.timezone.utc)
base = now - dt.timedelta(minutes=5)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
# Two records of the same stop in run A still count as one. Only B owns the latest notification.
with open(log, "a", encoding="utf8") as f:
    for run, item, second, stage, outcome, owner in [
        ("r6-ctrl-A", "item-r6-ctrl", 0, "repair-stop", "uncertain", None),
        ("r6-ctrl-A", "item-r6-ctrl", 1, "repair-stop", "uncertain", None),
        ("r6-ctrl-A", "item-r6-ctrl", 2, "end", "plan-failed", None),
        ("r6-ctrl-A", "item-r6-ctrl", 3, "ask-owner", "run-end-notified", "older-owner"),
        ("r6-ctrl-B", "item-r6-ctrl", 60, "repair-stop", "churn", None),
        ("r6-ctrl-B", "item-r6-ctrl", 61, "end", "plan-failed", None),
        ("r6-ctrl-B", "item-r6-ctrl", 62, "ask-owner", "run-end-notified", "latest-owner"),
        ("r6-clear-A", "item-r6-clear", 120, "end", "plan-failed", None),
        ("r6-clear-B", "item-r6-clear", 180, "end", "plan-failed", None),
    ]:
        row = dict(workflow="change", run=run, item=item, stage=stage, outcome=outcome, utc=iso(base + dt.timedelta(seconds=second)))
        if owner: row["threadId"] = owner
        f.write(json.dumps(row) + "\n")
print("ok")
' "$r1_log" 2>/dev/null) || r6_seed=""
cat > "$work/r6-check.py" <<'PY'
import os, re, sys, json
mode, rows_path, send_log, before = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
rows = [json.loads(l) for l in open(rows_path, encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1:
    print("%d scan rows in this run, want one" % len(scans)); sys.exit(0)
# First sends (attempt 1) and retries (attempt 2) of one kind, counted from the delivery rows of this tick only.
def deliv(kind, attempt=None):
    return [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == kind and r.get("outcome") == "sent" and (attempt is None or r.get("attempt") == attempt)]
text = json.dumps(scans[0])
sends = []
for i, line in enumerate(open(send_log, encoding="utf8")):
    if i < before or not line.strip(): continue
    try: sends.append(open(line.split()[0], encoding="utf8").read())
    except OSError: sends.append("")
probs = []
ctrl_notice = [s for s in sends if "- item item-r6-ctrl;" in s]
if mode == "a":
    if "plan-repeat item-r6-ctrl" not in text: probs.append("item-r6-ctrl was not flagged")
    # The actual ack of this tick's card, and only the two seeded items named (no other candidates).
    if not os.path.exists(rows_path[:-len(".rows")] + ".ack.json"): probs.append("the watchdog-alert card was not acked")
    if not any(r.get("workflow") == "watchdog-hourly" and r.get("outcome") == "alerted:ack" for r in rows): probs.append("no alerted:ack row in the tick")
    if len(ctrl_notice) != 1: probs.append("%d notices name item-r6-ctrl, want 1" % len(ctrl_notice))
    named = sorted({m for s in sends for m in re.findall(r"- item (\S+?);", s)})
    if named != ["item-r6-clear", "item-r6-ctrl"]: probs.append("the notices name %s, want only the two seeded items" % ", ".join(named))
    if len(deliv("plan-repeat", 1)) != 1: probs.append("%d first plan-repeat sends, want 1" % len(deliv("plan-repeat", 1)))
    if deliv("plan-repeat", 2): probs.append("a plan-repeat retry was sent, want none")
    if not ctrl_notice: probs.append("no plan-repeat notice names item-r6-ctrl")
    else:
        line = [l for l in ctrl_notice[0].splitlines() if "- item item-r6-ctrl;" in l][0]
        expected = ("- item item-r6-ctrl; count 2; reasons plan-failed x2, churn x1, uncertain x1; "
                    "latest run r6-ctrl-B; owner latest-owner; next action: revise the plan input or the intent, "
                    "or end it; do not start the same run again.")
        if not line.startswith(expected): probs.append("the six notice fields do not match the failed runs")
elif mode == "b":
    if ctrl_notice: probs.append("a second notice for item-r6-ctrl with no change")
    if "plan-repeat item-r6-ctrl" not in text: probs.append("item-r6-ctrl cleared with no progress (ack must not clear)")
elif mode == "c":
    cleared = [r for r in rows if r.get("action") == "plan-repeat" and r.get("outcome") == "cleared" and r.get("item") == "item-r6-clear"]
    if not cleared: probs.append("no cleared row for item-r6-clear after its latest run progressed")
    if "plan-repeat item-r6-clear" in text: probs.append("item-r6-clear is still flagged after progress")
    if "plan-repeat item-r6-ctrl" not in text: probs.append("item-r6-ctrl cleared by an unrelated item's progress")
elif mode == "d":
    # Exactly one escalation, for the two-hour reason, naming item-r6-ctrl; its first send once, and no retry.
    esc = [s for s in sends if "Watchdog escalation" in s]
    if len(esc) != 1: probs.append("%d Main escalations two hours on, want 1" % len(esc))
    elif "item-r6-ctrl" not in esc[0] or "flags unresolved for two hours or more" not in esc[0]: probs.append("the Main escalation does not name item-r6-ctrl for the two-hour reason")
    if len(deliv("main-escalation", 1)) != 1: probs.append("%d first Main escalation sends, want 1" % len(deliv("main-escalation", 1)))
    if deliv("main-escalation", 2): probs.append("a Main escalation retry was sent, want none")
elif mode == "e":
    # A second escalation is a first send (attempt 1) that names item-r6-ctrl. A retry resends an escalation already sent, so it is reported on its own.
    named_ctrl = [s for s in sends if "Watchdog escalation" in s and "item-r6-ctrl" in s]
    retries = deliv("main-escalation", 2)
    if len(named_ctrl) > len(retries): probs.append("a second Main escalation (first send) names item-r6-ctrl")
    if retries: probs.append("%d Main escalation retries in R6-E, want none (no fault is injected)" % len(retries))
print("; ".join(probs))
PY
# B1-main-receipt capture (checked later in its own block). Taken right after R6-E and before any fault, so the Main read is the real clean state.
cat > "$work/mr-check.py" <<'PY'
import sys, json
d_path, e_path, alerted_path, main_pub, marker_out = sys.argv[1:6]
def rows(p):
    with open(p, encoding="utf8") as f:
        return [json.loads(l) for l in f if l.strip()]
try:
    d_rows, e_rows = rows(d_path), rows(e_path)
    with open(alerted_path, encoding="utf8") as f:
        deliveries = json.load(f).get("deliveries") or []
except (OSError, ValueError, AttributeError):
    print("unreadable"); sys.exit(0)
probs = []
sent = [r for r in d_rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "main-escalation" and r.get("outcome") == "sent"]
if len(sent) != 1:
    probs.append("%d Main escalation(s) sent in the R6-D tick, want 1" % len(sent))
else:
    s = sent[0]
    m = s.get("marker")
    if not isinstance(m, str) or not m:
        probs.append("the Main escalation has no marker")
    else:
        open(marker_out, "w", encoding="utf8").write(m)
    if s.get("destination") != main_pub: probs.append("the Main escalation destination is not the Main constant")
    if s.get("anchor") != "anchor": probs.append("the Main escalation anchor is %s, want anchor" % s.get("anchor"))
    if s.get("attempt") != 1: probs.append("the Main escalation attempt is not 1")
    conf = [r for r in e_rows if r.get("action") == "watchdog-readback" and r.get("kind") == "main-escalation" and r.get("marker") == m and r.get("outcome") == "confirmed"]
    if len(conf) != 1:
        probs.append("the Main escalation confirmed %d times in the R6-E tick, want 1" % len(conf))
    else:
        c = conf[0]
        if c.get("anchor") != "anchor" or c.get("destination") != main_pub or c.get("attempt") != 1:
            probs.append("the Main confirm does not match its send (anchor, destination or attempt)")
    if any(r.get("action") == "watchdog-readback" and r.get("marker") == m and r.get("outcome") in ("readback-failed", "receipt-unconfirmed") for r in e_rows):
        probs.append("the Main escalation has a failed read-back in the R6-E tick")
    saved = [x for x in deliveries if isinstance(x, dict) and x.get("marker") == m]
    if len(saved) != 1 or saved[0].get("outcome") != "confirmed":
        probs.append("the saved record of the Main escalation is not confirmed")
    elif (saved[0].get("kind") != "main-escalation" or saved[0].get("dest") != main_pub or saved[0].get("anchor") != "anchor" or saved[0].get("attempt") != 1):
        probs.append("the saved record of the Main escalation does not match its send (kind, destination, anchor or attempt)")
print("; ".join(probs) or "ok")
PY
mr_marker_file="$work/mr-marker.txt"; rm -f "$mr_marker_file"; mr_state="not run"; mr_marker=""; mr_read="not run"
if [ -z "$r6_seed" ]; then bad R6-R9 "seed failed: could not write the constructed R6-R9 rows"
else
  r6_probs=""
  # A leg that did not settle is a problem; a settled leg adds only its check output (empty when it passed).
  r6_note() { if [ -n "$2" ]; then r6_probs="$r6_probs $1: $2;"; fi; }
  # Each leg reads its own sends capture (the shim lines of that tick only), so the send offset is 0.
  r6_st=$(run_slice r6-a)
  case "$r6_st" in completed|alert-pending) r6_note A "$(python3 -I "$work/r6-check.py" a "$work/r6-a.rows" "$work/r6-a.sends" 0 2>&1)" ;; *) r6_note A "did not settle (status ${r6_st:-none})" ;; esac
  r6_st=$(run_slice r6-b)
  case "$r6_st" in completed|alert-pending) r6_note B "$(python3 -I "$work/r6-check.py" b "$work/r6-b.rows" "$work/r6-b.sends" 0 2>&1)" ;; *) r6_note B "did not settle (status ${r6_st:-none})" ;; esac
  python3 -I -c 'import sys, json, datetime as d; open(sys.argv[1], "a", encoding="utf8").write(json.dumps({"workflow": "change", "run": "r6-clear-B", "item": "item-r6-clear", "stage": "prepare-worktree", "outcome": "created", "utc": d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}) + "\n")' "$r1_log" 2>/dev/null
  r6_st=$(run_slice r6-c)
  case "$r6_st" in completed|alert-pending) r6_note C "$(python3 -I "$work/r6-check.py" c "$work/r6-c.rows" "$work/r6-c.sends" 0 2>&1)" ;; *) r6_note C "did not settle (status ${r6_st:-none})" ;; esac
  r6_now_d=$(python3 -I -c 'import time; print(int(time.time() * 1000) + 2 * 3600000 + 60000)')
  r6_st=$(run_slice r6-d "$r6_now_d")
  case "$r6_st" in completed|alert-pending) r6_note D "$(python3 -I "$work/r6-check.py" d "$work/r6-d.rows" "$work/r6-d.sends" 0 2>&1)" ;; *) r6_note D "did not settle (status ${r6_st:-none})" ;; esac
  r6_now_e=$(python3 -I -c 'import time; print(int(time.time() * 1000) + 2 * 3600000 + 660000)')
  r6_st=$(run_slice r6-e "$r6_now_e")
  cp -f "$alerted_json" "$work/alerted-r6e.json" 2>/dev/null || true
  case "$r6_st" in completed|alert-pending) r6_note E "$(python3 -I "$work/r6-check.py" e "$work/r6-e.rows" "$work/r6-e.sends" 0 2>&1)" ;; *) r6_note E "did not settle (status ${r6_st:-none})" ;; esac
  # Right after R6-E, before any fault: the R6-D escalation read back by its anchor, and Main read by its markers in order (R1's escalation, then R6-D's), each checked against the captured sends.
  mr_state=$(python3 -I "$work/mr-check.py" "$work/r6-d.rows" "$work/r6-e.rows" "$work/alerted-r6e.json" "$main_pub_id" "$mr_marker_file" 2>&1)
  mr_marker=$(cat "$mr_marker_file" 2>/dev/null)
  mr_first=$(grep '^main-escalation ' "$work/be-expect.txt" 2>/dev/null | cut -d' ' -f2)
  mr_read="no Main escalation marker to read"
  if [ -n "$mr_marker" ] && [ -n "$mr_first" ]; then mr_read=$(python3 -I "$work/cli-read.py" "$t3bin" "$T3CODE_HOME" "$main_real" 50 --expect "$work/sends.log" "$mr_first" "$mr_marker" 2>&1); fi
  # R6 gate hold and release has its own saved state. Keep wall-clock scan rows inside the six-hour read
  # through XON2. The seed is inside the window at X1 and X2 and outside it by X4.
  #   X1 (+1 min): item-r6f and item-r6g each fail twice; their usage rows give their T3 run ids. No gate yet: both flagged, one notice names both, the card is acked.
  #   X2 (+2 min): an open gate on each run. item-r6f's gate was first seen four hours before its alert: one gate-predates-alert false alert. item-r6g's gate was first seen 30 seconds after its alert: no false alert. Both held: no notice, no flag.
  #   X3 (+2 h 2 min): both are due (they stood two hours) and still held: no escalation names either.
  #   X4 (+4 h): the X1 failures and usage rows are out of the six-hour read. Both still held: the saved run ids (alerted-x4.json) keep the gate ids. No escalation.
  #   X5 (+4 h 5 min): gate A (gate-r6f) and gate-r6g close. Run r6f-C (written after X4: a usage row for T3 run r6f-t3c, no failure) has gate-r6f-c open. item-r6g is released: one escalation names it. item-r6f stays held by gate C: no escalation names it. Without the run-C fix, the failures have aged out, gate C is never saved, and item-r6f is released here.
  #   XOFF (+4 h 6 min) and XON (+4 h 7 min): item-r6off fails twice, with STEWARD_WATCHDOG_PLAN_REPEAT=0 for XOFF only. XOFF: no flag, no notice, no escalation. Gate C closes before XON, so item-r6f is released: one escalation names it and no notice does. XON: item-r6off flagged once and noticed once.
  #   XON2 (+6 h 8 min): item-r6off is two hours old and escalates once, so B1 (which starts after XON2) never sees it due.
  r6x_probs=""
  rx_base=$(python3 -I -c 'import time; print(int(time.time() * 1000) - 3600000)')
  rx1=$((rx_base + 60000)); rx2=$((rx_base + 120000)); rx3=$((rx_base + 2 * 3600000 + 120000)); rx4=$((rx_base + 4 * 3600000)); rx5=$((rx_base + 4 * 3600000 + 300000)); rx_off=$((rx5 + 60000)); rx_on=$((rx5 + 120000)); rx_on2=$((rx_on + 2 * 3600000 + 60000))
  rx_settled() { case "$1" in completed|alert-pending) ;; *) r6_note "$2" "did not settle (status ${1:-none})" ;; esac; }
  rx_gate() {  # X1 clock: writes the two gates. gate-r6f was first seen four hours before X1; gate-r6g 30 seconds after X1.
    python3 -I -c '
import sys, json, datetime as dt
x1, out = int(sys.argv[1]), sys.argv[2]
def iso(ms): return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
gate = {"items": {"gate-r6f": {"kind": "gate", "runId": "r6f-t3", "firstSeen": iso(x1 - 4 * 3600000)}, "gate-r6g": {"kind": "gate", "runId": "r6g-t3", "firstSeen": iso(x1 + 30000)}}}
json.dump(gate, open(out, "w", encoding="utf8"))
' "$1" "$XDG_STATE_HOME/agent-ops/open-items.json"
  }
  # Other groups have standing flags. Restoring the switch there would re-arm the five-flag escalation.
  if ! seq_begin transfer; then r6_note X "$seq_failed"
  else
  rx_seed=$(python3 -I -c '
import sys, json, datetime as dt
log = sys.argv[1]
now = dt.datetime.fromtimestamp(int(sys.argv[2]) / 1000, dt.timezone.utc)
base = now - dt.timedelta(hours=2, minutes=15)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
events = [("r6f-A", "item-r6f", 0), ("r6f-B", "item-r6f", 1), ("r6g-A", "item-r6g", 2), ("r6g-B", "item-r6g", 3)]
usage = [("r6f-B", "item-r6f", "r6f-t3", 1), ("r6g-B", "item-r6g", "r6g-t3", 3)]
with open(log, "a", encoding="utf8") as f:
    for run, item, minute in events:
        f.write(json.dumps({"workflow": "change", "run": run, "item": item, "stage": "end", "outcome": "plan-failed", "utc": iso(base + dt.timedelta(minutes=minute))}) + "\n")
    for run, item, t3, minute in usage:
        f.write(json.dumps({"workflow": "change", "run": run, "item": item, "stage": "usage", "outcome": "usage", "t3_run": t3, "utc": iso(base + dt.timedelta(minutes=minute))}) + "\n")
print(iso(now))
' "$r1_log" "$rx1" 2>/dev/null) || rx_seed=""
  if [ -z "$rx_seed" ]; then r6_note X "seed failed: could not write the constructed R6 gate rows"
  else
    rx_st=$(run_slice x1 "$rx1"); rx_settled "$rx_st" X1
    rx_gate "$rx1"
    rx_st=$(run_slice x2 "$rx2"); rx_settled "$rx_st" X2
    rx_st=$(run_slice x3 "$rx3"); rx_settled "$rx_st" X3
    rx_st=$(run_slice x4 "$rx4"); rx_settled "$rx_st" X4
    cp -f "$alerted_json" "$work/alerted-x4.json" 2>/dev/null || true
    # Run C (the counterexample): after X4, run r6f-C has a usage row for T3 run r6f-t3c and no failure, one minute before X5. Its gate (gate-r6f-c) is the only gate open at X5, so gate A and gate-r6g close here.
    rx_c_seed=$(python3 -I -c '
import sys, json, datetime as dt
log, x5, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
def iso(ms): return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
with open(log, "a", encoding="utf8") as f:
    f.write(json.dumps({"workflow": "change", "run": "r6f-C", "item": "item-r6f", "stage": "usage", "outcome": "usage", "t3_run": "r6f-t3c", "utc": iso(x5 - 60000)}) + "\n")
json.dump({"items": {"gate-r6f-c": {"kind": "gate", "runId": "r6f-t3c", "firstSeen": iso(x5 - 60000)}}}, open(out, "w", encoding="utf8"))
print("ok")
' "$r1_log" "$rx5" "$XDG_STATE_HOME/agent-ops/open-items.json" 2>/dev/null) || rx_c_seed=""
    if [ -z "$rx_c_seed" ]; then r6_note X "seed failed: could not write run r6f-C and its gate"; fi
    rx_st=$(run_slice x5 "$rx5"); rx_settled "$rx_st" X5
    rx_off_seed=$(python3 -I -c '
import sys, json, datetime as dt
log, clock = sys.argv[1], int(sys.argv[2])
base = dt.datetime.fromtimestamp(clock / 1000, dt.timezone.utc)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
with open(log, "a", encoding="utf8") as f:
    for run, minute in (("r6off-A", 4), ("r6off-B", 3)):
        f.write(json.dumps({"workflow": "change", "run": run, "item": "item-r6off", "stage": "end", "outcome": "plan-failed", "utc": iso(base - dt.timedelta(minutes=minute))}) + "\n")
print("ok")
' "$r1_log" "$rx_off" 2>/dev/null) || rx_off_seed=""
    if [ -z "$rx_off_seed" ]; then r6_note XOFF "seed failed: could not write the constructed item-r6off rows"; fi
    printf 'STEWARD_WATCHDOG_PLAN_REPEAT=0\n' >> "$l1_env"
    rx_st=$(run_slice xoff "$rx_off"); rx_settled "$rx_st" XOFF
    sed -i '/^STEWARD_WATCHDOG_PLAN_REPEAT=0$/d' "$l1_env" 2>/dev/null || true
    rm -f "$XDG_STATE_HOME/agent-ops/open-items.json"  # gate C (run r6f-C) closes: item-r6f is released at this tick
    rx_st=$(run_slice xon "$rx_on"); rx_settled "$rx_st" XON
    rx_st=$(run_slice xon2 "$rx_on2"); rx_settled "$rx_st" XON2
    cat > "$work/r6x-check.py" <<'PY'
import sys, json, os
work = sys.argv[1]
F, G, OFF = "item-r6f", "item-r6g", "item-r6off"
TICKS = ["x1", "x2", "x3", "x4", "x5", "xoff", "xon", "xon2"]
def rows_of(k):
    try:
        return [json.loads(l) for l in open(os.path.join(work, k + ".rows"), encoding="utf8") if l.strip()]
    except (OSError, ValueError):
        return None
def sends_of(k):
    out = []
    try:
        lines = [l for l in open(os.path.join(work, k + ".sends"), encoding="utf8") if l.strip()]
    except OSError:
        return out
    for l in lines:
        try:
            out.append(open(l.split()[0], encoding="utf8").read())
        except OSError:
            out.append("")
    return out
probs = []
R, S, T = {}, {}, {}
for k in TICKS:
    R[k], S[k] = rows_of(k), sends_of(k)
    scans = [r for r in (R[k] or []) if r.get("action") == "watchdog-scan"]
    if len(scans) != 1:
        probs.append("%s: %d scan rows, want one" % (k, len(scans)))
        continue
    T[k] = json.dumps(scans[0])
    with open(os.path.join(work, k + ".result.json"), encoding="utf8") as f:
        result = json.load(f)
    want = dict(x1=2, x2=0, x3=0, x4=0, x5=1, xoff=0, xon=3, xon2=3)[k]
    if result.get("planRepeatFlagged") != want or result.get("sourceErrors") != 0:
        probs.append("%s: expected %d standing and no source errors" % (k, want))
if probs:
    print("; ".join(probs)); sys.exit(0)
def fa(k, it): return [r for r in R[k] if r.get("outcome") == "false-alert" and r.get("item") == it and r.get("reason") == "gate-predates-alert"]
def esc(k): return [t for t in S[k] if "Watchdog escalation" in t]
def named(t, it): return ("- item %s;" % it) in t
def flagged(k, it): return ("plan-repeat " + it) in T[k]
for it in (F, G):
    if not flagged("x1", it): probs.append("x1: %s not flagged" % it)
if not any(named(t, F) and named(t, G) for t in S["x1"]): probs.append("x1: no notice names both items")
if not os.path.exists(os.path.join(work, "x1.ack.json")): probs.append("x1: the watchdog-alert card was not acked")
for it in (F, G):
    if flagged("x2", it): probs.append("x2: %s still flagged under its open gate" % it)
if len(fa("x2", F)) != 1: probs.append("x2: want one gate-predates-alert false alert for %s, got %d" % (F, len(fa("x2", F))))
if fa("x2", G): probs.append("x2: %s has a false alert, but its gate was first seen after its alert" % G)
if any(named(t, F) or named(t, G) for t in S["x2"]): probs.append("x2: a notice named a held item")
for k in ("x3", "x4"):
    if flagged(k, F) or flagged(k, G): probs.append("%s: a held item is counted as flagged" % k)
    if any(F in t or G in t for t in esc(k)): probs.append("%s: an escalation names a held item" % k)
    if fa(k, F) or fa(k, G): probs.append("%s: a second false alert" % k)
    if any(named(t, F) or named(t, G) for t in S[k]): probs.append("%s: a notice named a held item" % k)
try:
    runs = (json.load(open(os.path.join(work, "alerted-x4.json"), encoding="utf8")).get("repeatRuns") or {})
except (OSError, ValueError, AttributeError):
    runs = {}
if "r6f-t3" not in (runs.get(F) or []): probs.append("x4: the saved run ids of %s lost its gate id" % F)
if "r6g-t3" not in (runs.get(G) or []): probs.append("x4: the saved run ids of %s lost its gate id" % G)
for k in TICKS:
    due = {"x5": G, "xon": F, "xon2": OFF}.get(k)
    sends = esc(k)
    if len(sends) != int(due is not None) or any([it for it in (F, G, OFF) if it in t] != [due] for t in sends):
        probs.append("%s: wrong escalation timing or items" % k)
g_esc = [t for t in esc("x5") if G in t]
if len(g_esc) != 1: probs.append("x5: want one escalation naming the released %s, got %d" % (G, len(g_esc)))
if any(F in t for t in esc("x5")): probs.append("x5: an escalation names %s, which run r6f-C's open gate must hold" % F)
if any(named(t, F) or named(t, G) for t in S["x5"]): probs.append("x5: a notice named a released item with no new flag")
if sum(len(fa(k, F)) for k in TICKS) != 1: probs.append("the gate-predates-alert false alert for %s was not written exactly once" % F)
if flagged("xoff", OFF): probs.append("xoff: %s flagged with the repeat switch off" % OFF)
if any(OFF in t for t in S["xoff"]): probs.append("xoff: a notice or escalation named %s with the repeat switch off" % OFF)
if not flagged("xon", OFF): probs.append("xon: %s not flagged after the switch was restored" % OFF)
if sum(1 for t in S["xon"] if named(t, OFF)) != 1: probs.append("xon: %s is not named exactly once after the switch was restored" % OFF)
esc_f = [t for t in S["xon"] if "Watchdog escalation" in t and F in t]
if len(esc_f) != 1: probs.append("xon: want one escalation naming %s once gate C closed, got %d" % (F, len(esc_f)))
if any(named(t, F) for t in S["xon"]): probs.append("xon: a notice named %s with no new count" % F)
esc2 = [t for t in S["xon2"] if "Watchdog escalation" in t and OFF in t]
if len(esc2) != 1: probs.append("xon2: want one escalation naming %s two hours after it was flagged, got %d" % (OFF, len(esc2)))
if any(named(t, OFF) for t in S["xon2"]): probs.append("xon2: a notice named %s again with no change" % OFF)
print("; ".join(probs))
PY
    r6_note X "$(python3 -I "$work/r6x-check.py" "$work" 2>&1)"
  fi
  seq_end
  if [ -n "$seq_failed" ]; then r6_note X-RESTORE "$seq_failed"; fi
  fi
  # ---- Fresh groups. Each group uses seq_begin and seq_end (defined at the top level, next to drive_run), so the private state is set aside and put back exactly.
  # Per-tick evidence stays in the work folder: KEY.rows, KEY.result.json, KEY.sends, KEY.ack.json (when the card was acked), KEY.deny.json (the denied tick), KEY.live (a run still live at the end of its tick) and KEY.alerted.json (the repeat state after the tick).
  cat > "$work/seed-plan.py" <<'PY'
import datetime as dt, json, os, sys

log, base, phase = sys.argv[1], int(sys.argv[2]), sys.argv[3]
MIN = 60 * 1000


def iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (ms % 1000)


def failed(run, item, at):
    return {"workflow": "change", "run": run, "item": item, "stage": "end", "outcome": "plan-failed", "utc": iso(at)}


if phase == "lw":
    # Neutral rows: no workflow, action or outcome that a check counts. Each row is 1 to 60 minutes before the tick clock, so none is older than the six-hour window.
    target = 66 * 1024 * 1024
    since = base - 6 * 60 * MIN
    pad = "x" * 80
    written, older, i = 0, 0, 0
    with open(log, "a", encoding="utf8") as f:
        while written < target:
            at = base - (1 + i % 60) * MIN
            older += at < since
            line = json.dumps({"workflow": "pad", "action": "pad", "outcome": "pad", "utc": iso(at), "pad": pad, "n": i}) + "\n"
            f.write(line)
            written += len(line)
            i += 1
    with open(sys.argv[4], "w", encoding="utf8") as f:
        json.dump({"file_bytes": os.path.getsize(log), "rows": i, "older_than_window": older}, f)
    print("ok")
else:
    if phase == "five-1":
        rows = [failed("g5-%d-A" % n, "item-g5-%d" % n, base - 30 * MIN) for n in range(1, 5)]
        rows += [failed("g5-%d-B" % n, "item-g5-%d" % n, base - 20 * MIN) for n in range(1, 5)]
        rows.append(failed("g5-5-A", "item-g5-5", base - 60 * MIN))
    elif phase == "five-2":
        rows = [failed("g5-5-B", "item-g5-5", base + 5 * MIN)]
    elif phase == "prl":
        rows = [failed("prl-1-A", "item-prl-1", base - 30 * MIN), failed("prl-1-B", "item-prl-1", base - 20 * MIN)]
    else:
        sys.exit("unknown phase")
    with open(log, "a", encoding="utf8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print("ok")
PY
  cat > "$work/fresh-check.py" <<'PY'
import json, os, re, sys

mode, work, main_pub = sys.argv[1], sys.argv[2], sys.argv[3]
FIVE = ["item-g5-%d" % n for n in range(1, 6)]
probs = []


def at(name):
    return os.path.join(work, name)


def load(name):
    try:
        with open(at(name), encoding="utf8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def rows_of(key):
    try:
        with open(at(key + ".rows"), encoding="utf8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except (OSError, ValueError):
        return None


def sends_of(key):
    try:
        with open(at(key + ".sends"), encoding="utf8") as f:
            paths = [l.split()[0] for l in f if l.strip()]
    except OSError:
        return []
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf8") as g:
                out.append(g.read())
        except OSError:
            out.append("")
    return out


def sent(rows, kind, attempt=None):
    return [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == kind and r.get("outcome") == "sent" and (attempt is None or r.get("attempt") == attempt)]


def any_send(rows, kind):
    return [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == kind]


def details(res):
    text = res.get("details")
    if not isinstance(text, str):
        probs.append("the scan returned no details string")
        return []
    return text.splitlines()


def flagged(res):
    return sorted(d.split()[1].rstrip(":") for d in details(res) if d.startswith("plan-repeat "))


def named(texts):
    return sorted({m for t in texts for m in re.findall(r"- item (\S+?);", t)})


def acked_ok(rows, key):
    if not os.path.exists(at(key + ".ack.json")):
        probs.append("%s: the watchdog-alert card was not acked (no real alert)" % key)
    if not any(r.get("workflow") == "watchdog-hourly" and r.get("outcome") == "alerted:ack" for r in rows):
        probs.append("%s: no alerted:ack row" % key)
    if any(r.get("outcome") == "info-logged" for r in rows):
        probs.append("%s: the tick ended info-logged (a quiet downgrade)" % key)


def tick(key, quiet=True):
    rows, res = rows_of(key), load(key + ".result.json")
    if rows is None or res is None or sum(1 for r in rows if r.get("action") == "watchdog-scan") != 1:
        diag = ""
        try:
            with open(at(key + ".diag"), encoding="utf8") as f:
                diag = f.read().strip()
        except OSError:
            pass
        probs.append("%s: no scan row or result (%s)" % (key, diag or "no diagnostic"))
        return None, None
    if quiet:
        errs = [d for d in details(res) if d.startswith("source-error")]
        if errs or res.get("sourceErrors") != 0:
            probs.append("%s: source errors %s" % (key, "; ".join(e[:160] for e in errs) or res.get("sourceErrors")))
        other = [d for d in details(res) if not d.startswith("plan-repeat ")]
        if other:
            probs.append("%s: %d detail lines that are not plan-repeat, first: %s" % (key, len(other), " | ".join(o[:120] for o in other[:2])))
    return rows, res


def alerted_repeat_main(key):
    a = load(key + ".alerted.json")
    if a is None:
        probs.append("%s: no saved repeat state" % key)
        return {}
    return a.get("repeatMain") or {}


if mode == "five-1":
    rows, res = tick("g5-1")
    if rows is not None:
        texts = sends_of("g5-1")
        if flagged(res) != FIVE[:4] or res.get("planRepeatFlagged") != 4:
            probs.append("g5-1: want four flags, got %s" % ", ".join(flagged(res)))
        if named(texts) != FIVE[:4]:
            probs.append("g5-1: the notices name %s, want the four flagged items" % ", ".join(named(texts)))
        if len(sent(rows, "plan-repeat")) != 1:
            probs.append("g5-1: %d plan-repeat notices, want 1" % len(sent(rows, "plan-repeat")))
        if any_send(rows, "main-escalation") or any("Watchdog escalation:" in t for t in texts):
            probs.append("g5-1: an escalation before five flags stand")
        rm = alerted_repeat_main("g5-1")
        if "__together" in rm or any(k in rm for k in FIVE):
            probs.append("g5-1: the saved state marks an escalation before five flags stand")
elif mode == "five-2":
    rows, res = tick("g5-2")
    if rows is not None:
        texts = sends_of("g5-2")
        if flagged(res) != FIVE or res.get("planRepeatFlagged") != 5:
            probs.append("g5-2: want five flags, got %s" % ", ".join(flagged(res)))
        if named(texts) != ["item-g5-5"]:
            probs.append("g5-2: the notices name %s, want only the fifth item" % ", ".join(named(texts)))
        if len(sent(rows, "plan-repeat")) != 1:
            probs.append("g5-2: %d plan-repeat notices, want 1" % len(sent(rows, "plan-repeat")))
        esc = [t for t in texts if "Watchdog escalation:" in t]
        if len(esc) != 1:
            probs.append("g5-2: %d Main escalations, want 1" % len(esc))
        else:
            if "5 flags stand together" not in esc[0]:
                probs.append("g5-2: the escalation does not give the reason 5 flags stand together")
            for k in FIVE:
                if ("%s (repeated plan failures)" % k) not in esc[0]:
                    probs.append("g5-2: the escalation does not name %s" % k)
        first = sent(rows, "main-escalation", 1)
        if first:
            open(at("g5-2.marker"), "w", encoding="utf8").write(str(first[0].get("marker") or ""))
        if len(first) != 1:
            probs.append("g5-2: %d first Main escalation sends, want 1" % len(first))
        if sent(rows, "main-escalation", 2):
            probs.append("g5-2: a Main escalation retry was sent, want none")
        if first and first[0].get("destination") != main_pub:
            probs.append("g5-2: the escalation was not sent to the Main public id")
        rm = alerted_repeat_main("g5-2")
        if "__together" not in rm or any(k not in rm for k in FIVE):
            probs.append("g5-2: the saved state does not mark all five as escalated")
elif mode == "five-3":
    rows, res = tick("g5-3")
    if rows is not None:
        if flagged(res) != FIVE or res.get("planRepeatFlagged") != 5:
            probs.append("g5-3: five flags did not stand, got %s" % ", ".join(flagged(res)))
        conf = [r for r in rows if r.get("action") == "watchdog-readback" and r.get("kind") == "main-escalation" and r.get("outcome") == "confirmed"]
        if len(conf) != 1:
            probs.append("g5-3: the Main escalation was read back %d times, want 1" % len(conf))
        bad = [r for r in rows if r.get("action") == "watchdog-readback" and r.get("kind") == "main-escalation" and r.get("outcome") in ("readback-failed", "receipt-unconfirmed")]
        if bad:
            probs.append("g5-3: the Main escalation read-back failed")
        if any_send(rows, "main-escalation") or any_send(rows, "plan-repeat"):
            probs.append("g5-3: a notice or escalation with no change")
        if any("Watchdog escalation:" in t for t in sends_of("g5-3")):
            probs.append("g5-3: an escalation text was sent with no change")
elif mode == "five-4":
    rows, res = tick("g5-4")
    if rows is not None:
        if flagged(res) != FIVE or res.get("planRepeatFlagged") != 5:
            probs.append("g5-4: five flags did not stand, got %s" % ", ".join(flagged(res)))
        if any_send(rows, "main-escalation") or any_send(rows, "plan-repeat"):
            probs.append("g5-4: a notice or escalation two and a half hours on, with no change")
        if any("Watchdog escalation:" in t for t in sends_of("g5-4")):
            probs.append("g5-4: a second escalation two and a half hours on")
    for key in ("g5-1", "g5-2", "g5-3", "g5-4"):
        if any(r.get("action") == "watchdog-delivery" and r.get("attempt") == 2 for r in (rows_of(key) or [])):
            probs.append("%s: a delivery retry (attempt 2) was sent" % key)
elif mode == "prl-1":
    rows, res = tick("prl-1")
    if rows is not None and (flagged(res) != ["item-prl-1"] or res.get("planRepeatFlagged") != 1):
        probs.append("prl-1: want item-prl-1 flagged, got %s" % ", ".join(flagged(res)))
elif mode == "prl-denied":
    lock = load("prl-denied.deny.json")
    if lock is None:
        probs.append("prl-denied: no record of the lock on the log")
    else:
        if not str(lock.get("read_during", "")).startswith("refused"):
            probs.append("prl-denied: a read of the log under mode 0200 was not refused (%s), so the denied read is not shown (a root process reads past the mode)" % lock.get("read_during"))
        if lock.get("mode_during") != "200":
            probs.append("prl-denied: the log was not mode 0200 during the tick")
        if lock.get("restored") is not True:
            probs.append("prl-denied: the log mode was not put back")
    rows, res = tick("prl-denied", quiet=False)
    # The run's own end: a run that failed at a step (the open-items step is where an unreadable log can throw) is named with its steps, not passed.
    try:
        with open(at("prl-denied.status"), encoding="utf8") as f:
            run_status = f.read().strip()
    except OSError:
        run_status = "none"
    if run_status != "completed":
        try:
            with open(at("prl-denied.diag"), encoding="utf8") as f:
                run_diag = f.read().strip()
        except OSError:
            run_diag = "no diagnostic"
        probs.append("prl-denied: the run ended %s, not completed (%s)" % (run_status, run_diag))
    if rows is not None:
        errs = [d for d in details(res) if d.startswith("source-error plan-repeat-log:")]
        if len(errs) != 1 or "EACCES" not in errs[0]:
            probs.append("prl-denied: want one plan-repeat-log source error naming EACCES, got %d" % len(errs))
        if res.get("sourceErrors") != 1:
            probs.append("prl-denied: sourceErrors is %s, want 1" % res.get("sourceErrors"))
        if any(d.startswith("source-error log-window") for d in details(res)):
            probs.append("prl-denied: a log-window error as well")
        if res.get("planRepeatFlagged") != 1:
            probs.append("prl-denied: the saved flag did not stand through the error")
        acked_ok(rows, "prl-denied")
elif mode == "prl-2":
    rows, res = tick("prl-2")
    if rows is not None and (flagged(res) != ["item-prl-1"] or res.get("planRepeatFlagged") != 1):
        probs.append("prl-2: want item-prl-1 still flagged after the restore, got %s" % ", ".join(flagged(res)))
elif mode == "lw":
    seed = load("lw-seed.json") or {}
    if (seed.get("file_bytes") or 0) <= 64 * 1024 * 1024:
        probs.append("lw: the log is %s bytes, want over 64 MiB" % seed.get("file_bytes"))
    if seed.get("older_than_window") != 0:
        probs.append("lw: %s neutral rows are older than the window" % seed.get("older_than_window"))
    rows, res = tick("lw", quiet=False)
    if rows is not None:
        errs = [d for d in details(res) if d.startswith("source-error log-window:")]
        if len(errs) != 1:
            probs.append("lw: want one log-window source error, got %d" % len(errs))
        if any(d.startswith("source-error plan-repeat-log") for d in details(res)):
            probs.append("lw: a plan-repeat-log error as well")
        if res.get("sourceErrors") != 1:
            probs.append("lw: sourceErrors is %s, want 1" % res.get("sourceErrors"))
        acked_ok(rows, "lw")
else:
    probs.append("unknown check %s" % mode)
print("; ".join(probs))
PY
  # FIVE: four flags at G1 and no escalation. A fifth at G2 (twenty minutes in, outside the twelve-minute routine window) gives one escalation naming all five. G3 reads it back and sends nothing new. G4, two and a half hours on, adds no escalation and no retry.
  if ! seq_begin five; then r6_note FIVE "$seq_failed"
  else
    five_t0=$(python3 -I -c 'import time; print(int(time.time() * 1000) - 3 * 3600000)')
    python3 -I "$work/seed-plan.py" "$r1_log" "$five_t0" five-1 >/dev/null 2>&1 || r6_note FIVE-SEED "could not write the four flags and the fifth item's first failure"
    five_st=$(run_slice g5-1 "$five_t0"); rx_settled "$five_st" FIVE-G1
    cp -f "$alerted_json" "$work/g5-1.alerted.json" 2>/dev/null || true
    r6_note FIVE-G1 "$(python3 -I "$work/fresh-check.py" five-1 "$work" "$main_pub_id" 2>&1)"
    python3 -I "$work/seed-plan.py" "$r1_log" "$five_t0" five-2 >/dev/null 2>&1 || r6_note FIVE-SEED "could not write the fifth item's second failure"
    five_st=$(run_slice g5-2 "$((five_t0 + 1200000))"); rx_settled "$five_st" FIVE-G2
    cp -f "$alerted_json" "$work/g5-2.alerted.json" 2>/dev/null || true
    r6_note FIVE-G2 "$(python3 -I "$work/fresh-check.py" five-2 "$work" "$main_pub_id" 2>&1)"
    five_st=$(run_slice g5-3 "$((five_t0 + 1800000))"); rx_settled "$five_st" FIVE-G3
    cp -f "$alerted_json" "$work/g5-3.alerted.json" 2>/dev/null || true
    r6_note FIVE-G3 "$(python3 -I "$work/fresh-check.py" five-3 "$work" "$main_pub_id" 2>&1)"
    # The G2 escalation read back in scratch Main by its marker (the Main thread read, not the send record).
    g5_marker=$(cat "$work/g5-2.marker" 2>/dev/null)
    g5_read="no marker for the escalation"
    if [ -n "$g5_marker" ]; then g5_read=$(python3 -I "$work/cli-read.py" "$t3bin" "$T3CODE_HOME" "$main_real" 50 --expect "$work/sends.log" "$g5_marker" 2>&1); fi
    if [ "$g5_read" != ok ]; then r6_note FIVE-MAIN "the escalation was not read in scratch Main: ${g5_read:0:200}"; fi
    five_st=$(run_slice g5-4 "$((five_t0 + 9000000))"); rx_settled "$five_st" FIVE-G4
    cp -f "$alerted_json" "$work/g5-4.alerted.json" 2>/dev/null || true
    r6_note FIVE-G4 "$(python3 -I "$work/fresh-check.py" five-4 "$work" "$main_pub_id" 2>&1)"
    seq_end
    if [ -n "$seq_failed" ]; then r6_note FIVE-RESTORE "$seq_failed"; fi
  fi
  # PRL: a readable control tick flags item-prl-1. The denied tick (the log is mode 0200 for that tick only) must name a plan-repeat-log error, raise an acked alert and not downgrade. The restored tick reads cleanly.
  if ! seq_begin prl; then r6_note PRL "$seq_failed"
  else
    prl_t0=$(python3 -I -c 'import time; print(int(time.time() * 1000) - 2 * 3600000)')
    python3 -I "$work/seed-plan.py" "$r1_log" "$prl_t0" prl >/dev/null 2>&1 || r6_note PRL-SEED "could not write the two failures"
    prl_st=$(run_slice prl-1 "$prl_t0"); rx_settled "$prl_st" PRL-1
    r6_note PRL-1 "$(python3 -I "$work/fresh-check.py" prl-1 "$work" "$main_pub_id" 2>&1)"
    prl_st=$(run_slice prl-denied "$((prl_t0 + 600000))" 1); rx_settled "$prl_st" PRL-DENIED
    r6_note PRL-DENIED "$(python3 -I "$work/fresh-check.py" prl-denied "$work" "$main_pub_id" 2>&1)"
    prl_st=$(run_slice prl-2 "$((prl_t0 + 1200000))"); rx_settled "$prl_st" PRL-2
    r6_note PRL-2 "$(python3 -I "$work/fresh-check.py" prl-2 "$work" "$main_pub_id" 2>&1)"
    seq_end
    if [ -n "$seq_failed" ]; then r6_note PRL-RESTORE "$seq_failed"; fi
  fi
  # LW: over 64 MiB of recent neutral rows. The scan reads 64 MiB back without reaching the window's edge, so it must name a log-window error and raise an acked alert.
  if ! seq_begin lw; then r6_note LW "$seq_failed"
  else
    lw_t0=$(python3 -I -c 'import time; print(int(time.time() * 1000) - 3600000)')
    python3 -I "$work/seed-plan.py" "$r1_log" "$lw_t0" lw "$work/lw-seed.json" >/dev/null 2>&1 || r6_note LW-SEED "could not write the neutral rows"
    lw_st=$(run_slice lw "$lw_t0"); rx_settled "$lw_st" LW
    r6_note LW "$(python3 -I "$work/fresh-check.py" lw "$work" "$main_pub_id" 2>&1)"
    seq_end
    if [ -n "$seq_failed" ]; then r6_note LW-RESTORE "$seq_failed"; fi
  fi
  if [ -z "$r6_probs" ]; then ok R6-R9
  else bad R6-R9 "${r6_probs# }"; fi
fi
# ---- B1-faults, B1-wrong-thread and B1-retry (scratch faults on the send and read paths, on the real scan path). Every tick here runs on a constructed clock: bf_t0 plus a fixed number of minutes, so each read-back deadline falls on the tick named for it.
# An item is seeded just before its first tick. A fault file exists only during its own tick. Each tick keeps its shim hits (KEY.events) and the watchdog-alerted state as it stood after the tick (KEY.alerted.json).
# thread-gone and thread-state are read-back faults (see the chains below). Every B1 tick runs with an empty obl stub read at that tick, and the ledger stub is empty except for a chain's own row.
coord_id=$(cat "$XDG_STATE_HOME/agent-ops/coordinator-thread-id" 2>/dev/null | tr -d '\n')
main_real=$(cat "$XDG_STATE_HOME/agent-ops/main-thread-id" 2>/dev/null | tr -d '\n')
coord_file="$XDG_STATE_HOME/agent-ops/coordinator-thread-id"
alias_id="00000000-0000-4000-8000-00000000a11a"
alias_env=""
if [ -n "${AGENT_COORDINATOR_THREAD_ID:-}" ]; then alias_env="AGENT_COORDINATOR_THREAD_ID is set in the driver shell, so the alias control cannot be trusted"; fi
# These isolated windows do not inherit earlier flags. Keep the real read-back log rows
# within six hours of each plan seed, including the last retry at minute 643.
bf_t0=$(python3 -I -c 'import time; print(int(time.time() * 1000) - 5 * 3600000)')
b1_at() { echo $((bf_t0 + $1 * 60000)); }
b1_obl_empty() {  # MS: the obl stub names no items and says it was read at MS, so a B1 tick never counts an obl source error
  python3 -I -c '
import sys, json, datetime as dt
at = dt.datetime.fromtimestamp(int(sys.argv[1]) / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
json.dump({"ok": True, "read_at": at, "items": []}, open(sys.argv[2], "w", encoding="utf8"))
' "$1" "$work/b1-obl.json"
  printf '#!/bin/sh\ncat %s\n' "$work/b1-obl.json" > "$stubs/obl" && chmod +x "$stubs/obl"
}
b1_ledger_empty() { printf '[]\n' > "$work/b1-ledger-empty.json"; printf '#!/bin/sh\ncat %s\n' "$work/b1-ledger-empty.json" > "$stubs/ledger" && chmod +x "$stubs/ledger"; }
b1_seed() {  # ITEM RUN-PREFIX SEAM-MS: two plan-failed runs five and four minutes before the tick, so the item is flagged at that tick and not before
  python3 -I -c '
import sys, json, datetime as dt
log, item, pre, seam = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
base = dt.datetime.fromtimestamp(seam / 1000, dt.timezone.utc)
def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
with open(log, "a", encoding="utf8") as f:
    for i, minutes in enumerate((5, 4)):
        t = base - dt.timedelta(minutes=minutes)
        f.write(json.dumps({"workflow": "change", "run": "%s-%d" % (pre, i), "item": item, "stage": "end", "outcome": "plan-failed", "utc": iso(t)}) + "\n")
print("ok")
' "$r1_log" "$1" "$2" "$3" 2>/dev/null
}
b1_ledger() {  # NAME: the ledger stub names one active row with no thread ref, which is flagged at its first scan
  local f="$work/$1-ledger.json"
  python3 -I -c '
import sys, json
r = {"name": sys.argv[1], "status": "active", "state": "constructed, never read", "pane": "", "conversation": "", "closed_at": None, "parked_at": None, "parked_why": None, "unparked_at": None}
json.dump([r], open(sys.argv[2], "w", encoding="utf8"))
' "$1" "$f"
  printf '#!/bin/sh\ncat %s\n' "$f" > "$stubs/ledger" && chmod +x "$stubs/ledger"
}
b1_tick() {  # KEY OFFSET-MIN FAULT: one tick on the constructed clock. FAULT (empty for none) exists only during this tick.
  local key="$1" at="$2" fl="$3" st
  rm -f "$SCRATCH_FAULT_FILE"; : > "$SCRATCH_EVENT_LOG"
  b1_obl_empty "$(b1_at "$at")"
  if [ -n "$fl" ]; then printf '%s\n' "$fl" > "$SCRATCH_FAULT_FILE"; drive_fault_ok=1; fi
  st=$(run_slice "$key" "$(b1_at "$at")")
  drive_fault_ok=0; rm -f "$SCRATCH_FAULT_FILE"
  cp -f "$SCRATCH_EVENT_LOG" "$work/$key.events" 2>/dev/null || : > "$work/$key.events"
  cp -f "$alerted_json" "$work/$key.alerted.json" 2>/dev/null || rm -f "$work/$key.alerted.json"
  echo "$st"
}
# B1 runs in set-aside state windows, like the R6-R9 groups. Each window (seq_begin to seq_end) starts with no flag, log row, stub or clock from an earlier window, and is put back before the next one begins. No window is nested in another.
# Windows: b1 (Coordinator chain), b1c (card receipt), b1m (Main send refusal, whose due list must hold only its own ledger item), b1g (thread-gone and thread-state), b1wt (wrong thread), b1rt (retry), b1mr (Main escalation with a targeted read fault at its deadline).
# Each window recreates its own source stubs after seq_begin, because seq_begin sets the ledger and obl stubs aside.
if ! seq_begin b1; then bad B1-faults "$seq_failed"; exit 1; fi
b1_ledger_empty
# Coordinator chain (B1-faults): refused send, refused read, truncated reads, malformed reads, pre-send read refused, then the corrected-ID control (T14, T15).
b1_seed item-bf-1 bf1 "$(b1_at 0)" >/dev/null
b1_tick bf-t1 0 "send-fail $coord_id" >/dev/null
b1_seed item-bf-2 bf2 "$(b1_at 1)" >/dev/null
b1_tick bf-t2 1 "read-fail" >/dev/null
b1_tick bf-t3 32 "read-fail" >/dev/null
b1_seed item-bf-3 bf3 "$(b1_at 33)" >/dev/null
b1_tick bf-t4 33 "read-truncate $coord_id item item-bf-3;" >/dev/null
b1_tick bf-t5 34 "read-truncate $coord_id item item-bf-3;" >/dev/null
b1_tick bf-t6 64 "read-truncate $coord_id item item-bf-3;" >/dev/null
b1_tick bf-t7 65 "" >/dev/null
b1_seed item-bf-4 bf4 "$(b1_at 66)" >/dev/null
b1_tick bf-t8 66 "read-garbage" >/dev/null
b1_tick bf-t9 97 "read-garbage" >/dev/null
b1_tick bf-t10 128 "" >/dev/null
b1_seed item-bf-5 bf5 "$(b1_at 129)" >/dev/null
b1_tick bf-t11 129 "pre-send-read-fail" >/dev/null
b1_tick bf-t12 160 "" >/dev/null
b1_tick bf-t13 161 "" >/dev/null
b1_seed item-bf-6 bf6 "$(b1_at 162)" >/dev/null
cp -f "$coord_file" "$work/coord-saved.txt"
printf '%s\n' "$alias_id" > "$coord_file"
b1_tick bf-t14 162 "alias-suggest $alias_id $coord_id" >/dev/null
cp -f "$work/coord-saved.txt" "$coord_file"
b1_tick bf-t15 193 "" >/dev/null
seq_end
if [ -n "$seq_failed" ]; then bad B1-faults "$seq_failed"; exit 1; fi
# Keep earlier two-hour escalations out of the failed-card-only scan.
if ! seq_begin b1c; then bad B1-faults "$seq_failed"; exit 1; fi
# Watchdog card receipt (B1-faults): the card's marker is dropped on its deadline tick, then one retry is confirmed.
b1_ledger bf-card
b1_tick bf-c1 194 "" >/dev/null
# Only the new card is missing. Earlier cards may be the anchor of the liveness notice.
card_marker=$(python3 -I -c '
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1], encoding="utf8") if line.strip()]
card, = [r["marker"] for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent"]
assert card.startswith("wd-watchdog-alert-")
print(card)
' "$work/bf-c1.rows") || card_marker="missing-card-marker"
b1_tick bf-c2 225 "drop-marker $coord_id $card_marker" >/dev/null
b1_tick bf-c3 226 "" >/dev/null
seq_end
if [ -n "$seq_failed" ]; then bad B1-faults "$seq_failed"; exit 1; fi
# Main send refusal (B1-faults), own window. The Coordinator item flagged at minute 162 is not in this window, so the due list at 381 must hold only ledger:bf-main (checked in M2).
if ! seq_begin b1m; then bad B1-faults "$seq_failed"; exit 1; fi
# Main escalation due at two hours, its send refused (B1-faults): notice-unsent on the scan, the open item kept, no duplicate on the next tick.
b1_ledger bf-main
b1_tick bf-m1 260 "" >/dev/null
b1_tick bf-m2 381 "send-fail $main_pub_id" >/dev/null
b1_tick bf-m3 382 "" >/dev/null
seq_end
if [ -n "$seq_failed" ]; then bad B1-faults "$seq_failed"; exit 1; fi
# Thread-gone and thread-state (B1-faults), own window: the Coordinator read-backs are refused (thread-gone) or answered with no messages (thread-state). Pre-send reads pass, so each anchor is known; the notice does not confirm while the fault is on. The retry is confirmed after the fault stops.
if ! seq_begin b1g; then bad B1-faults "$seq_failed"; exit 1; fi
b1_ledger_empty
b1_seed item-bf-7 bf7 "$(b1_at 384)" >/dev/null
b1_tick bf-g1 384 "thread-gone $coord_id" >/dev/null
b1_tick bf-g2 400 "thread-gone $coord_id" >/dev/null
b1_tick bf-g3 415 "thread-gone $coord_id" >/dev/null
b1_tick bf-g4 416 "" >/dev/null
b1_seed item-bf-8 bf8 "$(b1_at 420)" >/dev/null
b1_tick bf-s1 420 "thread-state $coord_id" >/dev/null
b1_tick bf-s2 440 "thread-state $coord_id" >/dev/null
b1_tick bf-s3 451 "thread-state $coord_id" >/dev/null
b1_tick bf-s4 452 "" >/dev/null
seq_end
if [ -n "$seq_failed" ]; then bad B1-faults "$seq_failed"; exit 1; fi
# Wrong thread (B1-wrong-thread), own window: one marked send is rerouted to scratch Main. Its read-back is at the saved Coordinator; the retry there is confirmed.
if ! seq_begin b1wt; then bad B1-wrong-thread "$seq_failed"; exit 1; fi
b1_ledger_empty
b1_seed item-wt-1 wt1 "$(b1_at 500)" >/dev/null
rm -f "$SCRATCH_SEND_LOG.rerouted"
b1_tick wt-w1 500 "wrong-thread item item-wt-1;" >/dev/null
b1_tick wt-w2 531 "" >/dev/null
b1_tick wt-w3 532 "" >/dev/null
seq_end
if [ -n "$seq_failed" ]; then bad B1-wrong-thread "$seq_failed"; exit 1; fi
# Retry (B1-retry), own window: a first failure then a confirmed retry; a second failure with no third send.
if ! seq_begin b1rt; then bad B1-retry "$seq_failed"; exit 1; fi
b1_ledger_empty
b1_seed item-rt-1 rt1 "$(b1_at 540)" >/dev/null
b1_tick rt-1 540 "" >/dev/null
b1_tick rt-2 550 "drop-marker $coord_id item item-rt-1;" >/dev/null
b1_tick rt-3 571 "drop-marker $coord_id item item-rt-1;" >/dev/null
b1_tick rt-4 572 "" >/dev/null
b1_seed item-rt-2 rt2 "$(b1_at 580)" >/dev/null
b1_tick rt-5 580 "" >/dev/null
b1_tick rt-6 611 "drop-marker $coord_id item item-rt-2;" >/dev/null
b1_tick rt-7 642 "drop-marker $coord_id item item-rt-2;" >/dev/null
b1_tick rt-8 643 "" >/dev/null
seq_end
if [ -n "$seq_failed" ]; then bad B1-retry "$seq_failed"; exit 1; fi
# Main escalation with a targeted read fault (B1-faults), own window; its clock starts after the retry window's last tick.
# At 119 minutes the first Coordinator deliveries have been confirmed. Main is due at 120.
# Fail Main reads at 29 and 30 minutes after that send. The Coordinator must still confirm its own card while the Main retry is pending.
if ! seq_begin b1mr; then bad B1-faults "$seq_failed"; exit 1; fi
b1_ledger bf-esc
b1_tick bfe-1 700 "" >/dev/null
b1_tick bfe-2 819 "" >/dev/null
b1_tick bfe-3 820 "" >/dev/null
b1_tick bfe-4 849 "thread-gone $main_pub_id" >/dev/null
b1_tick bfe-5 850 "thread-gone $main_pub_id" >/dev/null
b1_tick bfe-6 851 "thread-gone $main_pub_id" >/dev/null
b1_tick bfe-7 852 "" >/dev/null
seq_end
if [ -n "$seq_failed" ]; then bad B1-faults "$seq_failed"; exit 1; fi
# Later groups use their own clocks after the B1 observations.
post_b1=$((bf_t0 + 870 * 60000))
# The restored state includes the earlier hold window.
if (( post_b1 <= w_base + 25 * 3600000 )); then post_b1=$((w_base + 25 * 3600000 + 60000)); fi
cat > "$work/b1-check.py" <<'PY'
import sys, json, os, subprocess
work, alerted_path, coord, main_pub, main_real, alias, t3bin, base, relay_path = sys.argv[1:10]
def text_of(path):
    try:
        with open(path, encoding="utf8") as f:
            return f.read()
    except OSError:
        return None
def rows(k):
    text = text_of(os.path.join(work, k + ".rows"))
    if text is None:
        return None
    out = []
    for line in text.splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                return None
    return out
def lines(k, suffix):
    text = text_of(os.path.join(work, k + "." + suffix)) or ""
    return [l.split() for l in text.splitlines() if l.strip()]
def settled(k):
    return (text_of(os.path.join(work, k + ".status")) or "").strip() == "completed"
def snap(k):
    text = text_of(os.path.join(work, k + ".alerted.json"))
    if text is None:
        return None
    try:
        return json.loads(text).get("deliveries") or []
    except (ValueError, AttributeError):
        return None
def st_at(k, marker):
    s = snap(k)
    if s is None:
        return "no-snapshot"
    hit = [d for d in s if d.get("marker") == marker]
    return hit[0].get("outcome", "?") if hit else "absent"
def rws(k, action, **kw):
    return [r for r in (rows(k) or []) if r.get("action") == action and all(r.get(a) == b for a, b in kw.items())]
def sent(k, kind="plan-repeat", attempt=None):
    return [r for r in rws(k, "watchdog-delivery", kind=kind, outcome="sent") if attempt is None or r.get("attempt") == attempt]
def srow(k, kind="plan-repeat", attempt=None):
    s = sent(k, kind, attempt)
    return s[0] if len(s) == 1 else None
def scan(k):
    s = rws(k, "watchdog-scan")
    return s[0] if len(s) == 1 else {}
def num(row, key):
    # The integer field, or None when it is absent or not an integer. A missing field is never read as zero.
    v = row.get(key) if isinstance(row, dict) else None
    return v if type(v) is int else None
def flagged(k, item):
    return ("plan-repeat " + item) in json.dumps(scan(k))
def dropped(k):
    total = 0
    for e in lines(k, "events"):
        if len(e) > 1 and e[0] == "drop-count" and e[1].startswith("dropped="):
            total += int(e[1][len("dropped="):] or 0)
    return total
def hit(k, kind, orig=None):
    return any(e[0] == kind and len(e) > 2 and e[1] == "hit" and (orig is None or e[2] == orig) for e in lines(k, "events"))
def chk(p, cond, msg):
    if not cond:
        p.append(msg)
def present(tid, marker):
    try:
        r = subprocess.run([t3bin, "thread", "show", "--messages", "800", "--json", tid, "--base-dir", base], capture_output=True, text=True, timeout=120)
        d = json.loads(r.stdout) if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("messages"), list):
        return None
    return any(marker in str(m.get("text", "")) for m in d["messages"] if isinstance(m, dict))
def capped(k):
    if text_of(os.path.join(work, k + ".sends")) is None:
        return False
    for s in lines(k, "sends"):
        t = text_of(s[0]) if s else None
        if t is None or len(t) > 8000:
            return False
    return True
def journal(k):
    try:
        show = json.loads(text_of(os.path.join(work, k + ".run.json")) or "{}")
        if show["run"]["status"] == "completed" and isinstance(show["steps"], list):
            return show
    except (ValueError, KeyError, TypeError):
        pass
    return {}
def runres(k):
    result = journal(k).get("run", {}).get("result")
    return result if isinstance(result, dict) else {}
def runout(k):
    return runres(k).get("outcome")
def no_triage_or_card(k):
    steps = journal(k).get("steps")
    blocked = {"semantic-triage", "notify-coordinator-card", "watchdog-alert", "handle-watchdog-choice"}
    return (bool(steps) and not any(s.get("name") in blocked for s in steps)
            and all(not os.path.exists(os.path.join(work, k + suffix)) for suffix in (".question.json", ".ack.json")))
def acknowledged(k):
    # The driver also requires a completed handle-watchdog-choice step and one alerted:ack row for this signal.
    try:
        ack = json.loads(text_of(os.path.join(work, k + ".ack.json")) or "{}")
        question = json.loads(text_of(os.path.join(work, k + ".question.json")) or "{}")
        return (ack["run"] == question["runId"] == journal(k)["run"]["runId"]
                and question["name"] == "watchdog-alert" and ack["signal_id"] == "watchdog-alert-" + k
                and runout(k) == "alerted:ack")
    except (ValueError, KeyError, TypeError):
        return False
def drow(k, marker):
    # The one saved delivery record with this marker after tick k, or {} when there is not exactly one.
    found_ = [d for d in (snap(k) or []) if d.get("marker") == marker]
    return found_[0] if len(found_) == 1 else {}
def captured(k, marker, dest, mapped=None):
    if not marker:
        return None
    texts = []
    for entry in lines(k, "sends"):
        if len(entry) == 3 and entry[1:] == [dest, dest if mapped is None else mapped]:
            text = text_of(entry[0])
            if text and text.endswith("[%s]" % marker):
                texts.append(text)
    return texts[0] if len(texts) == 1 else None
def norm(text, marker):
    return text.removesuffix("[%s]" % marker)
def chain(tag, t1, t2, t3, t4, item, fault):
    # One read-back fault chain (thread-gone or thread-state). At t1 the plan notice for item and its own watchdog-alert card each reach the Coordinator once.
    # Both stay pending at t2. At t3 both read-backs fail, and the failure rows, the scan counters and the retries are checked against the two markers sent at t1.
    # Each failed notice gets one attempt-2 retry with a fresh marker, the same text and the same items. The failed plan read opens one new first-attempt card, distinct from the card retry.
    # Everything is confirmed at t4 once the reads recover, with no further send.
    q = []
    for k in (t1, t3):
        chk(q, acknowledged(k), "%s: no acknowledged watchdog card on the completed run" % k)
    sent1 = rws(t1, "watchdog-delivery", outcome="sent")
    plan1 = [r for r in sent1 if r.get("kind") == "plan-repeat" and r.get("attempt") == 1]
    card1 = [r for r in sent1 if r.get("kind") == "watchdog-alert" and r.get("attempt") == 1]
    chk(q, len(sent1) == 2 and len(plan1) == 1 and len(card1) == 1, "%s1: want one plan notice and one card sent, got %d sends" % (tag, len(sent1)))
    pm = plan1[0].get("marker") if len(plan1) == 1 else None
    cm = card1[0].get("marker") if len(card1) == 1 else None
    exp = {m for m in (pm, cm) if m}
    chk(q, len(exp) == 2, "%s1: the plan notice and the card do not both have a marker" % tag)
    chk(q, all(r.get("destination") == coord for r in sent1), "%s1: a notice was not sent to the Coordinator" % tag)
    chk(q, len(plan1) == 1 and plan1[0].get("items") == [item] and plan1[0].get("anchor") == "anchor", "%s1: want the plan notice for %s with a known anchor" % (tag, item))
    chk(q, len(card1) == 1 and card1[0].get("anchor") == "anchor", "%s1: want the card with a known anchor" % tag)
    cap_p = captured(t1, pm, coord)
    cap_c = captured(t1, cm, coord)
    named = [ln.split(";", 1)[0] for ln in (cap_p or "").splitlines() if ln.startswith("- item ")]
    chk(q, named == ["- item %s" % item], "%s1: the captured plan notice does not name %s" % (tag, item))
    chk(q, cap_c is not None and "watchdog-alert" in cap_c, "%s1: the captured card does not carry the watchdog-alert title" % tag)
    chk(q, sum(1 for e in lines(t1, "events") if len(e) > 2 and e[0] == "send" and e[1] == "pass" and e[2] == coord) == 2, "%s1: send passes to the Coordinator are not 2" % tag)
    chk(q, st_at(t1, pm) == "pending" and st_at(t1, cm) == "pending", "%s1: the plan notice and the card are not both pending (%s, %s)" % (tag, st_at(t1, pm), st_at(t1, cm)))
    # t2: both still pending, nothing else pending, nothing sent.
    chk(q, hit(t2, fault, coord), "%s2: no %s hit on the read-back" % (tag, fault))
    pend2 = {d.get("marker") for d in (snap(t2) or []) if d.get("outcome") == "pending"}
    chk(q, pend2 == exp, "%s2: pending markers are %s, want exactly the two sent at %s" % (tag, sorted(str(m) for m in pend2), t1))
    for m, kind in ((pm, "plan-repeat"), (cm, "watchdog-alert")):
        d = drow(t2, m)
        chk(q, d.get("kind") == kind and d.get("dest") == coord and d.get("attempt") == 1 and d.get("outcome") == "pending", "%s2: the %s notice is not pending at the Coordinator on attempt 1" % (tag, kind))
    chk(q, not rws(t2, "watchdog-delivery", outcome="sent"), "%s2: a notice was sent while the reads were refused" % tag)
    # t3: the failure rows, the scan counters and the saved originals match the markers sent at t1.
    for k in (t2, t3):
        hits = [e for e in lines(k, "events") if e[:4] == [fault, "hit", coord, coord]]
        chk(q, len(hits) == 2, "%s: expected a failed read for each pending delivery" % k)
    fails = rws(t3, "watchdog-readback", outcome="readback-failed")
    chk(q, len(fails) == len(exp) and {r.get("marker") for r in fails} == exp, "%s3: readback-failed rows are %s, want exactly the two sent at %s" % (tag, sorted(str(r.get("marker")) for r in fails), t1))
    chk(q, all(r.get("destination") == coord and r.get("attempt") == 1 and r.get("kind") == ("plan-repeat" if r.get("marker") == pm else "watchdog-alert") for r in fails), "%s3: a failure row has the wrong kind, destination or attempt" % tag)
    s3 = scan(t3)
    chk(q, num(s3, "readbackFailures") == len(exp), "%s3: readbackFailures is %s, want %d" % (tag, s3.get("readbackFailures"), len(exp)))
    chk(q, num(s3, "cardReadbackFailures") == 1, "%s3: cardReadbackFailures is %s, want 1" % (tag, s3.get("cardReadbackFailures")))
    chk(q, num(s3, "cardNoticeFailures") == 1, "%s3: cardNoticeFailures is %s, want 1" % (tag, s3.get("cardNoticeFailures")))
    for m in (pm, cm):
        chk(q, drow(t3, m).get("outcome") == "readback-failed", "%s3: the saved original %s is not readback-failed" % (tag, m))
    # t3: one attempt-2 retry per failed notice, matched to its original by kind, items and text; the failed plan read opens one new card.
    retries = rws(t3, "watchdog-delivery", outcome="sent", attempt=2)
    rmarks = [r.get("marker") for r in retries]
    chk(q, len(retries) == len(exp) and all(r.get("destination") == coord for r in retries), "%s3: want one attempt-2 retry to the Coordinator for each failed notice, got %d" % (tag, len(retries)))
    chk(q, len(set(rmarks)) == len(rmarks) and None not in rmarks and not (set(rmarks) & exp), "%s3: a retry reused a marker" % tag)
    for m in (pm, cm):
        o = drow(t3, m)
        oc = captured(t1, m, coord)
        match = []
        for r in retries:
            rc = captured(t3, r.get("marker"), coord)
            if oc is not None and rc is not None and r.get("kind") == o.get("kind") and r.get("items") == o.get("items") and norm(rc, r.get("marker")) == norm(oc, m):
                match.append(r)
        chk(q, len(match) == 1, "%s3: the retry of the %s notice does not match its text, kind and items (%d matches)" % (tag, o.get("kind"), len(match)))
    news = rws(t3, "watchdog-delivery", outcome="sent", kind="watchdog-alert", attempt=1)
    chk(q, len(news) == 1 and news[0].get("destination") == coord and news[0].get("marker") not in exp and news[0].get("marker") not in rmarks, "%s3: want one new first-attempt card for the failed plan read, separate from the card retry" % tag)
    chk(q, len(rws(t3, "watchdog-delivery", outcome="sent")) == len(retries) + 1, "%s3: notices sent were not exactly the retries and the new card" % tag)
    # t4: after the reads recover, every retry and the new card are confirmed, and nothing else is sent.
    for r in retries + news:
        marker = r.get("marker")
        chk(q, bool(captured(t3, marker, coord)) and drow(t3, marker).get("outcome") == "pending", "%s3: missing capture or pending marker" % tag)
        proof = rws(t4, "watchdog-readback", outcome="confirmed", destination=coord, marker=marker, kind=r.get("kind"), attempt=r.get("attempt"))
        chk(q, len(proof) == 1 and drow(t4, marker).get("outcome") == "confirmed", "%s4: the %s notice %s was not confirmed after the reads recovered (%s)" % (tag, r.get("kind"), r.get("marker"), st_at(t4, r.get("marker"))))
    chk(q, not rws(t4, "watchdog-delivery", outcome="sent"), "%s4: a further send was made" % tag)
    return q
def bf():
    p = []
    for k in ["bf-t%d" % i for i in range(1, 16)] + ["bf-g%d" % i for i in range(1, 5)] + ["bf-s%d" % i for i in range(1, 5)] + ["bf-c1", "bf-c2", "bf-c3", "bf-m1", "bf-m2", "bf-m3"]:
        chk(p, rows(k) is not None and settled(k), "%s did not settle or was not captured" % k)
        chk(p, capped(k), "%s sent a notice over 8,000 characters" % k)
    # T1: the send to the Coordinator is refused. The notice is logged not-sent at once, counted, and the item stays flagged.
    chk(p, hit("bf-t1", "send-fail", coord), "T1: no send-fail hit on the Coordinator")
    chk(p, len(rws("bf-t1", "watchdog-delivery", kind="plan-repeat", outcome="not-sent")) == 1, "T1: want one not-sent notice")
    chk(p, (num(scan("bf-t1"), "notifyFailures") or 0) >= 1, "T1: notifyFailures is not counted")
    chk(p, flagged("bf-t1", "item-bf-1"), "T1: item-bf-1 is not still flagged")
    # T2 and T3: the pre-send anchor is unreadable, so the notice is unknown, never confirms, and fails at its deadline; one attempt-2 retry.
    m2r = srow("bf-t2")
    m2 = m2r.get("marker") if m2r else None
    chk(p, hit("bf-t2", "read-fail"), "T2: no read-fail hit")
    chk(p, m2r is not None and m2r.get("anchor") == "unknown", "T2: want one notice for item-bf-2 with an unknown anchor")
    chk(p, flagged("bf-t2", "item-bf-2"), "T2: item-bf-2 is not flagged")
    chk(p, st_at("bf-t3", m2) == "readback-failed", "T3: item-bf-2 notice not readback-failed at its deadline (%s)" % st_at("bf-t3", m2))
    chk(p, len(rws("bf-t3", "watchdog-readback", outcome="readback-failed", kind="plan-repeat", marker=m2)) == 1, "T3: want one readback-failed row for the item-bf-2 notice")
    r3 = srow("bf-t3", "plan-repeat", 2)
    chk(p, r3 is not None and r3.get("destination") == coord, "T3: want one attempt-2 retry to the Coordinator")
    chk(p, (num(scan("bf-t3"), "readbackFailures") or 0) >= 1, "T3: readbackFailures below 1")
    chk(p, flagged("bf-t3", "item-bf-2"), "T3: the readback failure cleared item-bf-2")
    m3r = r3.get("marker") if r3 else None
    # T4 to T7: a truncated read-back. Pending before 30 minutes, readback-failed at the deadline, the anchor omitted, every window full through 800, one retry, confirmed on a clean read.
    s4 = srow("bf-t4")
    m4 = s4.get("marker") if s4 else None
    chk(p, s4 is not None and s4.get("anchor") == "anchor", "T4: want one notice for item-bf-3 with a known anchor")
    chk(p, st_at("bf-t5", m4) == "pending", "T5: item-bf-3 notice not pending before 30 minutes (%s)" % st_at("bf-t5", m4))
    chk(p, hit("bf-t5", "read-truncate"), "T5: no read-truncate hit on the readback")
    chk(p, st_at("bf-t6", m4) == "readback-failed", "T6: item-bf-3 notice not readback-failed at its deadline (%s)" % st_at("bf-t6", m4))
    chk(p, len(rws("bf-t6", "watchdog-readback", outcome="readback-failed", kind="plan-repeat", marker=m4)) == 1, "T6: no readback-failed row for item-bf-3")
    r6 = srow("bf-t6", "plan-repeat", 2)
    chk(p, r6 is not None and r6.get("destination") == coord, "T6: want one attempt-2 retry for item-bf-3 to the Coordinator")
    m6 = r6.get("marker") if r6 else None
    wins = [e for e in lines("bf-t6", "events") if e[0] == "truncate-window"]
    ns = sorted(int(e[1][2:]) for e in wins if len(e) > 1 and e[1].startswith("n="))
    chk(p, ns == [50, 100, 200, 400, 800], "T6: readback windows were %s, want 50 100 200 400 800" % ns)
    chk(p, len(wins) == 5 and all("marker=yes" in e for e in wins), "T6: a window omitted the marker or was not read")
    anchor = [(d.get("anchorSha"), d.get("anchorRunId") or "-") for d in (snap("bf-t4") or []) if d.get("marker") == m4]
    omitted = [tuple(e[1:]) for e in lines("bf-t6", "events") if e[0] == "truncate-omit"]
    chk(p, len(anchor) == 1 and bool(anchor[0][0]) and omitted == anchor * 5, "T6: the known anchor was not omitted in all five truncated reads")
    chk(p, all(("returned=" + e[1][2:]) in e for e in wins if len(e) > 1 and e[1].startswith("n=")), "T6: a truncated read did not return its full size")
    chk(p, st_at("bf-t6", m3r) == "readback-failed", "T6: the item-bf-2 retry was not closed at its deadline")
    chk(p, st_at("bf-t7", m6) == "confirmed", "T7: the item-bf-3 retry was not confirmed on a clean read (%s)" % st_at("bf-t7", m6))
    # T8 to T10: malformed read-backs. Unknown anchor, readback-failed at the deadline, one retry, closed with no third send.
    s8 = srow("bf-t8")
    m8 = s8.get("marker") if s8 else None
    chk(p, s8 is not None and s8.get("anchor") == "unknown", "T8: item-bf-4 notice does not have an unknown anchor")
    chk(p, hit("bf-t8", "read-garbage"), "T8: no read-garbage hit on the pre-send read")
    chk(p, st_at("bf-t9", m8) == "readback-failed", "T9: item-bf-4 notice not readback-failed at its deadline (%s)" % st_at("bf-t9", m8))
    chk(p, hit("bf-t9", "read-garbage"), "T9: no read-garbage hit on the readback")
    r9 = srow("bf-t9", "plan-repeat", 2)
    m9 = r9.get("marker") if r9 else None
    chk(p, r9 is not None and r9.get("destination") == coord, "T9: want one attempt-2 retry for item-bf-4 to the Coordinator")
    chk(p, st_at("bf-t10", m9) == "readback-failed", "T10: item-bf-4 retry not closed at its deadline (%s)" % st_at("bf-t10", m9))
    chk(p, not sent("bf-t10"), "T10: a third send was made for item-bf-4")
    # T11 to T13: the pre-send read refused. The anchor is unknown and the notice never confirms; the retry reads its anchor cleanly and is confirmed.
    s11 = srow("bf-t11")
    m11 = s11.get("marker") if s11 else None
    chk(p, s11 is not None and s11.get("anchor") == "unknown", "T11: item-bf-5 notice does not have an unknown anchor")
    chk(p, hit("bf-t11", "pre-send-read-fail"), "T11: no pre-send-read-fail hit")
    chk(p, st_at("bf-t12", m11) == "readback-failed", "T12: unknown-anchor notice did not fail at its deadline (%s)" % st_at("bf-t12", m11))
    r12 = srow("bf-t12", "plan-repeat", 2)
    m12 = r12.get("marker") if r12 else None
    chk(p, r12 is not None and r12.get("anchor") == "anchor", "T12: the retry did not read a known anchor")
    chk(p, st_at("bf-t13", m12) == "confirmed", "T13: the item-bf-5 retry was not confirmed (%s)" % st_at("bf-t13", m12))
    # T14 and T15: the corrected-ID control. A constructed alias is refused with a suggestion of the real Coordinator id.
    chk(p, hit("bf-t14", "alias-suggest", alias), "T14: no alias-suggest hit on the constructed alias")
    chk(p, not os.path.exists(relay_path), "T14: a coordinator relay thread file exists in scratch, so a send could bypass the alias control")
    chk(p, any(e[0] == "read" and e[1] == "pass" and len(e) > 4 and e[2] == coord and e[3] == coord and e[4] == "1" for e in lines("bf-t14", "events")), "T14: the pre-send anchor was not read at the suggested thread")
    sends14 = lines("bf-t14", "sends")
    chk(p, not any(len(s) > 2 and s[1] == alias for s in sends14), "T14: a send reached the alias")
    s14 = srow("bf-t14")
    m14 = s14.get("marker") if s14 else None
    chk(p, s14 is not None and s14.get("destination") == coord and s14.get("anchor") == "anchor" and s14.get("route") == "direct" and s14.get("attempt") == 1 and s14.get("items") == ["item-bf-6"], "T14: the saved destination is not the suggested thread with a known anchor")
    chk(p, len(sent("bf-t14")) == 1, "T14: more than one notice was sent")
    # Each send to the suggested thread is matched by its own marker. One copy of the plan-repeat notice names item-bf-6. A watchdog card opened in this tick is a separate send to the same thread, accounted for on its own.
    to_coord = [t for t in (text_of(s[0]) or "" for s in sends14 if len(s) > 2 and s[1] == coord)]
    pr_text = [t for t in to_coord if m14 and ("[%s]" % m14) in t]
    chk(p, len(pr_text) == 1 and [line.split(";", 1)[0] for line in pr_text[0].splitlines() if line.startswith("- item ")] == ["- item item-bf-6"], "T14: the suggested thread did not receive exactly one plan-repeat notice naming item-bf-6 (%d copies)" % len(pr_text))
    cards14 = sent("bf-t14", "watchdog-alert")
    card_copies = [t for t in to_coord if any(c.get("marker") and ("[%s]" % c.get("marker")) in t for c in cards14)]
    chk(p, len(card_copies) == len(cards14) == 1 and cards14[0].get("attempt") == 1 and cards14[0].get("route") == "direct", "T14: %d card send(s) recorded, %d captured at the suggested thread" % (len(cards14), len(card_copies)))
    chk(p, len(to_coord) == 1 + len(cards14), "T14: %d sends reached the suggested thread, want the notice and its own card(s) only" % len(to_coord))
    # Every send to the suggested thread follows its own one-message read of that thread (the workflow's pre-send anchor read).
    reads_owed = 0; unpaired = 0; expanded = False
    for e in lines("bf-t14", "events"):
        if len(e) > 4 and e[0] == "read" and e[1] == "pass" and e[2] == coord and e[3] == coord and e[4] == "1":
            reads_owed += 1
            expanded = False
        elif reads_owed and len(e) > 4 and e[:4] == ["read", "pass", coord, coord] and int(e[4]) > 1:
            expanded = True
        elif len(e) > 2 and e[0] == "send" and e[1] == "pass" and e[2] == coord:
            if reads_owed == 0 or not expanded: unpaired += 1
            else: reads_owed -= 1
    chk(p, unpaired == 0 and len(to_coord) >= 1, "T14: a send to the suggested thread lacked the initial read or the expanded history for a streaming reply")
    chk(p, st_at("bf-t15", m14) == "confirmed", "T15: the alias notice was not confirmed on the suggested thread (%s)" % st_at("bf-t15", m14))
    chk(p, not sent("bf-t15"), "T15: a second delivery was made past 30 minutes")
    # The watchdog card itself: one card, read back in its own tick, its failure counted, one bounded retry, and the scan outcome.
    cards1 = sent("bf-c1", "watchdog-alert")
    chk(p, len(cards1) == 1, "C1: want one watchdog card")
    mc1 = cards1[0].get("marker") if len(cards1) == 1 else None
    chk(p, hit("bf-c2", "drop-marker"), "C2: no drop-marker hit")
    chk(p, len(rws("bf-c2", "watchdog-readback", outcome="readback-failed", kind="watchdog-alert", marker=mc1)) == 1, "C2: the card was not readback-failed at its deadline")
    sc2 = scan("bf-c2")
    chk(p, num(sc2, "readbackFailures") == 1, "C2: readbackFailures is not 1 (%s)" % sc2.get("readbackFailures"))
    chk(p, num(sc2, "cardReadbackFailures") == 1, "C2: cardReadbackFailures is not 1 (%s)" % sc2.get("cardReadbackFailures"))
    chk(p, sc2.get("outcome") == "receipt-unconfirmed", "C2: the scan outcome is %s, want receipt-unconfirmed" % sc2.get("outcome"))
    chk(p, num(sc2, "candidateCount") == 0, "C2: the card tick had other candidates, or candidateCount is missing")
    cr2 = sent("bf-c2", "watchdog-alert", 2)
    chk(p, len(cr2) == 1 and cr2[0].get("destination") == coord, "C2: want one attempt-2 card retry to the Coordinator")
    chk(p, len(cr2) == 1 and cr2[0].get("anchor") == "anchor", "C2: the retry did not capture a real message boundary")
    chk(p, not sent("bf-c2", "watchdog-alert", 1), "C2: a second card was opened")
    # The failed card tick sends no first attempt, asks no choice, and skips triage.
    chk(p, not rws("bf-c2", "watchdog-delivery", outcome="sent", attempt=1), "C2: a first attempt was sent on the failed card tick")
    chk(p, no_triage_or_card("bf-c2"), "C2: a choice was asked on the failed card tick")
    chk(p, num(runres("bf-c2"), "candidateCount") == 0 and runres("bf-c2").get("triage") == "skipped", "C2: triage did not skip (triage %s)" % runres("bf-c2").get("triage"))
    mc2 = cr2[0].get("marker") if len(cr2) == 1 else None
    chk(p, st_at("bf-c3", mc2) == "confirmed", "C3: the card retry was not confirmed (%s)" % st_at("bf-c3", mc2))
    chk(p, not sent("bf-c3", "watchdog-alert"), "C3: another card was sent")
    # The due Main escalation with its send refused.
    cm1 = sent("bf-m1", "watchdog-alert")
    chk(p, len(cm1) == 1, "M1: want one card for the ledger item")
    mm1 = cm1[0].get("marker") if len(cm1) == 1 else None
    chk(p, hit("bf-m2", "send-fail", main_pub), "M2: no send-fail hit on Main")
    chk(p, all(e[2] == main_pub for e in lines("bf-m2", "events") if e[0] == "send-fail" and len(e) > 2), "M2: a send-fail reached a thread other than Main")
    chk(p, len(rws("bf-m2", "watchdog-delivery", kind="main-escalation", outcome="not-sent")) == 1, "M2: want one not-sent Main escalation")
    sm2 = scan("bf-m2")
    chk(p, num(sm2, "notifyFailures") == 1, "M2: notifyFailures is not 1 on the same tick (%s)" % sm2.get("notifyFailures"))
    chk(p, sm2.get("outcome") == "notice-unsent", "M2: the scan outcome is %s, want notice-unsent" % sm2.get("outcome"))
    chk(p, num(sm2, "candidateCount") == 0, "M2: the tick had candidates, or candidateCount is missing")
    chk(p, not sent("bf-m2", "watchdog-alert"), "M2: a card was opened for the failed send")
    chk(p, st_at("bf-m2", mm1) == "confirmed", "M2: the M1 card was not confirmed on its readback (%s)" % st_at("bf-m2", mm1))
    chk(p, num(sm2, "readbackFailures") == 0, "M2: a readback failed on a tick with no read fault")
    open_esc = [d for d in (snap("bf-m2") or []) if d.get("kind") == "main-escalation" and d.get("outcome") == "not-sent"]
    chk(p, len(open_esc) == 1, "M2: the failed escalation is not persisted as an open item")
    # The one delivery row of the tick is the failed Main escalation, and it matches the saved open item. No notice was sent, no choice was asked, and triage was skipped.
    mrow = rws("bf-m2", "watchdog-delivery", kind="main-escalation", outcome="not-sent")
    open_row = open_esc[0] if len(open_esc) == 1 else {}
    chk(p, len(mrow) == 1 and bool(open_row) and mrow[0].get("attempt") == 1 and mrow[0].get("destination") == main_pub and open_row.get("attempt") == 1 and open_row.get("dest") == main_pub
        and "ledger:bf-main" in (mrow[0].get("items") or []) and mrow[0].get("items") == open_row.get("items")
        and bool(mrow[0].get("marker")) and mrow[0].get("marker") == open_row.get("marker"), "M2: the failed Main escalation in delivery does not match the saved open item")
    chk(p, len(mrow) == 1 and mrow[0].get("items") == ["ledger:bf-main"], "M2: the due list is %s, want exactly ledger:bf-main" % (mrow[0].get("items") if len(mrow) == 1 else mrow))
    chk(p, not rws("bf-m2", "watchdog-delivery", outcome="sent"), "M2: a notice was sent on the failed Main tick")
    chk(p, no_triage_or_card("bf-m2"), "M2: a choice was asked on the failed Main tick")
    chk(p, num(runres("bf-m2"), "candidateCount") == 0 and runres("bf-m2").get("triage") == "skipped", "M2: triage did not skip (triage %s)" % runres("bf-m2").get("triage"))
    chk(p, not sent("bf-m3", "main-escalation"), "M3: a Main escalation was sent on the following tick")
    chk(p, num(scan("bf-m3"), "notifyFailures") == 0, "M3: a notice failed on the following tick, or notifyFailures is missing")
    # Thread-gone and thread-state (read-back only): refused reads and reads with no messages never confirm. Each chain's plan notice and card fail at the deadline and are retried once.
    p += chain("G", "bf-g1", "bf-g2", "bf-g3", "bf-g4", "item-bf-7", "read-gone")
    p += chain("S", "bf-s1", "bf-s2", "bf-s3", "bf-s4", "item-bf-8", "read-state")
    # Final outcomes from the run's own result (KEY.run.json), not only the scan row. The drop-marker must have removed at least one message.
    chk(p, runout("bf-c2") == "receipt-unconfirmed", "C2: the run's final outcome is %s, want receipt-unconfirmed" % runout("bf-c2"))
    chk(p, runout("bf-m2") == "notice-unsent", "M2: the run's final outcome is %s, want notice-unsent" % runout("bf-m2"))
    chk(p, dropped("bf-c2") >= 1, "C2: the drop-marker removed no message")
    # Unrelated calls reached the real server: every tick that sent a notice logged a pass-through send.
    for k in ["bf-t%d" % i for i in range(1, 16)] + ["bf-g%d" % i for i in range(1, 5)] + ["bf-s%d" % i for i in range(1, 5)] + ["bf-c1", "bf-c2", "bf-c3", "bf-m1", "bf-m2", "bf-m3"]:
        if rws(k, "watchdog-delivery", outcome="sent"):
            chk(p, any(e[0] == "send" and e[1] == "pass" for e in lines(k, "events")), "%s sent a notice with no pass-through send logged" % k)
    return p
def wt():
    p = []
    for k in ("wt-w1", "wt-w2", "wt-w3"):
        status = (text_of(os.path.join(work, k + ".status")) or "missing").strip()
        chk(p, rows(k) is not None and settled(k), "%s did not settle or was not captured (%s)" % (k, status))
        chk(p, capped(k), "%s sent a notice over 8,000 characters" % k)
    s1 = srow("wt-w1")
    mw = s1.get("marker") if s1 else None
    chk(p, s1 is not None and s1.get("destination") == coord, "W1: the notice was not saved against the Coordinator")
    chk(p, any(e[0] == "wrong-thread" and len(e) > 3 and e[1] == "hit" and e[2] == coord and e[3] == main_real for e in lines("wt-w1", "events")), "W1: no wrong-thread hit that routed the Coordinator send to Main")
    chk(p, any(len(s) > 2 and s[1] == coord and s[2] == main_real for s in lines("wt-w1", "sends")), "W1: the send log does not show the reroute")
    chk(p, mw is not None and present(main_real, mw) is True, "W1: the rerouted notice is not in scratch Main")
    chk(p, mw is not None and present(coord, mw) is False, "W1: the rerouted notice is also in the Coordinator")
    chk(p, st_at("wt-w2", mw) == "readback-failed", "W2: the rerouted notice was not readback-failed at its deadline (%s)" % st_at("wt-w2", mw))
    rb = rws("wt-w2", "watchdog-readback", outcome="readback-failed", marker=mw)
    chk(p, len(rb) == 1 and rb[0].get("destination") == coord, "W2: the readback failure does not name the saved Coordinator")
    chk(p, not rws("wt-w2", "watchdog-readback", outcome="confirmed", marker=mw), "W2: the rerouted notice was confirmed")
    r2 = srow("wt-w2", "plan-repeat", 2)
    chk(p, r2 is not None and r2.get("destination") == coord, "W2: want one attempt-2 retry to the saved Coordinator")
    mwr = r2.get("marker") if r2 else None
    chk(p, st_at("wt-w3", mwr) == "confirmed", "W3: the retry was not confirmed in the Coordinator (%s)" % st_at("wt-w3", mwr))
    chk(p, not sent("wt-w3"), "W3: a further send was made")
    return p
def rt():
    p = []
    for k in ["rt-%d" % i for i in range(1, 9)]:
        chk(p, rows(k) is not None and settled(k), "%s did not settle or was not captured" % k)
    s1 = srow("rt-1")
    m1 = s1.get("marker") if s1 else None
    chk(p, s1 is not None and s1.get("destination") == coord, "R1: want one notice for item-rt-1 to the Coordinator")
    chk(p, st_at("rt-2", m1) == "pending", "R2: item-rt-1 notice not pending before 30 minutes (%s)" % st_at("rt-2", m1))
    chk(p, hit("rt-2", "drop-marker"), "R2: no drop-marker hit")
    chk(p, st_at("rt-3", m1) == "readback-failed", "R3: item-rt-1 notice not readback-failed at its deadline (%s)" % st_at("rt-3", m1))
    chk(p, len(rws("rt-3", "watchdog-readback", outcome="readback-failed", kind="plan-repeat", marker=m1)) == 1, "R3: want one readback-failed row for item-rt-1")
    r3 = srow("rt-3", "plan-repeat", 2)
    chk(p, r3 is not None and r3.get("destination") == coord, "R3: want one attempt-2 retry to the Coordinator")
    chk(p, not sent("rt-3", "plan-repeat", 1), "R3: a first-attempt notice was sent again")
    chk(p, flagged("rt-3", "item-rt-1"), "R3: the readback failure cleared item-rt-1")
    m1r = r3.get("marker") if r3 else None
    chk(p, st_at("rt-4", m1r) == "confirmed", "R4: the retry was not confirmed in the Coordinator (%s)" % st_at("rt-4", m1r))
    chk(p, not sent("rt-4"), "R4: a send was made after the retry was confirmed")
    s5 = srow("rt-5")
    m2 = s5.get("marker") if s5 else None
    chk(p, s5 is not None and s5.get("destination") == coord, "R5: want one notice for item-rt-2 to the Coordinator")
    chk(p, st_at("rt-6", m2) == "readback-failed", "R6: item-rt-2 notice not readback-failed at its deadline (%s)" % st_at("rt-6", m2))
    r6 = srow("rt-6", "plan-repeat", 2)
    chk(p, r6 is not None and r6.get("destination") == coord, "R6: want one attempt-2 retry to the Coordinator")
    m2r = r6.get("marker") if r6 else None
    chk(p, st_at("rt-7", m2r) == "readback-failed", "R7: the retry was not readback-failed at its second deadline (%s)" % st_at("rt-7", m2r))
    chk(p, len(rws("rt-7", "watchdog-readback", outcome="readback-failed", marker=m2r)) == 1, "R7: no readback-failed row for the second failure")
    chk(p, not sent("rt-7"), "R7: a third send was made")
    chk(p, num(scan("rt-7"), "readbackFailures") == 1, "R7: readbackFailures is not 1 on the second failure")
    chk(p, flagged("rt-7", "item-rt-2"), "R7: item-rt-2 was cleared by a failed receipt")
    chk(p, not sent("rt-8"), "R8: a send was made on the following tick")
    chk(p, st_at("rt-8", m2r) == "readback-failed", "R8: the closed retry was reopened (%s)" % st_at("rt-8", m2r))
    chk(p, flagged("rt-8", "item-rt-2"), "R8: item-rt-2 is not still flagged")
    chk(p, dropped("rt-2") >= 1, "R2: the drop-marker removed no message")
    chk(p, dropped("rt-3") >= 1, "R3: the drop-marker removed no message")
    return p
def hits_of(k, kind, orig, mapped_id):
    return [e for e in lines(k, "events") if len(e) > 3 and e[0] == kind and e[1] == "hit" and e[2] == orig and e[3] == mapped_id]
def passed_to(k, orig, mapped_id):
    return any(len(e) > 3 and e[0] == "send" and e[1] == "pass" and e[2] == orig and e[3] == mapped_id for e in lines(k, "events"))
def mr():
    # The Main escalation window covers both sides of the send and read-back deadlines.
    p = []
    t1, t2, t3, t4, t5, t6, t7 = ["bfe-%d" % i for i in range(1, 8)]
    item = "ledger:bf-esc"
    head = "Watchdog escalation: flags unresolved for two hours or more: %s (liveness). The Coordinator was told when each was first flagged." % item
    for k in (t1, t2, t3, t4, t5, t6, t7):
        chk(p, rows(k) is not None and settled(k), "%s did not settle or was not captured" % k)
        chk(p, capped(k), "%s sent a notice over 8,000 characters" % k)
    # t1, t2: flagged on its first scan. One card reaches the Coordinator, its run is acknowledged, and it is confirmed on the next clean read with nothing sent.
    first = srow(t1, "liveness", 1) or {}
    live_marker = first.get("marker")
    chk(p, first.get("items") == [item] and first.get("destination") == coord and bool(captured(t1, live_marker, coord)), "MR1: missing Coordinator liveness notice for the ledger item")
    chk(p, st_at(t2, live_marker) == "confirmed", "MR2: liveness notice not confirmed")
    cards1 = sent(t1, "watchdog-alert")
    chk(p, len(cards1) == 1 and cards1[0].get("destination") == coord, "MR1: want one watchdog card to the Coordinator for %s" % item)
    chk(p, acknowledged(t1), "MR1: the card has no acknowledged run")
    mA = cards1[0].get("marker") if len(cards1) == 1 else None
    chk(p, st_at(t2, mA) == "confirmed", "MR2: the card was not confirmed on a clean read (%s)" % st_at(t2, mA))
    chk(p, not rws(t2, "watchdog-delivery", outcome="sent"), "MR2: a notice was sent on the clean tick")
    # t3: due two hours after the flag. The only send is one Main escalation for this item alone, to the Main id; the send log shows it run on the scratch Main thread.
    sent3 = rws(t3, "watchdog-delivery", outcome="sent")
    chk(p, len(sent3) == 1 and sent3[0].get("kind") == "main-escalation" and sent3[0].get("attempt") == 1, "MR3: want one Main escalation (attempt 1) as the only send at two hours")
    e3 = sent3[0] if len(sent3) == 1 else {}
    m3 = e3.get("marker")
    chk(p, e3.get("destination") == main_pub and e3.get("items") == [item], "MR3: the escalation is not for %s alone, sent to the Main id (%s, %s)" % (item, e3.get("destination"), e3.get("items")))
    chk(p, drow(t3, m3).get("dest") == main_pub and drow(t3, m3).get("outcome") == "pending", "MR3: the saved Main record is not pending at the Main id")
    text3 = captured(t3, m3, main_pub, main_real)
    chk(p, text3 is not None and text3.startswith(head), "MR3: the escalation text does not name only %s" % item)
    chk(p, passed_to(t3, main_pub, main_real), "MR3: no pass-through send from the Main id to the scratch Main thread")
    # t4: one tick before the deadline, Main's read-backs refused: still pending, nothing sent, no card or triage.
    chk(p, len(hits_of(t4, "read-gone", main_pub, main_real)) == 1, "MR4: want one refused read-back of the Main id")
    chk(p, st_at(t4, m3) == "pending", "MR4: the Main escalation was not pending before its deadline (%s)" % st_at(t4, m3))
    chk(p, not rws(t4, "watchdog-delivery", outcome="sent"), "MR4: a notice was sent before the deadline")
    chk(p, num(scan(t4), "readbackFailures") == 0, "MR4: a read-back failed before the deadline")
    chk(p, num(runres(t4), "candidateCount") == 0 and runres(t4).get("triage") == "skipped" and no_triage_or_card(t4), "MR4: a card or triage ran on a tick that only waits")
    # t5: the deadline, Main still refused. One failed read-back of the escalation, the counts, one attempt-2 retry to Main, and one new first-attempt card to the Coordinator for the failed read-back, acknowledged.
    chk(p, len(hits_of(t5, "read-gone", main_pub, main_real)) == 1, "MR5: want one refused read-back of the Main id")
    rb5 = rws(t5, "watchdog-readback", outcome="readback-failed")
    chk(p, len(rb5) == 1 and rb5[0].get("marker") == m3 and rb5[0].get("destination") == main_pub and rb5[0].get("kind") == "main-escalation" and rb5[0].get("attempt") == 1 and rb5[0].get("items") == [item], "MR5: want exactly one readback-failed row for the escalation, at the Main id and for %s" % item)
    chk(p, drow(t5, m3).get("outcome") == "readback-failed", "MR5: the saved Main record is not readback-failed")
    s5 = scan(t5)
    chk(p, num(s5, "readbackFailures") == 1 and num(s5, "cardReadbackFailures") == 0 and num(s5, "cardNoticeFailures") == 0, "MR5: counts are readbackFailures %s, cardReadbackFailures %s, cardNoticeFailures %s; want 1, 0, 0" % (s5.get("readbackFailures"), s5.get("cardReadbackFailures"), s5.get("cardNoticeFailures")))
    retry5 = sent(t5, "main-escalation", 2)
    chk(p, len(retry5) == 1 and retry5[0].get("destination") == main_pub and retry5[0].get("items") == [item], "MR5: want one attempt-2 retry for %s to the Main id" % item)
    mR = retry5[0].get("marker") if len(retry5) == 1 else None
    chk(p, bool(mR) and mR != m3, "MR5: retry did not have a fresh marker")
    chk(p, num(s5, "candidateCount") == 1 and num(runres(t5), "candidateCount") == 1, "MR5: expected only the failed Main read as a candidate")
    textR = captured(t5, mR, main_pub, main_real)
    chk(p, text3 is not None and textR is not None and norm(textR, mR) == norm(text3, m3), "MR5: the retry text is not the first escalation's text")
    chk(p, passed_to(t5, main_pub, main_real), "MR5: the retry was not passed to the scratch Main thread")
    chk(p, drow(t5, mR).get("attempt") == 2 and drow(t5, mR).get("dest") == main_pub and drow(t5, mR).get("outcome") == "pending", "MR5: the saved retry is not pending on attempt 2 at the Main id")
    card5 = sent(t5, "watchdog-alert", 1)
    chk(p, len(card5) == 1 and card5[0].get("destination") == coord, "MR5: want one new first-attempt card to the Coordinator for the failed Main read-back")
    chk(p, acknowledged(t5), "MR5: the card for the failed Main read-back has no acknowledged run")
    mC = card5[0].get("marker") if len(card5) == 1 else None
    chk(p, bool(captured(t5, mC, coord)) and drow(t5, mC).get("outcome") == "pending", "MR5: the Coordinator card was not delivered and saved pending")
    chk(p, len(rws(t5, "watchdog-delivery", outcome="sent")) == 2, "MR5: sends on the deadline tick are not exactly the retry and the card")
    # t6: Main still refused. The Coordinator card is confirmed on this read while Main is faulted; the retry is still pending and nothing is sent.
    chk(p, len(hits_of(t6, "read-gone", main_pub, main_real)) == 1, "MR6: want one refused read-back of the Main id (the retry)")
    chk(p, st_at(t6, mC) == "confirmed", "MR6: the Coordinator card was not confirmed while Main was faulted (%s)" % st_at(t6, mC))
    chk(p, len(rws(t6, "watchdog-readback", outcome="confirmed", destination=coord, marker=mC)) == 1, "MR6: no confirmed read-back row for the Coordinator card")
    chk(p, st_at(t6, mR) == "pending", "MR6: the Main retry was not pending while Main was faulted (%s)" % st_at(t6, mR))
    chk(p, not rws(t6, "watchdog-delivery", outcome="sent"), "MR6: a notice was sent while Main was faulted")
    chk(p, num(scan(t6), "readbackFailures") == 0, "MR6: a read-back failed before the retry's deadline")
    # t7: the first clean read. The retry is confirmed in Main, and nothing is sent.
    chk(p, len(hits_of(t7, "read-gone", main_pub, main_real)) == 0, "MR7: a Main read was refused on the clean tick")
    chk(p, st_at(t7, mR) == "confirmed", "MR7: the Main retry was not confirmed on the next clean read (%s)" % st_at(t7, mR))
    chk(p, len(rws(t7, "watchdog-readback", outcome="confirmed", destination=main_pub, marker=mR, attempt=2)) == 1, "MR7: no confirmed read-back row for the Main retry")
    chk(p, not rws(t7, "watchdog-delivery", outcome="sent"), "MR7: a third send was made")
    chk(p, num(scan(t7), "readbackFailures") == 0, "MR7: a read-back failed on the clean tick")
    chk(p, num(runres(t7), "candidateCount") == 0 and no_triage_or_card(t7), "MR7: a card or triage ran on the clean tick")
    # Across the window: exactly two Main escalations, attempt 1 then attempt 2.
    mains = [r for k in (t1, t2, t3, t4, t5, t6, t7) for r in rws(k, "watchdog-delivery", kind="main-escalation")]
    chk(p, [r.get("attempt") for r in mains] == [1, 2], "MR: Main escalations sent were attempts %s, want 1 then 2 only" % [r.get("attempt") for r in mains])
    # Real receipts, read without the shim: the escalation and the retry are in scratch Main, the card is in the Coordinator, and the escalation is not.
    chk(p, m3 is not None and present(main_real, m3) is True, "MR: the first Main escalation is not in the scratch Main thread (real read)")
    chk(p, mR is not None and present(main_real, mR) is True, "MR: the Main retry is not in the scratch Main thread (real read)")
    chk(p, mC is not None and present(coord, mC) is True, "MR: the Coordinator card is not in the Coordinator thread (real read)")
    chk(p, m3 is not None and present(coord, m3) is False, "MR: the Main escalation is also in the Coordinator thread")
    return p
groups = [("B1-faults", bf() + mr()), ("B1-wrong-thread", wt()), ("B1-retry", rt())]
for name, probs in groups:
    print("%s|%s" % (name, "ok" if not probs else "; ".join(probs)))
PY
b1_v=$(python3 -I "$work/b1-check.py" "$work" "$alerted_json" "$coord_id" "$main_pub_id" "$main_real" "$alias_id" "$t3bin" "$T3CODE_HOME" "$XDG_STATE_HOME/agent-ops/coordinator-relay-thread-id" 2>&1)
b1_bf=$(printf '%s\n' "$b1_v" | sed -n 's/^B1-faults|//p')
b1_wt=$(printf '%s\n' "$b1_v" | sed -n 's/^B1-wrong-thread|//p')
b1_rt=$(printf '%s\n' "$b1_v" | sed -n 's/^B1-retry|//p')
if [ -n "$alias_env" ]; then b1_bf="${b1_bf:+$b1_bf; }$alias_env"; fi
if [ "$b1_bf" = ok ]; then ok B1-faults; else bad B1-faults "${b1_bf:-no verdict from the checker}"; fi
if [ "$b1_wt" = ok ]; then ok B1-wrong-thread; else bad B1-wrong-thread "${b1_wt:-no verdict from the checker}"; fi
if [ "$b1_rt" = ok ]; then ok B1-retry; else bad B1-retry "${b1_rt:-no verdict from the checker}"; fi
# ---- false-alert (Trust 2.2a, D1 measure). Four isolated sequences. Each sets the state aside (seq_begin), runs real scan ticks on a past clock, checks each tick right after it runs, and puts the state back (seq_end).
# Constructed rows (labelled constructed, #1570): change rows, agent-check rows, gate records, canned thread state and one obl stub. Each row is written before the first tick that may read it, and no row is later than its tick.
# dl-complete: day D is the complete control. Its warm-up is D-1 23:50, and ticks are at most five hours and ten minutes apart through D+2 00:20. Checks: the D-1 row once, at its second midnight; the D row once, complete, with exact counts; the cohort per item (+10 h, exactly +24 h, +24 h 1 s, +25 h, unrelated progress, a re-flag after clearing); the gate and liveness false alerts.
# dl-gap: day D2 with a 39-hour 10-minute gap before its second midnight. Checks both incomplete reasons on the tick that reads after the gap.
# fa-repeat: a gate first seen before its alert gives one row, once. A later-only gate, a card, a paused run and a mismatched run id give none.
# fa-liveness: activity logged inside the stall window before the alert gives one row. Activity logged after the alert gives none.
# These false-alert and liveness false-alert rows are the watchdog's own detections (machine counts), not an owner's verdict.
# Not built: the park false alert. No park record can be written (gate-park refuses --until, --on and --why), so no park is fabricated here. Ledger parks are checked in L6-L9.
cat > "$work/fa-seed.py" <<'PY'
import datetime as dt
import json
import sys

seq, idx_s, base_s, off_s, log, gates_path, agent_path, canned_path = sys.argv[1:9]
idx, base, off = int(idx_s), int(base_s), int(off_s)
H, DAY = 3600, 86400


def hm(day, h, m=0, s=0):
    return day * DAY + h * H + m * 60 + s


def iso(sec):
    ms = base + sec * 1000
    return dt.datetime.fromtimestamp(ms // 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (ms % 1000)


def fail(run, item, end):
    # A failed run: a checked preparation one minute before its plan-failed end.
    return [(end - 60, run, item, "prepare-worktree", "checked"), (end, run, item, "end", "plan-failed")]


def fails(names, end1, end2):
    out = []
    for n in names:
        out += fail(n + "-1", "item-" + n, end1) + fail(n + "-2", "item-" + n, end2)
    return out


def prep(run, item, at, outcome="created"):
    return [(at, run, item, "prepare-worktree", outcome)]


def done(run, item, at):
    return [(at, run, item, "end", "completed")]


LIVE = {"w-task": {"thread": {"activeRunId": "scratch-active"}}}
GONE = {"w-task": {"gone": True}}
SEQS = {
    "dl-complete": {
        "events": {
            2: fails(["ca", "cb", "cc", "cr"], hm(0, 6), hm(0, 7)),
            3: done("cr-3", "item-cr", hm(0, 10)) + fails(["ce"], hm(0, 11), hm(0, 12)) + fails(["cf"], hm(0, 11, 30), hm(0, 12, 30)),
            4: (prep("ce-d1", "item-ce", hm(0, 14), "checked") + prep("ce-d2", "item-ce", hm(0, 15), "no-git-repo")
                + done("ce-4", "item-ce", hm(0, 16)) + prep("cg-1", "item-cg", hm(0, 14))
                + fails(["cz"], hm(0, 16, 50), hm(0, 17, 50))
                + fail("cr-4", "item-cr", hm(0, 16, 30)) + fail("cr-5", "item-cr", hm(0, 17, 30))),
            5: prep("ca-3", "item-ca", hm(0, 18)),
            8: prep("cb-3", "item-cb", hm(1, 8)) + prep("cc-3", "item-cc", hm(1, 8, 0, 1)) + prep("cr-6", "item-cr", hm(1, 9)),
        },
        "agent": {4: [(hm(0, 12, 55), "w-task")], 5: [(hm(0, 22, 58), "w-task")]},
        "gates": {5: [("gate", "item-cz", "t3-cz-2", hm(0, 17))]},
        "canned": {0: LIVE, 3: GONE, 5: LIVE},
    },
    "dl-gap": {
        "events": {2: fails(["gx"], hm(0, 7), hm(0, 8))},
        "agent": {},
        "gates": {},
        "canned": {},
    },
    "fa-repeat": {
        "events": {0: fails(["zg", "zl", "zc", "zp", "zm"], 1800, 2400)},
        "agent": {},
        "gates": {1: [("gate", "item-zg", "t3-zg-2", 1200), ("gate", "item-zl", "t3-zl-2", 5400), ("gate", "item-zm", "t3-zm-9", 1200), ("card", "item-zc", "t3-zc-2", 1200), ("paused-run", "item-zp", "t3-zp-2", 1200)]},
        "canned": {},
    },
    "fa-liveness": {
        "events": {},
        "agent": {1: [(43080, "fa-w-task"), (43230, "fa-v-task")]},
        "gates": {},
        "canned": {0: {"fa-w-task": {"gone": True}, "fa-v-task": {"gone": True}}},
    },
}
spec = SEQS[seq]
events = sorted(spec["events"].get(idx, []))
agent = spec["agent"].get(idx, [])
gates = spec["gates"].get(idx, [])
for ev in events:
    if ev[0] > off:
        sys.exit("an event is later than its tick")
for sec, _session in agent:
    if sec > off:
        sys.exit("an agent-check row is later than its tick")
with open(log, "a", encoding="utf8") as f:
    for sec, run, item, stage, outcome in events:
        f.write(json.dumps({"workflow": "change", "run": run, "item": item, "t3_run": "t3-" + run, "stage": stage, "outcome": outcome, "utc": iso(sec)}) + "\n")
if agent:
    with open(agent_path, "a", encoding="utf8") as f:
        for sec, session in agent:
            f.write(json.dumps({"utc": iso(sec), "session": session}) + "\n")
if gates:
    items = {}
    for kind, item, run_id, sec in gates:
        if sec > off:
            sys.exit("a gate record is later than its tick")
        items[kind + "-" + item] = {"kind": kind, "runId": run_id, "item": item, "ownerThread": "", "title": "constructed " + kind, "state": "open", "firstSeen": iso(sec)}
    with open(gates_path, "w", encoding="utf8") as f:
        json.dump({"items": items}, f)
if idx in spec["canned"]:
    with open(canned_path, "w", encoding="utf8") as f:
        json.dump(spec["canned"][idx], f)
PY
cat > "$work/fa-check.py" <<'PY'
import datetime as dt
import json
import sys

seq, idx_s, prefix, alerted_path, base_s, tick_s = sys.argv[1:7]
idx, base, tick = int(idx_s), int(base_s), int(tick_s)
H, DAY = 3600, 86400
FIRST = "the first plan-repeat read: nothing before it was read"
GAP = "no plan-repeat read for more than six hours in this day's window"


def hm(day, h, m=0, s=0):
    return day * DAY + h * H + m * 60 + s


def iso(ms):
    return dt.datetime.fromtimestamp(ms // 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (ms % 1000)


def iso_at(sec):
    return iso(base + sec * 1000)


def day_at(sec):
    return dt.datetime.fromtimestamp((base + sec * 1000) // 1000, dt.timezone.utc).strftime("%Y-%m-%d")


def T(flagged=0, new=0, lflag=0, rcl=(), lcl=(), rfa=(), lfa=(), daily=(), cohort=None):
    return {"flagged": flagged, "new": new, "lflag": lflag, "rcl": sorted(rcl), "lcl": sorted(lcl), "rfa": sorted(rfa), "lfa": sorted(lfa), "daily": list(daily), "cohort": cohort}


def spec_dl_complete():
    D = day_at(0)
    cohort = {
        D + "|item-ca": iso_at(hm(0, 8)) + "|" + iso_at(hm(0, 18)),
        D + "|item-cb": iso_at(hm(0, 8)) + "|" + iso_at(hm(1, 8)),
        D + "|item-cc": iso_at(hm(0, 8)),
        D + "|item-cr": iso_at(hm(0, 8)),
        D + "|item-ce": iso_at(hm(0, 13)),
        D + "|item-cf": iso_at(hm(0, 13)),
        D + "|item-cz": iso_at(hm(0, 18)),
    }
    warm = dict(day=day_at(-600), flags=0, prepReached=0, reachedPrep24hShare=None, falseAlerts=0, livenessFalseAlerts=0, complete=False, incompleteReason=FIRST)
    full = dict(day=D, flags=7, prepReached=2, reachedPrep24hShare=0.29, falseAlerts=1, livenessFalseAlerts=1, complete=True, incompleteReason="")
    return [
        T(), T(),
        T(flagged=4, new=4),
        T(flagged=5, new=2, lflag=1, rcl=["item-cr"]),
        T(flagged=6, new=2, rcl=["item-ce"], lfa=["obl-w"]),
        T(flagged=4, rcl=["item-ca"], lcl=["obl-w"], rfa=["item-cz"]),
        T(flagged=4, daily=[warm]),
        T(flagged=4),
        T(flagged=1, rcl=["item-cb", "item-cc", "item-cr"]),
        T(flagged=1), T(flagged=1, cohort=cohort),
        T(flagged=1, daily=[full]), T(flagged=1),
    ]


def spec_dl_gap():
    D = day_at(0)
    prior = day_at(-600)
    return [
        T(), T(),
        T(flagged=1, new=1),
        T(flagged=1, daily=[
            dict(day=prior, flags=0, prepReached=0, reachedPrep24hShare=None, falseAlerts=0, livenessFalseAlerts=0, complete=False, incompleteReason=FIRST),
            dict(day=D, flags=1, prepReached=0, reachedPrep24hShare=0, falseAlerts=0, livenessFalseAlerts=0, complete=False, incompleteReason=GAP),
        ]),
    ]


def spec_fa_repeat():
    return [T(flagged=5, new=5), T(flagged=3, rfa=["item-zg"]), T(flagged=3)]


def spec_fa_liveness():
    return [T(lflag=2), T(lcl=["fa-v", "fa-w"], lfa=["fa-w"]), T()]


SPECS = {"dl-complete": spec_dl_complete, "dl-gap": spec_dl_gap, "fa-repeat": spec_fa_repeat, "fa-liveness": spec_fa_liveness}


def read_text(path):
    with open(path, encoding="utf8", errors="replace") as f:
        return f.read()


def main():
    exp = SPECS[seq]()[idx]
    status = read_text(prefix + ".status").strip()
    if status != "completed":
        return "the tick did not complete (status %s)" % (status or "none")
    rows = [json.loads(line) for line in read_text(prefix + ".rows").splitlines() if line.strip()]
    probs = []
    scans = [r for r in rows if r.get("action") == "watchdog-scan"]
    if len(scans) != 1:
        probs.append("%d scan rows, want 1" % len(scans))
    else:
        s = scans[0]
        live_items = {"dl-complete": 1, "fa-liveness": 2}.get(seq, 0)
        for field, want in (("planRepeatFlagged", exp["flagged"]), ("planRepeatNew", exp["new"]),
                            ("livenessFlagged", exp["lflag"]), ("livenessItems", live_items),
                            ("livenessSources", int(live_items > 0)), ("sourceErrors", 0)):
            if type(s.get(field)) is not int or s[field] != want:
                probs.append("%s is %s, want %d" % (field, s.get(field), want))
    scan_iso = iso(tick)

    def names(pred):
        return sorted(str(r.get("item")) for r in rows if pred(r))

    rfa = names(lambda r: r.get("action") == "plan-repeat" and r.get("outcome") == "false-alert")
    rcl = names(lambda r: r.get("action") == "plan-repeat" and r.get("outcome") == "cleared")
    lfa = names(lambda r: r.get("action") == "watchdog-liveness" and r.get("outcome") == "false-alert")
    lcl = names(lambda r: r.get("action") == "watchdog-liveness" and r.get("outcome") == "cleared")
    for label, got, want in (("repeat false alerts", rfa, exp["rfa"]), ("repeat cleared", rcl, exp["rcl"]), ("liveness false alerts", lfa, exp["lfa"]), ("liveness cleared", lcl, exp["lcl"])):
        if got != want:
            probs.append("%s are %s, want %s" % (label, got, want))
    for r in rows:
        if r.get("action") == "plan-repeat" and r.get("outcome") == "false-alert" and (r.get("reason") != "gate-predates-alert" or r.get("scanUtc") != scan_iso):
            probs.append("a repeat false alert has the wrong reason or scan time")
        if r.get("action") == "watchdog-liveness" and r.get("outcome") == "false-alert" and (not str(r.get("reason", "")).startswith("activity logged before the alert") or r.get("scanUtc") != scan_iso):
            probs.append("a liveness false alert has the wrong reason or scan time")
    daily = [r for r in rows if r.get("action") == "plan-repeat" and r.get("outcome") == "daily"]
    if len(daily) != len(exp["daily"]):
        probs.append("%d daily rows, want %d" % (len(daily), len(exp["daily"])))
    else:
        for want in exp["daily"]:
            hit = [r for r in daily if r.get("day") == want["day"]]
            if len(hit) != 1:
                probs.append("no single daily row for %s" % want["day"])
                continue
            for k, v in want.items():
                if k not in hit[0] or type(hit[0][k]) is not type(v) or hit[0][k] != v:
                    probs.append("daily %s %s is %r, want %r" % (want["day"], k, hit[0].get(k, "<missing>"), v))
            if hit[0].get("scanUtc") != scan_iso:
                probs.append("daily %s has the wrong scan time" % want["day"])
    if exp["cohort"] is not None:
        with open(alerted_path, encoding="utf8") as f:
            saved = json.load(f)
        cohort = saved.get("cohort") or {}
        day = day_at(0)
        if any(not k.startswith(day + "|") for k in cohort):
            probs.append("the cohort holds entries for another day")
        got = {k: v for k, v in cohort.items() if k.startswith(day + "|")}
        bad_keys = sorted(k for k in exp["cohort"] if got.get(k) != exp["cohort"][k])
        if len(got) != len(exp["cohort"]) or bad_keys:
            probs.append("cohort values differ for %s (%d entries, want %d)" % (bad_keys or "none", len(got), len(exp["cohort"])))
    return "; ".join(probs)


try:
    msg = main()
except Exception as e:  # any read or parse failure is a failed check, never a pass
    msg = "the check failed (%s)" % type(e).__name__
if msg:
    sys.stdout.write("; %s t%d: %s" % (seq, idx, msg))
PY
fa_probs=""
fa_day_ms() {  # epoch ms of the UTC midnight $1 days before today
  python3 -I -c 'import datetime as d, sys; t = d.datetime.now(d.timezone.utc); m = d.datetime(t.year, t.month, t.day, tzinfo=d.timezone.utc) - d.timedelta(days=int(sys.argv[1])); print(int(m.timestamp()) * 1000)' "$1"
}
fa_run() {  # $1 sequence, $2 midnight (epoch ms) that the offsets count from, $3 key prefix, then each tick's offset in seconds. Each tick: write its rows, run it, check it, keep a copy of the saved state.
  local seq="$1" base="$2" pre="$3" i=0 off tick st detail
  shift 3
  if ! [[ "$base" =~ ^[1-9][0-9]{12}$ ]] || (( base % 86400000 != 0 )); then
    fa_probs="$fa_probs; $seq: missing or invalid UTC midnight"; return 1
  fi
  for off in "$@"; do
    tick=$((base + off * 1000))
    if ! python3 -I "$work/fa-seed.py" "$seq" "$i" "$base" "$off" "$r1_log" "$XDG_STATE_HOME/agent-ops/open-items.json" "$XDG_STATE_HOME/agent-ops/agent-check.jsonl" "$XDG_STATE_HOME/agent-ops/canned-threads.json" 2>"$work/seed-$seq-$i.err"; then
      fa_probs="$fa_probs; $seq t$i: the rows could not be written"; return 1
    fi
    st=$(run_slice "$pre$i" "$tick")
    if [ "$st" != completed ]; then fa_probs="$fa_probs; $seq t$i: the tick did not complete (status ${st:-none})"; return 1; fi
    if [ ! -f "$alerted_json" ]; then fa_probs="$fa_probs; $seq t$i: no saved state"; return 1; fi
    cp "$alerted_json" "$work/$pre$i.alerted.json" || { fa_probs="$fa_probs; $seq t$i: the saved state could not be copied"; return 1; }
    detail=$(python3 -I "$work/fa-check.py" "$seq" "$i" "$work/$pre$i" "$work/$pre$i.alerted.json" "$base" "$tick" 2>&1) || detail="; $seq t$i: the checker failed"
    fa_probs="$fa_probs$detail"
    i=$((i + 1))
  done
  return 0
}
# dl-complete: day D is the complete control (its midnight is 21 days ago). Offsets are from that midnight: D-1 23:50, D 05:00 to D+2 00:20.
dl_c_base=$(fa_day_ms 21)
if seq_begin dl-complete; then
  if cat > "$stubs/obl" <<'EOF' && chmod +x "$stubs/obl"; then
#!/bin/sh
printf '%s\n' '{"items":[{"id":"obl-w","tasks":["w-task"]}]}'
EOF
    fa_run dl-complete "$dl_c_base" dlc-t -600 18000 28800 46800 64800 82800 100800 115200 133200 151200 169200 173400 174000
  else
    fa_probs="$fa_probs; dl-complete: could not stage the obl stub"
  fi
  seq_end
  if [ -n "$seq_failed" ]; then fa_probs="$fa_probs; restore: $seq_failed"; fi
else
  fa_probs="$fa_probs; not started: $seq_failed"
fi
# dl-gap: day D2 (25 days ago), then a 39-hour 10-minute gap before its second midnight.
dl_g_base=$(fa_day_ms 25)
if seq_begin dl-gap; then
  fa_run dl-gap "$dl_g_base" dlg-t -600 18000 32400 173400
  seq_end
  if [ -n "$seq_failed" ]; then fa_probs="$fa_probs; restore: $seq_failed"; fi
else
  fa_probs="$fa_probs; not started: $seq_failed"
fi
# fa-repeat: gate and card controls on a midnight 14 days ago.
fa_r_base=$(fa_day_ms 14)
if seq_begin fa-repeat; then
  fa_run fa-repeat "$fa_r_base" far-t 3600 7200 7800
  seq_end
  if [ -n "$seq_failed" ]; then fa_probs="$fa_probs; restore: $seq_failed"; fi
else
  fa_probs="$fa_probs; not started: $seq_failed"
fi
# fa-liveness: a stalled obl item, with its late activity row (before the alert) and a later row (after it).
fa_l_base=$(fa_day_ms 15)
if seq_begin fa-liveness; then
  if cat > "$stubs/obl" <<'EOF' && chmod +x "$stubs/obl"; then
#!/bin/sh
printf '%s\n' '{"items":[{"id":"fa-w","tasks":["fa-w-task"]},{"id":"fa-v","tasks":["fa-v-task"]}]}'
EOF
    fa_run fa-liveness "$fa_l_base" fal-t 43200 43260 43320
  else
    fa_probs="$fa_probs; fa-liveness: could not stage the obl stub"
  fi
  seq_end
  if [ -n "$seq_failed" ]; then fa_probs="$fa_probs; restore: $seq_failed"; fi
else
  fa_probs="$fa_probs; not started: $seq_failed"
fi
if [ -z "$fa_probs" ]; then ok false-alert
else bad false-alert "$fa_probs"; fi
# ---- L8 source variants (obl, constructed, real scan path): invalid JSON and ok:false. Each tick must name the obl source error, read obl as error, send an alert card and never report quiet. They count toward the L8 group.
cat > "$work/srcvar-check.py" <<'PY'
import sys, json
src, rows_path = sys.argv[1], sys.argv[2]
rows = [json.loads(l) for l in open(rows_path, encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1:
    print("%d scan rows in this run, want one" % len(scans)); sys.exit(0)
s = scans[0]
probs = []
if int(s.get("sourceErrors") or 0) < 1: probs.append("sourceErrors=%s, want at least 1" % s.get("sourceErrors"))
if ("source-error %s" % src) not in json.dumps(s): probs.append("the scan row does not name the %s source error" % src)
if ("%s=error" % src) not in str(s.get("sourceStatus") or ""): probs.append("sourceStatus=%s, want %s=error" % (s.get("sourceStatus"), src))
if not any(r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent" for r in rows): probs.append("no watchdog-alert card sent")
if any(r.get("outcome") == "info-logged" for r in rows): probs.append("the tick reported quiet (info-logged)")
print("; ".join(probs))
PY
srcv_obl=""
srcv_note() { if [ -n "$2" ]; then srcv_obl="$srcv_obl $1: $2;"; fi; }
printf 'not json\n' > "$XDG_STATE_HOME/agent-ops/obl-not-json.json"
printf '{"ok": false, "items": []}\n' > "$XDG_STATE_HOME/agent-ops/obl-ok-false.json"
printf '#!/bin/sh\ncat %s\n' "$XDG_STATE_HOME/agent-ops/obl-not-json.json" > "$stubs/obl" && chmod +x "$stubs/obl"
sv_st=$(run_slice obl-json-1 "$((post_b1 + 0 * 3600000))")
case "$sv_st" in completed|alert-pending) srcv_note OBL-JSON "$(python3 -I "$work/srcvar-check.py" obl "$work/obl-json-1.rows" 2>&1)" ;; *) srcv_note OBL-JSON "did not settle (status ${sv_st:-none})" ;; esac
printf '#!/bin/sh\ncat %s\n' "$XDG_STATE_HOME/agent-ops/obl-ok-false.json" > "$stubs/obl" && chmod +x "$stubs/obl"
sv_st=$(run_slice obl-okfalse-1 "$((post_b1 + 1 * 3600000))")
case "$sv_st" in completed|alert-pending) srcv_note OBL-OK-FALSE "$(python3 -I "$work/srcvar-check.py" obl "$work/obl-okfalse-1.rows" 2>&1)" ;; *) srcv_note OBL-OK-FALSE "did not settle (status ${sv_st:-none})" ;; esac
rm -f "$stubs/obl"
# ---- L8 (constructed source error, real scan path). The obl stub exits 1 for one tick. The scan must name the obl source error, send an alert card, and never report the tick quiet (no info-logged row).
# The same tick carries the B1-send input: the triage summary is a constructed 1,100,000-character string, so the card notice must be cut to the cap (row B1-send).
python3 -I -c 'import json, sys; json.dump({"severity": "info", "summary": "constructed B1 detail." * 50000, "recommended_action": "ack"}, open(sys.argv[1], "w", encoding="utf8"))' "$SCRATCH_TRIAGE_FILE"
printf '#!/bin/sh\necho "constructed obl failure" >&2\nexit 1\n' > "$stubs/obl" && chmod +x "$stubs/obl"
l8_st=$(run_slice l8-1 "$((post_b1 + 2 * 3600000))")
rm -f "$stubs/obl" "$SCRATCH_TRIAGE_FILE"
case "$l8_st" in completed|alert-pending)
  l8_state=$(python3 -I -c '
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1: print("%d scan rows in this run, want exactly one" % len(scans)); sys.exit(0)
last = scans[0]
errs = int(last.get("sourceErrors") or 0)
if errs < 1: print("sourceErrors=%d, want at least 1" % errs); sys.exit(0)
if "source-error obl" not in json.dumps(last): print("the scan row does not name the obl source error"); sys.exit(0)
alerts = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent"]
if not alerts: print("no watchdog-alert card sent for the source error"); sys.exit(0)
quiet = [r for r in rows if r.get("outcome") == "info-logged"]
print("ok" if not quiet else "info-logged after the failed obl read (%d row)" % len(quiet))
' "$work/l8-1.rows" 2>/dev/null || echo unreadable)
  if [ "$l8_state" = ok ] && [ -z "$srcv_obl" ]; then ok L8
  else bad L8 "${l8_state}${srcv_obl:+; source variants:$srcv_obl}; want a named source error, an alert card and no quiet tick, for nonzero, invalid JSON and ok:false"; fi
  # ---- B1-send (real send on the scratch server, the L8 card). The sent body of the card notice must be at most 8,000 characters, carry the saved marker, and name a full-detail file that exists and holds the whole 1,100,000-character text.
  b1s_state=$(python3 -I - "$work/l8-1.rows" "$work/l8-1.sends" 0 <<'PY' 2>/dev/null || echo unreadable
import sys, json, os, re
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
lines = open(sys.argv[2], encoding="utf8").read().splitlines()[int(sys.argv[3]):]
sends = [l.split(" ")[0] for l in lines if l.strip()]
cards = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent"]
if not cards: print("no sent watchdog-alert card in this run"); sys.exit(0)
for c in cards:
    if int(c.get("noticeCut") or 0) != 1: print("the card notice was not cut (noticeCut=%s)" % c.get("noticeCut")); sys.exit(0)
    bodies = [open(p, encoding="utf8").read() for p in sends if os.path.exists(p)]
    bodies = [b for b in bodies if "[" + str(c.get("marker")) + "]" in b]
    if not bodies: print("no sent body holds the saved marker"); sys.exit(0)
    body = bodies[0]
    if len(body) > 8000: print("the sent body is %d characters, want at most 8000" % len(body)); sys.exit(0)
    m = re.search(r"full text at (.+?)\]", body)
    if not m or not os.path.isfile(m.group(1)): print("the full-detail path is missing or the file is not there"); sys.exit(0)
    with open(m.group(1), encoding="utf8") as full:
        if "constructed B1 detail." * 50000 not in full.read(): print("the full-detail file lost part of the 1.1 MB summary"); sys.exit(0)
print("ok")
PY
)
  if [ "$b1s_state" = ok ]; then ok B1-send
  else bad B1-send "${b1s_state:-unreadable}; want the sent card body at most 8,000 characters with its marker and a full-detail file"; fi
  ;;
*) bad L8 "the L8 run did not settle (status '${l8_st:-none}')"; bad B1-send "no L8 card to check" ;;
esac
# ---- L8-ledger source variants (ledger, constructed, real scan path): a non-JSON answer and a non-list answer. Each tick must name the ledger source error, read ledger as error, send an alert card and never report quiet. They count toward the L8-ledger group.
srcv_ledger=""
srcv_lnote() { if [ -n "$2" ]; then srcv_ledger="$srcv_ledger $1: $2;"; fi; }
printf 'not json\n' > "$XDG_STATE_HOME/agent-ops/ledger-not-json.json"
printf '{"ok": false}\n' > "$XDG_STATE_HOME/agent-ops/ledger-not-list.json"
printf '#!/bin/sh\ncat %s\n' "$XDG_STATE_HOME/agent-ops/ledger-not-json.json" > "$stubs/ledger" && chmod +x "$stubs/ledger"
sv_st=$(run_slice ledger-json-1 "$((post_b1 + 3 * 3600000))")
case "$sv_st" in completed|alert-pending) srcv_lnote LEDGER-JSON "$(python3 -I "$work/srcvar-check.py" ledger "$work/ledger-json-1.rows" 2>&1)" ;; *) srcv_lnote LEDGER-JSON "did not settle (status ${sv_st:-none})" ;; esac
printf '#!/bin/sh\ncat %s\n' "$XDG_STATE_HOME/agent-ops/ledger-not-list.json" > "$stubs/ledger" && chmod +x "$stubs/ledger"
sv_st=$(run_slice ledger-notlist-1 "$((post_b1 + 4 * 3600000))")
case "$sv_st" in completed|alert-pending) srcv_lnote LEDGER-NOT-LIST "$(python3 -I "$work/srcvar-check.py" ledger "$work/ledger-notlist-1.rows" 2>&1)" ;; *) srcv_lnote LEDGER-NOT-LIST "did not settle (status ${sv_st:-none})" ;; esac
rm -f "$stubs/ledger"
# ---- L8-ledger (constructed source error, real scan path). The ledger stub exits 1 for one tick: the scan must name a ledger source error, send an alert card, and never report the tick quiet.
printf '#!/bin/sh\necho "constructed ledger failure" >&2\nexit 1\n' > "$stubs/ledger" && chmod +x "$stubs/ledger"
ld_st=$(run_slice ledger-1 "$((post_b1 + 5 * 3600000))")
rm -f "$stubs/ledger"
case "$ld_st" in completed|alert-pending)
  ld_state=$(python3 -I -c '
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1: print("%d scan rows in this run, want exactly one" % len(scans)); sys.exit(0)
errs = int(scans[0].get("sourceErrors") or 0)
if errs < 1: print("sourceErrors=%d, want at least 1" % errs); sys.exit(0)
if "source-error ledger" not in json.dumps(scans[0]): print("the scan row does not name the ledger source error"); sys.exit(0)
alerts = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent"]
if not alerts: print("no watchdog-alert card sent for the ledger error"); sys.exit(0)
quiet = [r for r in rows if r.get("outcome") == "info-logged"]
print("ok" if not quiet else "info-logged after the failed ledger read (%d row)" % len(quiet))
' "$work/ledger-1.rows" 2>/dev/null || echo unreadable)
  if [ "$ld_state" = ok ] && [ -z "$srcv_ledger" ]; then ok L8-ledger
  else bad L8-ledger "${ld_state}${srcv_ledger:+; source variants:$srcv_ledger}; want a named ledger source error, an alert card and no quiet tick, for nonzero, non-JSON and non-list answers"; fi
  ;;
*) bad L8-ledger "the ledger-error run did not settle (status '${ld_st:-none}')" ;;
esac
# ---- B1-receipts (real read-back of the R1 card notice on the scratch server, bound to its send). Only the named clean captures count: r3-1, be-confirm, w1-1, w1-2 and l4-3h. Their saved state is read from a copy taken right after l4-3h, before the +25h tick prunes the R1 records.
# The R1 card send must be confirmed exactly once, with its saved anchor, destination and attempt. A failed read-back of its marker, or any card send without a saved marker, destination and time, fails the row.
if [ "$r1_st" = completed ]; then
  cat > "$work/rcpt-check.py" <<'PY'
import sys, json, os
work, alerted_path = sys.argv[1], sys.argv[2]
ticks = sys.argv[3:]
def rows_of(name):
    p = os.path.join(work, name + ".rows")
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf8") as f:
        return [json.loads(l) for l in f if l.strip()]
try:
    with open(alerted_path, encoding="utf8") as f:
        deliveries = json.load(f).get("deliveries") or []
    r1 = rows_of("r1-1")
    caps = {t: rows_of(t) for t in ticks}
except (OSError, ValueError, AttributeError):
    print("unreadable"); sys.exit(0)
if r1 is None:
    print("the R1 tick rows are missing"); sys.exit(0)
probs = []
missing = [t for t, v in caps.items() if v is None]
if missing:
    probs.append("clean captures missing: %s" % ", ".join(missing))
live = {t: v for t, v in caps.items() if v is not None}
def is_card_send(r):
    return r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent"
cards = [r for r in r1 if is_card_send(r)]
if not cards:
    print("no card sent in the R1 tick"); sys.exit(0)
for name, rows in [("R1", r1)] + sorted(live.items()):
    for r in rows:
        if is_card_send(r) and not all(isinstance(r.get(k), str) and r.get(k) for k in ("marker", "destination", "time")):
            probs.append("a card send in %s is not saved with marker, destination and time" % name); break
for c in cards:
    m = c.get("marker")
    if not isinstance(m, str) or not m:
        probs.append("the R1 card has no marker"); continue
    conf = [(t, r) for t, rows in live.items() for r in rows if r.get("action") == "watchdog-readback" and r.get("kind") == "watchdog-alert" and r.get("marker") == m and r.get("outcome") == "confirmed"]
    if len(conf) != 1:
        probs.append("the R1 card confirmed %d times in the clean captures, want 1" % len(conf)); continue
    h = conf[0][1]
    if h.get("anchor") != c.get("anchor") or h.get("destination") != c.get("destination") or h.get("attempt") != c.get("attempt"):
        probs.append("the R1 card confirm does not match its send (anchor, destination or attempt)")
    fails = [t for t, rows in live.items() for r in rows if r.get("action") == "watchdog-readback" and r.get("marker") == m and r.get("outcome") in ("readback-failed", "receipt-unconfirmed")]
    if fails:
        probs.append("the R1 card has a failed read-back in %d clean capture(s)" % len(fails))
    saved = [d for d in deliveries if isinstance(d, dict) and d.get("marker") == m]
    if len(saved) != 1 or saved[0].get("outcome") != "confirmed":
        probs.append("the saved record of the R1 card is not confirmed")
    elif (saved[0].get("kind") != "watchdog-alert" or saved[0].get("dest") != c.get("destination") or saved[0].get("anchor") != c.get("anchor") or saved[0].get("attempt") != c.get("attempt")):
        probs.append("the saved record of the R1 card does not match its send (kind, destination, anchor or attempt)")
print("; ".join(probs) or "ok")
PY
  rb_state=$(python3 -I "$work/rcpt-check.py" "$work" "$work/alerted-receipts.json" r3-1 be-confirm w1-1 w1-2 l4-3h 2>&1)
  if [ "$rb_state" = ok ]; then ok B1-receipts
  else bad B1-receipts "card notice read-back on the scratch server: ${rb_state}; want the R1 card confirmed once in a named clean capture, with its saved anchor, destination and attempt, no failed read-back, and every card send saved"; fi
else
  bad B1-receipts "the R1 tick did not complete, so the read-back was not checked"
fi
# ---- L1-ledger and L2-L3 (constructed ledger rows with the real field shape, on the real scan path). The obl stub is missing for these ticks, so only the ledger pass runs. The clock is post_b1 plus seven hours (after B1, so this group never runs before the state B1 saved). The tick times below are offsets from that clock, not wall-clock times.
# Rows (synthetic, labelled constructed): an active row whose owner thread is not on the scratch server (idle); an active row with a decoy state text and fresh agent-check activity (not flagged); an active row with no thread ref (flagged, not dropped); a done row with closed_at (not open); a parked row with a named blocker parked one hour before the tick (quiet until 24 hours).
# Five ticks. 17:40 flags the idle row and the threadless row (2), with one notice. 17:50 flags nothing new and sends nothing. +2h1m makes one Main escalation for both (on scratch the send to Main has no remap, so only the attempt is proven). +2h11m makes none. +2h21m with an empty ledger logs cleared for the idle row.
l23_base=$((post_b1 + 7 * 3600000))
python3 -I - "$XDG_STATE_HOME/agent-ops/agent-check.jsonl" "$l23_base" "$work" <<'PY' || bad L1-ledger "could not write the constructed ledger rows"
import sys, json, datetime as d
utc = d.timezone.utc
log, base, work = sys.argv[1], int(sys.argv[2]), sys.argv[3]
def iso(ms): return d.datetime.fromtimestamp(ms / 1000, utc).strftime("%Y-%m-%dT%H:%M:%SZ")
with open(log, "a", encoding="utf8") as f:
    f.write(json.dumps({"utc": iso(base - 5 * 60_000), "action": "l23-constructed", "rule": "constructed", "outcome": "pass", "session": "l23-active-owner"}) + "\n")
def row(name, status, pane="", conversation="", **kw):
    r = {"name": name, "status": status, "state": "free text, never read", "pane": pane, "conversation": conversation, "closed_at": None, "parked_at": None, "parked_why": None, "unparked_at": None}
    r.update(kw)
    return r
idle = row("l23-idle", "active", "t3:l23-idle-owner")
active = row("l23-active", "active", "t3:l23-active-owner")
active["state"] = "parked: decoy text, the status is active"
nothread = row("l23-nothread", "active")
done = row("l23-done", "done", "t3:l23-done-owner", closed_at=iso(base - 3_600_000))
parked = row("l23-parked", "parked", "t3:l23-parked-owner", parked_at=iso(base - 3_600_000), parked_why="constructed blocker")
rows_all = [idle, active, nothread, done, parked]
rows_quiet = [idle, nothread, done, parked]
json.dump(rows_all, open(work + "/l23-all.json", "w", encoding="utf8"))
json.dump([r for r in rows_all if r["name"] != "l23-active"], open(work + "/l23-later.json", "w", encoding="utf8"))
json.dump([], open(work + "/l23-empty.json", "w", encoding="utf8"))
PY
l23_tick() {
  local key="$1" now_ms="$2" ledger_file="$3"
  printf '#!/bin/sh\ncat %s\n' "$ledger_file" > "$stubs/ledger" && chmod +x "$stubs/ledger"
  drive_run "$key" "$now_ms"
  [ "$(cat "$work/$key.status" 2>/dev/null)" = completed ]
}
rm -f "$stubs/obl"
l23_ok=1
l23_tick l23-t1 "$l23_base" "$work/l23-all.json" || { l23_ok=0; echo "tick l23-t1 did not settle"; }
l23_tick l23-t2 $((l23_base + 10 * 60000)) "$work/l23-all.json" || { l23_ok=0; echo "tick l23-t2 did not settle"; }
l23_tick l23-t3 $((l23_base + 121 * 60000)) "$work/l23-later.json" || { l23_ok=0; echo "tick l23-t3 did not settle"; }
l23_tick l23-t4 $((l23_base + 131 * 60000)) "$work/l23-later.json" || { l23_ok=0; echo "tick l23-t4 did not settle"; }
l23_tick l23-t5 $((l23_base + 141 * 60000)) "$work/l23-empty.json" || { l23_ok=0; echo "tick l23-t5 did not settle"; }
rm -f "$stubs/ledger"
l23_state=$(python3 -I -c '
import sys, json
def rows(name):
    try:
        return [json.loads(l) for l in open(sys.argv[1] + "/" + name + ".rows", encoding="utf8") if l.strip()]
    except OSError:
        return None
t = {k: rows(k) for k in ["l23-t1", "l23-t2", "l23-t3", "l23-t4", "l23-t5"]}
if any(v is None for v in t.values()): print("unreadable ticks"); sys.exit(0)
def scan(k):
    s = [r for r in t[k] if r.get("action") == "watchdog-scan"]
    return s[-1] if s else None
def live(k, outcome, item):
    return sum(1 for r in t[k] if r.get("action") == "watchdog-liveness" and r.get("outcome") == outcome and r.get("item") == item)
def deliv(k, kind):
    return sum(1 for r in t[k] if r.get("action") == "watchdog-delivery" and r.get("kind") == kind)
idle, nothread, active, done, parked = "ledger:l23-idle", "ledger:l23-nothread", "ledger:l23-active", "ledger:l23-done", "ledger:l23-parked"
problems = []
s1, s2 = scan("l23-t1"), scan("l23-t2")
if s1 is None or int(s1.get("livenessFlagged") or 0) != 2: problems.append("17:40 flagged %s, want 2 (idle and threadless)" % (s1 or {}).get("livenessFlagged"))
if live("l23-t1", "missing-handoff", idle) != 1: problems.append("17:40 has no missing-handoff row for the idle row")
if live("l23-t1", "missing-handoff", nothread) != 1: problems.append("17:40 dropped the threadless row")
for name in (active, done, parked):
    if sum(live("l23-t1", k, name) for k in ("missing-handoff", "hold-expired")) != 0: problems.append("%s was flagged at 17:40" % name)
if deliv("l23-t1", "watchdog-alert") != 1: problems.append("17:40 sent %d watchdog notices, want 1" % deliv("l23-t1", "watchdog-alert"))
if s2 is None or int(s2.get("livenessFlagged") or 0) != 0: problems.append("17:50 flagged %s new, want 0" % (s2 or {}).get("livenessFlagged"))
if deliv("l23-t2", "watchdog-alert") != 0: problems.append("17:50 sent a duplicate notice")
if deliv("l23-t3", "main-escalation") != 1: problems.append("+2h1m made %d Main escalations, want 1" % deliv("l23-t3", "main-escalation"))
if deliv("l23-t4", "main-escalation") != 0: problems.append("+2h11m made a second Main escalation")
if live("l23-t5", "cleared", idle) != 1: problems.append("the cleared idle row was not logged cleared")
print("ok" if not problems else "; ".join(problems))
' "$work" 2>/dev/null || echo "unreadable")
if [ "$l23_ok" = 1 ] && [ "$l23_state" = ok ]; then ok L1-ledger; ok L2-L3
else bad L1-ledger "$l23_state"; bad L2-L3 "$l23_state"; fi

# ---- B1-main-receipt (verdict). The Main escalation check and the Main CLI read were taken right after R6-E, before any fault (in the R6-R9 block).
# R6-D's escalation must be read back in Main by its anchor, and Main must hold R1's escalation, then R6-D's, oldest first.
mr_bad=""
if [ "$mr_state" != ok ]; then mr_bad="$mr_state"; fi
if [ "$mr_read" != ok ]; then mr_bad="$mr_bad Main thread read: $mr_read"; fi
if [ -z "$mr_bad" ]; then ok B1-main-receipt
else bad B1-main-receipt "Main escalation before any fault not read back by anchor in Main: ${mr_bad}"; fi

# ---- D1 (triage cannot downgrade a liveness flag). The L1 scan flagged two items, and the triage stub answers info and ack. On a build without the liveness check the same scan has no flag, and its triage ends info-logged: that is the miss on main.
# D1 replays the same failures twice per recorded verdict. Only the second
# run adds a constructed idle item. No past suppression state was recorded.
cat > "$work/d1.py" <<'PY'
import datetime as dt
import json
import pathlib
import sys

mode, fixture, index, variant, root, log, reply, seam = sys.argv[1:]
root = pathlib.Path(root)
key = "d1-recorded-" + index + "-" + variant
def require(ok, message):
    if not ok:
        sys.exit(key + ": " + message)

groups, failures, scan = [], [], None
for line in pathlib.Path(fixture).read_text().splitlines():
    row = json.loads(line)
    if row["kind"] == "failure-in-window" and scan is None:
        failures.append(row)
    elif row.get("action") == "watchdog-scan" and failures and scan is None:
        scan = row
    else:
        require(scan and row.get("action") == "scheduled-run" and row["outcome"] == "info-logged", "unpaired verdict")
        groups.append((failures, scan, row))
        failures, scan = [], None
require(len(groups) == 3 and not failures and not scan, "incomplete historical fixture")
failures, recorded, verdict = groups[int(index)]
flag = int(variant == "flag")
def instant(row):
    return dt.datetime.fromisoformat(row["utc"].replace("Z", "+00:00"))

if mode == "seed":
    tick = instant(recorded)
    shift = dt.timedelta() if seam == "1" else dt.datetime.now(dt.timezone.utc) - tick
    with open(log, "w", encoding="utf8") as out:
        for row in failures:
            row["utc"] = (instant(row) + shift).isoformat(timespec="milliseconds")
            print(json.dumps(row), file=out)
    # Only severity and action survived sanitization. The summary is constructed.
    pathlib.Path(reply).write_text(json.dumps({"severity": verdict["triageSeverity"],
        "recommended_action": verdict["triageAction"], "summary": "scratch recorded verdict " + index}))
    print(int((tick + shift).timestamp() * 1000))
    print(key, "clock shift (ms)", int(shift.total_seconds() * 1000), file=sys.stderr)
else:
    rows = [json.loads(line) for line in (root / (key + ".rows")).read_text().splitlines() if line.strip()]
    scans = [r for r in rows if r.get("action") == "watchdog-scan"]
    require(len(scans) == 1, "expected one scan")
    actual = scans[0]
    data = json.loads((root / "triage-input.json").read_text())
    private = set("planRepeatFlagged planRepeatNew sourceErrors livenessFlagged waiverRefused waiverNew readbackFailures cardReadbackFailures cardNoticeFailures livenessSources livenessItems sourceStatus".split())
    require(not private.intersection(data), "new scan fields reached triage")
    require(data["workflowFailures"] == actual["workflowFailures"] == len(failures), "missing historical failures")
    require(all(f'{r["workflow"]} {r["stage"]} {r["outcome"]}' in data["details"] for r in failures), "wrong failures reached triage")
    require(actual.get("livenessFlagged", 0) == flag and actual["candidateCount"] == len(failures) + flag, "unexpected candidates")
    stops = [r for r in rows if r.get("action") == "scheduled-run" and r.get("workflow") == "watchdog-hourly"]
    require(len(stops) == 1 and all(stops[0].get(k) == verdict[k] for k in ("triageSeverity", "triageAction")), "wrong verdict")
    expected = "alerted:ack" if flag else verdict["outcome"]
    require(stops[0]["outcome"] == expected, "wrong outcome")
    cards = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == "watchdog-alert" and r.get("outcome") == "sent"]
    require(len(cards) == flag, "wrong number of cards")
    print(key, "historical count", recorded["workflowFailures"], "fresh count", actual["workflowFailures"], expected)
PY
d1_replay() {
  local key="d1-recorded-$1-$2" tick status
  local args=("$fx/d1-recorded-scans.jsonl" "$1" "$2" "$work" "$r1_log" "$SCRATCH_TRIAGE_FILE" "$l1_seam")
  rm -f "$SCRATCH_TRIAGE_INPUT" || return 1
  tick=$(python3 -I "$work/d1.py" seed "${args[@]}") || return 1
  if [ "$2" = flag ]; then
    cat > "$stubs/obl" <<'EOF' || return 1
#!/bin/sh
echo '{"ok":true,"items":[{"id":"d1-idle","tasks":[]}]}'
EOF
    chmod +x "$stubs/obl" || return 1
  fi
  status=$(run_slice "$key" "$tick")
  [ "$status" = completed ] || { echo "$key did not complete ($status)"; return 1; }
  python3 -I "$work/d1.py" check "${args[@]}"
}
d1_recorded=""
for d1_index in 0 1 2; do
  for d1_variant in routine flag; do
    d1_key="d1-recorded-$d1_index-$d1_variant"
    if seq_begin "$d1_key"; then
      d1_replay "$d1_index" "$d1_variant" || d1_recorded+=" $d1_key"
      seq_end
    fi
    if [ -n "$seq_failed" ]; then d1_recorded+=" $seq_failed"; fi
  done
done
d1_state=$(python3 -I -c '
import sys, json
# The L1 tick own capture only: its one scan row, and no info-logged row in that tick.
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
scans = [r for r in rows if r.get("action") == "watchdog-scan"]
if len(scans) != 1: print("%d scan rows in the L1 tick, want one" % len(scans)); sys.exit(0)
if int(scans[0].get("livenessFlagged") or 0) != 2: print("the L1 scan flagged %s, want 2" % scans[0].get("livenessFlagged")); sys.exit(0)
late = [r for r in rows if r.get("outcome") == "info-logged"]
print("ok" if not late else "info-logged in the flagged L1 tick (%d row)" % len(late))
' "$work/l1-1.rows" 2>/dev/null || echo unreadable)
if [ "$d1_state" = ok ] && [ -z "$d1_recorded" ]; then ok D1
else bad D1 "${d1_state}${d1_recorded}; triage must not downgrade a liveness flag"; fi
# ---- D1-routine (a routine failure alone still ends info-logged). One change failure row is seeded at the real clock. For this tick the obl source is empty and the repeat switch is off (a real switch, set in watchdog.env for one tick), so the only signal is one routine workflow failure.
w_obl="$XDG_STATE_HOME/agent-ops/empty-obl.json"
printf '{"ok": true, "items": []}\n' > "$w_obl"
d1r_ms=$((post_b1 + 10 * 3600000))
d1r_start=$(python3 -I -c 'import datetime as d, sys; print(d.datetime.fromtimestamp(int(sys.argv[1]) / 1000 - 60, d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))' "$d1r_ms")
printf '{"utc": "%s", "workflow": "change", "stage": "end", "outcome": "checkin-failed", "run": "routine-d1-run"}\n' "$d1r_start" >> "$r1_log"
printf 'STEWARD_WATCHDOG_PLAN_REPEAT=0\n' >> "$l1_env"
wd_tick d1-routine "$d1r_ms" || echo "no watchdog-scan row was written by tick d1-routine"
sed -i '/^STEWARD_WATCHDOG_PLAN_REPEAT=0$/d' "$l1_env" 2>/dev/null || true
d1r_state=$(python3 -I -c '
import sys, json
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf8") if l.strip()]
new = rows  # this tick own capture: drive_run wrote only this run log lines
scans = [r for r in new if r.get("action") == "watchdog-scan"]
if not scans: print("no watchdog-scan row"); sys.exit(0)
s = scans[-1]
if int(s.get("workflowFailures") or 0) < 1: print("workflowFailures=%s, want at least 1" % s.get("workflowFailures")); sys.exit(0)
if int(s.get("livenessFlagged") or 0) or int(s.get("waiverRefused") or 0) or int(s.get("planRepeatFlagged") or 0): print("a hard signal was set on the routine tick"); sys.exit(0)
print("ok" if any(r.get("outcome") == "info-logged" for r in new) else "no info-logged row after the routine failure")
' "$work/d1-routine.rows" 2>/dev/null || echo unreadable)
if [ "$d1r_state" = ok ]; then ok D1-routine
else bad D1-routine "$d1r_state"; fi
# ---- R3 progress and gates (same R3 row, labelled constructed #1570). One set-aside state (seq_begin) with five real scan ticks on a past clock: base is now minus eight hours, rounded down to the minute.
# Ticks: base+1h, +1.5h, +2h, +2h10m and +7h, so the six-hour window has aged out the first failures by the last tick. Each tick's rows, sends and saved state are checked right after that tick.
# Expected values follow stewards.ts: planRepeatScan (progress and the clear run, the episode, the gate hold), the clear loop (progress after the flag), and the fresh-notice test (count above the saved count).
# Items: ck, ng and or are controls (checked, no-git-repo, older run). cr, be and co clear by latest created, branch-exists and completed. qf is one quiet failure, then a notice at two. pg is a gate on an old run, ignored after progress. eg is a gate on an early hold, released later. sg is a saved gate that still holds after its own runs age out. gc is an ungated control that grows without a gate.
cat > "$work/r3x-seed.py" <<'PY'
import sys, json, datetime as dt
phase, log, gates_path, t0_s = sys.argv[1:5]
t0_ms = int(t0_s)
def iso(sec):
    ms = t0_ms + sec * 1000
    t = dt.datetime.fromtimestamp(ms // 1000, dt.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (ms % 1000)
# Run starts, in seconds from the scratch clock base. Every failed run has its own end row.
ROWS = []
def failure(phase, run, start, end, prep="checked"):
    ROWS.extend([(phase, run, start, "prepare-worktree", prep), (phase, run, end, "end", "plan-failed")])
for i, item in enumerate(("cr", "be", "co", "ck", "ng", "or", "qf", "pg", "sg", "gc")):
    start = 60 + 240 * i
    prep = "no-git-repo" if item == "ng" else "checked"
    failure("a", item + "-1", start, start + (160 if item == "or" else 60), prep)
    failure("a", item + "-2", start + 120, start + 180, prep)
ROWS += [
    ("a", "or-1", 1400, "prepare-worktree", "created"),  # older run, after or-2 started
    ("b", "cr-3", 3780, "prepare-worktree", "created"),
    ("b", "be-3", 3800, "prepare-worktree", "branch-exists"),
    ("b", "co-3", 3820, "prepare-worktree", "checked"),
    ("b", "co-3", 3840, "end", "completed"),
    ("b", "qf-3", 3860, "prepare-worktree", "created"),
    ("b", "pg-3", 3880, "prepare-worktree", "created"),
    ("b", "ck-3", 3900, "prepare-worktree", "checked"),
    ("b", "ng-3", 3920, "prepare-worktree", "no-git-repo"),
]
failure("b", "eg-1", 3940, 4000)
failure("b", "eg-2", 4020, 4080)
failure("c", "qf-4", 5500, 5560)
failure("c", "pg-4", 5600, 5660)
failure("c", "pg-5", 5700, 5760)
failure("d", "qf-5", 7300, 7360)
for item, start in (("sg", 21000), ("gc", 21400)):
    for i in range(3):
        failure("e", item + "-" + str(3 + i), start + 120 * i, start + 120 * i + 60)
# Open gates in open-items.json (kind gate, runId = the T3 run id, firstSeen set independently of the scan). Written before every tick, so a gate's state is set by the phase.
GATES = {"sg": ("t3-sg-2", 3660), "eg": ("t3-eg-2", 4050), "pg": ("t3-pg-2", 5450)}
OPEN = {"a": [], "b": ["sg", "eg"], "c": ["sg", "pg"], "d": ["sg", "pg"], "e": ["sg", "pg"]}
with open(log, "a", encoding="utf8") as f:
    for ph, run, sec, stage, outcome in sorted((r for r in ROWS if r[0] == phase), key=lambda r: r[2]):
        f.write(json.dumps({"workflow": "change", "run": run, "item": "item-" + run.rsplit("-", 1)[0], "t3_run": "t3-" + run, "stage": stage, "outcome": outcome, "utc": iso(sec)}) + "\n")
items = {}
for k in OPEN[phase]:
    run_id, sec = GATES[k]
    items["gate-" + k] = {"kind": "gate", "runId": run_id, "item": "item-" + k, "ownerThread": "", "title": "constructed gate", "state": "open", "firstSeen": iso(sec)}
with open(gates_path, "w", encoding="utf8") as f:
    json.dump({"items": items}, f)
PY
cat > "$work/r3x-check.py" <<'PY'
import sys, json, os, re
tick, work, alerted_path, coord, main_pub, main_real = sys.argv[1:7]
key = "r3x-" + tick
def text_of(name):
    try:
        with open(os.path.join(work, key + "." + name), encoding="utf8", errors="replace") as f:
            return f.read()
    except OSError:
        return None
def items(*keys):
    return sorted("item-" + k for k in keys)
ALL10 = items("be", "ck", "co", "cr", "gc", "ng", "or", "pg", "qf", "sg")
# flagged and new: the scan row's counts. sends: the plan-repeat notices, one list of item names each. cleared: the exact cleared rows. repeat: the saved flags after the tick.
SPEC = {
    "a": {"flagged": 10, "new": 10, "sends": [ALL10], "cleared": [], "repeat": ALL10, "texts": [], "absent": []},
    "b": {"flagged": 4, "new": 0, "sends": [], "cleared": items("be", "co", "cr", "pg", "qf"), "repeat": items("ck", "gc", "ng", "or", "sg"), "texts": [], "absent": []},
    "c": {"flagged": 6, "new": 2, "sends": [items("eg", "pg")], "cleared": [], "repeat": items("ck", "eg", "gc", "ng", "or", "pg", "sg"), "texts": ["- item item-eg; count 2;", "- item item-pg; count 2;"], "absent": []},
    "d": {"flagged": 7, "new": 1, "sends": [items("qf")], "cleared": [], "repeat": items("ck", "eg", "gc", "ng", "or", "pg", "qf", "sg"), "texts": ["- item item-qf; count 2;"], "absent": []},
    "e": {"flagged": 7, "new": 1, "sends": [items("gc")], "cleared": [], "repeat": items("ck", "eg", "gc", "ng", "or", "pg", "qf", "sg"), "texts": ["- item item-gc; count 3;"], "absent": ["item-sg"]},
}
def main():
    spec = SPEC[tick]
    probs = []
    status = (text_of("status") or "").strip()
    if status != "completed":
        return "the tick did not complete (status %s)" % (status or "none")
    rows = []
    for line in (text_of("rows") or "").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    sent = []
    for line in text_of("sends").splitlines():
        path, original, mapped = line.split()
        with open(path, encoding="utf8") as f:
            sent.append((original, mapped, f.read()))
    with open(alerted_path, encoding="utf8") as f:
        st = json.load(f)
    repeat = st.get("repeat") or {}
    runs = st.get("repeatRuns") or {}
    since = st.get("repeatSince") or {}
    scans = [r for r in rows if r.get("action") == "watchdog-scan"]
    if len(scans) != 1:
        probs.append("%d scan rows, want 1" % len(scans))
    else:
        s = scans[0]
        if int(s.get("planRepeatFlagged") or 0) != spec["flagged"]:
            probs.append("planRepeatFlagged is %s, want %d" % (s.get("planRepeatFlagged"), spec["flagged"]))
        if s.get("planRepeatNew") != spec["new"]:
            probs.append("planRepeatNew is %s, want %d" % (s.get("planRepeatNew"), spec["new"]))
    # The five-flag threshold resets at b (four stand). At c only eg and pg are newly due.
    # At e only qf has reached two hours without an earlier escalation.
    escalations = {"a": [ALL10], "c": [items("eg", "pg")], "e": [items("qf")]}
    for kind, expected, dest, actual, pattern in [
        ("plan-repeat", spec["sends"], coord, coord, r"- item (item-[a-z]+);"),
        ("main-escalation", escalations.get(tick, []), main_pub, main_real, r"(item-[a-z]+) \(repeated plan failures\)"),
    ]:
        deliveries = [r for r in rows if r.get("action") == "watchdog-delivery" and r.get("kind") == kind]
        got = [sorted(r["items"]) for r in deliveries]
        if got != expected:
            probs.append("%s items %s, want %s" % (kind, got, expected))
        captures = [(o, d, t) for o, d, t in sent if "[wd-" + kind + "-" in t]
        if len(captures) != len(expected):
            probs.append("%s captures %d, want %d" % (kind, len(captures), len(expected)))
        for r in deliveries:
            if (r["outcome"], r["attempt"], r["destination"]) != ("sent", 1, dest):
                probs.append("%s not sent once to its own destination" % kind)
            hits = [t for o, d, t in captures if (o, d) == (dest, actual) and "[" + r["marker"] + "]" in t]
            if len(hits) != 1 or sorted(re.findall(pattern, hits[0])) != sorted(r["items"]):
                probs.append("%s capture differs from its marked delivery" % kind)
            elif kind == "plan-repeat":
                for want in spec["texts"]:
                    if want not in hits[0]:
                        probs.append("a plan-repeat notice lacks %s" % want)
                for name in spec["absent"]:
                    if name in hits[0]:
                        probs.append("a plan-repeat notice names %s" % name)
    cleared = sorted(str(r.get("item")) for r in rows if r.get("action") == "plan-repeat" and r.get("outcome") == "cleared")
    if cleared != spec["cleared"]:
        probs.append("cleared rows are %s, want %s" % (cleared, spec["cleared"]))
    if sorted(repeat.keys()) != spec["repeat"]:
        probs.append("saved flags are %s, want %s" % (sorted(repeat.keys()), spec["repeat"]))
    false_rows = [r for r in rows if r.get("action") == "plan-repeat" and r.get("outcome") == "false-alert"]
    if false_rows:
        probs.append("%d false-alert row(s), want none" % len(false_rows))
    if tick == "a" and "t3-sg-2" not in (runs.get("item-sg") or []):
        probs.append("item-sg does not save its gated run id t3-sg-2")
    if tick == "b":
        for name, table in (("repeat", repeat), ("repeatSince", since), ("repeatRuns", runs)):
            if "item-eg" in table:
                probs.append("item-eg is saved in %s while its gate holds it" % name)
    if tick == "c":
        if sorted(runs.get("item-pg") or []) != ["t3-pg-4", "t3-pg-5"]:
            probs.append("item-pg saves %s, want its new episode's two runs only" % sorted(runs.get("item-pg") or []))
        if sorted(runs.get("item-eg") or []) != ["t3-eg-1", "t3-eg-2"]:
            probs.append("item-eg saves %s, want t3-eg-1 and t3-eg-2" % sorted(runs.get("item-eg") or []))
    if tick == "e" and "t3-sg-2" not in (runs.get("item-sg") or []):
        probs.append("the aged gate id t3-sg-2 was dropped from item-sg")
    return "; ".join(probs)
try:
    msg = main()
except Exception as e:
    msg = "the check failed (%s)" % type(e).__name__
if msg:
    sys.stdout.write("; %s: %s" % (tick, msg))
PY
r3x_probs=""
r3x_t0=$(python3 -I -c 'import datetime as d; t = int((d.datetime.now(d.timezone.utc) - d.timedelta(hours=8)).timestamp()); print((t // 60) * 60000)')
if seq_begin r3x-progress; then
  for r3x in a:3600 b:5400 c:7200 d:7800 e:25200; do
    phase=${r3x%:*}
    if ! python3 -I "$work/r3x-seed.py" "$phase" "$r1_log" "$XDG_STATE_HOME/agent-ops/open-items.json" "$r3x_t0"; then
      r3x_probs="$r3x_probs; seed $phase failed"
      break
    fi
    drive_run "r3x-$phase" $((r3x_t0 + ${r3x#*:} * 1000)) || { r3x_probs="$r3x_probs; tick $phase failed"; break; }
    saved="$work/r3x-$phase.alerted.json"
    cp "$alerted_json" "$saved" || { r3x_probs="$r3x_probs; snapshot $phase failed"; break; }
    detail=$(python3 -I "$work/r3x-check.py" "$phase" "$work" "$saved" "$coord_id" "$main_pub_id" "$main_real" 2>&1) || detail="; $phase checker failed: $detail"
    r3x_probs="$r3x_probs$detail"
  done
  seq_end
  if [ -n "$seq_failed" ]; then r3x_probs="$r3x_probs; restore: $seq_failed"; fi
else
  r3x_probs="$r3x_probs; not started: $seq_failed"
fi
if [ -z "$r3_hist" ] && [ -z "$r3x_probs" ]; then ok R3
else bad R3 "${r3_hist:+historical: $r3_hist}${r3x_probs}"; fi
# ---- PRIVACY (public replay files at the ref under test). The fixtures and PROVENANCE.md must hold no home or user-directory paths, no UUID shapes, no MCP prefixes, no line references, and none of this run's private identifiers: the real user and home folder names, the scratch Coordinator id and the Main id (built at check time, never printed).
# An extra private deny file can be named with OBL_OPEN_DENY_FILE. Named and missing is a failure.
priv="$work/public"; mkdir -p "$priv"
git ls-tree -r --name-only "$sha" -- tests/replays/obl-open 2>/dev/null | grep -E '(fixtures/[^/]+\.jsonl|PROVENANCE\.md)$' | while read -r pf; do git show "$sha:$pf" > "$priv/$(printf '%s' "$pf" | tr '/' '_')" 2>/dev/null; done
priv_state=$(python3 -I - "$priv" "$XDG_STATE_HOME/agent-ops/coordinator-thread-id" "$real_user" "$real_home_name" "${main_stewards:-}" "${OBL_OPEN_DENY_FILE:-}" <<'PY'
import sys, os, re, glob
pub, coord_file, user, home_name, main_id, deny_file = sys.argv[1:7]
problems, ids = [], []
if os.path.isfile(coord_file):
    ids.append(open(coord_file, encoding="utf8").read().strip())
ids.append(main_id)
for name in (user, home_name):
    if len(name) >= 3 and name not in ("home", "root", "tmp"): ids.append(name)
ids.append("coordinator-workspace")
if deny_file:
    if os.path.isfile(deny_file): ids += [l.strip() for l in open(deny_file, encoding="utf8") if l.strip()]
    else: problems.append("deny file named but missing")
ids = [i for i in ids if i]
pats = {"home path": r"/home/", "users path": r"/Users/", "uuid shape": r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "mcp prefix": r"mcp:", "line reference": r"\.jsonl:[0-9]+"}
files = sorted(glob.glob(os.path.join(pub, "*")))
if not files: problems.append("no public replay files at the ref")
for path in files:
    text = open(path, encoding="utf8", errors="replace").read()
    name = os.path.basename(path)
    for label, pat in pats.items():
        if re.search(pat, text): problems.append("%s in %s" % (label, name))
    for i in ids:
        if i in text: problems.append("private identifier in %s" % name)
print("; ".join(problems) or "ok")
PY
)
if [ "$priv_state" = ok ]; then ok PRIVACY
else bad PRIVACY "${priv_state:-no output}"; fi
# I1 is the live installation check. The Trust lead observes it after the approved apply, so it is printed apart and does not count in the scratch totals.
echo "LIVE I1 not run by this driver: observed by the Trust lead after the approved apply."

echo "TOTALS pass=$pass fail=$fail"
[ "$fail" = 0 ]

#!/bin/sh
# Build and test Blood packages in this repository (tests/blood/smoke plus every package under blood/*).
# Usage: scripts/blood-check.sh [--vm-only]
# Installs pinned blood from scripts/ci-tool-pins.txt into a reusable cache folder when BLOOD_BIN is not set.
# Writes all Blood caches/outputs outside the checkout so git status stays clean.
# Appends one structured JSONL record to $XDG_STATE_HOME/blood/check.jsonl.
set -eu

vm_only=0
while [ $# -gt 0 ]; do
  case "$1" in
    --vm-only) vm_only=1; shift ;;
    -*) echo "[blood-check] ERROR: unknown option: $1" >&2; exit 2 ;;
    *) echo "[blood-check] ERROR: unexpected argument: $1" >&2; exit 2 ;;
  esac
done

repo=$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd)
pins="${CI_TOOL_PINS:-$repo/scripts/ci-tool-pins.txt}"
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/blood"
log_file="$state_dir/check.jsonl"
start_ms=$(python3 -c 'import time; print(int(time.time() * 1000))')
run_id=$(python3 -c 'import uuid; print(uuid.uuid4())')

log_record() {
  _outcome=$1 _ver=$2 _pkgs=$3 _err=$4
  python3 - "$log_file" "$run_id" "$_outcome" "$_ver" "$_pkgs" "$_err" "$vm_only" "$start_ms" <<'PY' 2>/dev/null || true
import datetime, json, os, sys, time
log_file, run_id, outcome, ver, pkgs, err, vm_only, start_ms = sys.argv[1:9]
os.makedirs(os.path.dirname(log_file), exist_ok=True)
row = {
    "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "id": run_id,
    "action": "blood_check",
    "outcome": outcome,
    "vm_only": vm_only == "1",
    "blood_version": ver,
    "packages": [x for x in pkgs.split() if x],
    "duration_ms": max(0, int(time.time() * 1000) - int(start_ms)),
}
if err:
    row["error"] = err
with open(log_file, "a", encoding="utf-8") as f:
    f.write(json.dumps(row, sort_keys=True) + "\n")
PY
}

scratch=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/blood-check.XXXXXX")
trap 'rm -rf "$scratch"' EXIT

blood_bin="${BLOOD_BIN:-}"
if [ -z "$blood_bin" ]; then
  blood_ver_pin=$(awk '$1 == "blood" { print $2; exit }' "$pins")
  [ -n "$blood_ver_pin" ] || { echo "[blood-check] ERROR: no blood pin in $pins" >&2; log_record "failed" "" "" "no blood pin"; exit 1; }
  if [ -n "${XDG_CACHE_HOME:-${HOME:-}}" ]; then
    cache_root="${XDG_CACHE_HOME:-$HOME/.cache}/dotfiles-ci/blood-$blood_ver_pin-$(uname -s)-$(uname -m)"
  else
    cache_root="$scratch/blood-tool"
  fi
  if [ ! -x "$cache_root/blood" ]; then
    mkdir -p "$(dirname "$cache_root")"
    part=$(mktemp -d "$(dirname "$cache_root")/.blood-part.XXXXXX")
    if ! sh "$repo/scripts/ci-install-tool.sh" blood "$part"; then
      rm -rf "$part"
      log_record "failed" "" "" "ci-install-tool blood failed"
      exit 1
    fi
    if ! mv "$part" "$cache_root" 2>/dev/null; then
      if [ ! -x "$cache_root/blood" ]; then
        rm -rf "$cache_root"
        mv "$part" "$cache_root"
      else
        rm -rf "$part"
      fi
    fi
  fi
  blood_bin="$cache_root/blood"
fi

[ -x "$blood_bin" ] || { echo "[blood-check] ERROR: blood binary not executable: $blood_bin" >&2; log_record "failed" "" "" "blood not executable"; exit 1; }
blood_ver=$("$blood_bin" --version 2>/dev/null | head -n 1 || true)
echo "[blood-check] toolchain: $blood_ver ($blood_bin)"

if [ "$vm_only" -eq 0 ]; then
  cc="${BLOOD_CC:-clang}"
  if ! command -v "$cc" >/dev/null 2>&1 && [ ! -x "$cc" ]; then
    msg="clang 16+ is required for native Blood builds ($cc not found)"
    echo "[blood-check] ERROR: $msg" >&2
    log_record "failed" "$blood_ver" "" "$msg"
    exit 1
  fi
  major=$("$cc" --version 2>/dev/null | awk '/clang version [0-9]+/ { for (i=1; i<=NF; i++) if ($i=="version" && (i+1)<=NF) { split($(i+1), a, "."); print a[1]; exit } }' || true)
  case "$major" in
    ''|*[!0-9]*)
      msg="could not determine clang major version from $cc"
      echo "[blood-check] ERROR: $msg" >&2
      log_record "failed" "$blood_ver" "" "$msg"
      exit 1
      ;;
  esac
  if [ "$major" -lt 16 ]; then
    msg="clang $major is too old (Blood requires clang 16+)"
    echo "[blood-check] ERROR: $msg" >&2
    log_record "failed" "$blood_ver" "" "$msg"
    exit 1
  fi
  echo "[blood-check] C compiler: $cc (clang $major)"
fi

pkg_dirs="$repo/tests/blood/smoke"
if [ -d "$repo/blood" ]; then
  for dir in "$repo/blood"/*; do
    [ -d "$dir" ] || continue
    [ -f "$dir/package.blood" ] || continue
    pkg_dirs="$pkg_dirs $dir"
  done
fi

checked=""
for dir in $pkg_dirs; do
  rel=${dir#"$repo/"}
  slug=$(printf '%s' "$rel" | tr '/.' '__')
  db="$scratch/db-$slug"
  mkdir -p "$db"
  echo "[blood-check] checking $rel"
  if ! (cd "$dir" && "$blood_bin" --db "$db" check); then
    log_record "failed" "$blood_ver" "$checked" "blood check failed in $rel"
    exit 1
  fi
  if [ "$vm_only" -eq 1 ]; then
    if ! (cd "$dir" && "$blood_bin" --db "$db" test --engine vm); then
      log_record "failed" "$blood_ver" "$checked" "blood test --engine vm failed in $rel"
      exit 1
    fi
  else
    if ! (cd "$dir" && "$blood_bin" --db "$db" test); then
      log_record "failed" "$blood_ver" "$checked" "blood test failed in $rel"
      exit 1
    fi
    out_exe="$scratch/bin-$slug"
    if ! (cd "$dir" && "$blood_bin" --db "$db" build --release -o "$out_exe"); then
      log_record "failed" "$blood_ver" "$checked" "blood build failed in $rel"
      exit 1
    fi
    if [ "$rel" = "tests/blood/smoke" ]; then
      got=$("$out_exe")
      if [ "$got" != "blood-smoke ok" ]; then
        msg="smoke binary printed unexpected output: $got"
        echo "[blood-check] ERROR: $msg" >&2
        log_record "failed" "$blood_ver" "$checked" "$msg"
        exit 1
      fi
      echo "[blood-check] smoke binary verified: $got"
    fi
  fi
  checked="$checked $rel"
done

log_record "ok" "$blood_ver" "$checked" ""
echo "[blood-check] PASS:${checked}"

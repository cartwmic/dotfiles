#!/bin/sh
#
# Applies all chezmoi-managed runtime patches to the user's installed
# pi-coding-agent / pi-ai trees. Idempotent. Safe to run on machines
# without pi installed (exits 0, one notice line per skipped patch).
#
# A failing patch does not stop the loop: every patch runs, each failure is named, and the script exits 1
# at the end. It also keeps a failure marker (names of the failed patches) at $PI_PATCH_FAILURE_MARKER, or
# ${XDG_STATE_HOME:-~/.local/state}/pi-patches/failed, which run_after_99_report_pi_patch_failures reads so
# a failed patch run never hides the scripts that come after it. A run where every patch passes removes it.
#
# Some payloads live in Pi git extensions that track their default branch (response-visibility delegates to
# cartwmic/pi-response-visibility). Plain `pi update` leaves extensions alone, so before the loop this script runs
# `pi update --extension <source>` for each source in $PI_PATCH_EXTENSIONS (default: that one). A refresh that fails
# (offline, for example) is a WARN: the installed copy is used and the patch itself says whether it still fits.
#
# It also keeps a record beside that marker, patched-versions: one line per installed Pi that has every patch, "<version> <patch> <patch> ...".
# A version gets its line only after each patch's own --check passed on it with nothing left to do, once all of them were applied; a run that
# skipped (no node, no patches, no Pi) or whose PI_CHEZMOI_PROFILE is not a desktop one (the desktop patches skip themselves) writes none. The
# pi-patch-guard extension warns when the Pi it runs in has no line, and update_pi.sh does not move Pi to a version without one: exit 0 alone
# is not proof.
#
# A private run, on a Pi that is not the live one (update_pi.sh's trial, a proof): set PI_PATCH_HOME, the home folder the patches see and the
# place for the record, the marker and the log, and point the patches where you want with PI_ROOT or their PI_*_PACKAGE. Without PI_PATCH_HOME
# this is the live run: those variables are cleared, so that the live record speaks of the live Pi.
#
# Each run adds one line to agent-ops/pi-patches.jsonl in that state folder: time, version, result (applied, failed, skipped), the patches that
# failed, why.
#
# See: ~/.local/share/chezmoi/dot_local/share/pi-patches/<patch>/README.md

set -eu

SCRIPT_NAME="apply_pi_patches"
PATCHES_ROOT="${PI_PATCHES_ROOT:-$HOME/.local/share/chezmoi/dot_local/share/pi-patches}"
if [ -n "${PI_PATCH_HOME:-}" ]; then
  STATE_HOME="$PI_PATCH_HOME/.local/state"
else
  STATE_HOME="${XDG_STATE_HOME:-$HOME/.local/state}"
  # tests/update-pi fails when a patch reads a variable of this kind that is not cleared here.
  for override in $(env | sed -n 's/^\(PI_[A-Z0-9_]*_PACKAGE\)=.*/\1/p') PI_RESPONSE_VISIBILITY_HELPER PI_ROOT; do unset "$override"; done
fi
STATE_DIR="$STATE_HOME/pi-patches"
FAILURE_MARKER="${PI_PATCH_FAILURE_MARKER:-$STATE_DIR/failed}"
VERSION_RECORD="$STATE_DIR/patched-versions"

log() {
  echo "[$SCRIPT_NAME] $1"
}

log_error() {
  echo "[$SCRIPT_NAME] ERROR: $1" >&2
}

run_result=failed run_why="stopped on an unexpected error" failed_patches="" pi_version=""
log_run() {
  names=""
  for name in $failed_patches; do names="$names${names:+,}\"$name\""; done
  { mkdir -p "$STATE_HOME/agent-ops" &&
    printf '{"time":"%s","action":"apply-pi-patches","version":"%s","result":"%s","failed":[%s],"why":"%s"}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$pi_version" "$run_result" "$names" "$run_why" >> "$STATE_HOME/agent-ops/pi-patches.jsonl"; } 2>/dev/null ||
    log "WARN: this run could not be logged in $STATE_HOME/agent-ops/pi-patches.jsonl"
}
trap log_run EXIT

if ! command -v node >/dev/null 2>&1; then
  log "node not found on PATH — skipping pi patches"
  run_result=skipped run_why="no node"
  exit 0
fi

if [ ! -d "$PATCHES_ROOT" ]; then
  log "no patches directory at $PATCHES_ROOT — skipping"
  run_result=skipped run_why="no patches folder"
  exit 0
fi

# One Pi-installed check, the same locator every patch uses (pi-root.mjs). With no Pi, the
# "applying patch" line is left out, so a skipped patch prints exactly its own notice line.
# If the check itself cannot run, keep the line; the patches then fail or report as they always did.
# It prints Pi's folder and version, or nothing.
pi_present=yes
pi_found=$(node --input-type=module -e 'import { readFileSync } from "node:fs"; import { pathToFileURL } from "node:url"; const { piCodingAgentRoot } = await import(pathToFileURL(process.argv[1]).href); const root = piCodingAgentRoot(); if (root) console.log(JSON.parse(readFileSync(root + "/package.json", "utf8")).version + " " + root);' "$PATCHES_ROOT/pi-root.mjs") || pi_present=unknown
[ -n "$pi_found" ] || [ "$pi_present" = unknown ] || pi_present=no
pi_version=${pi_found%% *}
pi_root=${pi_found#* }
# The real node, not a mise shim: a shim finds no version once PI_PATCH_HOME changes HOME.
NODE=$(node -p process.execPath)

run_patch() { HOME="${PI_PATCH_HOME:-$HOME}" "$NODE" "$@"; }
# in_place <patch.mjs>: its own check passes, and does not count files it would still have to patch (btw-native-session exits 0 with those).
in_place() {
  checked=$(run_patch "$1" --check) || return 1
  case $checked in *'"pendingFiles":'[1-9]*) echo "$checked" >&2; return 1 ;; esac
}

# record_version "<patch> <patch> ...": the patches that Pi verified with, or nothing when it does not have them all. Versions that are no
# longer installed leave the record.
record_version() {
  releases=${pi_root%"/$pi_version/node_modules/"*}
  mkdir -p "$STATE_DIR" && {
    if [ -f "$VERSION_RECORD" ]; then
      while read -r version names; do
        if [ "$version" != "$pi_version" ] && [ -d "$releases/$version" ]; then echo "$version $names"; fi
      done < "$VERSION_RECORD"
    fi
    if [ -n "$1" ]; then echo "$pi_version $1"; fi
  } > "$VERSION_RECORD.new" && mv -f "$VERSION_RECORD.new" "$VERSION_RECORD"
}

# Refresh the Pi extensions whose code the patches delegate to. The sources are the exact strings in Pi's settings packages list
# (.chezmoitemplates/pi_settings_desired), the same on both desktop profiles. Pinned `git:...@sha` sources are not listed here.
# A new response-visibility checkout cannot recognise a Pi tree that the previous checkout patched (the patch text changes between
# helper revisions), so when the refresh moves the checkout, the old checkout's own helper first rolls its patch back (old=pre-refresh
# HEAD, extracted with git archive); the loop below then applies the new one. When the new checkout already recognises the tree there is
# nothing to roll back, and doing it anyway would leave Pi without the patch for a moment.
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
refresh_extension() {
  extension="$1"
  dir="$PI_AGENT_DIR/git/${extension#https://}"
  old=$(git -C "$dir" rev-parse HEAD 2>/dev/null || true)
  log "refreshing Pi extension: $extension"
  if ! pi update --extension "$extension"; then
    log "WARN: could not refresh $extension; using the installed copy"
    return 0
  fi
  new=$(git -C "$dir" rev-parse HEAD 2>/dev/null || true)
  case "$extension" in
    */pi-response-visibility)
      if [ -n "$old" ] && [ "$old" != "$new" ] && [ -f "$PATCHES_ROOT/response-visibility/patch.mjs" ] &&
        ! node "$PATCHES_ROOT/response-visibility/patch.mjs" --check >/dev/null 2>&1; then
        log "response-visibility helper moved ${old%"${old#???????}"} -> ${new%"${new#???????}"}; rolling back its patch with the old helper first"
        old_dir=$(mktemp -d)
        if git -C "$dir" archive "$old" | tar -x -C "$old_dir" &&
          PI_RESPONSE_VISIBILITY_HELPER="$old_dir/bin/core.mjs" node "$PATCHES_ROOT/response-visibility/patch.mjs" --rollback; then
          :
        else
          log "WARN: could not roll back the old response-visibility patch; the patch step below reports whether the tree still fits"
        fi
        rm -rf "$old_dir"
      fi
      ;;
  esac
}
if [ "$pi_present" != no ]; then
  export PATH="$HOME/.local/bin:$HOME/.pi/agent/bin:$PATH"
  for extension in ${PI_PATCH_EXTENSIONS-https://github.com/cartwmic/pi-response-visibility}; do
    if command -v pi >/dev/null 2>&1; then
      refresh_extension "$extension"
    else
      log "WARN: pi not on PATH; not refreshing $extension"
    fi
  done
fi

# Iterate every patch directory containing a patch.mjs.
exit_code=0
for patch_dir in "$PATCHES_ROOT"/*/; do
  [ -d "$patch_dir" ] || continue
  patch_script="${patch_dir}patch.mjs"
  if [ ! -f "$patch_script" ]; then
    continue
  fi

  patch_name=$(basename "$patch_dir")
  if [ "$pi_present" != no ]; then
    log "applying patch: $patch_name"
  fi
  if ! run_patch "$patch_script"; then
    log_error "patch $patch_name failed — see diagnostic above"
    exit_code=1
    failed_patches="$failed_patches $patch_name"
  fi
done

# Every patch ran; now ask each one whether it is in place, after all of them, because several edit the same files.
if [ "$pi_present" = yes ]; then
  verified=""
  for patch_dir in "$PATCHES_ROOT"/*/; do
    [ -f "${patch_dir}patch.mjs" ] || continue
    patch_name=$(basename "$patch_dir")
    case " $failed_patches " in *" $patch_name "*) continue ;; esac
    if in_place "${patch_dir}patch.mjs"; then
      verified="${verified:+$verified }$patch_name"
    else
      log_error "patch $patch_name ran but does not verify — see diagnostic above"
      exit_code=1
      failed_patches="$failed_patches $patch_name"
    fi
  done
  run_why=""
  case "${PI_CHEZMOI_PROFILE:-}" in
    personal | axon-work-computer) ;;
    *) verified="" run_why="not a desktop profile, so not in the record" ;;
  esac
  [ "$exit_code" -eq 0 ] || verified=""
  record_version "$verified" || log "WARN: could not write $VERSION_RECORD"
  [ "$exit_code" -ne 0 ] || run_result=applied
elif [ "$pi_present" = no ]; then
  run_result=skipped run_why="Pi is not installed"
else
  run_why="could not find out which Pi is installed, so nothing was checked"
  [ "$exit_code" -ne 0 ] || run_result=applied
fi

if [ "$exit_code" -ne 0 ]; then
  log_error "failed patches:$failed_patches — fix them, then run: mise run apply-pi-patches"
  mkdir -p "$(dirname "$FAILURE_MARKER")"
  printf '%s\n' "$failed_patches" > "$FAILURE_MARKER"
else
  rm -f "$FAILURE_MARKER"
fi
exit "$exit_code"

#!/bin/sh
# Retire the separate agent Chrome login unit (agent-chrome.service) on personal Linux. One run per host (chezmoi run_once).
# Personal Linux only (.chezmoiignore): the work Mac has no systemd. .chezmoiremove deletes the unit file before this runs, so the
# unit is also checked through systemd's own record (LoadState).
# The agent Chrome PROFILE (~/.local/share/agent-chrome-profile: sign-ins, cookies) is never touched here. Deleting it is a separate ask.
#
# What it does, in order. Any failure stops it with a non-zero exit, so the next apply retries:
#   1. Skips unless this is Linux.
#   2. Works out whether the unit is still there: its unit file, a wants symlink, or systemd still knowing it (LoadState not not-found).
#      .chezmoiremove may already have deleted the unit file, so systemd's own record is checked too.
#   3. With a systemd user manager: stops it (standalone, so it works without the unit file), refuses to go on if it is still active,
#      disables it, removes the unit file and wants symlinks, and reloads systemd.
#   4. With no systemd user manager: removes any stray unit file or wants symlink and stops there.
# Every run appends one JSON line to $XDG_STATE_HOME/agent-harness/retire-agent-chrome.jsonl on exit (outcome: retired, retired-no-systemd, noop or error).
# Test hook: none. Tests put a fake systemctl first on PATH and a scratch HOME.
set -eu

log() { printf '[retire_agent_chrome] %s: %s\n' "$1" "$2"; }
unit=agent-chrome.service
dir="$HOME/.config/systemd/user"
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness"
log_file="$state_dir/retire-agent-chrome.jsonl"
script=run_once_after_78_retire_agent_chrome.sh
outcome=
err=

[ "$(uname -s)" = Linux ] || exit 0

now_ms() {
  ms=$(date +%s%3N 2>/dev/null || :)
  case "$ms" in
    ''|*[!0-9]*) printf '%s000' "$(date +%s)" ;;
    *) printf '%s' "$ms" ;;
  esac
}
json_str() { printf '%s' "$1" | tr -d '\n\r' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }
start_ms=$(now_ms)

record() {
  st=$?
  trap - EXIT
  if [ -z "$outcome" ]; then
    if [ "$st" -eq 0 ]; then outcome=noop; else outcome=error; err="failed with status $st"; fi
  fi
  end_ms=$(now_ms)
  if (umask 077 && mkdir -p "$state_dir") 2>/dev/null; then
    printf '{"ts":"%s","duration_ms":%s,"event":"retire-agent-chrome","outcome":"%s","script":"%s","error":"%s"}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$((end_ms - start_ms))" "$outcome" "$script" "$(json_str "$err")" \
      >> "$log_file" 2>/dev/null || :
  fi
  exit "$st"
}
trap record EXIT

fail() { outcome=error; err="$1"; log ERROR "$1"; exit 1; }

# Unit file and wants symlinks that exist on disk (a dangling symlink counts).
artifacts_present() {
  [ -e "$dir/$unit" ] || [ -L "$dir/$unit" ] && return 0
  for link in "$dir"/*.wants/"$unit"; do
    if [ -e "$link" ] || [ -L "$link" ]; then return 0; fi
  done
  return 1
}
remove_artifacts() {
  rm -f "$dir/$unit"
  for link in "$dir"/*.wants/"$unit"; do
    if [ -e "$link" ] || [ -L "$link" ]; then rm -f "$link"; fi
  done
}

manager=0
if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  manager=1
fi

if [ "$manager" -ne 1 ]; then
  if artifacts_present; then
    remove_artifacts
    outcome=retired-no-systemd
    log INFO "no systemd user manager here; removed the stray $unit files"
  else
    outcome=noop
  fi
  exit 0
fi

# systemd knows the unit if it is active, enabled, listed, or has a LoadState other than not-found (a record left after the unit file went).
known=0
if systemctl --user is-active --quiet "$unit" || systemctl --user is-enabled --quiet "$unit" 2>/dev/null; then known=1; fi
load_state=$(systemctl --user show -p LoadState --value "$unit" 2>/dev/null || :)
case "$load_state" in ''|not-found) ;; *) known=1 ;; esac
if artifacts_present; then known=1; fi
if [ "$known" -ne 1 ]; then
  outcome=noop
  log INFO "$unit is not installed here; nothing to retire"
  exit 0
fi

# Stop first, on its own: "disable --now" fails before it stops the unit when the unit file is already gone.
systemctl --user stop "$unit" >/dev/null 2>&1 || :
if systemctl --user is-active --quiet "$unit"; then
  fail "$unit is still active after stop; run: systemctl --user stop $unit, then apply again"
fi
systemctl --user disable "$unit" >/dev/null 2>&1 || :
remove_artifacts
systemctl --user daemon-reload || fail "systemctl --user daemon-reload failed"
outcome=retired
log INFO "retired $unit: stopped, disabled and unit file removed. The agent Chrome profile (~/.local/share/agent-chrome-profile) is kept."

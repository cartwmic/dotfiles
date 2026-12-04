#!/bin/sh
# Retires the daily schedules-check systemd timer (retired 2026-12-04, Phase 4 Slice 3): every schedule now lives in the native T3 workflows and
# ~/.config/agent-harness/schedule-approvals.yaml, watched by watchdog-hourly, so the coordinator's `schedules check` has nothing left to check and
# must never run again. Stops and disables schedules-check.timer and removes both units on a host that still has them, and reloads systemd.
# .chezmoiignore skips this script on a host with no schedules-check.timer left, so it does nothing there. Prune this script, its ignore line
# and its test once every machine has applied.
# The T3 pin check (t3_pin_check.py --notify) used to run as this unit's ExecStopPost; it has no scheduler now (docs/t3-link-renew.md, "What the retirement dropped").
#
# Fails (and so fails the apply) when the timer will not stop: chezmoi records a run_onchange script only when it succeeds, so the next apply
# tries again. A host with no systemd user manager (a container, WSL without systemd) has nothing loaded: a notice and a clean exit.
set -eu
log() { printf '[retire_schedules_check_timer] %s: %s\n' "$1" "$2"; }

[ "$(uname -s)" = Linux ] || exit 0
if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user show-environment >/dev/null 2>&1; then
  log INFO "no systemd user manager here; schedules-check.timer not changed"
  exit 0
fi
dir="$HOME/.config/systemd/user"
systemctl --user disable --now schedules-check.timer >/dev/null 2>&1 || :
if systemctl --user is-active --quiet schedules-check.timer; then
  log ERROR "could not stop schedules-check.timer; try: systemctl --user disable --now schedules-check.timer, then chezmoi apply again"
  exit 1
fi
rm -f "$dir/schedules-check.service" "$dir/schedules-check.timer"
systemctl --user daemon-reload
log INFO "schedules-check.timer is stopped and its units removed; the T3 watchdog and the approvals file replace it"

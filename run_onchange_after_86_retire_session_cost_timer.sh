#!/bin/sh
# Retires the daily session-cost systemd timer (retired 2026-12-22): the cost reports are gone. Stops and disables session-cost.timer, then removes both units and reloads
# systemd, on a host that still has them. The command and its code go through .chezmoiremove; what they collected stays (~/.local/state/token-efficiency and
# ~/.local/share/token-efficiency-snapshots). The timer's last step, the daily copy of the landing log, has its own timer now (landing-log-copy.timer, script 87).
# .chezmoiignore skips this script on a host with no session-cost.timer left, so it does nothing there. Prune this script, its ignore line, its .chezmoiremove entries
# and its test once every machine has applied.
#
# Fails (and so fails the apply) when the timer will not stop: chezmoi records a run_onchange script only when it succeeds, so the next apply
# tries again. A host with no systemd user manager (a container, WSL without systemd) has nothing loaded: a notice and a clean exit.
set -eu
log() { printf '[retire_session_cost_timer] %s: %s\n' "$1" "$2"; }

[ "$(uname -s)" = Linux ] || exit 0
if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user show-environment >/dev/null 2>&1; then
  log INFO "no systemd user manager here; session-cost.timer not changed"
  exit 0
fi
dir="$HOME/.config/systemd/user"
systemctl --user disable --now session-cost.timer >/dev/null 2>&1 || :
if systemctl --user is-active --quiet session-cost.timer; then
  log ERROR "could not stop session-cost.timer; try: systemctl --user disable --now session-cost.timer, then chezmoi apply again"
  exit 1
fi
rm -f "$dir/session-cost.service" "$dir/session-cost.timer"
systemctl --user daemon-reload
# The bytecode Python left beside the old code (.chezmoiignore hides it from .chezmoiremove). rmdir takes a folder only when nothing is left in it.
code="$HOME/.local/share/token-efficiency"
rm -f "$code"/__pycache__/*.pyc
rmdir "$code/__pycache__" "$code" 2>/dev/null || :
log INFO "session-cost.timer is stopped and its units removed"

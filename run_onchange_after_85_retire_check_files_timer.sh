#!/bin/sh
# Retires check-files.timer (retired 2026-12-24): nothing looks at the files of the safety checks every ten minutes any more. Stops and disables the timer, then removes
# both units, its saved state and the compiled copies of its code, and reloads systemd, on a host that still has them. The code goes through .chezmoiremove; the logs stay.
# .chezmoiignore skips this script on a host with no check-files.timer left, so it does nothing there. Prune this script, its ignore line, its .chezmoiremove entries
# and its test once every machine has applied.
#
# Fails (and so fails the apply) when the timer will not stop: chezmoi records a run_onchange script only when it succeeds, so the next apply
# tries again. A host with no systemd user manager (a container, WSL without systemd) has nothing loaded: a notice and a clean exit.
set -eu
log() { printf '[retire_check_files_timer] %s: %s\n' "$1" "$2"; }

[ "$(uname -s)" = Linux ] || exit 0
if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user show-environment >/dev/null 2>&1; then
  log INFO "no systemd user manager here; check-files.timer not changed"
  exit 0
fi
dir="$HOME/.config/systemd/user"
systemctl --user disable --now check-files.timer >/dev/null 2>&1 || :
if systemctl --user is-active --quiet check-files.timer; then
  log ERROR "could not stop check-files.timer; try: systemctl --user disable --now check-files.timer, then chezmoi apply again"
  exit 1
fi
rm -f "$dir/check-files.service" "$dir/check-files.timer"
systemctl --user daemon-reload
rm -f "$HOME/.local/share/agent-harness/hooks/__pycache__"/check_files*.pyc "$HOME/.local/state/agent-harness/check-files.json"   # .chezmoiignore hides these from .chezmoiremove
log INFO "check-files.timer is stopped and its units removed"

#!/bin/sh
# Keeps the one shared copy of the Plane tools on (docs/plane-shared.md). Only on omarchy (.chezmoiignore).
# Runs at every full apply, and after a dotfiles-apply of only some paths when a file of the shared copy is among them (its NEEDED_SCRIPTS). It comes after the files and
# the lists, and does nothing when the shared copy is on and unchanged, or when this computer is set to off.
# The first time, the lists keep the start command until the shared copy has answered, so a session that begins during the apply has Plane either way.
# A shared copy that does not answer never fails the apply: it is said here and in the log, and the next full apply tries again (a run_onchange script would not).
set -eu
if ! systemctl --user show-environment >/dev/null 2>&1; then
  echo "[plane_shared] INFO: no systemd user manager here; every session keeps its own copy of the Plane tools"
  exit 0
fi
timeout --kill-after=10 240 "$HOME/.local/bin/plane-shared" apply ||
  echo "[plane_shared] WARN: the shared copy of the Plane tools is not as this computer is set; the next full apply tries again, or run plane-shared on, or off (see: plane-shared status)"

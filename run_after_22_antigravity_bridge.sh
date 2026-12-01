#!/bin/sh
#
# Runs after every apply on the desktop (run_after, not run_onchange; the agent host pod never runs it, so the launch shim bridges there: ~/.local/share/agy-shim/bin/agy): bridges T3's antigravity instances to the harness files in ~/.gemini and shares the login.
# T3 creates an instance's private profile folder the first time the instance starts, which is no input of script 20 (run_onchange), so a profile
# made after the last harness change would stay unbridged. The bridge is cheap and logs only what it changes (~/.local/state/antigravity-bridge/log.jsonl).
# Personal profile only (.chezmoiignore). It never fails the apply. See dot_local/user_scripts/executable_antigravity_bridge.py and the README, "Antigravity".
set -eu

BRIDGE="$HOME/.local/user_scripts/antigravity_bridge.py"
if [ ! -f "$BRIDGE" ] || ! command -v python3 >/dev/null 2>&1; then
  echo "[antigravity_bridge] INFO: bridge or python3 not found, skipping"
  exit 0
fi
python3 "$BRIDGE" || echo "[antigravity_bridge] WARN: the bridge failed; see ~/.local/state/antigravity-bridge/log.jsonl" >&2
exit 0

#!/bin/sh
# No pinned tool supplies workflows. A leftover mise shim shadows the kit link in agent shells.
set -eu
shim="${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}/shims/workflows"
[ -e "$shim" ] || [ -L "$shim" ] || exit 0
rm -f "$shim"
printf '[retire_workflows_shim] INFO: removed %s\n' "$shim"

state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness"
if (umask 077 && mkdir -p "$state_dir") 2>/dev/null; then
  printf '{"ts":"%s","event":"workflows-shim-retired","count":1,"script":"67_retire_workflows_shim"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$state_dir/retire-workflows-shim.jsonl" 2>/dev/null || true
fi

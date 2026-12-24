#!/bin/sh
# Remove the Rust `lean-change` from a machine where the agent kit is enabled (personal): the kit's `change` command replaces it.
# It takes away what an earlier apply left that chezmoi does not manage: the `lean-change` kit wrapper, mise's `lean-change` shim and the Loop Engine importer
# (.chezmoiremove cannot take that one: the work computer still gets it, and chezmoi skips a removal it also ignores). The old skill
# folder and the links to it are not handled here: .chezmoiremove removes the folder on apply, and apply_harness_config.sh
# (run by script 21 on every apply) prunes the dangling links in each agent's skills folder.
# It touches nothing but those three files, and does nothing, quietly, where there is none (a new machine, or a second run). .chezmoiignore leaves it out
# where the kit is not enabled (the work profile keeps the Rust `lean-change`). One JSON line per run that removed something goes to
# $XDG_STATE_HOME/agent-harness/retire-rust-lean-change.jsonl.
# chezmoi records a run_once script only when it succeeds, so a failed removal fails the apply and the next apply runs this again. This file changed
# when the importer retired (2026-12-24), so chezmoi runs it once more on every machine that has the kit; that run is harmless when all are gone.
set -eu
log() { printf '[retire_rust_lean_change] %s: %s\n' "$1" "$2"; }

wrapper="$HOME/.local/share/agent-kit/bin/lean-change"
shim="${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}/shims/lean-change"
importer="$HOME/.local/user_scripts/import_release_skills.py"
removed=

for file in "$wrapper" "$shim" "$importer"; do
  if [ -e "$file" ] || [ -L "$file" ]; then
    rm -f "$file"
    removed="$removed $file"
  fi
done

[ -n "$removed" ] || exit 0
for path in $removed; do log INFO "removed $path"; done
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness"
if (umask 077 && mkdir -p "$state_dir") 2>/dev/null; then
  printf '{"ts":"%s","event":"rust-lean-change-retired","count":%s,"script":"64_retire_rust_lean_change_skill"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(printf '%s\n' $removed | wc -l | tr -d ' ')" >> "$state_dir/retire-rust-lean-change.jsonl" 2>/dev/null || true
fi

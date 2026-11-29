#!/bin/sh
# Remove the Rust `lean-change` from a machine where the agent kit is enabled (personal): the kit's `change` command and the `using-change` skill replace it.
# It takes away what an earlier apply left: the `lean-change` kit wrapper, the old skill folder with the links to it in each agent's skills folder, and mise's
# `lean-change` shim. A .chezmoiremove entry cannot do the skill (chezmoi refuses a path that is both ignored and a source directory), and the shim is not a managed file.
# It touches nothing but those, and does nothing, quietly, where there is none (a new machine). .chezmoiignore leaves it out where the kit is not enabled (the work
# profile keeps the Rust `lean-change`). One JSON line per run that removed something goes to $XDG_STATE_HOME/agent-harness/retire-rust-lean-change.jsonl.
# chezmoi records a run_once script only when it succeeds, so a failed removal fails the apply and the next apply runs this again.
set -eu
log() { printf '[retire_rust_lean_change] %s: %s\n' "$1" "$2"; }

skill="$HOME/.local/share/agent-harness/canonical/skills/using-lean-change-provider"
wrapper="$HOME/.local/share/agent-kit/bin/lean-change"
shim="${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}/shims/lean-change"
removed=

for root in "$HOME/.claude/skills" "$HOME/.codex/skills" "$HOME/.pi/agent/skills" "$HOME/.agents/skills"; do
  link="$root/using-lean-change-provider"
  # only a link into the canonical skill folder: a real directory or another link is not ours
  if [ -L "$link" ] && [ "$(readlink "$link")" = "$skill" ]; then
    rm -f "$link"
    removed="$removed $link"
  fi
done
if [ -d "$skill" ] && [ ! -L "$skill" ]; then
  rm -rf "$skill"
  removed="$removed $skill"
fi
for file in "$wrapper" "$shim"; do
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

#!/bin/sh
#
# Proof that the last `chezmoi apply` left this machine as the repo says. Exit 0 when it did, 1 when it did not.
#
# Plain `chezmoi verify` cannot be used for this: the run_after scripts (75, 90) run on every apply, so chezmoi always lists
# them as pending and exits 1 even right after a clean apply. This checks what a clean apply guarantees instead: every managed file,
# directory and symlink matches the source (`chezmoi verify --exclude=scripts`).
# Run it after `chezmoi apply`:  ~/.local/user_scripts/verify_dotfiles.sh
# Not covered: codex hook trust (script 90 prints its own error) and whether run_onchange scripts ran.

set -e

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

if output=$(chezmoi verify --exclude=scripts 2>&1); then
  echo "[verify_dotfiles] ok: managed files match the source"
  echo "[verify_dotfiles] PASS"
else
  echo "[verify_dotfiles] FAIL: managed files differ from the source; run: chezmoi diff --exclude=scripts" >&2
  [ -z "$output" ] || echo "$output" | head -20 >&2
  echo "[verify_dotfiles] FAILED: this machine does not match the dotfiles; see FAIL lines above" >&2
  exit 1
fi

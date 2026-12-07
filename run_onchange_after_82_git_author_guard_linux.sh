#!/bin/sh
# Wires the pre-push author guard into git on personal Linux (.chezmoiignore): a push whose new commits have a blank or placeholder author or committer is refused.
# Runs when this script changes. The guard is ~/.local/bin/git-author-guard (tracked as dot_local/bin/executable_git-author-guard). Dotfiles manage no git config
# file (see 76_git_credential_linux.sh), so this sets exactly two keys in the user's global git config and nothing else:
#   hook.authorguard.event   = pre-push
#   hook.authorguard.command = ~/.local/bin/git-author-guard   (a literal ~: git runs a hook command through the shell)
# Idempotent: when a key already holds exactly its one value, git is not written to. A key that holds anything else is replaced, including a later empty
# `event =` entry, which git-config(1) says clears a hook. Other hook.* keys are not touched. Needs a git that runs config hooks (2.54 or newer).
# Reproduce by hand:  git config --global --unset-all hook.authorguard.event; git config --global --add hook.authorguard.event pre-push
#                     git config --global --unset-all hook.authorguard.command; git config --global --add hook.authorguard.command '~/.local/bin/git-author-guard'
# Undo:               git config --global --unset-all hook.authorguard.event; git config --global --unset-all hook.authorguard.command
# macOS keeps its own setup (not touched). The work profile has no Linux machine, so it is left out (.chezmoiignore).
set -eu
log() { printf '[git_author_guard_linux] %s: %s\n' "$1" "$2"; }
# One JSON line per key set, in $XDG_STATE_HOME/agent-harness/git-author-guard-linux.jsonl: a time, the key and what it held before. Best effort.
record_set() {
  state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness"
  (umask 077 && mkdir -p "$state_dir") 2>/dev/null || return 0
  esc() { printf '%s' "$1" | tr '\n' ' ' | sed 's/\\/\\\\/g; s/"/\\"/g'; }
  printf '{"ts":"%s","event":"hook-set","key":"%s","before":"%s","after":"%s","script":"82_git_author_guard_linux"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(esc "$1")" "$(esc "$2")" "$(esc "$3")" >> "$state_dir/git-author-guard-linux.jsonl" 2>/dev/null || true
}

[ "$(uname -s)" = Linux ] || exit 0
command -v git >/dev/null 2>&1 || { log INFO "git is not installed; nothing to set"; exit 0; }

set_exact() {   # $1 key, $2 its one value
  # The trailing "." keeps $(...) from stripping a final empty entry, so an `event =` that clears the hook reads as different.
  have=$({ git config --global --get-all "$1" 2>/dev/null || true; printf .; })
  [ "$have" = "$(printf '%s\n.' "$2")" ] && return 0
  git config --global --unset-all "$1" 2>/dev/null || true
  git config --global --add "$1" "$2"
  record_set "$1" "${have%.}" "$2"
  log INFO "set $1"
}
set_exact hook.authorguard.event pre-push
# shellcheck disable=SC2088  # the literal ~ is the value: git's shell expands it when the hook runs
set_exact hook.authorguard.command '~/.local/bin/git-author-guard'

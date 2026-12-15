#!/bin/sh
# check-vouch-pass-string.sh [--root DIR]: fail when code outside vouch names vouch's pass text, "passed at level".
#
# Sign-off is `vouch verify --json` and its `sign_off` field, read through workflow_clients/vouch-sign-off.ts (the TypeScript workflows) or
# hooks/shartifact_vouch.py (the Python hook and the publisher). Comparing the text is the bug that let a waiver go unseen: a constant holding the
# words and a compare on another line, or an .includes test, all name the same text, so the text itself is what is searched for.
# Scanned: code files (*.ts, *.py, *.mjs) under dot_t3/workflows, dot_local/share/agent-harness/hooks and workflow_clients, and every file under dot_local/bin.
# Allowed: vouch itself (dot_local/bin/executable_vouch and dot_local/share/vouch/), which prints the text.
# Exit 0 when none is found; 1 with one line per hit otherwise.
set -eu

root=.
if [ "${1:-}" = "--root" ]; then
  root=${2:?--root needs a folder}
fi
cd "$root"

replacement="read sign_off from vouch verify --json: vouchSignOff in workflow_clients/vouch-sign-off.ts (TypeScript) or shartifact_vouch.check_file (Python)"
status=0

scan() {
  while IFS= read -r file; do
    case "$file" in
      */executable_vouch|dot_local/share/vouch/*) continue ;;
    esac
    if hits=$(grep -n 'passed at level' "$file" 2>/dev/null); then
      printf '%s\n' "$hits" | while IFS= read -r hit; do
        printf 'check-vouch-pass-string: %s:%s: the pass text is compared in code; %s\n' "$file" "${hit%%:*}" "$replacement"
      done
      status=1
    fi
  done
}

{
  find dot_t3/workflows dot_local/share/agent-harness/hooks dot_local/share/agent-harness/workflow_clients -type f \( -name '*.ts' -o -name '*.py' -o -name '*.mjs' \) 2>/dev/null
  find dot_local/bin -type f 2>/dev/null
} | sort -u > "${TMPDIR:-/tmp}/check-vouch-pass-string.$$" || true
scan < "${TMPDIR:-/tmp}/check-vouch-pass-string.$$"
rm -f "${TMPDIR:-/tmp}/check-vouch-pass-string.$$"

if [ "$status" -eq 0 ]; then
  echo "check-vouch-pass-string: no code outside vouch names the pass text"
fi
exit "$status"

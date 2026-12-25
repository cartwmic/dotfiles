#!/bin/sh
# One time on personal desktops: remove already-deployed code files of the Pi terminal extras retired from the personal profile
# (goals, passage review, and prompt inspection), and drop the four retired package entries (status bars, token counters,
# automatic session names, stamps) from ~/.pi/agent/settings.json. The work profile keeps all of them, so .chezmoiignore skips
# this script there and keeps the work copies out of .chezmoiremove.
#
# Always targets $HOME/.pi/agent (the directory chezmoi manages), ignoring PI_CODING_AGENT_DIR so a shell pointed at a separate
# Pi setup never alters that setup or skips the managed home. User data and locally editable config files (sessions, auth,
# token-usage-index-v1.sqlite, pi-sub-bar-settings.json, pi-stamp.json, extensions/auto-session-name.json,
# extensions/goal/config.json, standalone passage-review CLI and data) are preserved untouched; Pi does not load bare JSON files.
#
# Rollback: revert the commit that retired these items and run dotfiles-apply.
set -eu

agent="$HOME/.pi/agent"
state="${XDG_STATE_HOME:-$HOME/.local/state}"
start_s=$(date +%s)
action_id="retire-personal-pi-extras-$(date -u +%Y%m%dT%H%M%SZ)-$$"

log() { printf '[retire_personal_pi_extras] %s\n' "$*" >&2; }

removed_paths=0
removed_names=
removed_pkgs=0

write_log() {
  outcome=$1
  reason=${2:-}
  end_s=$(date +%s)
  dur_ms=$(( (end_s - start_s) * 1000 ))
  log_dir="$state/agent-harness"
  if (umask 077 && mkdir -p "$log_dir") 2>/dev/null; then
    esc_names=$(printf '%s' "$removed_names" | sed 's/\\/\\\\/g; s/"/\\"/g')
    esc_reason=$(printf '%s' "$reason" | sed 's/\\/\\\\/g; s/"/\\"/g')
    printf '{"ts":"%s","action_id":"%s","action":"retire-personal-pi-extras","outcome":"%s","reason":"%s","removed_paths":%d,"removed_names":"%s","removed_packages":%d,"duration_ms":%d}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$action_id" "$outcome" "$esc_reason" "$removed_paths" "$esc_names" "$removed_pkgs" "$dur_ms" \
      >> "$log_dir/retire-personal-pi-extras.jsonl" 2>/dev/null || true
  fi
}

fail() {
  log "ERROR: $1"
  write_log "error" "$1"
  exit 1
}

# Never follow a symlinked ~/.pi or ~/.pi/agent (protects a separate Pi setup symlinked into HOME).
if [ -L "$HOME/.pi" ] || [ -L "$agent" ]; then
  log "skipping cleanup because ~/.pi or ~/.pi/agent is a symlink"
  write_log "ok" "symlinked-agent-dir"
  exit 0
fi

# Remove only managed regular code/doc files of the three retired local extensions; never follow symlinks
# (protects local development checkouts symlinked under extensions/) and leave user-editable config.json intact.
if [ ! -L "$agent/extensions" ]; then
  for dir in "extensions/goal" "extensions/inspect-prompt" "extensions/passage-review"; do
    if [ -L "$agent/$dir" ] || [ ! -d "$agent/$dir" ]; then
      continue
    fi
    case "$dir" in
      extensions/goal)
        files="index.ts helpers.ts helpers.test.ts README.md"
        ;;
      extensions/inspect-prompt)
        files="index.ts helpers.ts index.test.ts profile.test.ts session.ts session.test.ts AGENTS.md README.md"
        ;;
      extensions/passage-review)
        files="index.ts helpers.ts index.test.ts AGENTS.md README.md"
        ;;
    esac
    for name in $files; do
      rel="$dir/$name"
      target="$agent/$rel"
      if [ -f "$target" ] && [ ! -L "$target" ]; then
        rm -f "$target" || fail "could not remove $rel"
        removed_paths=$((removed_paths + 1))
        removed_names="${removed_names:+$removed_names,}$rel"
      fi
    done
    # Remove extension directory only if empty (preserves e.g. extensions/goal/config.json if present).
    rmdir "$agent/$dir" 2>/dev/null || true
  done
fi

# Drop the four retired packages from settings.json (modify_private_settings.json.tmpl only unions desired packages and never drops old ones).
settings="$agent/settings.json"
if [ -f "$settings" ] && [ ! -L "$settings" ]; then
  if ! command -v jq >/dev/null 2>&1; then
    fail "jq is required to update settings.json"
  fi
  if ! jq -s -e 'length == 1 and (.[0] | type) == "object"' "$settings" >/dev/null 2>&1; then
    fail "settings.json is not a valid JSON object; leaving it untouched"
  fi
  dropped='[
    "https://github.com/cartwmic/pi-sub",
    "https://github.com/cartwmic/pi-token-usage",
    "git:github.com/patlux/pi-auto-session-name",
    "https://github.com/patlux/pi-auto-session-name",
    "npm:@narumitw/pi-stamp"
  ]'
  is_dropped='def is_dropped: ((if type == "object" then .source else . end) // "" | sub("@[^@/]+$"; "")) as $s | any($dropped[]; . == $s);'
  removed_pkgs=$(jq -r --argjson dropped "$dropped" "$is_dropped"' [(.packages // [])[] | select(is_dropped)] | length' "$settings") || fail "could not inspect settings.json packages"
  if [ "$removed_pkgs" -gt 0 ]; then
    tmp_file=$(mktemp "${settings}.retire.XXXXXX") || fail "could not create temporary file for settings.json"
    trap 'rm -f "$tmp_file"' EXIT
    chmod 600 "$tmp_file" || fail "could not chmod temporary settings.json"
    end_nl=0
    if [ "$(tail -c 1 "$settings" | wc -l)" -eq 1 ]; then
      end_nl=1
    fi
    out=$(jq --argjson dropped "$dropped" "$is_dropped"' .packages |= map(select(is_dropped | not))' "$settings") || fail "could not rewrite settings.json"
    if [ "$end_nl" -eq 1 ]; then
      printf '%s\n' "$out" > "$tmp_file" || fail "could not write temporary settings.json"
    else
      printf '%s' "$out" > "$tmp_file" || fail "could not write temporary settings.json"
    fi
    jq -s -e 'length == 1 and (.[0] | type) == "object"' "$tmp_file" >/dev/null 2>&1 || fail "rewritten settings.json failed validation"
    mv "$tmp_file" "$settings" || fail "could not replace settings.json"
    trap - EXIT
  fi
fi

if [ "$removed_paths" -gt 0 ] || [ "$removed_pkgs" -gt 0 ]; then
  log "removed $removed_paths code file(s) and $removed_pkgs package entry(ies) from settings.json"
fi

write_log "ok" ""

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

# Remove only managed code/doc files of the three retired local extensions; leave user-editable config.json and other local files intact.
for rel in \
  "extensions/goal/index.ts" \
  "extensions/goal/helpers.ts" \
  "extensions/goal/helpers.test.ts" \
  "extensions/goal/README.md" \
  "extensions/inspect-prompt/index.ts" \
  "extensions/inspect-prompt/helpers.ts" \
  "extensions/inspect-prompt/index.test.ts" \
  "extensions/inspect-prompt/profile.test.ts" \
  "extensions/inspect-prompt/session.ts" \
  "extensions/inspect-prompt/session.test.ts" \
  "extensions/inspect-prompt/AGENTS.md" \
  "extensions/inspect-prompt/README.md" \
  "extensions/passage-review/index.ts" \
  "extensions/passage-review/helpers.ts" \
  "extensions/passage-review/index.test.ts" \
  "extensions/passage-review/AGENTS.md" \
  "extensions/passage-review/README.md"; do
  target="$agent/$rel"
  if [ -e "$target" ] || [ -L "$target" ]; then
    rm -f "$target" || fail "could not remove $rel"
    removed_paths=$((removed_paths + 1))
    removed_names="${removed_names:+$removed_names,}$rel"
  fi
done

# Remove extension directories only if empty (preserves e.g. extensions/goal/config.json if present).
for dir in "extensions/goal" "extensions/inspect-prompt" "extensions/passage-review"; do
  if [ -d "$agent/$dir" ]; then
    rmdir "$agent/$dir" 2>/dev/null || true
  fi
done

# Drop the four retired packages from settings.json (modify_private_settings.json.tmpl only unions desired packages and never drops old ones).
settings="$agent/settings.json"
if [ -f "$settings" ]; then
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
  removed_pkgs=$(jq -r --argjson dropped "$dropped" "$is_dropped"' [(.packages // [])[] | select(is_dropped)] | length' "$settings")
  if [ "$removed_pkgs" -gt 0 ]; then
    tmp_file=$(mktemp "${settings}.retire.XXXXXX") || fail "could not create temporary file for settings.json"
    trap 'rm -f "$tmp_file"' EXIT
    end_nl=0
    [ "$(tail -c 1 "$settings" | wc -l)" -eq 1 ] && end_nl=1
    (
      umask 077
      out=$(jq --argjson dropped "$dropped" "$is_dropped"' .packages |= map(select(is_dropped | not))' "$settings")
      printf '%s' "$out" > "$tmp_file"
      [ "$end_nl" -eq 0 ] || printf '\n' >> "$tmp_file"
    ) || fail "could not rewrite settings.json"
    chmod 600 "$tmp_file" || fail "could not chmod temporary settings.json"
    mv "$tmp_file" "$settings" || fail "could not replace settings.json"
    trap - EXIT
  fi
fi

if [ "$removed_paths" -gt 0 ] || [ "$removed_pkgs" -gt 0 ]; then
  log "removed $removed_paths code file(s) and $removed_pkgs package entry(ies) from settings.json"
fi

write_log "ok" ""

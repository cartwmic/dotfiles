#!/bin/sh
# One time on personal desktops: remove already-deployed copies of the Pi terminal extras retired from the personal profile
# (status bars, token counters, automatic session names, stamps, goals, passage review, and prompt inspection), and drop their
# entries from ~/.pi/agent/settings.json. The work profile keeps all of them, so .chezmoiignore skips this script there and
# keeps the work copies out of .chezmoiremove. User data (sessions, auth, token-usage-index-v1.sqlite, standalone passage-review
# CLI and data) is never touched.
#
# Rollback: revert the commit that retired these items and run dotfiles-apply.
set -eu

agent=${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}
state=${XDG_STATE_HOME:-$HOME/.local/state}
start_s=$(date +%s)

log() { printf '[retire_personal_pi_extras] %s\n' "$*" >&2; }

removed_paths=0
removed_names=

for rel in \
  "pi-sub-bar-settings.json" \
  "pi-stamp.json" \
  "extensions/auto-session-name.json" \
  "extensions/goal" \
  "extensions/inspect-prompt" \
  "extensions/passage-review"; do
  target="$agent/$rel"
  if [ -e "$target" ] || [ -L "$target" ]; then
    rm -rf "$target"
    removed_paths=$((removed_paths + 1))
    removed_names="${removed_names:+$removed_names,}$rel"
  fi
done

# Drop the four retired packages from settings.json (modify_private_settings.json.tmpl only unions desired packages and never drops old ones).
settings="$agent/settings.json"
removed_pkgs=0
if [ -f "$settings" ]; then
  if ! command -v jq >/dev/null 2>&1; then
    log "ERROR: jq is required to update $settings"
    exit 1
  fi
  if ! jq -s -e 'length == 1 and (.[0] | type) == "object"' "$settings" >/dev/null 2>&1; then
    log "ERROR: $settings is not a valid JSON object; leaving it untouched"
    exit 1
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
    tmp_file=$(mktemp "${settings}.retire.XXXXXX")
    trap 'rm -f "$tmp_file"' EXIT
    end_nl=0
    [ "$(tail -c 1 "$settings" | wc -l)" -eq 1 ] && end_nl=1
    (
      umask 077
      out=$(jq --argjson dropped "$dropped" "$is_dropped"' .packages |= map(select(is_dropped | not))' "$settings")
      printf '%s' "$out" > "$tmp_file"
      [ "$end_nl" -eq 0 ] || printf '\n' >> "$tmp_file"
    )
    chmod 600 "$tmp_file"
    mv "$tmp_file" "$settings"
    trap - EXIT
  fi
fi

if [ "$removed_paths" -gt 0 ] || [ "$removed_pkgs" -gt 0 ]; then
  log "removed $removed_paths path(s) and $removed_pkgs package entry(ies) from settings.json"
fi

end_s=$(date +%s)
dur_ms=$(( (end_s - start_s) * 1000 ))
log_dir="$state/agent-harness"
if (umask 077 && mkdir -p "$log_dir") 2>/dev/null; then
  printf '{"ts":"%s","action":"retire-personal-pi-extras","outcome":"ok","removed_paths":%d,"removed_packages":%d,"duration_ms":%d}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$removed_paths" "$removed_pkgs" "$dur_ms" >> "$log_dir/retire-personal-pi-extras.jsonl" 2>/dev/null || true
fi

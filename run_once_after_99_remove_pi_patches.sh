#!/bin/sh
# One time: take our old patches out of Pi. Pi's `update --force` refuses a managed install, and its updater and installer both keep a release
# folder that already exists, so each patched release is installed again here, at the same version, from its own package-lock.json with the same
# `npm ci` Pi's updater runs. The patch records go last, and only when everything is plain: that is why .chezmoiremove does not list them.
# It has the last number because a failure exits 1: no later script is skipped, chezmoi does not count it as done, and the next apply tries again.
# If the removal of the patches is ever undone and then landed again, change this file (a date is enough) so that it runs again.
set -eu

agent=${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}
export PATH="$agent/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH:$HOME/.local/share/mise/shims"
install=$agent/install
state=${XDG_STATE_HOME:-$HOME/.local/state}
pi_package=@earendil-works/pi-coding-agent
question_box=$agent/npm/node_modules/@juicesharp/rpiv-ask-user-question

# For every npm here, Pi's own too. Short retries: without a network the apply must not hang for minutes.
export npm_config_fetch_retries=2 npm_config_fetch_retry_mintimeout=1000 npm_config_fetch_retry_maxtimeout=3000
export npm_config_fund=false npm_config_audit=false npm_config_loglevel=error npm_config_progress=false

log() { echo "[remove_pi_patches] $*" >&2; }
patched() { grep -rqsE 'chezmoi-pi-patch|response-visibility-bridge|publishBtwHostSession' "$1"; }
# The question box needs its newest version: it has our patch in it, or it is older than 2.16.0, the first version with our fix.
box_is_old() { patched "$question_box" || jq -e '[(.version // "") | scan("[0-9]+") | tonumber] < [2, 16]' "$question_box/package.json" >/dev/null 2>&1; }

# The new copy is complete and started once before it takes the old one's place, so a failure or a kill leaves the old Pi working.
reinstall_release() {
  version=${1##*/}
  log "installing Pi $version again from plain files"
  mkdir -p "$install/staging" && new=$(mktemp -d "$install/staging/plain-new-XXXXXX") && cp "$1/package.json" "$1/package-lock.json" "$new/" || return 1
  (cd "$new" && npm ci --ignore-scripts --omit=dev --include=optional) >&2 || return 1
  [ "$("$new/node_modules/.bin/pi" --version)" = "$version" ] || return 1
  trap '' HUP INT TERM
  mv "$1" "$install/staging/plain-old-$version" && mv "$new" "$1" || { [ -d "$1" ] || mv "$install/staging/plain-old-$version" "$1"; return 1; }
  trap - HUP INT TERM
  rm -rf "$install/staging/plain-old-$version"
}

failed=
# Killed between the two moves above: the old release goes back.
for old in "$install"/staging/plain-old-*; do
  [ -d "$old" ] || continue
  release=$install/releases/${old##*/plain-old-}
  if [ -d "$release" ]; then rm -rf "$old"; else mv "$old" "$release"; fi
done
for release in "$install"/releases/*; do
  if patched "$release"; then reinstall_release "$release" || failed="$failed Pi-${release##*/}"; fi
done
rm -rf "$install"/staging/plain-new-* || :

# Pi installed with `npm install -g`: npm puts the same version back.
global=$(npm root -g 2>/dev/null)/$pi_package || global=
if [ -d "$global" ] && patched "$global"; then
  version=$(jq -r .version "$global/package.json")
  log "installing the npm copy of Pi $version again"
  npm install -g --ignore-scripts "$pi_package@$version" >&2 || :
  if patched "$global"; then failed="$failed npm-Pi"; fi
fi

# The question box add-on: its newest version has our fix in it. Pi skips an add-on that is already the newest, so the old copy is moved out first.
old=$agent/npm/question-box-old
if [ -d "$old" ]; then rm -rf "$question_box" && mv "$old" "$question_box"; fi
if box_is_old; then
  mv "$question_box" "$old"
  pi update --extension npm:@juicesharp/rpiv-ask-user-question >&2 || :
  if [ -f "$question_box/package.json" ] && ! box_is_old; then rm -rf "$old"
  else rm -rf "$question_box" && mv "$old" "$question_box" && failed="$failed question-box"; fi
fi

# The two packages that do nothing without a patch. The settings merge only adds packages, so they are taken out here, once. Pi stores a package as its
# source, or as an object with a source once one of its parts is switched off; either can end in @ref.
settings=$agent/settings.json
dropped='["https://github.com/cartwmic/pi-btw", "https://github.com/cartwmic/pi-response-visibility"]'
is_dropped='def is_dropped: ((if type == "object" then .source else . end) // "" | sub("@[^@/]+$"; "")) as $s | any($dropped[]; . == $s);'
if [ -f "$settings" ] && jq -e --argjson dropped "$dropped" "$is_dropped"' any(.packages[]?; is_dropped)' "$settings" >/dev/null; then
  (umask 077 && jq --argjson dropped "$dropped" "$is_dropped"' .packages |= map(select(is_dropped | not))' "$settings" >"$settings.plain") && mv "$settings.plain" "$settings"
fi

if [ -n "$failed" ]; then
  log "ERROR: these could not be replaced:$failed. The old copy is still in place and works as before; the next chezmoi apply tries again."
  exit 1
fi
rm -rf "$HOME/.local/state/chezmoi-pi-patches" "$state/pi-patches"

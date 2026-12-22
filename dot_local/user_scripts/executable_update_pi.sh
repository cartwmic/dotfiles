#!/bin/sh
#
# Moves Pi to its newest version only when every patch in ~/.local/share/pi-patches fits it. Otherwise Pi stays on the version it is on,
# patched as it was, and this exits 1 and names the patches that do not fit.
#
# Pi runs this in place of its own updater: `selfUpdateCommand` in ~/.pi/agent/settings.json (.chezmoitemplates/pi_settings_desired), so
# `pi update`, T3's Update button and `mise run update-pi` all come here. To turn it off: enabled = false under [piPatchedUpdate] in
# .chezmoidata.toml, then apply; Pi then updates itself as it ships.
#
# How: in a trial folder beside the live releases, a copy of the current release runs Pi's own updater, and apply_pi_patches.sh patches what
# it installed, with its receipts, its failure marker and its response-visibility checkout in the trial folder too. Only when all of that
# passes does the new release move next to the live ones and current-version get replaced, by one rename. A kill at any point therefore
# leaves current-version naming a release that has every patch. The new and the previous release are kept, older ones are removed, as Pi does.
#
# Needs PI_CHEZMOI_PROFILE (personal or axon-work-computer): the desktop patches skip themselves, and pass, without it.
#
# Output: short progress lines on stdout. A refusal ends stderr with one line "ECODE: plain words", which is the line T3 shows when an update
# fails (it looks for that shape, and shows an npm error line instead if it sees one, so npm's output goes to the log file only).
#   ~/.local/state/pi-patches/update.log       everything the last attempt ran and printed
#   ~/.local/state/agent-ops/pi-update.jsonl   one line per attempt: time, old, new, result (moved, held, current, busy, failed), code, patches, seconds
set -eu

agent="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
install="$agent/install"
state="${XDG_STATE_HOME:-$HOME/.local/state}"
patches="${PI_PATCHES_ROOT:-$HOME/.local/share/pi-patches}"
apply="$HOME/.local/user_scripts/apply_pi_patches.sh"
record="$state/pi-patches/patched-versions"
package=node_modules/@earendil-works/pi-coding-agent
trial="$install/patch-trial"
trial_agent="$trial/.pi/agent"
# What the patches use outside Pi's release: the checkout the response-visibility patch runs from, and the package ask-user-question-render edits.
helper=git/github.com/cartwmic/pi-response-visibility
question=npm/node_modules/@juicesharp/rpiv-ask-user-question

# Pi's updater must not come back here, and no caller may point the patches at another Pi.
unset PI_SELF_UPDATE_COMMAND PI_ROOT
# A T3 service has a short PATH. What the caller has wins; these are the places our other scripts and Pi's launcher look.
data="${XDG_DATA_HOME:-$HOME/.local/share}"
PATH="$PATH:$data/pi-node/current/bin:$data/mise/shims:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export PATH

started=$(date +%s)
old='' new='' result=failed code='' misfits='' locked='' log=/dev/null

say() { echo "[update_pi] $1"; }
stays() { [ -z "$old" ] || printf ' Pi stays on %s.' "$old"; }
# refuse CODE "why": the last thing a failed attempt prints.
refuse() {
  code=$1
  [ "$log" = /dev/null ] || set -- "$1" "$2 Details: $log"
  echo "$1: $2" >&2
  exit 1
}

write_attempt() {
  names=
  for name in $misfits; do names="$names${names:+,}\"$name\""; done
  mkdir -p "$state/agent-ops" &&
    printf '{"time":"%s","old":"%s","new":"%s","result":"%s","code":"%s","patches":[%s],"seconds":%s}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      "$old" "$new" "$result" "$code" "$names" "$(($(date +%s) - started))" >> "$state/agent-ops/pi-update.jsonl"
}
finish() {
  status=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [ "$status" -ne 0 ] && [ -z "$code" ]; then
    code=EFAILED
    echo "EFAILED: the Pi update stopped on an unexpected error.$(stays) Details: $log" >&2
  fi
  [ -z "$locked" ] || rm -rf "$trial" 2>/dev/null || :
  (write_attempt) 2>/dev/null || :
  exit "$status"
}
trap finish EXIT
trap 'refuse EINTR "the Pi update was stopped before it finished.$(stays)"' HUP INT TERM

free_kb() { df -Pk "$install" 2>/dev/null | awk 'NR == 2 { print $4 }'; }
# refuse_step CODE "why": for a step that failed. A full disk or a dead network is the reason worth showing, whichever step met it.
refuse_step() {
  free=$(free_kb) || free=
  if [ "${free:-1024}" -lt 1024 ] || grep -Eqi 'ENOSPC|no space left' "$log"; then
    refuse ENOSPC "the disk is full, so the new Pi could not be prepared.$(stays)"
  fi
  if [ "$1" = EDOWNLOAD ] && grep -Eq 'ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ENETUNREACH|EHOSTUNREACH|ETIMEDOUT|fetch failed|Could not determine latest' "$log"; then
    refuse ENETWORK "could not reach pi.dev or npm to get the new Pi.$(stays)"
  fi
  refuse "$1" "$2"
}
run() { "$@" >> "$log" 2>&1; }

case "${PI_CHEZMOI_PROFILE:-}" in
  personal | axon-work-computer) export PI_CHEZMOI_PROFILE ;;
  *) refuse EPROFILE "PI_CHEZMOI_PROFILE must be personal or axon-work-computer, so that no patch is skipped. Run: mise run update-pi" ;;
esac
if [ -f "$install/managed-install.json" ] && [ -x "$agent/bin/pi" ]; then
  old=$(cat "$install/current-version" 2>/dev/null) || old=
fi
case "$old" in '' | .* | *[!0-9A-Za-z._+-]*) old= ;; esac
[ -n "$old" ] && [ -f "$install/releases/$old/$package/package.json" ] ||
  { old=; refuse ENOTMANAGED "Pi is not a managed install in $install. Run: mise run install-pi"; }
for tool in node npm perl; do
  # Run it: a mise shim is on PATH even when mise has no version to give it.
  "$tool" --version > /dev/null 2>&1 || refuse ENOTOOL "$tool was not found on PATH or does not start.$(stays) Run: mise install"
done
# The patches a new Pi must have, by name. The patch script exits 0 when it finds nothing to do, so an empty list must stop here.
wanted=
for patch in "$patches"/*/patch.mjs; do
  [ -f "$patch" ] || continue
  patch=${patch%/patch.mjs}
  wanted="$wanted ${patch##*/}"
done
if [ -z "$wanted" ] || [ ! -f "$apply" ]; then
  result=held
  refuse ENOPATCHES "there are no patches to put on a new Pi ($patches, $apply).$(stays) Apply the dotfiles first."
fi

# One attempt at a time. The kernel holds this lock for as long as this shell or a command it started has file 9 open, so a killed attempt
# leaves nothing to clean up. macOS has no flock command; perl is on both systems.
(: >> "$install/patch-trial.lock") 2> /dev/null || refuse_step EWRITE "cannot write in $install.$(stays)"
exec 9>> "$install/patch-trial.lock"
lock=0
perl -MFcntl=:flock -we 'open(my $lock, ">>&=", 9) or exit 2; flock($lock, LOCK_EX | LOCK_NB) or exit($!{EWOULDBLOCK} ? 1 : 2)' || lock=$?
case $lock in
  0) ;;
  1) result=busy; refuse EBUSY "another Pi update is already running. Wait for it to finish." ;;
  *) refuse ELOCK "could not lock $install/patch-trial.lock.$(stays)" ;;
esac
locked=1
# The one that held the lock until now may have moved Pi.
old=$(cat "$install/current-version")
mkdir -p "$state/pi-patches" 2> /dev/null || :
if (: > "$state/pi-patches/update.log") 2> /dev/null; then log="$state/pi-patches/update.log"; fi

say "Pi is on $old; preparing a trial copy"
prepare_trial() {
  # A killed attempt leaves its trial behind.
  rm -rf "$trial" &&
    mkdir -p "$trial_agent/bin" "$trial_agent/install/releases" "$trial_agent/${helper%/*}" "$trial_agent/${question%/*}" &&
    cp -p "$agent/bin/pi" "$trial_agent/bin/pi" &&
    cp -p "$install/managed-install.json" "$install/current-version" "$trial_agent/install/" &&
    cp -RPp "$install/releases/$old" "$trial_agent/install/releases/$old" || return 1
  for used in "$helper" "$question"; do
    [ ! -d "$agent/$used" ] || cp -RPp "$agent/$used" "$trial_agent/$used" || return 1
  done
  # Only what `pi update --extension` needs to refresh the helper copy. No selfUpdateCommand here: this Pi must use its own updater.
  printf '{"packages":["https://%s"]}\n' "${helper#git/}" > "$trial_agent/settings.json"
}
run prepare_trial || refuse_step EWRITE "could not prepare a trial copy of Pi.$(stays)"

# Look now: npm can fill the disk without an error, and Pi's updater then removes the broken result, so afterwards the disk looks free again.
# A new Pi is about as large as this one; the half on top is for npm's own cache and the patches' backups (Pi 1.10.0: 169 MB, its cache 27 MB).
free=$(free_kb) || free=
size=$(du -sk "$trial_agent/install/releases/$old" 2> /dev/null | awk '{ print $1 }') || size=
need=$((${size:-0} * 3 / 2))
if [ "${free:-$need}" -lt "$need" ]; then
  refuse ENOSPC "the disk is too full: $((free / 1024)) MB free, and a new Pi needs about $((need / 1024)) MB.$(stays)"
fi

say "downloading the newest Pi into the trial copy"
download() { cd "$trial" && PI_CODING_AGENT_DIR="$trial_agent" "$trial_agent/bin/pi" update --self; }
(run download) || refuse_step EDOWNLOAD "the new Pi could not be downloaded.$(stays)"
found=$(cat "$trial_agent/install/current-version")
if [ "$found" = "$old" ]; then
  result=current
  say "Pi $old is already the newest version"
  exit 0
fi
case "$found" in '' | .* | *[!0-9A-Za-z._+-]*) refuse EDOWNLOAD "Pi's updater installed no usable version.$(stays)" ;; esac
new=$found

say "patching the trial copy of Pi $new"
patch_trial() {
  PI_PATCH_HOME="$trial" PI_CODING_AGENT_DIR="$trial_agent" PI_PATCH_FAILURE_MARKER="$trial/failed" PI_PATCHES_ROOT="$patches" \
    PI_PATCH_EXTENSIONS="https://${helper#git/}" PI_ROOT="$trial_agent/install/releases/$new/$package" sh "$apply"
}
# Exit 0 is not proof: the patch script also exits 0 when it skipped. The line it writes after every patch's own check passed is, and that
# line must name exactly the patches wanted.
if ! run patch_trial || ! grep -qxF "$new$wanted" "$trial/.local/state/pi-patches/patched-versions" 2> /dev/null; then
  result=held
  misfits=$(sed 's/^ *//' "$trial/failed" 2> /dev/null) || misfits=
  [ -n "$misfits" ] || refuse_step EPATCH "the patches could not be put on Pi $new and checked.$(stays)"
  refuse_step EHELD "$(stays | sed 's/^ //') $new does not fit these patches: $(echo "$misfits" | sed 's/ /, /g')."
fi

say "every patch fits; switching Pi to $new"
trap '' HUP INT TERM
switch() {
  # $new is not the live version, so nothing current is removed here. A release of that name is a leftover: of an attempt killed before
  # the last line below, or of an update that did not come through this script.
  rm -rf "$install/releases/$new" &&
    mv "$trial_agent/install/releases/$new" "$install/releases/$new" &&
    { grep -v "^$new " "$record" 2> /dev/null; echo "$new$wanted"; } > "$record.new" && grep -qxF "$new$wanted" "$record.new" &&
    mv -f "$record.new" "$record" &&
    mv -f "$trial_agent/install/current-version" "$install/current-version"
}
if ! run switch; then
  rm -rf "$install/releases/$new"
  # No line for a version that is not installed: Pi's own updater could put it there later, without our patches.
  if grep -q "^$new " "$record" 2> /dev/null; then sed "/^$new /d" "$record" > "$record.new" && mv -f "$record.new" "$record" || :; fi
  refuse_step EWRITE "could not put Pi $new in place.$(stays)"
fi
result=moved

# Pi has moved and has every patch. The rest is upkeep; the next dotfiles apply does it again if it does not finish here.
for release in "$install"/releases/*; do
  case "${release##*/}" in
    "$old" | "$new") ;;
    [0-9]*.[0-9]*.[0-9]*) rm -rf "$release" || : ;;
  esac
done
upkeep() {
  # The live helper checkout follows the one that patched this release, or the patch script could not recognise its own work.
  if [ -d "$agent/$helper/.git" ] && [ "$(git -C "$agent/$helper" rev-parse HEAD)" != "$(git -C "$trial_agent/$helper" rev-parse HEAD)" ]; then
    git -C "$agent/$helper" fetch -q "$trial_agent/$helper" HEAD && git -C "$agent/$helper" reset -q --hard FETCH_HEAD || return 1
  fi
  # Every patch is in place, so this only writes the live receipts and clears an old failure marker.
  PI_CODING_AGENT_DIR="$agent" PI_PATCHES_ROOT="$patches" PI_PATCH_EXTENSIONS="" PI_ROOT="$install/releases/$new/$package" sh "$apply"
}
run upkeep || say "note: the patch receipts could not be written; run: mise run apply-pi-patches (details: $log)"
say "Pi moved from $old to $new with every patch applied"

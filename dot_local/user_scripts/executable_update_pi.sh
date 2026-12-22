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
# it installed, with its receipts, its failure marker and its response-visibility checkout in the trial folder too. The patched trial must
# start, and what the patches need outside the release must be in order on the live files. Only then does the new release move next to the live
# ones and current-version get replaced, by one rename. A kill at any point therefore leaves current-version naming a release that has every
# patch. The new and the previous release are kept, older ones are removed, as Pi does.
#
# Needs PI_CHEZMOI_PROFILE (personal or axon-work-computer): the desktop patches skip themselves, and pass, without it.
#
# Output: short progress lines on stdout. A refusal ends stderr with one line "ECODE: plain words. Run: the command that helps", which is the
# line T3 shows when an update fails (it looks for that shape, and shows an npm error line instead if it sees one, so npm's output goes to the
# log file only).
#   ~/.local/state/pi-patches/update.log       everything the last attempt ran and printed
#   ~/.local/state/agent-ops/pi-update.jsonl   two lines per attempt, with one id: "start" and "end". The end line has old, new, result (moved,
#                                              held, current, busy, failed), code, patches, seconds. A start without an end: it was killed.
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
# The checkout the response-visibility patch runs from. It is not part of Pi's release.
helper=git/github.com/cartwmic/pi-response-visibility
live_helper="$agent/$helper"

# Pi's updater must not come back here, and no caller may point the patches at another package, helper or state folder.
for override in $(env | sed -n 's/^\(PI_[A-Z0-9_]*_PACKAGE\)=.*/\1/p') PI_RESPONSE_VISIBILITY_HELPER PI_ROOT PI_PATCH_HOME PI_PATCH_FAILURE_MARKER \
  PI_SELF_UPDATE_COMMAND; do unset "$override"; done
# A T3 service has a short PATH. What the caller has wins; these are the places our other scripts and Pi's launcher look.
data="${XDG_DATA_HOME:-$HOME/.local/share}"
PATH="$PATH:$data/pi-node/current/bin:$data/mise/shims:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export PATH

started=$(date +%s)
id="$started-$$" attempts="$state/agent-ops/pi-update.jsonl"
old='' new='' result=failed code='' misfits='' locked='' unlogged='' log=/dev/null

say() { echo "[update_pi] $1"; }
stays() { [ -z "$old" ] || printf ' Pi stays on %s.' "$old"; }
# helps ["command"]: the command to print with a refusal. The log is what helps when there is no better one, or shows the details when there is.
helps() { if [ "$log" = /dev/null ]; then echo "${1:-mise run update-pi}"; else echo "${1:+$1 (details: }less '$log'${1:+)}"; fi; }
# refuse CODE "why" ["command that helps"]: the last thing a failed attempt prints.
refuse() {
  code=$1
  echo "$1: $2 Run: $(helps "${3:-}")" >&2
  exit 1
}

# log_event '"start"' or '"end",<more fields>'
log_event() {
  (mkdir -p "$state/agent-ops" && printf '{"time":"%s","id":"%s","event":%s}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$id" "$1" >> "$attempts") 2> /dev/null ||
    [ -n "$unlogged" ] || { unlogged=1; say "note: this attempt cannot be logged in $attempts"; }
}
finish() {
  status=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [ "$status" -ne 0 ] && [ -z "$code" ]; then
    code=EFAILED
    echo "EFAILED: the Pi update stopped on an unexpected error.$(stays) Run: $(helps)" >&2
  fi
  [ -z "$locked" ] || rm -rf "$trial" 2>/dev/null || :
  names=
  for name in $misfits; do names="$names${names:+,}\"$name\""; done
  log_event "$(printf '"end","old":"%s","new":"%s","result":"%s","code":"%s","patches":[%s],"seconds":%s' \
    "$old" "$new" "$result" "$code" "$names" "$(($(date +%s) - started))")" || :
  exit "$status"
}
trap finish EXIT
trap 'refuse EINTR "the Pi update was stopped before it finished.$(stays)" "mise run update-pi"' HUP INT TERM
log_event '"start"'

free_kb() { df -Pk "$install" 2>/dev/null | awk 'NR == 2 { print $4 }'; }
# refuse_step: as refuse, for a step that failed. A full disk or a dead network is the reason worth showing, whichever step met it.
refuse_step() {
  free=$(free_kb) || free=
  if [ "${free:-1024}" -lt 1024 ] || grep -Eqi 'ENOSPC|no space left' "$log"; then
    refuse ENOSPC "the disk is full, so the new Pi could not be prepared.$(stays)" "df -h '$install'"
  fi
  if [ "$1" = EDOWNLOAD ] && grep -Eq 'ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ENETUNREACH|EHOSTUNREACH|ETIMEDOUT|fetch failed|Could not determine latest' "$log"; then
    refuse ENETWORK "could not reach pi.dev or npm to get the new Pi.$(stays) Try again later." "mise run update-pi"
  fi
  refuse "$@"
}
run() { "$@" >> "$log" 2>&1; }

case "${PI_CHEZMOI_PROFILE:-}" in
  personal | axon-work-computer) export PI_CHEZMOI_PROFILE ;;
  *) refuse EPROFILE "PI_CHEZMOI_PROFILE must be personal or axon-work-computer, so that no patch is skipped." "mise run update-pi" ;;
esac
case $PI_CHEZMOI_PROFILE in personal) apply_dotfiles=dotfiles-apply ;; *) apply_dotfiles="chezmoi update" ;; esac
if [ -f "$install/managed-install.json" ] && [ -x "$agent/bin/pi" ]; then
  old=$(cat "$install/current-version" 2>/dev/null) || old=
fi
case "$old" in '' | .* | *[!0-9A-Za-z._+-]*) old= ;; esac
[ -n "$old" ] && [ -f "$install/releases/$old/$package/package.json" ] ||
  { old=; refuse ENOTMANAGED "Pi is not a managed install in $install." "mise run install-pi"; }
for tool in node npm perl; do
  # Run it: a mise shim is on PATH even when mise has no version to give it.
  "$tool" --version > /dev/null 2>&1 && continue
  get="mise install"
  if [ "$tool" = perl ]; then get="sudo apt-get install perl"; ! command -v pacman > /dev/null 2>&1 || get="sudo pacman -S perl"; fi
  refuse ENOTOOL "$tool was not found on PATH or does not start.$(stays)" "$get"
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
  refuse ENOPATCHES "there are no patches to put on a new Pi ($patches, $apply).$(stays)" "$apply_dotfiles"
fi

# One attempt at a time. The kernel holds this lock for as long as this shell or a command it started has file 9 open, so a killed attempt
# leaves nothing to clean up. macOS has no flock command; perl is on both systems.
(: >> "$install/patch-trial.lock") 2> /dev/null || refuse_step EWRITE "cannot write in $install.$(stays)" "ls -ld '$install'"
exec 9>> "$install/patch-trial.lock"
lock=0
perl -MFcntl=:flock -we 'open(my $lock, ">>&=", 9) or exit 2; flock($lock, LOCK_EX | LOCK_NB) or exit($!{EWOULDBLOCK} ? 1 : 2)' || lock=$?
case $lock in
  0) ;;
  1) result=busy; refuse EBUSY "another Pi update is already running. Wait for it to finish." "tail -f '$state/pi-patches/update.log'" ;;
  *) refuse ELOCK "could not lock $install/patch-trial.lock.$(stays)" "ls -l '$install/patch-trial.lock'" ;;
esac
locked=1
# The one that held the lock until now may have moved Pi.
old=$(cat "$install/current-version")
mkdir -p "$state/pi-patches" 2> /dev/null || :
if (: > "$state/pi-patches/update.log") 2> /dev/null; then
  log="$state/pi-patches/update.log"
else
  say "note: what this attempt runs cannot be logged in $state/pi-patches/update.log"
fi

# The live helper checkout has to follow the one that patches the new Pi. It only ever moves forward, over nothing of its owner's.
if [ -e "$live_helper/.git" ]; then
  { changed=$(git --no-optional-locks -C "$live_helper" status --porcelain --untracked-files=no) &&
    unpushed=$(git -C "$live_helper" log --format=%h HEAD --not --remotes); } 2>> "$log" ||
    refuse EHELPER "git cannot read $live_helper.$(stays)" "git -C '$live_helper' status"
  [ -z "$changed" ] || refuse EHELPER "$live_helper has changes that are not committed, and an update would move it.$(stays)" "git -C '$live_helper' status"
  [ -z "$unpushed" ] ||
    refuse EHELPER "$live_helper has commits its remote does not have.$(stays)" "git -C '$live_helper' log --oneline HEAD --not --remotes"
fi

say "Pi is on $old; preparing a trial copy"
prepare_trial() {
  # A killed attempt leaves its trial behind.
  rm -rf "$trial" &&
    mkdir -p "$trial_agent/bin" "$trial_agent/install/releases" "$trial_agent/${helper%/*}" &&
    cp -p "$agent/bin/pi" "$trial_agent/bin/pi" &&
    cp -p "$install/managed-install.json" "$install/current-version" "$trial_agent/install/" &&
    cp -RPp "$install/releases/$old" "$trial_agent/install/releases/$old" || return 1
  [ ! -d "$live_helper" ] || cp -RPp "$live_helper" "$trial_agent/$helper" || return 1
  # Only what `pi update --extension` needs to refresh the helper copy. No selfUpdateCommand here: this Pi must use its own updater.
  printf '{"packages":["https://%s"]}\n' "${helper#git/}" > "$trial_agent/settings.json"
}
run prepare_trial || refuse_step EWRITE "could not prepare a trial copy of Pi.$(stays)" "ls -ld '$install'"

# Look now: npm can fill the disk without an error, and Pi's updater then removes the broken result, so afterwards the disk looks free again.
# A new Pi is about as large as this one; the half on top is for npm's own cache and the patches' backups (Pi 1.10.0: 169 MB, its cache 27 MB).
free=$(free_kb) || free=
size=$(du -sk "$trial_agent/install/releases/$old" 2> /dev/null | awk '{ print $1 }') || size=
need=$((${size:-0} * 3 / 2))
if [ "${free:-$need}" -lt "$need" ]; then
  refuse ENOSPC "the disk is too full: $((free / 1024)) MB free, and a new Pi needs about $((need / 1024)) MB.$(stays)" "df -h '$install'"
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

# hold: the new Pi has its patches, but cannot be made live as it is.
hold() { result=held; refuse_step "$@"; }
starts() { version=$(PI_CODING_AGENT_DIR="$trial_agent" "$trial_agent/bin/pi" --version) && echo "$version" && [ "$version" = "$new" ]; }
run starts || hold ESTART "Pi $new does not start with the patches on it.$(stays)"
same_launcher() { diff "$agent/bin/pi" "$trial_agent/bin/pi" && diff "$install/managed-install.json" "$trial_agent/install/managed-install.json"; }
run same_launcher || hold ELAUNCHER "the update to $new also changes Pi's launcher, which this script does not carry over.$(stays)"

helper_can_follow() {
  [ -e "$live_helper/.git" ] || return 0
  # With what its remote has: else the next update takes the commit this one moved it to for local work, and refuses.
  fitting=$(git -C "$trial_agent/$helper" rev-parse HEAD) &&
    git -C "$live_helper" fetch -q "$trial_agent/$helper" HEAD '+refs/remotes/*:refs/remotes/*' '^refs/remotes/*/HEAD' &&
    git -C "$live_helper" merge-base --is-ancestor HEAD "$fitting" && git -C "$live_helper" update-index -q --refresh &&
    git -C "$live_helper" read-tree -n -m -u HEAD "$fitting"
}
run helper_can_follow || hold EHELPER "$live_helper cannot move forward to the version that fits $new.$(stays)" "git -C '$live_helper' status"

# A patch may edit a live file outside the release, which the trial's own home folder cannot show (ask-user-question-render does). So ask every
# patch once more, on the new release but with the live home folder.
on_live_files() { name=$1; shift; PI_CODING_AGENT_DIR="$trial_agent" PI_ROOT="$trial_agent/install/releases/$new/$package" node "$patches/$name/patch.mjs" "$@"; }
for name in $wanted; do
  run on_live_files "$name" --check || { run on_live_files "$name" && run on_live_files "$name" --check; } || misfits="$misfits${misfits:+ }$name"
done
[ -z "$misfits" ] || hold EHELD "$(stays | sed 's/^ //') $new does not fit these patches: $(echo "$misfits" | sed 's/ /, /g')."

say "every patch fits; switching Pi to $new"
trap '' HUP INT TERM
switch() {
  # $new is not the live version, so nothing current is removed here. A release of that name is a leftover: of an attempt killed before
  # the last line below, or of an update that did not come through this script.
  rm -rf "$install/releases/$new" &&
    mv "$trial_agent/install/releases/$new" "$install/releases/$new" &&
    { grep -v "^$new " "$record" 2> /dev/null; echo "$new$wanted"; } > "$record.update" && grep -qxF "$new$wanted" "$record.update" &&
    mv -f "$record.update" "$record" &&
    mv -f "$trial_agent/install/current-version" "$install/current-version"
}
if ! run switch; then
  # The rename can have worked although mv reports a failure, so what current-version says decides.
  live=$(cat "$install/current-version" 2> /dev/null) || live=
  case $live in
    "$new") ;;
    "$old")
      rm -rf "$install/releases/$new"
      # No line for a version that is not installed: Pi's own updater could put it there later, without our patches.
      if grep -q "^$new " "$record" 2> /dev/null; then sed "/^$new /d" "$record" > "$record.update" && mv -f "$record.update" "$record" || :; fi
      refuse_step EWRITE "could not put Pi $new in place.$(stays)" "ls -ld '$install'"
      ;;
    *) refuse EUNSURE "the switch from Pi $old to $new broke off and it is not clear which one is live. Nothing was removed." "cat '$install/current-version'" ;;
  esac
fi
result=moved

# Pi has moved and has every patch. The rest is upkeep.
for release in "$install"/releases/*; do
  case "${release##*/}" in
    "$old" | "$new") ;;
    [0-9]*.[0-9]*.[0-9]*) rm -rf "$release" || : ;;
  esac
done
upkeep() {
  # The live helper checkout follows the one that patched this release. If it does not, the run below fails and names response-visibility.
  [ ! -e "$live_helper/.git" ] || git -C "$live_helper" merge -q --ff-only "$fitting" || :
  # Every patch is in place, so this writes the live receipts, clears an old failure marker, and checks them all once more where they now are.
  PI_CODING_AGENT_DIR="$agent" PI_PATCHES_ROOT="$patches" PI_PATCH_EXTENSIONS="" sh "$apply"
}
if ! run upkeep; then
  misfits=$(sed 's/^ *//' "$state/pi-patches/failed" 2> /dev/null) || misfits=
  refuse ELIVE "Pi moved from $old to $new, but these patches are not in place: $(echo "${misfits:-not known}" | sed 's/ /, /g')." "mise run apply-pi-patches"
fi
say "Pi moved from $old to $new with every patch applied"

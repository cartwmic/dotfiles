#!/bin/sh
# Install T3 (https://t3.codes/install.sh puts `t3` in ~/.local/bin). Shared by the Linux T3 service script
# (run_onchange_after_74_t3_service_linux.sh.tmpl) and the container tools script (run_onchange_after_05_container_tools.sh.tmpl).
#
# Unpinned (T3_PIN_VERSION unset, the Linux service script): when `t3` is on PATH, do nothing; otherwise run the installer, which takes the latest
# stable release.
#
# Pinned (T3_PIN_VERSION set, the container tools script): install exactly that release, so a pod's T3 matches the other T3s it links to (T3
# refuses a link between two versions that differ). The pin is in .chezmoidata.toml ([t3Pin]), with the sha256 of the release's linux archive for
# each CPU (T3_PIN_SHA256_X64, T3_PIN_SHA256_ARM64). To install it: download the archive, check it against the pinned sha256 (a mismatch exits 1 and
# installs nothing), unpack that same file into the installer's own layout ($T3CODE_HOME/runtime/versions/<pin>, marked .install-complete), write a
# stamp into that folder (see below), then run the installer with T3CODE_VERSION set: it finds the version already downloaded and only
# writes the `t3` launcher (over the old one, which it replaces when it made it). The installer downloads nothing.
#
# One check, pin_verified, decides every pinned exit 0: the `t3` on PATH is a launcher that runs exactly versions/<pin>/t3, and that folder is the
# checked copy. The stamp in the folder is the proof ("<pin> <sha256 of t3> <file count> <total bytes>"): this script writes it only after the sha256
# check, and the check recomputes it, so a truncated or zeroed file (an unclean volume detach leaves .install-complete behind a half-written folder),
# a missing file or a rewritten t3 all fail it. It hashes t3 and only counts and sizes the other files, which stays fast for a folder of thousands of
# files. The installer deletes the whole folder (stamp included) when it unpacks again. pin_verified gates the early exit (so a pod that is already on
# the pin stays quiet, and one that is not verified is installed again through the checked path, never trusted) and the end of an install. A folder
# that fails the check is moved aside (versions/<pin>.corrupt-<time>; the latest one is kept) before the checked copy is put in its place, so the
# installer never finds a bad folder marked complete. If the installer does not use the checked folder (its layout changed and it downloaded the
# release itself), the script exits 1 on that run and on every later one; it never exits 0 on bytes the sha256 did not cover. A pod on the pin from
# before the stamp existed has no stamp, so it is installed again once. Older versions stay on disk.
#
# A launcher written by hand (`exec <path> "$@"` with no quotes, running a t3 inside $versions) is rewritten in the installer's own format first, because
# the real installer refuses to replace a launcher it did not write ("another t3 is already at ...") and the pod's start stopped there on 2026-12-10. The
# installer then moves it to the pin. Any other file at that spot (someone's own program, a longer script, a link) is left alone and the install stops.
# A rewrite also appends one JSON line (event launcher_rewritten, the file, the target) to $XDG_STATE_HOME/t3-pin/log.jsonl, beside script 06's pin line.
#
# Exit 0: t3 is on PATH (pinned: pin_verified). Exit 1: the download, the sha256 check or the installer failed, or (pinned) the install is not the
# checked copy (a message says which).
# Test hooks: T3_INSTALL_URL, and T3CODE_RELEASE_BASE_URL (the installer's own release mirror variable, used here for the archive download; it
# must be an http(s) URL for the real installer, which rejects file://).
set -eu
log() { printf '[install_t3] %s: %s\n' "$1" "$2"; }
# One JSON line per action that changes a file outside the T3 folders, kept beside script 06's pin line (a screen line is gone once the pod restarts).
record() {
  _esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
  _dir=${XDG_STATE_HOME:-$HOME/.local/state}/t3-pin
  _line=$(printf '{"time":"%s","event":"%s","path":"%s","target":"%s"}' "$(date -u +%FT%TZ)" "$1" "$(_esc "$2")" "$(_esc "$3")")
  if mkdir -p "$_dir" && printf '%s\n' "$_line" >> "$_dir/log.jsonl"; then return 0; fi
  log WARN "could not write $_dir/log.jsonl; this line was not recorded: $_line"
}

export PATH="$HOME/.local/bin:$PATH"
pin=${T3_PIN_VERSION:-}

if [ -n "$pin" ]; then
  # The folder the installer unpacks into, written the way install.sh writes it (absolute, no trailing slash), so the launcher line below matches.
  t3_home=${T3CODE_HOME:-$HOME/.t3}
  case "$t3_home" in /*) ;; *) t3_home=$(pwd -P)/$t3_home ;; esac
  while [ "${t3_home%/}" != "$t3_home" ] && [ "$t3_home" != / ]; do t3_home=${t3_home%/}; done
  versions=$t3_home/runtime/versions

  # What the stamp holds for folder $1: the pin, the sha256 of its t3, and how many files and bytes it has besides the stamp.
  folder_id() {
    printf '%s %s %s\n' "$pin" "$(sha256sum "$1/t3" | cut -d' ' -f1)" \
      "$(find "$1" -type f ! -name .verified-by-install_t3 -printf '%s\n' | awk '{ n++; s += $1 } END { print n + 0, s + 0 }')"
  }
  folder_ok() { [ -f "$1/t3" ] && [ "$(cat "$1/.verified-by-install_t3" 2>/dev/null)" = "$(folder_id "$1")" ]; }

  # 0 when the pinned T3 is the checked one; otherwise 1, with the reason in $why.
  pin_verified() {
    launcher=$(command -v t3 2>/dev/null) || { why="t3 is not on PATH"; return 1; }
    grep -qxF "exec '$versions/$pin/t3' \"\$@\"" "$launcher" \
      || { why="$launcher does not run $versions/$pin/t3"; return 1; }
    folder_ok "$versions/$pin" || { why="$versions/$pin is not the checked copy (no stamp, a file is missing, changed or cut short)"; return 1; }
  }
  # Point the launcher's state file at the pin. Only when the file exists (a pod whose T3 has run under the launcher; t3-supervise seeds it otherwise).
  service_state() {
    state=$t3_home/runtime/service-state.json
    [ -f "$state" ] || return 0
    command -v jq >/dev/null 2>&1 || { log WARN "jq is not on PATH: $state was not checked against the pin"; return 0; }
    active=$(jq -er '.activeVersion' "$state" 2>/dev/null) || { log WARN "$state has no activeVersion: left as it is"; return 0; }
    [ "$active" != "$pin" ] || return 0
    # The comparison is t3_pin_check.py's (semver: a release is newer than its own nightlies), the one rule for T3 versions. When it cannot answer, nothing moves.
    checker=${T3_PIN_CHECK:-$(dirname "$0")/t3_pin_check.py}
    order=$(python3 "$checker" --compare "$active" "$pin" 2>/dev/null) \
      || { log WARN "could not compare $active with $pin ($checker --compare failed): $state left as it is"; return 0; }
    [ "$order" = -1 ] || { log INFO "$state names $active, not older than the pin $pin: left as it is"; return 0; }
    [ "$(jq -r '.update.status // "committed"' "$state" 2>/dev/null)" = committed ] \
      || { log WARN "$state has an update in flight: left as it is"; return 0; }
    cp -p "$state" "$state.before-$pin" && jq --arg v "$pin" '.activeVersion = $v | del(.update)' "$state" > "$state.new" && mv "$state.new" "$state" \
      || { rm -f "$state.new"; log ERROR "could not move $state to $pin"; return 1; }
    log INFO "$state moved from $active to $pin ($active stays installed; the old file is $state.before-$pin)"
    record service_state_moved "$state" "$pin"
  }
  why=
  if pin_verified; then service_state || exit 1; exit 0; fi
  [ -z "$why" ] || log INFO "T3 at the pin is not verified ($why)"
else
  command -v t3 >/dev/null 2>&1 && exit 0
fi

workdir=$(mktemp -d "${TMPDIR:-/tmp}/t3-install.XXXXXX")
staging=
trap 'rm -rf "$workdir" "$staging"' EXIT
installer=$workdir/install.sh

if [ -n "$pin" ]; then
  case "$(uname -m)" in
    x86_64 | amd64) arch=x64; want=${T3_PIN_SHA256_X64:-} ;;
    aarch64 | arm64) arch=arm64; want=${T3_PIN_SHA256_ARM64:-} ;;
    *) log ERROR "T3 install failed: no pinned build for CPU $(uname -m)"; exit 1 ;;
  esac
  [ -n "$want" ] || { log ERROR "T3 install failed: no sha256 pinned for linux-$arch"; exit 1; }
  archive="t3-$pin-linux-$arch.tar.gz"
  log INFO "checking $archive against the pinned sha256"
  curl -fsSL "${T3CODE_RELEASE_BASE_URL:-https://github.com/pingdotgg/t3code/releases/download}/v$pin/$archive" -o "$workdir/$archive" \
    || { log ERROR "T3 install failed: could not download $archive"; exit 1; }
  echo "$want  $workdir/$archive" | sha256sum -c - >/dev/null 2>&1 \
    || { log ERROR "T3 install failed: $archive does not match the pinned sha256 $want (the release changed, or the pin is wrong)"; exit 1; }
  mkdir -p "$versions"
  staging=$(mktemp -d "$versions/.staging-XXXXXX")
  tar -xzf "$workdir/$archive" -C "$staging" --strip-components=1 || { log ERROR "T3 install failed: could not unpack $archive"; exit 1; }
  "$staging/t3" --version >/dev/null 2>&1 || { log ERROR "T3 install failed: the unpacked t3 does not run"; exit 1; }
  printf '%s\n' "$pin" > "$staging/.install-complete"
  folder_id "$staging" > "$staging/.verified-by-install_t3"
  if [ -e "$versions/$pin" ] && ! folder_ok "$versions/$pin"; then
    rm -rf "$versions/$pin".corrupt-*   # only the latest one is kept, so a pod that restarts again and again cannot fill the volume
    aside=$versions/$pin.corrupt-$(date -u +%Y%m%dT%H%M%SZ)
    mv "$versions/$pin" "$aside" || { log ERROR "T3 install failed: could not move $versions/$pin aside"; exit 1; }
    log INFO "moved the unverified $versions/$pin aside to $aside (the latest one is kept)"
  fi
  rm -rf "${versions:?}/$pin"
  mv "$staging" "$versions/$pin"
  export T3CODE_VERSION=$pin

  # A launcher written by hand is a launcher the installer will not replace ("another t3 is already at ..."). The case that stopped the agent-host pod
  # on 2026-12-10: an operator put a newer T3 into this home and wrote the two-line wrapper `exec <path> "$@"` without the installer's quotes, so every
  # later pod start died here. When the launcher is exactly that wrapper and runs a t3 inside $versions, rewrite it in the installer's own format
  # (same target, so nothing runs differently until the installer moves it to the pin just below). Any other file there (a user's own program, a
  # symlink, a longer script) is left alone and the installer refuses it, naming it.
  launcher=${T3CODE_INSTALL_BIN_DIR:-$HOME/.local/bin}/t3
  if [ -f "$launcher" ] && [ ! -L "$launcher" ] && [ "$(wc -c < "$launcher")" -le 4096 ] && [ "$(wc -l < "$launcher")" -eq 2 ] \
    && [ "$(sed -n 1p "$launcher")" = '#!/bin/sh' ]; then
    line=$(sed -n 2p "$launcher")
    case "$line" in
      "exec $versions/"*'/t3 "$@"')
        target=${line#exec }; target=${target%' "$@"'}; rest=${target#"$versions"/}
        # One shape only: <version folder>/t3, where the folder name starts with a letter or digit (so it is never . or ..) and has no other character
        # the installer's quoting would change.
        case "$rest" in
          [A-Za-z0-9]*/t3)
            folder=${rest%/t3}
            case "$folder" in
              *[!A-Za-z0-9._-]*) ;;   # a slash (a nested path) or a character the installer would quote differently
              *)
                tmp=$(mktemp "$launcher.XXXXXX")
                printf "#!/bin/sh\nexec '%s' \"\$@\"\n" "$target" > "$tmp"
                chmod 755 "$tmp"
                mv -f "$tmp" "$launcher"
                log INFO "rewrote the hand-written launcher $launcher (it ran $target) in the installer's own format, so the installer can move it to the pin"
                record launcher_rewritten "$launcher" "$target"
                ;;
            esac
            ;;
        esac
        ;;
    esac
  fi
fi

log INFO "installing T3${pin:+ $pin} (https://t3.codes/install.sh)"
curl -fsSL "${T3_INSTALL_URL:-https://t3.codes/install.sh}" -o "$installer" || { log ERROR "T3 install failed: could not download the installer"; exit 1; }
sh "$installer" || { log ERROR "T3 install failed"; exit 1; }
command -v t3 >/dev/null 2>&1 || { log ERROR "t3 is still not on PATH after the install"; exit 1; }
if [ -n "$pin" ]; then
  pin_verified || { log ERROR "T3 install failed: $why (the installer did not use the checked copy)"; exit 1; }
  service_state || exit 1
fi

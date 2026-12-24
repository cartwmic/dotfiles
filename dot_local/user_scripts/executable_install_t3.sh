#!/bin/sh
# Install T3 with its own installer (https://t3.codes/install.sh, which puts `t3` in ~/.local/bin and checks each download against the release's checksum list).
#
# install_t3.sh (the Linux T3 service script, 74): when `t3` is on PATH, do nothing; otherwise install the newest stable release.
#
# install_t3.sh --container (the container tools script, 05): the machine keeps the T3 version that last opened its chats (docs/container-mode.md, "T3 version").
#   1. `t3 --version` answers: do nothing.
#   2. Else install the version in $T3CODE_HOME/runtime/service-state.json, the note T3 itself writes after each update.
#   3. Else, when there are chats: stop. A wrong guess could be a T3 that cannot open them.
#   4. Else (an empty machine): install the newest stable release.
#
# Exit 0: t3 is there. Exit 1: a message says why.
# Test hook: T3_INSTALL_URL.
set -eu
log() { printf '[install_t3] %s: %s\n' "$1" "$2"; }

export PATH="$HOME/.local/bin:$PATH"
version=
if [ "${1:-}" = --container ]; then
  # The answer is read, not only the exit code: sh runs an empty file without an error.
  case "$(t3 --version 2>/dev/null)" in 't3 v'[0-9]*) exit 0 ;; esac
  base=${T3CODE_HOME:-$HOME/.t3}
  note=$base/runtime/service-state.json
  # The pattern is T3's own rule for an exact version.
  [ ! -f "$note" ] || version=$(jq -er '"(0|[1-9][0-9]*)" as $n | "(\($n)|[0-9]*[A-Za-z-][0-9A-Za-z-]*)" as $p | .activeVersion | strings
    | select(test("\\A\($n)\\.\($n)\\.\($n)(-\($p)(\\.\($p))*)?(\\+[0-9A-Za-z-]+(\\.[0-9A-Za-z-]+)*)?\\z"))' "$note") || version=
  if [ -n "$version" ]; then
    export T3CODE_VERSION="$version"
    # The installer trusts a folder that is marked complete. An unclean stop can leave the mark on a folder that was cut short: without the mark it is downloaded again.
    folder=$base/runtime/versions/$version
    [ "$("$folder/t3" --version 2>/dev/null)" = "t3 v$version" ] || rm -f "$folder/.install-complete"
  elif [ -e "$base/userdata/statev2.sqlite" ] || [ -e "$base/userdata/state.sqlite" ]; then
    log ERROR "T3 not installed: there are chats in $base/userdata, but $note is missing or names no T3 version. Write {\"protocol\":4,\"activeVersion\":\"<the version that last opened them>\"} to it and start again"
    exit 1
  fi
  # The homelab's start script writes the `t3` command without quotes, and the installer replaces only the form it writes itself. This one does not run, so it can go.
  case "$(cat "$HOME/.local/bin/t3" 2>/dev/null)" in
    "#!/bin/sh
exec $base/runtime/versions/"*'/t3 "$@"') rm -f "$HOME/.local/bin/t3" ;;
  esac
elif command -v t3 >/dev/null 2>&1; then
  exit 0
fi

installer=$(mktemp "${TMPDIR:-/tmp}/t3-install.XXXXXX")
trap 'rm -f "$installer"' EXIT
log INFO "installing T3 ${version:-(newest stable)} (https://t3.codes/install.sh)"
curl -fsSL "${T3_INSTALL_URL:-https://t3.codes/install.sh}" -o "$installer" || { log ERROR "T3 install failed: could not download the installer"; exit 1; }
sh "$installer" || { log ERROR "T3 install failed"; exit 1; }
command -v t3 >/dev/null 2>&1 || { log ERROR "t3 is still not on PATH after the install"; exit 1; }
[ -z "$version" ] || [ "$(t3 --version 2>/dev/null)" = "t3 v$version" ] || { log ERROR "T3 install failed: t3 does not answer with version $version after the install"; exit 1; }

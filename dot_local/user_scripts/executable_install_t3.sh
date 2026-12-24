#!/bin/sh
# Install T3 with its own installer (https://t3.codes/install.sh, which puts `t3` in ~/.local/bin and checks each download against the release's checksum list).
#
# install_t3.sh (the Linux T3 service script, 74): when `t3` is on PATH, do nothing; otherwise install the newest stable release.
#
# install_t3.sh --container (the container tools script, 05): the machine keeps the T3 version that last opened its chats (docs/container-mode.md, "T3 version").
#   1. The version is the one in $T3CODE_HOME/runtime/service-state.json, the note T3 itself writes after each update; without one there, the one our own `t3` command runs.
#   2. There is a version: do nothing when it is complete, starts, and is what `t3` runs. Otherwise T3's installer brings back exactly that version (a good folder is not downloaded again).
#   3. There is none: do nothing when `t3 --version` answers. Else, when there are chats, stop: a wrong guess could be a T3 that cannot open them.
#   4. An empty machine: install the newest stable release.
#
# Exit 0: t3 is there. Exit 1: a message says why.
# Test hook: T3_INSTALL_URL.
set -eu
log() { printf '[install_t3] %s: %s\n' "$1" "$2"; }

export PATH="$HOME/.local/bin:$PATH"
version=
if [ "${1:-}" = --container ]; then
  base=${T3CODE_HOME:-$HOME/.t3}
  note=$base/runtime/service-state.json
  command=$HOME/.local/bin/t3
  # Prints $1 when it is an exact version by T3's own rule, otherwise nothing.
  exact() {
    jq -nr --arg v "$1" '"(0|[1-9][0-9]*)" as $n | "(\($n)|[0-9]*[A-Za-z-][0-9A-Za-z-]*)" as $p
      | $v | select(test("\\A\($n)\\.\($n)\\.\($n)(-\($p)(\\.\($p))*)?(\\+[0-9A-Za-z-]+(\\.[0-9A-Za-z-]+)*)?\\z"))'
  }
  named=$(exact "$(sed -n "2s|^exec '\{0,1\}$base/runtime/versions/\(.*\)/t3'\{0,1\} \"\$@\"\$|\1|p" "$command" 2>/dev/null)")
  version=$(exact "$([ ! -f "$note" ] || jq -rs '.[0].activeVersion | strings' "$note")")
  version=${version:-$named}
  # What T3 answers is read, not only its exit code: sh runs an empty file without an error. `--version` answers without T3's libraries; `serve --help` loads some of them and starts nothing. A lost file it does not load: docs/container-mode.md, "T3 does not start".
  if [ -n "$version" ]; then
    folder=$base/runtime/versions/$version
    if [ "$(cat "$folder/.install-complete" 2>/dev/null) $("$folder/t3" --version 2>/dev/null)" = "$version t3 v$version" ] && "$folder/t3" serve --help >/dev/null 2>&1; then
      if [ "$(t3 --version 2>/dev/null)" = "t3 v$version" ]; then exit 0; fi
    else
      rm -f "$folder/.install-complete"   # the installer trusts this mark, and an unclean stop can leave it on a folder that was cut short
    fi
    export T3CODE_VERSION="$version"
  elif t3 --version 2>/dev/null | grep -q '^t3 v[0-9]'; then
    exit 0
  elif [ -e "$base/userdata/statev2.sqlite" ] || [ -e "$base/userdata/state.sqlite" ]; then
    log ERROR "T3 not installed: there are chats in $base/userdata, but neither $note nor $command names a T3 version. Write {\"protocol\":4,\"activeVersion\":\"<the version that last opened them>\"} to $note and start again"
    exit 1
  fi
  # The homelab's start script writes the command without quotes, and the installer replaces only its own quoted form. Not deleted: it can be the only place that names the version.
  [ -z "$named" ] || sed -i "2s/^exec \([^' ]*\) /exec '\1' /" "$command"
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

#!/bin/sh
# Install one pinned tool for CI from its GitHub release file (.tar.gz, or .zip as bun's): retried download, sha256 check against scripts/ci-tool-pins.txt, unpack into a bin folder.
# A pin whose last field is +PROGRAM installs a whole folder: the .tar.gz is unpacked into BIN_DIR/TOOL.d and BIN_DIR/TOOL links to PROGRAM in it (PowerShell).
# Usage: scripts/ci-install-tool.sh TOOL [BIN_DIR]   (BIN_DIR defaults to $HOME/.local/bin)
# Why not the tool's install script (get.chezmoi.io, mise.run): one bad answer from that site (HTTP 504, 2026-11-27) failed both CI jobs before any test ran.
# CI_TOOL_BASE_URL replaces https://github.com as the download host, CI_TOOL_PINS the pin file, CI_TOOL_RETRY_DELAY (seconds, default 5) the wait between
# tries; tests/ci-install-tool uses all three against a local server.
# Exit 0: the tool is in BIN_DIR and its file matched the pinned sha256. Exit 1: the download failed (the message names the file and the address), the
# sha256 differed, the pin is missing for this platform, or the unpack failed.
set -eu

here=$(dirname "$0")
pins=${CI_TOOL_PINS:-$here/ci-tool-pins.txt}
base=${CI_TOOL_BASE_URL:-https://github.com}
tool=${1:?usage: ci-install-tool.sh TOOL [BIN_DIR]}
bin=${2:-$HOME/.local/bin}

fail() { echo "ci-install-tool: $*" >&2; exit 1; }

case $(uname -s) in Linux) os=linux ;; Darwin) os=darwin ;; *) fail "unsupported OS $(uname -s)" ;; esac
case $(uname -m) in x86_64 | amd64) cpu=amd64 ;; arm64 | aarch64) cpu=arm64 ;; *) fail "unsupported CPU $(uname -m)" ;; esac
platform=$os-$cpu

line=$(awk -v t="$tool" -v p="$platform" '$1 == t && $3 == p { print; exit }' "$pins")
[ -n "$line" ] || fail "no pin for $tool on $platform in $pins"
set -- $line
version=$2 repo=$4 file=$5 want=$6 member=$7

case $member in
  +*)
    program=${member#+}
    case $file in *.zip) fail "a +PROGRAM pin must be a .tar.gz, not $file" ;; esac
    short_sha=$(printf '%s' "$want" | cut -c1-12)
    tag="${version}-${short_sha}"
    target="$tool.d.$tag/$program"
    if [ -x "$bin/$target" ] && [ -L "$bin/$tool" ] \
      && [ "$(readlink "$bin/$tool" 2>/dev/null || true)" = "$target" ] \
      && [ -f "$bin/$tool.d.$tag/.pin" ] && [ "$(cat "$bin/$tool.d.$tag/.pin" 2>/dev/null || true)" = "$version $want" ]; then
      echo "ci-install-tool: $tool $version already installed at $bin/$tool.d.$tag (sha256 $want)"
      exit 0
    fi
    ;;
esac

url=$base/$repo/releases/download/$version/$file
scratch=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/ci-install-tool.XXXXXX")
stage=
link_tmp=
cleanup() {
  rm -rf "$scratch"
  if [ -n "$stage" ]; then rm -rf "$stage"; fi
  if [ -n "$link_tmp" ]; then rm -f "$link_tmp"; fi
}
trap cleanup EXIT

# Keep only checksum-addressed release archives in the backup's existing cache.
# Always verify the private copy before unpacking, including on cache hits.
cache=${CI_TOOL_CACHE:-}
if [ -n "$cache" ] && [ -f "$cache/$want" ]; then
  cp "$cache/$want" "$scratch/$file" || fail "cannot read cached $file"
else
  curl --fail --silent --show-error --location --retry 6 --retry-all-errors --retry-delay "${CI_TOOL_RETRY_DELAY:-5}" --connect-timeout 20 --max-time 180 \
    --output "$scratch/$file" "$url" || fail "download failed: $file from $url"
fi
if command -v sha256sum >/dev/null 2>&1; then got=$(sha256sum "$scratch/$file" | cut -d' ' -f1); else got=$(shasum -a 256 "$scratch/$file" | cut -d' ' -f1); fi
[ "$got" = "$want" ] || fail "checksum mismatch for $file (from $url): pinned $want, got $got"
if [ -n "$cache" ] && [ ! -f "$cache/$want" ]; then
  mkdir -p "$cache"
  stage=$(mktemp "$cache/.archive.XXXXXX")
  cp "$scratch/$file" "$stage"
  mv -f "$stage" "$cache/$want"
  stage=
fi

case $member in
  +*)
    # A member written +PROGRAM: the tool is a folder (a runtime and its libraries), not one file.
    # Unpack into a versioned folder, atomically swap the symlink via rename, and prune older folders afterwards so $bin/$tool never dangles.
    program=${member#+}
    short_sha=$(printf '%s' "$got" | cut -c1-12)
    tag="${version}-${short_sha}"
    mkdir -p "$bin"
    stage=$(mktemp -d "$bin/.$tool.d.stage.XXXXXX")
    tar -xzf "$scratch/$file" -C "$stage" || fail "cannot unpack $file"
    [ -f "$stage/$program" ] || fail "cannot find $program in $file"
    chmod 755 "$stage/$program"
    printf '%s %s\n' "$version" "$got" > "$stage/.pin"
    dest="$bin/$tool.d.$tag"
    rm -rf "$dest"
    mv "$stage" "$dest" || fail "cannot move staged $tool into $dest"
    stage=
    link_tmp="$bin/.$tool.link.$$"
    ln -s "$tool.d.$tag/$program" "$link_tmp" || fail "cannot stage link for $tool"
    mv -f "$link_tmp" "$bin/$tool" || fail "cannot flip link for $tool"
    link_tmp=
    for prev in "$bin/$tool.d."*; do
      [ -d "$prev" ] || continue
      [ "$prev" = "$dest" ] && continue
      [ -f "$prev/.pin" ] || continue
      rm -rf "$prev"
    done
    echo "ci-install-tool: installed $tool $version to $dest (sha256 $got)"
    exit 0
    ;;
esac

stage_file() {
  if ! reason=$("$@" 2>&1); then
    echo "ci-install-tool: $1 failed: $reason" >&2
    echo "staging $file in $bin" >&2
    exit 77
  fi
}

case $file in
  *.zip) python3 -I -m zipfile -e "$scratch/$file" "$scratch" && [ -f "$scratch/$member" ] || fail "cannot unpack $member from $file" ;;
  *) stage_file tar -xzf "$scratch/$file" -C "$scratch" "$member" ;;
esac
stage_file mkdir -p "$bin"
stage_file cp "$scratch/$member" "$bin/$tool"
stage_file chmod 755 "$bin/$tool"
echo "ci-install-tool: installed $tool $version to $bin/$tool (sha256 $got)"

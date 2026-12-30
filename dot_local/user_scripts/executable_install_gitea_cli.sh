#!/bin/sh
# Install the pinned Gitea CLI (`gt`, https://gitea.com/gitea/cli) into ~/.local/share/gitea-cli/gt.
# Personal profile only (desktop and container mode); excluded from work and Termux in .chezmoiignore.
# Downloads the .xz release binary, checks its SHA-256 against the pinned table, decompresses, and
# atomically installs the executable alongside a .pin receipt so repeat runs are fast no-ops.
# Test overrides: GITEA_CLI_BASE_URL, GITEA_CLI_DEST, GITEA_CLI_PLATFORM, GITEA_CLI_PIN_SHA256, GITEA_CLI_RETRY_DELAY.
set -eu

VERSION="2.3.0"
BASE_URL="${GITEA_CLI_BASE_URL:-https://gitea.com/gitea/cli/releases/download/v${VERSION}}"
DEST_DIR="${GITEA_CLI_DEST:-$HOME/.local/share/gitea-cli}"
BIN_PATH="$DEST_DIR/gt"
PIN_PATH="$DEST_DIR/.pin"

fail() {
  echo "install_gitea_cli: $*" >&2
  exit 1
}

if [ -n "${GITEA_CLI_PLATFORM:-}" ]; then
  platform="$GITEA_CLI_PLATFORM"
else
  case "$(uname -s)" in
    Linux) os=linux ;;
    Darwin) os=darwin ;;
    *) fail "unsupported OS $(uname -s)" ;;
  esac
  case "$(uname -m)" in
    x86_64 | amd64) cpu=amd64 ;;
    arm64 | aarch64) cpu=arm64 ;;
    *) fail "unsupported CPU $(uname -m)" ;;
  esac
  platform="${os}-${cpu}"
fi

if [ -n "${GITEA_CLI_PIN_SHA256:-}" ]; then
  want="$GITEA_CLI_PIN_SHA256"
else
  case "$platform" in
    linux-arm64)  want="83617a4a56ac34288f03bc09e0e7d656d503e31b3300eb1bcee9d2cd0297d408" ;;
    linux-amd64)  want="75ec6a309b9594c4aad0b36dfd64ebd0e8563ac0cdb51bc000371a247bcb2ef0" ;;
    darwin-arm64) want="5a8825bb19274b1fbe0bfd46f9b66d24f1a5ed093819bb908cb2cad74df88a3f" ;;
    darwin-amd64) want="ecd1299827b870646d4ff581339e74dc8fd97325636db3bfa06e8bb042d67491" ;;
    *) fail "no checksum pin for platform $platform" ;;
  esac
fi

pin_line="v${VERSION} ${platform} ${want}"
if [ -x "$BIN_PATH" ] && [ -f "$PIN_PATH" ] && [ "$(cat "$PIN_PATH" 2>/dev/null || true)" = "$pin_line" ]; then
  exit 0
fi

file="gitea-cli-${VERSION}-${platform}.xz"
url="${BASE_URL%/}/${file}"

scratch=$(mktemp -d "${TMPDIR:-/tmp}/install-gitea-cli.XXXXXX")
cleanup() {
  rm -rf "$scratch"
}
trap cleanup EXIT

if ! curl --fail --silent --show-error --location \
  --retry 4 --retry-all-errors --retry-delay "${GITEA_CLI_RETRY_DELAY:-2}" \
  --connect-timeout 20 --max-time 180 \
  --output "$scratch/$file" "$url"; then
  fail "download failed: $file from $url"
fi

if command -v sha256sum >/dev/null 2>&1; then
  got=$(sha256sum "$scratch/$file" | cut -d' ' -f1)
else
  got=$(shasum -a 256 "$scratch/$file" | cut -d' ' -f1)
fi

[ "$got" = "$want" ] || fail "checksum mismatch for $file: expected $want, got $got"

if command -v xz >/dev/null 2>&1; then
  xz -dc "$scratch/$file" > "$scratch/gt" || fail "xz decompress failed for $file"
elif command -v python3 >/dev/null 2>&1; then
  python3 -IB -c 'import lzma, shutil, sys
with lzma.open(sys.argv[1], "rb") as src, open(sys.argv[2], "wb") as dst:
    shutil.copyfileobj(src, dst)
' "$scratch/$file" "$scratch/gt" || fail "python3 lzma decompress failed for $file"
else
  fail "neither xz nor python3 is available to decompress $file"
fi

chmod 755 "$scratch/gt"
mkdir -p "$DEST_DIR"
mv "$scratch/gt" "$BIN_PATH.tmp.$$"
mv "$BIN_PATH.tmp.$$" "$BIN_PATH"
printf '%s\n' "$pin_line" > "$PIN_PATH.tmp.$$"
mv "$PIN_PATH.tmp.$$" "$PIN_PATH"

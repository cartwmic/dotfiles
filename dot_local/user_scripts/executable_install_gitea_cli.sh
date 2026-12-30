#!/bin/sh
# Install the pinned Gitea CLI (`gt`, https://gitea.com/gitea/cli) into ~/.local/share/gitea-cli/gt.
# Test overrides: GITEA_CLI_BASE_URL, GITEA_CLI_DEST, GITEA_CLI_PLATFORM, GITEA_CLI_PIN_SHA256.
set -eu

VERSION="2.3.0"
BASE_URL="${GITEA_CLI_BASE_URL:-https://gitea.com/gitea/cli/releases/download/v${VERSION}}"
DEST_DIR="${GITEA_CLI_DEST:-$HOME/.local/share/gitea-cli}"
BIN_PATH="$DEST_DIR/gt"
PIN_PATH="$DEST_DIR/.pin"

start_ms=$(python3 -IB -c 'import time; print(int(time.monotonic()*1000))' 2>/dev/null || echo 0)
action_id="$(date -u +%Y%m%dT%H%M%SZ)-$$"
recorded=0
scratch=""
platform="unknown"
step="init"

record() { # $1 event, $2 exit_code, $3 reason (optional)
  recorded=1
  state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness"
  (umask 077 && mkdir -p "$state_dir") 2>/dev/null || return 0
  end_ms=$(python3 -IB -c 'import time; print(int(time.monotonic()*1000))' 2>/dev/null || echo "$start_ms")
  dur_ms=$((end_ms - start_ms))
  [ "$dur_ms" -ge 0 ] || dur_ms=0
  REC_TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  REC_ACTION_ID="$action_id" \
  REC_EVENT="$1" \
  REC_STEP="$step" \
  REC_VERSION="v$VERSION" \
  REC_PLATFORM="$platform" \
  REC_DUR="$dur_ms" \
  REC_EXIT="$2" \
  REC_REASON="${3:-}" \
  python3 -IB -c 'import json, os
row = {
    "ts": os.environ["REC_TS"],
    "action_id": os.environ["REC_ACTION_ID"],
    "event": os.environ["REC_EVENT"],
    "step": os.environ["REC_STEP"],
    "version": os.environ["REC_VERSION"],
    "platform": os.environ["REC_PLATFORM"],
    "duration_ms": int(os.environ["REC_DUR"]),
    "exit": int(os.environ["REC_EXIT"]),
}
if os.environ.get("REC_REASON"):
    row["reason"] = os.environ["REC_REASON"]
print(json.dumps(row, separators=(",", ":")))
' >> "$state_dir/gitea-cli-install.jsonl" 2>/dev/null || true
}

cleanup() {
  rc=$?
  if [ -n "$scratch" ]; then rm -rf "$scratch"; fi
  if [ "$rc" -ne 0 ] && [ "$recorded" -eq 0 ]; then
    record failed "$rc" "step-$step-failed"
  fi
}
trap cleanup EXIT

fail() {
  record failed 1 "$*"
  echo "install_gitea_cli: $*" >&2
  exit 1
}

step="platform"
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

step="pin"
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
  record already-installed 0
  exit 0
fi

file="gitea-cli-${VERSION}-${platform}.xz"
url="${BASE_URL%/}/${file}"

step="mktemp"
scratch=$(mktemp -d "${TMPDIR:-/tmp}/install-gitea-cli.XXXXXX")

step="download"
if ! curl --fail --silent --show-error --location \
  --retry 2 --connect-timeout 20 --max-time 180 \
  --output "$scratch/$file" "$url"; then
  fail "download failed: $file from $url"
fi

step="sha256"
if command -v sha256sum >/dev/null 2>&1; then
  got=$(sha256sum "$scratch/$file" | cut -d' ' -f1)
else
  got=$(shasum -a 256 "$scratch/$file" | cut -d' ' -f1)
fi

[ "$got" = "$want" ] || fail "checksum mismatch for $file: expected $want, got $got"

step="decompress"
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

step="chmod"
chmod 755 "$scratch/gt"

step="mkdir"
mkdir -p "$DEST_DIR"

step="install-binary"
mv "$scratch/gt" "$BIN_PATH.tmp.$$"
mv "$BIN_PATH.tmp.$$" "$BIN_PATH"

step="write-pin"
printf '%s\n' "$pin_line" > "$PIN_PATH.tmp.$$"
mv "$PIN_PATH.tmp.$$" "$PIN_PATH"
record installed 0

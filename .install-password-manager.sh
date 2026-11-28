#!/bin/sh
# The leading . in .install-password-manager.sh is important because it tells chezmoi to ignore .install-password-manager.sh when declaring the state of files in your home directory.

. "$(dirname "$0")"/utils.sh

OP_VERSION=2.42.0
OP_SIGNING_KEY=3FEF9748469ADBE15DA7CA80AC2D62742012EA22
OP_KEY_URL=https://downloads.1password.com/linux/keys/1password.asc
OP_BUILD_URL=https://cache.agilebits.com/dist/1P/op2/pkg/v$OP_VERSION

PATH="$HOME/.local/bin:$PATH"
started=$(date +%s)

log_outcome() {
  log_dir="${XDG_STATE_HOME:-$HOME/.local/state}/install-password-manager"
  mkdir -p "$log_dir" 2>/dev/null || return 0
  printf '{"ts": "%s", "action": "install-op", "outcome": "%s", "reason": "%s", "system": "%s %s", "duration_s": %s}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$(uname -s)" "$(uname -m)" "$(($(date +%s) - started))" >>"$log_dir/log.jsonl" 2>/dev/null || true
}

refuse() {
  log_outcome refused "$1"
  echo "install-password-manager: cannot install op on $(uname -s) $(uname -m): $2" >&2
  exit 1
}

real_op_on_path() {
  IFS=:
  for dir in $PATH; do
    [ -n "$dir" ] && [ -f "$dir/op" ] && [ -x "$dir/op" ] || continue
    head -c 200 "$dir/op" 2>/dev/null | grep -q '^# op for agent shells' && continue
    unset IFS
    return 0
  done
  unset IFS
  return 1
}

install_ubuntu() {
  curl -sS https://downloads.1password.com/linux/keys/1password.asc |
    sudo gpg --dearmor --output /usr/share/keyrings/1password-archive-keyring.gpg &&
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/1password-archive-keyring.gpg] https://downloads.1password.com/linux/debian/$(dpkg --print-architecture) stable main" |
    sudo tee /etc/apt/sources.list.d/1password.list &&
    sudo mkdir -p /etc/debsig/policies/AC2D62742012EA22/ &&
    curl -sS https://downloads.1password.com/linux/debian/debsig/1password.pol |
    sudo tee /etc/debsig/policies/AC2D62742012EA22/1password.pol &&
    sudo mkdir -p /usr/share/debsig/keyrings/AC2D62742012EA22 &&
    curl -sS https://downloads.1password.com/linux/keys/1password.asc |
    sudo gpg --dearmor --output /usr/share/debsig/keyrings/AC2D62742012EA22/debsig.gpg &&
    sudo apt update && sudo apt install 1password-cli
}

install_publisher_build() {
  case "$(uname -m)" in
  x86_64) build=amd64 ;;
  aarch64 | arm64) build=arm64 ;;
  *) refuse unsupported-processor "1Password publishes no build for this processor" ;;
  esac
  for tool in curl unzip gpg gpgv; do
    command -v "$tool" >/dev/null 2>&1 || refuse missing-tool "$tool is needed and is missing"
  done
  work=$(mktemp -d) || refuse missing-tool "no temporary directory"
  trap 'rm -rf "$work"' EXIT
  curl -fsSL --proto '=https' --tlsv1.2 -o "$work/op.zip" "$OP_BUILD_URL/op_linux_${build}_v$OP_VERSION.zip" || refuse download "the download of the 1Password build failed"
  curl -fsSL --proto '=https' --tlsv1.2 -o "$work/key.asc" "$OP_KEY_URL" || refuse download "the download of the 1Password signing key failed"
  unzip -q -o "$work/op.zip" op op.sig -d "$work" || refuse download "the download is not a zip holding op and op.sig"
  gpg --dearmor <"$work/key.asc" >"$work/key.gpg" || refuse signature "the signing key file cannot be read"
  checked=$(gpgv --status-fd 1 --keyring "$work/key.gpg" "$work/op.sig" "$work/op" 2>/dev/null) || refuse signature "the signature check of the download failed"
  printf '%s\n' "$checked" | awk -v want="$OP_SIGNING_KEY" '$2 == "VALIDSIG" && $NF == want { found = 1 } END { exit !found }' ||
    refuse signature "the download is signed by a key other than 1Password's"
  mkdir -p "$HOME/.local/bin" && install -m 755 "$work/op" "$HOME/.local/bin/op" || refuse install "op could not be put in $HOME/.local/bin"
}

# Termux/Android: op has no native bionic build. Key bootstrap is handled by
# run_once_after_05_provision_termux_ssh_keys.sh (proot + service-account token
# or migrate-from-existing). Never fail chezmoi apply here.
if [ -n "${TERMUX_VERSION:-}" ] || [ "$(uname -o 2>/dev/null || true)" = "Android" ]; then
  exit 0
fi

# Check if a real 'op' already exists (not a copy of the dotfiles' own op shim,
# which stands in for a missing one). Silent on the happy path so chezmoi
# diff/apply doesn't print noise on every run.
if real_op_on_path; then
  exit 0
fi

# Check if 'op.exe' command exists for WSL on Windows
if is_wsl; then
  if command -v op.exe >/dev/null 2>&1; then
    echo "Found op.exe, creating symlink..."

    # Ensure the target directory exists
    mkdir -p "$HOME/.local/bin"

    # Get the full path to op.exe
    OP_EXE_PATH=$(command -v op.exe)

    # Create symlink
    ln -sf "$OP_EXE_PATH" "$HOME/.local/bin/op"

    echo "Symlink created: $HOME/.local/bin/op -> $OP_EXE_PATH"
    exit 0
  else
    refuse wsl-no-op-exe "in WSL and op.exe is not installed; install the 1Password CLI for Windows and rerun"
  fi
fi

case "$(uname -s)" in
Darwin)
  command -v brew >/dev/null 2>&1 || refuse missing-tool "Homebrew is not installed"
  brew install 1password-cli || refuse install "brew could not install 1password-cli"
  log_outcome installed brew
  ;;
Linux)
  if is_ubuntu; then
    install_ubuntu || refuse install "apt could not install 1password-cli"
    log_outcome installed apt
  else
    install_publisher_build
    log_outcome installed publisher-build
  fi
  ;;
*)
  refuse unsupported-system "this system is not one the dotfiles support"
  ;;
esac

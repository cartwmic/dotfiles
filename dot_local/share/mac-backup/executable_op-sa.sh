# Sourced by with-runtime and with-deployer (POSIX sh, set -eu safe). Not executable on its own.
#
# Why: with OP_SERVICE_ACCOUNT_TOKEN set, op on macOS still finds the 1Password desktop app through
# HOME and can block forever when the app is locked or the caller is outside the GUI session
# (seen 2026-10-18 after a Herdr relaunch). Under an empty HOME the same token answers at once.
# Shape follows dotfiles c5e584d (user_scripts/op_read_cached.sh): op_sa + run_bounded.
#
# Differences for op run: the wrapped command may run for hours, so the time bound covers only a
# preflight that resolves the secrets (op run ... -- true), and the child gets the real HOME back.
# The token lookup stays on the real HOME in the callers. Without a token, op runs as before.

op_run_timeout_seconds=${OP_RUN_PREFLIGHT_SECONDS:-30}

op_sa_dir() {
  printf '%s' "${OP_SA_HOME:-$HOME/.cache/agent-harness/op-sa-home}"
}

# Run op under the empty service-account HOME (token mode) or as-is (no token).
op_sa() {
  if [ -n "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
    sa_home=$(op_sa_dir)
    (umask 077 && mkdir -p "$sa_home/.config")
    HOME="$sa_home" XDG_CONFIG_HOME="$sa_home/.config" exec op "$@"
  else
    exec op "$@"
  fi
}

# Kill a wedged command after a bound. Safe under set -e.
run_bounded() {
  "$@" &
  cmd_pid=$!
  ( sleep "$op_run_timeout_seconds"; kill -9 "$cmd_pid" 2>/dev/null ) >/dev/null 2>&1 &
  watchdog_pid=$!
  cmd_rc=0; wait "$cmd_pid" || cmd_rc=$?
  kill "$watchdog_pid" 2>/dev/null || true
  wait "$watchdog_pid" 2>/dev/null || true
  return "$cmd_rc"
}

# op_run ENVFILE CMD...   resolve the references in ENVFILE, then run CMD with them.
op_run() {
  op_envfile=$1; shift
  if [ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
    op run --env-file="$op_envfile" -- "$@"
    return $?
  fi
  # Fast failure: resolve every reference once under the bound, discarding all output.
  if ! run_bounded op_sa run --env-file="$op_envfile" -- true >/dev/null 2>&1; then
    echo "op-sa: op did not resolve the secrets within ${op_run_timeout_seconds}s (or failed); not running the command" >&2
    return 125
  fi
  # The child gets the real HOME and XDG_CONFIG_HOME back; only op ran under the empty one.
  real_home=$HOME
  set -- HOME="$real_home" "$@"
  if [ -n "${XDG_CONFIG_HOME+set}" ]; then
    set -- XDG_CONFIG_HOME="$XDG_CONFIG_HOME" "$@"
  else
    set -- -u XDG_CONFIG_HOME "$@"
  fi
  sa_home=$(op_sa_dir)
  (umask 077 && mkdir -p "$sa_home/.config")
  HOME="$sa_home" XDG_CONFIG_HOME="$sa_home/.config" op run --env-file="$op_envfile" -- env "$@"
}

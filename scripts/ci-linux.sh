#!/bin/sh
# Linux checks for this repo, the same command the CI `tests` job runs: the node tests alongside every
# Linux Python suite through scripts/ci-par.py (the --per-test suites one test per process, the --split ones in forked parts, 4 or 16 of them, the rest one
# discover process per suite), and tests/kgate and tests/pi-mcp-lazy in that same pool (the kgate tests of tests/kgate/timing-bound.txt, most of which
# only run with CI_OLD_SUITE=1, each in a process of their own after it). The Pi terminal test runs after both pools.
#
# CI_POOL_SHARD selects one partition of the same list. Only leg 1 runs Node/Bun, held tests and one-off checks.
# The full run installs bun (scripts/ci-install-tool.sh, pinned in scripts/ci-tool-pins.txt) unless it is on PATH already, and the Pi SDK from npm (pinned below); both go into folders it removes when it ends, except that the Pi SDK is also kept in ${XDG_CACHE_HOME:-~/.cache}/dotfiles-ci and reused while its version and node's version are the same. It assumes these are on PATH: npm, chezmoi (the render tests), zsh, lsof and rsync (the
# agent-scratch, zshenv and agent-docker tests), node, and python3 (3.14). tests/omarchy-remote-unlock also
# needs sshd (openssh-server) and skips without it; tests/le-verify-clean needs bwrap (bubblewrap) and skips without it. CI installs chezmoi first, and the
# apt packages on leg 7, which runs every suite that calls one of them. On another Linux host, install them yourself, then run this from the repo.
#
# Usage: scripts/ci-linux.sh   (from any directory; it cd's to the repo root). Exit 1 if any step fails.
set -eu

# Remove only directories owned by this run; caller caches (PYTHONPYCACHEPREFIX, bun_cache, sdk_cache) are never touched.
ci_linux_cleanup() {
  for _ci_path in \
    "${kgate_script_dir:-}" \
    "${bun_dir:-}" \
    "${sdk_dir:-}" \
    "${pwsh_dir:-}" \
    "${mise_dir:-}" \
    "${ci_owned_source_dir:-}" \
    "${stdlib_pycache_dir:-}"; do
    if [ -n "$_ci_path" ]; then
      rm -rf "$_ci_path"
    fi
  done
}

ci_linux_on_signal() {
  _ci_sig=$1
  trap - EXIT INT TERM HUP
  ci_linux_cleanup
  kill -s "$_ci_sig" "$$"
}

ci_linux_register_traps() {
  trap ci_linux_cleanup EXIT
  trap 'ci_linux_on_signal INT' INT
  trap 'ci_linux_on_signal TERM' TERM
  trap 'ci_linux_on_signal HUP' HUP
}

ci_linux_is_full_hosted_linux() {
  [ "${GITHUB_ACTIONS:-}" = true ] || return 1
  case "${1:-}" in
    [1-9]*/[1-9]*) return 0 ;;
    *) return 1 ;;
  esac
}

ci_linux_verify_stdlib_pycache() {
  _ci_pyc_count=$(find "$1" -type f -name '*.pyc' | wc -l | tr -d ' ')
  if [ "${_ci_pyc_count:-0}" -eq 0 ]; then
    echo "[ci-linux] ERROR: stdlib bytecode preparation produced 0 .pyc files in $1" >&2
    exit 1
  fi
}

ci_linux_prepare_stdlib_pycache() {
  _ci_repo_real=$(pwd -P)
  _ci_tmp_base=${TMPDIR:-/tmp}
  if [ ! -d "$_ci_tmp_base" ]; then
    echo "[ci-linux] ERROR: TMPDIR ($_ci_tmp_base) is not an existing directory" >&2
    exit 1
  fi
  _ci_tmp_real=$(cd "$_ci_tmp_base" 2>/dev/null && pwd -P || true)
  if [ -z "$_ci_tmp_real" ] || [ ! -d "$_ci_tmp_real" ]; then
    echo "[ci-linux] ERROR: cannot resolve TMPDIR ($_ci_tmp_base) outside checkout" >&2
    exit 1
  fi
  case "$_ci_tmp_real" in
    "$_ci_repo_real"|"$_ci_repo_real"/*)
      echo "[ci-linux] ERROR: TMPDIR ($_ci_tmp_base -> $_ci_tmp_real) must be outside checkout ($_ci_repo_real)" >&2
      exit 1
      ;;
  esac
  stdlib_pycache_dir=$(mktemp -d "$_ci_tmp_real/ci-linux-stdlib-pycache.XXXXXX")
  chmod 0700 "$stdlib_pycache_dir"
  _ci_scratch_real=$(cd "$stdlib_pycache_dir" 2>/dev/null && pwd -P || true)
  case "$_ci_scratch_real" in
    ""|"$_ci_repo_real"|"$_ci_repo_real"/*)
      echo "[ci-linux] ERROR: stdlib pycache scratch ($_ci_scratch_real) resolved inside checkout ($_ci_repo_real)" >&2
      exit 1
      ;;
  esac
  stdlib_modules="argparse calendar concurrent.futures contextlib copy csv dataclasses datetime difflib email enum fnmatch functools glob gzip hashlib http.client http.server importlib.machinery importlib.util inspect io json logging math os pathlib pprint queue random re secrets select shlex shutil signal socket sqlite3 ssl stat string struct subprocess tarfile tempfile textwrap threading time tomllib typing unittest unittest.mock urllib.error urllib.parse urllib.request uuid xml.etree.ElementTree zipfile"
  _ci_prep_start=$(date +%s)
  if ! (cd "$stdlib_pycache_dir" && python3 -I -S -X "pycache_prefix=$stdlib_pycache_dir" -c '
import importlib, sys
for mod in sys.argv[1:]:
    importlib.import_module(mod)
' $stdlib_modules); then
    echo "[ci-linux] ERROR: stdlib bytecode preparation failed" >&2
    exit 1
  fi
  _ci_prep_end=$(date +%s)
  ci_linux_verify_stdlib_pycache "$stdlib_pycache_dir"
  echo "[ci-linux] stdlib pycache ready: $_ci_pyc_count .pyc files in $(( _ci_prep_end - _ci_prep_start ))s ($stdlib_pycache_dir)"
}

ci_linux_configure_pycache_env() {
  if ci_linux_is_full_hosted_linux "${1:-}"; then
    ci_linux_prepare_stdlib_pycache
    PYTHONPYCACHEPREFIX="$stdlib_pycache_dir"
    export PYTHONPYCACHEPREFIX
    export PYTHONDONTWRITEBYTECODE=1
  else
    export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-${TMPDIR:-/tmp}/ci-pycache}"   # bytecode goes here, not into the checkout (kgate sets it already)
    echo "[ci-linux] stdlib pycache skipped (non-hosted or unsharded)"
  fi
}

# A test that starts a Python program of the checkout with a small environment of its own, or with -I, loses PYTHONPYCACHEPREFIX, and Python then
# writes the module's bytecode into the checkout: first under a temporary name, then renamed. chezmoi reads the whole source in other tests at the
# same moment and stops when that temporary file is gone. With the bytecode there before the tests start, nothing writes it later. Left out are
# the skills, which never write bytecode (tests/skill-scripts), the test files, which only the test runner loads, and tests/ci-par, where no
# test writes any and one of them fails when a file appears. A failure stops the check.
ci_linux_compile_checkout() {
  _ci_modules=$(git ls-files -- '*.py' ':!tests/**/test_*.py' ':!tests/ci-par' ':!dot_local/share/agent-harness/canonical/skills') && [ -n "$_ci_modules" ] || {
    echo "[ci-linux] ERROR: could not list the Python modules of the checkout" >&2
    exit 1
  }
  for _ci_python in python3 /usr/bin/python3; do
    command -v "$_ci_python" >/dev/null 2>&1 || continue
    printf '%s\n' "$_ci_modules" | "$_ci_python" -I -m compileall -q -i - || {
      echo "[ci-linux] ERROR: $_ci_python could not compile every Python module of the checkout" >&2
      exit 1
    }
  done
  echo "[ci-linux] compiled $(printf '%s\n' "$_ci_modules" | wc -l | tr -d ' ') modules of the checkout"
}

ci_linux_pwsh_version_ok() {
  _ci_ver=${1:-}
  _ci_core=${_ci_ver%%-*}
  case "$_ci_core" in
    *.*.*.*) return 1 ;;
    *.*.*) ;;
    *) return 1 ;;
  esac
  case "$_ci_core" in
    *[!0-9.]*|.*|*.|*..*) return 1 ;;
  esac
  case "$_ci_ver" in
    *-*)
      case "${_ci_ver#*-}" in
        ""|*[!0-9A-Za-z.-]*) return 1 ;;
      esac
      ;;
  esac
  _ci_major=${_ci_core%%.*}
  _ci_rest=${_ci_core#*.}
  _ci_minor=${_ci_rest%%.*}
  _ci_patch=${_ci_rest#*.}
  [ "$_ci_major" -gt 7 ] && return 0
  [ "$_ci_major" -lt 7 ] && return 1
  [ "$_ci_minor" -gt 7 ] && return 0
  [ "$_ci_minor" -lt 7 ] && return 1
  if [ "$_ci_patch" -eq 0 ]; then
    case "$_ci_ver" in
      *-*) return 1 ;;
    esac
  fi
  return 0
}

# The Windows-bridge tests (tests/agent-desktop) run PowerShell 7.7 or newer: they compile and load a .NET client, which the 7.4.6 in the kgate image failed to load in a pod. A pwsh that is
# already on PATH and is 7.7.0 or newer is used as it is (GitHub's runner); otherwise the pinned 7.7.0 goes into a folder this script removes when it ends.
nightly_stage() {
  [ -n "${CI_NIGHTLY_EVENTS:-}" ] || return 0
  if [ -n "${nightly_active:-}" ]; then
    printf '[0,"%s",null]\n' "$nightly_active" >> "$CI_NIGHTLY_EVENTS"
  fi
  nightly_active=${1:-}
  if [ -n "$nightly_active" ]; then
    printf '[0,"%s","running %s"]\n' "$nightly_active" "$nightly_active" >> "$CI_NIGHTLY_EVENTS"
  fi
}

ci_linux_ensure_pwsh() {
  nightly_stage "prepare PowerShell"
  _ci_pwsh_start=$(date +%s)
  if ! _ci_pwsh_out=$(pwsh --version 2>/dev/null); then
    _ci_pwsh_have=
  else
    _ci_pwsh_have=$(printf '%s\n' "$_ci_pwsh_out" | sed -n 's/^PowerShell //p' | head -n 1)
  fi
  if ! ci_linux_pwsh_version_ok "$_ci_pwsh_have"; then
    pwsh_dir=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-pwsh.XXXXXX")
    nightly_stage "install PowerShell"
    if ! scripts/ci-install-tool.sh pwsh "$pwsh_dir"; then
      echo "[ci-linux] ERROR: failed to install pwsh" >&2
      exit 1
    fi
    PATH="$pwsh_dir:$PATH"
    export PATH
  fi
  _ci_pwsh_bin=$(command -v pwsh || true)
  if [ -z "$_ci_pwsh_bin" ] || [ ! -f "$_ci_pwsh_bin" ] || [ ! -x "$_ci_pwsh_bin" ]; then
    echo "[ci-linux] ERROR: pwsh is missing or not executable after setup" >&2
    exit 1
  fi
  if ! _ci_pwsh_out=$(pwsh --version 2>/dev/null); then
    echo "[ci-linux] ERROR: pwsh --version failed after setup" >&2
    exit 1
  fi
  _ci_pwsh_have=$(printf '%s\n' "$_ci_pwsh_out" | sed -n 's/^PowerShell //p' | head -n 1)
  if ! ci_linux_pwsh_version_ok "$_ci_pwsh_have"; then
    echo "[ci-linux] ERROR: pwsh version must be >= 7.7.0 (got: ${_ci_pwsh_out:-none})" >&2
    exit 1
  fi
  _ci_pwsh_end=$(date +%s)
  echo "[ci-linux] pwsh ready: $_ci_pwsh_have at $_ci_pwsh_bin in $(( _ci_pwsh_end - _ci_pwsh_start ))s"
}

# 47 tests in MISE_SUITES (scripts/ci-par.py) run the real mise and skip without it, so a run without it must stop here, not pass with them skipped.
ci_linux_ensure_mise() {
  nightly_stage "prepare mise"
  if ! command -v mise >/dev/null 2>&1; then
    mise_dir=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-mise.XXXXXX")
    nightly_stage "install mise"
    scripts/ci-install-tool.sh mise "$mise_dir" || { echo "[ci-linux] ERROR: failed to install mise" >&2; exit 1; }
    PATH="$mise_dir:$PATH"
    export PATH
  fi
  _ci_mise_out=$(mise --version 2>/dev/null) || { echo "[ci-linux] ERROR: mise --version failed after setup" >&2; exit 1; }
  echo "[ci-linux] mise ready: $_ci_mise_out"
}

ci_linux_needs_chromium() {
  _ci_pool=${1:-}
  case "$_ci_pool" in
    ""|3/*) return 0 ;;
    *) return 1 ;;
  esac
}

ci_linux_start_tools() {
  _ci_pool=${1:-}
  case "$_ci_pool" in
    ""|7/*) ci_linux_ensure_pwsh ;;
  esac
  if ! ci_linux_needs_chromium "$_ci_pool"; then
    echo "[ci-linux] chromium warm skipped (pool shard $_ci_pool)"
    return 0
  fi
  # A fresh runner's disk is cold: read Chromium's files on leg 3 and unsharded runs before shx tests start (dotfiles#702).
  warm_started=$(date +%s)
  scripts/warm-chromium.sh &
  warm_pid=$!
}

ci_linux_finish_tools() {
  _ci_pool=${1:-}
  if ! ci_linux_needs_chromium "$_ci_pool"; then
    return 0
  fi
  nightly_stage "warm Chromium"
  _ci_warm_wait_start=$(date +%s)
  if [ -n "${warm_pid:-}" ]; then
    if ! wait "$warm_pid"; then
      echo "[ci-linux] ERROR: warm-chromium.sh failed" >&2
      exit 1
    fi
    warm_pid=
  fi
  _ci_warm_wait_end=$(date +%s)
  _ci_chromium=${SHX_CHROMIUM:-$(command -v chromium || true)}
  if [ -z "$_ci_chromium" ]; then
    echo "[ci-linux] ERROR: no Chromium executable resolved (SHX_CHROMIUM unset and chromium not on PATH)" >&2
    exit 1
  fi
  _ci_chromium_real=$(readlink -f "$_ci_chromium" 2>/dev/null || true)
  if [ -z "$_ci_chromium_real" ] || [ ! -f "$_ci_chromium_real" ] || [ ! -x "$_ci_chromium_real" ]; then
    echo "[ci-linux] ERROR: resolved Chromium executable is missing or not executable: $_ci_chromium (${_ci_chromium_real:-unresolved})" >&2
    exit 1
  fi
  _ci_warm_total=$(( _ci_warm_wait_end - ${warm_started:-$_ci_warm_wait_start} ))
  _ci_warm_waited=$(( _ci_warm_wait_end - _ci_warm_wait_start ))
  echo "[ci-linux] chromium ready: $_ci_chromium_real (warm ${_ci_warm_total}s, wait ${_ci_warm_waited}s)"
}

# --- ci-linux main ---
# Only ci-par sees the shard. Its subprocesses and nested test runs start unsharded.
ci_pool_shard=${CI_POOL_SHARD:-}
unset CI_POOL_SHARD
cd "$(dirname "$0")/.."
linux_legs=$(sed -n 's/^LINUX_LEGS = //p' scripts/ci-par.py)
case "$ci_pool_shard" in
  ""|1/"$linux_legs") is_secondary_pool=0 ;;
  [2-9]/"$linux_legs"|[1-9][0-9]/"$linux_legs") is_secondary_pool=1 ;;   # ci-par.py refuses a leg above the count
  *) echo "[ci-linux] ERROR: invalid CI_POOL_SHARD: $ci_pool_shard" >&2; exit 2 ;;
esac

bun_dir=
sdk_dir=
pwsh_dir=
mise_dir=
kgate_script_dir=
stdlib_pycache_dir=
ci_owned_source_dir=
warm_pid=
warm_started=
ci_linux_register_traps
nightly_stage "prepare Linux tools"

# Leg 7 runs every suite that calls a system package (PACKAGE_LEG in scripts/ci-par.py). A missing one stops it here, so none of those tests skips.
case "$ci_pool_shard" in
  "") tools="chezmoi node python3 zsh lsof rsync" ;;
  7/*) tools="chezmoi node python3 zsh lsof rsync sshd bwrap" ;;
  *) tools="chezmoi node python3" ;;
esac
for tool in $tools; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "[ci-linux] ERROR: $tool is not on PATH" >&2
    exit 1
  fi
done

ci_linux_configure_pycache_env "$ci_pool_shard"
ci_linux_compile_checkout

# systemd-analyze --user needs XDG_RUNTIME_DIR, or it exits 1 ("Failed to initialize manager") before it reads the unit, and the
# unit tests that only look at its stderr pass without checking anything. A login session sets it (GitHub's runner has one); a kgate
# pod has none. Leave an existing directory alone. Otherwise make a private one for this user.
if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ ! -d "$XDG_RUNTIME_DIR" ]; then
  XDG_RUNTIME_DIR="${TMPDIR:-/tmp}/xdg-runtime-$(id -u)"
  mkdir -p "$XDG_RUNTIME_DIR"
  chmod 0700 "$XDG_RUNTIME_DIR"
  export XDG_RUNTIME_DIR
fi

# Every test's chezmoi refuses all connections (scripts/ci-offline/chezmoi) and every test's git turns automatic background maintenance off
# (scripts/ci-offline/git). chezmoi downloads the archives in .chezmoiexternal.toml whenever it reads the source, so a test that runs it on the
# real source tree, not on tests/support/source_tree.py's copy, fails on every run and not when GitHub answers 503. git's background maintenance
# removes .git/objects/maintenance.lock while a test copies a scratch repository, making unrelated tests fail.
case "$(command -v chezmoi)" in */scripts/ci-offline/chezmoi) ;; *) CI_OFFLINE_REAL_CHEZMOI="$(command -v chezmoi)" ;; esac
ci_offline_git=$(command -v git 2>/dev/null || true)
case "${CI_OFFLINE_REAL_GIT:-}:$ci_offline_git" in :""|:*/scripts/ci-offline/git|:*/scripts/ci-offline/git-bin/git) ;; :*) CI_OFFLINE_REAL_GIT=$ci_offline_git ;; esac
PATH="$(pwd)/scripts/ci-offline:$PATH"
GIT_CONFIG_SYSTEM="$(pwd)/scripts/ci-offline/gitconfig"
export CI_OFFLINE_REAL_CHEZMOI CI_OFFLINE_REAL_GIT PATH GIT_CONFIG_SYSTEM

# The Pi extension tests written for bun's test runner (bun:test). One pinned download, about two CPU seconds, so every runner of this script (GitHub, a kgate pod,
# another Linux host) runs them. A bun already on PATH is used as it is; one installed is kept in the cache folder below and reused.
# One copy of the source tree, and one of each slice, for the whole run: every suite that renders with chezmoi builds them in the shared folder (built once,
# under a lock, by the first that needs it; tests/support/source_tree.py) instead of once per suite process. Off switch: delete these two lines.
DOTFILES_TEST_SOURCE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-source.XXXXXX")
ci_owned_source_dir=$DOTFILES_TEST_SOURCE_DIR
export DOTFILES_TEST_SOURCE_DIR

ci_linux_start_tools "$ci_pool_shard"
case "$ci_pool_shard" in ""|7/*) ci_linux_ensure_mise ;; esac   # the leg of MISE_SUITES in scripts/ci-par.py

# Pull requests run the base branch's checker in pr-checks.
if [ "$is_secondary_pool" -eq 0 ] && [ "${GITHUB_EVENT_NAME:-}" != pull_request ]; then
  nightly_stage "run preflight"
  python3 -IB dot_local/share/agent-harness/workflow_clients/tier0-preflight.py --base "${TIER0_PUSH_BASE:-}"
fi

# bun is kept in the same cache folder as the Pi SDK, in a folder named for its pinned version and the machine, and reused: a run with the cache skips the 99 MB
# download, the checksum and the unzip (about 2 CPU seconds). bun_cache is empty when there is no cache folder or bun is already on PATH.
if [ "$is_secondary_pool" -eq 0 ]; then
  nightly_stage "prepare Node and Bun"
  bun_cache=
  if ! command -v bun >/dev/null 2>&1; then
    bun_dir=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-bun.XXXXXX")   # filled by node_tests below, in the background
    bun_version=$(awk '$1 == "bun" { print $2; exit }' scripts/ci-tool-pins.txt)
    if [ -n "$bun_version" ] && [ -n "${XDG_CACHE_HOME:-${HOME:-}}" ]; then
      bun_cache="${XDG_CACHE_HOME:-$HOME/.cache}/dotfiles-ci/bun-$bun_version-$(uname -m)"
    fi
  fi
fi

# The Pi extension tests that load the Pi SDK from the global node_modules. The two packages go into a throwaway prefix at one version, and NODE_PATH and
# npm_config_prefix point at it (the tests find the SDK by `require` and by `npm root -g`).
# About 27 CPU seconds and 170 MB, measured on a loaded host.
pi_sdk_version=1.6.0
# The installed prefix is kept between runs where a cache folder lasts (a kgate pod's HOME/.cache; GitHub's actions/cache step restores the same folder),
# in a folder named for the SDK version and node's version, so a bump of either installs fresh. A reused prefix is only read by the tests. A run with no
# cache hit installs into a throwaway prefix (sdk_dir, removed at the end) and then copies it to the cache folder, by a rename, so no run sees half a copy.
if [ "$is_secondary_pool" -eq 0 ]; then
  sdk_cache=
  if [ -n "${XDG_CACHE_HOME:-${HOME:-}}" ]; then
    sdk_cache="${XDG_CACHE_HOME:-$HOME/.cache}/dotfiles-ci/pi-sdk-$pi_sdk_version-node$(node --version)"
  fi
  sdk_pkgs=lib/node_modules/@earendil-works
  if [ -n "$sdk_cache" ] \
    && grep -q "\"version\": \"$pi_sdk_version\"" "$sdk_cache/$sdk_pkgs/pi-coding-agent/package.json" 2>/dev/null \
    && grep -q "\"version\": \"$pi_sdk_version\"" "$sdk_cache/$sdk_pkgs/pi-tui/package.json" 2>/dev/null; then
    sdk_prefix=$sdk_cache
    echo "[ci-linux] Pi SDK $pi_sdk_version: reusing $sdk_cache"
  else
    sdk_dir=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-pi-sdk.XXXXXX")
    sdk_prefix=$sdk_dir
  fi
  NODE_PATH="$sdk_prefix/lib/node_modules"
  npm_config_prefix="$sdk_prefix"
  export NODE_PATH npm_config_prefix

  # Node's compile cache for the node tests below. Each test file is its own node process and four of them load the Pi SDK's large dist, so a cache kept
  # between runs saves about 7 of the 60 CPU seconds the eight node commands use (4-CPU kgate pod). It sits beside the SDK prefix, in a folder named for
  # node's version, so the one cache step that keeps the SDK keeps it too. Node keys each entry on the file's content: a changed file is compiled again, never served stale.
  # Share the compile cache with the terminal test that runs after the pool.
  node_compile_cache=
  [ -n "$sdk_cache" ] && node_compile_cache="$(dirname "$sdk_cache")/node-compile-cache-node$(node --version)"
fi

# The node and bun tests, with the Pi SDK and bun installs they need, run in the background beside the Python pool below: on their own they keep
# about one of the runner's cores busy for half a minute, so the pool no longer waits for them. Their output goes to a log printed once they
# end; ci_wait (after the pool) prints the FAIL line the merge gate reads when any of them fails.
nightly_import=
if [ -n "${CI_NIGHTLY_EVENTS:-}" ]; then nightly_import=--import=./scripts/nightly-node.mjs; fi
node_tests() {
  set -e
  nightly_phase() {
    nightly_step=$1
    if [ -n "${CI_NIGHTLY_EVENTS:-}" ]; then
      printf '[0,"node-and-bun-tests","running %s"]\n' "$1" >> "$CI_NIGHTLY_EVENTS"
    fi
  }
  nightly_end() {
    rc=$?
    if [ "$rc" -ne 0 ]; then
      printf '[0,"node-and-bun-tests","%s (exit %s)"]\n' "$nightly_step" "$rc" >> "$CI_NIGHTLY_EVENTS"
    fi
    printf '[0,"node-and-bun-tests",null]\n' >> "$CI_NIGHTLY_EVENTS"
  }
  if [ -n "${CI_NIGHTLY_EVENTS:-}" ]; then trap nightly_end EXIT; fi
  nightly_phase "install Bun"
  if [ -n "$node_compile_cache" ] && mkdir -p "$node_compile_cache" 2>/dev/null; then NODE_COMPILE_CACHE=$node_compile_cache; export NODE_COMPILE_CACHE; fi
  if [ -n "$bun_dir" ]; then
    if [ -n "$bun_cache" ] && [ -x "$bun_cache/bun" ]; then
      bun_dir=$bun_cache   # the trap does not remove it: the cache folder is not this run's
    else
      scripts/ci-install-tool.sh bun "$bun_dir"
      # Keep it for the next run: copy beside the final name, then rename, so no run sees half a copy and a run that lost the race drops its copy.
      if [ -n "$bun_cache" ] && mkdir -p "$(dirname "$bun_cache")" 2>/dev/null; then
        bun_part=$(mktemp -d "$(dirname "$bun_cache")/.part.XXXXXX") \
          && cp -a "$bun_dir/." "$bun_part/" \
          && { mv -T "$bun_part" "$bun_cache" 2>/dev/null || rm -rf "$bun_part"; } || :
      fi
    fi
    PATH="$bun_dir:$PATH"
    export PATH
  fi
  if [ -n "$sdk_dir" ]; then
    nightly_phase "install Pi SDK"
    # Two installs, not one: in one command npm keeps a single pi-tui at the top, and review-ui.test.mjs reads the copy nested under pi-coding-agent.
    npm install -g --prefix "$sdk_dir" --ignore-scripts --no-audit --no-fund "@earendil-works/pi-coding-agent@$pi_sdk_version"
    npm install -g --prefix "$sdk_dir" --ignore-scripts --no-audit --no-fund "@earendil-works/pi-tui@$pi_sdk_version"
    # Keep the finished prefix for the next run. Copy beside the final name, then rename: if another run got there first, the rename fails and the copy is dropped.
    if [ -n "$sdk_cache" ] && mkdir -p "$(dirname "$sdk_cache")" 2>/dev/null; then
      sdk_part=$(mktemp -d "$(dirname "$sdk_cache")/.part.XXXXXX") \
        && cp -a "$sdk_dir/." "$sdk_part/" \
        && { mv -T "$sdk_part" "$sdk_cache" 2>/dev/null || rm -rf "$sdk_part"; } || :
    fi
    # Node's compile cache names an entry for the file's path, so this run loads the SDK from the kept copy, the path every later run uses, not from the throwaway
    # one: otherwise the entries this run writes would be for a path nobody loads again, and the cache step (which saves only on a miss) would keep nothing useful.
    if [ -n "$node_compile_cache" ] \
      && grep -q "\"version\": \"$pi_sdk_version\"" "$sdk_cache/$sdk_pkgs/pi-coding-agent/package.json" 2>/dev/null \
      && grep -q "\"version\": \"$pi_sdk_version\"" "$sdk_cache/$sdk_pkgs/pi-tui/package.json" 2>/dev/null; then
      NODE_PATH="$sdk_cache/lib/node_modules"
      npm_config_prefix="$sdk_cache"
      export NODE_PATH npm_config_prefix
    fi
  fi


  # Every test file is run here or named, with the reason it cannot run, in scripts/ci-not-run.txt: tests/ci-coverage fails on one that is neither.
  # A Pi extension is TypeScript: node 22.6 or newer runs it by stripping the types (CI's setup-node step gives it).
  # The extensions that import bun:test, run by bun.
  nightly_phase "run Bun tests"
  ${CI_NIGHTLY_EVENTS:+python3 -B scripts/ci-par.py --nightly-run node-and-bun-tests} bun test \
    dot_pi/private_agent/extensions/auto-compact/index.test.ts \
    dot_pi/private_agent/extensions/goal/helpers.test.ts
  # Two node runners at once. The first gives each test file its own process: the tests that start processes or set
  # top-level hooks, and the guard's own test. The second runs
  # every other extension test file in one process, which saves a node start and the test runner's start per file (about half the CPU of the node tests).
  # scripts/node-test-leak-guard.mjs fails the test after one that leaves the environment, a global, a timer or the like changed, in any order of files.
  nightly_phase "run Node tests"
  iso_log=$(mktemp "${TMPDIR:-/tmp}/ci-linux-node-isolated.XXXXXX")
  ${CI_NIGHTLY_EVENTS:+python3 -B scripts/ci-par.py --nightly-run node-and-bun-tests} node ${nightly_import:+"$nightly_import"} --experimental-strip-types --disable-warning=ExperimentalWarning --test \
    tests/node-no-leak/leak-guard.test.mjs \
    tests/steward-checks/allowances.test.ts \
    tests/steward-checks/job-pace.test.ts \
    tests/steward-checks/allowance-check.test.ts \
    tests/steward-checks/burn-rate.test.ts \
    tests/steward-checks/burn-check.test.ts \
    tests/steward-checks/burn-check-process.test.ts \
    tests/change-closeout/intent.test.ts >"$iso_log" 2>&1 &
  iso_pid=$!
  node_rc=0
  ${CI_NIGHTLY_EVENTS:+python3 -B scripts/ci-par.py --nightly-run node-and-bun-tests} node ${nightly_import:+"$nightly_import"} --experimental-strip-types --disable-warning=ExperimentalWarning --test-isolation=none --import ./scripts/node-test-leak-guard.mjs --test \
    dot_pi/private_agent/extensions/agent-check/index.test.ts \
    dot_pi/private_agent/extensions/axon-playbook/index.test.ts \
    dot_pi/private_agent/extensions/shartifact-vouch/index.test.ts \
    dot_pi/private_agent/extensions/t3-text-gate/index.test.ts \
    dot_pi/private_agent/extensions/bash-default-timeout/index.test.ts \
    dot_pi/private_agent/extensions/coordinator-helper-gate/index.test.ts \
    dot_pi/private_agent/extensions/hindsight/index.test.ts \
    dot_pi/private_agent/extensions/inspect-prompt/index.test.ts \
    dot_pi/private_agent/extensions/inspect-prompt/profile.test.ts \
    dot_pi/private_agent/extensions/inspect-prompt/session.test.ts \
    dot_pi/private_agent/extensions/lead-turn-end/index.test.ts \
    dot_pi/private_agent/extensions/passage-review/index.test.ts \
    dot_pi/private_agent/extensions/refuse-pattern-kill/index.test.ts \
    dot_pi/private_agent/extensions/role-reminder/index.test.ts \
    tests/web-search/codex.test.mjs \
    tests/web-search/config.test.mjs \
    dot_pi/private_agent/extensions/claude-compat-guard/guard.test.mjs \
    dot_pi/private_agent/extensions/claude-compat-guard/hub-key.test.mjs \
    dot_pi/private_agent/extensions/claude-compat-guard/shared-auth.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/review-ui.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/runtime.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/worker.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/capture.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/core/index.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/memory.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/review.test.mjs \
    dot_pi/private_agent/extensions/learnings-monitor/store.test.mjs || node_rc=1
  wait "$iso_pid" || node_rc=1
  cat "$iso_log"
  rm -f "$iso_log"
  [ "$node_rc" -eq 0 ]
}
if [ "$is_secondary_pool" -eq 0 ]; then
  node_log=$(mktemp "${TMPDIR:-/tmp}/ci-linux-node.XXXXXX")
  node_started=$(date +%s)
  node_tests >"$node_log" 2>&1 &
  node_pid=$!

  # kgate's tests share one script rendered through chezmoi (KGATE_SCRIPT): render it once, here, and share it, so each of the kgate shards
  # below does not render its own. It is a few tenths of a second of Python and chezmoi, beside the node tests starting.
  if [ -z "${KGATE_SCRIPT:-}" ]; then
    kgate_render=$(mktemp "${TMPDIR:-/tmp}/ci-linux-kgate-script.XXXXXX")
    python3 -c 'import sys; sys.path.insert(0, "tests/kgate"); import test_kgate; print(test_kgate.SCRIPT)' >"$kgate_render" &
    kgate_render_pid=$!
  fi
fi
ci_linux_finish_tools "$ci_pool_shard"
if [ "$is_secondary_pool" -eq 0 ] && [ -z "${KGATE_SCRIPT:-}" ]; then
  nightly_stage "render kgate"
  wait "$kgate_render_pid"
  KGATE_SCRIPT=$(cat "$kgate_render")
  rm -f "$kgate_render"
  export KGATE_SCRIPT
  kgate_script_dir=$(dirname "$KGATE_SCRIPT")
fi
nightly_stage
. scripts/ci-wait.sh   # ci_wait: a run outside ci-par prints ci-par's FAIL line when it fails, so the merge gate sees it
logs=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-logs.XXXXXX")
echo "[ci-linux] per-suite logs: $logs"
# tests/kgate/timing-bound.txt: test ids, one a line. A pruned test's line is "# pruned ...: ID": it is not defined unless CI_OLD_SUITE=1
# (tests/support/old_suite.py), so it is held only then. The list in effect goes to a file of plain ids, which ci-par's --hold-file reads.
kgate_timing=$logs/kgate-timing-bound.txt
if [ "${CI_OLD_SUITE:-}" = 1 ]; then
  sed -n 's/^# pruned [^:]*: //p; /^[^#]/p' tests/kgate/timing-bound.txt > "$kgate_timing"
else
  grep -v '^#' tests/kgate/timing-bound.txt > "$kgate_timing" || :   # no line left is not an error
fi

status=0
# ci-par starts the suites in list order: the slow ones go first, so a long one near the end cannot lengthen the job.
# tests/pi-mcp-lazy and tests/kgate are in this pool and go first: their tests mostly wait (about 1 to 3 busy CPUs between them), so they overlap the CPU-bound
# suites and the run does not end with a tail of a few of them alone. pi-mcp-lazy's lifecycle tests move the stand-in's idle clock themselves and
# wait on events, not on elapsed time (tests/pi-mcp-lazy/harness.py, IdleClock). kgate's shards are `python3 -m unittest` processes, every second test id to each, the
# slow ones spread, started from KGATE_SCRIPT, rendered once above; the kgate tests held out of them (tests/kgate/timing-bound.txt) run after the pool, below.
if [ -n "${ci_pool_shard:-}" ]; then export CI_POOL_SHARD="$ci_pool_shard"; fi
python3 scripts/ci-par.py \
  --split 2 tests/pi-mcp-lazy \
  --shards 2 tests/kgate --hold-file "$kgate_timing" \
  --split 4 tests/heavy-gate \
  --split 4 tests/qmd \
  tests/prior-art-clone \
  tests/agent-check \
  tests/agent-kill-guard \
  tests/guard-deadline \
  tests/caller-limits \
  tests/fleet-view \
  tests/unread-results \
  tests/session-keepalive \
  tests/kgate-split \
  tests/ci-main-status \
  tests/review-intent \
  tests/comment-sync \
  tests/ci-par \
  tests/pr-body-check \
  tests/pi-op-shim \
  tests/cursor \
  tests/harness-parity \
  tests/leak-guard \
  tests/work-chat-check \
  tests/support \
  tests/hill-climb \
  tests/t3-hub \
  tests/suite-receipt \
  tests/dotfiles-apply \
  dot_local/share/agent-alert/tests:test_core.py \
  dot_local/share/agent-alert/tests:test_doorbell.py \
  tests/agent-desktop \
  tests/release-skills \
  tests/agent-browser \
  tests/run-and-wake \
  tests/t3-workflows \
  tests/main-audit \
  tests/agent-host-sync \
  tests/t3-nightly \
  tests/check-proof-shape \
  tests/rustdesk \
  tests/instances \
  tests/op-token \
  tests/chromium-wrapper \
  tests/ci-main-status-gitea \
  tests/gitea-forge \
  tests/ci-install-tool \
  tests/blood \
  tests/mise:test_install_rust.py \
  tests/mise:test_install_pi_mise_copy.py \
  tests/mise:test_setup_record_real_mise.py \
  tests/ci-main-status-threads \
  'dot_local/share/session-recap:test_*.py' \
  tests/seat-models \
  tests/worktree-reap \
  tests/agent-scratch \
  tests/dotfiles-update \
  tests/pr-open \
  tests/container-mode \
  tests/agent-events \
  tests/lead-turn-end \
  termux/tests \
  tests/rules \
  tests/profiles \
  tests/known-limits-check \
  tests/plane-page \
  tests/antigravity \
  dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts \
  tests/t3-settings-mode \
  tests/agent-kit \
  tests/vouch \
  tests/ci-reuse \
  tests/instructions-profile \
  tests/shx \
  tests/coordinator-pull-main \
  tests/workstream-rank \
  dot_local/share/agent-alert/tests:test_docs.py \
  tests/pr-redact \
  tests/pi-settings-render \
  'dot_local/share/passage-review:test_*.py' \
  tests/hub \
  tests/ci-main-status-any-repo \
  tests/t3-pin \
  tests/cost-reports-retired \
  tests/check-files-retired \
  tests/agents-register \
  tests/designing-the-smallest-version \
  tests/t3-hook \
  tests/distilling-requirements \
  tests/agent-kit-switch \
  tests/mcp-ticket-lookup \
  dot_local/share/agent-alert/tests:test_packaging.py \
  tests/running-a-design-trial \
  tests/main-batch-run \
  tests/skill-scripts \
  tests/agent-host \
  tests/sync-harness-skills \
  tests/refusal-log \
  tests/scripts-errexit \
  tests/agent-report \
  tests/change-closeout \
  tests/video-rename \
  tests/deriving-readable-docs \
  tests/axon-playbook \
  tests/log-probe \
  tests/browse-only-retired \
  tests/plane-shared \
  tests/plane-sync \
  tests/shartifact-vouch \
  tests/t3-link-renew \
  tests/auditing-obligations \
  tests/mistakes-report \
  dot_local/share/agent-harness/canonical/skills/minimizing-prompt-compat-edits/tests \
  tests/initramfs-ssh-unlock \
  tests/homelab-chat \
  tests/ci-coverage \
  tests/test-ledger \
  tests/lint-timing-waits \
  tests/issue-open \
  tests/computer-use-seat \
  tests/coordinator-helper-gate \
  tests/public-text-check \
  tests/t3-text-gate \
  tests/words-check \
  tests/recap-proof \
  tests/role-cost \
  tests/agent-cases \
  tests/codex-merge \
  tests/stop-running-jobs \
  tests/pi-agents-render \
  dot_local/share/agent-alert/tests:test_packaging_noadapters.py \
  tests/launchd-reload \
  tests/design-principles \
  tests/workshop-enabled \
  tests/pi-idle-rss \
  tests/git-credential \
  tests/schedules-check \
  tests/config-show \
  tests/ssh-probe \
  tests/beeper \
  tests/omarchy-crash-watch \
  tests/op-install \
  tests/seed-op-connect-token \
  tests/seat-context \
  tests/pi-settings-modify \
  tests/pi-trim \
  tests/tmp-on-disk \
  tests/le-verify-clean \
  tests/mcp-pins \
  tests/t3-service \
  tests/pr-record \
  tests/intent-review-check \
  tests/zshenv-op-token \
  tests/agent-docker \
  tests/hypr-screen-share \
  tests/warm-chromium \
  tests/spotlight-workshop \
  tests/triaging-automated-review \
  tests/pr-thread-reply \
  tests/leaving-pr-comments \
  tests/council \
  tests/pnpm-store \
  tests/omarchy-remote-unlock \
  tests/reading-review \
  tests/reviewing-prs \
  tests/board-page || status=1
unset CI_POOL_SHARD
if [ "${is_secondary_pool:-0}" -eq 1 ]; then exit "$status"; fi

# tests/kgate/timing-bound.txt holds the kgate tests that wait on the clock with a deadline of a few seconds and fail under load. Today each of those is a pruned test,
# which is defined (and held out of the shards) only with CI_OLD_SUITE=1. It also holds the one that fills a memory space other suites may use. They run here, after the pool, each in a process of their
# own and all at once, so nothing loads them. Each streams into its own log file, which stays on disk, so a hang or a cancel still leaves what each one printed.
kgate_timing_ids=$(cat "$kgate_timing")
started=$(date +%s)
if [ -n "${CI_NIGHTLY_EVENTS:-}" ]; then
  python3 -B scripts/ci-par.py --nightly-run tests/kgate $kgate_timing_ids >"$logs/kgate.log" 2>&1 &
  kgate_pid=$!
else
  (cd tests/kgate && rc=0 && pids= && for id in $kgate_timing_ids; do python3 -m unittest -v "$id" >"$logs/kgate-timing.$id.log" 2>&1 & pids="$pids $!"; done \
  && for p in $pids; do wait "$p" || rc=1; done && for id in $kgate_timing_ids; do cat "$logs/kgate-timing.$id.log"; done && exit $rc) >"$logs/kgate.log" 2>&1 &
  kgate_pid=$!
fi
ci_wait tests/kgate "$kgate_pid" "$started"
# The node and bun tests ended long before (about half a minute in): their FAIL name has no folder, so a red from them is not named
# to the merge gate as a suite and it refuses to judge it unrelated, as it did when a failure there stopped this script.
ci_wait node-and-bun-tests "$node_pid" "$node_started"
cat "$node_log"
rm -f "$node_log"
# The terminal must display typed input within 35 seconds. Competing with the
# split Python suites exhausted that deadline on a two-core runner.
nightly_stage pi-terminal
pi_started=$(date +%s)
if [ -d "$node_compile_cache" ]; then NODE_COMPILE_CACHE=$node_compile_cache; export NODE_COMPILE_CACHE; fi
${CI_NIGHTLY_EVENTS:+python3 -B scripts/ci-par.py --nightly-run pi-terminal} node ${nightly_import:+"$nightly_import"} --experimental-strip-types --disable-warning=ExperimentalWarning --test tests/pi-trim/runtime.test.mjs &
pi_pid=$!
ci_wait pi-terminal "$pi_pid" "$pi_started"
# The pass-text check: no code outside vouch compares the pass text (the sign-off answer is verify --json's sign_off). Under ci_wait, so a failure prints the FAIL line the gate reads.
vps_started=$(date +%s)
nightly_stage vouch-pass-string
${CI_NIGHTLY_EVENTS:+python3 -B scripts/ci-par.py --nightly-run vouch-pass-string} sh scripts/check-vouch-pass-string.sh &
ci_wait vouch-pass-string $! "$vps_started"
nightly_stage
cat "$logs/kgate.log"
exit "$status"

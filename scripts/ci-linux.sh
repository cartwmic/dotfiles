#!/bin/sh
# Linux checks for this repo, the same command the CI `tests` job runs: the node tests, then every
# Linux Python suite through scripts/ci-par.py (the --per-test suites one test per process, the --split ones in forked parts, 4 or 16 of them, the rest one
# discover process per suite), and tests/kgate and tests/pi-mcp-lazy in that same pool (the timing-bound kgate tests of tests/kgate/timing-bound.txt, which only run
# with CI_OLD_SUITE=1, each in a process of their own after it).
#
# Installs bun (scripts/ci-install-tool.sh, pinned in scripts/ci-tool-pins.txt) unless it is on PATH already, and the Pi SDK from npm (pinned below); both go into folders it removes when it ends, except that the Pi SDK is also kept in ${XDG_CACHE_HOME:-~/.cache}/dotfiles-ci and reused while its version and node's version are the same. It assumes these are on PATH: npm, chezmoi (the render tests), zsh, lsof and rsync (the
# agent-scratch, zshenv and agent-docker tests), node, and python3 (3.14). tests/omarchy-remote-unlock also
# needs sshd (openssh-server) and skips without it; tests/le-verify-clean needs bwrap (bubblewrap) and skips without it. CI installs chezmoi and the
# apt packages first. On another Linux host, install them yourself, then run this from the repo.
#
# Usage: scripts/ci-linux.sh   (from any directory; it cd's to the repo root). Exit 1 if any step fails.
#
# Shards. CI runs this script as CI_SHARD=K/N for K = 1..N (the `tests-shard` jobs of .github/workflows/ci.yml): ci-par deals the suites, so each shard runs about 1/N of
# them (scripts/ci-par.py, CI_SHARD). The work outside ci-par (the node and bun tests, the timing-waits lint, the kgate timing tail) runs on shard N only; the other
# shards print `not on this shard` for it. With CI_SHARD_OUT=DIR the run leaves report.json (ci-par's) and extras.txt (a `NAME: ran, exit N` line for each piece of the
# extras, written after its wait) in DIR, which scripts/check-shards.py reads. CI_SHARD unset: one run does everything, as it always did.
set -eu

cd "$(dirname "$0")/.."
echo "[ci-linux] nproc: $(nproc 2>/dev/null || echo unknown)  cpu: $(awk -F': *' '/^model name/ { print $2; exit }' /proc/cpuinfo 2>/dev/null || echo unknown)"
shard_extras=1
if [ -n "${CI_SHARD:-}" ]; then
  [ "${CI_SHARD%/*}" = "${CI_SHARD#*/}" ] || shard_extras=0
  echo "[ci-linux] shard: $CI_SHARD  extras (node and bun tests, lint, kgate timing tail): $([ "$shard_extras" = 1 ] && echo yes || echo no)"
fi
CI_SHARD_EXTRAS=$shard_extras
export CI_SHARD_EXTRAS
if [ -n "${CI_SHARD_OUT:-}" ]; then
  mkdir -p "$CI_SHARD_OUT"
  CI_SHARD_REPORT="$CI_SHARD_OUT/report.json"
  export CI_SHARD_REPORT
  : > "$CI_SHARD_OUT/extras.txt"
  [ "$shard_extras" = 1 ] || echo "extras: not on this shard" > "$CI_SHARD_OUT/extras.txt"
fi
# receipt NAME: the piece of the extras NAME ran and ended with ci_wait's exit code. Called after the wait, so a piece that did not finish leaves none.
receipt() {
  [ -z "${CI_SHARD_OUT:-}" ] || echo "$1: ran, exit $ci_wait_rc" >> "$CI_SHARD_OUT/extras.txt"
}
export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-${TMPDIR:-/tmp}/ci-pycache}"   # bytecode goes here, not into the checkout (kgate sets it already)

# systemd-analyze --user needs XDG_RUNTIME_DIR, or it exits 1 ("Failed to initialize manager") before it reads the unit, and the
# unit tests that only look at its stderr pass without checking anything. A login session sets it (GitHub's runner has one); a kgate
# pod has none. Leave an existing directory alone. Otherwise make a private one for this user.
if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ ! -d "$XDG_RUNTIME_DIR" ]; then
  XDG_RUNTIME_DIR="${TMPDIR:-/tmp}/xdg-runtime-$(id -u)"
  mkdir -p "$XDG_RUNTIME_DIR"
  chmod 0700 "$XDG_RUNTIME_DIR"
  export XDG_RUNTIME_DIR
fi

for tool in chezmoi zsh lsof rsync node python3; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "[ci-linux] ERROR: $tool is not on PATH" >&2
    exit 1
  fi
done

# Every test's chezmoi refuses all connections (scripts/ci-offline/chezmoi). chezmoi downloads the archives in .chezmoiexternal.toml whenever it reads the
# source, so a test that runs it on the real source tree, not on tests/support/source_tree.py's copy, fails on every run and not when GitHub answers 503.
CI_OFFLINE_REAL_CHEZMOI="$(command -v chezmoi)"
PATH="$(pwd)/scripts/ci-offline:$PATH"
export CI_OFFLINE_REAL_CHEZMOI PATH

# The Pi extension tests written for bun's test runner (bun:test). One pinned download, about two CPU seconds, so every runner of this script (GitHub, a kgate pod,
# another Linux host) runs them. A bun already on PATH is used as it is; one installed is kept in the cache folder below and reused.
bun_dir=
sdk_dir=
pwsh_dir=
# One copy of the source tree, and one of each slice, for the whole run: every suite that renders with chezmoi builds them in the shared folder (built once,
# under a lock, by the first that needs it; tests/support/source_tree.py) instead of once per suite process. Off switch: delete these two lines.
DOTFILES_TEST_SOURCE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-source.XXXXXX")
export DOTFILES_TEST_SOURCE_DIR
trap 'rm -rf "$bun_dir" "$sdk_dir" "$pwsh_dir" "$DOTFILES_TEST_SOURCE_DIR"' EXIT
# bun is kept in the same cache folder as the Pi SDK, in a folder named for its pinned version and the machine, and reused: a run with the cache skips the 99 MB
# download, the checksum and the unzip (about 2 CPU seconds). bun_cache is empty when there is no cache folder or bun is already on PATH.
bun_cache=
if ! command -v bun >/dev/null 2>&1; then
  bun_dir=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-bun.XXXXXX")   # filled by node_tests below, in the background
  bun_version=$(awk '$1 == "bun" { print $2; exit }' scripts/ci-tool-pins.txt)
  if [ -n "$bun_version" ] && [ -n "${XDG_CACHE_HOME:-${HOME:-}}" ]; then
    bun_cache="${XDG_CACHE_HOME:-$HOME/.cache}/dotfiles-ci/bun-$bun_version-$(uname -m)"
  fi
fi

# The Windows-bridge tests (tests/agent-desktop) run PowerShell 7.7 or newer: they compile and load a .NET client, which the 7.4.6 in the kgate image failed to load in a pod. A pwsh that is
# already on PATH and is 7.7.0 or newer is used as it is (GitHub's runner); otherwise the pinned 7.7.0 goes into a folder this script removes when it ends.
pwsh_have=$(pwsh --version 2>/dev/null | sed 's/^PowerShell //')
if [ "$(printf '%s\n%s\n' 7.7.0 "$pwsh_have" | sort -V | head -n 1)" != 7.7.0 ]; then
  pwsh_dir=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-pwsh.XXXXXX")
  scripts/ci-install-tool.sh pwsh "$pwsh_dir"
  PATH="$pwsh_dir:$PATH"
  export PATH
fi

# The Pi extension tests that load the Pi SDK from the global node_modules. The two packages go into a throwaway prefix at one version, and NODE_PATH and
# npm_config_prefix point at it (the tests find the SDK by `require` and by `npm root -g`). 1.6.0 is the version tests/pi-patches/btw_pi_160.test.mjs installs.
# About 27 CPU seconds and 170 MB, measured on a loaded host. Bump the version here and there together.
pi_sdk_version=1.6.0
# The installed prefix is kept between runs where a cache folder lasts (a kgate pod's HOME/.cache; GitHub's actions/cache step restores the same folder),
# in a folder named for the SDK version and node's version, so a bump of either installs fresh. A reused prefix is only read by the tests. A run with no
# cache hit installs into a throwaway prefix (sdk_dir, removed at the end) and then copies it to the cache folder, by a rename, so no run sees half a copy.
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
# Off switch: delete the two assignments below and the NODE_COMPILE_CACHE line in node_tests.
node_compile_cache=
[ -n "$sdk_cache" ] && node_compile_cache="$(dirname "$sdk_cache")/node-compile-cache-node$(node --version)"

# A fresh runner's disk is cold: read Chromium's files while the node tests and the pool start, so the shx tests do not wait on it (dotfiles#702).
scripts/warm-chromium.sh &
warm_pid=$!

# The node and bun tests, with the Pi SDK and bun installs they need, run in the background beside the Python pool below: on their own they keep
# about one of the runner's cores busy for half a minute, so the pool no longer waits for them. Their output goes to a log printed once they
# end; ci_wait (after the pool) prints the FAIL line the merge gate reads when any of them fails.
node_tests() {
  set -e
  [ "${shard_extras:-1}" = 1 ] || { echo "node-and-bun-tests: not on this shard"; return 0; }   # CI_SHARD=K/N with K < N: shard N runs them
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
  bun test \
    dot_pi/private_agent/extensions/auto-compact/index.test.ts \
    dot_pi/private_agent/extensions/goal/helpers.test.ts
  # Two node runners at once. The first gives each test file its own process: the Pi patch tests (each starts the patch scripts it tests, and btw_pi_160 has
  # top-level hooks), anthropic-stall-retry (top-level hooks that mock the timers, and it swaps process.env), and the guard's own test. The second runs
  # every other extension test file in one process, which saves a node start and the test runner's start per file (about half the CPU of the node tests).
  # scripts/node-test-leak-guard.mjs fails the test after one that leaves the environment, a global, a timer or the like changed, in any order of files.
  iso_log=$(mktemp "${TMPDIR:-/tmp}/ci-linux-node-isolated.XXXXXX")
  node --experimental-strip-types --disable-warning=ExperimentalWarning --test \
    tests/pi-patches/pi_select.test.mjs \
    tests/pi-patches/apply_no_pi.test.mjs \
    tests/pi-patches/patch_failure_chain.test.mjs \
    tests/pi-patches/refresh_and_verify.test.mjs \
    tests/pi-patches/btw_pi_160.test.mjs \
    tests/pi-patches/btw_pi_180.test.mjs \
    tests/node-no-leak/leak-guard.test.mjs \
    tests/steward-checks/burn-rate.test.ts \
    tests/steward-checks/burn-check.test.ts \
    tests/steward-checks/burn-check-process.test.ts \
    dot_pi/private_agent/extensions/browse-only/index.test.ts \
    dot_pi/private_agent/extensions/anthropic-stall-retry/index.test.ts >"$iso_log" 2>&1 &
  iso_pid=$!
  node_rc=0
  node --experimental-strip-types --disable-warning=ExperimentalWarning --test-isolation=none --import ./scripts/node-test-leak-guard.mjs --test \
    dot_pi/private_agent/extensions/agent-check/index.test.ts \
    dot_pi/private_agent/extensions/axon-playbook/index.test.ts \
    dot_pi/private_agent/extensions/comment-sync/index.test.ts \
    dot_pi/private_agent/extensions/bash-default-timeout/index.test.ts \
    dot_pi/private_agent/extensions/coordinator-helper-gate/index.test.ts \
    dot_pi/private_agent/extensions/hindsight/index.test.ts \
    dot_pi/private_agent/extensions/inspect-prompt/index.test.ts \
    dot_pi/private_agent/extensions/inspect-prompt/profile.test.ts \
    dot_pi/private_agent/extensions/inspect-prompt/session.test.ts \
    dot_pi/private_agent/extensions/lead-turn-end/index.test.ts \
    dot_pi/private_agent/extensions/openrouter-gate/index.test.ts \
    dot_pi/private_agent/extensions/passage-review/index.test.ts \
    dot_pi/private_agent/extensions/pi-patch-guard/index.test.ts \
    dot_pi/private_agent/extensions/refuse-pattern-kill/index.test.ts \
    dot_pi/private_agent/extensions/web-search/codex.test.ts \
    dot_pi/private_agent/extensions/web-search/config.test.ts \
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
    dot_pi/private_agent/extensions/learnings-monitor/store.test.mjs \
    dot_pi/private_agent/extensions/standing-reminder/index.test.ts || node_rc=1
  wait "$iso_pid" || node_rc=1
  cat "$iso_log"
  rm -f "$iso_log"
  [ "$node_rc" -eq 0 ]
}
# kgate's tests share one script rendered through chezmoi (KGATE_SCRIPT): render it once, here, and share it, so each of the kgate shards
# below does not render its own. It is a few tenths of a second of Python and chezmoi, beside the node tests starting.
if [ -z "${KGATE_SCRIPT:-}" ]; then
  kgate_render=$(mktemp "${TMPDIR:-/tmp}/ci-linux-kgate-script.XXXXXX")
  python3 -c 'import sys; sys.path.insert(0, "tests/kgate"); import test_kgate; print(test_kgate.SCRIPT)' >"$kgate_render" &
  kgate_render_pid=$!
fi
wait "$warm_pid"
if [ -z "${KGATE_SCRIPT:-}" ]; then
  wait "$kgate_render_pid"
  KGATE_SCRIPT=$(cat "$kgate_render")
  rm -f "$kgate_render"
  export KGATE_SCRIPT
  kgate_script_dir=$(dirname "$KGATE_SCRIPT")
  trap 'rm -rf "$kgate_script_dir" "$bun_dir" "$sdk_dir" "$pwsh_dir" "$DOTFILES_TEST_SOURCE_DIR"' EXIT
fi
# The node and bun tests start here, after the two waits above, not before them: on the shard that runs them (CI_SHARD=N/N) they used up the CPUs while the browser's files
# were read and the kgate script rendered, and the pool began about 25 s later than on the other shards (run 47796149117: 37 s there against 12 s). They still run beside the
# pool, as before. Off switch: move these four lines back above the `# kgate's tests share one script` comment.
node_log=$(mktemp "${TMPDIR:-/tmp}/ci-linux-node.XXXXXX")
node_started=$(date +%s)
node_tests >"$node_log" 2>&1 &
node_pid=$!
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
# The timing-waits ratchet: a test file may not gain a wait that depends on the clock, and when it loses one its entry in scripts/lint-timing-waits.baseline is lowered.
# It runs beside the pool (about a second) and ci_wait below reports its failure like a suite's.
lint_log=$logs/lint-timing-waits.log
lint_started=$(date +%s)
lint_run() {
  [ "${shard_extras:-1}" = 1 ] || { echo "lint-timing-waits: not on this shard"; return 0; }
  python3 scripts/lint-timing-waits --baseline scripts/lint-timing-waits.baseline
}
lint_run >"$lint_log" 2>&1 &
lint_pid=$!
# ci-par starts the suites in list order: the slow ones go first, so a long one near the end cannot lengthen the job.
# tests/pi-mcp-lazy and tests/kgate are in this pool and go first: their tests mostly wait (about 1 to 3 busy CPUs between them), so they overlap the CPU-bound
# suites and the run does not end with a tail of a few of them alone. pi-mcp-lazy's lifecycle tests move the stand-in's idle clock themselves and
# wait on events, not on elapsed time (tests/pi-mcp-lazy/harness.py, IdleClock). kgate's shards are `python3 -m unittest` processes, every second test id to each, the
# slow ones spread, started from KGATE_SCRIPT, rendered once above; the kgate tests held out of them (tests/kgate/timing-bound.txt) run after the pool, below.
python3 scripts/ci-par.py \
  --split 4 tests/pi-mcp-lazy \
  --shards 2 tests/kgate --hold-file "$kgate_timing" \
  --split 4 tests/heavy-gate \
  --split 4 tests/qmd \
  --split 3 tests/agent-desktop \
  --split 3 tests/agent-browser \
  --split 3 tests/run-and-wake \
  --split 5 tests/t3-workflows \
  --split 3 tests/ci-par \
  --split 3 tests/review-intent \
  --split 3 tests/untested-hunks-check \
  --split 2 tests/ci-main-status \
  --split 3 tests/kgate-split \
  --split 2 tests/running-a-design-trial \
  tests/release-skills \
  tests/session-keepalive \
  tests/comment-sync \
  tests/suite-receipt \
  dot_local/share/agent-alert/tests:test_doorbell.py \
  tests/dotfiles-apply \
  tests/cursor \
  tests/pi-op-shim \
  tests/rustdesk \
  tests/instances \
  tests/op-token \
  tests/chromium-wrapper \
  tests/ci-main-status-gitea \
  tests/ci-install-tool \
  tests/ci-main-status-threads \
  'dot_local/share/session-recap:test_*.py' \
  tests/leak-guard \
  tests/t3-hub \
  tests/seat-policy \
  tests/worktree-reap \
  tests/agent-scratch \
  tests/dotfiles-update \
  tests/pr-open \
  dot_local/share/agent-alert/tests:test_core.py \
  tests/container-mode \
  tests/agent-events \
  tests/release-pins \
  tests/disposition-check \
  tests/agent-kill-guard \
  tests/agent-check \
  tests/lead-turn-end \
  tests/hill-climb \
  tests/support \
  termux/tests \
  tests/profiles \
  tests/known-limits-check \
  tests/plane-page \
  tests/antigravity \
  dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts \
  tests/t3-pin-check \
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
  tests/session-cost \
  tests/mac-backup \
  tests/steward-checks-audit \
  tests/agents-register \
  tests/designing-the-smallest-version \
  tests/t3-hook \
  tests/distilling-requirements \
  tests/agent-kit-switch \
  tests/mcp-ticket-lookup \
  dot_local/share/agent-alert/tests:test_packaging.py \
  tests/main-batch-run \
  tests/skill-scripts \
  tests/agent-host \
  tests/sync-harness-skills \
  tests/refusal-log \
  tests/video-rename \
  tests/deriving-readable-docs \
  tests/axon-playbook \
  tests/log-probe \
  tests/browse-only \
  tests/plane-sync \
  tests/shartifact-vouch \
  tests/t3-link-renew \
  tests/coordinatord-keeper \
  tests/auditing-obligations \
  tests/mistakes-report \
  dot_local/share/agent-harness/canonical/skills/minimizing-prompt-compat-edits/tests \
  tests/initramfs-ssh-unlock \
  tests/homelab-chat \
  tests/ci-coverage \
  tests/lint-timing-waits \
  tests/issue-open \
  tests/computer-use-seat \
  tests/coordinator-helper-gate \
  tests/public-text-check \
  tests/repo-settings-check \
  tests/decisions-scan \
  tests/recap-proof \
  tests/codex-merge \
  tests/stop-running-jobs \
  tests/pi-agents-render \
  dot_local/share/agent-alert/tests:test_packaging_noadapters.py \
  tests/launchd-reload \
  tests/design-principles \
  tests/workshop-enabled \
  tests/pi-idle-rss \
  tests/git-credential \
  tests/test-edit-check \
  tests/pr-body-check \
  tests/schedules-check \
  tests/config-show \
  tests/ssh-probe \
  tests/op-install \
  tests/seed-op-connect-token \
  tests/seat-context \
  tests/pi-settings-modify \
  tests/tmp-on-disk \
  tests/le-verify-clean \
  tests/mcp-pins \
  tests/t3-service \
  tests/pr-record \
  tests/intent-review-check \
  tests/zshenv-op-token \
  tests/loop-engine-bump \
  tests/agent-kit-bump \
  tests/agent-docker \
  tests/hypr-screen-share \
  tests/pi-lead \
  tests/warm-chromium \
  tests/spotlight-workshop \
  tests/triaging-automated-review \
  tests/pnpm-store \
  tests/omarchy-remote-unlock \
  tests/reviewing-prs || status=1

# tests/kgate/timing-bound.txt holds the kgate tests that wait on the clock with a deadline of a few seconds and fail under load. Today every line of it is a pruned test,
# which is defined (and held out of the shards) only with CI_OLD_SUITE=1; with none held this block starts nothing. They run here, after the pool, each in a process of their
# own and all at once, so nothing loads them. Each streams into its own log file, which stays on disk, so a hang or a cancel still leaves what each one printed.
kgate_timing_ids=; [ "${shard_extras:-1}" = 1 ] && kgate_timing_ids=$(cat "$kgate_timing") || :   # on shard N only (the others have none to run)
started=$(date +%s)
(cd tests/kgate && rc=0 && pids= && for id in $kgate_timing_ids; do python3 -m unittest -v "$id" >"$logs/kgate-timing.$id.log" 2>&1 & pids="$pids $!"; done \
  && for p in $pids; do wait "$p" || rc=1; done && for id in $kgate_timing_ids; do cat "$logs/kgate-timing.$id.log"; done && exit $rc) >"$logs/kgate.log" 2>&1 &
kgate_pid=$!
ci_wait tests/kgate "$kgate_pid" "$started"
[ "$shard_extras" = 1 ] && receipt kgate-timing-tail || :
# The node and bun tests ended long before (about half a minute in): their FAIL name has no folder, so a red from them is not named
# to the merge gate as a suite and it refuses to judge it unrelated, as it did when a failure there stopped this script.
ci_wait node-and-bun-tests "$node_pid" "$node_started"
[ "$shard_extras" = 1 ] && receipt node-and-bun-tests || :
cat "$node_log"
rm -f "$node_log"
ci_wait lint-timing-waits "$lint_pid" "$lint_started"
[ "$shard_extras" = 1 ] && receipt lint-timing-waits || :
cat "$lint_log"
cat "$logs/kgate.log"
exit "$status"

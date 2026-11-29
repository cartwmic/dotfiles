#!/bin/sh
# Linux checks for this repo, the same command the CI `tests` job runs: the node tests, then every
# Linux Python suite through scripts/ci-par.py (tests/heavy-gate one test per process, the rest one
# discover process per suite), then tests/kgate in four processes and tests/pi-mcp-lazy, each with its timing-bound tests kept out of the pool load.
#
# Installs nothing. It assumes these are on PATH: chezmoi (the render tests), zsh, lsof and rsync (the
# agent-scratch, zshenv and agent-docker tests), node, and python3 (3.14). tests/omarchy-remote-unlock also
# needs sshd (openssh-server) and skips without it; tests/le-verify-clean needs bwrap (bubblewrap) and skips without it. CI installs chezmoi and the
# apt packages first. On another Linux host, install them yourself, then run this from the repo.
#
# Usage: scripts/ci-linux.sh   (from any directory; it cd's to the repo root). Exit 1 if any step fails.
set -eu

cd "$(dirname "$0")/.."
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

# A pull request runs only the suites its changed files can affect: CI_SCOPE_BASE (the pull request's base commit) makes scripts/ci-scope.py write the
# selection, which scripts/ci-par.py reads from CI_PAR_ONLY and this script reads through `selected`. No base, or a selector that fails: the whole suite.
if [ -n "${CI_SCOPE_BASE:-}" ]; then
  CI_PAR_ONLY=$(mktemp "${TMPDIR:-/tmp}/ci-scope.XXXXXX")
  python3 scripts/ci-scope.py --base "$CI_SCOPE_BASE" --out "$CI_PAR_ONLY" || echo '*' >"$CI_PAR_ONLY"
  export CI_PAR_ONLY
fi
selected() { [ -z "${CI_PAR_ONLY:-}" ] || grep -qxF -e '*' -e "$1" "$CI_PAR_ONLY"; }

# A fresh runner's disk is cold: read Chromium's files while the node tests run, so the shx tests do not wait on it (dotfiles#702).
scripts/warm-chromium.sh &
warm_pid=$!

node --test tests/pi-patches/pi_select.test.mjs
node --test tests/pi-patches/apply_no_pi.test.mjs
node --test tests/pi-patches/patch_failure_chain.test.mjs
node --test tests/pi-patches/refresh_and_verify.test.mjs
node --test tests/pi-patches/btw_pi_160.test.mjs
# A Pi extension is TypeScript: node 22.6 or newer runs it by stripping the types (CI's setup-node step gives it).
# Every test file is run here or named, with the reason it cannot run, in scripts/ci-not-run.txt: tests/ci-coverage fails on one that is neither.
node --experimental-strip-types --disable-warning=ExperimentalWarning --test \
  dot_pi/private_agent/extensions/anthropic-stall-retry/index.test.ts \
  dot_pi/private_agent/extensions/axon-playbook/index.test.ts \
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
  dot_pi/private_agent/extensions/web-search/config.test.ts
# The extensions written as plain modules. The ones that need bun or the Pi SDK are in scripts/ci-not-run.txt.
node --test \
  dot_pi/private_agent/extensions/claude-compat-guard/guard.test.mjs \
  dot_pi/private_agent/extensions/learnings-monitor/capture.test.mjs \
  dot_pi/private_agent/extensions/learnings-monitor/core/index.test.mjs \
  dot_pi/private_agent/extensions/learnings-monitor/memory.test.mjs \
  dot_pi/private_agent/extensions/learnings-monitor/review.test.mjs \
  dot_pi/private_agent/extensions/learnings-monitor/store.test.mjs

wait "$warm_pid"

status=0
python3 scripts/ci-par.py \
  --per-test tests/heavy-gate \
  tests/qmd \
  tests/coordinator-pull-main \
  tests/pi-idle-rss \
  tests/pi-agents-render \
  tests/coordinator-helper-gate \
  tests/instructions-profile \
  tests/pi-settings-render \
  tests/release-skills \
  tests/repo-settings-check \
  tests/pr-body-check \
  tests/pr-open \
  tests/pr-redact \
  tests/public-text-check \
  tests/issue-open \
  tests/intent-review-check \
  tests/review-intent \
  tests/known-limits-check \
  tests/mcp-ticket-lookup \
  'dot_local/share/session-recap:test_*.py' \
  'dot_local/share/passage-review:test_*.py' \
  dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts \
  dot_local/share/agent-harness/canonical/skills/minimizing-prompt-compat-edits/tests \
  termux/tests \
  tests/lead-turn-end \
  tests/pr-record \
  tests/recap-proof \
  tests/ci-coverage \
  tests/pi-op-shim \
  tests/seed-op-connect-token \
  tests/op-token \
  tests/zshenv-op-token \
  tests/agent-scratch \
  tests/run-and-wake \
  tests/video-rename \
  tests/worktree-reap \
  tests/workstream-rank \
  tests/session-cost \
  tests/schedules-check \
  tests/agent-events \
  tests/session-keepalive \
  tests/mistakes-report \
  tests/le-verify-clean \
  tests/instances \
  tests/launchd-reload \
  tests/profiles \
  tests/support \
  tests/stack-map \
  tests/stack-map-merge-check \
  tests/container-mode \
  tests/design-principles \
  tests/agent-kit \
  tests/agent-kit-switch \
  tests/sync-harness-skills \
  tests/codex-merge \
  tests/rustdesk \
  tests/agent-browser \
  tests/dotfiles-update \
  tests/dotfiles-apply \
  tests/op-install \
  tests/loop-engine-bump \
  tests/agent-kit-bump \
  tests/agent-kill-guard \
  tests/config-show \
  tests/disposition-check \
  tests/log-probe \
  tests/refusal-log \
  tests/stop-running-jobs \
  tests/homelab-chat \
  tests/computer-use-seat \
  tests/pi-settings-modify \
  tests/chromium-wrapper \
  tests/shx \
  tests/axon-playbook \
  tests/spotlight-workshop \
  tests/t3-hook \
  tests/cursor \
  tests/agent-host \
  tests/t3-hub \
  tests/seat-context \
  tests/t3-pin \
  tests/t3-pin-check \
  tests/t3-service \
  tests/pi-lead \
  tests/hub \
  tests/pnpm-store \
  tests/workshop-enabled \
  tests/leak-guard \
  tests/agent-docker \
  tests/ssh-probe \
  tests/omarchy-remote-unlock \
  tests/hypr-screen-share \
  tests/agent-desktop \
  tests/hill-climb \
  tests/deriving-readable-docs \
  tests/designing-the-smallest-version \
  tests/auditing-dropped-asks \
  tests/catching-up-the-owner \
  tests/running-a-design-trial \
  tests/status-page \
  tests/distilling-requirements \
  tests/reviewing-prs \
  tests/triaging-automated-review \
  tests/git-credential \
  tests/tmp-on-disk \
  tests/initramfs-ssh-unlock \
  tests/ci-par \
  tests/ci-scope \
  tests/ci-install-tool \
  tests/warm-chromium \
  tests/mcp-pins \
  tests/release-pins \
  tests/ci-main-status \
  tests/ci-main-status-any-repo \
  tests/ci-main-status-gitea \
  tests/ci-main-status-threads \
  tests/kgate-split \
  tests/test-edit-check \
  tests/untested-hunks-check \
  tests/skill-scripts || status=1

# A selected test class or id (a line SUITE#ID of the selection) runs in its suite's folder.
if [ -n "${CI_PAR_ONLY:-}" ]; then
  while IFS= read -r pick; do
    case "$pick" in
      *'#'*) (cd "${pick%%#*}" && python3 -m unittest -v "${pick#*#}") || status=1 ;;
    esac
  done <"$CI_PAR_ONLY"
fi

# tests/kgate and tests/pi-mcp-lazy run after the pool, not in it: each has timing-bound tests that fail under load (the ones in tests/kgate/timing-bound.txt,
# which wait on the clock with a deadline of a few seconds; test_second_stop_still_reaches_a_helper_reparented_by_the_first in pi-mcp-lazy).
# First those two sets, as two processes at once: kgate's timing-bound tests, and all of pi-mcp-lazy. Each streams into its own log file. The
# files stay on disk, so a hang or a cancel still leaves what each one printed. Then the rest of the kgate tests, in four processes
# (every fourth test id to each: the slow ones spread), their counts summed in ci-par's "suite counts". kgate's tests start from a
# script rendered through chezmoi when their module is imported: render it once here and share it through KGATE_SCRIPT, not
# once per process (test_report and test_prune still render their own copy). A value already set stays. Both logs print in full, kgate's first, once all of it has finished.
kgate_timing=tests/kgate/timing-bound.txt   # test ids, one a line
logs=$(mktemp -d "${TMPDIR:-/tmp}/ci-linux-logs.XXXXXX")
echo "[ci-linux] per-suite logs: $logs"
: >"$logs/kgate.log"
: >"$logs/pi-mcp-lazy.log"
kgate_pid=
lazy_pid=
if selected tests/kgate; then
  if [ -z "${KGATE_SCRIPT:-}" ]; then
    KGATE_SCRIPT=$(python3 -c 'import sys; sys.path.insert(0, "tests/kgate"); import test_kgate; print(test_kgate.SCRIPT)')
    export KGATE_SCRIPT
    kgate_script_dir=$(dirname "$KGATE_SCRIPT")
    trap 'rm -rf "$kgate_script_dir"' EXIT
  fi
  kgate_timing_ids=$(cat "$kgate_timing")
  (cd tests/kgate && exec python3 -m unittest -v $kgate_timing_ids) >"$logs/kgate.log" 2>&1 &
  kgate_pid=$!
fi
if selected tests/pi-mcp-lazy; then
  python3 -m unittest discover -s tests/pi-mcp-lazy -v >"$logs/pi-mcp-lazy.log" 2>&1 &
  lazy_pid=$!
fi
if [ -n "$kgate_pid" ]; then wait "$kgate_pid" || status=1; fi
if [ -n "$lazy_pid" ]; then wait "$lazy_pid" || status=1; fi
if selected tests/kgate; then
  python3 scripts/ci-par.py --shards 4 tests/kgate --hold-file "$kgate_timing" || status=1
fi
cat "$logs/kgate.log" "$logs/pi-mcp-lazy.log"
exit "$status"

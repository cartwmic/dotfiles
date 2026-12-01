#!/usr/bin/env python3
"""Regenerate the mutant patches and index.tsv of the mac-tests holdout from the table below.

Run from anywhere:  python3 .hill-climb/mac-tests/holdout/tools/make_patches.py

Each row is one seeded fault: (slug, file, old text, new text, suite dirs, one line on the fault). The old text must occur exactly once in the
file at HEAD; the patch is the unified diff of that one replacement (git apply, -p1, from the repo root). Nothing here touches the working tree.
"""
import difflib
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
ROOT = HERE.parents[2]

TS = "tests/t3-hub"
MUT = [
    # --- tests/mise
    ("mise-kubectl-arch-swapped", "dot_config/mise/config.toml",
     "x86_64|amd64) ARCH=amd64 ;;", "x86_64|amd64) ARCH=arm64 ;;", "tests/mise",
     "install-kubectl downloads the arm64 binary on an x86_64 host"),
    ("mise-spotify-formula-not-cask", "dot_config/mise/conf.d/spotify.toml",
     "      brew install --cask spotify", "      brew install spotify", "tests/mise",
     "install-spotify installs the formula instead of the cask"),
    ("mise-floor-equal-counts-as-older", "run_onchange_after_10_mise_bootstrap.sh.tmpl",
     "if (x[i] + 0 < y[i] + 0) exit 0;", "if (x[i] + 0 <= y[i] + 0) exit 0;", "tests/mise",
     "version_lt treats an equal first field as older, so a current mise is upgraded"),
    ("mise-retire-dangling-link-ignored", "run_once_after_69_retire_research_mise_install.sh",
     'if [ -e "$path" ] || [ -L "$path" ]; then found=1; fi', 'if [ -e "$path" ]; then found=1; fi', "tests/mise",
     "a dangling link left by the retired tool is not noticed, so it is never removed"),
    ("mise-token-source-gh-recorded-as-env", "run_onchange_after_10_mise_bootstrap.sh.tmpl",
     '[ -n "$gh_token" ] && token_source=gh', '[ -n "$gh_token" ] && token_source=env', "tests/mise",
     "the token log says env when the token came from gh"),
    # --- tests/instances
    ("inst-notloaded-exit-code", "dot_local/user_scripts/executable_instances_reconcile.sh",
     "case $_rc in 0) LOADED=yes;; 113) LOADED=no;;", "case $_rc in 0) LOADED=yes;; 3) LOADED=no;;", "tests/instances",
     "launchctl print's exit 113 (not loaded) is read as an error instead of 'not loaded'"),
    ("inst-notready-reason-cut-off-by-one", "dot_local/user_scripts/executable_instances_reconcile.sh",
     "3) _why=$(grep -m1 '^NOT-READY:' \"$TMP/cfg.out\" | cut -c11-210)", "3) _why=$(grep -m1 '^NOT-READY:' \"$TMP/cfg.out\" | cut -c10-210)", "tests/instances",
     "the NOT-READY reason of a setup script keeps the colon of its prefix"),
    ("inst-git-not-required-on-path", "dot_local/user_scripts/executable_instances_reconcile.sh",
     "for _t in node op git; do have", "for _t in node op; do have", "tests/instances",
     "an instance with no git on the daemon's PATH is called ready"),
    ("inst-wrapper-drops-work-extra-path", "run_after_75_instances_reconcile.sh.tmpl",
     """export INSTANCES_COORDINATOR_WORK_EXTRA_PATH={{ includeTemplate "shquote" (dig "instances" "coordinator" "extraPath" "" . | printf "%v") }}\n""", "",
     "tests/instances", "the work wrapper no longer hands extraPath to the reconcile script"),
    ("inst-systemd-unit-restart-always", "dot_local/share/instances/systemd/coordinatord.service.tmpl",
     "Restart=on-failure", "Restart=always", "tests/instances",
     "the Linux unit restarts the daemon after a clean stop too"),
    ("inst-systemd-start-without-now", "dot_local/user_scripts/executable_instances_reconcile_systemd.sh",
     'if ! run_sc enable --now "$UNIT"; then', 'if ! run_sc enable "$UNIT"; then', "tests/instances",
     "a not-running unit is enabled but never started"),
    # --- tests/work-mac-instances
    ("wm-untracked-files-block-the-run", "docs/work-mac/work-mac-instances.sh",
     "--untracked-files=no 2>/dev/null) || fail", "--untracked-files=all 2>/dev/null) || fail", "tests/work-mac-instances",
     "an untracked file in the dotfiles source stops the script like a tracked change"),
    ("wm-hand-action-exit-code", "docs/work-mac/work-mac-instances.sh",
     "  for _l in \"$@\"; do printf '            %s\\n' \"$_l\" >&2; done\n  exit 4\n}", "  for _l in \"$@\"; do printf '            %s\\n' \"$_l\" >&2; done\n  exit 1\n}", "tests/work-mac-instances",
     "a step that needs the owner exits 1 instead of 4"),
    ("wm-not-ready-exit-code", "docs/work-mac/work-mac-instances.sh",
     "     exit 5;;", "     exit 1;;", "tests/work-mac-instances",
     "--enable reports NOT READY with exit 1 instead of 5"),
    ("wm-environment-beats-argument", "docs/work-mac/work-mac-instances.sh",
     '[ -z "$COORD_ARG" ] && COORD_ARG=${COORDINATOR_DIR:-}', 'COORD_ARG=${COORDINATOR_DIR:-$COORD_ARG}', "tests/work-mac-instances",
     "COORDINATOR_DIR overrides --coordinator"),
    ("wm-wrong-setup-marker-checked", "docs/work-mac/work-mac-instances.sh",
     "MARKER=$HOME/.local/state/instances/coordinator-work.configuring", "MARKER=$HOME/.local/state/instances/coordinator.configuring", "tests/work-mac-instances",
     "--enable looks for the personal instance's setup marker, not the work one's"),
    ("wm-wrong-state-config-checked", "docs/work-mac/work-mac-instances.sh",
     "STATE_CFG=$HOME/.local/share/coordinator-work/config.json", "STATE_CFG=$HOME/.local/share/coordinator/config.json", "tests/work-mac-instances",
     "--enable checks the personal state directory for the hand-made setup"),
    # --- tests/launchd-reload
    ("lr-wait-one-poll-too-many", "dot_local/share/launchd-reload/launchd_reload.sh",
     '[ "$_lr_n" -lt "${LAUNCHD_POLLS:-20}" ] || return 1', '[ "$_lr_n" -le "${LAUNCHD_POLLS:-20}" ] || return 1', "tests/launchd-reload",
     "the wait for a job to unload polls 21 times, not 20"),
    ("lr-bootstrap-one-retry-too-many", "dot_local/share/launchd-reload/launchd_reload.sh",
     '[ "$_lr_t" -ge "${LAUNCHD_RETRIES:-3}" ]', '[ "$_lr_t" -gt "${LAUNCHD_RETRIES:-3}" ]', "tests/launchd-reload",
     "a failing bootstrap is tried 5 times, not 4"),
    ("lr-loader-ignores-bootstrap-failure", "run_onchange_after_72_heavy_gate_watchdog_launchd.sh.tmpl",
     'launchd_bootstrap "$label" "$plist" || exit 1', 'launchd_bootstrap "$label" "$plist" || :', "tests/launchd-reload",
     "the watchdog loader reports success when the agent never loaded"),
    ("lr-retire-ignores-failed-unload", "run_once_after_68_retire_sync_claude_pi_auth_launchd.sh",
     '  exit 1\nfi\nrm -f "$plist"', '  exit 0\nfi\nrm -f "$plist"', "tests/launchd-reload",
     "a job that will not unload is reported as retired"),
    # --- tests/spotlight-workshop
    ("spotlight-still-on-exits-zero", "run_onchange_after_80_spotlight_off_workshop.sh",
     '  log ERROR "indexing is still on for $volume after mdutil -i off"\n  exit 1', '  log ERROR "indexing is still on for $volume after mdutil -i off"\n  exit 0',
     "tests/spotlight-workshop", "indexing that did not turn off is reported as success"),
    # --- tests/agent-scratch
    ("scratch-cargo-target-from-cwd", "dot_local/share/agent-scratch/bin/executable_cargo",
     'CARGO_TARGET_DIR=$AGENT_TMP/cargo-target/$(basename "$top")', 'CARGO_TARGET_DIR=$AGENT_TMP/cargo-target/$(basename "$PWD")', "tests/agent-scratch",
     "the cargo target dir is named after the current directory, not the repository root"),
    ("scratch-env-wrong-tmp-dir", "dot_config/agent-scratch/workshop.env",
     'export AGENT_TMP="$AGENT_WORKSHOP_ROOT/macbook/tmp-home"', 'export AGENT_TMP="$AGENT_WORKSHOP_ROOT/macbook/tmp"', "tests/agent-scratch",
     "AGENT_TMP points at a directory the create script never makes"),
    ("scratch-move-reserve-ignores-copy-size", "dot_local/user_scripts/executable_agent_tmp_move.py",
     "if free - stats[1] < self.reserve:", "if free < self.reserve:", "tests/agent-scratch",
     "the free-space reserve is checked before the copy, not after it"),
    # --- tests/agent-events
    ("events-port-range-top-digit", ".chezmoitemplates/agent_events_config",
     "([1-9][0-9]{0,3}|[1-5][0-9]{4}|", "([1-9][0-9]{0,3}|[1-4][0-9]{4}|", "tests/agent-events",
     "an endpoint port from 50000 to 59999 is refused"),
    ("events-machine-slug-too-short", ".chezmoitemplates/agent_events_config",
     '"^[a-z][a-z0-9-]{0,31}$"', '"^[a-z][a-z0-9-]{0,30}$"', "tests/agent-events",
     "a 32-character machine label is refused"),
    ("events-shim-drops-pi", "dot_local/bin/executable_agent-events.tmpl",
     'exec "$script_dir/agent-traces" pi "$@"', 'exec "$script_dir/agent-traces" "$@"', "tests/agent-events",
     "agent-events runs agent-traces without the pi subcommand"),
    ("events-systemd-start-not-restart", "run_onchange_after_77_agent_events_systemd.sh.tmpl",
     "systemctl --user restart agent-events.timer ||", "systemctl --user start agent-events.timer ||", "tests/agent-events",
     "a changed timer is not restarted, so the old schedule keeps running"),
    ("events-launchd-failed-unload-passes", "run_onchange_after_70_agent_events_launchd.sh.tmpl",
     '  log ERROR "could not unload $label; try: launchctl bootout gui/$uid/$label, then chezmoi apply again"\n  exit 1',
     '  log ERROR "could not unload $label; try: launchctl bootout gui/$uid/$label, then chezmoi apply again"\n  exit 0',
     "tests/agent-events", "a LaunchAgent that will not unload does not fail the apply and loses its plist"),
    # --- tests/profiles
    ("prof-traces-no-kit-exit-code", "dot_local/bin/executable_agent-traces.tmpl",
     "  exit 3\nfi\n# Which node", "  exit 1\nfi\n# Which node", "tests/profiles",
     "agent-traces exits 1 instead of 3 when no kit is installed"),
    ("prof-formal-verification-gate-inverted", ".chezmoiignore",
     '{{- if ne .profile "personal" }}\n# creating-formal-verification', '{{- if eq .profile "personal" }}\n# creating-formal-verification', "tests/profiles",
     "the formal-verification skill goes to the work profile and is left off personal"),
    ("prof-shared-text-names-personal-state-dir", "dot_local/share/agent-harness/canonical/instructions/hindsight-guidance.md",
     "- If retrieval returns nothing useful, don't pad — silence is fine.\n",
     "- If retrieval returns nothing useful, don't pad — silence is fine.\n- Notes live in ~/.local/share/coordinator/notes.\n", "tests/profiles",
     "shared agent text names the personal coordinator state directory only"),
    ("prof-doc-row-for-a-personal-path-removed", "docs/profiles.md",
     None, None, "tests/profiles", "the profiles table loses the row of a personal-only path"),
    # --- tests/t3-hub
    ("t3-planner-window", "dot_t3/private_userdata/modify_settings.json.tmpl",
     '(dict "id" "planner" "window" "300000"', '(dict "id" "planner" "window" "200000"', TS,
     "the planner seat compacts at 200000 instead of 300000"),
    ("t3-reviewer-cache-flag-off", "dot_t3/private_userdata/modify_settings.json.tmpl",
     '(dict "name" "FORCE_PROMPT_CACHING_5M" "value" "1"', '(dict "name" "FORCE_PROMPT_CACHING_5M" "value" "0"', TS,
     "the reviewer seat's 5-minute cache variable is set to 0"),
    ("t3-scout-loses-worker-folder", "dot_t3/private_userdata/modify_settings.json.tmpl",
     'has $seat.id (list "builder" "planner" "reviewer" "computer" "scout")', 'has $seat.id (list "builder" "planner" "reviewer" "computer")', TS,
     "the scout seat gets no --add-dir for the worker instructions"),
    ("t3-helper-model-name", "dot_t3/private_userdata/modify_settings.json.tmpl",
     '"CLAUDE_CODE_SUBAGENT_MODEL" "value" "claude-haiku-5-5"', '"CLAUDE_CODE_SUBAGENT_MODEL" "value" "claude-haiku-4-5"', TS,
     "lead, builder and planner helpers default to the wrong Haiku"),
    ("t3-scout-may-run-workflow", ".chezmoitemplates/fleet_seat",
     '(list "ListAgents" "ReportFindings" "ScheduleWakeup" "Workflow")', '(list "ListAgents" "ReportFindings" "ScheduleWakeup")', TS,
     "every seat file but the homelab chat one stops denying the Workflow tool"),
    ("t3-homelab-hook-readarr-kindle-gone", "dot_local/share/agent-harness/hooks/homelab_chat_allowlist.py",
     '"readarr": ("lookup", "add", "kindle"),', '"readarr": ("lookup", "add"),', TS,
     "the homelab chat hook refuses a readarr verb the golden list allows"),
    ("t3-link-skills-failure-passes", "run_after_21_link_skills_and_refresh_seat_files.sh",
     '  cat "$out" >&2\n  exit 1\nfi', '  cat "$out" >&2\n  exit 0\nfi', TS,
     "a failed skill link stops the script with success and skips nothing it should stop"),
    ("t3-trailing-newline-always-dropped", "dot_t3/private_userdata/modify_settings.json.tmpl",
     "\") printf '\\n' ;;\nesac\n{{- end }}", "\") : ;;\nesac\n{{- end }}", TS,
     "the merged settings lose the trailing newline the input had"),
    # --- tests/hub
    ("hub-code-mode-on-personal", "dot_claude/modify_settings.json.tmpl",
     'CODE_MODE_WANT={{ eq .profile "axon-work-computer" }}', 'CODE_MODE_WANT={{ ne .profile "axon-work-computer" }}', "tests/hub",
     "the experimental code mode is switched on for personal and off for work"),
    ("hub-codex-off-removes-any-provider", "dot_codex/modify_private_config.toml.tmpl",
     'top = ours_re.sub("", top)', 'top = key_re.sub("", top)', "tests/hub",
     "turning the hub off also deletes a model_provider the owner set to something else"),
    # --- tests/pnpm-store
    ("pnpm-library-config-other-store", "Library/Preferences/pnpm/config.yaml",
     "/Volumes/Workshop/macbook/pnpm-store", "/Volumes/Workshop/macmini/pnpm-store", "tests/pnpm-store",
     "the two pnpm config files name different stores"),
    # --- tests/agent-browser
    ("ab-focus-no-match-proceeds", "dot_local/bin/executable_agent-chrome",
     'if [ "$count" -ne 1 ]; then', 'if [ "$count" -gt 1 ]; then', "tests/agent-browser",
     "focus with no matching page carries on instead of failing"),
    ("ab-launch-form-a-not-hidden", "dot_local/bin/executable_agent-chrome",
     'a|c) OPEN_FLAGS="-g -j -n" ;;', 'a|c) OPEN_FLAGS="-g -n" ;;', "tests/agent-browser",
     "launch forms a and c no longer ask LaunchServices for a hidden launch"),
    ("ab-download-part-file-returned", "dot_local/bin/executable_agent-download",
     "*.crdownload|*.part) continue ;;", "*.crdownload) continue ;;", "tests/agent-browser",
     "a .part file is returned as a finished download"),
    ("ab-setup-pairing-code-world-readable", "dot_local/bin/executable_agent-browse-setup",
     "umask 077", "umask 022", "tests/agent-browser",
     "the pairing code file is created readable by everyone"),
    ("ab-browse-wrapper-loop-guard-gone", "dot_local/bin/executable_browse",
     'BROWSE_PATH_WRAPPER=1 exec "$shim" "$@"', 'exec "$shim" "$@"', "tests/agent-browser",
     "a shim that lands back on the wrapper loops instead of stopping"),
    ("ab-login-host-suffix-match", "dot_local/bin/executable_agent-login",
     "hostOf(u.href) === host", "(hostOf(u.href) || '').endsWith(host)", "tests/agent-browser",
     "a login for discord.com matches the page canary.discord.com"),
    ("ab-login-host-not-rechecked", "dot_local/bin/executable_agent-login",
     "if (now.host !== host) throw", "if (!now.host) throw", "tests/agent-browser",
     "text is typed into a page that moved to another host after the lookup"),
    # --- tests/agent-docker
    ("docker-empty-inherited-config-overridden", "dot_zshenv",
     'if [ -z "${DOCKER_CONFIG+set}" ] && [ -d', 'if [ -z "${DOCKER_CONFIG-}" ] && [ -d', "tests/agent-docker",
     "DOCKER_CONFIG= (set but empty) is replaced by the agent config"),
    ("docker-config-wrong-context", "dot_config/agent-docker/config.json",
     '"currentContext": "desktop-linux"', '"currentContext": "default"', "tests/agent-docker",
     "the agent docker config points at the wrong context"),
]


def git_show(path):
    return subprocess.run(["git", "-C", str(ROOT), "show", "HEAD:" + path], capture_output=True, text=True, check=True).stdout


def main():
    out = []
    bad = 0
    for n, (slug, path, old, new, suites, fault) in enumerate(MUT, 1):
        text = git_show(path)
        assert text.endswith("\n"), path
        if old is None:  # the docs/profiles.md row of a personal-only path
            row = [l for l in text.splitlines(True) if l.startswith("| `.local/bin/git-credential-gitea-op`")]
            assert len(row) == 1, row
            old, new = row[0], ""
        if text.count(old) != 1:
            print("BAD %s: old text occurs %d times in %s" % (slug, text.count(old), path))
            bad += 1
            continue
        mutated = text.replace(old, new)
        assert mutated != text, slug
        diff = list(difflib.unified_diff(text.splitlines(True), mutated.splitlines(True), "a/" + path, "b/" + path, n=3))
        mid = "m%02d" % n
        (HERE / ("%s-%s.patch" % (mid, slug))).write_text("diff --git a/%s b/%s\n%s" % (path, path, "".join(diff)))
        out.append("\t".join((mid, path, suites, fault)))
    (HERE / "index.tsv").write_text("\n".join(out) + "\n")
    print("wrote %d patches, %d bad" % (len(MUT) - bad, bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

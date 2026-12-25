# tests/

Every folder here holds the tests or proofs for one script, template, skill or setting of this repository. The table below names each folder and what it
covers. A folder holds one of three things:

- **Unittest suites** (`test_*.py`). CI finds them with `python3 -m unittest discover -s tests/<name>`.
- **Node and Bun tests** (`*.test.mjs`, `*.test.ts`), run with the runner `scripts/ci-linux.sh` names for them.
- **Manual proofs** (`proof.py` and the like). They start a real Pi, a real chezmoi or a browser, and are run by hand.

`tests/live/` holds manual live proofs that CI does not run; they are not a test suite.

A test file CI cannot run is named, with the reason, in `scripts/ci-not-run.txt`. The suite `tests/ci-coverage` fails on a test file that is neither run nor named there.

## How to run

One test, a file or a suite: `kgate test` finds the runner and the place (personal profile; `docs/kgate.md`, "kgate test"). One named test is answered here within a minute; the rest runs on the cluster, so put `run-and-wake --` in front of a long one.

```sh
kgate test tests/profiles/test_x.py Class.test_y
run-and-wake -- kgate test tests/profiles
```

Heavy suites go through kgate (the homelab cluster runner, `docs/kgate.md`), not bare on a laptop. Each command below is the form the repo uses.

Everything CI's `tests` job runs, in the sized form `docs/kgate.md` gives:

```sh
run-and-wake -- kgate --cpu 4 --mem 4Gi --mem-limit 6Gi --wait 1800 -- scripts/ci-linux.sh
```

The suites a change can affect (`scripts/test-changed --list` prints the choice and runs nothing):

All tests run through the cluster runner (`kgate`) or the CI scripts (`scripts/ci-suite`, `scripts/ci-linux.sh`, `scripts/test-changed`), which put `scripts/ci-offline/git` ahead of `git` on `PATH` and export `GIT_CONFIG_SYSTEM` to `scripts/ci-offline/gitconfig` so Git's background maintenance stays off across `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_SYSTEM=/dev/null`, and tests that override either `PATH` or Git env vars; direct `python3 -m unittest` on the host is not our normal use.

```sh
run-and-wake -- kgate -- scripts/test-changed
```

One suite:

```sh
run-and-wake -- kgate -- python3 -m unittest discover -s tests/profiles
```

On the personal Mac, `tests/heavy-gate` and `tests/workstream-rank` also go through kgate (profile `kgate.toml`; see `AGENTS.md`):

```sh
run-and-wake -- kgate -- sh -c 'python3 -m unittest discover -s tests/heavy-gate && python3 -m unittest discover -s tests/workstream-rank'
```

A Pi extension's own tests run from its folder with `node --test`; its README says how.

## Folders

| Folder | What it covers |
| --- | --- |
| `tests/agent-browser/` | Browse render, skill and wrapper, `agent-download`, the retirement of agent-chrome (`test_retire_agent_chrome.py`) and the managed Chromium policy installer (`test_chromium_policy.py`) and `browser-1password` (`test_browser_1password.py`, Linux only). |
| `tests/agent-cases/` | The `agent-cases` command with real git and a stand-in `t3`, the rules for a list, a key and a grade, and `scripts/render-review-brief`. The workflow is in `tests/t3-workflows/test_agent_cases_workflow.py`. |
| `tests/agent-check/` | Black-box and conformance tests for agent-check (M1/M2). |
| `tests/agent-desktop/` | `agent-desktop` on every computer: the Linux command, the macOS script, install step and kitty relay, the Windows (G14) bridge and files, the shared bad-call contract, the doc and the live-run record check. Needs PowerShell 7.7 or newer. |
| `tests/agent-docker/` | Black-box tests for the agent docker config (docs/agent-docker.md). |
| `tests/agent-events/` | The agent-events exporter's chezmoi setting (off by default). |
| `tests/agent-host/` | The `agentHost.disableTimers` and `agentHost.removeCoordinatorHook` settings. |
| `tests/agent-kill-guard/` | The bash-engine rules in `bash_rules.py` that refuse `pkill` and the other guarded commands. |
| `tests/agent-kit/` | The pinned agent-kit install. |
| `tests/agent-kit-switch/` | The agent-kit `change` wrapper and its lib: managed on the personal profile only. The retired `workflows` command and bump script are removed there. |
| `tests/agent-scratch/` | Black-box tests for agent scratch on the Workshop SSD (docs/agent-scratch.md). |
| `tests/antigravity/` | Antigravity (agy) on the personal profile: the gate and pin, the T3 bridge, the launch shim and its T3 PATH order, the hooks.json guards (Shell guard, artifact adapter, `agent-check stop`), and MCP, skill and instruction parity. |
| `tests/auditing-obligations/` | The auditing-obligations skill: its input adapters, the session-record cutter and readers, the register merge and shard scripts, and the coverage and verdict checks. |
| `tests/axon-playbook/` | Sync wiring for the private Axon agents playbook (work profile only). |
| `tests/bash-default-timeout/` | Manual proof (`proof.py`) that the bash-default-timeout Pi extension stops a bash call that sets no timeout. |
| `tests/browse-only/` | Every harness wiring replays the shared cases.json through its own rendered config. |
| `tests/change-closeout/` | `change intent`, `brief` and `closeout`: the examples an intent must carry, and what a closeout refuses, reports and logs. |
| `tests/chromium-wrapper/` | The managed ~/.local/bin/chromium wrapper (Pi launch_browser finds it on PATH). |
| `tests/ci-coverage/` | `scripts/check-ci-coverage.py`: a test file CI neither runs nor names in `scripts/ci-not-run.txt` fails. |
| `tests/ci-install-tool/` | `scripts/ci-install-tool.sh`, the CI tool installer. |
| `tests/ci-main-status/` | `ci-main-status` and its merge gate, against a fake `gh` and real git: the hidden-red rule, soft main, the curated and unrelated-merge answers, the personal profile, repo-table call sites and the `FAIL <suite>` lines of `ci-linux`. |
| `tests/ci-main-status-any-repo/` | ci-main-status's required-checks gate for any GitHub repo, against a fake `gh`. |
| `tests/ci-main-status-gitea/` | ci-main-status for a Gitea repo, against a fake Gitea API and a real git repo. |
| `tests/ci-main-status-threads/` | `ci-main-status --threads`, against a fake `gh` that answers the review-threads query from a fixture. |
| `tests/ci-par/` | `scripts/ci-par.py` (the parallel suite runner), `scripts/test-changed` and the CI helper scripts. |
| `tests/ci-reuse/` | `scripts/ci-reuse.py`: whether this tree was already tested, so a merge runs the full suite once. |
| `tests/claude-compat/` | Manual proofs that the Pi Claude-compat extension loads and observes a session. |
| `tests/codex-merge/` | apply_harness_config.sh codex keeps what the Codex app wrote inside the harness markers. |
| `tests/comment-sync/` | PR comment reader and acknowledgment, artifact gate adapters and hook migration. |
| `tests/computer-use-seat/` | The work computer's settings and MCP file for its Computer use seat. |
| `tests/check-files/` | Which file a command, a script or an edit writes, moves or deletes (`hooks/check_files.py`), and two kinds of script judged in all five apps: a speed test that only names a check runs, one that overwrites a check is refused. The ten-minute look at the files of the safety checks, with a stand-in `t3` and `systemctl`. |
| `tests/t3-nightly/` | The nightly update of T3 and the agent programs (docs/t3-nightly.md): the order of the machines, the stop at the first failure, the two checks, and the requests themselves against a stand-in T3, also as the desktop app of the work computer. No test reaches a real T3. |
| `tests/config-show/` | `config-show`: parses each config format and masks every value; nothing from the file leaks into an error. |
| `tests/container-mode/` | Container mode (the agent host pod): which paths and tools are in the pod. |
| `tests/coordinator-helper-gate/` | Render dot_pi/private_agent/extensions/coordinator-helper-gate/config.json.tmpl for both desktop profiles with the real chezmoi. |
| `tests/coordinator-pull-main/` | The daily pull of the work coordinator checkout. |
| `tests/cost-reports-retired/` | The retired `session-cost` command, timer and Monday token audit: a real apply takes their files off the desktop and the agent host and leaves the collected data, a script stops the timer before its units go, and no other file names them. |
| `tests/council/` | The council skill’s independent reviews, evidence checks and comparison of ideas. |
| `tests/cursor/` | Cursor as a harness: `apply_harness_config.sh cursor` (MCP file, except `cursor-exclude.txt`, and skills, on both profiles), parity with the canonical files, the Shell guard, the artifact adapter hooks, the agent-check relay and `cursor-mcp-login`. |
| `tests/decisions-scan/` | Black-box test for dot_local/bin/executable_decisions-scan with a scripted judge (DECISIONS_SCAN_JUDGE), so no model runs. |
| `tests/deriving-readable-docs/` | The deriving-readable-docs skill's scripts (`assemble.py`, `slice.py`, `lint_main.py`, `check_citations.py`, `score.py`, `surfaces.py` and the rest), its SKILL.md and the logs they leave. |
| `tests/design-principles/` | Nothing outside design-principles.md may hard-code how many principles there are. |
| `tests/designing-the-smallest-version/` | design_matrix.py checks, classifies and renders an Axiomatic Design matrix, run through its real CLI. |
| `tests/disposition-check/` | Black-box test for dot_local/share/agent-harness/bin/executable_disposition-check. |
| `tests/distilling-requirements/` | The distilling-requirements skill's scripts (`check_truth.py`, `check_shape.py`, `surface_coverage.py`, `history_signals.py`), its output-shape rules, the owner rows and the run log. |
| `tests/dotfiles-apply/` | `dotfiles-apply`: puts dotfiles on a machine only from a commit the CI gate has approved. |
| `tests/dotfiles-update/` | `dotfiles-update`: updates a machine from the source with no TTY and a stated policy for local edits. |
| `tests/caller-limits/` | `caller_limits.py`: which T3 thread makes a tool call and what it may use, against a scratch copy of T3's record; the wrapper when the script is missing, broken or slow; the settings it is rendered into. |
| `tests/fleet-view/` | `fleet-view`, the owner's check-in: the approved examples on the real script with a private database and stand-ins for `gh` and `open-items`, any mix of records fits one screen and adds up, every source that cannot be read is said, a number keeps its meaning, notes are logged as shown only after they were printed, and the gate counts of `--gate-measures`. Also its reader `fleet_sources.py` and the rule for a plain sentence. |
| `tests/git-credential/` | The `git-credential-gitea-op` credential helper for the Gitea server. |
| `tests/golden-effects/` | Golden effect logs (`work-mac.jsonl`, `work-mode.jsonl`) that `scripts/golden-effects.py` compares against; no test files. Each record lists only the files its run added, changed or removed. |
| `tests/guard-deadline/` | A safety check that hangs refuses the call in each of the five agent apps, a slow one still passes, every limit is longer than the ones inside it, and the guard log names each time-out. The README's stop and put-back commands are refused to an agent in all five. `test_live.py` shows it in the real Claude Code, Codex, Pi and Antigravity; it is skipped unless `GUARD_DEADLINE_LIVE=1`. |
| `tests/harness-parity/` | Compare installed instructions, skills, seat briefs and hook wiring across five harnesses. Check T3 provider bindings, seat settings and scout write restrictions. |
| `tests/heavy-gate/` | Black-box tests for dot_local/bin/executable_heavy-gate. |
| `tests/hill-climb/` | The hill-climb skill's scripts and their performance guards. |
| `tests/homelab-chat/` | The homelab-chat PreToolUse hook (dot_local/share/agent-harness/hooks/homelab_chat_allowlist.py), run as a process the way Claude Code runs it. |
| `tests/hub/` | The CLIProxy hub as the default of Claude Code, Codex and the T3 `codex` instance, behind one switch (hub.enabled). |
| `tests/hypr-screen-share/` | The modify_ script for ~/.config/hypr/hyprland.lua keeps one 1Password no_screen_share=false block and nothing else of its own. |
| `tests/initramfs-ssh-unlock/` | The `ssh_unlock_check_image.sh` initramfs check. |
| `tests/instances/` | Instance LaunchAgent units, the opt-in flag and the reconcile script, with golden files for the rendered units. |
| `tests/instructions-profile/` | The bar table's first-match lookup, over the rendered profiles. |
| `tests/intent-review-check/` | Black-box test for `intent-review-check` (work computer only), the shim that runs the review-record merge rule. |
| `tests/issue-open/` | `issue-open`: opens a GitHub issue after the private-detail check, as each profile renders it. |
| `tests/kgate/` | The `kgate` job runner (pod spec, archive, cache, cancel, receipts). CI runs this suite in the main `ci-par.py` pool (two shards); only `tests/kgate/timing-bound.txt` is held out until after the pool. |
| `tests/kgate-split/` | Tests for dot_local/bin/executable_kgate-split. |
| `tests/known-limits-check/` | Black-box tests for dot_local/share/agent-harness/bin/executable_known-limits-check.tmpl, as the work computer gets it. |
| `tests/launchd-reload/` | The shared wait-then-bootstrap launchd helper. |
| `tests/le-verify-clean/` | Black-box tests for dot_local/bin/executable_le-verify-clean. |
| `tests/lead-turn-end/` | Where the lead's turn-end Stop hook is registered, and which sessions the script skips. |
| `tests/leak-guard/` | `leak-guard` and the `gh` wrapper, as processes with a fake `claude` and a fake `gh`: the two layers and the Pi fallback, hidden terms, repo context, the installers, and the wrapper's budget, classification, policy, rewrites, log and PATH order. |
| `tests/learnings-monitor/` | Proofs for the learnings-monitor Pi extension: core, profile render, UI and source preview. |
| `tests/leaving-pr-comments/` | The leaving-pr-comments skill’s checks for attribution, duplicate replies and thread resolution. |
| `tests/lint-timing-waits/` | `scripts/lint-timing-waits`: finds waits in test code that depend on the clock. |
| `tests/live/` | Manual live proofs (shell scripts) that need a real cluster, a work Mac or a deployed harness; not a test suite. |
| `tests/log-probe/` | Black-box test for dot_local/share/agent-harness/bin/executable_log-probe. |
| `tests/main-batch-run/` | `main-batch-run`: starts a whole-suite CI run on main by hand and records its result. |
| `tests/mcp-pins/` | MCP servers start from a pinned mise install, never through `npx` or `npm exec`. |
| `tests/mcp-ticket-lookup/` | Black-box tests for dot_local/share/agent-harness/bin/executable_mcp-ticket-lookup. |
| `tests/mise/` | The mise bootstrap and install tasks: the PATH an agent harness keeps from `zsh -ilc`, the chezmoi pin, the mise floor, the GitHub token, the record of each set-up step and script, the install tasks (Rust, kubectl, Chrome, Pi, RustDesk, Spotify, uv tools), no tool switched off by name while a wanted one shares its source, no Loop Engine program on a personal machine, and the retired research install. |
| `tests/mistakes-report/` | The mistakes-report's chezmoi gate (data mistakesReport.enabled, default on only on personal Linux) and the script that retires its old timer. `test_rarer.py`: the section "Do failures get rarer?" on made-up rows in memory, and the installed command with the real `plane-item` against a stand-in Plane and `gh`. `test_process_week.py`: the "How the process did" section on made-up rows in memory, from one machine and from two, and the installed command under a scratch home. `test_on_the_desktop.py`: the page on the desktop counts its own logs and names none as missing, and an apply removes the retired copy of the landing log and no data. |
| `tests/native-mcp/` | Manual proof (`proof.py`) of the native MCP migration through a real Pi, with scripted model and MCP traffic. |
| `tests/no-ai-slop/` | Behavioural runner (`run.py`) for the no-ai-slop skill: runs each case through `pi -p` and checks the output with fixed patterns. |
| `tests/node-no-leak/` | `scripts/node-test-leak-guard.mjs`, which fails a node test that leaves state changed. |
| `tests/omarchy-remote-unlock/` | scripts/omarchy-remote-unlock.sh against throwaway local sshd servers with a fake password agent. |
| `tests/op-install/` | The password manager install step, as chezmoi runs it. |
| `tests/op-token/` | `resolve_secret` in `apply_harness_config.sh`. |
| `tests/pi-agents-render/` | Render dot_pi/private_agent/literal_AGENTS.md.tmpl for both desktop profiles with the real chezmoi. |
| `tests/pi-idle-rss/` | `pi_idle_rss.py`: idle memory use of disposable interactive Pi sessions. |
| `tests/pi-mcp-lazy/` | Lazy start of MCP servers in Pi, with a fake idle clock. |
| `tests/pi-op-shim/` | Black-box tests for .texts/op-shim-connect, the personal-profile op shim Pi's shells see (dot_pi/private_agent/bin/executable_op.tmpl picks it). |
| `tests/pi-settings-modify/` | dot_pi/private_agent/modify_private_settings.json.tmpl merges the Pi settings this repository wants into the live ~/.pi/agent/settings.json and keeps everything Pi writes. |
| `tests/pi-settings-render/` | Render dot_pi/private_agent/private_models.json.tmpl with the real chezmoi and a stand-in op. |
| `tests/pi-trim/` | Profile gating, one-time personal cleanup (`98_retire_personal_pi_extras.sh`), and real Pi `DefaultResourceLoader` + hook runtime proof for retiring personal terminal-only Pi extras while keeping work unchanged. |
| `tests/words-check/` | `words_check.py` (fresh reader replacing `plan-record`), against synthetic Plane/T3/shartifacts/seat-models fixtures: clean passes with nothing added, first loss refuses and guides repair, blind `--send-with-missing` refused, re-run with `--send-with-missing` after refusal adds one short `Missing:` line, off-t3 skips the reader, uses the `lead` seat model from `seat-models`, reader error/timeout logs `reader-error` and still opens cleanly, missing pointers/untrusted messages fail closed, no owner text in logs. The cards and requests it guards are in `tests/t3-workflows/test_decision_cli.py`. |
| `tests/plane-page/` | The `plane` MCP server reaches every personal harness and no work, termux or container one. |
| `tests/plane-shared/` | The shared copy of the Plane tools: switching it on and off on a scratch computer with the real chezmoi and list writer, who gets in, the key, the log, the rule for Done in the real Plane program, the watchdog's row, and that other computers keep their files. |
| `tests/plane-sync/` | `plane-sync`, against fake Plane, `gh` and TickTick: the engine and its runs, the TickTick adapter, personal-only isolation, read-only upstream, the log probe, the timer gate and the `schedule-approvals.yaml` reader. |
| `tests/pnpm-store/` | pnpm's store directory on the Workshop volume. |
| `tests/pr-body-check/` | The Plane key gate in `pr-body-check` (personal profile only) and the run without a coordinator checkout. |
| `tests/pr-open/` | Black-box test for dot_local/bin/executable_pr-open.tmpl. |
| `tests/pr-record/` | `pr-record` fills the PR record, and the reviewer brief reaches both desktop profiles. |
| `tests/pr-redact/` | Black-box test for dot_local/bin/executable_pr-redact. |
| `tests/pr-thread-reply/` | `pr-thread-reply` checks, posts and verifies comments and resolves eligible bot threads. |
| `tests/prior-art-clone/` | Black-box tests for dot_local/bin/executable_prior-art-clone: the folder is deleted on exit, error and signal, the size cap stops a run, and only its own folder is deleted. Red controls cut each protection out of a copy; `mutate.sh` does the same to the real file, in a kgate pod. |
| `tests/role-cost/` | `role-cost`, run as a person runs it, with a made-up T3 database and a stand-in `t3`: the shares, the roles, and each reason to stop. |
| `tests/rules/` | Rulebook syntax, render drift and seeded proof failures. |
| `tests/profiles/` | Profile gating: the test record of the work-profile scripts lists only what a run itself changed, and the compare names a listed file that the run did not change, every one-profile path has a row in docs/profiles.md, no Python bytecode is managed, the personal profile is decoupled from the coordinator, and the Cursor, formal-verification, shared-text and Windows rows hold. |
| `tests/public-text-check/` | Black-box test for dot_local/bin/executable_public-text-check, and the list of private words from the chezmoi data to a refusal. |
| `tests/qmd/` | QMD: install and collections, `qmd-export`, `qmd-refresh` and its daily cleanup, the approval and collection-count check, and the macOS schedule and Linux timer. |
| `tests/recap-proof/` | Drive proof.py's public scenario against a scripted external chezmoi. |
| `tests/refusal-log/` | Black-box test for dot_local/bin/executable_agent-refuse, the one way a dotfiles shell command refuses. |
| `tests/release-skills/` | Black-box tests for dot_local/user_scripts/executable_import_release_skills.py. |
| `tests/repo-settings-check/` | repo-settings-check, run as a person runs it, against a scripted `gh` that answers like GitHub does for a repository whose settings are all as expected. |
| `tests/review-intent/` | Black-box test for dot_local/bin/executable_review-intent against a scripted ledger. |
| `tests/reviewing-prs/` | The reviewing-prs skill. |
| `tests/run-and-wake/` | Black-box tests for dot_local/bin/executable_run-and-wake.tmpl (rendered for the personal profile). |
| `tests/running-a-design-trial/` | The running-a-design-trial skill's scripts: `check_design.py`, `log_trial.py`, `pick_skills.py` and `shoot.py`, and its SKILL.md. |
| `tests/rustdesk/` | RustDesk: the client-only setup on the work Mac and `configure_rustdesk.sh` on Linux with a systemd service. |
| `tests/schedules-check/` | The retired schedules-check timer. |
| `tests/seat-context/` | `seat-context`: what Claude Code loads for a seat in a folder. |
| `tests/seed-op-connect-token/` | Seeding the Connect token (dot_local/user_scripts/executable_seed_op_connect_token.sh). |
| `tests/session-keepalive/` | Black-box tests for dot_local/bin/executable_session-keepalive. |
| `tests/shartifact-vouch/` | The shartifacts vouch gate (lock 3). |
| `tests/shx/` | How an agent reaches shartifacts: the MCP entry, picture command and skill as chezmoi renders them for both profiles, the thread header, `shx-note-image`, `shx-waiting` and the core dependency gate. |
| `tests/skill-scripts/` | Tests across every canonical skill's scripts/ folder (dot_local/share/agent-harness/canonical/skills/*/scripts). |
| `tests/spotlight-workshop/` | The Spotlight-off step for the Workshop volume, against a fake `mdutil`. |
| `tests/ssh-probe/` | The phone `Match ... exec` reachability probe in the SSH config. |
| `tests/steward-checks/` | TypeScript tests for the steward burn-rate and burn-check scripts. |
| `tests/stop-running-jobs/` | dot_local/share/agent-harness/hooks/stop_running_jobs.py: the count of a thread's running jobs, and its refusal as the Stop hook of the work profile's builder seat file. |
| `tests/suite-receipt/` | `suite-receipt`, which skips a suite that already passed for the same tree. |
| `tests/support/` | Shared test helpers (`source_tree.py`, `gitcopy.py`, ...) and their own tests. |
| `tests/sync-harness-skills/` | apply_harness_config.sh links canonical skills first, and a canonical skill wins a name collision with an external one. |
| `tests/system-one/` | Source-only proofs for the System One extension and its profile gate. |
| `tests/t3-hook/` | The coordinator's T3 hook on the work profile, and its removal on every personal machine: the Claude Code settings entries (`dot_claude/modify_settings.json.tmpl`) and the Cursor hooks (`dot_cursor/modify_hooks.json.tmpl`). |
| `tests/t3-hub/` | T3 and Claude Code seats: the hub provider instances, token-saving settings, what the installed Claude Code lists to the model under each seat file, the seat env, the cache and Fizzy Grove binary checks and the homelab chat seat's standing check. |
| `tests/t3-link-renew/` | `t3-link-renew`: renews the T3 environment links before they expire. |
| `tests/t3-pin/` | `install_t3.sh --container`: which T3 version a starting container machine gets. |
| `tests/t3-settings-mode/` | `~/.t3/userdata/settings.json` stays mode 600: the T3 settings modify script is named `modify_private_settings.json.tmpl`, and chezmoi leaves a 600 file at 600. |
| `tests/t3-service/` | The Linux T3 service unit script, the default limits for the agents' group, the mark for systemd-oomd, and `agent-limits`. |
| `tests/t3-text-gate/` | The check of public text in T3's own pull request and issue tools: each harness's payload through its installed hook command, broken and missing parts, the off switch and the log. |
| `tests/t3-workflows/` | The T3 workflows (`dot_t3/workflows`): askOwner, vouch, stewards, the look-back jobs and the counting program they send to linked computers, coordinator-clear, agent-cases, decision (`decision-measures` is tested in `tests/blood/`). |
| `tests/terminal-review-recording/` | Outside-in CLI proof (`proof.py`) of `terminal-review-record`. |
| `tests/tmp-on-disk/` | The Linux step that masks `tmp.mount` once, and not again. |
| `tests/triaging-automated-review/` | The triaging-automated-review skill. |
| `tests/video-rename/` | Black-box tests for `video-rename --search` (dot_local/bin/executable_video-rename). |
| `tests/vouch/` | The `vouch` command and `vouch-bench`, and the audit locks in the personal seat playbooks (personal-only). |
| `tests/warm-chromium/` | scripts/warm-chromium.sh reads Chromium's binary and the data files beside it, and nothing when there is no Chromium. |
| `tests/web-search/` | Manual proof (`proof.py`) that the personal and work web-search settings work through a real Pi, offline. |
| `tests/work-mac-instances/` | `docs/work-mac/work-mac-instances.sh`. CI runs this suite in the macOS job only. |
| `tests/workshop-enabled/` | The `workshop.enabled` gate. |
| `tests/workstream-rank/` | The workstream-rank scripts; `mutate.py` runs the suite against a broken copy. |
| `tests/worktree-reap/` | Black-box tests for dot_local/bin/executable_git-worktree-reap. |
| `tests/zshenv-op-token/` | Black-box tests for the 1Password token export in dot_zshenv. |

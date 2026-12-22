# Dotfiles

Personal dotfiles managed with [chezmoi](https://www.chezmoi.io/) and [mise](https://mise.jdx.dev/).

## Overview

This repository is the **chezmoi source** for one person's machines (macOS,
Ubuntu/WSL, and Termux). Chezmoi maps these files onto `$HOME`; mise installs
and versions the tools. Profiles (`personal`, `axon-work-computer`, `termux`)
select what gets deployed. This Git repository is public. A chezmoi
`private_*` source sets the destination's file mode; it does not hide source
content from Git. Keep secret values outside this tree and read them from
1Password at runtime.

Two agent-instruction files exist on purpose and must stay different:

- [AGENTS.md](./AGENTS.md) — repo-only guide for work **in this tree**. Listed
  in `.chezmoiignore`; never deployed. Chezmoi matches ignore rules against
  **destination** names, so this file cannot coexist with a source that deploys
  to `~/AGENTS.md` (same target; `inconsistent state`).
- [dot_pi/private_agent/literal_AGENTS.md.tmpl](./dot_pi/private_agent/literal_AGENTS.md.tmpl) — deploys to
  `~/.pi/agent/AGENTS.md`. Pi loads that agent-directory file first on every
  session, then walks ancestors from the cwd. Source is `literal_AGENTS.md.tmpl` so
  a session whose cwd is under `dot_pi/private_agent/` does not also load the source
  (same text, two paths). Do not also create `~/AGENTS.md`.

**Reference showcase.** `cartwmic/dotfiles` is the reference showcase exemplar repository: the one repo that shows, in public, how a repo run by agents is kept honest. It is held to the shared bar, so its README, docs, tests and CI are meant to be read and copied, not just used.

Humans start at [Quick Start](#quick-start). Agents working in this repo start
at [AGENTS.md](./AGENTS.md). Phone setup is in [termux/README.md](./termux/README.md).
Harness internals are in [dot_local/share/agent-harness/README.md](./dot_local/share/agent-harness/README.md).
Zellij plugin/fork notes are in [dot_config/zellij/README.md](./dot_config/zellij/README.md).
Pi-global agent instructions are in [dot_pi/private_agent/literal_AGENTS.md.tmpl](./dot_pi/private_agent/literal_AGENTS.md.tmpl).

## Quick Start

The `profile` in your chezmoi config picks what gets deployed. `personal` is the
full desktop and agent stack; `axon-work-computer` is the work laptop subset. See
[docs/profiles.md](./docs/profiles.md) for what each profile gets. Prerequisites:

- **personal**: on macOS, Homebrew; `GH_TOKEN` exported for the first apply; and on a desktop, an authenticated 1Password CLI (`op`) that can read the RustDesk item (below).
- **axon-work-computer**: on macOS, Homebrew; `GH_TOKEN` exported for the first apply. The RustDesk item below is for a personal desktop only. The work profile reads 1Password through a service-account token, not the desktop app (see [docs/profiles.md](./docs/profiles.md)).

On macOS, install [Homebrew](https://brew.sh/) first; the mise install script
stops if `brew` is missing. On a `personal` desktop, prepare an authenticated
1Password CLI (`op`) that can read `op://developer/RustDesk/password` before
applying. The RustDesk post-apply helper reads that item using desktop-app
authentication or a host-local service-account token. The owner must provision
access to the item in 1Password; this repository does not create it. When the
RustDesk onchange helper runs on a supported personal desktop, it stops if the
item cannot be read. Confirm access before each personal desktop apply even
when unchanged inputs will skip the helper. Keep the token outside this repository.

Before the first apply on a fresh machine, export `GH_TOKEN` (a GitHub token, no scopes needed) in the shell that runs the apply (on a desktop, export it in the outer shell before the Quick Start block, so both the `init` subshell and the later `chezmoi apply` see it). The mise
bootstrap script passes it to mise as `GITHUB_TOKEN`. Without it, mise is limited to GitHub's 60 anonymous calls an hour and a tool install can fail with a
403. Installing `gh` first does not help: a fresh `gh` has no login, so `gh auth token` returns nothing. The script prints a warning when it finds no token, and appends one line (time and source: `env`, `gh` or `missing`; never the token) to `~/.local/state/mise-bootstrap/token.jsonl`.

The commands below are for a **fresh installation** and stop if a chezmoi
config already exists. On an existing host, preserve that config, inspect its
profile and hooks, and use the [preview/update path](#usage). Do not overwrite
it with an example.

The optional [example config](./example.chezmoi.yaml) includes a source-read
hook, [`.install-password-manager.sh`](./.install-password-manager.sh), which installs
the 1Password CLI (`op`) when no real `op` is on the path: brew on macOS, apt on Ubuntu,
and on any other Linux (x86-64 or arm64) 1Password's own build, whose signature is checked
against 1Password's pinned key before it is put in `~/.local/bin`. On WSL it needs Windows 1Password
CLI `op.exe` on PATH or a working `op`; Termux skips it. When it cannot install it prints its own
line (the package tools on macOS and Ubuntu print theirs first) and stops before apply. Each package or signed-build install, and each refusal, adds one line to
`~/.local/state/install-password-manager/log.jsonl`; the WSL link adds none. Even dry-runs invoke configured source-read
hooks; see [hook preflight](./AGENTS.md#workflow). [`dotfiles-apply`](#applying-a-merged-change-dotfiles-apply)
accepts this one step and no other. The minimal config below omits that hook.

```bash
(
set -eu
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/chezmoi"
for existing in "$config_dir"/chezmoi.*; do
  if [ -e "$existing" ] || [ -L "$existing" ]; then
    printf 'Existing config or backup: %s; preserve it and follow Usage.\n' "$existing" >&2
    exit 1
  fi
done
config="$config_dir/chezmoi.yaml"
printf 'Desktop profile (personal or axon-work-computer): '
read -r profile
case "$profile" in
  personal|axon-work-computer) ;;
  *) printf 'Choose a supported desktop profile.\n' >&2; exit 1 ;;
esac
# Ubuntu/WSL and Arch (Omarchy) need zsh as the login shell; modern macOS already provides it. The zsh files carry the `op` shim and the
# 1Password token env the stack needs at login (see "Linux on Arch (Omarchy)").
if [ "$(uname -s)" = Linux ]; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y zsh
    sudo chsh "$USER" -s /usr/bin/zsh
  elif command -v pacman >/dev/null 2>&1; then
    sudo pacman -S --needed zsh
    sudo chsh -s /usr/bin/zsh "$USER"
  fi
fi
mkdir -p "$(dirname "$config")"
printf 'data:\n  profile: "%s"\n' "$profile" > "$config"
sh -c "$(curl -fsLS get.chezmoi.io)" -- -b "$HOME/.local/bin" init cartwmic
)
```

Then add the local data keys your profile needs to the `data:` block of `~/.config/chezmoi/chezmoi.yaml`. A missing key stops apply and names it; the list is in [Local data keys](./docs/profiles.md#local-data-keys). Then run `"$HOME/.local/bin/chezmoi" apply`, then `exec zsh`.

Complete the applicable [manual steps](#manual-steps) after installation.

### Termux (Android)

Termux is a first-class profile (`profile: "termux"`) — thin SSH jump host,
`.termux` UI config, and ntfy jump handlers. It does **not** install the full
desktop/agent stack. Basic SSH works in stock Termux. Notification jumping and
named-session helpers require the owner's custom signed Termux fork and matching
Termux:API/Boot apps. Preconfigured SSH aliases require the owner's private
network and provisioned keys. See [Termux setup](./termux/README.md) for app,
key, and host configuration before applying this profile.

This fresh-install block also refuses to replace an existing config:

```bash
(
set -eu
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/chezmoi"
for existing in "$config_dir"/chezmoi.*; do
  if [ -e "$existing" ] || [ -L "$existing" ]; then
    printf 'Existing config or backup: %s; preserve it and follow Usage.\n' "$existing" >&2
    exit 1
  fi
done
config="$config_dir/chezmoi.yaml"
pkg install -y chezmoi git openssh coreutils termux-api python vim
mkdir -p "$(dirname "$config")"
printf 'data:\n  profile: "termux"\n' > "$config"
chezmoi init https://github.com/cartwmic/dotfiles.git
)
```

Then add these keys to the `data:` block of `~/.config/chezmoi/chezmoi.yaml`: `sshHosts.server`, `sshHosts.laptop`, `sshHosts.macbook`, `sshHosts.macKvm`, `sshHosts.whonixGw` and `sshHosts.whonixWs`, each with `address` and `user` (the list is in [Local data keys](./docs/profiles.md#local-data-keys)). A missing key stops apply and names it. Then run `chezmoi apply`.

## What's Included

**Shell & Terminal:**

- Zsh with [antidote](https://getantidote.github.io/) plugin manager
- Kitty terminal with Zellij multiplexer
- Starship prompt, fzf fuzzy finder, zoxide smart cd

**Development Tools:**

- Editor: Neovim (LazyVim)
- Git: lazygit TUI
- Languages: Node.js, Python (managed by mise); Rust (managed by rustup)
- Version Management: mise (replaces nvm), rustup (Rust), SDKMAN, gvm

**DevOps/Cloud:**

- Kubernetes: kubectl, k9s, helm, kustomize, kubeseal
- Containers: Docker Desktop on macOS; Docker Engine, Compose, and Buildx on Ubuntu
- Infrastructure: terraform
- Utilities: ripgrep, jq, yq, task, dagu

**AI Tools:**

- Pi coding agent, claude, claude-code-acp
- Portable `session-recap` and `passage-review` workflows; Termux stays an SSH client.
- [QMD](./docs/qmd.md) (`personal` and `axon-work-computer`): local keyword search over notes, repo docs, Pi recaps and (by collection) Pi, Claude Code and Codex sessions; pinned install, collections, one agent skill, `qmd` on PATH for every shell, and an hourly refresh (launchd on macOS, a systemd timer on personal Linux; interval and on/off in chezmoi data `qmd.refresh`) that exports sessions and runs `qmd update`. Embedding and the daily `qmd cleanup` are off by default (`qmd.refresh.embed`, `qmd.refresh.cleanup`; ask #1452).
- [agentsview](https://github.com/kenn-io/agentsview) (`personal` profile only): a local web page and search over Claude Code, Codex and Pi session folders. Run it on demand with `agentsview serve` from a shell where mise is active, because its settings come from mise. It opens `http://127.0.0.1:8080`, and Ctrl-C stops it. Pin and settings: `~/.config/mise/conf.d/agentsview.toml`, `~/.local/share/agentsview/config.toml`.
- `workstream-rank of [--pane P]` prints a thread's priority (lower is more important; 1000 = unranked). With no `--pane` it is the rank of the workstream the calling T3 thread belongs to: the row for `t3:$T3CODE_THREAD_ID`, else the nearest thread above it in T3's thread tree that has a row (a builder takes its lead's rank; `share/workstream-rank/thread_rank.py` reads T3's database read-only). With no `T3CODE_THREAD_ID` it prints 1000. The ranks come from the coordinator's published `~/.local/share/coordinator/rank` (or `$WORKSTREAM_RANK_FILE`); `workstream-rank show` prints the stack. It never errors on a missing or corrupt file. When the walk cannot run it prints 1000, says why on stderr, and records the change in `~/.local/state/workstream-rank/log.jsonl`.
- [`run-and-wake -- CMD`](./docs/run-and-wake.md) runs a job detached (for example `run-and-wake -- heavy-gate --wait 7200 -- CMD`) and, when it exits, sends one message to the T3 thread that started it (with no T3 thread it waits for the job), so a worker can end its turn instead of polling. One log record set per job in `~/.local/state/run-and-wake/log.jsonl`.
- [`plane-sync`](./docs/plane-sync.md) (`personal` only; the 15-minute timer is personal Linux): `plane-sync github|ticktick|check|all` mirrors GitHub issues and Projects drafts and TickTick tasks into the personal Plane (projects `GH`, `TT`) with no model call, read only upstream except that a TickTick task is completed (never deleted) once its Plane item is read back (`PLANE_SYNC_TICKTICK_COMPLETE=0` turns that off); `plane-sync check` never writes and says what it could not prove.
- `kill-mine PATTERN [-SIGNAL] [--dry-run]` (`personal` and `axon-work-computer`; Linux, refuses on macOS): the safe `pkill -f`. Signals only the processes matching PATTERN that your own agent session started (read from `/proc/PID/environ`), prints each PID and command line, exit 1 when nothing matched. The agent hook that refuses `pkill` and `killall` names it first. See the agent-harness README, "Pattern-kill guard".
- `prior-art-clone URL [URL...] -- CMD [ARG...]` (`personal` and `axon-work-computer`): the one way for an agent to read other people's repos. It shallow-clones each URL into its own temp folder, runs CMD there, and deletes the folder when CMD ends, even on error or Ctrl-C. A folder over `PRIOR_ART_CAP_MIB` (default 4096) stops the run with one plain line and exit 3. Each run adds one line to `~/.local/state/agent-ops/prior-art.jsonl`. It deletes only the folder it made.
- `git-worktree-reap [--dry-run] [--min-age HOURS] [REPO]` (`personal` and `axon-work-computer`): after a merge, removes the repo's worktrees whose branch is merged (HEAD in `origin/main`, or, with `gh`, its PR merged with the branch tip as the PR head, which covers squash merges), that no process has open (`lsof +D`) and that have no modifications (`git worktree remove`, never `--force`). A worktree with no commits of its own (or a fast-forward-merged branch, which looks the same) is kept until it is older than `--min-age` hours (default 24). One line per worktree: `removed`, `would remove` or `kept` with the reason. Removing a worktree also deletes its gitignored files (a local `.env`, `node_modules`); untracked files keep it (`kept: has modifications`). It never touches the main checkout and keeps every branch ref.

**Remote access:**

- RustDesk on personal macOS, native Ubuntu/Debian and Arch (Omarchy), with unattended access
- Self-hosted rendezvous and relay configuration
- Shared unattended-access password loaded from `op://developer/RustDesk/password`
- RustDesk on the work Mac as a client only: it controls other machines and cannot be reached
- [`scripts/omarchy-remote-unlock.sh`](./scripts/omarchy-remote-unlock.sh) (personal homelab only; an operations script run on mac-mini, not applied by chezmoi): waits for the Omarchy early-boot SSH server, then types the disk passphrase (read from stdin once, kept in memory, never logged) into it exactly once. `--pin-hostkey` pins the early-boot host key first. Tests: `python3 -m unittest discover -s tests/omarchy-remote-unlock -v`.

## Docker Provisioning

On `personal` profile hosts, `mise run bootstrap` installs Docker Desktop on macOS or Docker Engine from Docker's official apt repository on native Ubuntu. Work profiles, Termux, WSL, and unsupported Linux distributions are skipped. On macOS, provisioning repairs inaccessible legacy `/usr/local/bin` permissions when needed and verifies the Docker and Compose CLIs after installation. Docker Desktop requires one interactive launch to accept its license and finish setup.

On Ubuntu, provisioning refuses to remove conflicting distribution packages automatically. After those are removed explicitly, it installs Docker CE, containerd, Compose, and Buildx, then adds the current user to the `docker` group. Group membership takes effect after logout/login and grants root-equivalent access through the Docker daemon. Docker-published ports can bypass `ufw`; enforce host policy through Docker's `DOCKER-USER` chain where needed.

On the personal Mac, agent shells (Claude Code, T3 Code, Codex and so on) get `DOCKER_CONFIG=~/.config/agent-docker`, a config with no credential helper, so their `docker` commands never run `docker-credential-desktop` (it makes macOS ask "access data from other apps" over and over). Michael's own terminals keep `~/.docker`. See [docs/agent-docker.md](./docs/agent-docker.md).

## RustDesk Provisioning

On `personal` macOS, native Ubuntu/Debian and Arch hosts, `mise run bootstrap`
installs RustDesk when missing (Arch: `rustdesk-bin` from the AUR with `yay`).
WSL skips it. The work Mac gets it as a client only (below); other profiles
skip it. A chezmoi
onchange helper applies rendezvous, relay, server key, password approval, and
service settings when its tracked inputs change. Device identity and trust
data stay machine-local.

On macOS, the helper installs pinned RustDesk 1.4.9 launchd jobs for service
and login-window capture. Daemon logs go under `/Library/Logs/RustDesk`. The
service identity starts from the existing user identity; password rotation
synchronizes only encrypted password storage and salt. RustDesk can start at
the login window after FileVault unlock. A fresh machine needs one graphical
login and RustDesk launch to initialize identity. A first install at the login
window becomes available after the next reboot.

The permanent password lives only in 1Password. Rotate it there, then
reapply with:

```bash
~/.local/user_scripts/configure_rustdesk.sh
```

On macOS, stop RustDesk before changing portable settings. If its LoginWindow
server is active, log in graphically first; a password-only reapplication may
run while RustDesk is open. On Linux, configuration briefly restarts
`rustdesk.service`. Do not run the helper through the RustDesk session being
reconfigured. For service file paths and source maintenance, see
[AGENTS.md](./AGENTS.md) and
`dot_local/user_scripts/executable_configure_rustdesk.sh.tmpl`.

Shared passwords increase blast radius: compromise of one machine or this
1Password item affects every managed RustDesk host.

What stays outside this repo on the Omarchy box: the headless screen-share
picker (`devbox-share-picker`, so RustDesk gets the screen with nobody at the
box) is in the homelab repo, `scripts/omarchy-devbox/host-settings.sh`. On
macOS, Accessibility and Screen Recording approvals are by hand (macOS allows
no other way without device management).

### Work Mac: client only

On `axon-work-computer` (macOS), `mise run bootstrap` installs the RustDesk
cask and `61_configure_rustdesk_client.sh` runs
`~/.local/user_scripts/configure_rustdesk_client.sh`. It writes RustDesk's
own settings to `~/Library/Preferences/com.carriez.RustDesk/RustDesk2.toml`:
`stop-service = Y` (no registration with the ID server, no direct listener),
`direct-server = N`, `enable-lan-discovery = N`, `approve-mode = click` and
`verification-method = use-temporary-password`. It installs no launchd job,
sets no password, reads no secret and uses no sudo. It stops with an error if
RustDesk's launchd service plists exist, and asks you to quit RustDesk if a
setting needs writing while it runs. The apply reruns it whenever the settings
file changes, so turning the service back on in the app is undone on the next
apply. With the local data key `rustdesk.server` set, the client also uses
that ID and relay server; without it, RustDesk's defaults. Check on the Mac:

```bash
lsof -nP -iTCP -sTCP:LISTEN | grep -i rustdesk   # expect nothing
ls /Library/LaunchAgents/com.carriez.RustDesk_server.plist /Library/LaunchDaemons/com.carriez.RustDesk_service.plist   # expect: No such file
grep -E 'stop-service|direct-server' ~/Library/Preferences/com.carriez.RustDesk/RustDesk2.toml
```

RustDesk still opens a UDP socket on port 21119 for LAN discovery; with
`enable-lan-discovery = N` it answers nothing.

## Harness Config Adapters

Author canonical harness-agnostic configuration in this repository:

- `dot_local/share/agent-harness/canonical/skills/`
- `dot_local/share/agent-harness/canonical/mcp/servers.json.tmpl`

Chezmoi deploys these under `~/.local/share/agent-harness/canonical/`, rendering
`servers.json` from its template. Edit the repository sources; harness-specific
adapters project the deployed configuration into supported harnesses.

Current supported harnesses:

- `claude`
- `codex`
- `pi`

Current supported configuration domains:

- `skills`
- `mcp`

For skills and MCP, see [the harness guide](./dot_local/share/agent-harness/README.md).

### Edit standing instructions

Edit [the rulebook](./dot_local/share/agent-harness/rules/) for shared and profile instructions, design principles, the Main inbox and personal seat playbooks. Its paths mirror the generated files one directory up. The harnesses keep reading those generated files. [Guard rules](./dot_local/share/agent-harness/rules/guards.md) describe what the proofs cover and stay in the repository.

Keep a rule's name when you edit its wording. Start a new rule with a line like `<!-- rule show-evidence tier=4 target=3 -->`. The target is optional and defaults to the current tier. For repo bars edit [bars.json](./dot_local/share/agent-harness/seats/bars.json). For seat permissions edit [seats.json](./dot_local/share/agent-harness/seats/seats.json).

1. Run `python3 scripts/rules.py render` and commit the generated files with the source. Use `render --check` to compare without writing.
2. Run `python3 scripts/rules.py check`. To promote a rule, add the enforcement and its breach and allowed examples, then name the proof in the rule comment. The current proofs cover runtime guards. A stronger tier needs a proof for that layer.
3. Run `python3 scripts/rules.py report` for the tier counts, gaps and profile coverage. A dash means the case does not apply. The pod and Linux labels narrow personal coverage. Model proofs use scripted decisions. Each command records its result and duration in `~/.local/state/agent-harness/rules.jsonl`.

A work render difference or a passing disabled guard blocks the change. To undo the migration, run `git revert <merge-commit>` on a branch and follow the normal review and apply steps.

Apply all supported adapters:

```bash
~/.local/user_scripts/apply_harness_config.sh
```

Apply a single harness:

```bash
~/.local/user_scripts/apply_harness_config.sh claude
~/.local/user_scripts/apply_harness_config.sh codex
~/.local/user_scripts/apply_harness_config.sh pi
```

Interactively sync canonical skills (shows diff, prompts before applying):

```bash
~/.local/user_scripts/sync_harness_skills.sh            # interactive
~/.local/user_scripts/sync_harness_skills.sh --dry-run   # preview only
~/.local/user_scripts/sync_harness_skills.sh --yes        # no prompt
~/.local/user_scripts/sync_harness_skills.sh --prune      # also delete unmanaged leftovers
```

Behavior:

- Skills are linked into harness skill directories from the canonical `SKILL.md` bundles.
- `sync_harness_skills.sh` deploys canonical skills with chezmoi (rendered names and contents), showing additions and content changes before applying. It lists orphan skills and leftover files chezmoi does not manage, and deletes them only with `--prune`.
- Claude MCP is generated as a managed setup script and applied through the Claude CLI when available.
- Codex MCP is rendered into a managed block inside `~/.codex/config.toml`.
- Canonical MCP entries are authored in `dot_local/share/agent-harness/canonical/mcp/servers.json.tmpl`.

Notes:

- Harness-specific MCP secrets can be mapped in adapter metadata under `~/.local/share/agent-harness/adapters/<harness>/mcp-secrets.json`.
- Secret-backed adapter metadata is resolved through the 1Password CLI via `op read`.
- Harness instruction files are hand-maintained and split: repo [AGENTS.md](./AGENTS.md) (chezmoi source, not deployed), Pi-global [dot_pi/private_agent/literal_AGENTS.md.tmpl](./dot_pi/private_agent/literal_AGENTS.md.tmpl) (`~/.pi/agent/AGENTS.md`). Claude still uses `~/.claude/CLAUDE.md`; Codex still uses `~/.codex/AGENTS.md`.

## Pi settings (`~/.pi/agent/settings.json`)

Pi rewrites this file itself (the changelog version, the theme, a model or thinking-level choice, `pi install` adding a package). It used to be
rendered whole from a template, so every such write was a local edit of a full-file target and the next `chezmoi update` stopped on it with
exit 1 and no TTY (work Mac, dogfood log E16). It is now a `modify_` script
(`dot_pi/private_agent/modify_private_settings.json.tmpl`) that merges what this repository wants (`.chezmoitemplates/pi_settings_desired`)
into whatever is on disk, and never collides:

| Policy | Keys |
|---|---|
| owned, set on every apply | `defaultProvider`, `defaultModel`, `tuiMode`, `defaultTools`, `codemode`, `compaction`, and `subagents` (the default sub-agent model; work also the thinking switch) |
| seeded, set only while absent (a choice made in Pi is kept) | `defaultThinkingLevel`, `theme`, `hideThinkingBlock`, `lastChangelogVersion`, and each `modelThinkingLevels` entry on its own |
| unioned (ours first, yours kept) | `packages` (an entry of ours replaces yours with the same source, so a pin bump arrives), `enabledModels` |
| untouched | everything else, including `deviceId` and any key a newer Pi adds |

To change a seeded default on a machine that already has it, change it in Pi (or edit the file); the source value only reaches a machine that has none.
A package or model removed from the source stays on machines that already have it (remove it in Pi), and a package written under another form of the same address (`git:github.com/x/y` and `https://github.com/x/y`) counts as a different entry.
Tests: `tests/pi-settings-modify` and `tests/pi-settings-render` (the desired-state template).

## Reading a streaming Pi session

Desktop Pi settings use regular mode on personal and work machines.
`/inspect-session` and **Ctrl+Alt+E** require fullscreen mode: change
`tuiMode` to `"fullscreen"` in the managed Pi settings template, apply the
settings after approval, and start a new Pi process. In fullscreen, they open
a read-only conversation snapshot in the configured external editor, even
during streaming. Closing it returns to the same session; editor changes are
discarded. System instructions, thinking, and abandoned branches are excluded.

`/inspect-prompt` separately opens the assembled system prompt while Pi is
idle. See the [inspector guide](./dot_pi/private_agent/extensions/inspect-prompt/README.md)
for editor configuration and limits. `/inspect-session` depends on Pi 0.87.1's
private fullscreen layout and may refuse to open after an upgrade until the
reader is updated and revalidated.

## Learnings monitor in Pi

The desktop-only Learnings monitor starts off. `/learnings on` enables a
read-only observer for the current saved Pi session; `/learnings flush` asks
it to catch up, `/learnings-review` opens local editable Markdown, and
`/learnings off` stops observation. Advice stays machine-local unless you
explicitly confirm promotion to Hindsight. It does not edit project files.
The observer can read any file accessible to your user without an extra
outside-workspace prompt. Inputs and read results can reach the selected model
provider; privacy filtering can miss secrets, and model spending has no
product-enforced cap. Review these limits before enabling it.

For work machines, install both the extension and Hindsight config, check the
effective bank in the environment that launches Pi, and restart Pi. Missing
settings or environment overrides can select personal bank `cartwmic`; there
is no runtime fail-closed guard. See the
[Learnings guide](./dot_pi/private_agent/extensions/learnings-monitor/README.md)
for configuration, review, promotion, and scripted-backend proofs. Termux
does not deploy the extension.

## Standing reminder in Pi

On desktop profiles, `/reminder` edits one current reminder for the saved Pi
session. Successful editor close activates it; canceled or failed edits leave
the prior value unchanged. Each operator message receives the value current
when Pi processes it, including queued steering. `/tree` keeps the session's
current value; `/fork` and `/clone` copy it into independent sessions. Selected
completed `ask_user_question` results refresh it by default; saved edits or clears
affect the next normal agent request. Unchanged ordinary tool continuations and
unselected extension-generated messages do not independently refresh it. No
control forces a request; transcript/history, private storage, session lifecycle,
and editor handoff rules remain unchanged.

The extension needs the source-managed input-origin runtime patch. Apply both
only after approval, then restart Pi. Its isolated proof currently pins Pi
0.99.2; rerun it after checking patch anchors on upgrades. See the
[extension guide](./dot_pi/private_agent/extensions/standing-reminder/README.md)
and [proof commands](./tests/standing-reminder/README.md). Termux excludes Pi.

## System One in Pi

The `personal` and `axon-work-computer` profiles include
[cartwmic/system-one-tools](https://github.com/cartwmic/system-one-tools)
as one Git package, not an npm package. Termux excludes `.pi`. The local
[System One directory](./dot_pi/private_agent/extensions/system-one/README.md)
is docs-only; there is no second loader. Source reconciliation is not deployment.
Native first-delivery targets are macOS, Pi 0.99.2+ and Node.js 22.19+;
the independent CLI retains Node.js 20+ and macOS/Linux support.

Pi owns native classifier providers and authentication. `/so settings` selects
a default provider/id independently of the chat model and CLI catalog;
`/so use` sets a session override, and `/so ask` selects for one private call.
Agent access starts off. `/so off` governs only `system_one`, not direct native
codemode classification; manual use remains available with separate accounting.
Each evaluation has one 30-second deadline and `maxRetries:2` per native HTTP
operation, not a global three-request cap. See the linked guide for native
object/choice/bool/score inputs and selection lifecycle.

Apply, package installation/update and paid provider tests require separate
approval. The Git URL is unpinned. The scoped
[agent guide](./dot_pi/private_agent/extensions/system-one/AGENTS.md) covers
isolated source checks and rollout. Rendering does not prove a provider call.

### Local Winnow (no API key)

[Winnow-12B](https://huggingface.co/EldanRing/Winnow-12B) is a local Jev-class
model that serves both System One and Pi's native classifier calls. One-time
setup and the catalog entry are in the
[winnow-local guide](./dot_pi/private_agent/extensions/winnow-local/README.md).
Launch it in a terminal you keep open, then check with `/winnow` in Pi:

```sh
cd ~/git/winnow-inference
python3 scripts/serve.py --profile apple-silicon --text-only --alias winnow-12b
```

Nothing starts it at login. It listens on `http://127.0.0.1:8091` and holds
about 13 GB of memory while running; Ctrl+C stops it.

## Phone route

Termux is an SSH client: from the phone, `ssh macbook` opens a login shell on
the desktop. The phone installs no desktop config. See
[Termux phone setup](./termux/README.md).

## Portable recaps

`session-recap` works independently of Pi. It accepts supplied stdin
for one input or a related group, runs the configured argv directly, rejects
blank/nonzero output, and stores dated results under
`${XDG_DATA_HOME:-$HOME/.local/share}/session-recap/records/YYYY-MM-DD/`:

```sh
printf '%s\n' 'Parser is fixed; migration is the next step.' | session-recap create --kind single
printf '%s\n' '{"members":[{"label":"api","text":"API work is complete."},{"text":"Tests remain."}]}' | \
  session-recap create --kind group --label "Release work"
```

Desktop installs default to `auto_publish = false` with no recap command.
Configure an unmanaged `~/.config/session-recap/config.local.toml` with an
executable argv for manual recaps; the editable prompt templates and local
configuration are covered in [`dot_local/share/session-recap/README.md`](./dot_local/share/session-recap/README.md).

## Passage review

`passage-review` freezes a selected file or supplied snapshot, stores multiple
passage comments separately, and can reopen them later. Export only selected
pending note IDs as quoted, attributed feedback; export neither edits the
source nor changes note state or sends text to an agent:

```sh
passage-review new --file notes.md
passage-review open REVIEW_ID
passage-review export REVIEW_ID --note NOTE_ID
```

Its local library works with Pi stopped and stays on the viewing
machine. On Termux, the phone's own profile installs the CLI and local library;
phone-to-desktop SSH output can be reviewed in the phone UI when direct remote
selection capture is unavailable. See
[`dot_local/share/passage-review/README.md`](./dot_local/share/passage-review/README.md).

## T3 hub providers (personal Mac)

**Retired 2026-11-03.** `t3Hub.enabled` now defaults to `false` in `.chezmoidata.toml`, so the next apply removes the
`claude-hub` and `codex-hub` test instances, the Claude settings file for `claude-hub` and (while `hub.enabled` is off) the
`[model_providers.cliproxy]` block. The code stays: set `t3Hub.enabled` to `true` under `data:` to bring them back. What follows
describes them while on.

Two extra provider instances in T3 Code send their traffic through the homelab CLIProxy hub
(`https://cliproxy.example.internal`, home LAN or WireGuard): `claude-hub` ("Claude (hub)") and
`codex-hub` ("Codex (hub)"). They exist on the personal profile on macOS only. `dot_t3/private_userdata/modify_private_settings.json.tmpl`
adds exactly those two ids to `~/.t3/userdata/settings.json` and leaves every other key and instance alone. Keys are read
at run time from 1Password (`op_read_cached.sh`): Claude through the `apiKeyHelper` in
`~/.config/t3-hub-claude-settings.json`, Codex through a `[model_providers.cliproxy]` block that
`dot_codex/modify_private_config.toml.tmpl` appends to `~/.codex/config.toml` (this switch leaves the default provider alone; the
instance selects it with `-c model_provider=cliproxy`). `codex-hub` is not managed, so it keeps `~/.codex` as its home and
uses T3's downloaded Codex binary; the path is written at apply time from `~/.t3/tools/codex/active.json`, so re-apply after
T3 updates its Codex. A re-apply also puts back these two instances if they were edited in the T3 UI; other instances are never touched.

The apply targets are exactly `~/.t3/userdata/settings.json`, `~/.config/t3-hub-claude-settings.json` and
`~/.codex/config.toml` (chezmoi can only target a path whose parent directory exists, so the Claude file is not in its own folder).

**Rollback.** Set `t3Hub.enabled` to `false` under `data:` in `~/.config/chezmoi/chezmoi.yaml` (the default in
`.chezmoidata.toml` is `false`) and apply those three targets. That removes both ids, strips the Codex block and deletes
the Claude settings file (a managed file that renders empty is removed). Everything else in those files stays byte for byte.
Delete the sources afterwards if you want them gone for good. Reverting the commit alone does not remove anything: chezmoi
stops managing the paths, so set the switch first.

Tests: `python3 -m unittest discover -s tests/t3-hub` (the apply tests run on macOS only).

## CLIProxy hub as the default (personal profile)

Every Claude Code and Codex session on the personal profile, on macOS and Linux, goes through the homelab CLIProxyAPI hub (`https://cliproxy.example.internal`,
reachable only from home): T3 threads, the coordinator, subagents, terminal sessions and scripts. One switch, `hub.enabled` (default `true`
in `.chezmoidata.toml`), drives three files, on the personal profile on any OS. The work profile is left out: Michael scoped this to
his personal machines, and the hub is not reachable from the work network. On Linux T3 has no `~/.t3/tools/codex/active.json`, so the T3 `codex`
instance is left as it is there; Claude Code and Codex still go through the hub.

| File | With the switch on | Source |
|---|---|---|
| `~/.claude/settings.json` | `env.ANTHROPIC_BASE_URL` = the hub (no `/v1`) and `apiKeyHelper` = `op_read_cached.sh` on the hub key. `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_API_KEY` are not set: either would outrank the helper. | `dot_claude/modify_settings.json.tmpl` |
| `~/.codex/config.toml` | top-level `model_provider = "cliproxy"` (the `[model_providers.cliproxy]` block it names is kept while either switch is on). | `dot_codex/modify_private_config.toml.tmpl` |
| `~/.t3/userdata/settings.json` | the T3 `codex` instance, which is managed and so ignores `~/.codex`, becomes `setupMode: existing` with T3's downloaded Codex binary (from `~/.t3/tools/codex/active.json`). Its config is left alone when that file is missing. `displayName` is set on `claudeAgent` ("Claude"), `coordinator` ("Claude (coordinator)") and `codex` ("Codex"); no other field of `claudeAgent` or `coordinator` changes (the coordinator repo owns its launchArgs). T3's Usage page reads the hub through `usageLimitSources.cliproxy-hub` (below). | `dot_t3/private_userdata/modify_private_settings.json.tmpl` |

**Rollback.** Set `hub.enabled` to `false` under `data:` in `~/.config/chezmoi/chezmoi.yaml`, then apply the three targets
(`chezmoi apply ~/.claude/settings.json ~/.codex/config.toml ~/.t3/userdata/settings.json`). Each file loses only what it was given:
the Claude URL only if it equals the hub URL, the helper only if it equals ours, `model_provider` only if it equals `"cliproxy"`, and the
`codex` instance goes back to `{"driver":"codex","enabled":true,"config":{"setupMode":"managed"}}` only while it still looks like ours (so an
entry edited by hand is kept). Other env keys, a different helper and every other key stay. Reverting the commit alone would leave the keys
behind, because the scripts would no longer remove them, so the switch stays in the templates. Re-apply after T3 updates its Codex.

**T3 usage from the hub.** Since the switch, T3 can no longer read Claude usage through the claude.ai sign-in. T3 has a built-in
CLIProxyAPI usage source (`docs/user/usage.md` in pingdotgg/t3code, "Connect a CLIProxyAPI hub"; schema in `packages/contracts/src/settings.ts`).
With the switch on, the apply reads the management key (`op://vault/item/management`) with
`~/.local/user_scripts/op_read_cached.sh`, which uses only the service-account token, and writes it as a literal string into
`usageLimitSources.cliproxy-hub.managementKey` (url = the hub, `enabled: true`). T3 moves a literal into its own secret store
(`~/.t3/userdata/secrets`) and leaves a placeholder in `settings.json`, so each apply sets it again. A 1Password reference there
would make T3 run `op` through the desktop app and prompt for unlock, so none is written, and the `secretProviders.onepassword` entry
that #158 added is removed when it still equals that one. If the read fails or does not return a `cpa_` key, the entry is left as it
is and `[modify_settings] WARN` goes to stderr. Switch-off removes the source (and the three displayNames) only while its kind,
label and url are ours.

`t3Hub.enabled` ([T3 hub providers](#t3-hub-providers-personal-mac)) is independent: it only owns the two retired test instances and the Claude
settings file for `claude-hub`.

The old `update_claude_settings.sh` and `reset_claude_settings.sh` (z.ai token and URL) are retired and removed from the personal Mac by
`.chezmoiremove`, with their shell aliases: they wrote `ANTHROPIC_AUTH_TOKEN` or deleted `ANTHROPIC_BASE_URL`, which fights `hub.enabled`.

Tests: `python3 -m unittest discover -s tests/hub -v` (the real-apply tests run on macOS and Linux).

## Instances (Coordinator daemon)

One opt-in flag per instance in the local `~/.config/chezmoi/chezmoi.yaml` (not in git). Applying does everything: directories, first-time config, the LaunchAgent, and the start. Removing the flag stops the daemon. Design: the coordinator's `DESIGN.md` addendum (decisions G1 to G5); procedure of record: the coordinator's `docs/deploy.md`. Retro is no longer an instance: it runs as a durable lead of the coordinator (cartwmic/retro#22, cartwmic/coordinator#497), so there is no `instances.retro` flag, unit or reconcile branch.

```yaml
data:
  instances:
    coordinator:
      enabled: true               # absent or false: off
      repo: /path/to/coordinator  # default: /Volumes/Workshop/macbook/git/coordinator (personal), ~/coordinator-work (work profile)
```

How it works:

- The units are `local.coordinatord` (LaunchAgent) on the personal Mac and `local.coordinatord.work` (the Matrix coordinator) on the `axon-work-computer` Mac. Dotfiles never clones. The checkout must exist at `repo`; otherwise the instance is NOT READY and the apply says what is missing.
- chezmoi manages each unit only as an inert copy in `~/.local/share/instances/launchd/`. `~/.local/user_scripts/instances_reconcile.sh` (run by `run_after_75_instances_reconcile.sh.tmpl` on every apply) copies it into `~/Library/LaunchAgents` only when the instance is ready, then starts it. A file there would be loaded at next login, so a half-configured instance never gets one.
- Every apply prints one status line per instance and the script always exits 0: `READY (started | running | adopted | reloaded)`, `NOT READY: <what>`, `STOP FAILED`, `RELOAD FAILED`. A not-ready instance is retried by the next apply. The last status of an opted-in instance is also kept in `~/.local/state/instances/<name>.status`; an instance that never opted in writes no state, and opt-out removes it.
- On **both desktop profiles**, when `<repo>/src/t3-hook/hook.ts` exists at apply time, `~/.claude/settings.json` also gets the coordinator's T3 hook (`dot_claude/modify_settings.json.tmpl`). The entries come from the hook itself: the template runs `node --experimental-strip-types src/t3-hook/hook.ts --print-settings-json` in the coordinator checkout at render time and installs each printed entry, in printed order, one group per entry (the printed shape is in the coordinator's `src/t3-hook/README.md`, "Settings"). A change to what the hook needs therefore reaches both profiles with no edit here. Each profile runs its own coordinator: **personal** uses `instances.coordinator.repo` (else the personal default) with `COORDINATOR_STATE_DIR=$HOME/.local/share/coordinator`; **axon-work-computer** uses `instances.coordinator.repo` (else `$HOME/coordinator-work`) with `$HOME/.local/share/coordinator-work`. The `enabled` flag is not read, so a daemon installed outside the flag gets the hook without chezmoi managing its unit. Each entry's command runs the hook with `COORDINATOR_STATE_DIR` set and the entry's args; a failClosed entry ends `|| exit 2`, and a t3Only entry starts with the `T3CODE_THREAD_ID` guard. If the file is missing, or on termux, an apply removes exactly those entries and leaves other hooks alone. A checkout that cannot print its entries (an older hook without `--print-settings-json`, output that is not schema 1 JSON, or a run that fails at apply time) keeps the entries already installed: nothing is added or removed, and one `[modify_settings] WARN` line goes to stderr. Every hook command starts with the words in `.chezmoitemplates/node_hook_launcher` (the Claude and Cursor installs share it). On the personal profile they are Node's own compile cache, `NODE_COMPILE_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/node-compile-cache"`, then `node --experimental-strip-types ...`; the work profile keeps the plain `node ...` words, so nothing changes there until Michael applies there. Each hook call is a fresh Node process, and the cache lets it read hook.ts and its imports compiled from disk instead of compiling them again: a warm start uses much less CPU than a cold one (measure it with `scripts/hook-compile-cache-bench.py bench`). The folder is on the home volume, never under `/tmp`; Node makes it when it is missing, goes on without it when it cannot write there (same exit code, no output), and keeps one entry per source file, so there is no cleanup job. `scripts/hook-compile-cache-bench.py` measures the saving and counts hook runs. Applying on the work Mac needs Michael's own confirmation. Tests: `python3 -m unittest discover -s tests/t3-hook -v`; with `T3_HOOK_REPO=<coordinator checkout>` the suite also installs the entries that checkout really prints.
- On the **personal** profile, on macOS and Linux, the CLIProxy hub is the default of Claude Code and Codex; see [CLIProxy hub as the default](#cliproxy-hub-as-the-default-personal-profile).
- First-time config runs when the instance has no config yet (and again if an earlier run did not finish), from the repo's own script (exit 0 ready, exit 3 with `NOT-READY: <what>` not ready yet). Nothing secret is read or stored by dotfiles.
- **An apply never restarts a loaded service.** The only `launchctl` calls are: `print` (read-only, once per enabled or started instance), `bootstrap` of an instance that is not loaded, `bootout` on opt-out or a reload you asked for (a reload also polls `print` until launchd has dropped the job, then retries a failed `bootstrap`; see `~/.local/share/launchd-reload/launchd_reload.sh`, the one helper that scripts 71, 72 and this one share). A changed unit on a running daemon is reported ("NOT restarted"); reload on purpose with `INSTANCES_RELOAD=coordinator chezmoi apply` (or `all`).
- **The coordinator upgrades itself after a pull.** Both profiles run the same coordinator code. When a pull of its checkout changes `src/`, `package.json` or `package-lock.json`, the daemon runs `npm ci` if the lockfile changed, backs up the ledger before a schema change, and exits 75; launchd restarts it (`KeepAlive` on a non-zero exit). An apply still never restarts a loaded service, and the launchd unit does not change. `coordinator config set self_restart off` turns the self-restart off. Dotfiles does not pull the checkout.
- A service that is already running when you first set `enabled: true` (this Mac's coordinator) is adopted: one `print`, the daemon is not touched, and the installed unit is only rewritten if it differs from the managed one (then reported, not reloaded). With no flag on a Mac that never opted in, an apply makes no `launchctl` call at all.
- Opt-out (flag false or removed) acts only on an instance dotfiles started or adopted (ownership is recorded before the unit is installed, so a failed start is cleaned up too). It boots the daemon out and removes the unit file; state, config, tokens, playbooks and logs are kept. The Pi pane keeps running (change `PANE_NOTE` and the opt-out branch in the script if that should change).

### The work Mac (`axon-work-computer`)

The work profile runs one instance, the Matrix coordinator (`cartwmic/coordinator`, `docs/work-instance.md`). Its flag is the same `instances.coordinator.enabled`; the profile picks the variant (instance name `coordinator-work`: unit `local.coordinatord.work`, state `~/.local/share/coordinator-work`, logs `~/Library/Logs/coordinator-work`).

```yaml
data:
  profile: axon-work-computer
  instances:
    coordinator:
      enabled: true                       # absent or false: off. Ships off.
      repo: /Users/you/coordinator-work   # ABSOLUTE path of your checkout; default ~/coordinator-work
      # extraPath: /opt/node/bin   # optional: only if the live unit's PATH starts with tool directories (see below)
```

- **A Mac set up by hand** (the coordinator's `scripts/work-instance-setup.sh` already ran): the config, token file and playbook exist and the daemon runs. Apply once with the flag **off**: it only lays down the inert unit and prints `coordinator-work: not opted in` (no `launchctl` call). Compare it with the live file: `diff ~/.local/share/instances/launchd/local.coordinatord.work.plist ~/Library/LaunchAgents/local.coordinatord.work.plist`. It should be identical (the rendered unit equals what the setup script installs). If the program path and `WorkingDirectory` differ, set `repo` to the checkout the live unit uses; if only the start of `PATH` differs, set `extraPath` to that prefix (no trailing colon). Then set the flag and apply: one `launchctl print`, and the running daemon is **adopted, not restarted**. A unit that still differs is rewritten on disk and reported (`NOT restarted`); reload on purpose with `INSTANCES_RELOAD=coordinator-work chezmoi apply`.
- **A rebuilt Mac** (no config yet): with the flag on, apply runs the coordinator's `scripts/work-instance-setup.sh --yes-this-is-the-work-computer --config-only --rev <HEAD of the checkout> --state-dir ~/.local/share/coordinator-work` once, with `agent-alert`'s directory on its PATH for that run only. That needs the setup script to support `--config-only` and the exit contract of the instance scripts (exit 0 ready; exit 3 not ready yet, with `NOT-READY: <what>` on stdout, for example the owner has not joined the room; any other exit a failure, whose `[FAIL]` line is shown). Until the coordinator repo has `--config-only` the apply ends `NOT READY: setup script ... failed ... Unknown option --config-only` and installs and starts nothing: run the coordinator's handoff by hand, **verify it succeeded**, delete the stale marker of the failed seed (`rm ~/.local/state/instances/coordinator-work.configuring`; it exists so a half config from a failed seed is never trusted), then set the flag (adoption, above).
- `op`, a signed-in Pi, the 1Password Developer vault and every secret belong to the setup script. Dotfiles reads and prints none.
- `docs/work-mac/work-mac-instances.sh` does the "A Mac set up by hand" steps for you (preflight, local data with a backup, the limited apply, the live-unit comparison, and with `--enable` the adoption). It reads the checkout and `extraPath` from the live unit when they are not set. See `docs/work-mac/README.md`.

Tests: `python3 -m unittest discover -s tests/instances -v` (renders against golden units, the work unit against what the coordinator's setup script installs, the reconcile script against a stub `launchctl` with exact call lists, and a scratch-HOME `chezmoi apply` on macOS). `python3 tests/instances/mutate.py` checks the suite catches deliberate breaks of the safety rules, the work variant and the files that feed the script.

## Linux on Arch (Omarchy)

The personal profile runs on an Omarchy box (Arch Linux ARM on Asahi, systemd). The legacy coordinator daemon is retired there: its systemd unit, PATH drop-in and reconcile script are removed from the source, and `.chezmoiremove` takes the deployed copies off on the next apply (the hand-written installed unit stays until it is disabled by hand). Nothing here changes what macOS renders (`python3 tests/profiles/render_diff.py --base <main checkout>` compares both profiles as darwin).

**What the dotfiles need from the machine.** `git`, `curl`, `zsh` installed (the `setup-ubuntu-essentials` task only checks for `cc make curl git zsh unzip zip perl` on a host without `apt-get` and prints the `pacman` line for what is missing; it installs nothing and never runs `chsh`; the login shell is set by the fresh-install block above, `sudo chsh -s /usr/bin/zsh "$USER"`). zsh is the login shell on Linux too, because two things only reach shells that read `~/.zshenv`: the 1Password service-account token and the `op` shim in `PATH` (`dot_zshenv`). A bash login shell (Omarchy's default) never reads that file, so anything started from bash (a T3 terminal, `claude`, `pi`) would run `op` without the token. On an existing Omarchy box that is already installed, run the `chsh` line once and log in again.

**What lands where (all personal, Linux):**

| Piece | Source | Notes |
|---|---|---|
| T3 Code service | `run_onchange_after_74_t3_service_linux.sh.tmpl`, `dot_config/systemd/user/t3code.service.d/10-path.conf.tmpl`, `dot_config/systemd/user/app-t3code.slice.d/90-agent-fence.conf`, `dot_config/systemd/user/t3code-claude-.scope.d/90-agent-ceiling.conf`, `dot_config/systemd/user/t3code-acp-.scope.d/90-agent-ceiling.conf` | T3 writes `t3code.service` itself (`t3 service install`, version-pinned `ExecStart`), so it is never templated. Dotfiles own the drop-in (the PATH, and `SHELL=/usr/bin/zsh`: the user manager took `SHELL=/bin/bash` from passwd before `chsh`, agents' Bash tool runs `$SHELL`, and the 1Password token and `op` shim live in `~/.zshenv`, which only zsh reads) and, on a box with no T3 service, the install (`https://t3.codes/install.sh`, then `t3 service install`). An existing T3 is daemon-reloaded, never restarted; it picks up the drop-in at `systemctl --user restart t3code.service` (then a fresh session's `op whoami` should say `User Type: SERVICE_ACCOUNT`). The second drop-in fences the agent sessions on the control-plane box: `MemoryHigh=12G` and `CPUWeight=10` on `app-t3code.slice` (the parent, because T3 rewrites the child's limits at every start). It throttles and never kills; the reload in script 74 applies it to the running slice. A third drop-in kills a scope at `MemoryMax=6G` with `MemorySwapMax=0`; it applies only to the per-thread Claude and ACP agent scopes (the shared Codex scope and other T3 scopes stay uncapped), and script 74's reload applies it to running scopes. |
| T3 settings | `dot_t3/private_userdata/modify_private_settings.json.tmpl` | Not the `claude-hub` and `codex-hub` pair (`t3Hub`, Mac only). It sets `worktreesDirectory` (`~/t3-worktrees`; the Mac uses Workshop), the auto-compact windows, idle compaction and the `pi` and `seat-*` instances. The hub default (`hub.enabled`) also applies, but the T3 `codex` instance is left alone because T3 on Linux has no `~/.t3/tools/codex/active.json`. |
| heavy-gate and its watchdog | `dot_local/bin/executable_heavy-gate`, `dot_config/systemd/user/heavy-gate-watchdog.service`, `run_onchange_after_73_heavy_gate_watchdog_systemd.sh.tmpl` | Reads `/proc/meminfo`, `/proc/loadavg` and `/proc/pressure/io`; no kernel pressure level on Linux, so memory free >= 30% is the whole memory rule. A disk pressure limit (`HEAVY_GATE_MAX_IO_PRESSURE` or `~/.config/heavy-gate/max-io-pressure`, off unless set) refuses a start while the disk is busy, and every decision and job is logged to `~/.local/state/heavy-gate/log.jsonl`; the agent hook requires the gate for heavy commands on Linux outside the agent host pod. Same command line and exit codes. Tests: `python3 -m unittest discover -s tests/heavy-gate -v` (`test_linux.py`). |
| Pi | `dot_config/mise/conf.d/linux.toml`, the `install-pi` task in `dot_config/mise/config.toml` | Omarchy ships Pi as a lazy system mise tool; the official installer refuses to replace a mise-installed Pi. The Linux-only conf.d file sets mise `disable_tools = ["pi"]` (mise stops installing, updating and putting Omarchy's copy on `PATH`), and `install-pi` first runs `mise uninstall --all --yes pi` and `mise reshim` if a copy is installed, then runs the managed installer into `~/.pi/agent/bin`. The installer puts its entry in the first of `~/.pi/agent/bin` and `~/.local/bin` on the task's `PATH`, and no shell profile has `~/.pi/agent/bin`, so `install-pi` (new install or existing) also links `~/.local/bin/pi` to `~/.pi/agent/bin/pi` when `~/.local/bin/pi` does not exist; without it `pi` is not found in bash or zsh. macOS is untouched (the link is Linux-only). By hand: `mise uninstall --all --yes pi && mise reshim && mise run install-pi`, or only `ln -s ~/.pi/agent/bin/pi ~/.local/bin/pi`. Tests: `python3 tests/mise/test_install_pi_mise_copy.py -v`. |
| Hyprland | `dot_config/hypr/modify_hyprland.lua` | Omarchy's `/usr/share/omarchy/default/hypr/apps/1password.lua` sets `no_screen_share` on 1Password windows, which show as a black box in screen shares and RustDesk. The modify script keeps one marked block at the end of `~/.config/hypr/hyprland.lua` (loaded after the defaults) with a rule that sets it to `false`; the rest of the file is Omarchy's and passes through. Personal Linux only. After an apply, `hyprctl reload`. Check: open a 1Password window, then `hyprctl getprop address:<addr> no_screen_share` prints `false`. Tests: `python3 -m unittest discover -s tests/hypr-screen-share -v`. |
| Agent desktop helper | `dot_local/bin/executable_agent-desktop` and `dot_local/share/agent-desktop/session.sh` (Linux), `run_onchange_after_66_agent_desktop_macos.sh.tmpl` (Mac), `windows/` (G14) | One command, `agent-desktop`, so agents (and Michael by hand) can see and drive the screen on four computers. The same eight actions everywhere: `shot FILE [REGION]`, `windows`, `focus NAME`, `move X Y`, `click X Y [left\|right\|middle]`, `type TEXT`, `key KEY [MOD...]`, `cursor`; on the Macs and the G14 also `ui ARGS...`, which lists and clicks an app's controls by name through Vercel's agent-desktop, pinned at v1.3.1. Omarchy: the Hyprland script, `~/.local/bin/agent-desktop` (personal Linux only; needs `wlrctl` from the AUR, a missing tool exits 69 and names its package). Omarchy details: Hyprland 0.56.2 here uses a Lua config: the old `hyprctl dispatch movecursor 737 277` and `focuswindow class:X` fail with a Lua syntax error, so the helper uses `hyprctl dispatch 'hl.dsp.cursor.move({x=737,y=277})'` and `hyprctl dispatch 'hl.dsp.focus({window="class:X"})'`. Hyprland has no click dispatcher, so a click is a move followed by `wlrctl pointer click left`. Needs `wlrctl` from the AUR (`yay -S --needed wlrctl`); a missing tool exits 69 and names its package. Agent shells under `t3code.service` start before Hyprland and inherit neither `WAYLAND_DISPLAY` nor `HYPRLAND_INSTANCE_SIGNATURE` (so bare `grim` and `hyprctl` fail); `dot_zshenv` sets both in every agent zsh from `~/.local/share/agent-desktop/session.sh` (source `dot_local/share/agent-desktop/session.sh`), which picks the newest Hyprland instance whose `hyprland.lock` pid is still running, so a Hyprland restart is followed with no export and a stale folder is ignored. A signature already in the shell is kept while its instance is live and replaced (with `WAYLAND_DISPLAY`) when its instance is gone, as when t3code outlived a Hyprland restart; with no live instance nothing is changed. `agent-desktop` and the other callers (`dot_zshenv`) call the same function. Macs: the `66` install step copies the macOS script and the pinned Vercel binary (both profiles). G14: run `windows/install.ps1` once over ssh (dotfiles never deploys `windows/`). Setup per computer, the one-time Mac permissions, the G14 unlock and the work-Mac rule are in [docs/agent-desktop.md](docs/agent-desktop.md). Reproduce on Omarchy: `chezmoi apply ~/.local/bin/agent-desktop ~/.local/share/agent-desktop ~/.zshenv` (after the preflight in AGENTS.md), then in a new agent shell `grim /tmp/x.png`, `hyprctl cursorpos` and `agent-desktop cursor`. Tests: `python3 -m unittest discover -s tests/agent-desktop -v`. |
| Browse and its helpers | `dot_config/mise/conf.d/browse.toml`, `dot_local/bin/executable_agent-download`, `dot_local/share/chromium-policies/browse-extension.json` and `run_onchange_after_96_chromium_browse_policy_linux.sh.tmpl` (personal Linux: force-installs the extension in daily Chromium), `run_onchange_after_91_browse_setup.sh.tmpl`, skill `using-browse` | OpenCode Browse is the agents' browser tool on both profiles (`browse` MCP server); `agent-download` finds a file a browser click downloaded; Browse drives the one daily browser (Chromium on personal Linux, Chrome on the Mac); there is no separate agent browser. Pair Browse once: [Agent browser](./dot_local/share/agent-harness/README.md#agent-browser). |
| Unlock the disk over SSH | `dot_local/share/initramfs-ssh-unlock`, `run_onchange_after_88_initramfs_ssh_unlock_linux.sh.tmpl`, `dot_local/user_scripts/executable_ssh_unlock_check_image.sh` | Adds a small SSH server (dropbear, key only, your `~/.ssh/homelab` key) to the early-boot screen of the Apple Silicon box, on the USB network cable only; WiFi and routes are untouched. From another machine: `ssh -t -i ~/.ssh/homelab -o IdentitiesOnly=yes -o HostKeyAlias=omarchy-unlock root@<cable address>`, then type the disk passphrase (the session runs only the passphrase prompt). The apply installs a mkinitcpio hook and a drop-in `/etc/mkinitcpio.conf.d/zz-ssh-unlock.conf`, builds a test image under `/var/tmp` and checks it, saves the current boot image as a Limine entry `known-good`, then rebuilds the boot image with `limine-mkinitcpio`; it never reboots. After any kernel update: `sudo ~/.local/user_scripts/ssh_unlock_check_image.sh /boot/efi/EFI/Linux/omarchy_linux-aurora.efi`. Kernel option `ssh-unlock=off` (edit the Limine entry) turns the server off for one boot. To undo: `sudo rm /etc/mkinitcpio.conf.d/zz-ssh-unlock.conf && sudo limine-mkinitcpio`; `sudo limine-entry-tool --remove-uki known-good` drops the saved image. Tests: `python3 -m unittest discover -s tests/initramfs-ssh-unlock -v`. |
| ssh | `private_dot_ssh/modify_config.tmpl`, `private_dot_ssh/modify_private_authorized_keys.tmpl` | The phone `Match ... exec` probes use BSD `nc -G` on macOS (unchanged). On Linux they use `/usr/bin/timeout 1 /usr/bin/bash -c ': </dev/tcp/ADDRESS/8022'` (Omarchy ships no `nc`; `-G` is BSD-only; bash is explicit because ssh runs `exec` through the login shell, zsh, which has no `/dev/tcp`). `authorized_keys` passes every existing line through and appends the dotfiles key (`cartwmic@chezmoi`) once, on every OS including Linux (Michael's decision on ask 845). Tests: `python3 -m unittest discover -s tests/ssh-probe -v`. |
| `Library/` | `.chezmoiignore` | Ignored off macOS, so `chezmoi apply` no longer lists `Library`, `Library/LaunchAgents` and `Library/Preferences` as directories to add. |
| Rust and cargo | `install-rust` and `install-cargo-tools` in `dot_config/mise/config.toml`, `dot_config/mise/conf.d/linux.toml` | rustup owns Rust (`~/.cargo/bin`), never mise. Both tasks put `~/.cargo/bin` ahead of any mise shim and source `~/.cargo/env`, so `chezmoi apply` works from bash as well as zsh (only `~/.zshenv` puts it on `PATH`); `install-rust` tests for the real `~/.cargo/bin/rustup`, not `command -v rustup`, and removes a symlink-only `~/.local/share/mise/installs/rust` left by an earlier `mise use rust` (then `mise reshim`). `linux.toml` adds `rust` to `disable_tools`. By hand: `rm -rf ~/.local/share/mise/installs/rust && mise reshim && mise run install-rust`. Tests: `python3 tests/mise/test_install_rust.py -v`. |

**Also personal WSL hosts.** The Linux gates match every personal Linux host, so a WSL host also gets the T3 settings file and the T3 drop-in. Most of it is inert there (the T3 install script skips WSL), but the git credential script replaces any GitHub helper the host already has (for example Windows Git Credential Manager) with `gh auth git-credential`, so git over HTTPS there then needs `gh auth login`. A WSL host also gets the pre-push author guard and its two hook settings (same Linux gate), and needs a git new enough to run config hooks.

**Reproduce on a fresh box:** install `git curl zsh` with `pacman`, `chezmoi init` with the personal profile, set `sshHosts.*` in `~/.config/chezmoi/chezmoi.yaml`, `chezmoi apply`, then `systemctl --user status t3code heavy-gate-watchdog`. Linger (so the units run without a login) and host packages are the machine's own setup, not these dotfiles. The git credential helper is `run_onchange_after_76_git_credential_linux.sh` (sets `credential.https://github.com.helper` and `credential.https://gist.github.com.helper` to `!gh auth git-credential`, replacing any version-pinned gh path; the header has the by-hand command and the undo); `run_onchange_after_77_git_identity_linux.sh` sets `user.name` and `user.email` the same way, only when unset; `run_onchange_after_82_git_author_guard_linux.sh` sets `hook.authorguard.event` and `hook.authorguard.command` so the pre-push author guard runs before each push (it refuses a push whose new commits have a blank or placeholder author or committer); the dotfiles manage no other git config.

**Kept on purpose, live only.** `apfs-fuse` and `apfsutil` sit in `~/.local/bin` as aarch64 binaries. Michael decided to keep them. They are not installed by chezmoi and have no source here.

**macOS-only pieces, and whether Linux needs them:**

| macOS piece | Linux |
|---|---|
| agent-events LaunchAgent (`70_agent_events_launchd.sh`) | Not ported. It exports agent metrics to the homelab collector; the coordinator does not read them. |
| QMD refresh LaunchAgent (`71_qmd_refresh_launchd.sh`) | Not ported. `qmd` itself installs through mise; the hourly index refresh is search freshness, not the coordinator. A systemd timer is the port if wanted. |
| heavy-gate watchdog LaunchAgent (`72_...`) | Ported (the row above). |
| Spotlight off for Workshop (`80_...`) and the agent scratch on Workshop (`81_...`, `.config/agent-scratch`) | `/Volumes/Workshop` is the Mac's disk; nothing to port. |
| `Library/` plist for the work coordinator | The work (Matrix) coordinator is macOS. |

## Tool Management with mise

mise selects Node.js and Python versions. rustup selects Rust toolchains:

```bash
# Install multiple Node versions
mise install node@20 node@18

# Switch versions globally or per-project
mise use -g node@20              # Global default
mise use node@18                 # Current project

# In a project whose .nvmrc contains "18"
cd project/
node --version                   # mise selects that project's Node version
```

mise reads `.nvmrc`, `.node-version`, and `mise.toml` files automatically.

**Common commands:**

- `mise ls` - List installed tools
- `mise upgrade` - Update all tools
- `mise install` - Install missing tools
- `mise doctor` - Check setup

## Structure

```
.chezmoitemplates/   # Shared template fragments (not deployed)
.github/             # CI workflows (not deployed)
.texts/              # Helper scripts that run scripts copy into place (not deployed as-is)
Library/             # macOS files (LaunchAgents, Preferences); deployed on macOS only
bin/                 # Phone-only scripts (deployed on the termux profile only)
docs/                # Repo docs (not deployed)
dot_claude/          # Claude Code config, agents and fleet seat files
dot_codex/           # Codex config, rules and hooks
dot_config/          # ~/.config: mise, nvim, kitty, lazygit, zellij, agent-harness and more
dot_cursor/          # Cursor config
dot_gemini/          # Gemini config
dot_local/           # ~/.local: bin scripts and share (agent-harness, instances, tools)
dot_pi/              # Pi agent config and extensions
dot_t3/              # T3 Code workflows and settings (~/.t3)
dot_termux/          # The phone's ~/.termux
private_dot_ssh/     # ~/.ssh
scripts/             # CI and repo maintenance scripts (not deployed)
termux/              # Termux setup docs and helpers (not deployed)
tests/               # Test suites (not deployed)
windows/             # Windows install script and files for the G14 (not deployed)
utils.sh             # Shell helpers (is_wsl and others) sourced by the zsh config; not deployed on termux
```

Top-level `dot_*` and `private_dot_*` files and folders land in the home folder as dotfiles; `private_dot_zshrc.tmpl` is the zsh config and `dot_zsh_plugins.txt` the Antidote plugin list. The `run_*` scripts are chezmoi's install and apply hooks: `run_once_after_00_install_mise.sh` installs mise first, and `run_onchange_after_10_mise_bootstrap.sh.tmpl` installs the tools once mise is there. Tool versions are in `dot_config/mise/config.toml`; for the Zellij plugin and fork notes see `dot_config/zellij/README.md`.

## Platform Support

- **macOS**: Homebrew + mise
- **Ubuntu/WSL**: apt + mise
- **Arch Linux (Omarchy), personal profile**: pacman for host packages (the machine's own setup, not these dotfiles) + mise; see [Linux on Arch (Omarchy)](#linux-on-arch-omarchy)

Desktop tool installation runs through the profile-gated mise bootstrap after `chezmoi apply`. Termux uses its own package setup in `termux/README.md`.

## Usage

Edit **source** in this repository (or via `chezmoi edit` on a destination
path). Apply to materialize `$HOME`. Onchange scripts re-run when their
inputs change (mise bootstrap, harness apply, Pi patches, RustDesk, and so on).

```bash
# Edit config files
chezmoi edit ~/.zshrc
chezmoi edit ~/.config/mise/config.toml

# Preview, then apply (auto-runs mise bootstrap if config changed)
chezmoi apply --dry-run --verbose
chezmoi apply
```

`chezmoi re-add` is a silent no-op on templated source files — change the
`.tmpl` in this tree instead. `chezmoi diff` shows live destination on the
**a/** side and source on **b/** (inverted from a usual source→target diff).

## Updating a machine: `dotfiles-update`

`dotfiles-update` (deployed to `~/.local/bin` on both desktop profiles) is the one command that brings a machine up to date, with no TTY.
Plain `chezmoi update` stops with exit 1 at the first file that was edited on the machine and that the source also wants to change
("has changed since chezmoi last wrote it?", then "could not open a new TTY"), and applies nothing past it. This command instead pulls the
source and decides each pending path from chezmoi's own record of what it last wrote (`chezmoi state dump`), never from a status code
(`chezmoi status` shows a blank first column for a path chezmoi never recorded even when a different file is already there, and shows
only the directory itself for a directory it would remove). **It applies a path only when that loses nothing, and holds everything else:**

| The pending path | What `dotfiles-update` does |
|---|---|
| does not exist here (a new file) | applies it |
| exactly what chezmoi last wrote (same type, bytes and permissions) | applies it |
| a directory that stays a directory | applies it as itself, never its contents |
| a directory the source drops, every file in it unedited chezmoi work | applies it (removes it) |
| edited here, or a file chezmoi never wrote is in the way, or you deleted it here | HOLDS it, with the reason and what an apply would add and remove |
| a directory the source drops that holds files chezmoi did not write (even a `.DS_Store`), a different case spelling, a symlinked parent | HOLDS it |
| a new file inside a directory that is held (for example one you deleted) | waits, listed as such; it is applied right after that directory when you `--take-source` it |
| a path the source REMOVES (`.chezmoiremove`, `remove_`, an `exact_` directory's extras) that is edited here or was never written by chezmoi | HOLDS it ("the source removes it, apply would delete it") |
| a git-repo external (`.chezmoiexternal.toml`, `type = "git-repo"`) | refreshed by name with the `git pull` its definition sets (this repo's uses `--ff-only`) when its `refreshPeriod` is due; `chezmoi status` never lists one. A failed pull prints git's last lines and exits 1 |
| `--take-source` on a path inside a held directory whose directory is not taken in the same run | stays held, and says so (its parent would be missing) |
| `run_` scripts | run only when nothing is held (a script may depend on a held-back path); a script that fails has the end of its output printed and recorded |

What it prints, every time:
- `source at <sha>, was <sha>`: the source checkout's commit after the pull and before it (`(no new commits)` when they are equal).
- Each `run_` script that ran, with its exit code: `script 65_agent_kit_install.sh   exit 0   (its output says: ...)`. The note shows the first
  output lines that say warn, error or fail (any case, so a harmless "0 failed" is flagged too), because a script can exit 0 while failing inside (the agent-kit install did). A script that exits
  non-zero stops the run: it is named with its code and `dotfiles-update` exits 1. (`chezmoi apply --verbose` shows neither. Each due script is run by chezmoi on its own, `chezmoi apply --include=scripts PATH`, into its own file, so chezmoi keeps its normal run record and nothing a script prints is ever parsed; the exit code is read from chezmoi's own last line.)
- `nothing to update.` when no file or changed script is pending. `chezmoi status` still lists every `run_after_` script after every apply (they run on
  every apply by design, for example `75_instances_reconcile.sh`); that is not a pending change, so it says `clean: N always-run script(s)` and why,
  and still runs them as `chezmoi apply` would.
- A record of every real run (not `--dry-run`): one JSON line in `~/.local/state/dotfiles-update/log.jsonl` with the source commits, what was applied, taken (and
  where your copy was saved), kept, held (with the reason), waiting, the scripts with their exit codes, and the exit code.

Exit 0: everything applied. Exit 3: something is held and needs a decision (the list is printed). Exit 1: the pull, a read or an apply failed.
Decide each held path with a flag, no prompts, then run it again: `--take-source PATH` saves your copy under
`~/.local/state/dotfiles-update/<UTC time>/` and applies the source version of that path; `--keep-local PATH` leaves it as it is for now
(it is listed again next run). There is no "take everything" flag. `--dry-run` reports only; `--no-pull` skips the pull.
A machine whose files chezmoi never recorded (a fresh state, or paths applied before chezmoi tracked them) holds every pending path that already
exists, because nothing proves it is chezmoi's own; settle each once. A `modify_` target that an app has rewritten (Claude or Codex settings) is held on a source
change for the same reason, until you take or keep it.
First install on a machine that has not got it yet (for example the work Mac, where `chezmoi update` already fails): `chezmoi update --apply=false`
then `chezmoi apply ~/.local/bin/dotfiles-update`, and from then on `dotfiles-update`.
Like `chezmoi apply`, it also deletes unmanaged files inside an `exact_` directory only when every one of them is unedited chezmoi work, and a `run_` script's output is shown when it fails (its last 15 lines).
Known limits: when a script template does not render, `chezmoi status` fails, so nothing is applied and it exits 1 with chezmoi's error (plain `chezmoi apply` would apply the files and run the earlier scripts first). `run_before_` scripts run after the files and the `run_after_` scripts, not before the files as plain `chezmoi apply` orders them (none exist in this repo). And when the source turns a plain file into a directory, `chezmoi status` itself fails (`.foo/bar: not a directory`), so `dotfiles-update` prints that error, applies nothing and exits 1. Look at the path with `chezmoi diff PATH`, then `chezmoi apply PATH` it yourself.
To keep a local edit for good, adopt it: `chezmoi re-add PATH` (plain files) or change the template.
Tests: `tests/dotfiles-update` (real chezmoi, scratch repository and HOME; the red control is plain `chezmoi apply` failing in the same state).

## Applying a merged change: `dotfiles-apply`

`dotfiles-apply` (personal profile only: it refuses on any other, and is not deployed there) is the one command that puts dotfiles on an agent machine. The rule it
follows is "deploy only a commit `ci-main-status --tip` approves": a merge is not a deploy, and a bare `chezmoi apply` after a merge installs a commit whose tests may
not have finished (and may be half of a change). Builders, leads, the Loop Engine and agent-kit bump tools call it; nothing else should apply on a shared machine.

    dotfiles-apply --contains <merge commit> <destination path>...    # a change: only its own paths
    dotfiles-apply --contains <merge commit> --whole-commit           # everything pending in the tested commit
    dotfiles-apply                                                    # bring the machine to the newest tested commit
    dotfiles-apply --dry-run ...                                      # ask the gate, say what it would do, change nothing
    dotfiles-apply --contains <merge commit> <path>... --allow-open-run <run id>   # a workflow-file change, with an open run named by its id

- It asks `ci-main-status --tip dotfiles --contains <commit>` for a tested main commit that contains your merge (after a squash merge, the merge commit; with no `--contains`,
  the checkout's base). The gate says no until the main run that covers your merge has passed (a run cancelled by a newer push is covered by the next one). Then nothing is
  applied and the command exits 1: wait, and run it again.
  Every pull request runs the full suite across 11 Linux and four macOS runners. The required `ci-ok` job checks that all 15 runners passed,
  along with `release-pins` and `pr-checks`. The `pr-checks` job runs preflight and checks test edits, rule rekey trailers, proof shape,
  the refusal baseline and test coverage. Each runner verifies its own results, so you can rerun just the failed jobs.

  On a push to main, `plan` looks for a successful pull request run on the exact same Git tree. It checks every required job before reusing that run.
  A different tree or missing evidence triggers the full suite. Manual runs always run the full suite and can pass only on main.
  `release-pins` runs even when the suite is reused and keeps the `pin-lag` issue up to date on main.

  The `ci-ok` summary shows elapsed time from run creation, including runner queues. The two-minute target is advisory.
  If the median across ten pull requests exceeds two minutes, use the runner logs to find and rebalance the slowest suites.
  To undo the change, run `git revert <merge-sha>` and submit the revert for review.

  A whole-suite run of main on demand stays available: `main-batch-run dotfiles [--prs N,N]` starts `ci.yml` on main by hand, waits, and appends a line for every outcome
  (a refused start, no run, a timeout, a red and a green included) to the measures file (`MAIN_BATCH_MEASURES`, else on the personal profile `~/.local/state/main-batch-run/measures.jsonl`, else the old coordinator file `.../setup-design-sweep/fast-tests/m30/measures.jsonl`; `dotfiles-apply` writes its curated-apply rows to the same file). No gate requires it.
  `dotfiles-apply` deploys the newest main commit that has a green run, a manual run included (`ci-main-status --tip dotfiles --contains` reads `push` and `workflow_dispatch` runs).
  When no green run contains the merge it says `untested`, then tries the curated route below, and refuses naming the pull request that has no receipt.
  The change-course number is read from the measures file: a main red found later, by a run started on demand, that a merged pull request's curated set missed, more than twice in the
  first 10 merges (the queries are in `main-batch-run`'s help). The pin bump tools do not start a main run. Before they merge, each runs the suites its pull request touches on kgate,
  one job each, from a clean worktree of the PR head (`RECEIPT_SUITES` in the tool: `tests/release-pins` for agent_kit_bump.py, `tests/release-skills` and `tests/loop-engine-bump` for
  loop_engine_bump.py); kgate's log of them is the receipt, and their apply takes the same route as any other: a green main run, or receipts.
  **Curated.** When no green run contains your change, `dotfiles-apply` asks the gate once more (`ci-main-status --tip dotfiles --contains SHA --curated`).
  Main's head is applied when every pull request merged since the newest green main commit has a green kgate receipt for its merged head (the same reader as agent-kit's soft
  gate: every command kgate ran on that head and tree, each one's newest run exiting 0). A green main run still wins. If one pull request has none (nothing ran, the newest run failed,
  or kgate ran green only on an older head), it refuses with the message above and names that pull request. A receipt is for the pull request's head, not for the squash commit
  main holds. A curated apply leaves a row in the measures file with `"curated": true`, the pull requests and the receipts it relied on; so does a refusal that names a pull request
  (`"curated": false`, `refused_pr`).
  A red dotfiles main no longer holds a pull request (soft gate), and the routes that let a pull request merge as the pin fix or as unrelated to the red accept a green run
  started by hand on its branch, or a green kgate receipt on its head, as well as a `pull_request` run. The receipt is the pull request's own curated set: any commands kgate ran on
  that head and tree, each one's newest run exiting 0, and the gate's line names them. It is not tied to a fixed command set, because the owner's rule is a curated set per
  pull request; the route's other conditions (no change to a failing suite, to what the red commit changed, or to CI files) do not rest on the receipt.
- It moves the chezmoi source checkout to that tested commit by fast-forward, never to the tip, and stops, leaving the checkout alone, when it is not on `main`, has
  uncommitted changes or has its own commits.
- With paths it applies those paths only (each as itself, and a named directory also stands for the pending paths under it; the directories above a new one first; a script, named by the path `chezmoi status` shows,
  through chezmoi so its run is recorded). It stops, applying nothing, when anything else is pending that you did not name, and lists it. `--whole-commit` (or no paths)
  takes everything pending, by `dotfiles-update --no-pull`, which holds back a path edited on the machine and says so. `--leave-pending PATH` (repeatable) names a path
  that a later run applies, so it does not stop this one; the Loop Engine and agent-kit bump tools use it for the scripts a bump leaves for a full apply.
- A change that is already on the machine is "nothing to do" and exit 0, and the line names the tested commit and the run that tested it (the log has both).
- A Loop Engine bump and an agent-kit bump in one PR (`agent_kit_bump.py --pr N`) cannot each apply only their own files, because each leaves the other's pending: take the
  tested merge once with `--whole-commit`, then run both tools again.
- It shows `chezmoi diff`, applies, then exits 1 unless nothing it applied is still pending.
- A change to a workflow file (`~/.t3/workflows/*.ts`, from `dot_t3/workflows/` in the source) is refused while a `change`, `merge-gate` or `vouch` run is open on the host
  (`running`, `waiting` or `paused`). The command reads them with `t3 workflow list --status <status> --json` (read only: nothing is started or changed in T3). The check runs before the
  checkout moves, and a dry run checks the same way, from the files that differ between the checkout and the tested commit. A commit that changes no workflow file is not checked, and `t3` is not called.
  It stops with outcome `open-runs` and exit 1, moving and applying nothing: it names each open run (run id, workflow, status, title) and prints the one command that goes ahead, with
  `--allow-open-run <run id>` for every stopped run. The override is per run: `--allow-open-run` is repeatable and there is no blanket flag. An id that is not an open run in scope is ignored, with a note.
  If `t3` cannot be read (missing, exits non-zero, prints what is not a list of runs, or says more runs follow than it listed), the run stops with outcome `t3-error`, exit 1, and does not go ahead.
  A direct `dotfiles-update` is not checked; it bypasses this command, as it bypasses its other checks.
- A stop file, `~/.local/state/dotfiles-apply/stop`, holds a run before it moves or applies anything: create it to hold an apply a tool is about to make, remove it to let runs go on.
- Every run, refused ones too, is one line in `~/.local/state/dotfiles-apply/log.jsonl`: the time, the sha it was given, the tested commit, the CI run that tested it, the paths applied, the paths asked for and the ones left to a later run, the open runs it stopped on (`open_runs`) and the ones overridden with `--allow-open-run` (`allowed_runs`), the caller (the T3, Codex or
  Claude session id) and the outcome (`applied`, `nothing-to-do`, `dry-run`, `untested`, `other-pending`, `stopped`, `still-pending`, `open-runs`, `t3-error`, ...). `grep '"outcome": "applied"'` answers "was this applied from a tested commit", and
  `jq -s 'group_by(.outcome) | map({(.[0].outcome): length}) | add'` counts what ran and what was refused. If the command refuses with `untested` for more than two hours on a change whose own checks have
  been green, the wait on main's run is the problem to fix, not the gate.
- The pod start script that applies at every container start does not call it yet (it lives in the homelab repository). The hook rule that refuses a bare `chezmoi apply` in an agent session is a separate change.

- Before it writes anything it keeps a copy of the present files for `dotfiles-undo` (next section). If it cannot, it applies nothing and stops with outcome `undo-copy`; `--no-undo-copy` goes ahead without a way back.

Tests: `tests/dotfiles-apply` (real chezmoi and git against a scratch source and HOME, and a stub gate that answers like the real one; `test_the_bad_day` is the past case),
`tests/loop-engine-bump` and `tests/agent-kit-bump` (their apply step goes through the command).

## Going back: `dotfiles-undo`

When a new version of the setup breaks this machine, one command puts the last good version back. It needs no AI and no network (personal profile only).

    dotfiles-undo              # the newest older version whose install finished; it prints the command that goes forward again
    dotfiles-undo --list       # the saved copies
    dotfiles-undo --to COPY    # one of them, by its commit or its time, older or newer
    dotfiles-undo --dry-run    # what would change

How it works. Before a new version writes anything, `dotfiles-apply`, `dotfiles-update` or a whole `chezmoi apply` keeps a full copy of the present setup: every file chezmoi manages here,
chezmoi's own state, and what the setup scripts write. An undo first keeps such a copy of what is there now, then puts back each path that differs, and reads all of it again.
Copies are in `~/.local/state/dotfiles-undo/saved/`, private to you, each file at its own path. The run says every path it changed, every path it left alone and why, and writes one line to
`~/.local/state/dotfiles-undo/log.jsonl`. Exit 1 means that something was refused, or that a setup file is not back; the message names it and says what to run.

It does not guess. It changes nothing, shows the copies and asks for `--to` when:

- the last install or undo did not finish: a setup script failed, `dotfiles-update` held back a file you edited, `--leave-pending` left one, or an undo was cut off;
- the source checkout is at another commit than the one recorded, so something may have been put in with no copy made;
- what you gave to `--to` can be more than one version.

What it leaves alone and names:

- `~/.ssh/authorized_keys`, always, also when it is missing: an old copy could take a key away or bring a removed one back;
- a file that chezmoi creates once and then leaves to you, when it is there;
- a new file in a folder that setup scripts fill, because nothing says whether a script or you made it;
- every folder: none is removed, so a folder that only the newer version had stays, empty but for your own files;
- whatever is behind a link. When a link, a folder or something else now stands where a setup file was, that path is "not restored" (exit 1).

What to know:

- A file you changed since the install is replaced too. Your version is in the copy, and comes back when you go forward. In `~/.claude.json` only the list of MCP servers changes.
- An old copy can bring back a token that was replaced since. The output names each restored settings file that can hold one.
- `chezmoi apply PATH`, a folder, or `--exclude=scripts` runs no setup script, so it keeps no copy.
- On a machine that installs with `dotfiles-apply` or `dotfiles-update`, the version that first brings this command is not recorded as finished, so the undo after the next install asks
  for `--to`. To avoid that, run `dotfiles-undo save --from <that commit>` and then `dotfiles-apply` once more. A machine that uses a plain whole `chezmoi apply` needs nothing: its scripts record the first install.
- A plain whole `chezmoi apply` goes on when no copy can be made (a container starts that way) and says so loudly; the next undo then asks for `--to`. `dotfiles-apply` and `dotfiles-update` stop
  instead; `dotfiles-apply --no-undo-copy` goes ahead without a way back.
- An undo holds the next `dotfiles-apply` and `dotfiles-update` with a stop file until you go forward or remove that file. Nothing else obeys it: a plain whole `chezmoi apply`, which is how a
  container starts, puts the newest tested version in again. So in a container an undo lasts only until the next start.
- Not covered: programs (mise, system packages, T3), whether a service runs, `/etc`, and anything on GitHub. No service is started, stopped, restarted or told to read its unit files again.
- Nothing removes old copies yet; each run says how much space they take.
- If the installed command is itself broken, run the one in a copy: `python3 ~/.local/state/dotfiles-undo/saved/<time>/files/.local/bin/dotfiles-undo --to COPY`.

Tests: `tests/dotfiles-undo`. The rehearsal on real versions of this repository, by the path a machine takes, is `tests/live/dotfiles_undo_rehearsal.py`.

## Renaming numbered videos (`video-rename`)

Personal profile only, on macOS and Linux (which personal machine holds the videos is not decided). The work profile and the phone do not get it.

`video-rename` has two jobs, both on a website you configure:

- **Numbered files to titles** (`video-rename FOLDER`, below): `12345.mp4` becomes the video's title.
- **Titled files to `<id> - <title>`** (`video-rename --search PATH...`, [at the end of this section](#adding-the-id-to-titled-videos)): `An Example File Name.mp4` becomes `12345 - An Example File Name.mp4`. It extends this command rather than adding a second one because it uses the same site, the same config file and the same name cleaning, delay and undo log.

Some of your video files are named with a number (`12345.mp4`), one per video on a website. `video-rename` looks each number up on that website and renames the file to the video's title. It never names the website: you describe it in a config file that stays on your Mac (`~/.config/video-rename/config.toml`, never committed; chezmoi is told to leave that folder alone).

### Fill in the config

1. Copy the example: `mkdir -p ~/.config/video-rename && cp ~/.local/share/chezmoi/docs/video-rename.example.toml ~/.config/video-rename/config.toml`, then open it.
2. Open one of the videos in your browser. Copy its address from the address bar and replace the number in it with `{id}`. That is `url_template`. For example, `https://example.invalid/video/12345` becomes `https://example.invalid/video/{id}`.
3. Find where the title shows, and set `title_from`:
   - **The browser tab's name is the title** (the usual case). Use `"html"`, the default, and leave the rest.
   - **The title is in the page text but the tab says something else.** Right-click the title on the page, choose Inspect, and look at the line around it, for example `<h1 class="video-title">Some Title</h1>`. Use `"regex"` and write `title_regex = '<h1 class="video-title">(.*?)</h1>'`. The brackets mark the part to keep.
   - **The address gives you a data page (JSON) rather than a normal page.** Open it in the browser; you will see `{ "data": { "title": "Some Title" } }`. Use `"json"` and write the route to the title: `title_json_path = "data.title"`. A number steps into a list: `items.0.name`.
4. Cut site boilerplate. If tab names look like `Some Title | Example Site`, add `strip = ["\\s*\\|\\s*Example Site$"]` (a regular expression for what to remove; it is removed from every title).
5. If the site only shows videos when you are signed in, copy the `Cookie: ...` request header from your browser's developer tools (Network tab, click the page request) into a text file, one `Name: value` line per header, and set `headers_file` to it. Keep that file out of git.
6. Only if your file names are not plain numbers (say `video-12345.mp4`): set `id_regex = "^video-([0-9]+)$"`, with brackets around the number.

### Use it

- `video-rename ~/Movies/folder` is a **dry run**: it prints `old -> new` for every file and changes nothing. Look at the list first.
- `video-rename ~/Movies/folder --apply` renames the files and writes an undo log in `~/.local/state/video-rename/`. The last line it prints is the log's path.
- `video-rename --undo ~/.local/state/video-rename/undo-<time>.jsonl` puts every name back. It leaves alone a file that is gone or whose old name has been taken since.

What it does with edge cases: it never overwrites a file (a clash gets ` (2)`, ` (3)`); `/` and `:` in a title are replaced so macOS accepts the name, and the extension is kept; a file whose title cannot be found is listed at the end and left as it is; files that no longer have a numeric name (already renamed) are skipped, so you can run it again any time on the same folder as new videos arrive. A title that is itself only digits (a film called `1984`) would look like an id on the next run, so that file is left numeric and listed with that reason; the same goes for any title your `id_regex` matches, so anchor `id_regex` with `^` and `$`. It looks at the files in the folder itself, not in folders inside it. `--delay SECONDS` (or `delay_seconds` in the config) sets the wait between requests, 1 second by default. It needs Python 3.11 or newer, which the mise setup provides.

### Adding the id to titled videos

For files named only by their title (`An Example File Name.mp4`). The site's video pages look like `https://<site>/video/<id>/<title-slug>`, and `--search` finds the id by searching the site for the file's title.

Setup: in the same `config.toml`, set `search_template` to the site's search address with `{query}` where the search words go. Open the site, search for a word, and copy the address from the address bar, replacing the word with `{query}`. `url_template` is not needed for this. The title read from the video page follows the same `title_from` and `strip` settings as above.

- `video-rename --search ~/Movies/folder` is a **dry run**: it prints `old -> new` and lists every file it skipped, with the reason. Pass folders, files, or both; a folder's own files are used, not the folders inside it.
- `video-rename --search ~/Movies/folder --apply` renames, and writes the same undo log (`video-rename --undo LOG` works for these renames too).

How it picks the id: it searches for the file's title and looks at the result links of the form `/video/<id>/<slug>`. A result counts when its slug matches the title (accents, case, dashes and punctuation do not matter). A video linked twice on the page counts once. Exactly one match: it opens that video's page and reads the title there. No match, or more than one match with different ids: the file is skipped and listed, not renamed. A name that already starts with `<number> - ` is left alone, so you can run it again on the same folder. It waits `delay_seconds` before every request, and never overwrites a file (a clash gets ` (2)`).

If a page looks like a login wall (HTTP 401 or 403, a redirect to a login or sign-in path, or a password field), it stops the whole run with a clear message and renames nothing. Sign in on the site in your browser, copy the `Cookie: ...` header into the file `headers_file` names, and run again.

Every run adds a JSON line per step to `~/.local/state/video-rename/search.jsonl` (run id, time, action, outcome, milliseconds), so you can see what a run did and how often lookups are skipped or stopped.

Tests: `python3 -m unittest discover -s tests/video-rename -v` (a local fake web server and a temp folder of fake files; no real site is involved).

## Docs map

Start here for machine setup and user workflows. For work in this source tree,
read [AGENTS.md](./AGENTS.md); it links the component-local agent guides
and controls apply. Pi's global instructions are a separate source file at
[dot_pi/private_agent/literal_AGENTS.md.tmpl](./dot_pi/private_agent/literal_AGENTS.md.tmpl).
Component READMEs cover setup and use:

- [Termux and phone SSH](./termux/README.md)
- [session-recap](./dot_local/share/session-recap/README.md)
- [Profile coverage](./docs/profiles.md)
- [QMD search](./docs/qmd.md)
- [passage-review](./dot_local/share/passage-review/README.md) and its [Pi `/review` entry point](./dot_pi/private_agent/extensions/passage-review/README.md)
- [Pi extensions](./dot_pi/private_agent/extensions/README.md.tmpl) (index for the other extension guides)
- [Harness skills and MCP](./dot_local/share/agent-harness/README.md), [Pi patches](./dot_local/share/pi-patches/README.md), [Neovim](./dot_config/nvim/README.md), and [Zellij](./dot_config/zellij/README.md)
- [docs/ index](./docs/README.md) (every doc in `docs/`, with a status column)

## Validation

After editing source, confirm mapping and that apply would not surprise you:

```bash
chezmoi doctor
chezmoi verify
chezmoi apply --dry-run --verbose
```

`chezmoi doctor` should stay `ok` for source-dir and dest-dir. Treat a dirty
working tree warning as informational while you still have uncommitted edits.
`chezmoi verify` reports destinations that drifted from source. Dry-run before
any real apply. If a non-TTY apply cannot open `/dev/tty`, stop and follow the
source/live inspection and owner-approval procedure in
[AGENTS.md](./AGENTS.md#workflow). Use `--force` only for an approved
source-side choice in a specific conflict.

Tests live in `tests/`; see [tests/README.md](./tests/README.md) for what each folder covers and how to run it.

## Manual Steps

After `chezmoi apply`, complete the steps that apply to this host:

- [gvm users] Follow [gvm's installation and platform prerequisites](https://github.com/moovweb/gvm#installing), then load it and install a Go version before selecting a default. See the sequence below.
- [macOS] Add XQuartz as a login item.
- [personal macOS] Launch Docker Desktop once to accept its license and finish setup. See [Docker Provisioning](#docker-provisioning).
- [work macOS] Nothing for RustDesk: do not click "Start service" or "Install" in its window. See [Work Mac: client only](#work-mac-client-only).
- [personal macOS] Log in and launch RustDesk once on a fresh machine; grant Accessibility, Screen Recording, and, if needed, Input Monitoring permissions. See [RustDesk Provisioning](#rustdesk-provisioning).
- [macOS, personal Linux] Browse drives the daily browser: on personal Linux the managed policy force-installs the extension; on the Mac install it by hand. Then pair Browse once (`browse pair` in that browser; [Agent browser](./dot_local/share/agent-harness/README.md#agent-browser), "Pair Browse").
- [recap users] Set a host-local CLI command for standalone recaps and groups if wanted. See [Portable recaps](#portable-recaps).

After installing gvm, use a fresh zsh or load its script in the current shell.
Select a supported version from `gvm listall` when prompted:

```sh
source "$HOME/.gvm/scripts/gvm"
gvm listall
printf 'Go version to install (from the list above): '
read -r GO_VERSION
gvm install "$GO_VERSION" && gvm use "$GO_VERSION" --default
```

See [AGENTS.md](./AGENTS.md) for repository agent instructions (not deployed).
See [dot_pi/private_agent/literal_AGENTS.md.tmpl](./dot_pi/private_agent/literal_AGENTS.md.tmpl) for Pi-global agent instructions.

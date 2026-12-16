# Chezmoi source — agent instructions

## Scope

This file is **only** for work in this repository: the chezmoi source tree at
`~/.local/share/chezmoi` (GitHub `cartwmic/dotfiles`). It is listed in
`.chezmoiignore` so chezmoi never deploys it. Do not copy it to `~/AGENTS.md`
or `~/.pi/agent/AGENTS.md`.

User-global Pi instructions are a **different file with different contents**:
source `dot_pi/private_agent/literal_AGENTS.md.tmpl` deploys to
`~/.pi/agent/AGENTS.md`. The source filename is `literal_AGENTS.md.tmpl` on
purpose: Pi only auto-loads `AGENTS.md` / `AGENTS.override.md` / `CLAUDE.md`.
If the source were named `AGENTS.md` under `dot_pi/private_agent/`, working
in an extension directory would
load the live dest **and** the source (same text, two paths).

Do not add a `~/AGENTS.md` source. Chezmoi ignore and source mapping use the
**destination** name. Repo `AGENTS.md` and any source that would deploy to
`~/AGENTS.md` are the same target; chezmoi reports `inconsistent state`.

This repository is a public personal dotfiles source. Chezmoi maps it onto
`$HOME`. Edit **source** files here; live files under `~` are generated.

Design principles: [design-principles.md](./dot_local/share/agent-harness/design-principles.md) is the owner's standing architecture and design rule set. It deploys to `~/.local/share/agent-harness/design-principles.md`. Cite its sections by number; do not copy them here.

## Authority

Precedence when the cwd is this repo:

1. This file — repository operations, source naming, apply/verify, secrets
   handling for files in this tree.
2. A component-local `AGENTS.md` — implementation and checks for that source
   subtree. It adds procedure inside its scope; this file still controls
   chezmoi operations and safety.
3. `~/.pi/agent/AGENTS.md` — cross-project habits (hindsight, communication).
   It must not be treated as a second copy of this guide.
4. `README.md` covers human product, setup, and usage. The component READMEs
   explicitly linked under Nested docs also supply procedure for their named
   tasks, subordinate to this file and the applicable component `AGENTS.md`.

Load a task-specific skill when its description matches the work. Skills
supply task procedure below this file and applicable component instructions.
An owner-approved task PRD supplies task requirements; README supplies product
background. Generated PRD candidates are proposals until accepted. Ask the
owner about conflicts between task requirements and repository instructions
before editing.

On conflict inside this tree, this file wins. Do not “sync” the two AGENTS
files toward each other.

Generated destinations (`~/.zshrc`, `~/.pi/agent/settings.json`, and so on)
are not the source of truth. Templated files cannot be captured with
`chezmoi re-add` (it is a silent no-op). Change the source template, then
apply.

`chezmoi diff` shows **a/** = live destination and **b/** = source template
(the inverse of a conventional source→target diff). Before deciding from a
diff, render the template and read the live file independently.

## Workflow

Source naming (chezmoi):

- `dot_*` → `.filename` in `$HOME`
- `private_*` → mode `0600` on apply. **Not a git exclude.** This repo is
  public; never put a secret value in a `private_*` file.
- `run_once_*` / `run_onchange_*` → scripts after apply
- `.tmpl` → chezmoi template
- `literal_*` → stop parsing further prefixes (`literal_AGENTS.md` would
  deploy as `~/AGENTS.md`)
- `exact_*` → **directory only**: remove unmanaged children in that directory.
  It does not mean “use the rest of the filename literally.”

Profiles (`~/.config/chezmoi/chezmoi.yaml` → `data.profile`): `personal`,
`axon-work-computer`, `termux`. `.chezmoiignore` is the authority for what
each profile deploys. For root-only exclusions use `./AGENTS.md`-style
anchored destination patterns. Leading `/` patterns are rejected by chezmoi
v2.72.2 on Termux. `termux/` is ignored legacy staging plus current docs/bootstrap
helpers; edits to its old config copies do not deploy. Phone-managed source is
under `dot_termux/`, `bin/`, `private_dot_ssh/`, and `dot_bash_profile`. Load the
[Termux guide](./termux/README.md) for the complete mapping and bootstrap traps,
then verify mapping with the `termux` profile.

Every brief and design for a dotfiles feature targets both the personal and axon-work-computer profiles, or says in one line why one is left out. An agent from the personal side may act on the work machine (including applying dotfiles there) only with Michael's confirmation for that action; a confirmation covers only the action it names. Anything new an employer might care about is asked before it is built.
[docs/profiles.md](./docs/profiles.md) lists every path that lands on one
desktop profile and why; `tests/profiles` fails when a gate has no row.
[docs/gate-coverage.md](./docs/gate-coverage.md) lists each agent guard rail (PR gates, review log, Bash rules) with whether it runs on personal and on work, and the test that proves it; `tests/profiles/test_gate_coverage.py` checks it.

Shell scripts: POSIX where possible, `set -eu`, helpers from `utils.sh`
(`is_macos`, `is_ubuntu`), log prefix `[script_name] LEVEL: message`, clean
up temp dirs with traps.

Secrets: never commit API keys, tokens, or passwords. Read secrets at
runtime with 1Password (`op read`, service-account token at
`~/.config/agent-harness/op-service-token`, mode 0600, outside this repo).
`private_dot_zshrc.tmpl` is the pattern. `rage`/age is available for files that
must be encrypted in source. On supported personal desktops, changed RustDesk
onchange inputs run the helper; unchanged inputs skip it, and WSL is excluded.
The helper stops when `op` cannot read `op://developer/RustDesk/password`.
As a preflight rule for personal desktop applies, confirm the owner's
1Password access even when the helper is expected to be skipped. Use desktop-app
authentication or the host-local service-account token; stop and ask the owner
to provision access if needed. Never print the password.

RustDesk: do not sync `RustDesk.toml`, `RustDesk_local.toml`, or
`RustDesk_hwcodec.toml`. The unattended password is only
`op://developer/RustDesk/password`. Shared passwords increase blast radius
across every managed host. For service paths and password rotation, inspect
`dot_local/user_scripts/executable_configure_rustdesk.sh.tmpl` and
`run_onchange_after_60_configure_rustdesk.sh.tmpl` before changing source.
Do not run the helper through the RustDesk session being reconfigured.
The work Mac gets RustDesk as a client only
(`dot_local/user_scripts/executable_configure_rustdesk_client.sh.tmpl`,
`run_onchange_after_61_configure_rustdesk_client.sh.tmpl`): it must never
install a service, set a password or read a secret. Any change to the
personal helper or the 60 script reruns it on every personal host, which
restarts `rustdesk.service`; say so before applying such a change.

SSH: `private_dot_ssh/modify_private_authorized_keys.tmpl` is append-safe and must stay
non-destructive to foreign keys. It appends the dotfiles key on every OS,
Linux included (Michael, ask 845). The `private_` after `modify_` in the file name keeps the target at mode `0600` on every machine (`modify_private_authorized_keys.tmpl`; `private_modify_...` would make a stray `modify_authorized_keys` target instead).

Agent harness: canonical skills and MCP live under
`dot_local/share/agent-harness/`. Adapters project into Claude, Codex, and
Pi. Keep harness-specific semantics in adapters. After canonical changes,
follow the [apply and verify sequence](./dot_local/share/agent-harness/README.md#apply-and-verify):
preview the current source, obtain approval, then deploy it. For skill changes,
continue with the linked interactive skill sync using the same worktree source.
For MCP changes, verify the generated output in each affected harness.

Pi runtime patches: `dot_local/share/pi-patches/<name>/patch.mjs`. After
`npm update -g` / mise reinstall of Pi, patches must be reapplied through
that mechanism, not by hand-editing installed `dist/` files. A same-version
reinstall may not retrigger chezmoi's onchange script. For an approved patch
apply from a worktree, set `PI_PATCHES_ROOT="$REPO/dot_local/share/pi-patches"`
and the actual `PI_CHEZMOI_PROFILE`; follow the patch guide's checks. The
standing-reminder extension also requires its input-origin patch. Validate
that pair through `tests/standing-reminder/isolated_pi.py`, which patches a
private Pi copy rather than the installed runtime.

After `chezmoi apply`, prove it with `~/.local/user_scripts/verify_dotfiles.sh` (exit 0 clean, 1 broken). Plain `chezmoi verify`
always exits 1 because the run_after scripts are always pending. The apply also refreshes the response-visibility git extension
before patching; see the "Extension refresh and verify" section of `dot_local/share/pi-patches/README.md`.

- Before rebooting any cluster node (omarchy included), drain it: `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`, then `kubectl uncordon <node>` once it is Ready again. A reboot without a drain leaves single-copy apps (for example cliproxyapi) down while their volume moves. This covers both the `personal` and `axon-work-computer` profiles; the work profile has no cluster nodes, so the rule does nothing there.

OpenSpec/`opsx` is retired; do not revive it. Do not write ADRs. Put current
product/design guidance in the relevant component README and agent procedure
in its scoped guide; follow the task-specific skill for workflow artifacts.

Pi extensions in this tree: never capture `ExtensionContext` `ctx` in a
long-lived closure; use the per-call `ctx`. Do not couple new extensions
to retired opsx. System One is a Git package enabled in personal and axon-work-computer Pi
settings; its local extension directory is docs-only. Load its scoped guide
before changing that package entry. Do not add a local loader that registers
its tools twice.

Adding a mise-registry tool: edit `dot_config/mise/config.toml` `[tools]`,
then apply. Custom install: add a `[tasks]` entry with an idempotent
`condition`, wire it into bootstrap, then apply.

Do not add Rust as a mise `[tools]` entry. Rust is installed with rustup
via the `install-rust` mise task. mise’s rust backend exports
`RUSTUP_TOOLCHAIN`, which overrides every repo-level `rust-toolchain.toml`.

Non-TTY agent shells: `chezmoi apply` can fail with
`could not open a new TTY`. Stop and inspect the rendered source and live
destination separately. A merge conflict needs an owner choice of source or
live state; only an approved source-side choice permits `--force`. A TTY
failure without an understood conflict is not permission to force.

Use `chezmoi --source "$REPO"` when working in a feature worktree; cwd alone
does not change chezmoi's configured source. Inspect `.chezmoiremove` before
apply, including any persistent directories it would remove. For canonical
skill sync from a worktree, also set `CHEZMOI_SOURCE_DIR="$REPO"` so the adapter
does not read the base checkout instead.

Before any chezmoi source read, inspect the effective config file (normally
`~/.config/chezmoi/chezmoi.yaml`) for `hooks.read-source-state.pre`. The example
config invokes `.install-password-manager.sh`, the repository's own script. It
reads `utils.sh` from its own directory, and when no real `op` is on the path it
installs one (brew on macOS, apt on Ubuntu, 1Password's signed build on other
Linux, a link to `op.exe` on WSL). A chezmoi dry-run does not suppress this hook.
dotfiles-apply accepts that one step, named by its path inside the source
checkout with no arguments and no second step, and runs it only after the source
has moved to the tested commit; `dotfiles-apply --dry-run` runs no step. Any
other hook, and any chezmoi call outside `dotfiles-apply`, needs owner approval
before you invoke chezmoi when the hook would change the host, including
previews. Rendering some work-profile templates can also call `op read`; keep
output private.

Installation examples are fresh-install-only. Preserve an existing chezmoi
config; inspect its profile and hooks, and ask before replacing it. A setup
command is not permission to overwrite persistent host configuration.

Typical loop after that preflight:

```bash
REPO="$(git rev-parse --show-toplevel)"
chezmoi --source "$REPO" apply --dry-run --verbose
chezmoi --source "$REPO" execute-template '{{ .profile }}'
```

For a touched destination, resolve its source, render it, read the live file
independently, and inspect the targeted dry-run before requesting apply.
Replace `DEST` with the path you changed:

```sh
REPO="$(git rev-parse --show-toplevel)"
DEST="$HOME/.zshrc"
chezmoi --source "$REPO" source-path "$DEST"
chezmoi --source "$REPO" cat "$DEST" # inspect rendered source privately
chezmoi --source "$REPO" apply --dry-run --verbose "$DEST"
```

`chezmoi cat` can render secrets. Keep their values out of logs and chat. Use
the same `DEST` for any approved apply.

On the `personal` profile, do approved work without asking again. The brief is
the ask for the commits and pushes it names (playbook a1ffc2e3). A restart that
the work needs is agent work (playbook c04b6a19). After a dotfiles PR merges
under the standing personal approval (reviewer PASS and green `tests` check first, and run
`ci-main-status dotfiles` before the merge), apply only that PR's own targets,
and only through `dotfiles-apply --contains <merge commit> <paths>`: it asks
`ci-main-status --tip dotfiles --contains` for a tested main commit that holds
the merge, moves this checkout to that commit, shows the diff, stops on any other
pending change, and exits 1 unless nothing it applied is still pending. While the
gate says no, wait for the main run; do not apply early (README, "Applying a
merged change: `dotfiles-apply`"). Still ask the owner before a one-way door (force-push, history rewrite
or anything else hard to undo), a purchase (hardware, subscriptions, paid
services) or removing persistent user state: those stay reserved (playbook
c04b6a19, 4b79e75c). On `axon-work-computer` and any other
profile, ask before a live apply, commit, push, restart or merge: no grant
covers a merge or deploy on a work machine (playbook 7cd71e55), and do not
apply on the work Mac without the owner's confirmation for that action
(playbook 272f08d0). Never edit a managed live destination as if it were
source; never put a secret in Git. Only clean up test resources your own check
created. These markdown rules are advisory. `.chezmoiignore` mechanically
excludes the root agent guide from home deployment; do not assume a hook
enforces the other boundaries.

After approval to take the source side of a specific merge conflict, a
non-TTY apply may use `chezmoi --source "$REPO" apply --force "$DEST"` with
the exact source and destination already inspected. Stop and ask on any other
TTY failure.

Validate templates with `chezmoi --source "$REPO" execute-template` and mapping
with `chezmoi --source "$REPO" managed` / `source-path <dest>`.

## Nested docs

[README.md](./README.md) is the human guide. A nested `AGENTS.md` holds
component-specific implementation procedure and traps. Pi loads the global
agent-directory instructions, then each ancestor `AGENTS.md` of the cwd. Work
inside one of these source subtrees loads this file and its local guide:

- [Pi inspector](./dot_pi/private_agent/extensions/inspect-prompt/AGENTS.md) — fullscreen conversation snapshots and editor return; unit tests only, no outside-in proof.
- [Learnings monitor](./dot_pi/private_agent/extensions/learnings-monitor/AGENTS.md) — opt-in observer, local records, confirmed promotion, and work-bank verification.
- [Standing reminder](./dot_pi/private_agent/extensions/standing-reminder/AGENTS.md) — session-current state, input-origin patch, and isolated Pi proof.
- [System One Pi integration](./dot_pi/private_agent/extensions/system-one/AGENTS.md) — personal/work Git package settings, isolated checks, and rollout.
- [session-recap](./dot_local/share/session-recap/AGENTS.md) — standalone prompt/store invariants.
- [passage-review](./dot_local/share/passage-review/AGENTS.md) — snapshot, note, export, and phone-local invariants.
- [passage-review Pi adapter](./dot_pi/private_agent/extensions/passage-review/AGENTS.md) — `/review` TUI entry and process handoff.

Also tracked, and not named above, so that every tracked instruction file is named here:

- [dot_claude/CLAUDE.md.tmpl](./dot_claude/CLAUDE.md.tmpl) — one-line template that renders `~/.claude/CLAUDE.md` (Claude's user-level instructions) from the shared `claude_instructions` template.
- [dot_claude/fleet/worker/CLAUDE.md.tmpl](./dot_claude/fleet/worker/CLAUDE.md.tmpl) — the same text minus the hindsight memory guide; renders `~/.claude/fleet/worker/CLAUDE.md` for fleet workers.
- [canonical/instructions/AGENTS.md](./dot_local/share/agent-harness/canonical/instructions/AGENTS.md) — the shared user-level instruction text that every harness gets (deployed under `~/.local/share/agent-harness/canonical/instructions/`).

For phone config, bootstrap, or SSH/jump changes, load
[termux/README.md](./termux/README.md); its phone procedure remains subordinate
to this guide's apply, secrets, and approval rules.

For common Pi extension procedure, read
[dot_pi/private_agent/extensions/README.md.tmpl](./dot_pi/private_agent/extensions/README.md.tmpl)
when editing an extension. Other subtree guides are task-specific:
[pi-patches](./dot_local/share/pi-patches/README.md) and
[Neovim](./dot_config/nvim/README.md). Use those guides when
working in their directories; avoid a second always-on rules file there.
Ask before adding more nested `AGENTS.md` files. Do not create `~/AGENTS.md`.
Claude and Codex already have `dot_claude/CLAUDE.md.tmpl` and
`dot_codex/modify_AGENTS.md.tmpl`.

## Paved roads

Keep a compact table in the repo’s `AGENTS.md`. Give the shortest supported
command, helper or pattern for each task. Use the same wording in gate errors.

| Task | Dotfiles command or pattern |
| --- | --- |
| Fast tests | Use `scripts/test-changed --commands FOLDER` to print the selected suite command. On personal Linux, run it as shown below. |
| Replays | Use `run_harness(scenario, body)` in [harness_lib.py](./tests/t3-workflows/harness_lib.py) for a workflow replay with private state. |
| Heavy runs | On personal Linux, run `run-and-wake -- kgate -- CMD` from the checkout. |
| Pure logic | Give it a pure zero-mock test (no mocks, patches or port stand-ins). No `Untested-change:` line covers pure logic. Check the change with `check-proof-shape --base BASE --head HEAD`. |
| Scaffolds | Start a skill with the [portable SKILL.md template](./dot_local/share/agent-harness/canonical/skills/writing-skills/SKILL.md#portable-format). |

## Completion and handoff

Done means all of the following that apply:

- Source files in **this** tree are updated; live `~` files were not hand-edited
  as if they were source.
- Applicable component checks and the source-scoped dry-run for each touched
  destination passed. Mark failed, skipped, or unavailable checks blocked or
  pending with a reason; do not describe unverified behavior as done. For ignored
  source-only docs, confirm they remain ignored; there is no live target to preview.
- On the personal Mac (the homelab path is personal only; a machine with its own cluster files uses `kgate` for a second cluster, see `docs/kgate.md`), the heavy suites, `tests/heavy-gate` (about 9 minutes) and `tests/workstream-rank`, run on the cluster, not on this Mac: `run-and-wake -- kgate -- sh -c 'python3 -m unittest discover -s tests/heavy-gate && python3 -m unittest discover -s tests/workstream-rank'` (profile `kgate.toml`, moved there 2026-11-05 after a parity run matched; contract in `docs/kgate.md`). Undo: run the same commands under `heavy-gate --wait 7200 --` on the Mac. Other suites run directly.
- Heavy jobs on a personal Linux machine run on the homelab cluster via `run-and-wake -- kgate -- CMD`, not locally or through `heavy-gate`: the agent hook refuses the heavy commands it lists (`npm test`, `vitest`, journeys, stress runs, `python3 -m unittest discover`, `pytest` with no node id or `-k`, `scripts/ci-linux.sh`, `scripts/ci-par.py`, `scripts/test-changed`, a runner script such as `tools/linux_check.py`, `--jobs N` over a test folder) when they run bare or under `heavy-gate` (one Python test while editing passes) (`.local/share/agent-harness/hooks/bash_rules.py`, the heavy rule; macOS and the work profile are unchanged). Undo: revert the commit.
- No existing test was made to pass by cutting its text. CI step `Test edits` (`scripts/check-test-edits.py`, run on each
  pull request over every commit) fails a commit that removes text from an existing test file unless its message has a
  `Test-edit: <why the removed text was wrong>` line in its message (any paragraph). Fix the code first; the line is for a test that was wrong.
- A changed script line has a test that notices it. The full pass, CI step `Untested hunks` (`scripts/check-untested-hunks.py`, in job `tests`, so it runs
  only on a manual full run, not on a pull request) undoes each changed hunk of a Python script (a template of one is rendered for both the work and the personal profile, so a hunk inside a profile gate counts) in a copy of the pull request's head and runs the
  test files that name the script; a hunk whose undoing leaves them all passing fails the check, until some commit of the pull request
  adds a test that depends on it. A hunk no test can see (a refactor, a rename) is declared in a commit message of the pull request:
  `Untested-change: <script path>: <why no test can see it>`, which stays for scripts no test can see and never covers pure logic (that gets a pure zero-mock test); it excuses the hunks that commit already holds, so a later change to the script needs its own line. A new script that no test file names fails the same way (add a test that depends on it, or declare it). Each run's record (outcome, counts and the failing, unchecked and declared script paths) is a CI workflow artifact, `check-untested-hunks-log`, and on the run's summary page. Add the test for the rule you rewrote, not only for the case the finding named.
- An added statement has a test that runs it. CI step `Reached lines` (`scripts/check-untested-hunks.py --reached`, job `reached-lines`, on every pull request, not a required check and listed as advisory in the merge gates) runs the tests that name each changed Python script once, on a copy of the head whose script records the lines that ran, and notes (a warning on the changed line, the run's summary, exit 0) each statement the pull request added (a new script whole) that none of them ran: a fix that adds a lookup step behind an earlier one that always answers (a fake on PATH, a default always set) passes every test with the step deleted. Error paths (`raise`, anything in an `except` handler), `from __future__` imports and `if TYPE_CHECKING:` bodies are not judged. It counts lines, not branches: a statement counts as run when any of its lines ran, so an untaken one-line `if x: return y` or a conditional expression reads as run. With `--strict` it fails instead: run it so on a fix round (`python3 scripts/check-untested-hunks.py --reached --strict BASE HEAD`), where a finding named a branch the tests missed. Declare a statement no test can reach with the same `Untested-change:` line. A template (`.tmpl`), a script whose tests fail first and a script none of whose lines any test ran print `NOT CHECKED`. The step ends with a count line (`N added statements judged, M never run ...`); the record carries `"mode": "reached"` with the same counts and is the workflow artifact `check-reached-lines-log`. The way back: delete job `reached-lines`.
- An agent session's Bash hook refuses a bare `chezmoi apply`, `chezmoi update`, `chezmoi init --apply`, `dotfiles-update`, a by-hand `run_*` script of the chezmoi source and git `pull`, `merge`, `checkout`, `reset` in that checkout; on `personal` use `dotfiles-apply [--contains SHA] [PATH...]`, which applies only a commit a main run has tested. The logged way past for one command is `DOTFILES_APPLY_OVERRIDE='<why>' <command>`.
- A real `chezmoi apply` ran only with explicit user approval (on `personal`,
  the standing personal approval for merged work covers a merged PR's own targets). If verification
  requires materializing and approval is absent, name that check as pending.
- Commit and push only what your brief or owner asked for (playbook a1ffc2e3;
  the profile rule above applies on `axon-work-computer`).
- Secrets, 1Password references, and `private_*` files were not given
  committed secret values.
- `~/.pi/agent/AGENTS.md` / `dot_pi/private_agent/literal_AGENTS.md.tmpl`
  was not overwritten with this file’s contents, and no `~/AGENTS.md` source
  was added.

Handoff must name:

- Repository/cwd and commands or checks run, their outcomes, and any blocked,
  skipped, or pending validation
- Actual commit/push state and any unverified behavior
- Source paths changed (use chezmoi names; include destinations when helpful)
- Whether apply ran, with `--force` or not
- Profile assumptions (`personal` / `axon-work-computer` / `termux`)
- Remaining manual steps (permissions, Docker Desktop license, gvm, and so on)
- Anything still destination-only (drift the user must choose source-vs-live)

Do not report a `chezmoi diff` interpretation without independent reads of
rendered source and live destination.

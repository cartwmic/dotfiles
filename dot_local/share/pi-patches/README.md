# Pi runtime patches

Shared how-to for chezmoi-managed **runtime** patches against the copies of
pi packages that this machine actually loads. This file is a README (not
`AGENTS.md`): Pi auto-loads nested `AGENTS.md` when cwd is in this tree.

Most patches edit `@earendil-works/pi-coding-agent` `dist/` (not the stale
`@mariozechner` namespace). The usage widget is not patched: both chezmoi
profiles install [`https://github.com/cartwmic/pi-sub`](https://github.com/cartwmic/pi-sub)
instead of `npm:@marckrenn/pi-sub-bar`. The old `cursor-provider` splice patch
was removed; the fork has an in-tree Cursor provider, so no patch delivers it.

## Pi version selection

Five patches (headless-extension-drain, prompt-start-race, settlement-abort, standing-reminder-origin, btw-native-session) have anchors that differ
between Pi minor series, so each directory holds one payload per series and `patch.mjs` is only an entry point:

| File | Role |
|---|---|
| `patch.mjs` | Entry point the apply loop, the onchange hash and the proofs use. Calls `dispatchByPiVersion` in `pi-select.mjs`. |
| `patch.pi-1.1.mjs` | Payload for Pi 1.1.x (the revisions before the 1.2.0 port: v1/v1/v2/v2). |
| `patch.pi-1.2.mjs` | Payload for Pi 1.2.0 and later (the 1.2.0 port: v2/v2/v3/v3). Its anchors match 1.3.0, 1.4.0 and 1.5.0 unchanged. |
| `patch.pi-1.5.1.mjs` | prompt-start-race (v3) and standing-reminder-origin (v4) only: Pi 1.5.1 to 1.5.x. 1.5.1 split `AgentSession.prompt()` into `prompt()` + `_preparePrompt()` and gave `_queueSteer` / `_queueFollowUp` an image-normalisation line, so the 1.2 anchors fail from 1.5.1 on (identical `agent-session.js` in 1.5.1 and 1.5.2). |
| `patch.pi-1.8.mjs` | prompt-start-race (v4), standing-reminder-origin (v5) and btw-native-session only: Pi 1.8.0 and later. 1.8.0 moved the streaming throw into `_queuePrompt()`, the prompt-start handoff onto the `_startRun` call, and rebuilt the bundle with new chunk names; the btw edits file is re-anchored for all of it (111 edits). |

Selection is by version floor, and the payload's checked anchors decide the rest. A `variants` key is a series (`"1.2"`) or a full version (`"1.5.1"`, for anchors that changed inside a series); the newest floor at or below the installed version wins. It reads the installed Pi version (same locator and
per-patch `PI_*_PACKAGE` override the payloads use) and runs the newest payload whose series is at or below it, with the same arguments
and environment; its exit code is the result. A newer Pi needs no new file while the anchors still match. When they stop matching, the
payload fails with exit 1 and writes nothing. A Pi older than every payload, or one whose version cannot be read, also fails with exit 1
and changes nothing. With no Pi installed the newest payload runs and keeps its own "not installed; skipped" / `--check` "cannot verify" behaviour: each patch prints one notice line, the dispatcher and the loop print nothing else, and the script exits 0. With Pi installed the loop still prints `applying patch: <name>` before each patch.
Anchors only prove the text matches, not that the surrounding code still behaves the same; run the patch's proof after a Pi upgrade.
When anchors drift, add `patch.pi-<major>.<minor>.mjs` for the first series that needs it, add it to the `variants` map in the patch's
`patch.mjs`, add its hash line to `run_onchange_after_30_apply_pi_patches.sh.tmpl` and port that payload's proof. `tests/pi-patches/pi_select.test.mjs`
checks the wiring (run: `node --test tests/pi-patches/pi_select.test.mjs`).

`btw-native-session` payloads are exact-version: `patch.pi-1.1.mjs` + `edits.json` need Pi 1.1.0, `patch.pi-1.2.mjs` + `edits.pi-1.2.json` need Pi 1.2.0.
`edits.pi-1.2.json` is `edits.json` ported to 1.2.0: bundle chunks renamed (`chunk-OIM2DMFI.js` -> `chunk-TJXZSVTD.js`, `chunk-OTL6MGLJ.js` -> `chunk-6MWTY2OB.js`),
and two bundle blocks re-anchored by a 3-way merge (upstream renamed `isWorkingStatusEditor` -> `isEmbeddedStatus` and `errorMessage4` -> `errorMessage5`,
and added embedded-status colouring). Every other edit is unchanged.
`patch.pi-1.3.mjs` + `edits.pi-1.3.json` need Pi 1.3.0. `edits.pi-1.3.json` is `edits.pi-1.2.json` with the bundle chunk renamed (`chunk-TJXZSVTD.js` -> `chunk-66G7ITPS.js`)
and one bundle block (`showExtensionCustom`) re-anchored: upstream 1.3.0 closes an overlay through its own `overlayHandle?.hide()` instead of `this.ui.hideOverlay()` (fix for #10648).
The same substitution is made in that block's replacement text, so the upstream fix is kept. Every other edit is unchanged.
`patch.pi-1.4.mjs` + `edits.pi-1.4.json` serve Pi 1.4.0 and later with no version check. Chunk paths in `edits.pi-1.4.json` are 1.4.0 hints only:
the payload finds each chunk as the single bundle file containing that chunk's first block, so a rebuilt bundle with new chunk names still patches.
`edits.pi-1.4.json` is `edits.pi-1.3.json` with the chunks renamed (`chunk-66G7ITPS.js` -> `chunk-MM3LKT73.js`, `chunk-6MWTY2OB.js` -> `chunk-T726RZZU.js`)
and the extension-dialog edits ported to upstream 1.4.0's dialog stack (`pushExtensionDialog` / `removeExtensionDialog`): the hosted-UI ticket
attaches to the selector or input before it is pushed, and the editor's native cancel calls its own `finish`. The one large 1.3 bundle block is split
into small anchored edits for the same hunks. Every other edit is unchanged.
`patch.pi-1.5.mjs` + `edits.pi-1.5.json` serve Pi 1.5.0 only (same chunk lookup); `patch.pi-1.4.mjs` serves only the 1.4 series. `patch.pi-1.5.1.mjs` + `edits.pi-1.5.1.json` serve Pi 1.5.1 to 1.5.x.
`patch.pi-1.6.0.mjs` + `edits.pi-1.6.0.json` serve Pi 1.6.0 and later (same chunk lookup). `edits.pi-1.6.0.json` is `edits.pi-1.5.1.json` with three blocks re-anchored for 1.6.0, each a pure insertion upstream made inside the anchored text, kept in both the old and new side: `runtime.reportError` in the `ExtensionRunner` constructor, `_extensionsBound` in `bindExtensions`, and the new `writeDiagnosticsToStderr` function before `toJsonAssistantMessageEvent`. 111 edits, as in 1.5.1. `tests/pi-patches/btw_pi_versions.test.mjs` installs the published Pi 1.6.0 and proves apply, re-apply, rollback and drift against it.
`patch.pi-1.8.mjs` + `edits.pi-1.8.0.json` serve Pi 1.8.0 and later (same chunk lookup). `edits.pi-1.8.0.json` is `edits.pi-1.6.0.json` re-anchored for 1.8.0: ten bundle blocks drifted with the rebuild (import renames, `appendUsage`, `fullOutputError`, dialog `blockedKind`/ticket plumbing, `dialogBlockedStatus`), the six `interactive-mode.js` edits follow its block-bodied `pasteToEditor`/`setEditorText` and `dialogBlockedStatus` refactor, and the select call in `createExtensionUIContext` now uses 1.8.0's four-argument `showExtensionSelector(title, options, opts, ticket)` (1.6.0 passed a `blocked` default 1.8.0 removed). 111 edits, as in 1.6.0; the pi-tui edits and the `pi-agent-core/dist/agent.js` `processEvents` edit (plus its bundle copy) are unchanged from 1.6.0. `tests/pi-patches/btw_pi_versions.test.mjs` installs the published Pi 1.8.0 and proves apply, re-apply, rollback and drift against it.
`edits.pi-1.5.1.json` is `edits.pi-1.5.json` re-anchored for Pi 1.5.2 (1.5.1 and 1.5.2 ship the same `agent-session.js`): nine blocks drifted and were merged token by token (the old text and our replacement each keep their own change),
the `showExtensionCustom`/`custom()` return type is now `Promise<T | undefined>`, the extension-selector list scrolls, `emitSessionShutdownEvent` and `bindExtensions` carry upstream's UI-shutdown hooks, and `BashExecutionComponent` is followed by upstream's `setExpanded(...)`.
Two edits (the first `updatePendingMessagesDisplay` hunk, source and bundle) were dropped: 1.5.2 now loops over `pendingBashComponents` there itself, and the later guard edit anchors on that upstream loop. 111 edits instead of 113.
`edits.pi-1.5.json` is `edits.pi-1.4.json` with the chunks renamed (`chunk-MM3LKT73.js` -> `chunk-44DLKSKE.js`, `chunk-T726RZZU.js` -> `chunk-4EYXVSA5.js`)
and four edits re-anchored for Pi 1.5.0: two bundle blocks and one bundle edit follow upstream's minifier renames
(`entries` -> `entries2` in `buildExtensionResourcePaths` and in the compaction-restore block, `resolve16` -> `resolve15` in `showExtensionEditor`),
and the `custom()` declaration in `extensions/types.d.ts` now carries upstream's new `blocked` option inside its anchor. The replacements are otherwise unchanged.
`anthropic-idle-watchdog` has no versioned payload: its CLI anchor was shortened to the loop head, which is exactly once on Pi 1.2.0 through 1.5.0 (see its README).
`response-visibility` is not version-aware here: its payload lives in `cartwmic/pi-response-visibility`, which is anchor-gated and matches Pi 1.2.0 through 1.5.0 at `cartwmic/pi-response-visibility` `f1f74eb` or later, and Pi 1.5.2 at `b0d2ed7` or later (an older checkout fails on 1.5.2: the bundle splits the model runtime and the runner into separate chunks). The apply script refreshes the Git package itself, before it patches. On Pi 1.8.0 the extension's default branch (b0d2ed7) does not yet apply: two of its 35 bundle anchors drifted with the 1.8.0 rebuild (the codex SSE reader line now constructs an `SseDecoder` and adds an abort listener, and the completions reasoning-state line gained `streamedReasoningField,streamedReasoningOpaque`); the other 33 bundle anchors and the unbundled specs still match, so the extension needs a small re-anchor release, not a redesign.

## Updating Pi

Pi moves to a new version only when every patch here fits it. `pi update`, the Update button in T3 and `mise run update-pi` all run
[update_pi.sh](../../user_scripts/executable_update_pi.sh): the first two because Pi's `selfUpdateCommand` setting names it. It installs the newest Pi in a trial
folder beside the live releases, patches it there, checks each patch, starts it once, checks the patches that edit live files outside the release, and only then
replaces `current-version`. When a patch does not fit, Pi stays on its version, patched as it was; the command exits 1 and its last line names the patches to port
and the command that helps. It also refuses, before the download, while the live `pi-response-visibility` checkout has changes that are not committed or commits its
remote does not have, because a move takes that checkout forward. If a patch is missing after the switch, Pi has moved and the command still exits 1 and names it. Sessions that are open during a move keep the release they started on.

- What the last attempt ran and printed: `~/.local/state/pi-patches/update.log`.
- Two lines per attempt with one id, `start` and `end` (old and new version; `moved`, `held`, `current`, `busy` or `failed`; the patches that did not fit; seconds):
  `~/.local/state/agent-ops/pi-update.jsonl`. A start without an end was killed.
- One line per run of the patch script (version; `applied`, `failed` or `skipped`; the patches that failed; why): `~/.local/state/agent-ops/pi-patches.jsonl`.
- Off: `enabled = false` under `[piPatchedUpdate]` in `.chezmoidata.toml`, then `chezmoi apply ~/.pi/agent/settings.json`. `pi update` and T3 then use Pi's own updater,
  and the new Pi has no patches until `mise run apply-pi-patches`. `mise run update-pi` keeps using the script. A `selfUpdateCommand` you set yourself stays, one that wraps our script too; only the exact command we write is replaced or removed.
- A new machine installs the newest Pi (`mise run install-pi`) and then patches it; a patch that does not fit is reported, and the newest Pi stays.

`apply_pi_patches.sh` keeps the record of which versions have every patch: `~/.local/state/pi-patches/patched-versions`, one line per installed version,
`<version> <patch> <patch> ...`, written only on a desktop profile and after each patch's own `--check` passed with nothing left to do. It speaks of the live Pi only:
a live run clears `PI_ROOT` and every `PI_*_PACKAGE`. To patch another Pi, set `PI_PATCH_HOME` to a folder of its own; the record, the marker and the log then go there. The
[pi-patch-guard](../../../dot_pi/private_agent/extensions/pi-patch-guard/README.md) extension warns in a session whose Pi has no line there.

## When a patch fails

The apply loop runs every patch even after one fails, names each failure, and exits 1. Under chezmoi the wrapper (`run_onchange_after_30_apply_pi_patches.sh.tmpl`) does not let that stop the apply:
it exits 0, so 65 (agent kit), 75 (instances) and 90 (codex hook trust) still run, and leaves a marker (`~/.local/state/pi-patches/failed`, the failed patch names). `run_after_99_report_pi_patch_failures.sh` runs last and exits 1 while the marker exists, so the apply ends non-zero and says which patches failed.
After the loop it asks each patch whether it is in place (`--check`); one that ran but does not verify counts as failed too.
A run where every patch passes removes the marker (also `mise run apply-pi-patches` and `mise run update-pi`). Re-running is safe on a release that is already partly patched: each patch checks its own blocks and does nothing when they are already in place.
After you fix the cause, run `mise run apply-pi-patches`; the next `chezmoi apply` is then clean.

## Extension refresh and verify

Before the loop, `apply_pi_patches.sh` runs `pi update --extension https://github.com/cartwmic/pi-response-visibility` (list: `$PI_PATCH_EXTENSIONS`; empty means none). Plain `pi update` only updates Pi, and the `response-visibility` patch runs code from that git extension,
so a stale checkout fails on a newer Pi. A refresh that fails (offline) is a WARN and the installed copy is used. A new helper revision cannot recognise a Pi tree patched by the previous one, so when the refresh moves the checkout and the new revision does not recognise the tree,
the old revision (`git archive` of the pre-refresh HEAD) rolls its patch back first, then the loop applies the new one. Pinned `git:...@sha` extensions are not touched; change the sha in `.chezmoitemplates/pi_settings_desired` and run `pi install` for those.

`~/.local/user_scripts/verify_dotfiles.sh` proves a clean apply. Plain `chezmoi verify` always exits 1 because the run_after scripts (75, 90, 99) are always pending; use the script instead.
It exits 0 when managed files match the source (`chezmoi verify --exclude=scripts`), no patch failure marker exists, and every Pi patch's `--check` passes on the installed Pi; it exits 1 and prints a FAIL line for each problem otherwise.

## Overview

Each subdirectory here is one patch. The apply script walks every
`*/patch.mjs` under this source directory and runs it with Node. Chezmoi
re-triggers that loop when
[run_onchange_after_30_apply_pi_patches.sh.tmpl](../../../run_onchange_after_30_apply_pi_patches.sh.tmpl)
sees a hash change (patch payload, apply script, or installed package version).

Per-patch rationale and failure modes stay in the sibling READMEs:

- [anthropic-idle-watchdog](anthropic-idle-watchdog/README.md) — SSE idle watchdog (all profiles)
- [custom-message-marker](custom-message-marker/README.md) — wrap injected `custom` messages (all profiles)
- [empty-turn-retry](empty-turn-retry/README.md) — retry empty assistant responses
- [headless-extension-drain](headless-extension-drain/README.md) — drain fire-and-forget extension work in print mode
- [response-visibility](response-visibility/README.md) — delegate the optional Pi telemetry helper on desktop profiles
- [standing-reminder-origin](standing-reminder-origin/README.md) — carry input origin to processed messages on desktop profiles
- [settlement-abort](settlement-abort/README.md) — cancel through final settlement on desktop profiles
- [prompt-start-race](prompt-start-race/README.md) — queue a prompt that loses the start race on desktop profiles
- [ask-user-question-render](ask-user-question-render/README.md) — keep string `questions` in session history from crashing the rpiv-ask-user-question renderer (all profiles)

## Setup

This directory is chezmoi **source** (`dot_local/share/pi-patches/`). Confirm
you are looking at it:

```sh
ls
```

You should see one subdirectory per patch (`anthropic-idle-watchdog`,
`custom-message-marker`, `empty-turn-retry`,
`headless-extension-drain`, `prompt-start-race`, `response-visibility`,
`settlement-abort`, `standing-reminder-origin`) plus this README.

Layout of each patch:

```text
<name>/
  patch.mjs    # payload; each current patch supports `--check`
  README.md    # why it exists and how it fails
```

[apply_pi_patches.sh](../../user_scripts/executable_apply_pi_patches.sh)
iterates `$PATCHES_ROOT/*/` and runs every `patch.mjs`. Default
`PATCHES_ROOT` is this source directory
(`$HOME/.local/share/chezmoi/dot_local/share/pi-patches`); override with
`PI_PATCHES_ROOT` if needed. Chezmoi deploys the script to
`~/.local/user_scripts/apply_pi_patches.sh` (`executable_` prefix stripped).

The onchange wrapper hashes each `patch.mjs` with an `include … | sha256sum`
line. **Adding a patch means adding that include line in the tmpl** (do not
edit the hash values by hand; chezmoi regenerates them). The wrapper also
hashes the apply script and probes the installed
`@earendil-works/pi-coding-agent` and nested `@earendil-works/pi-ai`
versions (reporting `not-installed` before Node exists). Cursor remaining
or spend comes from the GitHub-installed fork and `metricSet`, not a patch.

Prerequisites: Node on PATH (mise installs it earlier in the after-script
phase) and the target package tree each patch locates. Patches find Pi through
[pi-root.mjs](pi-root.mjs): `PI_ROOT`, then Pi's managed install
(`~/.pi/agent/install/releases/<current-version>/`), then `npm root -g`. Missing Node or a
missing patches directory makes the `apply-pi-patches` mise task fail (the bare
script would exit 0 with a notice).

## Usage

### Apply

Every path uses one entry point, the `apply-pi-patches` mise task: chezmoi's
onchange wrapper (after mise bootstrap) and `install-pi` after a fresh install.
(An update runs the same apply script from `update_pi.sh`, on the new Pi before it is live.) The wrapper exports the active profile and source patch root,
then execs `mise run apply-pi-patches`. In the tmpl:

```sh
export PI_CHEZMOI_PROFILE="{{ .profile }}"
```

At apply time that is the real profile string (for example `personal`).

The apply script itself does not filter patches. Each `patch.mjs` reads
`PI_CHEZMOI_PROFILE`.

Manual apply (same loop the wrapper uses):

```sh
~/.local/user_scripts/apply_pi_patches.sh
```

Without the wrapper, `PI_CHEZMOI_PROFILE` is unset. Personal-only and
work-only patches must treat that as skip / un-patch.

### Add a patch

1. Create `<name>/patch.mjs` and `<name>/README.md` next to the siblings.
2. Target the tree pi actually loads. Sibling patches that customize
   pi-coding-agent resolve `@earendil-works/pi-coding-agent/dist/...` (not
   `@mariozechner/...`). Do not add a new splice against the GitHub-installed
   `cartwmic/pi-sub` tree.
3. Add a hash-trigger line in
   [run_onchange_after_30_apply_pi_patches.sh.tmpl](../../../run_onchange_after_30_apply_pi_patches.sh.tmpl):
   `# patch.mjs (<name>): {{ include "dot_local/share/pi-patches/<name>/patch.mjs" | sha256sum }}`
4. If the patch is personal-only, apply only when
   `PI_CHEZMOI_PROFILE=personal`; otherwise skip and, if a previous run
   applied it, reverse only its own checked edits.
   Fail-safe default is do not apply. Do not add a work-only widget splice;
   Cursor remaining/spend is configuration on the fork. Ungated patches ignore the variable.
5. Keep state under `~/.local/state/chezmoi-pi-patches/<name>.json`. For
   shared files, do not restore a whole-file backup over sibling patches; reverse
   only this patch's checked edits.
6. Do not edit installed package files by hand. Re-apply via `chezmoi apply`
   after `npm update -g @earendil-works/pi-coding-agent`, a mise reinstall
   of pi, or a widget-package upgrade under `~/.pi/agent/npm`.

### Profile gate

| `PI_CHEZMOI_PROFILE` | personal-only patch | `standing-reminder-origin` | un-gated patch |
|---|---|---|---|
| `personal` | apply | apply | apply |
| `axon-work-computer` | skip; restore | apply | apply |
| `termux` | skip; restore | skip/unpatch | apply |
| any other value | skip; restore backup if previously applied | skip/unpatch | apply |
| unset (manual script) | skip; un-patch | skip/unpatch | apply |

`standing-reminder-origin` reverses only its own literal blocks when disabled,
preserving sibling edits in shared files.

[`settlement-abort`](settlement-abort/README.md) uses the same desktop gate
(`personal` / `axon-work-computer`) and exact-block reversal. Tested Pi 0.99.2 and 1.0.0:
operation-lifetime `ctx.signal` through awaited final-settlement handlers,
busy streaming final settlement with compatible main-agent idle semantics, and discard aborted
pre-settlement proposals. Settled remains notification-only.
Private public-path proof: `python3 tests/pi-patches/settlement_abort.py`.

[`prompt-start-race`](prompt-start-race/README.md) uses the same desktop gate
and exact-block reversal. Tested Pi 1.0.0: a prompt that loses the start race
queues into the active run (steer by default, follow-up if requested) instead
of throwing, so it cannot emit a false `agent_settled`. Private real-TUI proof:
`python3 tests/auto-compact-steer/proof.py`.

### After a pi or widget upgrade

`npm update -g` and mise reinstall replace pi-coding-agent `dist/` and drop
backups. The usage widget loads from the GitHub-installed
[`cartwmic/pi-sub`](https://github.com/cartwmic/pi-sub) tree, not from a
runtime splice of `@marckrenn/pi-sub-*`. Do not add a splice for it.

## Validation

List payloads the apply script will iterate, then `--check` each patch
(no writes). `--check` exits 0 when the install already matches the
desired state for the active profile.

```sh
ls */patch.mjs
node anthropic-idle-watchdog/patch.mjs --check
# From the repo root: python3 tests/pi-patches/anthropic_watchdog.py
node custom-message-marker/patch.mjs --check
PI_CHEZMOI_PROFILE=personal node standing-reminder-origin/patch.mjs --check
PI_CHEZMOI_PROFILE=axon-work-computer node standing-reminder-origin/patch.mjs --check
PI_CHEZMOI_PROFILE=termux node standing-reminder-origin/patch.mjs --check
```

If the target package tree is not installed, `--check` / apply exit
without editing; that is expected.

Tests (run from the repo root):

```sh
node --test tests/pi-patches/pi_select.test.mjs tests/pi-patches/apply_no_pi.test.mjs   # no Pi, no network
# Pi installed: pristine 1.5.0 applied to a temp copy, twice, then a drifted anchor (skipped without these two variables)
npm install --ignore-scripts --prefix "$DIR" @earendil-works/pi-coding-agent@1.5.0
PI_1_5_NODE_MODULES="$DIR/node_modules" PI_RESPONSE_VISIBILITY_HELPER=/absolute/pi-response-visibility/bin/core.mjs \
  node --test tests/pi-patches/apply_pi_installed.test.mjs
```

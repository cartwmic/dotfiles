# pi-patch-guard

A pi extension tripwire that warns when a chezmoi-managed pi **runtime patch**
has been silently wiped by a pi update.

## Why

Runtime patches (see `~/.local/share/pi-patches/`, e.g.
`anthropic-idle-watchdog`) edit files *inside* the installed
`@earendil-works/pi-coding-agent` package. Any reinstall of that package
(`npm i -g …@latest`, a pi self-update, a node version bump that reinstalls
globals) rewrites `dist/` and **erases the edit**.

Pi's own update command now runs our `update_pi.sh`, which moves Pi only to a
version that has every patch (off switch: `piPatchedUpdate` in
`.chezmoidata.toml`; see `~/.local/share/pi-patches/README.md`). This guard is for
the updates that do not come through it: with the switch off, or by another
installer. Pi then has no patches until the next `chezmoi apply`: the behavior
silently reverts, and every fresh `pi` process (including subagents) reads the
unpatched file.

This bit us once already: pi self-updated `0.79.4 → 0.79.6`, wiped the patch, and
nothing re-applied it until noticed by hand.

## What it does

On session start and after each agent response, it **auto-discovers** every
chezmoi-pi-patch by enumerating the state dir
(`~/.local/state/chezmoi-pi-patches/*.json`) — no hardcoded list. For each, if
the state file says the patch should be applied (`status` is `patched` /
`already-patched`), it checks the recorded `target` file still contains the
patch marker. If the marker is gone it fires a single UI warning.

Catalog-insert patches may also write a `catalogStopgap` `{ provider, id }`
plus `chezmoiSource` into that state file. A missing marker then splits:

- id also gone → wipe (re-apply)
- id still in the unpatched target → upstream shipped (delete the patch)

The obsolete-patch warning runs at **session start** only. Same idea as
`catalog-overlay-nudge`, but based on the patched file rather than
overlay-vs-`getModels()` — after an insert, `getModels()` already contains the
id, so that comparison cannot tell overlay from upstream.

**Profile-aware for free.** A patch gated off for the active chezmoi profile
(e.g. `standing-reminder-origin` on Termux) writes
`status: "unpatched"`, which is not intended-on ⇒ no drift, no warning. Patches
that have never run (no state file) are simply not watched. The guard reads no
`PI_CHEZMOI_PROFILE` itself — the state files already encode the decision.

**The Pi this session runs in.** The state files name the release that was patched
last, so they cannot tell that a session runs in another one that never got the
patches. For that the guard reads the record that `apply_pi_patches.sh` keeps,
`~/.local/state/pi-patches/patched-versions`: one line per installed version that
has every patch, `<version> <patch> <patch> ...`. When the running version has no
line, it warns at session start and after each answer. A session still open on the
previous release stays quiet after Pi moves, because that release keeps its line.
No record yet (dotfiles not applied), or a release that is gone from disk ⇒ quiet.

**It only warns. It does not heal.** Re-apply yourself with `chezmoi apply`
(re-runs `run_onchange_after_30_apply_pi_patches`) or run the patch directly:

```sh
PI_CHEZMOI_PROFILE=personal node \
  ~/.local/share/pi-patches/<patch>/patch.mjs
```

…then reload pi (the running session's own in-memory model list is frozen until
reload; a fresh process reads the re-patched file).

## Scope (intentional)

- Warn only — it changes no patch and spawns no `node`. The one thing it writes: the first time a session finds
  itself on an unpatched Pi, a line in `~/.local/state/agent-ops/pi-patch-guard.jsonl` with the time, the running
  and the installed version, and nothing of the conversation.
- Interactive only (`ctx.hasUI`) — headless / subagent runs stay silent.
- Re-checks the disk at session start and after each answer, and warns each time until it is right again.
- Never throws into a turn (all paths wrapped).
- No false alarms: any ambiguity (no state file, `status` not intended-on,
  target missing/unreadable, malformed json) ⇒ stays quiet.

## Watched patches

Nothing to configure — patches are discovered automatically from their state
files. The marker is derived by convention as `chezmoi-pi-patch:<name>` (where
`<name>` is the state file's `patchName`, falling back to its basename). A patch
may override this by writing an explicit `marker` field into its state file.
A new patch under `~/.local/share/pi-patches/` is watched as soon as it has run
once and written its state file.

## Source assumptions (sentinels)

Second job, unrelated to patches: some extensions depend on *unpatched* pi
internals whose behavior is load-bearing but undocumented. Nothing is edited, so
patch-drift detection can't see them — they just silently rot on a pi upgrade.

`assumptions.json` declares each one as a regex over a file in the installed pi
`dist/`. At `session_start` (only — full-file reads are too costly per turn) any
non-matching pattern emits a warning naming the assumption and what to re-derive.
Ambiguity (dist dir unresolvable, file missing, bad regex) ⇒ quiet.

```jsonc
{
  "assumptions": [{
    "name": "example-invariant",
    "file": "core/example.js",         // relative to pi's dist/
    "verifiedVersion": "0.84.1",       // documentation only
    "pattern": "loadBearingCall\\(",    // must match, else warn
    "message": "what breaks and what to fix"
  }]
}
```

Currently watched: none. goal and auto-compact now coordinate through a public
extension event-bus contract rather than depending on pi's internal compaction
abort ordering.

## Config

`config.json`: `{ "enabled": true }` — set `enabled: false` to silence.
Disabling silences both patch drift and assumption warnings.

## Tests

```sh
node --test dot_pi/private_agent/extensions/pi-patch-guard/index.test.ts
```

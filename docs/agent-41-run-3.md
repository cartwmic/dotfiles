# AGENT-41 run 3: per-seat T3 instances behind adapter flags (run report)

Status: **not complete.** Every adapter flag is off. Five stops wait for a lead decision (below); the profiles suite fails until stop 5 is done. Plane AGENT-99 (with AGENT-217 and AGENT-218) stays open until the lead answers.

Bar: cartwmic/dotfiles = shared.

## Stops for the lead

Each stop has a recommendation. Nothing here is decided in code.

1. **Picker hiding is not written.** T3 keeps the hidden list in `~/.t3/userdata/client-settings.json` under `providerModelPreferences[<instanceId>] = { hiddenModels, modelOrder }`, not in `settings.json`. The personal script does not own that file, and writing it goes beyond `OWNED=` (the Decided section makes that a stop). Until it is decided, no flag may be turned on: an enabled flag would show every generated model in the everyday picker. **Recommendation:** own only the `providerModelPreferences` keys for the owned `<prefix><seat>` ids and merge them, since the T3 client writes the same file.
2. **Pi seat-name carrier is open.** Pi has no environment wiring found in the T3 bundle. Its only branch reads `launchArgs`, which is untested and not chosen. `pi-seat-*` ids are owned but no instance is written. **Recommendation:** run a scratch Pi instance with a `launchArgs` seat argument; if it reaches the session, choose it, else keep Pi as a tested limit.
3. **Pi effort `medium` is refused.** Pi's effort set is `low, high` across the cached models. Pi model slugs carry a provider prefix (`cliproxy/gpt-6.1-sol`, `claude-compat/claude-opus-5-5`) that the seat catalog ids do not, so a per-model map cannot match yet. **Recommendation:** accept the refusal until the Pi adapter run builds the map with the prefixed ids.
4. **Cursor has no driver.** The `cursor` driver is registered, but no installed `cursor` instance lists models, so `hidden_models` cannot be non-empty. **Recommendation:** `driver: null` stays a tested limit; the Cursor adapter run decides.

5. **Work-Mac golden is stale.** `tests/profiles` fails until `tests/golden-effects/work-mac.jsonl` is refreshed on macOS (see Verification). **Recommendation:** refresh it on a Mac before merge.

## Live checks not run

- **`T3_SEAT` reaches the session, per driver.** Not run. It needs a scratch T3 instance with `environment: [{name: "T3_SEAT", value: "probe"}]` and a read of `env` in a session. The builder stage was limited to 30 minutes and the work stayed in this worktree.
- **Dispatch of a hidden slug** with `agent({model: {instanceId, model}})`. Not run, for the same reason.

Until these run, the `T3_SEAT` carrier for Antigravity and Codex rests on a source read. The Antigravity origin of its `environment` value was not traced.

## What the fix pass changed

- **Claude effort is checked per model.** `seats.json` `t3_adapters.claude.effort_values_by_model` maps each Claude model slug to the values its driver lists. `effort_values` for Claude is the true intersection of the non-empty lists: `low, medium, high, max`. `withEffort` checks the seat's model. A model not in the map allows nothing; `claude-haiku-4-5` has no effort option and so allows nothing.
- **Unmapped seed seats fail.** `tests/seat-policy/test_t3_adapters.py` no longer skips Claude seeds or unknown harnesses. Every seed seat maps to a harness, or the test fails.
- **The dispatch proof covers every Linux adapter.** `tests/t3-hub/test_t3_hub.py` derives the set from `t3_adapters` (non-null driver, `linux` in `os`). Harnesses with `seat_env` `T3_SEAT` must carry the seat name. Harnesses with an open carrier (Pi) must render no instance even with the flag on. The `T3_SEAT` set must be non-empty.
- **CONTRACT.md is the stable schema.** The probe log and stops moved here.

Effort map (Claude), recorded from the T3 cache, 2026-12-10:

```sh
jq '[.models[] | {key: .slug, value: [.. | objects | select(.id? == "effort") | [.options[].id]][0]}] | from_entries' ~/.t3/caches/claudeAgent.json
```

Intersection of the non-empty lists: `low, medium, high, max`. `effort_values` in `seats.json` matches it, and a test pins that.

## Probe log (source-read, 2026-12-10)

Read from the installed T3 bundle (`~/.t3/runtime/versions/0.1.16-nightly.20261210.6017/t3`) and the model caches (`~/.t3/caches/<instance>.json`). No scratch T3 session was started.

- **Seat name per instance.** Codex: its client gets `environment` from the instance. Antigravity: its ACP launcher gets an `environment` value whose origin was not traced. Claude: `env` from `environment`. Pi: none found.
- **Picker hiding.** Hidden models are not a provider-instance field. Exact slugs only, no wildcard. Two reads: the picker filters `hiddenModels`, and `defaultModelSelection` skips a hidden default. Nothing else in the bundle reads `hiddenModels`, so a hidden model should still dispatch (not proved live).
- **Full model lists.** `jq '[.models[].slug]' ~/.t3/caches/<instance>.json`, saved as `tests/t3-hub/fixtures/driver-models/{codex,antigravity,pi}.json`. The caches may lag the driver.
- **Effort options.** `claudeAgent`: `effort`. `antigravity`: `thought_level` (`low, medium, high`, plus `xhigh` on some models). `codex`: `reasoningEffort`. `pi`: `thinking` (seven value sets across models, with `off`, `minimal`, `max`).
- **OS.** `linux` for Antigravity, Pi and Codex. Not probed on macOS.
- **Known gap, not fixed.** `seat-models` shows `-` in the effort column for a Pi `thinking` entry. The Pi adapter run fixes it.

## Verification

Run on commit `fa772319f` (tree `9c50cfa7fdd0`) through `suite-receipt` with `kgate`:

- **Passed (20):** `tests/t3-hub`, `tests/t3-workflows`, `tests/seat-policy`, `tests/seat-models`, `tests/vouch`, `tests/hub`, `tests/computer-use-seat`, `tests/support`, `tests/workshop-enabled`, `tests/browse-only`, `tests/comment-sync`, `tests/axon-playbook`, `tests/agent-check`, `tests/ci-par`, `tests/agents-register`, `tests/agent-kill-guard`, `tests/t3-hook`, `tests/lead-turn-end`, `tests/antigravity`, `tests/deriving-readable-docs`.
- **Failed (1):** `tests/profiles`. One test fails: the work-Mac golden (`tests/golden-effects/work-mac.jsonl`) holds the old `seats.json` digests (seven entries). The golden is captured on macOS. On Linux the 60 work-Mac tests skip, so this run could not refresh it. The fix is the refresh the earlier run did (`scripts/golden-effects.py merge` after a macOS capture). **Stop 5, open.**
- `python3 scripts/check-test-edits.py origin/main HEAD`: exit 0.
- Covered by `tests/t3-hub` (passed): the personal, container and work renders against the merge base, the flags-off comparison over every fixture, and the dispatch proof over every Linux adapter.
- Not run: the manual four-mode render diff and the scratch-copy render outside the suite; the live checks (see above).

The last commit after the suites changed this file only, so the receipts were for the code tree.

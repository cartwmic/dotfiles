# docs/

Reference docs for this repo. This folder is not deployed (`.chezmoiignore` lists `docs/`). The root [README](../README.md) is the entry point.

Status: `current` means a tracked file outside `docs/` refers to the doc by name; `orphan` means none does; `script` is a hand-run live proof, not a test; `example` is a sample config. Status reflects references inside this repo only.

| Doc | What it covers | Status |
|---|---|---|
| [agent-cases.md](./agent-cases.md) | `agent-cases` tries an agent's instructions on real situations it once got wrong, before and after a change | current |
| [agent-desktop.md](./agent-desktop.md) | One command, `agent-desktop`, lets an agent see and drive the screen. | current |
| [agent-docker.md](./agent-docker.md) | Why agents on a personal Mac get a docker config without the credential helper, and which files deploy it | current |
| [agent-kit-frozen.md](./agent-kit-frozen.md) | Why the installed agent-kit stays at 0.94.0, what still uses it, and what would let it go | current |
| [agent-scratch.md](./agent-scratch.md) | Moving agent scratch (work dirs, review checkouts, build targets, dumps) from the internal disk to the Workshop SSD | current |
| [allowance-warning.md](./allowance-warning.md) | The message in Main and the Coordinator before a weekly or monthly allowance runs out, plus hourly burn headroom (`fleet-view --allowances`) | current |
| [antigravity-live-proof.sh](./antigravity-live-proof.sh) | Hand-run live proof of the Antigravity apply step and hook adapter in a scratch home | script |
| [container-mode.md](./container-mode.md) | The setting that makes a personal Linux home fit the agent host pod: no desktop, no systemd, no launchd | current |
| [cursor-builder-brief.md](./cursor-builder-brief.md) | Select the ordinary Cursor provider on a disposable builder table and restore it | orphan |
| [cursor-seat-live-proof.sh](./cursor-seat-live-proof.sh) | Hand-run live proof of Cursor's MCP servers and Shell guard on the work Mac | script |
| [Rulebook](../dot_local/share/agent-harness/rules/) | Standing instructions and executable proofs by profile | current |
| [gh-wrapper.md](./gh-wrapper.md) | The one `gh` wrapper, first on PATH, and the seam where layers that save GitHub API calls plug in | current |
| [kgate-docker-live-proof.sh](./kgate-docker-live-proof.sh) | Hand-run live proof of kgate Docker jobs against the real cluster | script |
| [kgate-lean-git-live-proof.sh](./kgate-lean-git-live-proof.sh) | Hand-run live proof of the lean shared git folder kgate ships | script |
| [kgate-record-keys-live-proof.sh](./kgate-record-keys-live-proof.sh) | Hand-run live proof of the kgate record keys (priority class, CPU limit) | script |
| [kgate-split.md](./kgate-split.md) | `kgate-split` runs a slow suite of independent tests across several [kgate](./kgate.md) pods, longest test first, and proves every test ran exactly once | current |
| [kgate-ssh-mux-live-proof.sh](./kgate-ssh-mux-live-proof.sh) | Hand-run live proof of one ssh connection per kgate job | script |
| [kgate.md](./kgate.md) | `kgate` runs a heavy gate (a repo's slow test or lint command) on a Kubernetes cluster instead of on this Mac | current |
| [leak-guard.md](./leak-guard.md) | `leak-guard`, the work-machine git hook that checks commits and pushes for work details before they leave the machine | current |
| [mise-path.md](./mise-path.md) | The PATH mise builds, for a person's terminal and for an agent harness | current |
| [openrouter-keys.md](./openrouter-keys.md) | How OpenRouter keys are kept, one per application, in the 1Password developer vault | current |
| [plane-shared.md](./plane-shared.md) | One running copy of the Plane tools for all agent sessions on omarchy: `plane-shared on`, `off` and `status` | current |
| [plane-sync.md](./plane-sync.md) | `plane-sync` mirrors GitHub issues, Projects drafts and TickTick tasks into the personal Plane so one board shows everything | current |
| [profiles.md](./profiles.md) | Profile coverage: every path one desktop profile gets and the other does not, with the reason | current |
| [public-text-check.md](./public-text-check.md) | `public-text-check` refuses new public text (pull request text, comments, commit messages) that carries a private detail | current |
| [qmd.md](./qmd.md) | QMD, the local markdown search index for notes, repo docs and agent session recaps | current |
| [run-and-wake.md](./run-and-wake.md) | `run-and-wake` runs a command detached and, when it exits, wakes the T3 Code thread that started it with one tagged message. | current |
| [s1-open-items-live-proof.md](./s1-open-items-live-proof.md) | The lead's hand-run live proof of the paused-run open items on the real watchdog: first sight, 1 h and 4 h, pause rise, clear | script |
| [s1-open-items-outside-proof/](./s1-open-items-outside-proof/README.md) | The proof of the paused-run open items on an isolated real T3 server at code 8dfc35071: the 12 h card, the clear, the lock overlap, with the scan output and the card text. Thread delivery is not proved here. | record |
| [session-keepalive.md](./session-keepalive.md) | A general keepalive for VPNs and other sessions: it probes each one, and alerts or refreshes when a session goes stale | current |
| [suite-receipt.md](./suite-receipt.md) | `suite-receipt` makes a slow kgate suite run once per tree. | current |
| [t3-link-renew.md](./t3-link-renew.md) | How T3 link renewal and the stewards run on the agent host pod | current |
| [t3-nightly.md](./t3-nightly.md) | The nightly update of T3 and the agent programs: what a night does, the off switch and the log | current |
| [video-rename.example.toml](./video-rename.example.toml) | Example config for `video-rename` (copy and fill in your own values) | example |
| [work-coordinator-pull.md](./work-coordinator-pull.md) | The daily pull of the work coordinator checkout | current |
| [work-mac/](./work-mac/) | One-time helper script and notes for the work Mac's coordinator instances | current |

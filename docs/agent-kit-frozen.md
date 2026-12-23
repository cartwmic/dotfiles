# agent-kit is frozen at 0.94.0

The installed `@cartwmic/agent-kit` stays at version 0.94.0. No new versions come out, and no script here bumps it. This page is not installed on any computer.

## Why it is still here

Two things use it:

- **The review log commands**, `agent-traces review ...`. Nothing in T3 Code or the agent harness replaces them today. (`agent-traces pi`, which `agent-events` runs, comes from the same install.)
- **The Loop Engine words of the `change` command.** `~/.local/bin/change` hands them to `~/.local/share/agent-kit/bin/change`, which runs the installed program.

## Where a new computer gets it

`run_onchange_after_65_agent_kit_install.sh.tmpl` runs `npm ci` from the pin in `dot_local/share/agent-kit/package.json` and its lock file. The package comes from GitHub Packages and belongs to the archived agent-kit repository, so the computer needs a GitHub account that can read it. A copy of the package is saved in case that download stops working.

## What stopped on 2026-12-22 on the personal profile

- **The two-minute agent-events timer.** Its default is now off, and its files are removed. The Pi database it filled stays, and `agent-events status` still answers by hand. To run it on one machine again, see [Turning the timer on again](#turning-the-timer-on-again).
- **The version bump script**, `agent_kit_bump.py`. `scripts/check-release-pins.py` now checks the Loop Engine pins only.
- **The unused `workflows` command**, its link and its settings file. The catalog it wrote, `~/.local/share/workflows`, stays.

## The way back

Revert the pull request that added this page. Once the revert is on main, run this once:

```sh
dotfiles-update \
  --take-source ~/.config/systemd/user/agent-events.service \
  --take-source ~/.config/systemd/user/agent-events.timer \
  --take-source ~/.config/workflows/workflows.toml \
  --take-source ~/.local/bin/workflows \
  --take-source ~/.local/share/agent-kit/bin/workflows \
  --take-source ~/.local/user_scripts/agent_kit_bump.py
```

It brings the six files back and starts the timer. Pi numbers for the time in between may be missing.

The flags are needed because `dotfiles-update` cannot tell that the retirement removed these files: it takes them for files you deleted, leaves them out, and runs no script, so the timer stays off.

## Turning the timer on again

Set `agentEvents.enabled: true` in that machine's chezmoi data, then run this once, with the flags for the same reason:

```sh
dotfiles-update --no-pull \
  --take-source ~/.config/systemd/user/agent-events.service \
  --take-source ~/.config/systemd/user/agent-events.timer
```

Both commands were tried on Linux, in a scratch home. On a Mac the timer is one file, `~/Library/LaunchAgents/local.agent-events.plist`: name that in place of the two units. This was not tried on a Mac.

## What would let it go

Both uses have to end first:

1. The review log commands get a replacement that reads the existing log, or the owner decides to stop keeping that log.
2. The Loop Engine words of `change` run from somewhere else, or nothing calls them.

Then remove the install script, `dot_local/share/agent-kit`, and the `agent-traces` and `agent-events` commands. The work computer also gets some of those files, so it needs its own check first.

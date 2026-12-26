# cluster-builder

`cluster-builder` hands a written task to a helper that builds in a throwaway container on the cluster. This computer stays free, and a helper that goes wrong harms only its container.

```
cluster-builder start BRIEF
cluster-builder mark ID usable|unusable "WHY"
cluster-builder status
cluster-builder off
cluster-builder on
```

Run `start` inside the worktree the change is for. The thread that started it is woken when the helper ends or dies (`run-and-wake`); nothing has to be asked again and again. Then read `report.md`, read `change.patch`, put it in with `git apply --3way`, and say with `mark` whether it was usable and why.

## What the helper gets

| | |
|---|---|
| Files | those of the last commit of the worktree, in a new repository with that one commit. No other branch, no stash, no origin address. Files that are not committed stay here, and `start` says how many |
| Task | the brief, after a few fixed lines that say where the helper is and that its last message is the report |
| Instructions | the ones committed in the repository. No memory folder, no login file, no state notes and no instructions of this computer |
| Secret | one: the helpers' own key for the model proxy, the same for all helpers. It can be cancelled without touching any other key |
| Network | the internet and the model proxy. Nothing else at home |
| Size | 2 cores and 8 GiB, its files included. The model may work for 3.5 hours, so that its files still come back before the container ends at 4 hours |
| Model | what `seat-models get builder` says, in the version of Claude Code that is on this computer. Another program than Claude Code is refused |

It cannot push. Its change comes back as one patch, also when it failed or ran out of time.

It is a [kgate](kgate.md) job in the class `kgate-builder`. The homelab repository has the rest (`k8s/kgate`): the class, a quota of such jobs at once (one more waits in kgate's queue for up to 4 hours; it starts at two and goes up step by step), and the network rule for the pod label `kgate-code: builder`. Without that rule no container is made, and before anything of the repository is read the job itself tries whether the home network is closed. The image is the standard one of kgate; Claude Code is installed at the start of each task, which took 10 seconds in a trial.

## What cannot be handed over

A task that needs a login, a push, the home network or another machine. A repository gets the standard image, not the one that its own `kgate.toml` names.

## The measure and the way back

Each command is one line in `~/.local/state/agent-harness/cluster-builder.jsonl`: `start`, `end` (exit code, files changed, seconds, turns and cost as Claude Code counts them, and what went wrong), `run` (the ID that stops it), `mark`, `refused`, `off`, `on`. A task that ran and brought no change back counts as not usable until someone marks it. One that never started (no network rule, no key, no room) is not counted. One that was lost because this computer restarted has no end in the log and counts once someone marks it.

`status` shows how many tasks ran, how many were usable and what broke: the installation, the time that ran out, Claude Code's own error (a refused key, for example), or else kgate's last line. It says so also when part of a change came back. Judge each patch when it comes back. The counts never stop a start. If checking and repairing patches costs more than doing that work directly, stop assigning it to helpers. The report, the patch and the conversation (without the key) stay in kgate's results folder of the job, `~/.local/state/kgate/JOB.out`, and go with `kgate prune` like every other result. The copy of the repository and the brief are in `~/.local/state/cluster-builder/ID` and are deleted when the task ends; when the computer stops in the middle they stay there, and you can delete that folder by hand.

The way back is `cluster-builder off`: no new helper starts. For one that runs or waits for its turn, `status` shows the `kgate cancel` command that stops it. Helpers on this computer work as before.

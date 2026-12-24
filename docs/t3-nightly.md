# The nightly update of T3 and the agent programs

Every night at 13:06 UTC, `t3-nightly` has T3 update itself to its newest nightly build on the listed machines, one after the other, and then updates the agent programs there (Claude, Codex, Antigravity, Cursor, Pi). It uses no model. One script on the personal desktop does it for all machines: `~/.local/share/agent-harness/t3-nightly/t3_nightly.py`. T3 cannot install its own updates unattended yet. When it can, this job goes away.

For each machine:

1. **Two checks.** No volume backup and no backup of this computer runs. Every cluster volume has a whole copy on a machine other than this computer. If one says no, this machine and the ones after it wait for the next night, with a line in the log.
2. **T3.** It sends the request of T3's own Update button, once, and waits until T3 answers on the new version and its own record says `committed`. T3 makes a copy first and goes back by itself when the new version does not start. After 30 minutes the job reports and leaves T3 alone. A machine that has the newest build already skips this step.
3. **The agent programs.** T3 updates each installation where it can. `mise upgrade` does it for the ones T3 cannot update. A program that agents are using waits for the next night: T3 says so for its programs, and for the others the job looks whether a process runs from their folder. A program that fails is told and does not stop the night.

The first failure stops the night, and the Coordinator's thread gets one message. The job never puts an old copy back. Going back after an update costs the chats since the last backup.

## Switch it off

```sh
touch ~/.config/agent-harness/t3-nightly.off
```

While this file is there, nothing is updated. No apply removes it. A message of an earlier night that still waits is tried once all the same. On again:

```sh
rm ~/.config/agent-harness/t3-nightly.off
```

A night that has begun is not stopped by it. Stopping only the timer does not last: the next apply starts it again. To take the job out for good, set `enabled: false` in the `t3-nightly` row of `schedule-approvals.yaml` and apply.

## Add a machine

Put a row in `~/.config/agent-harness/t3-nightly.json` (source `dot_config/private_agent-harness/t3-nightly.json`), at its place in the order. `on: false` means it is never contacted. `pod` is what `kubectl exec` gets; the namespace is `name`, the container is `t3`, and the road is the hosts and the key of `kgate`. A row without `pod` is this computer.

## Where to look

- `~/.local/state/agent-ops/t3-nightly.jsonl`: one line per machine and night (`run` is the same for one night): `done`, `skipped` or `failed` with the reason, the versions before and after, the minutes away, and each program (`done`, `left` for the next night, or `failed`).
- `journalctl --user -u t3-nightly`. When this computer's own T3 is down, the message is there and in `~/.local/state/agent-ops/t3-nightly.unsent`. The job tries every minute until T3 takes it, for 23 hours at most, and then counts as failed. What is still in the file is tried again when the next night begins and after it. A waiting message never holds up an update. Each one names its night.
- `~/.local/state/agent-ops/t3-nightly.lock` is held during a run. A job that touches the same machines takes the same lock. The nightly job waits a few minutes for it, then leaves the night out.

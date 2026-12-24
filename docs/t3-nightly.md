# The nightly update of T3 and the agent programs

Every night at 03:00 local time, `t3-nightly` has T3 update itself to its newest nightly build on the listed machines, one after the other, and then updates the agent programs there (Claude, Codex, Antigravity, Cursor, Pi). It uses no model. T3 on this computer, the personal desktop, restarts on nights with a new build, after the agent host and the stewards. One script here does it for all machines: `~/.local/share/agent-harness/t3-nightly/t3_nightly.py`. T3 cannot install its own updates unattended yet. When it can, this job goes away.

For each machine:

1. **Two checks.** No volume backup and no backup of this computer runs. Every cluster volume has a whole copy on a machine other than this computer. While a backup runs, the job waits for its end, for at most an hour from its own start. If a check still says no, this machine and the ones after it wait for the next night, with a line in the log. When the checks cannot run, for example because the cluster does not answer, that is a failure, with a message.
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

**Another hour:** change it in `t3-nightly.timer` and apply. When the new hour has already passed today, systemd starts the job at once. The job then sees that the timer was installed after its hour, writes a line `skipped`, and updates nothing.

## Add a machine

Put a row in `~/.config/agent-harness/t3-nightly.json` (source `dot_config/private_agent-harness/t3-nightly.json`), at its place in the order. `on: false` means it is never contacted. `pod` is what `kubectl exec` gets; the namespace is `name`, the container is `t3`, and the road is the hosts and the key of `kgate`. A row without `pod` is this computer, and one with `login` is a desktop app far away.

## A desktop app far away

The work computer runs T3 as a desktop app, and the job reaches it over the internet address of the link that this computer's T3 has to it. The job goes there last. It asks the app to download the build, then to install it; the app opens again by itself. Done means that it answers on that build or a newer one.

- **Asleep or offline:** a line `skipped` in the log and no message. After 5 skipped nights in a row, change the hour of the timer. A fault on this side, such as 1Password not answering or a link without an internet address, is a failure with a message.
- **T3 says no,** for example because the company switched updates off: one message with T3's reason, and nothing else is tried.
- **Only T3:** the job does not update the agent programs there, and its login has no right to. T3's own switch does that, once it is turned on: Settings → Providers → Advanced → **Automatically update provider CLIs**. It is off by default.
- **No copy of the chats:** T3 makes none before it updates a desktop app, and it cannot go back by itself.

**Once, by hand.** In T3 on that machine, make a pairing code (it works once, for 5 minutes) and save it to a file here. The link's name is the one T3 shows under Linked environments:

```sh
node ~/.local/share/agent-harness/t3-nightly/t3_far.mjs pair t3-nightly-work-computer "NAME OF THE LINK" FILE
```

It prints `"stored"`, or what went wrong. Then delete the file, set the machine's row to `on: true` and apply.

**The login** lies in 1Password, vault `developer`, item `t3-nightly-work-computer`. Whoever can read that item can update T3 there, change it between its nightly and stable versions, end processes that T3 started, and have T3 shrink its database, which can restart T3. It cannot read chats or files. It ends when the job has not used it for 30 days, which it does on nights with a new build. The message then says `T3 gave no login (401)`: pair again with the same command, which puts a new item in the place of the old one. To take it back at once, revoke `t3-nightly` on that machine under Settings → Sharing & access.

## Where to look

- `~/.local/state/agent-ops/t3-nightly.jsonl`: one line per machine and night (`run` is the same for one night): `done`, `skipped` or `failed` with the reason, the versions before and after, the minutes away, and each program (`done`, `left` for the next night, or `failed`).
- `journalctl --user -u t3-nightly`. When this computer's own T3 is down, the message waits in `~/.local/state/agent-ops/t3-nightly.unsent`, and the journal says once why it was not sent. The job tries every minute until T3 takes it, for 23 hours at most, and then counts as failed. What is still in the file is tried again when the next night begins and after it. A waiting message never holds up an update. Each one names its night.
- `~/.local/state/agent-ops/t3-nightly.lock` is held during a run. A job that touches the same machines takes the same lock. The nightly job waits a few minutes for it, then leaves the night out.

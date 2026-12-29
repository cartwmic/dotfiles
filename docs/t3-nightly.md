# The nightly update of T3 and the agent programs

Every night at 03:05 local time, `t3-nightly` has T3 update itself to its newest nightly build on the listed machines, one after the other, and then updates the agent programs there (Claude, Codex, Antigravity, Cursor, Pi). It uses no model. T3 on this computer, the personal desktop, restarts on nights with a new build, after the agent host and the stewards. One script here does it for all machines: `~/.local/share/agent-harness/t3-nightly/t3_nightly.py`. T3 cannot install its own updates unattended yet. When it can, this job goes away.

For each machine:

1. **Two checks.** No volume backup and no backup of this computer runs. Every cluster volume has a whole copy on a machine other than this computer. If one says no, this machine and the ones after it wait for the next night, with a line in the log. When the checks cannot run, for example because the cluster does not answer, that is a failure, with a message.
2. **T3's launcher.** The launcher starts T3 and swaps its versions. T3's own update leaves the running one as it is, so it would get older until a new build refuses it. When there is a new build and the launcher is older than the T3 that runs, the job ends it. systemd, or on a cluster machine the cluster, starts it again from the version T3 has noted. On a cluster machine that ends the whole container: what runs beside T3 there ends too, and a pod that takes the dotfiles at its start applies them. When T3 does not answer again within 30 minutes, the night stops. The desktop app has no launcher.
3. **T3.** It sends the request of T3's own Update button, once, and waits until T3 answers on the new version and its own record says `committed`. T3 makes a copy first and goes back by itself when the new version does not start. After 30 minutes the job reports and leaves T3 alone. A machine that has the newest build already skips this step.
4. **The agent programs.** T3 updates each installation where it can. `mise upgrade` does it for the ones T3 cannot update. A program that agents are using waits for the next night: T3 says so for its programs, and for the others the job looks whether a process runs from their folder. A program that fails is told and does not stop the night.

The first failure stops the night, and the Coordinator's thread gets one message. One case does not stop it: T3 refuses the new build because the service launcher it runs under on that machine is too old. T3 has changed nothing then, so that machine is left out, with a message, and the others go on. Step 2 keeps that from happening, unless the T3 that runs there is too old itself: then renew it by hand, on a cluster machine with the homelab's offline upgrade. The job never puts an old copy back. Going back after an update costs the chats since the last backup.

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

Put a row in `~/.config/agent-harness/t3-nightly.json` (source `dot_config/private_agent-harness/t3-nightly.json`), at its place in the order. `on: false` means it is never contacted. `pod` is what `kubectl exec` gets; the namespace is `name`, the container is `t3`, and the road is the hosts and the key of `kgate`. A row without `pod` is this computer. `programs: false` leaves the agent programs alone: the budget steward's Pi is part of its image and changes only with it.

## The work computer

It runs T3 as a desktop app and updates itself. No other machine logs in there. `~/Library/LaunchAgents/local.t3-nightly.plist` starts the same script at 03:00 local time.

1. If the Mac slept at 03:00, the job starts when it wakes and leaves the night out after 04:00: a line `skipped`. The same when T3 is not open. When the app is not offered the new build yet, the line is `skipped` too, but the programs of step 4 are still updated.
2. It copies the chats to `~/t3-copy/statev2.sqlite`, for that user only. T3 makes no copy before it updates a desktop app and cannot go back by itself. There is one copy, and a new one replaces it only when it is whole. No good copy, or less than 5 GB left beside it: no update.
3. While the job updates, `caffeinate` keeps the Mac from dozing off, for two hours at most. It asks T3 to download the build and then to install it. At 05:00 local time or later it does not ask for the install, and the night is `skipped`: the Mac may have slept in between, for example with its lid closed. The app opens again by itself. Done means that it answers on that build or a newer one.
4. Then T3 updates the agent programs, also on a night without a new build for T3, and at any hour, because that restarts nothing. A night that was `skipped` because of the hour updates none. Only T3 does it there, never `mise` by this job. A program that lies outside the home folder may be the employer's, and is not touched; the job reads the place from T3's own update command. For `agy update`, which names none, it looks at `~/.local/bin/agy`. A copy that T3 downloaded itself has no such command, and T3 updates it, also while agents use it: running chats keep the old files. A program that lies elsewhere, and one that T3 cannot update, is `left` in the log, with the reason and without a message.

5. Last, between 03:00 and 05:00 and whatever became of T3, it runs the normal update of our set-up, `dotfiles-update`, once, in a login shell as an agent there would. So what lands on `main` for the work profile is on that computer the next morning. No model. A file that was changed there is left as it is, the other files are updated, and the installation steps wait. That Mac's own Coordinator gets one message that names the files, and another only when the list changes. A failure is told each night. The job waits for the installer to finish. It runs in its own session so it can finish and deliver messages even when an updated schedule replaces the running job.

**Before you land something for the work profile:** a thing that an employer might care about, or that touches work logins or data, stays out of that profile (`.chezmoiignore`, docs/profiles.md) until the owner said yes to it. Nobody looks at it again before it arrives.

Only this step off, on that Mac: `touch ~/.config/agent-harness/dotfiles-nightly.off`. Do that first when you put its files back to an earlier commit, or the next night brings them forward again or fails at the pull. The off file above stops the whole job. The log line has `machine: files`: the commits before and after, how many files were applied, the scripts that ran and the files that were left (`held`).

The Mac records the result of each update before it saves any new warnings. If saving fails, the job retries the save without repeating the updates. Once saved, the warning appears on screen. If storage stays unavailable until the job ends, check the update log for warnings that could not be saved. The message goes to that Mac's own Coordinator thread when T3 answers again. The job finds the thread in `~/.local/state/agent-ops/coordinator-thread-id`: one line with the thread's id. Without that file the message waits in `t3-nightly.unsent`. The job saves the last list of held paths and the pending message together by replacing this file in one step. Delivery clears the message and keeps the list until the holds change or clear. Rotating the log cannot cause a repeat notice. If T3 accepts a message and the local save fails, the running job retries the save alone. A restart before the save succeeds can still repeat that message. If the company switched updates off, T3 says no, and T3 is not tried again that night; step 5 still runs.

The off file and the log are the same as here. What the job prints is in `~/Library/Logs/t3-nightly.log`.

## Where to look

- `~/.local/state/agent-ops/t3-nightly.jsonl`: one line per machine and night (`run` is the same for one night): `done`, `skipped`, `left out` or `failed` with the reason, the versions before and after, the minutes away, the launcher's new version and how long its restart took when it was renewed, and each program (`done`, `left` for the next night, or `failed`).
- `journalctl --user -u t3-nightly`. When this computer's own T3 is down, the message waits in `~/.local/state/agent-ops/t3-nightly.unsent`, and the journal says once why it was not sent. The job tries every minute until T3 takes it, for 23 hours at most, and then counts as failed. What is still in the file is tried again when the next night begins and after it. A waiting message never holds up an update. Each one names its night.
- `~/.local/state/agent-ops/t3-nightly.lock` is held during a run. A job that touches the same machines takes the same lock. The nightly job waits a few minutes for it, then leaves the night out.

## Blood releases

On personal Linux the same approved run checks stable compiler releases against the checkout’s compiler pins.
After the updates, it opens one Todo item per newer release with the original request and a finish line for that version.
The original board item has external source `blood-release` and external ID `request`. Release items use the same source and their tag as ID.
Renaming the request or closing an item does not create duplicates. The check never closes jobs, installs a compiler or starts a model.
The nightly log records new items and failures. A failed lookup retries the next night.

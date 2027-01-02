# The agent host follows this computer

The agent host (the T3 server in the cluster, [container-mode.md](./container-mode.md)) has exactly the dotfiles commit that this computer installed last, so a chat behaves the same on both. One command does it, `agent-host-sync`, installed on one computer only (`.chezmoiignore`).

The one switch is `follow` under `[agentHostSync]` in `.chezmoidata.toml`. Set it to `true` or `false` in a pull request and apply. Codex on the agent host comes and goes with it.

## The three rules

1. **One exact commit.** The agent host takes the commit that `dotfiles-apply` installed here: never a newer one, and it goes back when it stands ahead. It takes it whole. A file you left waiting on this computer is already new there.
2. **Codex reads our part from one file,** `/etc/codex/config.toml`: the model provider and the safety hooks. Without that file Codex there has no model at all, and without the script of the shell check it gets no key, so it never runs without the hooks.
3. **T3's program entries change only at a start.** T3 ends the running chats of a program when its entry in T3's settings file changes. So a run from here leaves that file to the next start of the agent host, which applies the dotfiles before T3 runs. That can take a week or more. Nothing is restarted for it.

## Following

`dotfiles-apply` starts `agent-host-sync follow` after every run that ended well (whole or by path, not a dry run). It runs as a systemd unit of its own: the apply here does not wait for it, does not fail with it, and prints one line when it cannot be started.

1. It takes the lock `~/.local/state/agent-ops/t3-nightly.lock`, which the nightly T3 update takes too, and keeps it until the apply there has ended. Taken: it skips.
2. It runs its own text on the agent host, over ssh to the first of kgate's hosts that answers (`~/.config/kgate/host`) and `kubectl exec`. The limit of 15 minutes runs there. If the connection breaks, it keeps the lock until that limit has passed, because the apply may still be going.
3. There it writes the commit to `~/.local/state/agent-host/dotfiles-commit`, one line. The agent host's start script reads that file, so a start takes the same commit, also when this computer is off or the run stops below.
4. It runs `dotfiles-apply --kept-commit` there. That goes to the commit in that file, forward or back, when `origin/main` holds it, and takes it whole but for T3's settings file. It does not ask the gate: this computer did. The other refusals hold: a stop file, an open workflow run, a checkout with changes. It stops with nothing written while T3 there updates itself. One gap stays: an update that somebody starts in the same few seconds.
5. It copies the seat list (`~/.config/agent-harness/seat-models.json`, which model each role runs on) and five T3 settings: `defaultModelSelection`, `backgroundCompactionEnabled`, `sidebarAutoSettleAfterDays`, `sidebarAutoSettleOnMerge` and `sidebarAutoSettleKeepPullRequests`. Change them on this computer. A setting that is not set here is removed there. A seat list that is missing or not valid JSON here leaves the one there alone. When T3 writes its file in the same moment, it starts again from that, three times at most.

A skipped run is not tried again by itself: the next apply here brings the newest commit. What this computer installed while a run was at work is sent right after it, however that run ended.

A file edited by hand on the agent host is never overwritten by a run: the apply there ends as `held`, and no setup script runs until somebody decides (there: `dotfiles-apply --kept-commit --take-source PATH` saves the copy and takes ours, `--leave-pending PATH` leaves it). Going back to an older commit leaves a file on disk that only the newer commits added. That happens only when the agent host took a newer commit by itself before it followed; the next commits from here bring the file again.

While it follows, a `dotfiles-apply` without `--kept-commit` and a `dotfiles-update` typed on the agent host are refused: only this computer changes the dotfiles there.

## Where a new lead starts

On the desktop, `lead-next --start` checks room under the same lock that reserves spending. Players and reviews keep their existing route. A new lead stays here if full memory pressure over the last minute is below 5 percent and current use plus reservations stays below both memory limits. An unreadable limit means wait. The desktop ceiling stays at 14 GiB.

The desktop sample was 9.13 GiB for 18 jobs and the host sample was 5.52 GiB for two. Each unconfirmed start and the proposed start reserve one average share on their own computer. These figures include shared processes and cache. Overestimating delays work. Underestimating can slow a machine or kill a job.

Only a new lead from the pinned Coordinator chat can go to the linked agent host. Other chats wait if the desktop is full. Before offering a remote start, the starter checks the stop receipt, project, installed settings, programs, model, access and free memory on the node and in the pod. The host’s coordinator workspace is the destination for the Coordinator workspace. A repository workspace must match the clean checkout and commit. The Codex proxy reports unknown sign-in status even on successful turns. It must still be enabled, ready and offer the requested model. Other providers must confirm sign-in.

The existing dispatch record stores the original chat, destination and exact delegation under the launch lock before the call is offered. The launch hook checks the pinned chat, the whole request, the current weekly and session budgets, pace, stops and destination again. Only stops on the lead or selected reviewer plans block the start. If a receipt or another launch changes the saved state during pricing, retry from the original chat. A priority override applies only to the original request. Local starts keep their existing refusal on an uncertain outcome.

An unconfirmed start stays visible in the fleet view. The next allowance scan alerts the Coordinator once unless the starter has already given the warning on retry. Repeat the starter with the original brief in the original pinned chat to retrieve the identical call. No other chat can take it over. No timeout, failed check, empty lookup or change in desktop memory clears the request. Only after checking the original chat and the host and ruling out an accepted or in-flight start may the pinned Coordinator run `agent-host-sync clear-lead ITEM REQUEST`. If unsure, leave it pending.

Once T3 identifies the child, the starter drops the launch text and keeps the child and request in normal start history. A direct answer can finish on the host without another desktop record. The starter needs no record of the last turn to release the launch reservation.

If the reply is missing, match the launch request in the starting chat to one child in the selected environment. Read that child there. Its first message must match both the request and the item. Stop on a mismatch. Read the board before and after each write. Move an open unassigned item to In Progress, record `Given to: <child>` and then `Result <request>: <child and verified final result>` once completed. Skip entries already present. A lost write reply requires another read. A confirmed start blocks a repeat of the same item and trimmed brief while in history. A changed brief goes through the usual board checks.

The scan records a meter increase as `sharedPoints` if activity on that plan on the linked machine overlaps the interval since the last increase, including flat readings. It counts the increase once in the plan total and excludes it from local job charges and price estimates. Local jobs crossing that interval are incomplete samples.

### Known limits

- Read the plan meter again before the next start. Spending is measured for the plan as a whole. There is no separate charge estimate for an individual remote lead after it runs. Starts on the plan, including reviewers, wait for a reading newer than the remote send and then newer than confirmation when the child is found. This can take hours. No capacity is reserved for a later review.
- The starting chat updates the board with the confirmed child and result. The starter makes no remote assignment updates.
- The starting chat handles a lost reply. Check the original chat and the remote job separately. Never start another copy while the outcome is unclear.

To exercise one approved start without adding load, prefix just its command with `LEAD_NEXT_FULL_ONCE=ITEM`, replacing ITEM with that lead’s board key. The starter still requires a memory reading and runs every other check. Repeating the command reconciles the saved request.

Look for `placement` and `lead-rank` in the host sync log and `reserved`, `retry`, `unconfirmed` and `started` in the job log. To keep new leads here, run `touch ~/.local/state/steward-checks/allowances/local-only`. Remove that file to allow placement again. Neither action moves an existing job or overrides a memory limit.

## Questions for held chats

When a linked job returns a question and its starting chat is held or stopped, the desktop tells the Coordinator. A hold alone is enough, even before a turn queues. The notice gives the chat, job, destination, request id, age and how to answer. Read the original result and check for an existing card before opening one. Never redirect an answer or start a replacement job.

Keep the original reply address. On the desktop, use `t3 workflow show <run id> --json` and read the result of `log-answered` for that card. Wait for an actual answer or withdrawal. Check the original job before sending, even if the starting chat is still held. Use the exact answer and the original request id. A notice receipt does not mean the answer arrived.

The desktop supports one pinned Coordinator. Hold changes and blocked turns trigger `agent-host-sync questions`. The ten-minute notice pass retries unconfirmed sends. The scan checks desktop records for answers and cancellations. For unresolved requests it checks the linked job for a direct reply from the starting chat or pinned Coordinator on this desktop. A match saves only a receipt under `held-questions/answered` and clears the fleet warning. If the host cannot be checked, the question stays visible. The desktop checks the hold again before sending. A receipt under `agent-ops/held-questions` prevents a second notice for the same question even after release and another hold. A pending notice stays bound to the pinned chat. See `agent-host-sync.jsonl` for attempts and failures. Revert the change and apply the previous version to return to manual checks in the fleet view.

## Comparing

`agent-host-sync compare` reads both computers, changes nothing and prints one JSON line. Exit 0: equal. 1: different, and `different` names what. 2: it could not read one of them within a minute. The daily [main-audit](./main-audit.md) job runs it once a night as its last step (`compare --tell`) while following is on. On 1 or 2 it sends one message to the Coordinator thread, with what differs or why it could not read, and the job fails.

Equal means:

- the same commit, in both directions: an agent host that is ahead differs too;
- there, every file and setup script is what that commit says (`chezmoi status`), and the dotfiles checkout has no changes;
- the same five settings and the same seat list;
- on both, the same agent programs of the seats are ready (T3's own verdict), and there `/etc/codex/config.toml` is present;
- the same tool servers and addresses, the same GitHub address for each shared project's checkout, and the same logins present.

It prints names, never a value. What waits in T3's settings file for the next start is named until one nightly message told it, once per change; `waits` in the line is a mark of that change. Versions of T3 and of the agent programs are in the line and never count. What differs on purpose is the list `DIFFERENT_ON_PURPOSE` in the command, with a reason for each. It cannot see whether a project is registered in T3 there.

## Log and measures

Each run is one line in `~/.local/state/agent-ops/agent-host-sync.jsonl`. `follow`: `commit`, `following` (the switch), `outcome` (`followed`, `skipped`, `failed`), `reason`, `seconds` and `minutes_behind` (when it started). `compare`: the line it printed; `not_told` says why a message could not be sent (`null`: it was sent).

    jq -c 'select(.action=="follow") | [.ts, .outcome, .reason, .minutes_behind]' ~/.local/state/agent-ops/agent-host-sync.jsonl | tail

Change course the first time the agent host ran without a fix it needed because it was behind. Being behind costs nothing until then, and a missed fix is noticed only as a fix that seems absent; no count of late days says more.

## Switching it on

1. The agent host's image must have the link `/etc/codex` to `~/.config/codex-system` and a start script that reads the commit file.
2. Set `follow = true`, merge, and restart the agent host once: its start takes the merged commit, Codex and T3's `codex` entry too.
3. Apply here. That starts the first run. Without the restart, an older `dotfiles-apply` there refuses `--kept-commit`: the run is `failed`, nothing is applied, and the next start takes the commit.

## Switching it off

Set `follow = false`, merge, and apply here. The agent host gets that commit too, one last time, and its commit file is removed: from then on its starts take the newest tested commit. If it cannot be reached, or T3 updates there or here at that moment, the next apply here tries again.

With that commit `~/.config/codex-system/config.toml` and Codex's mise line go away by themselves, so Codex there cannot answer any more and nothing of it grows old unseen. What stays is harmless: the installed program, `~/.codex/AGENTS.md` and `~/.codex/rules`, and T3's `codex` entry, which shows as not ready. To remove them: take the entry out in T3's settings, then `mise uninstall --all codex` and `rm ~/.codex/AGENTS.md ~/.codex/rules/agent-guard.rules` there.

Tests: `tests/agent-host-sync`.

## Mac mini

After a successful install, the same background job also asks the personal Mac mini to run
`dotfiles-apply --contains COMMIT`. The two updates run independently. The mini asks its
own gate and can take a newer tested commit. It receives no seat list, settings file or
pinned checkout. Local edits stay in place and hold back setup scripts.

When another install finishes here during a transfer, the active sender checks the
latest successful local install again after releasing its lock. A later successful install triggers another attempt,
even for the same revision. The overlapping request logs `coalesced`.

The installer, builds and Mac tests each create `~/.mini-worker-lock` on the mini
with `mkdir -m 700` and remove it only after their own foreground job ends. An existing
directory blocks the install, even after a crash. Check the worker before clearing a
stale lock. A busy or offline mini is reported and retries on the next successful
install here. No timer is involved.

Read the `mini` rows in `~/.local/state/agent-ops/agent-host-sync.jsonl` here for the
requested and installed revisions, a disabled switch or the reason for failure. Failures and held edits go
to the Coordinator. Check `not_told` if delivery failed. The `source_line` and `receipt_line` fields point to
the corresponding lines in `~/.local/state/dotfiles-apply/log.jsonl` here and on the mini.

Return to manual updates here with `echo off > ~/.config/agent-harness/mini-follow`.
Use `on` to resume. The file is created once. Switching off leaves running jobs alone.

# The agent host follows this computer

The agent host (the T3 server in the cluster, [container-mode.md](./container-mode.md)) takes each dotfiles commit right after this computer took it, so a chat behaves the same on both. One command does it, `agent-host-sync`, installed on one computer only (`.chezmoiignore`).

**It is switched off.** The one setting is `follow` under `[agentHostSync]` in `.chezmoidata.toml`. Set it to `true` or `false` in a pull request and apply. `false` stops the following and the nightly comparison. Before the first `true`, see "Switching it on".

## Following

`dotfiles-apply` starts `agent-host-sync follow COMMIT` after every run that ended well (whole or by path, not a dry run). It runs as a systemd unit of its own: the apply here does not wait for it, does not fail with it, and prints one line only when it cannot be started.

1. It takes the lock `~/.local/state/agent-ops/t3-nightly.lock`, which the nightly T3 update takes too, and keeps it until the apply there has ended. Taken: it skips.
2. It runs its own text on the agent host, over ssh to the first of kgate's hosts that answers (`~/.config/kgate/host`) and `kubectl exec`. The limit of 15 minutes runs there. If the connection breaks, it keeps the lock until that limit has passed, because the apply may still be going.
3. There it reads T3's update status (`~/.t3/runtime/service-state.json`). An update is running, or the status cannot be read: it skips.
4. It runs `dotfiles-apply --contains COMMIT --whole-commit` there, without T3's settings file and without what is pending here at that moment (`chezmoi status`). The agent host becomes what this computer is, not what the commit holds: a file left pending or changed by hand here is left as it is there. The same holds for a setup script that is due here and was not run. A script that runs on every apply runs there too: it is always listed as pending, so that says nothing.
5. T3 ends the running chats of an agent program when that program's entry in the settings file changes. So the file is applied only when no program whose entry would change runs there; a Claude chat does not hold back a change to Codex. Otherwise it waits, the log and the comparison name it, and the next run tries again. The look at the running programs and a second look at T3's update status come right before the write, which takes the file from the commit step 4 has just put in place. A chat that starts in that second can still be ended.
6. It copies five T3 settings from here: `defaultModelSelection`, `backgroundCompactionEnabled`, `sidebarAutoSettleAfterDays`, `sidebarAutoSettleOnMerge` and `sidebarAutoSettleKeepPullRequests`. Change them in T3 on this computer. One that is not set here is removed there.
7. It copies the seat list, `~/.config/agent-harness/seat-models.json`, when it differs, so each role runs on the same model there. Change it on this computer. If it is missing or not valid JSON here, the one there stays. A change by `seat-models set` alone goes there with the next apply here; until then the comparison names it.

Going on after a usage limit (`autoResumeLimitedThreads`) does not follow: the dotfiles turn it on, on this computer and on the agent host.

A commit that this computer took on its own cluster test receipts is refused there as untested until a full test run of main is green.

A skipped commit is not tried again by itself: the next apply here brings the newest one. A commit that came while a run was at work is taken right after it.

"A program runs" means that it is in the process list there (`claude`, `codex`, `agy`, `pi`, `cursor-agent`). T3 ends such a program some time after its chat went quiet, so this errs on the side of waiting. The `t3` command cannot answer the question: it lists the chats of one project at a time, slowly, and cannot list the projects.

A file edited by hand on the agent host is never overwritten: the apply there ends as `held`, and no setup script runs until somebody decides (`dotfiles-update --take-source PATH` or `--keep-local PATH` there).

## Comparing

`agent-host-sync compare` reads both computers, changes nothing and prints one JSON line. Exit 0: equal. 1: different, and `different` names what. 2: it could not read one of them within a minute. The daily [main-audit](./main-audit.md) job runs it once a night as its last step (`compare --tell`) while following is on. On 1 or 2 it sends one message to the Coordinator thread, with what differs or why it could not read, and the job fails.

It compares the commit, uncommitted changes in the dotfiles checkout, the files that are pending or changed by hand on one of the two only (a file the agent host does not have is ignored), the five settings and those the dotfiles write, the seat list (`setting seat-models.json`), the agent programs that seats use (T3's own "ready"), whether Codex trusts our hooks (it skips one it does not trust), tool servers, skills, workflows, the checkouts of the shared projects and their GitHub address, and which logins are present. It also names a change that waits for a chat to end. It prints names, never a value. It cannot see whether a project is registered in T3 there.

- A commit that is behind counts after an hour. Until then, skills, tool servers and workflows do not count either.
- Versions of T3 and of the agent programs are in the line and never count.
- A file pending on both counts as equal, although the two may hold different older versions of it. Workflow files are compared by content, so there it shows.
- What differs on purpose is the list `DIFFERENT_ON_PURPOSE` in the command, with a reason for each.

## Log and measures

Each run is one line in `~/.local/state/agent-ops/agent-host-sync.jsonl`. `follow`: `commit`, `outcome` (`followed`, `skipped`, `failed`), `reason`, `seconds`, `minutes_behind` (when it started) and `waiting`. `compare`: the line it printed; `not_told` says why a message could not be sent (`null`: it was sent).

    jq -c 'select(.action=="follow") | [.ts, .outcome, .reason, .minutes_behind, .waiting]' ~/.local/state/agent-ops/agent-host-sync.jsonl | tail

Change course when the agent host is more than 60 minutes behind on three days in a week.

## Switching it on

1. The agent host must run this version of `dotfiles-apply` and `dotfiles-update` (`--leave-pending` with `--whole-commit`), and must no longer install a pinned older T3.
2. Do one whole apply there by hand first. It holds back `~/.codex/config.toml`, which exists there and was not written by chezmoi: take it once with `dotfiles-update --no-pull --take-source ~/.codex/config.toml` there. Pass `--leave-pending ~/.t3/userdata/settings.json` to the apply, and apply that file by itself when no chat runs.
3. Set `follow = true`, merge, and apply here.

Tests: `tests/agent-host-sync`.

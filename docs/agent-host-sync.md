# The agent host follows this computer

The agent host (the T3 server in the cluster, [container-mode.md](./container-mode.md)) takes each dotfiles commit right after this computer took it, so a chat behaves the same on both. One command does it, `agent-host-sync`, installed on one computer only (`.chezmoiignore`).

**It is switched off.** The one setting is `follow` under `[agentHostSync]` in `.chezmoidata.toml`. Set it to `true` or `false` in a pull request and apply. Codex on the agent host comes with it. `false` stops the following and the nightly comparison; what stays behind is under "Switching it off". Before the first `true`, see "Switching it on".

## Following

`dotfiles-apply` starts `agent-host-sync follow COMMIT` after every run that ended well (whole or by path, not a dry run). It runs as a systemd unit of its own: the apply here does not wait for it, does not fail with it, and prints one line only when it cannot be started.

1. It takes the lock `~/.local/state/agent-ops/t3-nightly.lock`, which the nightly T3 update takes too, and keeps it until the apply there has ended. Taken: it skips.
2. It runs its own text on the agent host, over ssh to the first of kgate's hosts that answers (`~/.config/kgate/host`) and `kubectl exec`. The limit of 15 minutes runs there. If the connection breaks, it keeps the lock until that limit has passed, because the apply may still be going.
3. There it runs `dotfiles-apply --contains COMMIT --whole-commit --not-while-t3-updates`. That option looks at T3's update status (`~/.t3/runtime/service-state.json`) before the checkout moves and again a few seconds before the files are written. An update is running, or the status cannot be read: nothing is written, and the run is `skipped`. Setup scripts run after the files without another look.
4. That apply leaves out T3's settings file (step 5), the Codex script (step 8) and what is pending here at that moment (`chezmoi status`). The agent host becomes what this computer is, not what the commit holds: a file left pending or changed by hand here is left as it is there. The same holds for a setup script that is due here and was not run. A script that runs on every apply runs there too: it is always listed as pending, so that says nothing.
5. T3 ends the running chats of an agent program when that program's entry in the settings file changes. So the file is applied only when no program whose entry would change runs there; a Claude chat does not hold back a change to Codex. Otherwise it waits, the log and the comparison name it, and the next run tries again. The new file, with the settings of step 6 in it, is ready before a second look at T3's update status and the look at the running programs, and replaces the old one right after them, in one write. Only a chat that starts in the moment between the look and the replacing can still be ended. When T3 wrote its file meanwhile, it starts again from that, three times at most; then it skips.
6. It copies five T3 settings from here: `defaultModelSelection`, `backgroundCompactionEnabled`, `sidebarAutoSettleAfterDays`, `sidebarAutoSettleOnMerge` and `sidebarAutoSettleKeepPullRequests`. Change them in T3 on this computer. One that is not set here is removed there.
7. It copies the seat list, `~/.config/agent-harness/seat-models.json`, when it differs, so each role runs on the same model there. Change it on this computer. If it is missing or not valid JSON here, the one there stays. A change by `seat-models set` alone goes there with the next apply here; until then the comparison names it.
8. Last, it runs the script that installs Codex and trusts our hooks (script 96), if it is due. After a failure it is due again, for this and for the agent host's own start ([container-mode.md](./container-mode.md), the Codex row). `codex` in the log says `trusted` or `untrusted`. A failure changes nothing else.

Going on after a usage limit (`autoResumeLimitedThreads`) does not follow: the dotfiles turn it on, on this computer and on the agent host.

A commit that this computer took on its own cluster test receipts is refused there as untested until a full test run of main is green.

A skipped commit is not tried again by itself: the next apply here brings the newest one. What this computer took while a run was at work, a newer commit or another path of the same one, is sent right after it, however that run ended.

"A program runs" means that it is in the process list there (`claude`, `codex`, `agy`, `pi`, `cursor-agent`). T3 ends such a program some time after its chat went quiet, so this errs on the side of waiting. The `t3` command cannot answer the question: it lists the chats of one project at a time, slowly, and cannot list the projects.

A file edited by hand on the agent host is never overwritten: the apply there ends as `held`, and no setup script runs until somebody decides (`dotfiles-update --take-source PATH` or `--keep-local PATH` there).

## Comparing

`agent-host-sync compare` reads both computers, changes nothing and prints one JSON line. Exit 0: equal. 1: different, and `different` names what. 2: it could not read one of them within a minute. The daily [main-audit](./main-audit.md) job runs it once a night as its last step (`compare --tell`) while following is on. On 1 or 2 it sends one message to the Coordinator thread, with what differs or why it could not read, and the job fails.

It compares the commit, uncommitted changes in the dotfiles checkout, the files that are pending (not taken, or changed by hand) on one of the two only (a file the agent host does not have is ignored) or on both with different content, the five settings and those the dotfiles write, the seat list (`setting seat-models.json`), the agent programs that seats use (T3's own "ready"), whether Codex trusts our hooks (it skips one it does not trust), tool servers, skills, workflows, the checkouts of the shared projects and their GitHub address, and which logins are present. It also names a change that waits for a chat to end. It prints names, never a value. It cannot see whether a project is registered in T3 there.

- A commit that is behind counts after an hour. Until then, skills, tool servers and workflows do not count either.
- Versions of T3 and of the agent programs are in the line and never count.
- A path that is pending on both is named when its content differs or it exists on only one of them. Two different older versions are named too. Files whose source is a `modify_` script are left out of this, because programs write into them (T3's settings, Codex's config).
- What differs on purpose is the list `DIFFERENT_ON_PURPOSE` in the command, with a reason for each.

## Log and measures

Each run is one line in `~/.local/state/agent-ops/agent-host-sync.jsonl`. `follow`: `commit`, `outcome` (`followed`, `skipped`, `failed`), `reason`, `seconds`, `minutes_behind` (when it started), `waiting` and `codex`. `compare`: the line it printed; `not_told` says why a message could not be sent (`null`: it was sent).

    jq -c 'select(.action=="follow") | [.ts, .outcome, .reason, .minutes_behind, .waiting]' ~/.local/state/agent-ops/agent-host-sync.jsonl | tail

Change course when the agent host is more than 60 minutes behind on three days in a week.

## Switching it on

1. The agent host must run this version of `dotfiles-apply` and `dotfiles-update` (`--not-while-t3-updates`, and `--leave-pending` with `--whole-commit`), and must no longer install a pinned older T3.
2. Set `follow = true` in a pull request and merge it. Do not apply it here yet: `~/.codex/config.toml` exists there and was not written by chezmoi, so a run from here would end as `held`.
3. On the agent host, take that commit whole, by hand:
   - `dotfiles-apply --contains COMMIT --whole-commit --leave-pending ~/.t3/userdata/settings.json` ends as `held`: it takes the other files and leaves that one.
   - `dotfiles-update --no-pull --take-source ~/.codex/config.toml --keep-local ~/.t3/userdata/settings.json` takes it once and runs the setup scripts, which install Codex.

   T3's settings, with the Codex entry, wait for step 5, which looks for running chats first. A restart of the agent host after step 2 does all of step 3 by itself, and writes T3's settings too: its start takes the newest tested commit, and chezmoi does not ask about that file.
4. Bring what is pending on this computer to zero, or expect the comparison to name those files: the agent host holds another version of them.
5. Apply the commit here. That starts the first run.

## Switching it off

Set `follow = false`, merge and apply here. From then on nothing is sent, not even this change: the agent host takes it with its next restart or an apply by hand there. After that:

- Codex stays on the agent host and still works: the program, `~/.config/mise/conf.d/agent-host-codex.toml`, our files in `~/.codex` and T3's `codex` entry. The dotfiles do not update these any more. The program can still update itself, because that mise file asks for the newest release.
- `20_apply_harness_config.sh` goes on writing the tool servers in `~/.codex/config.toml` and the links in `~/.codex/skills`. It does so on every computer, with or without Codex.

To remove Codex there, take its entry out in T3's settings first (that ends its chats), then:

    mise uninstall --all codex
    rm ~/.config/mise/conf.d/agent-host-codex.toml ~/.codex/AGENTS.md ~/.codex/hooks.json ~/.codex/rules/agent-guard.rules

Tests: `tests/agent-host-sync`.

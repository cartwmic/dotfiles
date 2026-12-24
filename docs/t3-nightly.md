# The nightly update of T3 and the agent programs

`t3-nightly` brings new T3 releases and new versions of the agent programs (Claude, Codex, Antigravity, Cursor, Pi) to the listed machines, one machine at a time. It uses no model. One script does it, from one computer: `~/.local/share/agent-harness/t3-nightly/t3_nightly.py`, started by the systemd user timer `t3-nightly.timer` on the personal desktop.

## What one night does

1. **The first machine on the list goes first.** It gets a new release the night it finds it. Every other machine gets a version only when the first one ran it at the end of an earlier night and still runs it tonight. That night in between is the protection: after an update, going back costs the chats since the last copy.
2. **Before a machine:** every cluster volume whole, with a whole copy on a second machine, backed up in the last 24 hours; all cluster machines ready; no volume backup and no container build running. For this computer also: its nightly backup has ended and holds a good copy of T3's database. An agent at work is no reason to wait: T3 continues most chats it cut off.
3. **Before a new T3 also:** free room for twice the database, the `t3` command in T3's own form, no update under way. On this computer the database file must lie in fewer than 200,000 pieces; if it has more, `mac_backup.py join` runs first, once that command exists.
4. **The update** is the request of T3's own Update button, sent once. "Accepted" is no success. The job then looks every 15 seconds until the new version answers, T3's record says `committed`, no chat is missing and the `t3` command is the new one. After 30 minutes it reports and leaves T3 alone. Past updates took 4 to 15 minutes. Then `caller_limits.py --check-record` says whether the limits on scheduled jobs can still read the new database.
5. **The agent programs,** every night, also without a new T3. Where T3 can update a program, T3 is asked, once per installation. Where it cannot, `mise upgrade` runs. A program that agents are using is left for the next night.
6. **The comparison,** when `compare_command` is set: a command that compares this computer with the agent host (exit 0 equal, 1 different, 2 could not read). It runs once, at the end of every night. Empty: left out.

A machine that cannot be reached, or is not ready, is tried again at its next time and then skipped for the night. The first failure stops the night for every machine. A version that failed on a machine is never tried again on any, except when T3 refused it, because then nothing was changed. To allow it again, delete the `"bad"` or `"went_back"` entry with that version from the log.

The job never puts an old copy back and never ends an update that takes long.

## Switch it off

At once, until the next full `chezmoi apply`:

```sh
systemctl --user disable --now t3-nightly.timer
```

For good: `enabled: false` in the `t3-nightly` row of `schedule-approvals.yaml`, then an apply. The job reads the installed row at every start too, and does nothing while the row is off or has no approval date.

## Settings

`~/.config/agent-harness/t3-nightly.json` (source `dot_config/private_agent-harness/t3-nightly.json`):

| Key | Meaning |
| --- | --- |
| `channel` | `stable` (default) or `every`: every newest test build |
| `compare_command` | the last step, or empty |
| `machines` | in their order; the first one goes first |
| `on` | `false`: the machine is never contacted |
| `reach` | `here`, `pod` (over the hosts and the key of `kgate`, then `kubectl exec`) or `none` |
| `deploy` | the name of the pod's Deployment, when it is not the machine's name |
| `at` | the times it may start, UTC. The timer takes its times from here |

**To add a machine:** put a row at its place in the list. For a pod, the namespace is `name` and the container is `t3`. Bring it to a release by hand first, then set `on` to `true` and apply.

**The work computer** is the last row, with `reach` `none`. T3's link offers no update request, so there is no way to reach it yet, and nothing is sent to it.

## Where to look

- `~/.local/state/agent-ops/t3-nightly.jsonl`: one line per machine and night, with the versions before and after, `done`, `skipped` or `failed` and the reason, the minutes away, the chats before and after, the chats cut off and continued, and the programs. A line `sent` comes before each T3 request. If the job itself is ended after that line, the next start only looks.
- `journalctl --user -u t3-nightly`: also the waits between two times of one night.
- The Coordinator's thread gets one message after a failure, a program that failed, a difference in the comparison, or three skipped nights in a row. A success is only in the log.
- `~/.local/state/agent-ops/t3-nightly.lock`: held while the job works on a machine. A job that touches the same machines takes the same lock. The nightly job waits five minutes for it, then until its next time.

**When to change course:** a second version that went back by itself, or fewer than two in three cut-off chats continued.

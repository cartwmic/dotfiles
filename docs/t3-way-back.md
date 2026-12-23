# Updating T3 with a way back

T3's **Update button** copies the database, starts the new version on trial, and puts both back by itself if that fails. After a successful update it
deletes the copy, and an older version then refuses the changed database. `t3-way-back` keeps that copy, and the old version's program, until the next update.

Nobody has to start it: `t3-way-back.path` (a systemd user unit) sees that T3 begins an update and runs `t3-way-back keep`, outside T3. It also runs it at login, because T3 goes on with an update after a restart of the computer.

The command `t3 update` makes no copy and has no trial. After it there is nothing to go back to, so do not use it for an update.

## An update

1. `t3-way-back status`: in how many pieces does the live database lie? T3 copies it on the disk it lies on, and on btrfs the cost of that grows with the
   pieces. 4.4 million pieces stalled that disk for minutes. Join them first when there are more than a million (`btrfs filesystem defragment`, in parts;
   it rewrites the database, so ask the owner first).
2. Press Update in T3. What runs in T3 stops while it restarts.
3. `t3-way-back status` names the version that is kept.

## Going back

`t3-way-back back` says what it would do. `t3-way-back back --yes` does it, as a job of the system, so it also works from a terminal in T3:

- The version and the chats from before the update are back. Nothing is downloaded. It counts as done only when that version answers.
- Chats written after the update are no longer shown. They stay in `~/.t3/way-back/newer-<time>/statev2.sqlite`; nothing merges them back.
- If a step fails, or the old version does not answer within 5 minutes, today's database and version are put back. The kept copy stays.
- If the computer stops in the middle of it, T3 may start with the earlier chats, the later ones, or none, and the old version may no
  longer be reachable. No chat is lost: `t3-way-back back` names the folder with the later ones.
- Exit 2 means T3 is not running; the message names where both databases are.

## What it costs

The kept files are second names (hard links) of the ones T3 made, so keeping them copies nothing. They share their contents with the live database; the
space they hold grows to at most the size of the database. The next successful update replaces them. A `newer-<time>` folder is never deleted by the script.

## Measures

One line per run in `~/.local/state/agent-ops/t3-way-back.jsonl`: action, versions, seconds, result, and for `status` the pieces. For `keep` the seconds are
the length of the update, for `back` how long T3 was away. Stop updating and look for the cause when an update took more than 30 minutes, a chat is missing
after it, or another user of that disk reports a failure during it.

Switch it off: `systemctl --user disable --now t3-way-back.path`. To remove it, do that, revert the commit, and delete `~/.t3/way-back` by hand.

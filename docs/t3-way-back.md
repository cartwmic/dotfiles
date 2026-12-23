# Updating T3 with a way back

T3's **Update button** copies the database, starts the new version on trial, and puts both back by itself if that fails. After a successful update it
deletes the copy, and an older version then refuses the changed database. `t3-way-back` keeps that copy, and the old version's program, until the next update.

The command `t3 update` makes no copy and has no trial. After it there is nothing to go back to, so do not use it for an update.

## An update

1. `t3-way-back status`: in how many pieces does the live database lie? T3 copies it on the disk it lies on, and on btrfs the cost of that grows with the
   pieces. 4.4 million pieces stalled that disk for minutes. Join them first when there are more than a million (`btrfs filesystem defragment`, in parts).
2. `run-and-wake -- t3-way-back keep`, and wait for "Ready". It has to run outside T3, because the update restarts T3. What runs in T3 stops then.
3. Press Update in T3.
4. `keep` ends with "Kept: ...", or says why nothing was kept.

## Going back

`t3-way-back back` says what it would do. `run-and-wake -- t3-way-back back --yes` does it:

- The version and the chats from before the update are back. Nothing is downloaded.
- Chats written after the update are no longer shown. They stay in `~/.t3/way-back/newer-<time>/statev2.sqlite`; nothing merges them back.
- If a step fails, today's database and version are put back and T3 is started again. The kept copy stays.
- Exit 2 means T3 is not running and both databases are named in the message.

## What it costs

The kept files are second names (hard links) of the ones T3 made, so keeping them copies nothing. They share their contents with the live database; the
space they hold grows to at most the size of the database. The next successful update replaces them. A `newer-<time>` folder is never deleted by the script.

## Measures

One line per run in `~/.local/state/agent-ops/t3-way-back.jsonl` (action, versions, pieces, result). Stop updating and look for the cause when an update took
T3 away for more than 30 minutes, a chat is missing after it, or another user of that disk reports a failure during it.

Way back from this script: revert its commit. It has no service, timer or setting; `~/.t3/way-back` can then be deleted by hand.

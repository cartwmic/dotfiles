# plane-shared

On omarchy all agent sessions use one running copy of the Plane tools instead of starting one each. A private copy holds about 105 MB; the shared one held about 200 MB after 40 callers. Every other computer keeps a copy per session, or has no Plane tools at all, as before.

```sh
plane-shared status   # the setting, what each list says, the service, its memory and its outages in the last 7 days
plane-shared off      # every new session gets its own copy again; the service is stopped and removed; stays off at later applies
plane-shared on       # back to the shared copy
systemctl --user restart plane-shared   # after a new Plane key in 1Password; once more if 1Password or the network was away during it
```

After `off`, reopen the sessions that used the shared copy. Sessions with their own copy go on.

## How it works

- systemd holds the address `127.0.0.1:17713` (`plane-shared.socket`) and starts `plane-shared.service` at the first call. The service runs outside T3, so a T3 restart does not touch it.
- The service runs `plane-mcp`, the same start command a private copy uses. So the version, the place of the key and the start record have one home. The key is read from 1Password at each start, past the 12-hour store, and lives only in the service.
- Both kinds of copy start through `~/.local/share/plane-mcp/done_rule.py`. It refuses a write that would finish or cancel an item and names the command that does: `plane-item transition <ITEM> --state Done --owner-has "..."` or `--state Cancelled --goes-on <ITEM>`. It is ours, so check it (`tests/plane-shared/test_done_rule.py`) when you raise the version of the Plane program.
- While a start fails (1Password not readable, or Plane refuses the key), systemd tries again after 2 seconds, rising to 10, for as long as it takes. Calls wait meanwhile. A restart while 1Password or the network is away takes the stored key. If that is the old key and Plane still accepts it, or cannot be asked, the service runs with it: restart it once more when both are back.
- **Who gets in.** For each request the service looks up which account the caller's connection belongs to. It believes no header that names another address. A caller that does not come from 127.0.0.1, another account, a caller it cannot find, a web page and a foreign host name get a 403.
- **Turning it on.** `run_after_95_plane_shared.sh` runs at the end of every full apply, and of a `dotfiles-apply` of named paths when a file of the shared copy is among them. It starts the service, waits until it lists its tools, and only then changes the six lists new sessions read. Without an answer in 90 seconds every session keeps its own copy, the apply goes on, and the next full one tries again. `off` goes the other way round: lists first, then the service. When systemd does not answer, `off` says so and exits 1; a later `off` or full apply removes the service.
- **The choice** is the word in `~/.config/agent-harness/plane-shared`. chezmoi reads it, so later applies write the right list at once.

## What gets worse

A broken private copy hurts one session; a broken shared copy takes Plane from all of them until it is back. While it cannot start, a Codex or Antigravity session that begins has no Plane until it is reopened. `plane-shared off` gives new sessions their own copy, also then.

The Plane program runs with its own output turned off once it serves, because it writes the content of failed calls. An error still goes to the session that made the call.

## What to watch

- `~/.local/state/agent-harness/plane-shared.jsonl`: each start, failed start, stop, refused caller and switch, with the time. Never what was sent, never the key.
- The watchdog's scan log (`workflows.jsonl`, rows with the action `plane-copies`): the number of private copies and the memory of the shared one, once a scan.
- Change course when an agent's Plane call was lost because the server was down (an outage that only makes calls wait and retry costs nothing lasting), or when its memory takes the computer below what a review needs to start. A look costs a lead a few minutes; a lost board write is work the owner may have to ask for again. A lost call shows in the session that made it, as the error it got (above); these logs show only that the server was down.

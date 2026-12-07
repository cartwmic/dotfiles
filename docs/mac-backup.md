# Backup to the NAS (rustic)

A daily rustic backup of the personal machine's own state to the NAS, so a dead disk costs nothing that git, 1Password or chezmoi cannot give back.
It uses the same rustic release as the offsite S3 backup and the scripts the cluster jobs use, but it is a separate repository and does not go to S3.

The code backs up a MacBook and the same laptop running Linux (the Omarchy box). Both write to one repository, each under its own rustic host name
(`macbook`, `omarchy`). Each host's `forget` passes `--filter-host`, so it applies the retention policy to its own snapshots only.

**What chezmoi deploys: personal profile, Linux, outside container mode, and only when `macBackup.enabled` is `true`** (see "Local data keys"). Every other
profile, container mode, and a personal machine without the key deploy none of it. A Mac is not deployed from this repo (see "macOS: not deployed from here").

| | |
|---|---|
| Repository | `<nasRoot>` on the NAS, over SFTP as user `<nasUser>` at `<nasHost>`. A dataset of its own, not in the S3 sweep and not NFS-exported. |
| Code | `~/.local/share/mac-backup/` (source: `dot_local/share/mac-backup/`). State and log: `~/.local/state/mac-backup/`. |
| Password | The 1Password item `<opItem>`, field `repository_password`. Read at run time by `op-sa.sh` with the service-account token; never written to disk. |
| NAS key | `~/.ssh/mac-backup` (ed25519, no passphrase, one per machine). Not in chezmoi: put it there by hand. The load script stops with an error if it is missing. |
| Schedule | systemd user timer `mac-backup.timer`: hourly, and 2 minutes after boot. It backs up only if today's 03:00 run has not succeeded. |
| Restore check | `mac-backup-restore-check.timer`: 04:00 on the 1st of each month. |
| Retention | 7 daily, 12 monthly, 3 yearly, per group. |

## Local data keys

This host's values live in `~/.config/chezmoi/chezmoi.yaml`, under the top-level `data:` mapping (a root-level `macBackup:` is ignored by templates), never in this
repo. For a toml config use `[data.macBackup]`.

```yaml
data:
  macBackup:
    enabled: true            # default false; `true` only on personal + Linux + not container mode, else the render fails
    nasHost: <nasHost>       # the NAS address; rustic.toml, ssh_config, settings.json
    nasUser: <nasUser>       # the NAS login; rustic.toml, ssh_config, settings.json
    opItem: op://<vault>/<item>   # the 1Password item holding repository_password; settings.json
    ntfyUrl: <ntfy topic URL>     # where failures are posted too; settings.json
    nasRoot: <storage path on the NAS>   # the repository folder; rustic.toml only (mac_backup.py never reads it)
    darwin:                  # optional, read only when MB_OS=Darwin (a Mac)
      gitMain: <main git folder>
      gitRoots: [<extra git roots>]      # the extra roots only: never repeat gitMain
```

Each key is required when `enabled` is `true`; a missing one fails the render and names it. Four of them reach `~/.local/share/mac-backup/settings.json`, the file
`mac_backup.py` reads (`nasHost`, `nasUser`, `opItem`, `ntfyUrl`, plus `darwin` when present). `nasRoot` is used only by the rendered `rustic.toml`.
`mac_backup.py` takes each value from the environment first (`MB_NAS_HOST`, `MB_NAS_USER`, `MB_OP_ITEM`, `MB_NTFY_URL`; on a Mac `MB_GIT_MAIN` and
`MB_GIT_ROOTS`, `:`-separated), then `settings.json`, and stops naming the missing key otherwise. The Darwin git list is `[gitMain] + gitRoots` followed by four roots under the
home folder that stay in the code. The Linux git roots are `~/git`, `~/t3-worktrees` and `~/.local/share/chezmoi*`.

What chezmoi lays down (14 entries): the folder `~/.local/share/mac-backup` with `mac_backup.py`, `op-sa.sh`, `run-step`, `sample-select.sh`, `sqlite-backup.py`,
`rustic.toml`, `ssh_config` and `settings.json`; the four units `~/.config/systemd/user/mac-backup{,-restore-check}.{service,timer}`; and the load script
`95_mac_backup_systemd.sh` (daemon-reload, enable and restart both timers, check they are active; a host with no systemd user manager gets a notice and a clean exit).

## What is backed up

Two snapshot groups, tagged `state` and `git`, with host `macbook` (macOS) or `omarchy` (Linux). The paths are home-relative; the rendered `rustic.toml` fills in the home folder.

`state` (policy: `rustic.toml.tmpl`):
- `~/.local/share/coordinator` (minus live SQLite files and `backups/`), `~/.local/share/coordinator-workspace`, `~/.local/share/board`, `~/.local/share/agent-traces`
- `~/.pi/agent/{sessions,missions,state}`, `~/.claude/projects`, `~/.codex/sessions`
- `~/.t3/userdata/{attachments,secrets}`
- `~/.local/state/{kgate,run-and-wake}`: the cluster gates' job logs and result folders
- `~/.local/state/mac-backup/sqlite`: consistent copies of the live SQLite files (below)
- Linux only, marked `# linux-only` in the profile: `~/.local/share/retro`, `~/.t3/.mac-backup/sqlite`, and two scratch run folders outside git. A marked folder that is not on the
  disk is left out of that run's snapshot and logged as a `skip-source` line; it does not fail the run (rustic 0.11 fails the whole snapshot on a missing source, which is why
  `mac_backup.py` filters the profile itself, `state_profile()`). Any other missing source still fails the run.

SQLite files are not read in place. Before each run `sqlite-backup.py` (the cluster's script) copies them with SQLite's online backup API and checks them; on btrfs
`mac_backup.py` makes the copy as a reflink out of a read-only snapshot instead (a full copy of the T3 database once pushed the root disk under the kubelet's eviction line).

`git` (roots in `mac_backup.py`, `GIT_ROOTS`): every worktree under the roots, with `--git-ignore`: tracked and untracked files and the `.git`, not what `.gitignore` excludes.
That protects unpushed branches and uncommitted work. rustic de-duplicates, so many worktrees cost little. A named root that is missing makes the whole git snapshot fail, loudly,
until it is removed from the list.

Not backed up: scratch checkouts (`~/tmp-home`) except those listed by name, session recaps, caches, `~/.local/state` run state other than `kgate` and `run-and-wake`, anything
git remotes, 1Password or chezmoi hold.

## When the NAS is down

A run that finds no NAS fails loudly and recovers on its own:
- the run exits 1 and logs `failed reason=nas-unreachable`;
- a desktop notification (`notify-send`) and an ntfy post (best effort) say so once, then once a day while it keeps failing;
- the hourly tick keeps trying; the first tick after the NAS is back runs the backup, clears the failure and sends "recovered".

`mac_backup.py status` exits 1 if the last success is older than 36 hours.

## Commands

```sh
M=~/.local/share/mac-backup/mac_backup.py
python3 $M status
python3 $M run --force                           # back up now
python3 $M restore-check                         # sample restore, compared with the live files
python3 $M restore ~/.local/share/board/README.md /tmp/restored      # one file or folder (this host's latest snapshot)
MB_HOST=macbook python3 $M restore <path on the other host> /tmp/restored   # the other host's snapshot
tail -f ~/.local/state/mac-backup/log.jsonl      # one JSON line per step, one run id per run
journalctl --user -u mac-backup                  # the service log
```

`restore` puts the file under `DEST` with its full path. It and `restore-check` look only at this host's snapshots; `MB_HOST` names another host's. A restored SQLite copy is
`~/.local/state/mac-backup/sqlite/<name>/<file>-<UTC time>.sqlite`: restore it, then copy it over the live path with the app stopped.

## Switch-on, measures, way back

Opt-in, so it is switched on after the merge on the one host that has the values. On that host:

1. Back up what is there: `cp -a ~/.local/share/mac-backup ~/.local/share/mac-backup.pre-agent67`.
2. Add `macBackup:` (with `enabled: true` and the keys above) under the top-level `data:` mapping of `~/.config/chezmoi/chezmoi.yaml`.
3. `dotfiles-apply --dry-run --contains <merge-sha> <paths>`, then the same command without `--dry-run`. The paths: `~/.local/share/mac-backup`, the four
   `~/.config/systemd/user/mac-backup*` units, `~/.config/agent-harness/schedule-approvals.yaml`, and the load script `95_mac_backup_systemd.sh`. It shows `chezmoi diff` before
   it applies and stops if anything unnamed is pending. A bare `chezmoi apply` is not used.

The files chezmoi writes are the live scripts and units byte for byte, except `mac_backup.py` (the settings loader, the Darwin git list, the NAS login in the ssh-master pattern),
`sample-select.sh` (no default roots: the caller always passes them) and the new `settings.json`.

Measures (in `~/.local/state/mac-backup/log.jsonl`, `state.json` and the journal):
- M1, right after the apply: `mac_backup.py status` exits 0 (so `settings.json` loads).
- M2: the next hourly tick exits 0 in the journal (it may do nothing: the day's backup is done after 03:00).
- M3: the next daily backup logs success in `log.jsonl`, and `status` shows an age under 36 hours.

Change course if M1 is non-zero, any tick exits non-zero, M3 is missing or the age is over 36 hours, or the stack shows drift after the apply.

Way back, one command (the old scripts ignore `settings.json` and the units are byte-identical, so nothing else needs restoring; it stops before deleting anything if the backup is missing):

```sh
test -d ~/.local/share/mac-backup.pre-agent67 && yq -i '.data.macBackup.enabled = false' ~/.config/chezmoi/chezmoi.yaml && rm -rf ~/.local/share/mac-backup && mv ~/.local/share/mac-backup.pre-agent67 ~/.local/share/mac-backup
```

No apply is needed afterwards: with the key false chezmoi ignores the stack. For a toml config set `enabled = false` under `[data.macBackup]` by hand.
Check with `mac_backup.py status` and `chezmoi execute-template '{{ dig "macBackup" "enabled" "unset" . }}'` (prints `false`).
To stop the backup itself: `systemctl --user disable --now mac-backup.timer mac-backup-restore-check.timer`.

## macOS: not deployed from here

chezmoi deploys this stack on the personal Linux host only. The two launchd templates in `docs/mac-backup/` (`com.cartwmic.mac-backup.plist.in`,
`com.cartwmic.mac-backup-restore-check.plist.in`) are kept as a reference and set only `PATH`. A Mac install is by hand and untested from this repo:
- copy the scripts to `~/.local/share/mac-backup/` and write `settings.json` beside `mac_backup.py` with `nasHost`, `nasUser`, `opItem`, `ntfyUrl`, plus
  `"darwin": {"gitMain": ..., "gitRoots": [...]}` (the extra roots only); or add `MB_*` entries by hand to the plist's `EnvironmentVariables`;
- write the Mac's own `rustic.toml` (it holds the storage path) and `ssh_config`;
- fill in `@HOME@` in the plists and load them with `launchctl`.

## Tests

`python3 -m unittest discover -s tests/mac-backup`: the profile surface (14 entries only on personal Linux with the key; none elsewhere; modes; the load script), a
no-internal-values check over the committed files, the settings loader (file, environment, missing key, the Darwin git list, the ssh-master reaper), a Python 3.9
syntax guard (the script header promises macOS system python), and runs of `sqlite-backup.py` and `sample-select.sh` on scratch data.

## Not brought over

`install.sh` (chezmoi and the load script replace it), the rustic download and its pin (rustic still comes from the homelab repo: a gap), the old runner test
(`test_mac_backup.py`, which tests an older copy of the script), the old rustic and ssh `.in` templates (replaced by `rustic.toml.tmpl` and `ssh_config.tmpl`), the TrueNAS and
key-distribution scripts of the homelab repo, and any Mac deploy.

## Design notes

- Reused unchanged from the cluster jobs: `run-step`, `op-sa.sh`, `sqlite-backup.py`. `sample-select.sh` is the cluster's with its default roots removed.
- One repository, two hosts: the Mac and the Omarchy box are the same laptop and the same data, so one repository de-duplicates across them and there is one password item.
  A separate host name keeps the snapshot groups apart, and `forget --filter-host` keeps each host's retention to its own groups. (A `filter-host` entry under `[forget]` is
  accepted by rustic 0.11 but has no effect, and a `[snapshot-filter]` section would hide the other host from `restore` too, so the flag is passed on the command line.)
- A lost repository password means a lost backup: it lives only in that 1Password item.

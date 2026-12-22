# The PATH mise builds, for a person's terminal and for an agent harness

Two kinds of zsh get two kinds of mise PATH. `private_dot_zshrc.tmpl` tells them apart by `$ZSH_EXECUTION_STRING`, which zsh sets only when a command string was given (`zsh -c`, `-lc`, `-ic`, `-ilc`).

| Shell | `$ZSH_EXECUTION_STRING` | mise | PATH holds | Why |
|---|---|---|---|---|
| A person's terminal (`zsh -i`, a login shell with no command) | empty | `mise activate zsh` (full) | each tool's versioned install folder, refreshed at every prompt | per-directory tool versions and `[env]` follow `cd`; a new pin shows at the next prompt |
| A command run through zsh (`zsh -ic CMD`) | set | `mise activate zsh --shims` | the shims folder only | nothing refreshes the PATH of such a shell, and a program may keep it |

## Why the second form exists

The agent harness (T3 Code) reads PATH once, at start, by running the login shell as `zsh -ilc <print PATH and __MISE_DIFF>` with no terminal, and gives that PATH to every session and child it opens. Under full activation that PATH names `installs/<tool>/<version>`. After a pin bump the kept PATH still names the old version, so agents ran the old `loop-engine`, `policy-document` and `bookends-check` until the harness restarted. A shim finds the pinned version when it runs, so a PATH that holds the shims folder stays right across pin bumps.

Full activation also put every tool's real folder ahead of `~/.zshenv`'s `op` shim, so the guard shim never ran in those sessions. In the command form `private_dot_zshrc.tmpl` puts the op shim and the gh wrapper first again, as `~/.zshenv` and `~/.zprofile` do. In a person's terminal `dot_config/mise/conf.d/op-shim.toml` does it (`_.path`, as `~/.config/mise/conf.d/gh-wrapper.toml` does for the wrapper), so an agent started from a terminal inherits the guard first too.

On personal desktops with `agentKit.enabled`, chezmoi generates `~/.config/mise/conf.d/00-personal.toml` from the shared pins and tasks. It removes the kit provider from the mise PATH list. Bash, zsh and direct mise calls all read this configuration and the remaining drop-ins. Work desktops keep the literal `~/.config/mise/config.toml` and skip both migration hooks. The pod gets its lean configuration. Loop Engine bumps update only the file the host manages.

Turning the kit off on a personal desktop is not currently possible. Every `chezmoi apply`, `diff` and `status` stops with `agentEvents.engine is ts but agentKit.enabled is false`, because the agent-events collector needs the kit. The root `.chezmoiignore` makes that check, so naming only some files does not avoid it. The mise files do have a kit-off branch, which keeps the literal `config.toml` and skips both hooks, but no apply can reach it today. If that stop is ever lifted, turning the kit off and applying brings the old `config.toml` back. Turning it on again does not retire that file, because hook 66 runs once. Run `python3 scripts/mise-migrate.py retire-shared-mise-config` by hand then.

A `config.toml.tmpl` would keep the destination but remove the literal source. The release allowlist (`ci-main-status:407`), PR matcher (`pr_plane_key.py:55`) and combined bump check (`agent_kit_bump.py:63`) all name that source. The importer (`import_release_skills.py:61`), bump tool (`loop_engine_bump.py:66`) and release check (`check-release-pins.py:40`) need its TOML for edits or comparisons. The `conf.d/00-personal.toml` approach keeps those six references intact. Only the deployment step asks `chezmoi managed` which pin file to update.

On upgrade, chezmoi backs up the old desktop `config.toml` once the drop-in matches a fresh render of the configuration. It accepts only an exact match to a committed version of that file in the checkout's Git history. The pins and template behind that render must be committed too. An unrecognized file, or a drop-in that matches uncommitted edits, stops the upgrade for inspection. With the kit enabled, the second hook backs up `shims/workflows` only when it links to mise and no installed tool version supplies that command. Both commands refuse, and log why, unless this host's chezmoi settings are for a personal desktop with `agentKit.enabled`. That holds when they are run by hand too. Restore has no such check, so rollback never depends on the kit setting.

Both hooks record each attempt under `$XDG_STATE_HOME/agent-harness` (default `~/.local/state/agent-harness`) in `retire-shared-mise-config.jsonl` and `retire-workflows-shim.jsonl`. Before the first rename, the helper flushes a `pending` record to disk with the paths, timestamped backups under `backups/mise/` and file digests or symlink targets. It then records `removed`, `restored` or the cause of a failure. The hooks and restore command share a lock. Each move is one rename that fails if the destination exists, so a file created at the last moment is kept and the move is refused. If the disk or system has no such rename, the move is refused too, never done in a way that could overwrite. If a chezmoi, mise or git command fails, the log gives its name, its exit status, what it was for, and the settings file and line it blames. If its message names no settings file the script knows, the log says that instead. It never holds the message, which can quote a setting that holds a secret. Run the command by hand to see it. `chezmoi status` shows an error in the chezmoi settings. The source and backup must be on the same filesystem, or the move fails with nothing changed.

To roll back, run `python3 scripts/mise-migrate.py restore` from this checkout before reverting. The helper uses the most recent move recorded for each path. If an attempt was cut off before it logged a result, restore compares the recorded digest or link with the backup and the original path. It returns a file that had moved, leaves one that had not, and otherwise stops and names the backup. The result lists the attempt's ID under `cut_off`. A half-written log line counts as no result: restore skips it with a warning, and the next record starts on its own line. It backs up `conf.d/00-personal.toml` only when restoring the old config and only if its contents are the ones recorded at the upgrade, or match a fresh render of committed pins and template from this checkout. A managed pin update is fine. Local edits stop the restore for inspection, even when the checkout holds the same uncommitted edit. A missing backup stops the whole restore unless the journal shows that exact backup was restored. For a restore that was cut off, the original file must also be back in place. If another program creates `config.toml` after restore has checked, that file is kept, but `00-personal.toml` may already be in its backup. Move the new file aside and run restore again to finish. The helper refuses to overwrite either restored destination or restore a backup whose file type, digest or symlink target changed. Check `restore-mise.jsonl` in the same state folder for the result.

Rollback leaves chezmoi’s state intact. To run the migration again on the same revision, the owner must clear the run-once entries for hooks 66 and 67 that already ran. Chezmoi may also prompt about the missing drop-in.

On personal desktops, zsh moves the kit directory behind `~/.local/bin`. Bare `change` runs the intent CLI. Saved runs can still call the kit's `bin/change` directly. The `~/.local/bin/workflows` link points to the kit wrapper.

**Restart the harness after upgrading if it inherited a kit-first PATH.** Bash and other children inherit the order their parent saved. Removing the mise entry leaves that order alone. Restarting the harness captures the corrected login-shell PATH.

## What it costs and what it changes

- A call through a shim starts `mise` first. Measured on the agent host over several runs of 30 calls each, the same version run both ways: `bookends-check --version` took 2 to 7 ms from its install folder and 40 to 70 ms through its shim; `node -e 0` took 65 to 80 ms and 95 to 145 ms. A shim adds roughly 30 to 70 ms a call, and the figures move with the load on the host, so a single run will not repeat these numbers exactly.
- `command -v tool` names the shim, not the install file. `mise which tool` still names the install file.
- A shim applies the `[env]` of the config for the tool it runs, so tool-specific variables reach that tool. A command-string shell itself no longer exports mise's `[env]` variables or defines the `mise` shell function (the `mise` program is still on PATH); a program mise does not manage no longer sees a project's `[env]`.
- A harness started from a person's terminal inherits that terminal's full-activation PATH, which has install folders behind the shims; the shims still come first, so the right version runs, but the install folders stay in the kept PATH until the harness restarts.
- A new global install of an npm, pip or cargo program is not shimmed until `mise reshim`.
- A change to the pin reaches a kept PATH at the next call. A change to the harness's own PATH (the harness reads it once) needs the harness restarted once, after this file's change first applies.

## Way back

Delete the `if [[ -n $ZSH_EXECUTION_STRING ]]` branch in `private_dot_zshrc.tmpl` (keep the `else` line), apply, restart the harness.

## Test

`tests/mise/test_agent_shell_path.py`: fresh `zsh -ilc` and `zsh -i` processes with the repository's own zsh files and real mise, with fake installed tools. It fails without the change in three places: the snapshot names an install folder, the op shim is not first, and a snapshot taken before a pin bump runs the old version after it.

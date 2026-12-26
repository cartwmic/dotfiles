# public-text-check: no private detail in new public text

`public-text-check` reads text that is about to become public in a public repository (a pull request or issue title and description, a comment or review, the messages of the commits a squash merge will put on main) and refuses it when it carries a private detail. It names the class and the line of each hit. It never prints the text that matched, so the refusal can be pasted anywhere.

## Where it runs

| Door | What it checks | File |
|---|---|---|
| `pr-open` create | title, description, messages of the branch's commits, before the push | `dot_local/bin/executable_pr-open.tmpl` |
| `pr-open --edit` | title (when given) and the description about to be patched | same |
| `issue-open` (also `--dry-run`) | title and description as posted | `dot_local/bin/executable_issue-open.tmpl` |
| `pr-body-check REPO PR` (the merge form) | the description, title and commit messages of the PR as it stands | `dot_local/bin/executable_pr-body-check.tmpl` |
| Bash hook (work computer only): `gh pr comment`, `gh issue comment`, `gh pr review` with a body | comment text must be checked earlier in the same `&&` list, and the post must run on the check's success (not after `!`, `||`, `;`, `&` or a pipe) | `dot_local/share/agent-harness/hooks/bash_rules.py` (`public_comment_rule`) |
| the `gh` wrapper (personal profile, the agent host too): `gh pr comment`, `gh issue comment`, `gh pr review`, `gh pr/issue close|reopen` with `--comment`, and `gh api` comment, reply, edit, review, commit-comment and discussion-comment posts (REST and GraphQL) | the text (including inline review comments) snapshotted and checked at the moment of posting, when an agent posts it | `scripts/gh-wrapper-lib/gh_comment_check.py`, [gh-wrapper.md](./gh-wrapper.md#the-agent-written-header-gh_commentpy) |
| T3's own pull request and issue tools (personal profile) | title, body and review comments, by a hook before the call is sent | `dot_local/share/agent-harness/hooks/t3_text_gate.py` |

Not covered: the direct forms the hook still accepts for a pull request, `pr-body-check --body-file F [--title T] && gh pr create|edit ...`, `pr-body-check --title T && gh pr edit N --title T` and a `gh api` PATCH of a title (`pr-open` is the checked path, and it needs a body file, so a title-only rename has no checked path; the merge form reads the title afterwards); `gh issue edit`, on the work profile `gh api` comment posts and the note of a close or a reopening, `gh pr merge --body/--subject`, bodies on stdin, and a `git commit` made after the last `pr-open` and before the merge form (the merge form reads the commits again). The old text in `main` is not rewritten.

## T3's own tools

T3's server posts these texts itself, so no command on this machine sees them. A hook in Claude Code, Codex, Cursor, Antigravity and Pi reads the call first: `pull_request_create`, `pull_request_update`, `pull_request_respond`, `pull_request_review`, `create_issue` and `comment_on_issue`. Every other tool call is left alone, and so is a call to one of these that carries no text. A hit is refused with the field, the line in it and the class.

The repository is the one the call names, in an argument that tool really has (`pull_request_create` has none), else the git remote of the working folder. When it cannot be told, the text is checked as public. If the check breaks, is missing or takes over 25 seconds, a call that carries text is refused and the message says what broke. A hook that has not answered after 40 seconds refuses the call too and writes one row with rule `timed-out`; the apps wait 60 seconds. If the hook file itself is missing, a call that names another server still passes. Cursor's direct calls (`MCP:create_issue`) name no server, so there another server's tool of the same name is checked, and refused when the check cannot run. With the hook file missing, Cursor can also refuse an unrelated MCP call whose text mentions one of these tools, and Antigravity one whose text quotes such a call as JSON: the stand-in is plain shell and cannot read JSON.

Off switch: start the harness with `T3_TEXT_LEAK_OFF="reason"`. Each call it lets through is logged. `PUBLIC_TEXT_SKIP` has no effect here. For a false hit, the refusal gives the command that posts the text and logs the skip:

| T3 call | Command, after `PUBLIC_TEXT_SKIP="reason"` |
|---|---|
| `pull_request_create` | `pr-open --repo R --title T --body-file F` |
| `pull_request_update` | `pr-open --edit N --repo R --title T --body-file F` |
| `create_issue` | `issue-open --repo R --title T --body-file F` |
| `pull_request_respond`, `pull_request_review`, `comment_on_issue` | `gh pr comment N --repo R --body-file F` (`gh issue comment` for an issue) |

A reply in a review thread and a line comment go out as a plain comment, with the file and line on a line of their own above the text, which stays as it was; the rest of the call is sent again without the text. The command can ask for more in the text, such as a `Plane:` line for a pull request or the agent-written header for a comment; the refusal says to add it and run the command again. A private pull request, the title or body of a closed or merged one, and anything not on GitHub have no logged way: the refusal says so, and the text has to be reworded.

Log: one row per call in `~/.local/state/agent-harness/guard.jsonl` with rule `t3-text-leak`, action `allow`, `refuse`, `error` or `override` (the off switch), and how long it took. A call refused because it could not be read, or because the hook did not run (reason `did not run`), is one row with rule `t3-text-gate` and action `error`; when the hook did not run in Claude Code, Codex, Cursor or Antigravity, that row cannot name the tool or the folder. These rows hold the refusals, right or wrong, unless the log cannot be written: that never changes the answer. The false ones are counted in the log of `public-text-check` itself (Measure, below): the agent posts the text with the command in the refusal, and that row says `skipped`. Count a second try of the same text once. A false refusal costs the agent a retry, with that command or with reworded text; a missed leak is public and cannot be taken back. So fix the pattern behind each false refusal. No count of them is a reason to switch the check off. A refusal that names a way through is followed. Only a refusal with no way at all, not even by rewording an ordinary text, goes to the Coordinator; the agent does not switch the check off itself.

The same hook also checks that a comment starts with the agent-written header ([gh-wrapper.md](./gh-wrapper.md#the-same-rule-for-t3s-own-comment-tools)). To add another check of the same text, write `hooks/t3_text_NAME.py` and add NAME, with its tools and its log, to `CHECKS` in `t3_text_gate.py`, whose header has the contract.

Not covered: the messages of the commits that `pull_request_create` pushes; T3's feedback tool; a call made by T3 itself or from its own screens.

### Way back

To stop only this check, take the `leak` line out of `CHECKS` in `hooks/t3_text_gate.py` and apply. The hook still runs and still refuses a call it cannot read, and the `key or token` class stays on at the other doors.

To take all of it back, revert the pull request that added it and run `dotfiles-update` on each personal machine. That stops this check there and takes the key class out of the other doors. What stays is harmless: the hook's registration, three files, and one start of the script for each call to these tools. The script sees the older `vouch_adapter.py` beside it and lets every call go.

#### To remove the leftovers too

Optional, after the revert. A person pastes these commands to clear the settings files.

1. Save the four settings files. For an exact return, do this before the check is first installed.

```sh
(umask 077; tar -C ~ -cf ~/t3-text-copy.tar .claude/settings.json .codex/hooks.json .codex/config.toml .cursor/hooks.json)
```

2. Take this hook's entries out, with its Codex trust entry. The one for Antigravity goes with the revert. Every other change to the settings files stays.

```sh
n=$(jq '[.hooks.PreToolUse[] | tojson | contains("hooks/t3_text_gate.py")] | index(true)' ~/.codex/hooks.json)
perl -0pi -e "s/\n\[hooks\.state\.\"[^\"\n]*hooks\.json:pre_tool_use:${n}:0\"\]\ntrusted_hash = .*\n//" ~/.codex/config.toml
for f in ~/.claude/settings.json ~/.codex/hooks.json ~/.cursor/hooks.json; do
  jq 'del(.hooks[][] | (., .hooks[]?) | select(.command? // "" | contains("hooks/t3_text_gate.py"))) | del(.hooks[][] | select(.hooks == []))' "$f" > "$f.new" && cat "$f.new" > "$f"
  rm "$f.new"
done
```

3. Delete its files, but only when no settings file names the hook any more: an entry that points to a missing file refuses every call with text.

```sh
grep -l 'hooks/t3_text_gate.py' ~/.claude/settings.json ~/.codex/hooks.json ~/.cursor/hooks.json
if [ $? -eq 1 ]; then
  rm -r ~/.pi/agent/extensions/t3-text-gate ~/.local/share/agent-harness/hooks/t3_text_gate.py ~/.local/share/agent-harness/hooks/t3_text_leak.py ~/.local/share/agent-harness/hooks/t3_text_header.py
else
  echo "Nothing deleted. Do step 2 again, then this step."
fi
```

4. Restart open agent sessions: they may still hold the old hook, and with its files gone it refuses every call with text. If you added a Codex hook after this one, trust it again with `/hooks` in Codex, because its position changed.

If step 2 goes wrong, put the whole copy back and go on with step 3. This loses every change made to the four files since the copy.

```sh
tar -C ~ -xpf ~/t3-text-copy.tar
```

## The classes

One table: `dot_local/share/agent-harness/public-text-classes.json.tmpl`, installed at `~/.local/share/agent-harness/public-text-classes.json` (`PUBLIC_TEXT_CLASSES_FILE` names another). Key `classes`; each row has `name`, `pattern` and optionally `surfaces` (`title`, `body`, `commit`; none means all three). Every pattern is in the subset that JavaScript (flags `iu`) and Python share, runs on one line at a time, and a test compiles each one in node. A comment is read with the rules of a body. The classes go beyond a plain list of paths: `runner log line` (a `kgate` log line in a body) is there because such lines carry pod names, and they are not meant to be public. `key or token` (personal profile only) knows the shapes of GitHub, AWS, Anthropic, OpenAI, Slack, Google, GitLab and 1Password service tokens and of private key blocks, each with a length. Matching ignores case, except for an AWS key id, which is always capitals: its part of the pattern is in `(?-i:...)`, which Python and node 23 or later read alike. No AWS key id is missed, but a 20-character word all in capitals that starts with ASIA or AKIA is refused. The other shapes with a random part, except the 1Password one, need a digit in it, or long words would look like a key (three for `sk-ant-`, `sk-proj-` and the like, and for `xapp-`). A real key with too few passes: about 3 in 100 of the shortest GitLab tokens, and under 1 in 100 of every other kind at its usual length.

What a class lets pass on purpose: a placeholder user name in a home path (alice, bob, you, user, username, example, me, name); in the email class `git@`, an `@address` placeholder, `@example.`, `@users.noreply.github.com` and `@anthropic.com` (the attribution lines), and on the personal profile the whole standard commit line `Co-authored-by: Codex <noreply@openai.com>` (the same address anywhere else is refused); in the runner-log class `user@address`.

Terms that are themselves private (the owner's name, a private repository's name, a host prefix) are not in the repository. They are lines in `~/.config/public-text-check/terms` (`PUBLIC_TEXT_TERMS_FILE` names another): one literal term per line, case-insensitive, `#` for comments, optionally `CLASS NAME<TAB>TERM`. On a personal desktop an apply writes that file from the list `publicTextTerms` in the machine's own `~/.config/chezmoi/chezmoi.yaml`: edit the list there, not the file ([profiles.md](./profiles.md)). On the agent host `PUBLIC_TEXT_TERMS_FILE` names the list. When that file is missing the check says so in one line on stderr (names cannot be checked here) and the shape patterns still run.

## Scope

A private repository is not checked. A public one is, and so is one whose visibility cannot be read (`gh api` fails): it fails closed. `public-text-check --repo R --visibility` prints `private`, `public` or `unknown`; the hook asks it.

## A false hit

`PUBLIC_TEXT_SKIP="reason" public-text-check ...` passes a refusal, only when there were hits, and the record says `skipped` with the reason. The record never holds the text. On the personal profile a version after an @, two or three numbers as in `go@1.23`, is no hit.

## Measure

Every run appends a line to `${XDG_STATE_HOME:-~/.local/state}/public-text-check/log.jsonl`: `utc, caller, repo, outcome (pass|refused|skipped|not-checked|failed), exit, surfaces, classes (hit counts), local_terms, skip_reason, duration_s`. The count of `skipped` lines is the count of false hits passed. Each skip is a false hit to fix in its pattern, as above; when several skips share one class, fix that class as a whole.

To see the false-hit rate on a sample of recent merged descriptions: `scripts/public-text-sample.py OWNER/REPO [N]` runs the check over the N (default 50) merged pull requests that `gh pr list --state merged --limit N` returns, and prints, for each refused one, the class and line of each hit. A person then reads the refused ones: a real private detail is a catch, anything else is a false hit.

## Way back

Revert the commit that added it. The doors refuse when the command is not on PATH, so the revert removes the calls and the command in one step; the table and the hook rule go with it. The check of T3's own tools leaves harmless files behind: "Way back" in its section above.

Exit status: 0 pass, not checked or skipped; 1 refused; 2 could not check (bad table, terms or gh failure): nothing passes then.

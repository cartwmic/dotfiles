"""Thirteen refusals for an agent's shell command, run by refuse_pattern_kill.py after its pkill check, and the door rule that tells a playbook rule. Each names the fix.

  sleep-poll  (both profiles)  a `while` or `until` loop whose body runs `sleep`: use `run-and-wake -- <cmd>`. Not refused: anything under
              `run-and-wake`, `for` loops, `while read` loops (they walk items), a lone sleep. Skipped for Claude's Monitor tool.
  heredoc     (both profiles)  an unquoted heredoc delimiter with an unescaped backtick in the body: quote it (`<<'EOF'`). Any command,
              also inside `$( )`.
  kube        (personal only)  kubectl, helm, k9s, kubectx on a context other than the homelab's: a context flag, `kubectl config
              use-context`, `kubectx X`, or no flag while the current context (--kubeconfig, an inline KUBECONFIG=, the hook's KUBECONFIG,
              else ~/.kube/config) is another. kubectl inside an ssh string is not inspected. No kubeconfig or no current-context: allowed.
  merge       (personal and work)  `gh pr merge` unless BOTH gates, in their real form, are joined to it by `&&` earlier in the same and-list
              (any order; a check counts only when the command runs on its success: not after `!`, not on either side of `||`, not before a
              `;`, `&` or a pipe, not inside brackets): `ci-main-status --merge-gate <repo> [--pr N]` (a bare one or `--tip` is not the gate) and
              `pr-body-check <repo> <pr>` (two plain words; `pr-body-check --body-file F` is not the merge check, it never reads the PR's
              head runs), with <pr> the PR number `gh pr merge` names when it names one (a branch or no PR cannot be matched); the refusal names
              `ci-main-status --merge-gate <repo> && pr-body-check <repo> <pr> && gh pr merge <pr> --match-head-commit <head sha> ...`:
              --merge-gate exits 0 for UNTESTED and 1 for RED, as playbook fab9b713 allows an untested merge; a bare `ci-main-status`
              exits 2 for UNTESTED and blocks it. `--match-head-commit <head sha>` makes the merge refuse unless the PR head is still
              the commit the checks read. The PR that fixes a red main adds `--pr N`: `--merge-gate <repo> --pr N` passes a red
              GitHub-run main only when PR N names that red (a `Handles: <full sha>` line in a commit message of the PR, or in its
              description for storycraft) and its own full-suite run on its head tree succeeded (a pull_request run that skips the
              suite does not count; a workflow_dispatch run does). A green PR that does not name the red is refused. dotfiles tries
              its release-pins fix rule first, then that same rule.
              Never for cartwmic/coordinator (`-R`, else the git origin of the directory it runs in): use merge-pr.sh,
              which runs both checks itself. Never for cartwmic/cartwmic-homelab-v2 either, found the same way and refused even
              before the gates: use `~/git/cartwmic-homelab-v2/scripts/merge-pr.sh N SHA` (it adds the RED-line check the chained
              form lacks). The playbook CLI, loop_engine_bump.py and agent_kit_bump.py run gh as a child process
              the hook never sees, so they pass.

  pr-body     (personal and work)  `gh pr create`, and `gh pr edit` when it sets a body, unless the body comes from `--body-file F` (or `-F F`)
              and `pr-body-check --body-file F` with the same F is joined to it by `&&` earlier in the same and-list, and, when the command
              sets `--title T`, that check was given the same `--title T` (it reads the title for task ids). Refused: an inline
              `--body`/`-b`, `--fill`, a create with no body flag, a body from stdin (`-F -`), a different file. The refusal names
              `pr-open --title T --body-file F` (create) or `pr-open --edit N --body-file F` (edit) as the shortest path, then the chained form
              `pr-body-check --body-file F --title T && gh pr create --title T ... --body-file F`, so bookkeeping in the description (the principles table,
              a table in a Proven section, a Decisions: line, ledger or job ids; it belongs in the PR's agent record, playbook 5a05bfe8; a
              Proven section as plain prose stays, playbook f5a367b5) fails when the body is written, not at merge. `gh pr edit` with no
              body flag and no title (labels, reviewers) passes; one that sets only a title needs the chained check given the same title. One check must see both the file and the title. `gh api` on `repos/<o>/<r>/pulls[/<n>]` (POST, PATCH, PUT) or a PATCH on `issues/<n>` (a PR is an issue) with a `title` field is held to the same rule:
              every `title` must have been given to an earlier `pr-body-check --body-file F --title T` in the and-list, and a `-F title=@file` is always refused (its text cannot be seen). No repo is exempt: unlike the merge rule, nothing else runs this check at create time.
              The body file must also be a mktemp name, so another session cannot overwrite it (2026-11-15: a shared /tmp/pr-body.md put
              one PR's body on another): `F=$(mktemp /tmp/pr-N-body.XXXXXX)` earlier in the same command and `--body-file "$F"`, or the
              literal name mktemp made (last dot-part 6+ letters and digits with a digit or capital). A fixed name is refused for create and
              edit; for `gh pr edit N` the name must also contain N. A `$VAR` the command does not assign from mktemp is refused. A name
              is checked even when the chain is right; when both are wrong the refusal gives both fixes.

  issue-body  (personal and work)  `gh issue create` (`gh issue new`, a `-R` before the verb) and a `gh api` POST on `repos/<o>/<r>/issues` with a field or `--input`: use
              `issue-open --title T --body-file F`, which expands the `{{claim:ID}}` tokens in F (`claims ran --expect-exit N -- <cmd>`, `claims read`, `claims said` and `claims none` print them), adds the Sources footer, then runs
              `gh issue create` as a child process the hook never sees. `gh issue edit|comment|close|view|list` pass. The rule refuses only where `src/claims/cli.ts` exists in
              the profile's coordinator checkout (the file `claims` runs), so a machine that has this hook before it has the coordinator pull is not left unable to file an issue.
              Not seen: a `gh api graphql` mutation, or an issue made through another tool.

  heavy       (agent host pod; Linux outside the pod)  a test, journey or stress run in the pod itself: `npm test` / `npm t` / `npm run test*` (and pnpm, yarn, bun,
              `yarn workspace <x> test`, `corepack pnpm test`), `vitest` (also `npx`, `bunx`, `pnpx`, `pnpm exec`, `npm exec`, `node .../vitest`),
              `python3 scripts/journeys.py` (also `uv run scripts/journeys.py`), `stress` and `stress-ng`, and a whole Python suite: `python3 -m unittest discover ...`
              (any options), `python3 -m unittest` with no test name (it discovers) or with a module, class or file name, `python3 -m pytest` / `pytest` / `py.test` with no `::` node id and
              no `-k` (a directory, a file or the lot), and this repo's suite drivers `scripts/ci-linux.sh`, `scripts/ci-par.py` and `scripts/test-changed` (also run by `sh`, `bash` or `python3`;
              `test-changed --list` prints the selection and passes), a runner script by its file name (`linux_check.py`, `run_tests.py`, `run-tests.sh`, `ci-check.py`, `test_all.py`: a fixed set of shapes), and `--jobs N` (N above 1, also `-j N`)
              over a test folder, whatever program starts it (`python3 tools/x.py --jobs 6 tests/t3-hub`; not `rg`, `grep`, `fd`, `find` or `git`, whose `-j` only reads files): the pod is shared
              by every agent and the coordinator, so these run on the cluster (playbook 83fbe006); the refusal names `run-and-wake -- kgate -- <cmd>`.
              Not refused: anything after `kgate` (it runs on the cluster), `scripts/kgate-journeys.sh`, typecheck, lint (also scripts named `typecheck:test`, `lint:test`),
              other runners (playwright; `make test` without `-j N`), `node script.ts`, git, and one test while editing: `python3 -m unittest pkg.module.Class.test_name` (a dotted name that ends in a
              test method of a class, as many as you like), `pytest path::test_x`, `pytest -k expr`, and one test file run directly (`python3 tests/x/test_y.py`).
              The spelling in the refusal and the guard log is fixed (`python3 -m unittest discover`, `pytest`, `ci-linux.sh`), never the directory, pattern or path typed.
              The pod is known by the `container` file beside this script (chezmoi renders it from container mode, true only there) or
              AGENT_HARNESS_CONTAINER=true. Outside the pod, on a personal Linux machine (the host's platform), the same commands are refused unless they run inside
              `heavy-gate -- ...` (also `heavy-gate --wait N -- ...`, and under `run-and-wake`); the refusal shows the command rewritten as `heavy-gate --wait 7200 -- <cmd>`.
              On macOS and on the work profile the rule does nothing.
  docker      (personal, Linux only)  `docker run`, `docker build`, `docker compose up` and their spellings (`docker container run`,
              `docker image build`, `docker buildx build`, `docker builder build`, `docker-compose up`, global options before the
              subcommand such as `docker -H x run` or `docker compose -f f.yml up`): this workstation runs no local Docker; the refusal
              names kgate and a throwaway namespace on the homelab cluster (ledger grant 21). Read-only commands (`docker ps`, `images`,
              `inspect`, `manifest inspect`, `compose ps`) pass, and so does anything after `kgate`. Other personal hosts (the Mac, which
              has Docker Desktop for agents) are untouched, since Docker is provisioned there on purpose.
  home search (both profiles)  a search whose root is the home directory or a directory above it: `find`, `bfs`, `fd`, `fdfind` and `rg` with `~`, `$HOME`, the home path, `~/*`, `/home` or `/` as a
              root, or with no root while the command's directory is the home directory, and the Claude Glob and Grep tools with that `path`, no `path` while the session directory is the home directory, or (Glob)
              an absolute pattern that starts in it (`<home>/**/x.py`). The home directory holds every checkout, worktree, cache and job log, so one search reads the disk for minutes and slows every
              agent on the host. A search under a directory in the home (`~/git/repo`, `rg x src`) passes, and so does `git ls-files` and `git grep`. From the home directory the rule fails closed: a search walks the directory it runs in unless it names a root under the home, or it is an `rg` shown to read its input (no root, and stdin is a pipe it is a direct member of, straight or through `env`, `command`, `exec`, `builtin`, `nice`, `ionice`, `time`, `timeout`, `stdbuf` or `nohup`, or the only command of a `{ }` or `( )` group that is the member; a regular file named by its own `<` or its group's; a here-string, a heredoc, or `-`). `ps aux | rg foo`, `ps | { rg foo; }` and `rg foo < list` pass; `rg foo 2>/dev/null`, `rg foo > out`, `rg foo </dev/null`, `ps | script -qc "rg foo" /dev/null` and `ps | unbuffer rg foo` (a terminal is no pipe), an `rg` flag the table does not list, and anything run by `xargs` or `parallel` (`ls | xargs rg foo`, `env xargs rg foo`) are refused, since xargs runs rg once with no input when the list is empty. Redirects are never roots. A brace root that can yield `..` (`{src,..}`, `sub/{..,x}`) counts as the parent directory; a glob (`.*`) does not, since zsh and bash 5.2 never match `..` with a wildcard. The directory a search runs in follows a `cd` only when it surely applies: the `cd` and the search are in the same command list (the same subshell, brace group, `then` or `else` body, loop body or `case` arm), the `cd` opens that list (not after `||`, `!`, `&` or a pipe, and not as an `if`, `while` or `until` condition) and comes before the search, joined only by `;`, a newline or `&&`, to a directory that is there. Any other `cd` (inside a nested compound command the search is not in, or in a list the search does not follow, as in `(cd sub); rg foo`) leaves the search in the union of the places it may run, and every one of them is checked. A function definition runs nothing, so its body's `cd` is not read; calling a function the text defines, `cd -`, `popd`, `cd $X` and `. file` leave the directory unknown, which is the home directory when the session is in it. `cd ~`, `cd $HOME` and a bare `cd` reach the home whatever came before. A program the rules do not know is read for a search in its words (`strace -f rg foo`, `uv run rg foo`, `tmux new "rg foo"`): from the home directory that is refused unless the search names a root under the home. Below the home directory only a root at or above it is refused (`git ls-files | xargs rg foo` passes in a repository). The refusal names a repository path or `git ls-files`.
              Not seen: `grep -r`, `ag`, `ack`, `tree`, `du`, a root held in a variable other than HOME, a search that a script file, alias, function or run-time name holds (`$tool foo`), code another language runs (`perl -e`, `python3 -c`, `node -e`), a search that `ssh`, `kubectl`, `docker` or `podman` runs in a place the rule cannot see into (`ssh localhost` and a container that mounts the home reach this home), and the search tools of Cursor and Pi (their Bash tool is checked).
  stash       (both profiles)  `git stash` that writes the stash list, in any directory (`git -C <dir>` too): push, save, pop, apply, drop, clear,
              store, branch, `-q`, a bare `git stash`, and every other form but `list` and `show`. Every worktree of a repo shares one stash list, so a
              pop from one worktree takes another worktree's work (2026-11-24: twice in coordinator worktrees, once as a swap between two builders).
              Read-only `stash list` and `stash show` pass. The refusal names the fix: commit the work in progress on your branch, or make a throwaway
              worktree with `git worktree add <path> origin/main`.
  live git    (both profiles)  git that changes the working tree, index, HEAD or a branch of the live coordinator checkout, ~/git/coordinator (and the profile's own checkout when it is another path: line 1 of the `coordinator-instance` file chezmoi renders, ~/coordinator-work on work),
              which the coordinator daemon runs from (2026-11-11: a reviewer checked out PR #438 there and the daemon restarted onto PR code;
              2026-11-16: a builder ran `git merge origin/main` there). Refused: merge, pull, reset, checkout, switch, restore, commit, rebase,
              cherry-pick, revert, clean, am, apply, add, rm, mv, update-ref, symbolic-ref, branch (that creates, deletes or renames), and
              `gh pr checkout` / `gh pr co` run in the live checkout.
              Allowed there: `merge --abort`, `merge --ff-only <sha>` (the deploy; 7 to 40 hex, never a ref), `reset --keep <sha>` (the rollback in
              docs/deploy.md), fetch, worktree add/remove/prune, every read-only git. The place is the command's directory
              (the session's, a `cd` or `pushd`, each `-C`) or a `--git-dir`, `--work-tree`, GIT_DIR, GIT_WORK_TREE; `~`, `$HOME` and `${HOME}`
              are the Context's HOME. The refusal names `git worktree add ~/tmp-home/<name> origin/main`.
  credential  (both profiles)  a command that reads credential config raw, or hides its secrets with a line regex. Credential config is a path
              list (below), not content sniffing: RustDesk's config directory and RustDesk*.toml, rclone.conf, .env and .env.* (not
              .env.example), .netrc, .git-credentials, .pgpass, .npmrc, .pypirc, .aws/credentials, .docker/config.json, gh's hosts.yml,
              credentials/secrets files, the 1Password service-account token. A reader (cat, head, tail, less, bat, grep, sed, awk, cut,
              sort, strings, jq, yq, ...) with one of those as an argument or `<` input is refused; `grep -l/-L/-c/-q`, `sed -i`, ls, stat, cp,
              wc and the reader itself pass. Also refused, on any input: a sed, perl, awk or PowerShell `-replace` substitution whose pattern
              names a secret word (password, key, token, salt, ...) and whose replacement is a mask (`<hidden>`, `***`). The refusal names
              `~/.local/share/agent-harness/bin/config-show FILE [--show KEY]`, which parses the file and masks every value whole.
              Not covered: the sign-in code leak (decision #2330): a code reaches the transcript from a browser page or a message tool, not
              from a file or a shell command, so the hook has nothing to match.

  bash-engine (all profiles)  a hand-typed Loop Engine write, `loop-engine start|append|event|terminate`, on a lead's run (`lead-<slug>-<digits>`, the whole shape: `lead-a-b` and
              `leader-1` are not) or on the coordinator's run (`coordinator-loop-...`): the workflow commands change those runs, and a raw write skips the checks they make.
              The run id is the first word after the verb (`start`: the `--id` flag), read after every flag spelling and through wrappers, `mise exec`, `sh -c`. Reads (`list`, `show`,
              `history`, `read`, `explore`, `monitor`, `reclaim`), `change` runs and any other id pass; so does a write whose command names no id (`start` without `--id`).
              An id the hook cannot read (`$RUN`, a glob) is refused too: write it out. The refusal names the `workflows lead|coordinator` command for the verb; while `workflows lead catch-up` and `workflows lead note` are not built (ENGINE_NOT_BUILT), it says so. The way past
              is `BASH_ENGINE_OVERRIDE='<why>'` on the same command (an assignment before the command, or `env` with it; an exported value does not count: one use); the use is logged
              as `action: "override"` with the why. The rule judges the id and ignores the catalog (`--database`).

  apply       (both profiles)  a command that puts a dotfiles commit on this machine that no main run has tested: `chezmoi apply`, `chezmoi update`, `chezmoi init --apply`,
              `dotfiles-update`, a `run_*` script of the chezmoi source checkout run by hand (`sh <source>/run_once_...sh`), and git `pull`, `merge`, `checkout`, `reset` in that checkout (`git -C`, `cd`, `--git-dir`,
              `--work-tree`, `chezmoi git -- <one of them>`). The refusal on `personal` names `dotfiles-apply [--contains SHA] [PATH...]`, which moves the checkout to a tested commit and applies; on the work profile,
              where it is not installed, it says an agent applies there only with the owner's confirmation. Not refused: `dotfiles-apply` itself and `--dry-run`. There is no exemption for a scratch destination: a hook cannot read chezmoi's flags and paths tightly by hand (review found a spelling each round),
              so a scratch proof takes the way past. The way past is
              `DOTFILES_APPLY_OVERRIDE='<why>'` on the same command (an assignment before the command, or `env` with it; an exported value does not count: one use); the use is logged as `action: "override"` with the why.

Flags are read in one place: FLAG_ROWS (one row per tool and subcommand) and `normalise` / `gh_command`, which accept every spelling the tool's flag
library accepts (`--x v`, `--x=v`, `-x v`, `-xv`, `-x=v`, clusters of short flags, `--` ending the flags). No rule reads a flag itself (the guard in
tests/agent-kill-guard/test_flag_normaliser.py fails if one does). A gated command (gh pr create/edit/merge, gh api on a PR or issue endpoint, git's
merge/reset/stash/branch and any git option before the subcommand in the live checkout, docker before its subcommand) with a flag its row lacks is refused,
naming the row to extend. A gh command with a flag before its group (`gh -x pr merge 5`) or, for `gh pr`, between `pr` and the verb (`gh pr -t T edit 5`) is refused
whatever the flag is, unless it is `-R owner/repo` / `--repo`, `-h`/`--help` or `--version`: gh may take the next word as that flag's value, so the verb cannot be told
(a flag after the verb is read against the verb's row, as above).

Commands are found like the pkill classifier finds them (it supplies the parser): through quotes, `;` `&&` `|`, `$( )`, `sh -c`, `eval`,
wrappers, `find -exec`, heredocs fed to a shell. Not covered: a git alias, a git option the table does not list that takes a separate value (it hides the subcommand), a command built at run time (`$cmd`), a script file, `python -c`, a command
in an ssh remote string, a kubeconfig path or `cd` target that holds a shell variable (`$HOME` aside), a `cd` in `( )` (it does not count for the commands after the `)`). The rules are pure functions on the text and a
Context; the file reads and the git call are the Context's `read_file` and `origin_of`. The caller treats any exception as "allow".
"""
import os
import re
import shlex
import subprocess
import sys
from collections import namedtuple

from refuse_pattern_kill import ASSIGN, SHELLS, SKIP, WRAPPERS, Scan, _base, _command_words, shell_script, unwrap

HOMELAB = "kubernetes-admin@kubernetes"
MERGE_PR = "~/git/coordinator/scripts/merge-pr.sh"
COORDINATOR = re.compile(r"cartwmic/coordinator(?:\.git)?(?![\w-])")
HOMELAB_MERGE_PR = "~/git/cartwmic-homelab-v2/scripts/merge-pr.sh"
HOMELAB_REPO = re.compile(r"cartwmic/cartwmic-homelab-v2(?:\.git)?(?![\w-])")
KUBE_CONTEXT_FLAG = {"kubectl": "context", "k9s": "context", "helm": "kube-context"}  # the name of the flag in FLAG_ROWS
# docker: the (subcommand, ...) words that start a local container or image build.
DOCKER_REFUSED = {("run",), ("build",), ("container", "run"), ("image", "build"), ("buildx", "build"), ("builder", "build"), ("compose", "up")}

LIVE_CHECKOUT = "git/coordinator"  # under $HOME on both profiles: the checkout the coordinator daemon runs from
GATE_PROFILES = ("personal", "axon-work-computer")  # the PR gates (merge, pr-body) run on both desktop profiles; any other profile (Termux) has none
GIT_ALWAYS_REFUSED = {"pull", "reset", "checkout", "switch", "restore", "commit", "rebase", "cherry-pick", "revert", "clean", "am", "apply",
                      "add", "rm", "mv", "update-ref", "symbolic-ref", "read-tree"}
GIT_MERGE_FLAGS = {"ff-only", "quiet", "verbose", "stat", "no-stat", "n"}  # a fast-forward to a sha takes nothing else (flag names as FLAG_ROWS reads them)
GIT_TABLE_GUARDED = {"merge", "reset", "stash", "branch"}  # the subcommands whose flags decide whether they change anything: a flag outside their row refuses
GIT_BRANCH_CHANGES = {"delete", "D", "move", "M", "copy", "C", "force", "set-upstream-to", "unset-upstream", "edit-description"}
GIT_BRANCH_LISTS = {"list", "contains", "no-contains", "merged", "no-merged", "points-at"}
SHA = re.compile(r"[0-9a-fA-F]{7,40}")

POLL = (
    "A sleep-poll loop is refused in agent sessions: it holds the pane while it waits. "
    "Run the job with `run-and-wake -- <cmd>`: builders wait for it as run-and-wake says, and other seats end their turn."
)
HEREDOC = (
    "An unquoted heredoc with a backtick is refused in agent sessions: the shell runs the backticked text as a command. "
    "Quote the delimiter (`<<'EOF'`), or escape each backtick."
)
CI_GATE = "ci-main-status --merge-gate"  # the gated entry for a real `ci-main-status --merge-gate <repo> [--pr N]`
GATE_PR = "ci-main-status --pr "  # prefix of the gated entry for the PR a gate named with `--pr N`: GATE_PR + the PR number
PR_CHECK = "pr-body-check PR "           # prefix of the gated entry for a real `pr-body-check <repo> <pr>`: PR_CHECK + the PR number
BODY_FILE = "pr-body-check --body-file "  # prefix of the gated entry that names a file the body check already read
BODY_TITLE = "pr-body-check --title "  # prefix of the gated entry that names a title a body check already read
BODY_PAIR = "pr-body-check --body-file+title "  # prefix of the gated entry for one check that read both a file and a title: BODY_PAIR + F + "\0" + T
PUBLIC_FILE = "public-text-check --file comment="  # prefix of the gated entry for a comment file that public-text-check already read: PUBLIC_FILE + F + "\0" + the lower-case repo it was given
CHECK_COUNTS = "A check counts only when the command it guards runs on the check's success: join it with `&&` and nothing else (not after `!`, not before or after `||`, not with `;`, a pipe or `&`, not inside brackets). "
MERGE_BARE = (
    "`gh pr merge` without both gates in their real form is refused in agent sessions: it skips the red-main gate (playbook fab9b713) or the PR body check. "
    "A bare `ci-main-status` (or `--tip`) is not the gate, and a `pr-body-check` with `--body-file` is not the merge check: only `pr-body-check <repo> <pr>` reads the PR's head runs. "
    + CHECK_COUNTS +
    "For cartwmic/coordinator use `" + MERGE_PR + " PR`; for other repos run "
    "`ci-main-status --merge-gate <repo> && pr-body-check <repo> <pr> && gh pr merge <pr> --match-head-commit <head sha> ...` "
    "(--merge-gate lets an untested tip merge and stops only red, except in dotfiles and agent-kit, where a red main only prints a WARNING line; `--pr <pr>` after it passes a red main only for the PR that fixes it: one that names the red with a `Handles: <full sha>` line "
    "(in a commit message of the PR; in its description for storycraft) and whose own full-suite run on its head tree passed; pr-body-check enforces playbook rules ecd63156, 385acc43, ccc6c94b and 5a05bfe8; it reads the principles table, the Decisions line and the `Promises:` line (each promise `=>` its evidence, or `none, <reason>`) from the PR's agent record, `pr-record path <repo>#N` prints where, and a PR with none is refused; it also refuses a PR with an unresolved review thread, and a description with no Proven section); "
    "a one-time admin merge Michael approved (an answered ledger ask naming this PR) adds `--owner-approved ASK` to both checks, and `gh pr merge <pr> --admin`; the ledger decides whether the ask holds; "
    "pin bumps use loop_engine_bump.py or agent_kit_bump.py; a playbook edit is made only by the coordinator (any other session sends it to the coordinator by agent message): run the playbook verb on a branch in a worktree, without `--pr`, then `issue-open`, `pr-open` and `" + MERGE_PR + " PR`; never add `--merge` to the playbook CLI: the pinned kit refuses it, and an older kit that accepted it merged by itself and skipped both gates and the whole suite (playbook fab9b713). "
    "An edit with Michael's own words goes out at once in its own PR; a bookkeeping edit (seats, tag, enforced) waits on branch `playbook/batch` for the coordinator's daily digest."
)
PR_BODY = (
    "`gh pr %s` without a checked body file is refused in agent sessions: a description with agent bookkeeping (the principles table or a table in the Proven section, a Decisions: line, "
    "ask/decision/grant ids, job ids, Rewinds:, Break-glass:) or a task id is otherwise found only when `gh pr merge` runs. Shortest path: %s. "
    "Or run `pr-body-check --body-file F --title T && gh pr %s --title T ... --body-file F` (the same file F and the same title T in both: the check reads the title for task ids, which become part of the commit text on main; an edit that keeps the title leaves `--title T` out of both). "
    "A playbook-only PR (no code to check) passes the body check with `--files-file F`, `--pr N [--repo R]` or `--base REF` added to it. The description keeps what changes, why, how it was checked "
    "(a Proven section as plain prose, playbook f5a367b5), risk and `Refs #N`; the bookkeeping goes in the PR's agent record (`pr-record path <repo>#N` prints where; playbook 5a05bfe8). "
    "The `--body-file` form never reads the agent record: once the PR exists and before you report, run `pr-body-check <owner/repo> <pr> --skip-intent-review`, which does."
)
PR_OPEN = {  # the one-command form of PR_BODY, by verb: pr-open checks the body, pushes, opens or PATCHes, and prints the URL
    "create": "`pr-open --title T --body-file F [--draft]` (F is the body file, `-` reads it from stdin; it checks the body, pushes the branch and opens the PR)",
    "edit": "`pr-open --edit N --body-file F` (it checks the body, then sets it through `gh api`, because `gh pr edit` fails on the agent host; it refuses a merged or closed pull request by design: to take a private detail out of such a description use `pr-redact --repo OWNER/REPO --pr N --replacements FILE`, which only replaces exact listed strings with neutral phrases)",
}
PR_API_BODY = (
    "`gh api` that sets a pull request body (POST, PATCH or PUT on `repos/<owner>/<repo>/pulls` or `.../pulls/<n>` with a `body` field or `--input`) is refused in agent sessions: "
    "it skips the body check that `gh pr create|edit` gets, so agent bookkeeping in the description is found only when `gh pr merge` runs. "
    "Shortest path: %s or %s."
)
PR_API_ISSUE_BODY = (
    "`gh api` PATCH on `repos/<owner>/<repo>/issues/<n>` with a `body` field or `--input` is refused in agent sessions: a pull request is an issue too, so this can set a pull request body "
    "and skip the body check, and the hook cannot tell a PR number from an issue number without a lookup. For a PR: %s. For an issue: `gh issue edit N --body-file F`."
)
PR_API_TITLE = (
    "`gh api` that sets a pull request title (POST, PATCH or PUT on `repos/<owner>/<repo>/pulls` or `.../pulls/<n>` with a `title` field) sets a title that `pr-body-check` was not given: "
    "the check reads the title for task ids, which become part of the commit text on main, and it can only read the one it is passed. "
    "Pass the same title to both: `pr-body-check --body-file F --title T && gh api -X PATCH repos/<owner>/<repo>/pulls/<n> -f title=T`, or use `pr-open --edit N --body-file F --title T`."
)
PR_API_ISSUE_TITLE = (
    "`gh api` PATCH on `repos/<owner>/<repo>/issues/<n>` with a `title` field sets a title that `pr-body-check` was not given: a pull request is an issue too, so this can rename a pull request, "
    "and the hook cannot tell a PR number from an issue number without a lookup. For a PR: `pr-body-check --body-file F --title T && gh api -X PATCH repos/<owner>/<repo>/issues/<n> -f title=T`, "
    "or `pr-open --edit N --body-file F --title T`. For an issue: `gh issue edit N --title T`."
)
PR_API_ENDPOINT = re.compile(r"(?:https://[^/]+/(?:api/v3/)?|/)?(?P<path>repos/[^/]+/[^/]+/(?P<kind>pulls|issues)(?:/\d+)?/?)(?:\?.*)?")
ISSUE_OPEN_CLI = "src/claims/cli.ts"  # the coordinator file `claims` (so `issue-open`) runs: the issue rule refuses only where it exists
ISSUE_BODY = (
    "`gh issue create` is refused in agent sessions: an issue body typed by hand states facts (a count, a state, a line of code) with no source, and nothing checks them before a person reads it. "
    "Use `issue-open --title T --body-file F [--repo OWNER/REPO] [--label L ...]` (F is the body file, `-` reads it from stdin). Put each fact in the body as the token a tool printed: "
    "`claims ran --expect-exit N -- <cmd>` (N is the exit the command must give: 0 for a pass, 1 for a control that must fail) or `claims read <repo>:<path>:<a>-<b>` print `{{claim:ID}}`; where nothing can be observed, `claims said <text>` or `claims none <reason>` print one that shows as unsourced. "
    "`issue-open` expands the tokens, refuses an unknown or stale one, adds the Sources footer and then creates the issue. `issue-open --dry-run ...` shows the expanded body and creates nothing. "
    "`gh issue edit|comment|close|view|list` are not affected."
)
ISSUE_API_BODY = (
    "`gh api` that creates an issue (POST on `repos/<owner>/<repo>/issues` with a field or `--input`) is refused in agent sessions: it skips the source check that `issue-open` gives an issue body. "
    "Use `issue-open --title T --body-file F [--repo OWNER/REPO]`: it expands the `{{claim:ID}}` tokens that `claims ran --expect-exit N -- <cmd>`, `claims read`, `claims said` and `claims none` print, then creates the issue."
)
PR_TITLE = (
    "`gh pr %s --title %s` sets a title that `pr-body-check` was not given: the check reads the title for task ids, which become part of the commit text on main, and it can only read the one it is passed. "
    "Pass the same title to both: `pr-body-check --body-file F --title T && gh pr %s --title T ... --body-file F`, or use %s."
)
PR_BODY_FILE = (
    "The body file %s is refused in agent sessions: %s. Make the body file with `F=$(mktemp /tmp/pr-%s-body.XXXXXX)` in the same command "
    "and pass `--body-file \"$F\"`; a fixed name like /tmp/pr-body.md can be overwritten by another session. "
    "Or use %s: it takes any body file and posts its own private copy."
)
# What counts as a mktemp name: a template (`VAR=$(mktemp TEMPLATE)` earlier in the same command text, `--body-file "$VAR"`) whose last part
# ends in MKTEMP_MIN_X or more X, or a literal name whose last dot-part is MKTEMP_MIN_X or more letters and digits with a digit or an
# uppercase letter (what mktemp made in an earlier call; `.markdown` and `.md` do not match). mktemp options that take a value are skipped
# to find the template; a bare `mktemp` has the template tmp.XXXXXXXXXX.
MKTEMP_MIN_X = 6
MKTEMP_LITERAL = re.compile(r"\.(?=[A-Za-z0-9]*[0-9A-Z])[A-Za-z0-9]{%d,}$" % 6)
MERGE_OTHER_PR = "`pr-body-check` checked PR %s, but `gh pr merge` merges PR %s: the check must name the PR that is merged. "
MERGE_OTHER_GATE = "`ci-main-status --merge-gate --pr` checked PR %s, but `gh pr merge` merges PR %s: the gate must name the PR that is merged. "
MERGE_COORDINATOR = (
    "`gh pr merge` on cartwmic/coordinator is refused in agent sessions: " + MERGE_PR + " also runs the red-main gate and the decisions check. "
    "Use `" + MERGE_PR + " PR`."
)
MERGE_HOMELAB = (
    "`gh pr merge` on cartwmic/cartwmic-homelab-v2 is refused in agent sessions: " + HOMELAB_MERGE_PR + " runs the red-main gate, `pr-body-check` and "
    "the RED-line check for a PR that changes a test file, and a typed merge skips the last one. "
    "Use `" + HOMELAB_MERGE_PR + " N SHA` (N the PR number, SHA the head the checks and the review read)."
)


GIT_LIVE = (
    "`%s` in the live coordinator checkout (%s) is refused in agent sessions: the daemon runs from that checkout, and a "
    "change to its working tree, index, HEAD or a branch changes the code it runs. "
    "Use a git worktree (git worktree add ~/tmp-home/<name> origin/main); the live checkout runs the daemon; only fetch and the deploy's "
    "`git merge --ff-only <sha>` are allowed there (and the rollback `git reset --keep <sha>`). "
    "See coordinator AGENTS.md, \"The live checkout\" (docs/deploy.md#the-live-checkout)."
)


STASH = (
    "`%s` is refused in agent sessions: git keeps one stash list for every worktree of a repo, so this takes or drops another worktree's stash. "
    "Commit your work in progress on your branch, or make a throwaway worktree for a clean tree: `git worktree add <path> origin/main`. "
    "`git stash list` and `git stash show` are allowed."
)


DOCKER = (
    "`%s` is refused in agent sessions: this workstation runs no local Docker. "
    "Run the job on kgate (`run-and-wake -- kgate -- <cmd>`), or in a throwaway namespace on the homelab cluster under ledger grant 21 "
    "(create the namespace, run the job there, delete the namespace)."
)


ONE_TEST = "One Python test while editing is fine here: `python3 tests/<folder>/test_x.py Class.test_m` (the file run directly), `python3 -m unittest pkg.module.Class.test_name`, `pytest path.py::test_x` or `pytest -k expr`."

HEAVY = (
    "`%s` is refused in agent sessions in the agent host pod: the pod is shared by every agent and the coordinator, and heavy jobs (tests, journeys, stress runs) run on the cluster (playbook 83fbe006). "
    "Run it on kgate: `run-and-wake -- kgate -- <cmd>` (for example `run-and-wake -- kgate -- npm test`). "
    "If GitHub CI runs the same suite on the same commit, push and read CI instead of running it again. " + ONE_TEST
)


HEAVY_UNGATED = (
    "`%s` is refused in agent sessions on this machine unless it runs through the load gate: `heavy-gate` starts a heavy job (tests, journeys, stress runs) only when memory, load and, where the machine sets a limit, the disk are quiet, and logs every job. "
    "Run it as `%s`. " + ONE_TEST
)


HOME_SEARCH = (
    "`%s` is refused in agent sessions: it searches the whole home directory, which holds every checkout, worktree, cache and job log, so one search reads the disk for minutes and slows every agent on the host. "
    "Search the repository you work in: `git ls-files` or `git grep` there, or `rg` / `fd` / `find` with a path under it (`<repo>/src`). Name the directory; do not search `~`, `$HOME` or the home path. To filter a stream, pipe it straight into rg (`cmd | rg x`) or give rg a file (`rg x < file`)."
)


def kube_message(what, fix):
    return (
        "%s is refused in agent sessions: the personal homelab grant (playbook f90b9301) covers only the cluster with context `%s`. %s"
        % (what, HOMELAB, fix)
    )


Context = namedtuple("Context", "tool profile env cwd read_file origin_of platform container coordinator_repo run door note visibility is_file is_dir", defaults=(None,) * 15)  # note(rule, matched, extra): the caller writes one log line for an allowed use of a way past; is_file(path), is_dir(path): the home-search rule's stats, os.path.isfile and os.path.isdir when None


def read_file(path):
    """The text of a regular file, else None (a missing path, a directory, a FIFO or an unreadable file is None)."""
    try:
        if not os.path.isfile(path):
            return None
        with open(path, errors="replace") as handle:
            return handle.read(1_000_000)
    except OSError:
        return None


def origin_of(directory):
    """The origin URL of the git checkout at directory, else None; git gets 2 seconds and no stdin."""
    try:
        if not directory or not os.path.isdir(directory):
            return None
        run = subprocess.run(["git", "-C", directory, "remote", "get-url", "origin"], capture_output=True, text=True,
                             timeout=2, stdin=subprocess.DEVNULL)
        return run.stdout.strip() if run.returncode == 0 else None
    except Exception:
        return None


Cmd = namedtuple("Cmd", "words assigns loop under gated cwd seen piped argv stdin extra", defaults=(frozenset(), False, (), None, ()))
# piped: the command is itself a member of a pipeline after the first (the join before it is exactly `|` or `|&` and no `{`, `if`, `do` ... opens a group in front of it), so a pipe is its stdin
# unless it redirects it; a command a data runner (`xargs`) starts is not. argv: words with every redirect (and its target) taken out. stdin: what the command's own redirects make its stdin,
# None when it has none: ("file", path), ("data",) for a here-string, a heredoc or `< <(...)`, ("other",) for `<&-`, `<&N`, `<>`, `0>f`. extra: the targets the redirects took out (a redirect
# word may really be a pattern or a root that was quoted, so the home-search rule still checks them against the home directory, never as proof).
# seen: the checks, in their real form, that stand earlier in the same text, whether or not they guard this command (gated holds only those that do)


OPS = re.compile(r"\|\||&&|\|&|[;&|()\n]")


class Dirs(str):
    """A working directory that may be one of several. The str is the likeliest directory; `also` holds the others a `cd` that may not have run (or may have failed) could have left. Rules
    that need one directory read it as a plain str; the home-search rule reads every member."""

    def __new__(cls, path, also=()):
        self = str.__new__(cls, path)
        self.also = frozenset(also) - {str(path)}
        return self


def _places(cwd):
    """The set of directories a working directory may be; None when it is not known."""
    return None if cwd is None else frozenset([str(cwd), *getattr(cwd, "also", ())])


def _union(first, second):
    """The working directory that is either of the two (None when either is unknown)."""
    if first is None or second is None:
        return None
    return Dirs(str(first), _places(first) | _places(second))


PIPE_JOINS = ("|", "|&")
CHAIN_JOINS = ("&&", "||") + PIPE_JOINS  # the joins inside one and-or list; every other join (`;`, `&`, a newline, a bracket) starts a new one


def _join(scan, index):
    """The operators between command `index` and the one before it, newlines and spaces dropped."""
    return scan.joins[index].replace("\n", "").strip()


def _negated(scan, index):
    """True when a `!` stands before the command's own words: it runs, or its pipeline runs, with the exit status turned round."""
    raw = scan.commands[index]
    return "!" in raw[:len(raw) - len(_command_words(raw))]


REDIR_OP = re.compile(r"^(?P<fd>[0-9]*)(?P<op><<<|<<-?|<>|<&|>&|>>|>\||>|<)(?P<arg>.*)$", re.S)
REDIR_AMP = re.compile(r"^&>>?(?P<arg>.*)$", re.S)
STDIN_PASSES = ("env", "command", "exec", "builtin", "nice", "ionice", "time", "timeout", "stdbuf", "nohup")  # the wrappers that leave the command's stdin as they got it; any other program between a pipe and rg loses the pipe proof
NO_INPUT = "0<&-"  # appended to what a wrapper outside STDIN_PASSES runs: the last redirect of descriptor 0 wins, so the command is read as having no input of its own
INERT = {"echo", "printf", "which", "type", "whereis", "man", "git", "gh", "grep", "egrep", "fgrep", "pgrep", "ps", "cat", "head", "tail", "wc", "ls", "sed", "awk", "sort", "uniq", "true", "false", "test",
         "read", "kill", "brew", "apt", "apt-get", "dnf", "pacman", "pip", "pip3", "claims", "ledger", "pr-open", "pr-body-check", "public-text-check"}  # programs whose arguments are text, not a command to run: a searcher's name among them is not a search
LOCAL_ONLY_NOT = {"ssh", "scp", "rsync", "kubectl", "docker", "podman"}  # they run the command elsewhere (another host, a container): a searcher in it does not walk this home
CWD_PROGRAMS = {"tmux", "screen", "systemd-run", "su", "login", "machinectl", "nsenter", "chroot", "direnv", "sg", "newgrp"}
DATA_RUNNERS = ("xargs", "parallel")  # run what follows once per input word, and once with no words when the input is empty


def _strip_redirects(words):
    """(argv, stdin, extra, tokens) of a command's words: argv without a redirect or its target; stdin what the last redirect of file descriptor 0 makes it (see Cmd), None when none;
    extra the targets taken out, tokens the redirect words themselves in order. Scan keeps a redirect as one word with its target attached (`2>&1`, `<list`) or as an operator word followed by the target, and a heredoc as a lone `<<`
    (it has already taken the delimiter)."""
    argv, extra, tokens, stdin, i = [], [], [], None, 0
    after_amp = False  # `&>` is bash only: in sh it ends the command in the background, so a `<` after it belongs to a command of its own and the search gets no input
    while i < len(words):
        word = words[i]
        i += 1
        start = i - 1
        match = None if word == "<(...)" else REDIR_OP.match(word)
        amp = None if match else (None if word == "<(...)" else REDIR_AMP.match(word))
        if not match and not amp:
            argv.append(word)
            continue
        after_here, after_amp = after_amp, after_amp or bool(amp)
        fd, op, target = ("", "&>", amp.group("arg")) if amp else (match.group("fd"), match.group("op"), match.group("arg"))
        if op.startswith("<<") and op != "<<<":
            stdin = (("other",) if after_here else ("data",)) if fd in ("", "0") else stdin  # a heredoc: the delimiter is gone, nothing follows
            tokens.append(word)
            continue
        if not target and i < len(words):
            target = words[i]
            i += 1
        tokens.extend(words[start:i])
        if op != "<<<":
            extra.append(target)
        reads = op in ("<", "<<<", "<>", "<&")
        if reads and fd not in ("", "0") or not reads and fd != "0":
            continue  # another descriptor, or output: stdin is untouched
        if after_here:
            stdin = ("other",)
        elif op == "<<<":
            stdin = ("data",)
        elif op == "<" and target == "<(...)":
            stdin = ("data",)
        elif op == "<":
            stdin = ("file", target)
        else:
            stdin = ("other",)  # `<>`, `<&N`, `<&-`, `0>f`, `0>&1`
    return argv, stdin, extra, tokens


PLACEHOLDER = re.compile(r"^\{(/|//|\.|/\.)?\}$")


def _exec_words(name, rest, k):
    """The command a `find -exec` or `fd -x` runs: the words after the flag up to its terminator (`;`, `\\;`, or `+` after `{}`), with each `{}` placeholder standing for the first root the
    search names (`.` when it names none), so `find sub -exec rg foo {} \\;` reads as `rg foo sub` and the terminator is not taken for a root."""
    roots = _search_read("find" if name == "find" else "fd", [name] + _strip_redirects(rest[:k])[0]).roots
    stand = roots[0] if roots else "."
    words = []
    for j, w in enumerate(rest[k + 1:]):
        if w in (";", "\\;") or (w == "+" and j and rest[k + j] == "{}"):
            break
        words.append(stand if PLACEHOLDER.match(w) else w)
    return words


def _sets_cwd(argv):
    """True when the program may run its command in a directory of its own: tmux, systemd-run, su, a login shell, `-C DIR`, `--chdir`, `--working-directory`, `WorkingDirectory=`."""
    return _base(argv[0]) in CWD_PROGRAMS or any(re.fullmatch(r"-[Cw]|--(chdir|workdir|working-directory|cwd)(=.*)?|-p?WorkingDirectory=.*|.*WorkingDirectory=.*", w) for w in argv[1:])


def _wrapper_cwd(name, options, cwd, home):
    """The directory a wrapper's own options move the command to: `env -C DIR` / `--chdir DIR` and `sudo -D DIR` / `--chdir DIR`; None when DIR cannot be known, `cwd` when there is none."""
    if name not in ("env", "sudo"):
        return cwd
    where = normalise([(name, "")], options).value("chdir")
    return _resolve(where, cwd, home) if where else cwd


class Block(str):
    """A compound command that is open: its kind (`(`, `{`, `if`, `loop`, `case`, `func(`, `func{`), the directory it was entered in, and what its branches have left behind so far."""

    def __new__(cls, kind, entry=None):
        block = super().__new__(cls, kind)
        block.entry = entry     # the directory when the block opened: it may be the one after it, when the block does not run or no branch matches
        block.body = entry      # an `if`: the directory when its condition is done (a `then` body starts there, and so does an `else` or `elif`)
        block.exits = []        # the directory each finished branch left (an `if` body, a `case` arm)
        block.has_else = False
        return block

    @staticmethod
    def join(places):
        """The directory that is any of `places` (None when one is unknown)."""
        out = places[0]
        for place in places[1:]:
            out = _union(out, place)
        return out


class Walk:
    """Every simple command in the text, nested texts included, with the context each one runs in, and every Scan made on the way."""

    def __init__(self, text, cwd=None, home=None, is_dir=None, depth=0):
        self.home = home or os.path.expanduser("~")
        self.is_dir = is_dir or os.path.isdir  # whether a `cd` target is a directory now: a `;`-joined cd to one surely changes directory
        self.embedded = []  # Cmd: the commands found inside the arguments of a program that is not a searcher (`strace -f rg foo`, `tmux new "rg foo"`); only the home-search rule reads them  # what `~`, `$HOME` and `${HOME}` mean in a `cd` or `git -C` target
        self.notes = []   # (rule, matched, extra) for each use of a rule's way past; refusal() hands them to the caller when nothing in the command is refused
        self.cmds = []    # Cmd: words from the command position (wrappers unwrapped), the assignments before it,
        self.scans = []   # in a polling loop, under run-and-wake, the merge checks run earlier by && (a frozenset), working directory
        self.text = text
        self.mktemps = {}  # variable name -> the mktemp template of the last `VAR=$(mktemp TEMPLATE)` in the text (nested texts included)
        self._text(text, cwd, False, frozenset(), frozenset(), depth)

    def _text(self, text, cwd, loop, under, gated, depth):
        if depth > 8 or not text:
            return
        scan = Scan(text)
        self.scans.append(scan)
        code = text
        for _quoted, body in scan.documents:  # a heredoc body is data (a PR body may quote the fix line), not an assignment
            code = code.replace(body, "")
        for name, args in MKTEMP_ASSIGN.findall(code):
            self.mktemps[name] = _mktemp_template(args)
        loops = []  # one entry per open while/until/for: True when it polls (not a `while read` and not a `for`)
        start = chain = end = cwd  # the directory a new list starts in; the one an `&&` after a `cd` sees; the one a `;` after the list sees
        frames = []  # a `(` saves the three, a `)` brings them back; a `{` saves them and a `}` keeps them unless the group runs in a subshell or the background
        blocks = []  # the compound commands open at this point (Block): "(", "{", "if", "loop", "case", and "func(" and "func{" for the body of a function definition
        functions = set()  # the names this text defines as functions: a call may run anything, so the directory after it is not known
        defining = pending = False  # the last command was the name of a definition `f() ...`; the next block that opens is that function's body
        here_before = cwd
        for index, raw in enumerate(scan.commands):
            tokens = [";" if t == "\n" else t for t in OPS.findall(scan.joins[index])]
            if defining and tokens[:2] == ["(", ")"]:
                tokens = tokens[2:]  # the `()` of a definition is not a subshell
            defining = False
            before, opened, last = None, False, None
            for token in tokens:
                if token == "(":
                    frames.append(("(", start, chain, end))
                    blocks.append(Block("func(" if pending else "(", end))
                    pending = False
                    before, opened = None, True
                elif token == ")":
                    if blocks and blocks[-1] in ("(", "func("):
                        blocks.pop()
                        while frames and frames[-1][0] != "(":
                            frames.pop()
                        if frames:
                            _, start, chain, end = frames.pop()
                    elif blocks and blocks[-1] == "case":
                        start = chain = end = blocks[-1].entry  # the `)` ends a case pattern, which closes nothing; an arm starts where the `case` did
                    before = ";"
                elif token == ";" and last == ";" and blocks and blocks[-1] == "case":
                    blocks[-1].exits.append(end)  # `;;` ends an arm: the next one starts where the `case` did
                    start = chain = end = blocks[-1].entry
                    before, opened = token, False
                else:
                    before, opened = token, False
                last = token
            words = _command_words(raw)
            lead = raw[:len(raw) - len(words)]
            for word in lead:
                top = blocks[-1] if blocks else None
                if word == "then" and top == "if":
                    top.body = end
                elif word in ("else", "elif") and top == "if":
                    top.exits.append(end)  # this branch is done; the next one starts after the condition
                    top.has_else = top.has_else or word == "else"
                    start = chain = end = top.body
            if before in (None, ";", "&"):
                start = chain = end  # a new list begins where the last one may have ended
                at = start
            elif before == "&&":
                at = chain
            elif before == "||":
                at = _union(chain, start)  # it runs when something before it failed: the cd may or may not have happened
            else:
                at = here_before  # a pipeline's members run in the same directory
            here_before = at
            self._nested(scan, lambda n, index=index: n == index, at, loop, under, gated, depth)  # the cwd this command runs in
            opens_function = "function" in lead
            for word in lead:
                if word in ("while", "until"):
                    loops.append(not (word == "while" and words and _base(words[0]) == "read"))
                    blocks.append(Block("loop", end))
                elif word == "for":
                    loops.append(False)
                    blocks.append(Block("loop", end))
                elif word == "done":
                    if loops:
                        loops.pop()
                    block = Walk._close(blocks, "loop")
                    if block is not None:
                        start = chain = end = Block.join([end, block.entry])  # the body may not have run
                elif word == "if":
                    blocks.append(Block("if", end))
                elif word == "fi":
                    block = Walk._close(blocks, "if")
                    if block is not None:
                        start = chain = end = Block.join(block.exits + [end, block.entry] + ([] if block.has_else else [block.body]))
                elif word == "case":
                    blocks.append(Block("case", end))
                elif word == "esac":
                    block = Walk._close(blocks, "case")
                    if block is not None:
                        start = chain = end = Block.join(block.exits + [end, block.entry])
                elif word == "{":
                    frames.append(("{", start, chain, end))
                    blocks.append(Block("func{" if pending else "{", end))
                    pending = False
                elif word == "}":
                    block = blocks.pop() if blocks and blocks[-1] in ("{", "func{") else None
                    if frames and frames[-1][0] == "{":
                        _, saved_start, saved_chain, saved_end = frames.pop()
                        following = self._after(scan, index)
                        if following in ("|", "|&", "&"):
                            start, chain, end = saved_start, saved_chain, saved_end  # `{ cd x; } | cat` and `{ cd x; } &` run in a subshell
                        elif block == "{":
                            start = chain = end = Block.join([end, block.entry])  # a group in a list may not have run: a cd in it is a maybe once it is closed
            if opens_function and words:  # `function f { ... }`: the name, then the body
                functions.add(words[0])
                words = words[1:]
                if words[:1] == ["{"]:
                    words = words[1:]
                    frames.append(("{", start, chain, end))
                    blocks.append(Block("func{", end))
                else:
                    pending = True
            if not words:
                continue
            assigns = tuple(w for w in lead if ASSIGN.match(w))
            gate = gated | self._and_listed(scan, index)
            polling = loop or any(loops)
            seen = frozenset().union(*(Walk._checks(_command_words(c)) for c in scan.commands[:index]))
            piped, group_stdin = self._group(scan, index, raw, lead, tokens, before, opened)
            own = _strip_redirects(raw)[1]
            self._command(words, assigns, polling, under, gate, at, depth, scan, index, seen, piped, own if own is not None else group_stdin)
            name = _base(words[0])
            in_function = any(kind.startswith("func") for kind in blocks)
            if len(words) == 1 and self._after_tokens(scan, index)[:2] == ["(", ")"]:
                functions.add(name)  # `f() { ... }`: a definition runs nothing, and a cd in its body does not run here
                defining, pending = True, True
                continue
            if name in functions and not in_function:
                chain = end = None  # a call may run anything the body holds, a cd among it
                continue
            if name in ("cd", "pushd", "popd", ".", "source", "eval", "exec") and not in_function:
                following = self._after(scan, index)
                if before in PIPE_JOINS or following in PIPE_JOINS or following == "&":
                    continue  # a pipeline member or a background command runs in a subshell: the directory does not change here
                if name in ("cd", "pushd"):
                    target = next((w for w in _strip_redirects(words[1:])[0] if w != "--" and not w.startswith("-") or w == "-"), None)
                    places = _places(at)
                    if target is None:
                        landed = Dirs(self.home) if name == "cd" else None  # a bare `cd` goes home
                    elif places is None:
                        resolved = _resolve(target, None, self.home)  # no base: only a target that stands alone (`~`, `$HOME`, an absolute path) is known
                        landed = Dirs(resolved) if resolved and os.path.isabs(resolved) else None
                    else:
                        found = [_resolve(target, place, self.home) for place in sorted(places)]
                        landed = None if None in found else Dirs(os.path.normpath(found[0]), (os.path.normpath(f) for f in found))
                else:
                    landed = None  # `cd -`, `popd`, a sourced file, `eval` text and `exec` may leave anywhere
                if landed is None:
                    chain = end = None
                    continue
                surely = (before in (None, ";", "&") or "{" in lead) and "!" not in lead and not {"if", "elif", "while", "until"} & set(lead)  # it opens its list (the same subshell, group, body or arm as the search), and not as a condition: nothing before it in that list can stop it running
                exists = all(os.path.normpath(place) == os.path.normpath(self.home) or self.is_dir(place) for place in _places(landed))  # the home directory is there
                if surely:
                    chain = landed
                    end = landed if exists else _union(landed, at)  # a cd to a directory that is there cannot fail, whatever follows it
                else:
                    chain = landed if before == "&&" else _union(landed, at)
                    end = _union(landed, end)
        self._nested(scan, lambda at: at >= len(scan.commands), end, loop, under, gated, depth)

    @staticmethod
    def _close(blocks, kind):
        """A closing word (`fi`, `done`, `esac`) ends the innermost open block of its kind, and any block opened inside it; the block, or None when there was none."""
        while blocks:
            block = blocks.pop()
            if block == kind:
                return block
        return None

    @staticmethod
    def _after_tokens(scan, index):
        """The operators after command `index` as written, brackets included, newlines as `;`."""
        return [";" if t == "\n" else t for t in OPS.findall(Walk._next_ops(scan, index))]

    @staticmethod
    def _after(scan, index):
        """The operator after command `index` (the first one that is not a bracket; `;` at a `)` or the end of the text)."""
        for token in OPS.findall(Walk._next_ops(scan, index)):
            if token == ")":
                return ";"
            if token != "(":
                return ";" if token == "\n" else token
        return ";"

    @staticmethod
    def _next_ops(scan, index):
        """The operators written after command `index`: the join before the next command, or what trails the last one."""
        return scan.joins[index + 1] if index + 1 < len(scan.commands) else getattr(scan, "tail", "")

    def _group(self, scan, index, raw, lead, tokens, before, opened):
        """(piped, stdin) for the command at `index`: whether a pipe is its input, and what a redirect on the group around it makes its input. A command is the pipeline's direct member
        when nothing opens in front of it, or when it is the only command of a `{ }` or `( )` group that is the member: `ps | { rg foo; }` and `ps | (rg foo)` read the pipe, and a
        redirect on the group (`</dev/null`, `< list`) replaces it. Anything else around it (a loop, an `if`, a second command in the group) loses the proof."""
        marks = [w for w in lead if w in SKIP and w != "!"]
        if not marks and not opened:
            return before in PIPE_JOINS, None
        if marks == ["{"] and not opened and index + 1 < len(scan.commands) and scan.commands[index + 1][:1] == ["}"]:
            closing = _strip_redirects(scan.commands[index + 1][1:])[1]
            return before in PIPE_JOINS, closing
        if not marks and opened and tokens[-1:] == ["("]:
            following = OPS.findall(Walk._next_ops(scan, index))
            if following[:1] == [")"]:
                closing = index + 1 < len(scan.commands) and following == [")"] and not _command_words(scan.commands[index + 1])
                member = tokens[-2:-1] in (["|"], ["|&"])
                return member, (_strip_redirects(scan.commands[index + 1])[1] if closing else None)
        return False, None

    def _nested(self, scan, wanted, cwd, loop, under, gated, depth):
        """Scan the $( ) texts whose command index passes `wanted`, in the directory the command around them runs in."""
        for at, inner in zip(scan.nested_at, scan.nested):
            if wanted(at):
                self._text(inner, cwd, loop, under, gated, depth + 1)

    @staticmethod
    def _and_listed(scan, index):
        """The checks that have passed whenever this command runs. A check counts only when this command runs on the check's success: it is the last
        command of its pipeline (a pipe throws its exit status away), the pipeline is not negated (`! check` runs what follows when the check fails), and
        no `||` between the check and this command lets the command run without it. The chain is read from the left as the shell reads it:
        `a && b` keeps what `a` passed and adds `b`, and `a || b` keeps nothing. Anything joined by `;`, `&`, a newline or a bracket is a new chain."""
        start = index
        while start > 0 and _join(scan, start) in CHAIN_JOINS:
            start -= 1
        first = index
        while first > start and _join(scan, first) in PIPE_JOINS:
            first -= 1  # this command may itself be in a pipeline: the checks that count are the ones before the pipeline
        passed, at = set(), start
        while at < first:
            last = at
            while last + 1 < first and _join(scan, last + 1) in PIPE_JOINS:
                last += 1
            joined = _join(scan, at) if at > start else None
            negated = any(_negated(scan, k) for k in range(at, last + 1))
            checks = set() if negated else Walk._checks(_command_words(scan.commands[last]))
            passed = checks if joined is None else (passed | checks if joined == "&&" else set())
            at = last + 1
        if first > start and _join(scan, first) != "&&":
            passed = set()  # this command is the right side of `||`: it runs when what is before it failed
        return frozenset(passed)

    @staticmethod
    def _checks(earlier):
        """What one command checks when it exits 0: CI_GATE for a real `ci-main-status --merge-gate <repo>`, PR_CHECK + N for a real `pr-body-check <repo> N`,
        BODY_FILE + F for each `pr-body-check --body-file F` (which is not a merge check), and the title, pair and comment-file entries."""
        found = set()
        if not earlier:
            return found
        name, args = _base(earlier[0]), earlier[1:]
        if name == "public-text-check":
            read = normalise([("public-text-check", "")], args)
            if not read.unknown and not read.has("visibility"):  # --visibility reads no text, so it checks nothing
                for spec in read.values("file"):
                    surface, _, path = spec.partition("=")
                    if surface == "comment" and path:
                        found.add(PUBLIC_FILE + path + "\0" + (read.value("repo") or "").lower())
        if name == "ci-main-status" and _is_merge_gate(args):
            found.add(CI_GATE)
            gate_pr = normalise([("ci-main-status", "")], args).value("pr")
            if gate_pr:
                found.add(GATE_PR + str(int(gate_pr)))
        elif name == "pr-body-check":
            number = _is_pr_check(args)
            if number:
                found.add(PR_CHECK + number)
            read = normalise([("pr-body-check", "")], args)
            body_file, title = read.value("body-file"), read.value("title")
            if body_file is not None:
                found.add(BODY_FILE + body_file)
            if title is not None:
                found.add(BODY_TITLE + title)
                if body_file is not None:
                    found.add(BODY_PAIR + body_file + "\0" + title)  # one check saw both, not a file from one check and a title from another
        return found

    def _command(self, words, assigns, loop, under, gated, cwd, depth, scan=None, index=None, seen=frozenset(), piped=False, stdin=None):
        argv, own, extra, tokens = _strip_redirects(words)
        if not argv:
            return  # only redirects: no command
        words = argv + tokens  # the command first, its redirects after: `&> out </dev/null rg foo` and `rg foo </dev/null` read the same
        stdin = own if own is not None else stdin
        self.cmds.append(Cmd(words, assigns, loop, under, gated, cwd, seen, piped, tuple(argv), stdin, tuple(extra)))
        name, rest = _base(words[0]), words[1:]
        if "kgate" in [_base(w) for w in rest]:
            rest = rest[:[_base(w) for w in rest].index("kgate")]  # what follows runs on the cluster, not here
        if name == "kgate":
            return
        if name in WRAPPERS:
            rest_argv, _, _, rest_tokens = _strip_redirects(rest)  # `timeout 5 </dev/null rg foo`: the redirect is the wrapper's, and the command it runs inherits it
            command, strings = unwrap(name, rest_argv)
            inner_under = under | {name} if name == "run-and-wake" or (name == "heavy-gate" and "--" in rest_argv[:len(rest_argv) - len(command)]) else under
            for text in strings:
                self._text(text, cwd, loop, inner_under, gated, depth + 1)
            if name not in STDIN_PASSES:
                self._embedded([name] + rest_argv, cwd, depth, texts_only=True, raw=words)  # `script -qc "rg foo" /dev/null` holds its command as one word, and `script -qc '2>/dev/null rg foo' /dev/null` opens like a redirect
            if command:
                if " " in command[0] or "\n" in command[0]:  # watch "sleep 1": the one argument is a whole command line
                    self._text(command[0], cwd, loop, inner_under, gated, depth + 1)
                options = rest_argv[:len(rest_argv) - len(command)]
                more = tuple(w for w in options if ASSIGN.match(w))
                keeps = name in STDIN_PASSES  # only these hand their own stdin on to the command; `xargs` hands it paths (or none), `script` and `unbuffer` a terminal, and any other program is not known to keep it
                self._command(list(command) + rest_tokens + ([] if keeps else [NO_INPUT]), assigns + more, loop, inner_under, gated, _wrapper_cwd(name, options, cwd, self.home), depth + 1,
                              piped=piped and keeps, stdin=stdin if keeps else None)
        if name not in WRAPPERS and name not in SHELLS and name not in HOME_SEARCHERS and name not in INERT and name not in LOCAL_ONLY_NOT and name not in ("mise", "eval", "cd", "pushd", "popd", "find", "fd"):
            self._embedded(argv, cwd, depth, raw=words)
        if name == "mise":
            self._mise(rest, assigns, loop, under, gated, cwd, depth)
        if name in ("find", "fd"):
            for k, w in enumerate(rest):
                if w in ("-exec", "-execdir", "-ok", "-okdir", "-x", "--exec") and k + 1 < len(rest):
                    inherits = name == "find"  # find runs the command with find's own stdin (a pipe or a file it was given); fd's is not known, so it proves nothing
                    self._command(_exec_words(name, rest, k), assigns, loop, under, gated, cwd, depth + 1, piped=piped and inherits, stdin=stdin if inherits else None)
        if name in SHELLS:
            self._text(shell_script(words), cwd, loop, under, gated, depth + 1)
            if scan is not None and index in scan.bodies:  # heredoc fed to a shell
                self._text(scan.bodies[index], cwd, loop, under, gated, depth + 1)
        if name == "eval":
            self._text(" ".join(rest), cwd, loop, under, gated, depth + 1)

    def _embedded(self, argv, cwd, depth, texts_only=False, raw=None):
        """A program the rules do not know may start a search: `strace -f rg foo`, `uv run rg foo`, `tmux new "rg foo"`. A word whose name is a searcher is read as that search with the rest of the
        words as its own; a word that holds a command line (spaces, `;`, `|`, `&`) is read as a text. Neither is given the program's input, and a program that sets its own directory
        (`tmux -c`, `systemd-run --working-directory`, `su -`) makes the directory unknown. The commands go to `embedded`, which only the home-search rule reads."""
        if depth > 6:
            return
        where = None if _sets_cwd(argv) else cwd
        for k, word in enumerate(argv[1:], 1):
            if not texts_only and not word.startswith("-") and _base(word) in HOME_SEARCHERS:
                self._sub(" ".join(shlex.quote(w) for w in argv[k:]), where, depth)
                break
        for word in (raw or argv)[1:]:  # a quoted command line that opens like a redirect (`'2>/dev/null rg foo'`) was taken out of argv as one, so the words as written are read too
            if len(word) < 4000 and re.search(r"[\s;|&]", word):
                self._sub(word, where, depth)

    def _sub(self, text, cwd, depth):
        sub = Walk(text, cwd, self.home, self.is_dir, depth + 1)
        self.embedded.extend(sub.cmds + sub.embedded)

    def _mise(self, rest, assigns, loop, under, gated, cwd, depth):
        """`mise exec [TOOL@VERSION]... -- COMMAND` and `mise exec -c 'SHELL TEXT'` (also `mise x`) run the command that follows: read it like a wrapper's."""
        top = normalise([("mise", "")], rest, until_positional=True)
        if not top.positional or top.positional[0] not in ("exec", "x"):
            return
        split = top.tail.index("--") if "--" in top.tail else len(top.tail)
        text = normalise([("mise", "exec")], top.tail[:split]).value("command")
        if text:
            self._text(text, cwd, loop, under, gated, depth + 1)
        if top.tail[split + 1:]:
            self._command(top.tail[split + 1:], assigns, loop, under, gated, cwd, depth + 1)


MKTEMP_ASSIGN = re.compile(r"(?<![\w$])([A-Za-z_]\w*)=[\"']?(?:\$\(|`)\s*mktemp\b([^)`]*)")


def _mktemp_template(args):
    """The template word of `mktemp ARGS` (its options skipped), else the default `tmp.XXXXXXXXXX`."""
    read = normalise([("mktemp", "")], args.replace('"', " ").replace("'", " ").split())
    return read.positional[0] if read.positional else "tmp.XXXXXXXXXX"


def _resolve(target, cwd, home):
    """The directory a `cd` goes to, or None when it cannot be known here (a variable other than $HOME, `-`, no argument)."""
    if not target or target == "-":
        return None
    for form in ("${HOME}", "$HOME"):
        if target == form or target.startswith(form + "/"):
            target = home + target[len(form):]
    if target == "~" or target.startswith("~/"):
        target = home + target[1:]
    elif target.startswith("~"):
        target = os.path.expanduser(target)
    if "$" in target or "`" in target:
        return None
    return target if os.path.isabs(target) or not cwd else os.path.join(cwd, target)


def _is_merge_gate(args):
    """True for `--merge-gate <repo>` with an optional `--pr N` and `--owner-approved ASK` (the words after ci-main-status): one repo, no `--tip`, no `--all`, no other flag.
    `--owner-approved` is Michael's answered ask for the PR: the tool asks the ledger and refuses unless that ask names this PR, so the hook needs no check of its own."""
    read = normalise([("ci-main-status", "")], args)
    if not read.has("merge-gate") or read.unknown or set(read.names()) - {"merge-gate", "pr", "owner-approved"}:
        return False
    if read.has("pr") and not (read.value("pr") or "").isdigit():
        return False
    return len(read.positional) == 1


def _is_pr_check(args):
    """The PR number of a real `pr-body-check <repo> <pr>` (the words after pr-body-check: two plain words, and at most `--owner-approved ASK`), else None."""
    read = normalise([("pr-body-check", "")], args)
    if not read.unknown and set(read.names()) <= {"owner-approved"} and len(read.positional) == 2 and read.positional[1].isdigit():
        return str(int(read.positional[1]))
    return None


# --- flag tables: begin. The ONLY place a flag of gh, git, docker, kubectl, grep and the like is named. Every rule and the and-list code read a command's flags
# through `normalise` / `gh_command` below, from FLAG_ROWS; none reads one by hand. A row lists a command's flags as `s:long` (a short and a long flag), `long`, or
# `s:` (a short flag only, read under its letter); a trailing `=` means the flag takes a value (`==`: two words, `jq --arg NAME VALUE`), a trailing `?` a value that can
# only be attached (`--color=auto`, `-S<key>`). The gh rows are the gh wrapper's FLAGS rows word for word (scripts/gh-wrapper, generated from the installed gh by
# scripts/leak-guard-gh-flags); tests/agent-kill-guard/test_flag_normaliser.py compares them, because a hook cannot import the wrapper (it is an extensionless script
# installed apart from the hooks). A flag a gated command carries that its row does not list refuses the command: add it to the row, or regenerate the wrapper's table. A flag before the gh group or
# before the `pr` verb is different: only `-R`/`--repo` (and `-h`, `--version`) are read there, any other refuses the command, because its value may be taken for the verb.
FLAG_ROWS = {
    ("gh", ""): "R:repo=,h:help,version",  # before the group: `gh -R o/r pr merge`, `gh --version`. The only flags read there: gh takes any other flag before the verb
                                          # with a value this table cannot size, so the verb cannot be told (see `gh_command`, `_flag_before_verb`)
    ("pr", ""): "R:repo=,h:help",
    ("issue", ""): "R:repo=,h:help",
    ("issue", "create"): "a:assignee=,attach=,blocked-by=,blocking=,b:body=,F:body-file=,e:editor,l:label=,m:milestone=,parent=,p:project=,recover=,T:template=,t:title=,type=,w:web,h:help,R:repo=",
    ("issue", "edit"): "add-assignee=,add-blocked-by=,add-blocking=,add-label=,add-project=,add-sub-issue=,attach=,b:body=,F:body-file=,m:milestone=,parent=,remove-assignee=,remove-blocked-by=,remove-blocking=,remove-label=,remove-milestone,remove-parent,remove-project=,remove-sub-issue=,remove-type,t:title=,type=,h:help,R:repo=",
    ("pr", "create"): "a:assignee=,attach=,B:base=,b:body=,F:body-file=,d:draft,dry-run,e:editor,f:fill,fill-first,fill-verbose,H:head=,l:label=,m:milestone=,no-maintainer-edit,p:project=,recover=,r:reviewer=,T:template=,t:title=,w:web,h:help,R:repo=",
    ("pr", "edit"): "add-assignee=,add-label=,add-project=,add-reviewer=,attach=,B:base=,b:body=,F:body-file=,m:milestone=,remove-assignee=,remove-label=,remove-milestone,remove-project=,remove-reviewer=,t:title=,h:help,R:repo=",
    ("pr", "comment"): "attach=,b:body=,F:body-file=,create-if-none,delete-last,edit-last,e:editor,w:web,yes,h:help,R:repo=",
    ("pr", "review"): "a:approve,b:body=,F:body-file=,c:comment,r:request-changes,h:help,R:repo=",
    ("issue", "comment"): "attach=,b:body=,F:body-file=,create-if-none,delete-last,edit-last,e:editor,w:web,yes,h:help,R:repo=",
    ("public-text-check", ""): "repo=,title=,file=,commits=,git-dir=,pr=,caller=,visibility,help",  # a python script: long flags only
    ("pr", "merge"): "admin,A:author-email=,auto,b:body=,F:body-file=,d:delete-branch,disable-auto,match-head-commit=,m:merge,r:rebase,s:squash,t:subject=,h:help,R:repo=",
    ("api", ""): "allow-escape-sequences,cache=,F:field=,H:header=,hostname=,i:include,input=,q:jq=,X:method=,paginate,p:preview=,f:raw-field=,silent,slurp,t:template=,verbose,h:help",
    ("pr-body-check", ""): "body-file=,claims-out=,commits-file=,diff-file=,files-file=,head=,pr=,repo=,base=,skip-intent-review,title=,owner-approved=",  # a node script: long flags only (node parseArgs)
    ("git", ""): "C:=,c:=,git-dir=,work-tree=,namespace=,super-prefix=,config-env=,exec-path?,html-path,man-path,info-path,p:paginate,P:no-pager,no-replace-objects,bare,"
                 "literal-pathspecs,glob-pathspecs,noglob-pathspecs,icase-pathspecs,no-optional-locks,no-lazy-fetch,list-cmds=,v:version,h:help",
    ("git", "merge"): "n:,stat,summary,log?,squash,commit,e:edit,cleanup=,ff,ff-only,rerere-autoupdate,verify-signatures,s:strategy=,X:strategy-option=,m:message=,F:file=,"
                      "into-name=,v:verbose,q:quiet,abort,quit,continue,allow-unrelated-histories,progress,S:gpg-sign?,autostash,overwrite-ignore,signoff,verify,no-verify,h:help",
    ("git", "reset"): "q:quiet,no-refresh,refresh,mixed,soft,hard,merge,keep,recurse-submodules?,p:patch,N:intent-to-add,pathspec-from-file=,pathspec-file-nul,h:help",
    ("git", "branch"): "v:verbose,q:quiet,t:track?,u:set-upstream-to=,unset-upstream,color?,r:remotes,contains=,no-contains=,abbrev?,a:all,d:delete,D:,m:move,M:,omit-empty,"
                       "c:copy,C:,l:list,show-current,create-reflog,edit-description,f:force,merged=,no-merged=,column?,sort=,points-at=,i:ignore-case,recurse-submodules,format=,h:help",
    ("git", "stash"): "h:help",
    ("docker", ""): "D:debug,H:host=,l:log-level=,tls,tlscacert=,tlscert=,tlskey=,tlsverify,v:version,h:help,config=,c:context=",
    ("docker", "compose"): "all-resources,ansi=,compatibility,dry-run,env-file=,f:file=,parallel=,profile=,progress=,project-directory=,p:project-name=,verbose,h:help",
    ("docker", "buildx"): "builder=,D:debug,h:help",
    ("docker", "builder"): "h:help",
    ("docker", "container"): "h:help",
    ("docker", "image"): "h:help",
    ("docker-compose", ""): "all-resources,ansi=,compatibility,dry-run,env-file=,f:file=,parallel=,profile=,progress=,project-directory=,p:project-name=,verbose,h:help,"
                            "H:host=,c:context=,log-level=,tls,tlscacert=,tlscert=,tlskey=,tlsverify,skip-hostname-check,no-ansi,v:version",
    ("kubectl", ""): "context=,kubeconfig=",
    ("k9s", ""): "context=,kubeconfig=",
    ("helm", ""): "kube-context=,kubeconfig=",
    ("ci-main-status", ""): "merge-gate,pr=,tip,all,owner-approved=",
    # loop-engine: its parser takes every option in any position, before or after the verb, and takes more than its help lists (read from its source and run on a catalog that does not exist):
    # `-d`, `--db`, `--database-path` for the catalog, `-c`, `--config-path`, `--provider-config` for the config, and `--run`, `--run-id` or `--id` for the run id. The engine's own
    # `--override JSON` is not the hook's way past (BASH_ENGINE_OVERRIDE).
    ("loop-engine", ""): ("j:json,machine-readable,human,compact,view=,format=,output=,d:db=,database=,database-path=,c:config=,config-path=,provider-config=,timeout-ms=,provider-timeout-ms=,"
                          "provider-timeout=,h:help,V:version,provider=,input=,initial-input=,lifecycle=,label=,kind=,context-kind=,data=,context-data=,record-id=,event=,advice-exception=,"
                          "override=,run=,run-id=,id="),
    # chezmoi: the persistent flags (before or after the subcommand) and the local flags of the three subcommands the apply rule reads (`chezmoi <sub> --help`).
    ("chezmoi", ""): ("age-recipient=,age-recipient-file=,cache=,color=,c:config=,config-format=,debug,D:destination=,n:dry-run,error-on-conflict,force,interactive,k:keep-going,"
                      "less-interactive,mode=,no-pager,no-tty,o:output=,override-data=,override-data-file=,persistent-state=,progress=,R:refresh-externals?,skip-secrets,"
                      "S:source=,source-path,use-builtin-age=,use-builtin-diff,use-builtin-git=,v:verbose,W:working-tree=,h:help,version"),
    ("chezmoi", "apply"): "x:exclude=,i:include=,init,P:parent-dirs,r:recursive",
    ("chezmoi", "update"): "a:apply,x:exclude=,i:include=,init,P:parent-dirs,recurse-submodules,r:recursive",
    ("chezmoi", "init"): ("a:apply,branch=,C:config-path=,data,d:depth=,x:exclude=,git-lfs,g:guess-repo-url,i:include=,one-shot,prompt,promptBool=,promptChoice=,promptDefaults,promptInt=,"
                          "promptMultichoice=,promptString=,p:purge,P:purge-binary,recurse-submodules,revision=,ssh,tag="),
    ("mise", ""): "C:cd=,E:env=,j:jobs=,q:quiet,v:verbose,y:yes,no-config,no-env,no-hooks,raw,locked,silent,h:help",
    ("mise", "exec"): "c:command=,j:jobs=,allow-env=,allow-net=,allow-read=,allow-write=,deny-all,deny-env,deny-net,deny-read,deny-write,fresh-env,no-deps,raw,secrets=,secrets-all,"
                      "h:help,q:quiet,v:verbose,y:yes,locked,silent",
    ("mktemp", ""): "p:tmpdir=,suffix=",
    ("js", ""): "C:cwd=,F:filter=,w:workspace=,prefix=,dir=",  # npm, pnpm, yarn, bun: the options before the subcommand that take a value
    # Python suite runs (the heavy rule). Only the flags that take a value are listed, as for grep: the rule needs to know which words are values, not names or files.
    ("python", ""): "m:=,c:=,W:=,X:=,check-hash-based-pycs=",  # the interpreter's options before the script or `-m module`
    ("unittest", ""): "v:verbose,q:quiet,f:failfast,c:catch,b:buffer,k:=,durations=,locals,color",  # `python -m unittest`: every option it has; the rest are test names or `discover`
    ("pytest", ""): "k:=,m:=,p:=,c:=,o:=,W:=,n:=,r:=,deselect=,ignore=,ignore-glob=,maxfail=,rootdir=,confcutdir=,tb=,basetemp=,junitxml=,import-mode=,capture=,durations=",
    ("test-changed", ""): "list,slow,h:help",  # scripts/test-changed in this repo
    ("jobs", ""): "j:jobs=",  # any command's parallelism flag, read to catch `--jobs 6` over a test folder
    ("sh", ""): "c:=,o:=,O:=",  # sh, bash, zsh: the options before the script that take a value
    ("find", ""): "H:,L:,P:,x:,s:,E:,X:,D:=,O:=",  # find and bfs: the options that may come before the roots (the rest are expression primaries)
    # fd and rg are listed in full, value flags and the others, from `rg --help` (ripgrep 14.1.1) and fd's src/cli.rs (v10.5.2), because the home-search rule fails closed on a flag it does not
    # know: a value flag it did not know would hand its value to the pattern or the root slot. `-x`/`-X` run a command and take the rest of the words (the walker reads that command).
    ("env", ""): "C:chdir=,u:unset=,i:ignore-environment,0:null,S:split-string=,v:debug",  # only chdir is read (the directory the command runs in); the rest keep the options before it from hiding it
    ("sudo", ""): "D:chdir=,u:user=,g:group=,E:preserve-env,H:set-home,i:login,s:shell,n:non-interactive,b:background,k:reset-timestamp,P:preserve-groups,A:askpass,S:stdin,h:host=",
    ("fd", ""): ("H:hidden,no-hidden,I:no-ignore,ignore,no-ignore-vcs,ignore-vcs,no-require-git,require-git,no-ignore-parent,ignore-parent,no-global-ignore-file,u:unrestricted,s:case-sensitive,i:ignore-case,"
                 "g:glob,regex,F:fixed-strings,literal,exact,a:absolute-path,relative-path,l:list-details,L:follow,dereference,no-follow,p:full-path,0:print0,prune,q:quiet,has-results,1:max-one-result,show-errors,"
                 "one-file-system,mount,xdev,h:help,V:version,x:exec,X:exec-batch,strip-cwd-prefix?,gen-completions?,hyperlink?,hyper?,"
                 "and=,d:max-depth=,maxdepth=,min-depth=,mindepth=,exact-depth=,E:exclude=,t:type=,e:extension=,S:size=,changed-within=,change-newer-than=,newer=,changed-after=,changed-before=,"
                 "change-older-than=,older=,o:owner=,format=,batch-size=,ignore-file=,c:color=,j:threads=,max-buffer-time=,max-results=,C:base-directory=,path-separator=,search-path=,ignore-contain="),
    # grep, rg, sed, awk, jq, yq: only the flags that take a value are listed (any other is read as one that does not), because the file reader needs to know which
    # words are values, not files. `regexp`, `file`, `expression`, `from-file` are the ones that supply the pattern or script, so every operand is a file (FILE_SUPPLIERS).
    ("grep", ""): "l:files-with-matches,L:files-without-match,c:count,q:quiet,silent,e:regexp=,f:file=,m:max-count=,A:after-context=,B:before-context=,C:context=,d:directories=,D:devices=,include=,exclude=,exclude-dir=,exclude-from=,label=",
    ("rg", ""): ("e:regexp=,f:file=,pre=,pre-glob=,z:search-zip,s:case-sensitive,crlf,dfa-size-limit=,E:encoding=,engine=,F:fixed-strings,i:ignore-case,v:invert-match,x:line-regexp,m:max-count=,mmap,"
                 "U:multiline,multiline-dotall,no-unicode,null-data,P:pcre2,regex-size-limit=,S:smart-case,stop-on-nonmatch,a:text,j:threads=,w:word-regexp,auto-hybrid-regex,no-pcre2-unicode,binary,"
                 "L:follow,g:glob=,glob-case-insensitive,iglob=,ignore-file=,ignore-file-case-insensitive,d:max-depth=,maxdepth=,max-filesize=,no-follow-any,no-ignore,no-ignore-dot,no-ignore-exclude,"
                 "no-ignore-files,no-ignore-global,no-ignore-parent,no-ignore-vcs,no-require-git,one-file-system,t:type=,T:type-not=,type-add=,type-clear=,u:unrestricted,A:after-context=,"
                 "B:before-context=,block-buffered,b:byte-offset,color=,colors=,column,C:context=,context-separator=,field-context-separator=,field-match-separator=,heading,h:help,hostname-bin=,"
                 "hyperlink-format=,include-zero,line-buffered,n:line-number,N:no-line-number,M:max-columns=,max-columns-preview,0:null,print0,o:only-matching,path-separator=,passthru,passthrough,p:pretty,q:quiet,"
                 "r:replace=,sort=,sortr=,trim,vimgrep,H:with-filename,I:no-filename,sort-files,c:count,count-matches,l:files-with-matches,files-without-match,json,debug,no-ignore-messages,no-messages,"
                 "stats,trace,files,generate=,no-config,pcre2-version,type-list,V:version,.:hidden,no-hidden,ignore,ignore-dot,ignore-exclude,ignore-files,ignore-global,ignore-messages,ignore-parent,ignore-vcs,"
                 "messages,require-git,unicode,pcre2-unicode,no-auto-hybrid-regex,no-binary,no-block-buffered,no-byte-offset,no-column,no-context-separator,no-crlf,no-encoding,no-fixed-strings,no-follow,"
                 "no-glob-case-insensitive,no-heading,no-ignore-file-case-insensitive,no-include-zero,no-invert-match,no-json,no-line-buffered,no-max-columns-preview,no-mmap,no-multiline,"
                 "no-multiline-dotall,no-one-file-system,no-pcre2,no-pre,no-search-zip,no-sort-files,no-stats,no-text,no-trim"),
    ("sed", ""): "i:in-place?,e:expression=,f:file=,l:line-length=",
    ("awk", ""): "f:file=,v:assign=,F:field-separator=",
    ("jq", ""): "f:from-file=,L:=,arg==,argjson==,slurpfile==,rawfile==,indent=",
    ("yq", ""): "p:input-format=,o:output-format=,I:indent=,f:from-file=",
}
FILE_SUPPLIERS = {"regexp", "file", "expression", "from-file"}
# --- flag tables: end


class Argv:
    """What `normalise` read: `flags` is a list of (long name, value or None, spelling as typed) in order (a short flag reads under its long name, or its letter when it has
    none); `positional` the words that are not flags; `unknown` the spellings the row does not list; `tail` the words after the first positional when reading stopped there, and
    `consumed` the index of that positional in the words given."""
    def __init__(self, flags, positional, unknown, tail, consumed):
        self.flags, self.positional, self.unknown, self.tail, self.consumed = flags, positional, unknown, tail, consumed

    def values(self, name):
        return [v for n, v, _ in self.flags if n == name and v is not None]

    def value(self, name):
        """The value of the last `name` flag, as gh and git take it when a flag is repeated; None when it is absent or has no value."""
        found = self.values(name)
        return found[-1] if found else None

    def has(self, name):
        return any(n == name for n, _, _ in self.flags)

    def names(self):
        return [n for n, _, _ in self.flags]


_TABLES = {}


def _table(*keys):
    """The flags of the FLAG_ROWS rows `keys`, as ({long name: (short, words taken, attached value only)}, {short: long name}). Cached."""
    if keys not in _TABLES:
        longs, shorts = {}, {}
        for key in keys:
            for token in filter(None, FLAG_ROWS[key].split(",")):
                short, colon, rest = token.partition(":")
                if not colon:
                    short, rest = None, token
                name = rest.rstrip("=?") or short
                takes, optional = rest.count("="), rest.endswith("?")
                longs[name] = (short, takes, optional)
                if short:
                    shorts[short] = name
        _TABLES[keys] = (longs, shorts)
    return _TABLES[keys]


def _flag_at(table, args, i):
    """The flags the word args[i] starts and the words used, as (flags, unknown spellings, used), else None when the word is not a flag. A cluster of short flags gives several."""
    word = args[i]
    if not word.startswith("-") or word == "-":
        return None
    longs, shorts = table
    if word.startswith("--"):
        name, eq, attached = word[2:].partition("=")
        spec = longs.get(name)
        if spec is None and name.startswith("no-") and name[3:] in longs and not longs[name[3:]][1]:
            return [(name, None, word)], [], 1  # `--no-verbose`: the negation of a flag that takes no value
        if spec is None:
            return [(name, attached if eq else None, word)], [word.partition("=")[0]], 1
        takes, optional = spec[1], spec[2]
        if eq:
            return [(name, attached, word)], [], 1
        if not takes or optional:
            return [(name, None, word)], [], 1
        return ([(name, args[i + 1], word)], [], 1 + takes) if i + takes < len(args) else ([(name, None, word)], [], 1)
    found, unknown, j = [], [], 1
    while j < len(word):
        name = shorts.get(word[j])
        spelling = "-" + word[j]
        if name is None:
            found.append((word[j], None, spelling))
            unknown.append(spelling)
            j += 1
            continue
        takes, optional = longs[name][1], longs[name][2]
        if not takes:
            found.append((name, None, spelling))
            j += 1
            continue
        rest = word[j + 1:]
        if rest:
            found.append((name, rest[1:] if rest.startswith("=") else rest, spelling))
            return found, unknown, 1
        if optional or i + takes >= len(args):
            found.append((name, None, spelling))
            return found, unknown, 1
        found.append((name, args[i + 1], spelling))
        return found, unknown, 1 + takes
    return found, unknown, 1


def normalise(keys, args, until_positional=False):
    """Read `args` (the words after the command name) against the FLAG_ROWS rows `keys`: an Argv. It accepts every spelling the tools' flag libraries accept: `--x v`, `--x=v`,
    `-x v`, `-xv`, `-x=v`, a cluster of short flags (`-dt v`), and `--` ends the flags. With `until_positional` it stops at the first word that is not a flag (a subcommand) and
    puts the rest in `tail`."""
    table = _table(*keys)
    flags, positional, unknown, i = [], [], [], 0
    consumed, tail = len(args), []
    while i < len(args):
        if args[i] == "--":
            positional += args[i + 1:]
            break
        read = _flag_at(table, args, i)
        if read is None:
            positional.append(args[i])
            if until_positional:
                consumed, tail = i, args[i + 1:]
                break
            i += 1
        else:
            flags += read[0]
            unknown += read[1]
            i += read[2]
    return Argv(flags, positional, unknown, tail, consumed)


class GhCommand:
    """A parsed `gh` command: `group` and `verb` (`pr`, `merge`; `api`, ``), `argv` every flag of it read against the rows for that command, `operands` the words after the verb,
    `before_verb` the first flag before the group or (for `pr`) before the verb that the `gh` and `pr` rows do not list, else None. Such a flag may take a value, so the word after it
    may be the group or the verb and the command cannot be told: a gated rule refuses it (`_flag_before_verb`)."""
    def __init__(self, group, verb, argv, operands, before_verb=None):
        self.group, self.verb, self.argv, self.operands, self.before_verb = group, verb, argv, operands, before_verb


GH_VERB_ALIAS = {"new": "create"}  # `gh pr new` is `gh pr create`


def gh_command(args):
    """The GhCommand for the words after `gh`, else None when there is no command. Flags between `gh` and the group, and between the group and the verb, are read (`gh pr -R o/r merge 5`)
    and kept in `argv` with the rest."""
    first = normalise([("gh", "")], args, until_positional=True)
    if not first.positional:
        return None
    group = first.positional[0]
    keys, verb, before = [("gh", "")], "", list(first.unknown)
    if group == "api":
        keys.append(("api", ""))
    elif group in ("pr", "issue"):
        second = normalise([("gh", ""), (group, "")], first.tail, until_positional=True)
        verb = GH_VERB_ALIAS.get(second.positional[0], second.positional[0]) if second.positional else ""
        before += second.unknown
        keys += [(group, "")] + ([(group, verb)] if (group, verb) in FLAG_ROWS else [])
    argv = normalise(keys, first.tail)
    argv.flags, argv.unknown = first.flags + argv.flags, first.unknown + argv.unknown
    if group == "api":
        return GhCommand(group, "", argv, argv.positional, before[0] if before else None)
    if group in ("pr", "issue"):  # gh itself fails on an `issue` flag it does not know before the verb, so only `pr` reports one (`before_verb`)
        return GhCommand(group, verb, argv, argv.positional[1:], before[0] if before and group == "pr" else None)
    verb = argv.positional[0] if argv.positional else ""
    return GhCommand(group, verb, argv, argv.positional[1:], before[0] if before else None)


def _spelled(command, name):
    """How a flag of the table is written when a message shows it: its short name, else its long name."""
    short = _table(command)[0][name][0]
    return "-" + short if short else "--" + name


UNKNOWN_FLAG = (
    "`%s` carries a flag this hook's table does not know (`%s`), so the hook cannot tell what the command does and refuses it. Add the flag to the `%s` row of FLAG_ROWS in "
    "dot_local/share/agent-harness/hooks/bash_rules.py (for gh, copy the row from the gh wrapper's FLAGS: scripts/leak-guard-gh-flags regenerates it), then run the command again."
)


BEFORE_VERB = (
    "`gh` has a flag before its subcommand (`%s`) that this hook cannot read: gh may take the next word as that flag's value, so the hook cannot tell whether the command is "
    "`gh pr merge`, `gh pr edit` or `gh pr create`, and it refuses the command. Put the flag after the subcommand (`gh pr edit 5 -t T`); only `-R owner/repo` / `--repo` may come before it."
)


def _flag_before_verb(gh):
    """The refusal for a gh command with a flag before its group or its `pr` verb that the hook cannot read (`gh pr -t T edit 5`, `gh -x pr merge 5`), else None. It fails closed: the
    word after such a flag may be the verb, so the rules would never see `edit` or `merge`. The log line names the flag, not any value."""
    if gh is None or gh.before_verb is None:
        return None
    flag = gh.before_verb.partition("=")[0]
    refusal = Matched(BEFORE_VERB % flag, "gh")
    refusal.log = {"reason": "flag before the gh subcommand", "flag": flag}
    return refusal


def _unknown_refusal(command, argv, row):
    """The refusal for a gated command whose flags the table does not list, else None. The log line names the flag without any value attached to it."""
    if not argv.unknown:
        return None
    flag = argv.unknown[0]
    refusal = Matched(UNKNOWN_FLAG % (command, flag, row), command)
    refusal.log = {"reason": "flag not in FLAG_ROWS", "flag": flag}
    return refusal


def _unescaped_backtick(body):
    i = 0
    while i < len(body):
        if body[i] == "\\":
            i += 2
        elif body[i] == "`":
            return True
        else:
            i += 1
    return False


def poll_rule(walk, ctx):
    if ctx.tool == "Monitor":
        return None
    for cmd in walk.cmds:
        if cmd.loop and "run-and-wake" not in cmd.under and _base(cmd.words[0]) == "sleep":
            return POLL
    return None


def heredoc_rule(walk, ctx):
    for scan in walk.scans:
        for quoted, body in scan.documents:
            if not quoted and _unescaped_backtick(body):
                return HEREDOC
    return None


def _current_context(text):
    match = re.search(r"^current-context:[ \t]*(.*?)[ \t]*$", text or "", re.M)
    value = match.group(1).split(" #")[0].strip().strip("'\"") if match else ""
    return value or None


def _kubectx(args):
    if any(a.startswith("-") and a != "-" for a in args) or not args or "=" in args[0]:
        return None  # a listing, a rename or a delete: no switch
    if args[0] != HOMELAB:
        return kube_message("`kubectx %s`" % args[0], "Switch only to `%s`." % HOMELAB)
    return None


def _kube_command(name, cmd, ctx):
    args = cmd.words[1:]
    if name == "kubectx":
        return _kubectx(args)
    flag = "--" + KUBE_CONTEXT_FLAG[name]
    if name == "kubectl" and "config" in args:
        after = [a for a in args[args.index("config") + 1:] if not a.startswith("-")]
        if after and after[0] == "use-context":
            if len(after) > 1 and after[1] != HOMELAB:
                return kube_message("`kubectl config use-context %s`" % after[1], "Switch only to `%s`." % HOMELAB)
        return None  # the other `kubectl config` subcommands reach no cluster
    read = normalise([(name, "")], args)
    chosen = read.value(KUBE_CONTEXT_FLAG[name])
    if chosen is not None:
        return None if chosen == HOMELAB else kube_message("`%s %s`" % (flag, chosen), "Use `%s %s`." % (flag, HOMELAB))
    here = cmd.cwd or ""
    reader = ctx.read_file or read_file
    kubeconfig = read.value("kubeconfig")
    inline = [w[len("KUBECONFIG="):] for w in cmd.assigns if w.startswith("KUBECONFIG=")]
    if kubeconfig is not None:
        if "$" in kubeconfig or "`" in kubeconfig:
            return None  # the shell fills it in at run time; the hook cannot read it
        text = reader(os.path.join(here, os.path.expanduser(kubeconfig)))
        if text is None:
            return kube_message("`--kubeconfig %s`, which is not a file on this machine," % kubeconfig,
                                "Add `%s %s`." % (flag, HOMELAB))
        current = _current_context(text)
    else:
        listed = inline[-1] if inline else (ctx.env or {}).get("KUBECONFIG") or "~/.kube/config"
        current = None
        for path in listed.split(":"):
            current = _current_context(reader(os.path.join(here, os.path.expanduser(path)))) if path else None
            if current:
                break
    if current and current != HOMELAB:
        return kube_message("%s with current context `%s`" % (name, current), "Add `%s %s`." % (flag, HOMELAB))
    return None


def kube_rule(walk, ctx):
    if ctx.profile != "personal":
        return None
    for cmd in walk.cmds:
        name = _base(cmd.words[0])
        if name in KUBE_CONTEXT_FLAG or name == "kubectx":
            message = _kube_command(name, cmd, ctx)
            if message:
                return message
    return None


def merge_rule(walk, ctx):
    if ctx.profile not in GATE_PROFILES:
        return None
    for cmd in walk.cmds:
        gh = gh_command(cmd.words[1:]) if _base(cmd.words[0]) == "gh" else None
        if _flag_before_verb(gh):
            return _flag_before_verb(gh)
        if gh is None or (gh.group, gh.verb) != ("pr", "merge"):
            continue
        refused = _unknown_refusal("gh pr merge", gh.argv, "pr merge")
        if refused:
            return refused
        repo = gh.argv.value("repo")
        if repo is None:
            repo = (ctx.origin_of or origin_of)(cmd.cwd)
        if repo and HOMELAB_REPO.search(repo):
            return _merge_refusal(MERGE_HOMELAB, "homelab merge goes through its merge script")  # before the gates: the chained form skips the homelab RED-line check, so it is no way through
        checked = {e[len(PR_CHECK):] for e in cmd.gated if e.startswith(PR_CHECK)}
        if CI_GATE not in cmd.gated or not checked:
            return _merge_refusal(MERGE_BARE.replace(MERGE_PR, _merge_pr(ctx)),
                                  MERGE_UNGUARDED if (CI_GATE in cmd.seen and CI_GATE not in cmd.gated) or (not checked and any(e.startswith(PR_CHECK) for e in cmd.seen)) else MERGE_MISSING)
        merged = _pr_number(gh)  # None when it names a branch or no PR: the hook cannot see which
        if merged and str(int(merged)) not in checked:
            return _merge_refusal(MERGE_OTHER_PR % (" and ".join(sorted(checked, key=int)), merged) + MERGE_BARE.replace(MERGE_PR, _merge_pr(ctx)), "the check names another pull request")
        gated_prs = {e[len(GATE_PR):] for e in cmd.gated if e.startswith(GATE_PR)}
        if merged and gated_prs and str(int(merged)) not in gated_prs:
            return _merge_refusal(MERGE_OTHER_GATE % (" and ".join(sorted(gated_prs, key=int)), merged) + MERGE_BARE.replace(MERGE_PR, _merge_pr(ctx)), "the gate names another pull request")
        if repo and COORDINATOR.search(repo):
            return _merge_refusal(MERGE_COORDINATOR.replace(MERGE_PR, _merge_pr(ctx)), "coordinator merge goes through its merge script")
    return None


MERGE_UNGUARDED = "a check is written before the merge but the merge does not run on its success"
MERGE_MISSING = "a check is missing, or is not in its real form"


def _merge_refusal(message, reason):
    """A merge refusal with the reason the guard log writes beside the rule name."""
    refusal = Matched(message, "gh pr merge")
    refusal.log = {"reason": reason, "command": "gh pr merge"}
    return refusal


def _pr_number(gh):
    """The PR number `gh pr <verb>` names (a number, or a .../pull/N URL), else None (a branch name, or none)."""
    if not gh.operands:
        return None
    found = re.fullmatch(r"\d+|.*/pull/(\d+)/?", gh.operands[0])
    return (found.group(1) or found.group(0)) if found else None


def _body_file_problem(body_file, verb, number, mktemps):
    """Why the body file's name is refused (a fixed name, a mktemp name without the PR number), else None."""
    var = re.fullmatch(r"\$(\w+)|\$\{(\w+)\}", body_file)
    template = mktemps.get(var.group(1) or var.group(2)) if var else None
    if var and template is None:
        return PR_BODY_FILE % ("`%s`" % body_file, "its name is not known here (no `%s=$(mktemp ...)` in this command)" % (var.group(1) or var.group(2)), number or "N", PR_OPEN[verb])
    name = os.path.basename(template if var else body_file)
    shaped = re.search("X{%d,}$" % MKTEMP_MIN_X, name) if var else MKTEMP_LITERAL.search(name)
    if not shaped:
        return PR_BODY_FILE % ("`%s`" % body_file, "it is a fixed name or not made by mktemp, so another session can overwrite it", number or "N", PR_OPEN[verb])
    if verb == "edit" and number and not re.search(r"(?<!\d)%s(?!\d)" % number, name):
        return PR_BODY_FILE % ("`%s`" % body_file, "its name `%s` does not contain PR number %s" % (name, number), number, PR_OPEN[verb])
    return None


def _api_pr_write(gh):
    """The record of a `gh api` call (a GhCommand) that writes to a pull request, else None: a POST/PATCH/PUT on a pulls endpoint, or a PATCH on `issues/<n>` (a PR is an issue too,
    so it can set a PR's body or title). {method, endpoint, kind, fields, input_file}, `fields` as (name of the flag, value, spelling typed) for each `-f`/`-F` field. Every spelling gh reads
    (`-fbody=x`, `-f=body=x`, `-XPATCH`, a leading slash, a full URL) is read by the normaliser and PR_API_ENDPOINT."""
    read = gh.argv
    endpoint = gh.operands[0] if gh.operands else None
    found = PR_API_ENDPOINT.fullmatch(endpoint) if endpoint else None
    if not found:
        return None
    fields = [(n, v, typed) for n, v, typed in read.flags if n in ("field", "raw-field") and v is not None]
    input_file = read.value("input")
    method = read.value("method")
    method = method.upper() if method is not None else ("POST" if fields or input_file is not None else "GET")
    pulls = found.group("kind") == "pulls"
    if not (method in ("POST", "PATCH", "PUT") if pulls else method == "PATCH" and re.search(r"/\d+/?$", found.group("path"))):
        return None
    return {"method": method, "endpoint": found.group("path"), "kind": found.group("kind"), "fields": fields, "input_file": input_file}


def _api_shown(write):
    """The command a log line shows: the parts of a gh api write, with every field value redacted so it never holds a body, a title or a token."""
    shown = ["gh", "api", _spelled(("api", ""), "method"), write["method"], write["endpoint"]]
    shown += [x for _, f, typed in write["fields"] for x in (typed.partition("=")[0], f.partition("=")[0] + "=<redacted>")]  # `--field=body=x` is one word: keep the flag, never its value
    if write["input_file"] is not None:
        shown += [_spelled(("api", ""), "input"), write["input_file"]]
    return " ".join(shown)


def _api_sets_pr_body(gh):
    """The record of a `gh api` call that sets a PR body, else None: `_api_pr_write` with a `body` field or an input file (whose JSON the hook cannot see).
    The record is {method, endpoint, reason, command, kind}; `command` is rebuilt from the parsed parts with every field value redacted."""
    write = _api_pr_write(gh)
    if not write:
        return None
    if write["input_file"] is None and not any(f.partition("=")[0] == "body" for _, f, _ in write["fields"]):
        return None
    reason = "%s on the %s endpoint sets a body (%s)" % (write["method"], write["kind"], _spelled(("api", ""), "input") if write["input_file"] is not None else "a body field")
    return {"method": write["method"], "endpoint": write["endpoint"], "reason": reason, "command": _api_shown(write), "kind": write["kind"]}


def _api_sets_pr_title(gh, gated):
    """The record of a `gh api` call that sets a PR title the body check was not given, else None: `_api_pr_write` with a `title` field whose text is not in `gated` (a
    `pr-body-check --title T` joined to it by `&&`, as for `gh pr edit --title`). Every title field counts. A `-F title=@file` (or `@-`) reads its text from a file or stdin, which no
    check can have been given, so it is always refused; `-f` sends the text as it is. An input file is already refused as a body."""
    write = _api_pr_write(gh)
    if not write:
        return None
    titles = [(n, f.partition("=")[2]) for n, f, _ in write["fields"] if f.partition("=")[0] == "title"]
    from_file = any(n == "field" and t.startswith("@") for n, t in titles)
    if not titles or (not from_file and all(BODY_TITLE + t in gated for _, t in titles)):
        return None
    return {"method": write["method"], "endpoint": write["endpoint"], "kind": write["kind"], "from_file": from_file, "command": _api_shown(write)}


def pr_body_rule(walk, ctx):
    if ctx.profile not in GATE_PROFILES:
        return None
    for cmd in walk.cmds:
        gh = gh_command(cmd.words[1:]) if _base(cmd.words[0]) == "gh" else None
        if _flag_before_verb(gh):
            return _flag_before_verb(gh)
        if gh is None:
            continue
        if gh.group == "api":
            api_body = _api_sets_pr_body(gh)
            if api_body:
                template = PR_API_BODY if api_body["kind"] == "pulls" else PR_API_ISSUE_BODY
                message = Matched(template % ((PR_OPEN["create"], PR_OPEN["edit"]) if api_body["kind"] == "pulls" else (PR_OPEN["edit"],)),
                                  "%s %s" % (api_body["method"], api_body["endpoint"]))
                message.log = {"reason": api_body["reason"], "command": api_body["command"]}
                return message
            api_title = _api_sets_pr_title(gh, cmd.gated)
            if api_title:
                message = Matched(_api_title_message(api_title), "%s %s" % (api_title["method"], api_title["endpoint"]))
                message.log = {"reason": "title not given to the check", "command": api_title["command"]}
                return message
            endpoint = gh.operands[0] if gh.operands else ""
            if PR_API_ENDPOINT.fullmatch(endpoint):  # a call on a PR or issue endpoint: its flags must all be known, or a body flag could hide in one
                refused = _unknown_refusal("gh api", gh.argv, "api")
                if refused:
                    return refused
            continue
        if gh.group != "pr" or gh.verb not in ("create", "edit"):
            continue
        verb = gh.verb
        refused = _unknown_refusal("gh pr " + verb, gh.argv, "pr " + verb)
        if refused:
            return refused
        body_file = gh.argv.value("body-file")
        sets_body = body_file is not None or gh.argv.value("body") is not None
        title = gh.argv.value("title")
        if verb == "edit" and not sets_body:
            if title is None:
                continue  # a label or reviewer change carries no title and no body
            if BODY_TITLE + title not in cmd.gated:  # a rename: the check reads the title the PR will have
                return _title_refusal(verb, title)
            continue
        if body_file is None or body_file == "-":
            return PR_BODY % (verb, PR_OPEN[verb], verb)
        number = _pr_number(gh) if verb == "edit" else None
        problems = [_body_file_problem(body_file, verb, number, walk.mktemps)]
        title_unchecked = False
        if BODY_FILE + body_file not in cmd.gated:
            problems.append(PR_BODY % (verb, PR_OPEN[verb], verb))
        elif title is not None and BODY_PAIR + body_file + "\0" + title not in cmd.gated:
            problems.append(PR_TITLE % (verb, shlex.quote(title), verb, PR_OPEN[verb]))
            title_unchecked = True
        problems = [p for p in problems if p]
        if problems:
            message = " ".join(problems)
            return _title_refusal(verb, title, message) if title_unchecked else message
    return None


def _issue_open_armed(ctx):
    """True when this machine can run `issue-open`: the coordinator checkout (ctx.coordinator_repo, else ~/git/coordinator) holds the claims command. Until it does, a refusal
    would leave an agent with no way to file an issue, so the rule waits for it, whatever order the dotfiles apply and the coordinator pull land in."""
    home = (ctx.env or {}).get("HOME") or os.path.expanduser("~")
    repo = ctx.coordinator_repo or os.path.join(home, LIVE_CHECKOUT)
    return os.path.isfile(os.path.join(repo, ISSUE_OPEN_CLI))


def _api_creates_issue(gh):
    """The record of a `gh api` call (a GhCommand) that creates an issue, else None: a POST (the default when it has a field or an input file) on `repos/<o>/<r>/issues`
    with no issue number. A PATCH on `issues/<n>` is `pr_body_rule`'s, since a PR is an issue too."""
    read = gh.argv
    endpoint = gh.operands[0] if gh.operands else None
    found = PR_API_ENDPOINT.fullmatch(endpoint) if endpoint else None
    if not found or found.group("kind") != "issues" or re.search(r"/\d+/?$", found.group("path")):
        return None
    has_input = read.value("input") is not None or any(n in ("field", "raw-field") and v is not None for n, v, _ in read.flags)
    method = read.value("method")
    method = method.upper() if method is not None else ("POST" if has_input else "GET")
    return {"method": method, "endpoint": found.group("path")} if method == "POST" else None


def issue_body_rule(walk, ctx):
    if ctx.profile not in GATE_PROFILES or not _issue_open_armed(ctx):
        return None
    for cmd in walk.cmds:
        gh = gh_command(cmd.words[1:]) if _base(cmd.words[0]) == "gh" else None
        if gh is None:
            continue
        if gh.group == "issue" and gh.verb == "create":
            message = Matched(ISSUE_BODY, "gh issue create")
            message.log = {"reason": "issue created without issue-open"}
            return message
        if gh.group == "api":
            created = _api_creates_issue(gh)
            if created:
                message = Matched(ISSUE_API_BODY, "gh api POST " + created["endpoint"])
                message.log = {"reason": "POST on the issues endpoint creates an issue", "command": "gh api -X POST " + created["endpoint"]}
                return message
    return None


def _api_title_message(record):
    """The refusal text for a `gh api` title write: PR_API_TITLE (or the issue-number form), and a line on `-F title=@file` when the title is read from a file."""
    message = PR_API_TITLE if record["kind"] == "pulls" else PR_API_ISSUE_TITLE
    return message + (" The title in this command is read from a file or stdin (`-F title=@...`), which no check can have been given: pass it as text with `-f title=T`." if record["from_file"] else "")


def _title_refusal(verb, title, message=None):
    """The refusal for a title the body check was not given, with the reason the guard log counts it by (principle 14)."""
    refusal = Matched(message or PR_TITLE % (verb, shlex.quote(title), verb, PR_OPEN[verb]), "gh pr %s --title" % verb)
    refusal.log = {"reason": "title not given to the check"}
    return refusal


PUBLIC_COMMENT = (
    "`gh %s %s` with text posts it publicly where the repository is public or its visibility cannot be read, and nothing has checked this text for private details (home paths, host and user names, ids, "
    "the owner's name). Write it to a file made by mktemp, check the file, and post from it: `public-text-check --repo %s --file comment=F && gh %s %s ... --body-file F`. "
    + CHECK_COUNTS +
    "The check names the class and the line of each hit and never prints the text; a false hit passes with PUBLIC_TEXT_SKIP=\"reason\" in front of it, and each use is logged and counted.")
COMMENT_VERBS = (("pr", "comment"), ("issue", "comment"), ("pr", "review"))


def _repo_of(url):
    """OWNER/REPO from a git remote URL (https or scp form), else None."""
    found = re.search(r"[:/]([^/:\s]+)/([^/\s]+?)(?:\.git)?/?$", url or "")
    return "%s/%s" % found.groups() if found else None


def _visibility(ctx, repo):
    """`private`, `public` or `unknown` for OWNER/REPO: asked of `public-text-check --visibility`, the one place that decides it. ctx.visibility replaces the call in tests."""
    if ctx.visibility is not None:
        return ctx.visibility(repo)
    try:
        run = subprocess.run(["public-text-check", "--repo", repo, "--visibility"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        return run.stdout.strip() if run.returncode == 0 and run.stdout.strip() in ("private", "public") else "unknown"
    except Exception:
        return "unknown"


def public_comment_rule(walk, ctx):
    """A comment or review that carries text must have been through `public-text-check` in the same and-list, unless its repository is known to be private."""
    if ctx.profile not in GATE_PROFILES:
        return None
    for cmd in walk.cmds:
        gh = gh_command(cmd.words[1:]) if _base(cmd.words[0]) == "gh" else None
        if gh is None or (gh.group, gh.verb) not in COMMENT_VERBS:
            continue
        command = "%s %s" % (gh.group, gh.verb)
        refused = _unknown_refusal("gh " + command, gh.argv, command)
        if refused:
            return refused
        body_file, inline = gh.argv.value("body-file"), gh.argv.value("body")
        if body_file is None and inline is None:
            continue  # an approval, a reaction or an edit in an editor carries no text here
        link = re.match(r"https?://[^/]+/([^/\s]+/[^/\s]+)/(?:pull|issues)/\d+", gh.operands[0]) if gh.operands else None
        repo = (link.group(1) if link else None) or gh.argv.value("repo") or _repo_of((ctx.origin_of or origin_of)(cmd.cwd or ctx.cwd))  # a URL names the repository gh posts to, whatever the checkout is
        if repo and _visibility(ctx, repo) == "private":
            continue
        if body_file not in (None, "-") and inline is None and PUBLIC_FILE + body_file + "\0" + (repo or "").lower() in cmd.gated:
            continue
        message = Matched(PUBLIC_COMMENT % (gh.group, gh.verb, repo or "OWNER/REPO", gh.group, gh.verb), "gh " + command)
        message.log = {"reason": "the comment check is written before the comment but the comment does not run on its success" if body_file is not None and (PUBLIC_FILE + body_file + "\0" + (repo or "").lower()) in cmd.seen else "the comment check is missing, or is not in its real form", "command": "gh " + command}
        return message
    return None


def _docker_spelling(words):
    """(the refused docker command in words (`docker run`, `docker compose up`, ...) or None, the first flag before the subcommand that the table does not list or None).
    Only the subcommand position counts: the options before it are read by the normaliser, so `docker -H host run`, `docker -Hhost run` and `docker compose -f f up` find it."""
    name = _base(words[0])
    if name not in ("docker", "docker-compose"):
        return None, None
    top = normalise([(name, "")], words[1:], until_positional=True)
    unknown = list(top.unknown)
    subcommand = top.positional[:1]
    if name == "docker-compose":
        subcommand = ["compose"] + subcommand
    elif subcommand and ("docker", subcommand[0]) in FLAG_ROWS:  # compose, buildx, builder, container, image: one more word, after that group's own flags
        inner = normalise([("docker", subcommand[0])], top.tail, until_positional=True)
        unknown += inner.unknown
        subcommand += inner.positional[:1]
    for size in (1, 2):
        if tuple(subcommand[:size]) in DOCKER_REFUSED:
            return " ".join(["docker"] + subcommand[:size]), None
    return None, (unknown[0] if unknown else None)


def docker_rule(walk, ctx):
    if ctx.profile != "personal" or not (ctx.platform or sys.platform).startswith("linux"):
        return None
    for cmd in walk.cmds:
        spelling, unknown = _docker_spelling(cmd.words)
        if spelling:
            return DOCKER % spelling
        if unknown:  # the subcommand is not seen past a flag the table does not list
            refused = Matched(UNKNOWN_FLAG % ("docker", unknown, _base(cmd.words[0])), "docker")
            refused.log = {"reason": "flag not in FLAG_ROWS", "flag": unknown}
            return refused
    return None


JS_RUNNERS = {"npm", "pnpm", "yarn", "bun"}
HEAVY_SCRIPT = re.compile(r"(?:^|[:_-])(?:tests?|vitest|journeys?|stress)(?:$|[:_-])")  # a package script that runs tests, journeys or stress
LIGHT_SCRIPT = re.compile(r"^(?:typecheck|lint)(?:$|[:_-])")  # typecheck:test and lint:test check files; they are not test runs


def _heavy_script(name):
    return bool(HEAVY_SCRIPT.search(name)) and not LIGHT_SCRIPT.match(name)
NPM_TEST = {"test", "t", "tst"}


def _js_args(words):
    """The words after the package manager that are not options (an option that takes a value is skipped with it)."""
    return normalise([("js", "")], words).positional


# This repo's whole-suite drivers: each runs many suites, so it goes to the cluster like `npm test`. The spelling in the refusal and the guard log is the fixed value.
SUITE_DRIVERS = {"ci-linux.sh": "ci-linux.sh", "ci-par.py": "ci-par.py", "ci-par": "ci-par.py", "test-changed": "test-changed"}
# A runner script is known by its file name: `run_tests.py`, `linux_check.py`, `ci-check.sh`, `test_all.py`. The name is a fixed shape (no free text), so it is also the spelling in the refusal and the log.
RUNNER_SCRIPT = re.compile(r"(?:run[_-]?(?:all[_-]?)?tests?|(?:linux|mac|ci|full|all)[_-](?:check|tests?)|tests?[_-](?:all|runner|suite))\.(?:py|sh)")
TEST_FOLDER = re.compile(r"(?:^|/)tests?(?:/|$)")
SEARCH_TOOLS = {"rg", "grep", "ugrep", "ag", "fd", "find", "git"}  # their -j / --jobs reads files, it does not run tests
PARALLEL_TESTS = "--jobs N over a test folder"
UNITTEST_ONE_TEST = re.compile(r"(?:\w+\.)+[A-Z]\w*\.test\w*")  # module.Class.test_name: the only dotted name that is a single test


def _python_command(words):
    """What a python command runs: ("module", name, the module's own words) for `python [options] -m name ...`, ("script", path, the script's words) for `python [options] path ...`,
    else None. The interpreter's options end at the module or the script; everything after is theirs."""
    head = normalise([("python", "")], words[1:], until_positional=True)
    if head.has("m"):
        for end in range(2, len(words) + 1):  # the shortest prefix that holds the -m flag and its value
            module = normalise([("python", "")], words[1:end], until_positional=True).value("m")
            if module is not None:
                return "module", module, words[end:]
        return None
    return ("script", head.positional[0], head.tail) if head.positional else None


def _suite_driver(script, args):
    """The fixed name of a whole-suite driver (`scripts/ci-linux.sh`), else None. `test-changed --list` prints the selection and runs nothing."""
    base = _base(script)
    name = SUITE_DRIVERS.get(base) or (base if RUNNER_SCRIPT.fullmatch(base) else None)
    if name == "test-changed" and any(normalise([("test-changed", "")], args).has(flag) for flag in ("list", "help")):
        return None
    return name


def _python_spelling(python, run):
    """The heavy spelling of a python command read by `_python_command`, else None: a unittest run that is not named single tests, a pytest run with no node id and no -k,
    journeys.py and the suite drivers."""
    kind, target, rest = run
    if kind == "script":
        return "%s %s" % (python, target) if _base(target) == "journeys.py" else _suite_driver(target, rest)
    if target == "unittest":
        names = normalise([("unittest", "")], rest).positional
        if names[:1] == ["discover"]:
            return "%s -m unittest discover" % python
        return None if names and all(UNITTEST_ONE_TEST.fullmatch(one) for one in names) else "%s -m unittest" % python
    return _pytest_spelling("%s -m pytest" % python, rest) if target == "pytest" else None


def _pytest_spelling(spelling, args):
    """`spelling` for a pytest run that names no test: a node id (`file.py::test_x`) or a `-k` expression picks tests, anything else (a directory, a file, nothing) runs the lot."""
    read = normalise([("pytest", "")], args)
    return None if read.has("k") or any("::" in word for word in read.positional) else spelling


def _parallel_over_tests(args):
    """True for `--jobs N` (N above 1) with a test folder among the arguments: a parallel run of a suite, whatever program starts it."""
    read = normalise([("jobs", "")], args)
    jobs = read.value("jobs")
    return bool(jobs and jobs.isdigit() and int(jobs) > 1 and any(TEST_FOLDER.search(word) for word in read.positional))


def _heavy_spelling(words):
    """The heavy command in words (`npm test`, `npx vitest`, ...), else None. Only the command position counts."""
    name = _base(words[0])
    args = _js_args(words[1:])
    if name in ("vitest", "stress", "stress-ng", "journeys.py"):
        return name
    if name not in SEARCH_TOOLS and _parallel_over_tests(words[1:]):
        return PARALLEL_TESTS
    if name in ("pytest", "py.test"):
        return _pytest_spelling("pytest", words[1:])
    if name in SUITE_DRIVERS or RUNNER_SCRIPT.fullmatch(name):
        return _suite_driver(name, words[1:])
    if name in SHELLS:  # sh scripts/ci-linux.sh
        script = normalise([("sh", "")], words[1:], until_positional=True)
        return _suite_driver(script.positional[0], script.tail) if script.positional else None
    if name.startswith("python"):
        run = _python_command(words)
        return _python_spelling(name, run) if run else None
    if name in ("node", "nodejs") and args and _base(args[0]) in ("vitest", "vitest.mjs"):  # node node_modules/.bin/vitest run
        return "%s vitest" % name
    if name in ("corepack", "uv") and args:  # corepack pnpm test; uv run scripts/journeys.py
        inner = words[2:] if name == "uv" and args[0] == "run" else words[1:] if name == "corepack" else None
        return _heavy_spelling(inner) if inner else None
    if name in ("npx", "bunx", "pnpx"):
        return "%s vitest" % name if args and _base(args[0]) == "vitest" else None
    if name not in JS_RUNNERS or not args:
        return None
    sub, more = args[0], args[1:]
    if name == "yarn" and sub == "workspace" and len(more) >= 2:  # yarn workspace web test
        sub, more = more[1], more[2:]
    if sub in ("exec", "dlx", "x") and more and _base(more[0]) == "vitest":
        return "%s %s vitest" % (name, sub)
    if sub in ("run", "run-script", "rum", "urn") and more and _heavy_script(more[0]):
        return "%s %s %s" % (name, sub, more[0])
    if sub in NPM_TEST or (name != "npm" and _heavy_script(sub)):
        return "%s %s" % (name, sub)
    return None


class Matched(str):
    """A refusal message that also carries the command name the rule matched (`npx vitest`), for the guard log."""
    def __new__(cls, message, matched):
        self = super().__new__(cls, message)
        self.matched = matched
        return self


def heavy_rule(walk, ctx):
    in_pod = bool(ctx.container)
    if not in_pod and (ctx.profile != "personal" or not (ctx.platform or sys.platform).startswith("linux")):
        return None
    for cmd in walk.cmds:
        spelling = _heavy_spelling(cmd.words)
        if not spelling:
            continue
        if in_pod:
            return Matched(HEAVY % spelling, spelling)
        if "heavy-gate" not in cmd.under:
            gated = " ".join(list(cmd.assigns) + ["heavy-gate --wait 7200 --"] + [shlex.quote(word) for word in cmd.words])
            return Matched(HEAVY_UNGATED % (spelling, gated), spelling)
    return None


HOME_SEARCHERS = {"find": "find", "bfs": "find", "fd": "fd", "fdfind": "fd", "rg": "rg"}  # command -> the FLAG_ROWS key that reads its flags


def _above_home(path, home):
    """True when path is the home directory or a directory above it (`/home`, `/`), once `~/*`, `~/.` and `//` are folded away."""
    path = os.path.normpath(path[:-2] if path.endswith("/*") else path)
    return path == "/" or home == path or home.startswith(path.rstrip("/") + "/")


SearchRead = namedtuple("SearchRead", "roots certain lists files", defaults=(False,))  # roots: the words a search starts from, as typed; certain: every flag was read; lists: it only prints help or a version and searches nothing; files: rg --files, which lists the directory and reads no input


def _search_read(key, argv):
    """What a find, bfs, fd, fdfind or rg command (argv: its words after the redirects are taken out) searches under. `roots` is empty when it searches the directory it runs in. `certain` is
    False when a flag the table does not list may hide a value, so the roots cannot be told (rg and fd list every flag they have)."""
    args = argv[1:]
    if key == "rg":
        read = normalise([("rg", "")], args)
        roots = read.positional if read.has("regexp") or read.has("file") or read.has("files") else read.positional[1:]
        return SearchRead(roots, not read.unknown, read.has("help") or read.has("version") or read.has("type-list") or read.has("pcre2-version") or read.has("generate"), read.has("files"))
    if key == "fd":
        cut = next((k for k, w in enumerate(args) if {"exec", "exec-batch"} & set(normalise([("fd", "")], [w]).names())), len(args))
        read = normalise([("fd", "")], args[:cut])  # what follows -x / -X is the command fd runs, which the walker reads on its own
        return SearchRead(read.positional[1:] + read.values("search-path") + read.values("base-directory"), not read.unknown, read.has("help") or read.has("version") or read.has("gen-completions"))
    roots = []  # find, bfs: some options, then the roots, then the expression (`-name`, `(`, `!`, ...)
    for word in args:
        if word.startswith("-") and not normalise([("find", "")], [word]).unknown:
            continue  # an option that may come first
        if word.startswith("-") or word in ("(", "!"):
            break
        roots.append(word)
    return SearchRead(roots, True, False)


GLOB_CHARS = re.compile(r"[*?\[{]")


def _brace_variants(root):
    """The words a brace expands to: `{src,..}` is `src` and `..`; `a{b,c}d` is `abd` and `acd`. A brace with no comma (`{1..3}`) stays as typed."""
    found = re.search(r"\{([^{}]*)\}", root)
    if not found:
        return [root]
    parts = found.group(1).split(",") if "," in found.group(1) else [found.group(0)]
    if parts == [found.group(0)]:
        return [root]
    return [word for part in parts for word in _brace_variants(root[:found.start()] + part + root[found.end():])]


def _root_places(root, here, home):
    """Where a search root can point, as absolute paths (None for one that cannot be known: a variable other than HOME, `$( )`, a backtick). A glob root is the directory in front of its first
    wildcard, since `~/*/` expands to every folder in the home: `~/*` is the home, `src/*/` is `<here>/src`; a glob never matches `..` in zsh and bash 5.2, so `.*` is not the parent. A
    brace is read one word at a time (`{src,..}` and `sub/{..,x}` reach the parent)."""
    places = []
    for word in _brace_variants(root.replace("${HOME}", "$HOME")):
        match = re.search(r"[*?\[]", word)
        if not match:
            places.append(_resolve(word, here, home))
            continue
        front = word[:match.start()]
        fixed = front if front.endswith("/") else (os.path.dirname(front) or ".")
        places.append(_resolve(fixed, here, home))
    return places


def _reads_input(cmd, name, read, here, walk, ctx):
    """True when this rg walks nothing because it reads its input: no root, not `--files`, every flag read, and stdin is a pipe it is a direct member of, a regular file named by its own
    `<`, a here-string or a heredoc. A search that only prints help passes too. `< /dev/null`, `<&-`, a directory, a path that is not a file now, and a stdin inherited from a group, a loop
    or `exec` prove nothing."""
    if read.lists:
        return True
    if name != "rg" or not read.certain or read.roots or read.files:
        return False
    stdin = cmd.stdin
    if stdin is None:
        return bool(cmd.piped)
    if stdin[0] == "data":
        return True
    if stdin[0] == "file":
        paths = [_resolve(stdin[1], place, walk.home) for place in sorted(_places(here) or [])]
        return bool(paths) and all(path and (ctx.is_file or os.path.isfile)(path) for path in paths)  # the file must be there whichever directory the command runs in
    return False


def home_search_rule(walk, ctx):
    """Refuse a search whose root is the home directory or above it, and from the home directory (or above) any search that is not shown to walk less: it walks the directory it runs in
    unless it names a root under the home, or it is an rg that reads its input (see _reads_input), and a data runner (`xargs`, `parallel`) starts it with whatever the input holds, which is
    nothing when the input is empty. A search inside the arguments of a program the rules do not know is read as well (`walk.embedded`). The directory a command runs in may be one of
    several (a `cd` that may not have run): the search is refused when any of them is at or above the home. Below the home directory only a root at or above the home counts, as before."""
    home = os.path.normpath(walk.home)
    for cmd in walk.cmds + walk.embedded:
        here = cmd.cwd or ctx.cwd
        try:
            refusal = _home_search_cmd(cmd, here, home, walk, ctx)
        except Exception:
            places = _places(here) or ()
            refusal = Matched(HOME_SEARCH % "a search it could not read over the home directory", _base(cmd.words[0])) if any(_above_home(p, home) for p in places) else None
        if refusal:
            return refusal
    return None


def _home_search_cmd(cmd, here, home, walk, ctx):
    places = _places(here) or frozenset()
    at_home = any(_above_home(place, home) for place in places)
    name = _base(cmd.words[0])
    if at_home:
        words = [_base(w) for w in cmd.words]
        for k, word in enumerate(words):
            if word in DATA_RUNNERS:
                inner = next((w for w in words[k + 1:] if w in HOME_SEARCHERS), None)
                if inner:
                    return Matched(HOME_SEARCH % (inner + " over the home directory"), inner)
    if name not in HOME_SEARCHERS:
        return None
    read = _search_read(HOME_SEARCHERS[name], list(cmd.argv))
    roots, unknown = [], False
    for root in list(read.roots) + list(cmd.extra):
        if root == "-" and name == "rg":
            continue  # rg reads its input for `-`
        for place in places or [None]:
            for found in _root_places(root, place, walk.home):
                if found is None:
                    unknown = unknown or root in read.roots
                else:
                    roots.append(found)
    if any(_above_home(found, home) for found in roots):
        return Matched(HOME_SEARCH % (name + " over the home directory"), name)
    if at_home and (unknown or not read.certain or not (read.roots or _reads_input(cmd, name, read, here, walk, ctx))):
        return Matched(HOME_SEARCH % (name + " over the home directory"), name)
    return None


def search_tool_refusal(tool, params, ctx):
    """The refusal for the Glob or Grep tool whose search root is the home directory or above it, else None. `params` is the tool's input: `path` (the session directory when absent) and,
    for Glob, a `pattern` that may start with an absolute directory."""
    home = os.path.normpath((ctx.env or {}).get("HOME") or os.path.expanduser("~"))
    roots = [params.get("path") or ctx.cwd]
    pattern = params.get("pattern") if tool == "Glob" else None
    if isinstance(pattern, str) and pattern.startswith(("/", "~")) and not params.get("path"):
        roots = [os.path.dirname(re.split(r"[*?\[{]", pattern)[0] + "x")]  # the directory the pattern is fixed to before its first wildcard
    for root in roots:
        place = _resolve(root, ctx.cwd, home) if isinstance(root, str) else None
        if place and _above_home(place, home):
            return Matched(HOME_SEARCH % (tool + " over the home directory"), tool)
    return None


def _git_parts(words):
    """(the options before the subcommand as an Argv, the subcommand or None, the Argv of the words after it read against that subcommand's row) of a git command."""
    top = normalise([("git", "")], words[1:], until_positional=True)
    sub = top.positional[0] if top.positional else None
    return top, sub, normalise([("git", sub)] if sub and ("git", sub) in FLAG_ROWS else [], top.tail, until_positional=sub == "stash")


def _git_change(sub, read):
    """(the spelling (`git merge`) of a git command that changes the working tree, index, HEAD or a branch, else None; the first flag the table does not list when
    that decides it, else None). `read` is the Argv of the words after the subcommand."""
    names, plain = set(read.names()), read.positional
    if sub in GIT_TABLE_GUARDED and read.unknown:
        return "git " + sub, read.unknown[0]  # a flag the hook cannot read: it may be one that changes things
    if sub == "merge":
        if names == {"abort"} and not plain:  # undoes a merge already in progress
            return None, None
        deploy = "ff-only" in names and names <= GIT_MERGE_FLAGS and len(plain) == 1 and SHA.fullmatch(plain[0])
        return (None if deploy else "git merge"), None
    if sub == "reset":
        rollback = names == {"keep"} and len(plain) == 1 and SHA.fullmatch(plain[0])  # docs/deploy.md: a failed install
        return (None if rollback else "git reset"), None
    if sub == "stash":
        return (None if not names and plain[:1] in (["list"], ["show"]) else "git stash"), None
    if sub == "branch":
        listing = bool(names & GIT_BRANCH_LISTS)
        return ("git branch" if names & GIT_BRANCH_CHANGES or (plain and not listing) else None), None
    return ("git " + sub if sub in GIT_ALWAYS_REFUSED else None), None


def _in_live_checkout(path, home, extra=None):
    """Whether path is in a live coordinator checkout: ~/git/coordinator on any profile, and `extra` (this profile's own checkout, read from the
    `coordinator-instance` file: on the work profile ~/coordinator-work or the path set in local data)."""
    path = os.path.normpath(path)
    roots = [os.path.normpath(os.path.join(home, LIVE_CHECKOUT))] + ([os.path.normpath(extra)] if extra else [])
    return any(path == root or path.startswith(root + os.sep) for root in roots)


def _git_places(cmd, opts, home):
    """The directories a git command works in: where it runs (after each `-C`), a `--work-tree`, a `--git-dir`, GIT_DIR, GIT_WORK_TREE."""
    here = cmd.cwd
    places = [here]
    for name, value, _ in opts.flags:
        if value is None:
            continue
        if name == "C":
            here = _resolve(value, here, home)
            places = [here] + places[1:]
        elif name in ("git-dir", "work-tree"):
            places.append(_resolve(value, here, home))
    for word in cmd.assigns:
        name, _, value = word.partition("=")
        if name in ("GIT_DIR", "GIT_WORK_TREE"):
            places.append(_resolve(value, here, home))
    return [p for p in places if p]


def _own_checkout(ctx):
    """This profile's coordinator checkout when it is not the default ~/git/coordinator (on work: ~/coordinator-work or the path in local data), else None."""
    home = (ctx.env or {}).get("HOME") or os.path.expanduser("~")
    repo = ctx.coordinator_repo
    return repo if repo and os.path.normpath(repo) != os.path.normpath(os.path.join(home, LIVE_CHECKOUT)) else None


def _live_checkout_name(ctx):
    """The live checkout a refusal names: this profile's own when it is not the default, else ~/git/coordinator."""
    return _own_checkout(ctx) or "~/" + LIVE_CHECKOUT


def _merge_pr(ctx):
    """merge-pr.sh in this profile's coordinator checkout (the work Mac has no ~/git/coordinator)."""
    own = _own_checkout(ctx)
    return os.path.join(own, "scripts/merge-pr.sh") if own else MERGE_PR


def stash_rule(walk, ctx):
    """A `git stash` that writes the stash list, in any directory: every worktree of a repo shares that list, so the place does not matter.
    `_git_change` decides what writes (every form but `list` and `show`)."""
    for cmd in walk.cmds:
        if _base(cmd.words[0]) != "git":
            continue
        _, sub, read = _git_parts(cmd.words)
        if sub == "stash" and _git_change(sub, read)[0]:
            return Matched(STASH % "git stash", "git stash")
    return None


def live_git_rule(walk, ctx):
    for cmd in walk.cmds:
        name = _base(cmd.words[0])
        if name == "gh":  # `gh pr checkout` fetches the PR and checks it out in the directory it runs in
            gh = gh_command(cmd.words[1:])
            if gh and cmd.cwd and _in_live_checkout(cmd.cwd, walk.home, ctx.coordinator_repo):
                if _flag_before_verb(gh):  # `gh pr -x co 5`: the verb cannot be told
                    return _flag_before_verb(gh)
                if gh.group == "pr" and gh.verb in ("checkout", "co"):
                    return GIT_LIVE % ("gh pr checkout", _live_checkout_name(ctx))
        if name != "git":
            continue
        top, sub, read = _git_parts(cmd.words)
        in_live = any(_in_live_checkout(p, walk.home, ctx.coordinator_repo) for p in _git_places(cmd, top, walk.home))
        if not in_live:
            continue
        if top.unknown:  # a git option the table does not list: the subcommand cannot be told
            refused = Matched(UNKNOWN_FLAG % ("git", top.unknown[0], "git"), "git")
            refused.log = {"reason": "flag not in FLAG_ROWS", "flag": top.unknown[0]}
            return refused
        spelling, unknown = _git_change(sub, read) if sub else (None, None)
        if spelling and unknown:
            refused = Matched(UNKNOWN_FLAG % (spelling, unknown, spelling), spelling)
            refused.log = {"reason": "flag not in FLAG_ROWS", "flag": unknown}
            return refused
        if spelling:
            return GIT_LIVE % (spelling, _live_checkout_name(ctx))
    return None


CONFIG_SHOW = "~/.local/share/agent-harness/bin/config-show"
CREDENTIAL_READ = (
    "`%s` on credential config (%s) is refused in agent sessions: it prints the secret values into the transcript, and a line regex does not "
    "make that safe (it misses a renamed key, a wrapped value or the next field). Print the structure with every value masked: `" + CONFIG_SHOW + " FILE`; "
    "add `--show KEY` for a key you know is safe to show (`--show options.view_style`), `--format toml|ini|json|yaml|env` if the name "
    "does not say the format. A check that needs no value (`grep -l`, `grep -c`, `ls`, `stat`) is fine. To compare two configs, diff their "
    "`config-show` outputs."
)
CREDENTIAL_REDACT = (
    "A regex that redacts secrets line by line (`%s`) is refused in agent sessions: it hides only the keys it names, and a miss prints the "
    "secret. For a config file use `" + CONFIG_SHOW + " FILE [--show KEY]`, which masks every value whole. For other text, print only "
    "what you need (a count, a length, a yes or no), not the text."
)
# Paths that hold credentials, matched on the whole path string with `/` separators and no case ($HOME, ~, a glob or a relative path all pass).
CREDENTIAL_PATHS = re.compile(
    r"(?:^|/)(?:"
    r"\.config/rustdesk(?:/|$)|rustdesk/config(?:/|$)|com\.carriez\.rustdesk(?:/|$)|rustdesk[\w-]*\.toml$|"
    r"\.config/rclone(?:/|$)|rclone\.conf$|"
    r"\.netrc$|_netrc$|\.git-credentials$|\.pgpass$|\.my\.cnf$|\.npmrc$|\.pypirc$|\.dockercfg$|\.vault-token$|"
    r"\.aws/credentials$|\.docker/config\.json$|\.config/gh/hosts\.ya?ml$|op-service-token$|"
    r"\.env(?:\.(?!example$|sample$|template$|dist$)[\w.-]+)?$|[\w-]+\.env$|"
    r"(?:credentials?|secrets?)(?:\.[\w-]+)?\.(?:json|ya?ml|toml|ini|conf|cfg|env)$"
    r")",
    re.I,
)
# Commands that print what they read. Not here: ls, stat, wc, file, cp, mv, rm, chmod, the reader itself.
CREDENTIAL_READERS = {"cat", "tac", "nl", "head", "tail", "less", "more", "bat", "batcat", "sed", "awk", "gawk", "mawk", "cut", "sort", "uniq",
                      "tr", "strings", "xxd", "od", "hexdump", "base64", "column", "paste", "fold", "rev", "diff", "jq", "yq", "tomlq", "xq",
                      "grep", "egrep", "fgrep", "rg", "ag", "ack"}
GREP_QUIET = {"files-with-matches", "files-without-match", "count", "quiet", "silent"}  # flag names as FLAG_ROWS reads them
# The secret words a redaction pattern names, and what a mask replacement looks like.
SECRET_WORD = re.compile(r"pass(?:word|wd)?|pwd|secret|token|key|salt|\bpk\b|enc_id|credential|cookie|bearer|auth", re.I)
MASK_WORD = re.compile(r"<[^<>\s]*>|\*{3,}|redact|hidden|mask|x{3,}|\.\.\.|removed|censor", re.I)
SED_SUBST = re.compile(r"(?:^|[;{\s])s([/|#,:@!%])((?:\\.|(?!\1).)+)\1((?:\\.|(?!\1).)*)\1[a-zA-Z]*")
AWK_SUBST = re.compile(r"\bg?sub\(\s*/((?:\\.|[^/])+)/\s*,\s*([\"'])(.*?)\2")
PS_REPLACE = re.compile(r"(?:get-content|\bgc\b|select-string|\btype\b|\bcat\b)[^\n]*?-i?replace\s+(['\"])((?:(?!\1).)*)\1\s*,\s*(['\"])((?:(?!\3).)*)\3", re.I)


# Which words of a reader are files it reads. A search pattern (grep, rg), a filter (jq, yq) or a script (sed, awk) is not a file, and a `>`
# or `>>` target is written, not read; a `<` input is read.
OUT_REDIRECT = re.compile(r"(?:\d*|&)>>?\|?$|\d*>&$")  # `>`, `>>`, `2>`, `&>`, `>|`: the next word is the target
OUT_ATTACHED = re.compile(r"(?:\d*|&)>")               # `>f`, `2>/dev/null`, `2>&1`, `&>f`: the target is in the word
# command -> the FLAG_ROWS key that reads its flags. The flags that take a value are in the rows, so a value is never mistaken for a file; FILE_SUPPLIERS names the flags that
# supply the pattern or script, after which every operand is a file.
FILE_TOOLS = {"grep": "grep", "egrep": "grep", "fgrep": "grep", "ag": "grep", "ack": "grep", "rg": "rg", "sed": "sed", "awk": "awk", "gawk": "awk", "mawk": "awk",
              "jq": "jq", "tomlq": "jq", "xq": "jq", "yq": "yq"}


def _redirects(args):
    """(the words that are not redirects, the `<` inputs) of a command's arguments: an output target is dropped, an input kept."""
    operands, inputs, i = [], [], 0
    while i < len(args):
        word = args[i]
        if OUT_REDIRECT.match(word):
            i += 2
        elif OUT_ATTACHED.match(word):
            i += 1
        elif word == "<":
            if i + 1 < len(args) and not args[i + 1].startswith("<"):
                inputs.append(args[i + 1])
                i += 1
            i += 1
        elif word.startswith("<<"):
            i += 1
        elif word.startswith("<"):
            inputs.append(word[1:])
            i += 1
        else:
            operands.append(word)
            i += 1
    return operands, inputs


def _files_read(name, args):
    """The words of `name args` that name files it reads (a `<` input included), leaving out the pattern, filter or script and `>` targets."""
    operands, inputs = _redirects(args)
    tool = FILE_TOOLS.get(name)
    if tool is None:
        return operands + inputs
    read = normalise([(tool, "")], operands)
    supplied = any(n in FILE_SUPPLIERS for n in read.names())
    return (read.positional if supplied else read.positional[1:]) + inputs


def _credential_path(word, cwd):
    """The word as a path with `/` separators when it names credential config, else None."""
    if not word or word.startswith("-") and "=" not in word:
        return None
    path = word.split("=", 1)[1] if word.startswith("-") else word
    path = path.replace("\\", "/")
    if not path.startswith(("/", "~", "$")) and cwd:
        path = os.path.join(cwd, path)
    return path if CREDENTIAL_PATHS.search(path) else None


def _prints_value(name, args):
    """False for a use of a reader that prints no file text (grep -l/-c/-q, sed -i, python or perl that only run a script)."""
    tool = FILE_TOOLS.get(name)
    names = set(normalise([(tool, "")], args).names()) if tool in ("grep", "rg", "sed") else set()
    if tool in ("grep", "rg"):
        return not names & GREP_QUIET
    if tool == "sed":
        return "in-place" not in names
    return True


def _redaction(words):
    """The substitution (`s/.../<hidden>/`) in a sed, perl or awk command that masks a secret word, else None."""
    name = _base(words[0])
    if name not in ("sed", "perl", "awk", "gawk", "mawk") or not _prints_value(name, words[1:]):  # `sed -i` edits a file and prints nothing
        return None
    for word in words[1:]:
        if name in ("awk", "gawk", "mawk"):
            found = [(m.group(1), m.group(3)) for m in AWK_SUBST.finditer(word)]
        else:
            found = [(m.group(2), m.group(3)) for m in SED_SUBST.finditer(word)]
        for pattern, replacement in found:
            if SECRET_WORD.search(pattern) and MASK_WORD.search(replacement):
                return "%s ... %s" % (name, (word[:60] + "..." if len(word) > 60 else word))
    return None


def credential_rule(walk, ctx):
    for cmd in walk.cmds:
        name = _base(cmd.words[0])
        if name not in CREDENTIAL_READERS:
            continue
        args = cmd.words[1:]
        paths = [p for p in (_credential_path(a, cmd.cwd) for a in _files_read(name, args)) if p]
        if paths and _prints_value(name, args):
            return CREDENTIAL_READ % (name, os.path.basename(paths[0].rstrip("/")) or paths[0])
    for cmd in walk.cmds:
        spelled = _redaction(cmd.words)
        if spelled:
            return CREDENTIAL_REDACT % spelled
    texts = [body for scan in walk.scans for _quoted, body in scan.documents] + [" ".join(cmd.words) for cmd in walk.cmds]
    for text in texts:
        for match in PS_REPLACE.finditer(text):
            if SECRET_WORD.search(match.group(2)) and MASK_WORD.search(match.group(4)):
                return CREDENTIAL_REDACT % ("Get-Content ... -replace '%s', '%s'" % (match.group(2)[:40], match.group(4)[:20]))
    return None


def _without_gh_repo_flag(words):
    """`gh -R owner/repo pr create` and `gh --repo owner/repo pr create` (also `-R=...`, `--repo=...`) as `gh pr create`: the repo flag before the subcommand does not change what the command is.
    Only a flag that comes straight after `gh` is dropped, and only when it is the repo flag; anything else is left as typed."""
    if words[:1] != ["gh"]:
        return words
    top = normalise([("gh", "")], words[1:], until_positional=True)
    if not top.positional or set(top.names()) != {"repo"}:
        return words
    return ["gh"] + words[1 + top.consumed:]


def door_rule(walk, ctx):
    """Door delivery (cmd doors): a playbook rule that names a shell command in its `At:` line (`cmd:gh pr create`, `cmd:kubectl`) is told in one refusal per run,
    and the same command again passes. The rules, the seat filter and the once-per-run record are the coordinator's renderer (`hook.ts --door`), not this file:
    this rule only asks it, and only for a command whose words start with a prefix in the renderer's index, so node is not started for any other command.
    The caller supplies `ctx.run` (the harness session id) and `ctx.door`, an object with `cmds()` (the indexed prefixes, a list of word strings) and `render(command_text)`
    (the refusal text or None). Without either, or on any error, the rule does nothing: the command runs. It runs last, so a command another rule refuses is refused by that
    rule first and its door rules are not marked told. The renderer writes the log line of what it told; the caller does not log this refusal again (`refuse_pattern_kill.py`)."""
    door = ctx.door
    if door is None or not ctx.run:
        return None
    prefixes = [p.split() for p in door.cmds() if p.strip()]
    if not prefixes:
        return None
    asked = set()
    for cmd in walk.cmds:
        words = _without_gh_repo_flag([_base(cmd.words[0])] + list(cmd.words[1:]))
        if not any(words[:len(prefix)] == prefix for prefix in prefixes):
            continue
        text = " ".join(words)
        if text in asked:
            continue
        asked.add(text)
        told = door.render(text)
        if told:
            return told
    return None


# --- bash-engine: a hand-typed Loop Engine write on a lead's or the coordinator's run (design step S2h)
ENGINE_WRITES = ("start", "append", "event", "terminate")  # the four verbs of `loop-engine --help` that change a run; reclaim only trims finished runs' payloads and is not a run write
LEAD_RUN = re.compile(r"lead-[^/\s]+-[0-9]+")  # the whole shape the workflow commands make: `lead-<slug>-<n>`; `lead-a-b` (no number), `leader-1` and `lead-1` are not it
COORDINATOR_RUN = re.compile(r"coordinator-loop-[^/\s]+")
UNREADABLE_ID = re.compile(r"[$`*?\[]")  # a variable, a command substitution or a glob: the shell fills the id in after the hook has read the text
ENGINE_OVERRIDE = "BASH_ENGINE_OVERRIDE"  # the way past: `BASH_ENGINE_OVERRIDE='<why>' loop-engine ...`, an assignment on the command itself, so one command is one use
ENGINE_FIX = {  # (kind of run, verb) -> the workflow command that does the move
    ("lead", "start"): "`workflows lead enrol NAME` starts a workstream's lead run; `workflows lead start-run --provider lean-change --workstream NAME` starts a linked change run",
    ("lead", "append"): "`workflows lead catch-up NAME` (it replays moves and repairs a claim with no settle); `workflows lead note --did TEXT [--for ITEM]` records a move that has no command",
    ("lead", "event"): "`workflows lead catch-up NAME` (it replays moves and repairs a claim with no settle); `workflows lead note --did TEXT [--for ITEM]` records a move that has no command",
    ("lead", "terminate"): "`workflows lead cancel RUN --why TEXT` ends one run, `workflows lead retire NAME` ends a workstream's run",
    ("coordinator", "start"): "`workflows coordinator enrol` starts the loop, `workflows coordinator roll` replaces it",
    ("coordinator", "append"): "`workflows coordinator release EVENT --why TEXT` puts a wedged loop back to waiting, `workflows lead catch-up NAME` repairs a claim with no settle",
    ("coordinator", "event"): "`workflows coordinator release EVENT --why TEXT` puts a wedged loop back to waiting, `workflows lead catch-up NAME` repairs a claim with no settle",
    ("coordinator", "terminate"): "`workflows coordinator retire` ends the loop, `workflows coordinator roll` replaces it",
}
ENGINE_NOT_BUILT = ("workflows lead catch-up", "workflows lead note")  # commands a refusal names that are not deployed yet; when they are, make this `()` and the sentence is gone
BASH_ENGINE = (
    "`loop-engine %s %s` is refused in agent sessions: that is %s, whose record the workflow commands keep, and a hand-typed engine write on it skips their checks. "
    "Use %s. If none of them can make the move, one command takes this refusal with a logged reason: put the reason on that command, "
    "`" + ENGINE_OVERRIDE + "='<why>' loop-engine %s ...` (the use is written to the guard log with the reason and counted; an exported variable does not count, so each command needs its own)."
)
BASH_ENGINE_UNREAD = (
    "`loop-engine %s` is refused in agent sessions: its run id (`%s`) is filled in by the shell, so the hook cannot tell whether it is a lead's or the coordinator's run (`lead-<slug>-<n>`, `coordinator-loop-...`). "
    "Write the run id out in the command. For a lead's or the coordinator's run use the `workflows lead|coordinator` commands: `workflows lead catch-up NAME`, `cancel RUN --why TEXT`, `retire NAME`, `workflows coordinator release|retire|roll`. "
    "If a variable is what the job needs, one command takes this refusal with a logged reason: `" + ENGINE_OVERRIDE + "='<why>' loop-engine %s ...` (logged with the reason and counted)."
)


def _with_not_built(message):
    """The refusal text, with one sentence added when it names a command that is not built yet (ENGINE_NOT_BUILT): say so, and that the way past today is the override on that one command."""
    if not any(name in message for name in ENGINE_NOT_BUILT):
        return message
    names = " and ".join("`%s`" % name for name in ENGINE_NOT_BUILT)
    return message + " Note: %s are not built yet, so until they are the way past is `%s='<why>'` on that one command." % (names, ENGINE_OVERRIDE)


def _run_kind(word):
    """"lead" or "coordinator" when the word is the id of a lead's or the coordinator's run (the whole word), else None."""
    if LEAD_RUN.fullmatch(word):
        return "lead"
    return "coordinator" if COORDINATOR_RUN.fullmatch(word) else None


def _attached(words):
    """The values of `--run=ID`, `--run-id=ID` and `--id=ID` words (read one word at a time through the flag table): they name the run whatever other flag the table lacks, so the whole-word fallback reads them too."""
    found = []
    for word in words:
        if word.startswith("-") and "=" in word:
            one = normalise([("loop-engine", "")], [word])
            found += [v for name in ("run", "run-id", "id") for v in one.values(name)]
    return found


def _engine_write(words):
    """(verb, the words that can be the run id, the words that are exactly the id's place) of a `loop-engine` write, else None. A write names its run by a flag (`--run`, `--run-id`, `--id`, before or after the verb)
    or else as the first word after the verb (`start` names it only by flag), after every flag the engine takes in any spelling (FLAG_ROWS). A flag the table lacks may take the next word, so the id cannot be
    placed: then every word of the command is a candidate."""
    top = normalise([("loop-engine", "")], words[1:], until_positional=True)
    if top.unknown:
        verb = next((w for w in words[1:] if w in ENGINE_WRITES), None)
        return (verb, words[1:] + _attached(words[1:]), _attached(words[1:])) if verb else None
    verb = top.positional[0] if top.positional else None
    if verb not in ENGINE_WRITES:
        return None
    tail = top.tail if top.tail or len(top.positional) < 2 else top.positional[1:]  # `loop-engine -- event ID E`: after the dashes everything is a plain word
    read = normalise([("loop-engine", ""), ("loop-engine", verb)] if ("loop-engine", verb) in FLAG_ROWS else [("loop-engine", "")], tail)
    if read.unknown:
        return verb, tail + _attached(tail), _attached(tail)
    named = [v for flags in (top, read) for name in ("run", "run-id", "id") for v in flags.values(name)]
    if named or verb == "start":
        return verb, named, named
    return verb, read.positional[:1], read.positional[:1]


def bash_engine_rule(walk, ctx):
    for cmd in walk.cmds:
        if _base(cmd.words[0]) != "loop-engine":
            continue
        write = _engine_write(cmd.words)
        if not write:
            continue
        verb, candidates, placed = write
        kinds = {w: _run_kind(w) for w in candidates}
        kind = next((k for k in kinds.values() if k), None)
        unread = next((w for w in placed if UNREADABLE_ID.search(w)), None) if not kind else None
        if not kind and not unread:
            continue
        reason = next((w.partition("=")[2].strip() for w in reversed(cmd.assigns) if w.partition("=")[0] == ENGINE_OVERRIDE), "")
        if reason:  # the way past: this one command, with its reason, written to the guard log
            walk.notes.append(("bash_engine", "loop-engine " + verb, {"reason": "override", "why": reason[:300], "run_kind": kind or "unread"}))
            continue
        if kind:
            run = next(w for w, k in kinds.items() if k)
            message = Matched(_with_not_built(BASH_ENGINE % (verb, run, "a lead's run" if kind == "lead" else "the coordinator's run", ENGINE_FIX[(kind, verb)], verb)), "loop-engine " + verb)
            message.log = {"reason": "write on a %s run" % kind, "run_kind": kind}
        else:
            message = Matched(_with_not_built(BASH_ENGINE_UNREAD % (verb, unread, verb)), "loop-engine " + verb)
            message.log = {"reason": "run id not readable", "run_kind": "unread"}
        return message
    return None


APPLY_OVERRIDE = "DOTFILES_APPLY_OVERRIDE"  # the way past: `DOTFILES_APPLY_OVERRIDE='<why>' chezmoi apply ...`, an assignment on the command itself, so one command is one use
CHEZMOI_SOURCE = ".local/share/chezmoi"  # under $HOME: chezmoi's source directory, the checkout `dotfiles-apply` moves to a tested commit
SOURCE_GIT = {"pull", "merge", "checkout", "reset"}  # the git commands that bring other commits or another tree into that checkout
SCRIPT_RUNNERS = SHELLS | {".", "source", "python", "python3", "node", "perl", "ruby"}  # a script given to one of these runs by hand
SCRIPT_SPELLING = "run_* script by hand"  # the name the guard log keeps for a by-hand run of a script of the chezmoi source
APPLY_REFUSED = (
    "%s is refused in agent sessions: it puts a dotfiles commit on this machine that no main run has tested (a half-landed change once broke `pr-open` for every agent for hours). "
    "Use `dotfiles-apply [--contains SHA] [PATH...]`: it asks `ci-main-status --tip dotfiles --contains SHA` for a tested main commit, moves the chezmoi source checkout to that commit and no other, "
    "shows the diff, applies, and exits 1 unless what you asked for is applied; `dotfiles-apply --help` says the rest. "
    "If it cannot make the move, one command takes this refusal with a logged reason: put the reason on that command, "
    "`" + APPLY_OVERRIDE + "='<why>' <command>` (the use is written to the guard log with the reason and counted; an exported variable does not count, so each command needs its own)."
)
APPLY_REFUSED_WORK = (
    "%s is refused in agent sessions: an agent applies dotfiles on the work Mac only with the owner's confirmation for that action, and the gated apply command is not installed here. "
    "With that confirmation, one command takes this refusal with a logged reason: put the reason on that command, "
    "`" + APPLY_OVERRIDE + "='<why>' <command>` (the use is written to the guard log with the reason and counted; an exported variable does not count, so each command needs its own)."
)


def _flag_on(*argvs, name):
    """Whether the boolean flag `name` is on in these Argvs (the last spelling wins, as chezmoi's flag library reads them): bare or `=true`, not `=false`."""
    value = [v for argv in argvs for n, v, _ in argv.flags if n == name]
    return bool(value) and value[-1] not in ("0", "f", "F", "false", "False", "FALSE")


def _chezmoi_apply(cmd):
    """(the spelling of a chezmoi command that applies, the first flag the table lacks when that decides it) for `chezmoi`: apply, update, init --apply, `git pull|merge|checkout|reset` through chezmoi; (None, None) for the rest."""
    top = normalise([("chezmoi", "")], cmd.words[1:], until_positional=True)
    if top.unknown:
        return "chezmoi", top.unknown[0]
    sub = top.positional[0] if top.positional else None
    if sub == "git":
        args = top.tail[1:] if top.tail[:1] == ["--"] else top.tail
        _, git_sub, read = _git_parts(["git"] + args)
        if git_sub in SOURCE_GIT:
            return "chezmoi git " + git_sub, None
        return None, None
    if sub not in ("apply", "update", "init"):
        return None, None
    read = normalise([("chezmoi", ""), ("chezmoi", sub)], top.tail)
    if read.unknown:
        return "chezmoi " + sub, read.unknown[0]
    argvs = (top, read)
    if sub == "update":  # it pulls the source checkout first, so a dry run still moves it
        return "chezmoi update", None
    if _flag_on(*argvs, name="dry-run"):
        return None, None
    if sub == "init":
        return ("chezmoi init --apply", None) if _flag_on(*argvs, name="apply") else (None, None)
    return "chezmoi apply", None


def _in_source(path, home):
    root = os.path.normpath(os.path.join(home, CHEZMOI_SOURCE))
    path = os.path.normpath(path)
    return path == root or path.startswith(root + os.sep)


def _apply_command(cmd, home):
    """(the spelling of the command, the first flag the table lacks when that decides it) for a command that puts an untested commit on this machine, else (None, None): `chezmoi apply|update|init --apply`,
    `dotfiles-update`, a `run_*` script of the chezmoi source run by hand, and git `pull|merge|checkout|reset` in that checkout."""
    name = _base(cmd.words[0])
    if name == "dotfiles-update":
        return "dotfiles-update", None
    if name == "chezmoi":
        return _chezmoi_apply(cmd)
    if name == "git":
        top, sub, _ = _git_parts(cmd.words)
        if not any(_in_source(place, home) for place in _git_places(cmd, top, home)):
            return None, None
        if top.unknown:  # a git option the table does not list: the subcommand cannot be told
            return "git", top.unknown[0]
        return ("git " + sub, None) if sub in SOURCE_GIT else (None, None)
    for word in [cmd.words[0]] + (cmd.words[1:] if name in SCRIPT_RUNNERS else []):
        path = None if word.startswith("-") else _resolve(word, cmd.cwd, home)
        if path and _in_source(path, home) and os.path.basename(path).startswith("run_"):
            return SCRIPT_SPELLING, None
    return None, None


def apply_rule(walk, ctx):
    if ctx.profile not in GATE_PROFILES:
        return None
    for cmd in walk.cmds:
        spelling, unknown = _apply_command(cmd, walk.home)
        if not spelling:
            continue
        reason = next((w.partition("=")[2].strip() for w in reversed(cmd.assigns) if w.partition("=")[0] == APPLY_OVERRIDE), "")
        if reason:
            walk.notes.append(("apply", spelling, {"reason": "override", "why": reason[:300]}))
            continue
        if unknown:
            refused = Matched(UNKNOWN_FLAG % (spelling, unknown, spelling), spelling)
            refused.log = {"reason": "flag not in FLAG_ROWS", "flag": unknown}
            return refused
        said = "a by-hand run of a `run_*` script from the chezmoi source" if spelling == SCRIPT_SPELLING else "`%s`" % spelling
        refused = Matched((APPLY_REFUSED if ctx.profile == "personal" else APPLY_REFUSED_WORK) % said, spelling)
        refused.log = {"reason": "applies an untested commit"}
        return refused
    return None


RULES = (poll_rule, heredoc_rule, kube_rule, merge_rule, pr_body_rule, issue_body_rule, public_comment_rule, docker_rule, heavy_rule, stash_rule, live_git_rule, credential_rule, home_search_rule, bash_engine_rule, apply_rule, door_rule)


def refusal(text, ctx):
    """(rule name, refusal message, matched command name or None) for the command text, or None. The matched name is from the rule's fixed list, never the command text."""
    walk = Walk(text, ctx.cwd, (ctx.env or {}).get("HOME"), ctx.is_dir)
    for rule in RULES:
        message = rule(walk, ctx)
        if message:
            return rule.__name__.replace("_rule", ""), message, getattr(message, "matched", None)
    for note in walk.notes if ctx.note else ():  # a way past is logged only when the command ran: no rule refused it
        ctx.note(*note)
    return None


def check(text, ctx):
    """The refusal message for the command text, or None."""
    found = refusal(text, ctx)
    return found[1] if found else None

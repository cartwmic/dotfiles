# Private Mac fallback

Only the personal publishing computer starts work. There is no webhook, public runner or schedule. Never cancel GitHub’s job. Wait for GitHub to end it after at least 15 minutes and confirm that no Mac was assigned and no step started. A queued job, a manual cancellation or a missing confirmation cannot qualify. The Mini uses the existing login, so reviewed code can read its files even with a temporary home. Apple silicon can miss Intel faults.

Use the trusted main checkout and the matching deployed landing client. Build the worker there with the pinned Blood compiler and put the resulting directory first on the private caller's PATH.

```sh
worker_dir=$(mktemp -d)
(cd scripts/mini-worker && blood --db "$worker_dir/db" build --release -o "$worker_dir/mini-worker")
previous_path=$PATH
export PATH="$worker_dir:$PATH"
```

Both commands check the checkout before reserving an attempt. Use the GitHub HTTPS, `git@github.com:` or `ssh://git@github.com/` address for this repository, with or without `.git`.

For a reviewed pull request to main, run the following privately as soon as GitHub confirms the unassigned cancellation. The final check, `ci-ok`, has five minutes from its own start after its dependencies finish. Setup and verification use part of that time. Submission alone cannot authorize a merge. If the check expires, start a new GitHub attempt. A result never carries over.

```sh
node "$HOME/.local/share/agent-harness/workflow_clients/land-ready.ts" mini-test PR_NUMBER
```

For a release tag on main, name the merged review that covers its build inputs and a new directory. Both hosted Linux jobs must have succeeded.

```sh
python3 scripts/blood_release.py prepare-mini RUN MERGED_PR DIR PACKAGE...
```

Review the printed checksums alongside both Linux downloads in the normal pins change. From that reviewed checkout, use `python3 scripts/blood_release.py publish-mini RUN PINS_PR DIR`. The repository report and unanswered-comment selector always wait for GitHub. Only the confirmed missing job can be replaced. All other required results must pass.

The private caller checks the repository, review, revision, run, attempt and job. Only the repository owner's account can attest to the result. A holder of that account's write token could impersonate it. The Mini receives a Git bundle and worker source over SSH without agent forwarding. It receives no publishing token. The worker checks coverage, the pooled commands, the sorted verbose skip lines from the hosted suite and the saved outputs. Review a changed skip list against a successful hosted run before updating its digest. Release preparation checks the personal archive set and records the selected files' manifest digest. Publication verifies individual pins again.

Only one job runs at once. Pacific quiet hours are 19:30–21:00 and 00:10–00:25. A job stops after 30 seconds of critical memory pressure, more than 3 GB additional swap, or less than 20 GB free disk. A stop or lost connection gives no pass. Check the landing action log for `mini-test`, the publisher's `~/.local/state/blood/mini-release.jsonl` for releases, and the matching commit statuses. A failure blocks the change until repaired.

To disable starts in this shell, run `export PATH="$previous_path"`. Leave outstanding attempts blocked and rerun on GitHub alone after resolving any failures.

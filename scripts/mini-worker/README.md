# Private Mac fallback

Only the personal publishing computer starts work. There is no webhook, public runner or schedule. Never cancel GitHub’s job. Wait for GitHub to end it after at least 15 minutes and confirm that no Mac was assigned and no step started. A queued job, a manual cancellation or a missing confirmation cannot qualify. The Mini uses the existing login, so reviewed code can read its files even with a temporary home. Apple silicon can miss Intel faults.

Build from the same reviewed main checkout on the personal publishing computer and the Mini. Run this on each with its pinned compiler, outside any running job. The last move on the publishing computer enables private starts, so install there last.

```sh
set -eu
mkdir -p "$HOME/.local/bin"
worker_dir=$(mktemp -d)
(cd scripts/mini-worker && blood --db "$worker_dir/db" build --release -o "$worker_dir/mini-worker")
install -m 755 "$worker_dir/mini-worker" "$HOME/.local/bin/mini-worker.new"
mv "$HOME/.local/bin/mini-worker.new" "$HOME/.local/bin/mini-worker"
```

The Mini needs the main checkout, Python 3.14 and Node 24 under mise, and the same jq as the hosted Mac for the saved settings comparisons. Install jq for this worker only before enabling the publisher.

```sh
set -eu
dest="$HOME/.local/share/mini-worker/bin"
mkdir -p "$dest"
curl -fLsS https://github.com/jqlang/jq/releases/download/jq-1.8.2/jq-macos-arm64 -o "$dest/jq.new"
echo "2d75340ba57a4b4b4c8708a21c2dc8e958a48aaa8bba13b27f77f6e4c0eca07e  $dest/jq.new" | shasum -a 256 -c -
chmod 755 "$dest/jq.new"
mv "$dest/jq.new" "$dest/jq"
```

Both commands check the checkout before reserving an attempt. Use the GitHub HTTPS, `git@github.com:` or `ssh://git@github.com/` address for this repository, with or without `.git`.

While the private landing command waits for a required GitHub check, it tries the cancelled Mac job once. Listing ready changes never starts work. For a reviewed pull request outside that wait, run the following privately as soon as GitHub confirms the unassigned cancellation. The final check, `ci-ok`, has five minutes from its own start after its dependencies finish. Setup and verification use part of that time. Submission alone cannot authorize a merge. If the check expires, start a new GitHub attempt. A result never carries over.

```sh
node "$HOME/.local/share/agent-harness/workflow_clients/land-ready.ts" mini-test PR_NUMBER
```

For a release tag on main, name the merged review that covers its build inputs and a new directory. Both hosted Linux jobs must have succeeded.

```sh
python3 scripts/blood_release.py prepare-mini RUN MERGED_PR DIR PACKAGE...
```

Review the printed checksums alongside both Linux downloads in the normal pins change. From that reviewed checkout, use `python3 scripts/blood_release.py publish-mini RUN PINS_PR DIR`. The repository report and unanswered-comment selector always wait for GitHub. Only the confirmed missing job can be replaced. All other required results must pass.

The private caller checks the repository, review, revision, run, attempt and job. Only the repository owner's account can attest to the result. A holder of that account's write token could impersonate it. The Mini receives a Git bundle over SSH without agent forwarding. It receives no publishing token. The worker checks coverage, the pooled commands, the sorted verbose skip lines from the hosted suite and the saved outputs. Review a changed skip list against a successful hosted run before updating its digest. Release preparation checks the personal archive set and records the selected files' manifest digest. Publication verifies individual pins again.

Only one job runs at once. Pacific quiet hours are 19:30–21:00 and 00:10–00:25. A job stops after 30 seconds of critical memory pressure, more than 3 GB additional swap, or less than 20 GB free disk. A stop or lost connection gives no pass. Read the private worker output in `~/.local/state/mini-worker/RUN-ATTEMPT-JOB.log`. Check the landing action log for `mini-test`, the publisher's `~/.local/state/blood/mini-release.jsonl` for releases, and the matching commit statuses. A failed Mac test blocks that merge across all retries, even after a hosted or private pass. Push a repaired commit or test a new merge after main moves. A stop without a result allows a later attempt.

To disable starts on the publisher, run `mv ~/.local/bin/mini-worker ~/.local/bin/mini-worker.disabled`. Use GitHub alone for future attempts. A retry cannot clear a recorded failure on the same merge.

## Mac job coverage

The worker checks the complete release workflow and the ordinary Mac job against reviewed Git object hashes before running either one. A changed step, action, condition or setting stops the job. Compare the steps below with both workflows and repeat the package and test checks before updating either hash.

| Hosted release step, in order | Private equivalent |
| --- | --- |
| Checkout | Check out the exact tagged commit from the bundle. |
| Verify release tag | Run the tag and fetched commit checks against the bundle. |
| Verify compiler and readelf | Run the same shell block. Only Linux runs readelf. |
| Install pinned Blood compiler | Run the same installer and version check. |
| Build, verify and package | Run the packaging command on personal sources only. |
| Run unpacked repository report | GitHub only. The worker excludes the repository report. |
| Compare report with Python | Linux only. |
| Check packaged unanswered-comment selector | GitHub only. The worker excludes the selector. |
| Check protected chats and queued messages | Unpack the new pace-check archive and run the same tests against its executable. |
| Upload artifacts | Return the personal archives privately after all checks pass. |

| Hosted ordinary test step, in order | Private equivalent |
| --- | --- |
| Checkout and fetch main | Check out the exact merge and set origin/main from the verified base in the bundle. |
| Set up Python | Use the installed Python 3.14. |
| Install chezmoi and mise | Run the same installers and version checks. |
| Disable connections | Load the same offline environment and command wrappers. |
| Check pool coverage | Run the same coverage command. |
| Run suites | Run the same pool with four workers. Check counts and skips. |
| Compare saved effects | Run the same comparison on exit, including after a test failure. |
| Keep failed captures | Save available captures privately under ~/mini-failed.* on the Mac and log the directory. |

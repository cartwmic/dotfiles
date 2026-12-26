# Enforced rules

These rules describe the scope of each proof. The hook supplies the commands to use after a refusal.

## Shell commands

<!-- rule quote-heredocs tier=3 proof=bash.heredoc -->
Quote the delimiter when a here-document contains literal backticks.

<!-- rule homelab-context tier=3 proof=bash.kube -->
Keep personal cluster commands on the homelab context.

<!-- rule detach-agent-volume tier=3 proof=bash.rollout -->
Use the agent host restart helper so the volume detaches first.

<!-- rule protected-merge tier=3 proof=bash.raw_merge -->
Use Land where the personal merge policy requires it.

<!-- rule chain-merge-checks tier=3 proof=bash.merge -->
Chain both merge checks before a direct merge.

<!-- rule check-pr-body tier=3 proof=bash.pr_body -->
Submit pull request text through the checked file route.

<!-- rule source-issues tier=3 proof=bash.issue_body -->
Open an issue with `issue-open`. It reads the text for private details. The hook refuses the direct route on every personal machine, and on the work computer while it has its coordinator checkout.

<!-- rule protect-commit-status tier=3 proof=bash.status_write -->
Agents cannot write commit statuses.

<!-- rule check-public-comment tier=3 proof=bash.public_comment -->
On the work computer, check comment text before posting to a repository of unknown or public visibility. On personal machines, the `gh` wrapper checks it at posting time.

<!-- rule remote-containers tier=3 proof=bash.docker -->
Run container workloads off the personal Linux desktop.

<!-- rule route-heavy-tests tier=3 proof=bash.heavy -->
Send heavy suites from personal Linux to the cluster.

<!-- rule preserve-stash tier=3 proof=bash.stash -->
Leave the shared stash list unchanged.

<!-- rule protect-live-checkout tier=3 proof=bash.live_git -->
On the work computer, leave the running coordinator’s checkout unchanged.

<!-- rule work-link-access tier=3 proof=bash.shartifacts_link -->
Keep internal artifact links out of work issue and pull request text.

<!-- rule protect-credential-files tier=3 proof=bash.credential -->
Use the redacting reader for credential files.

<!-- rule narrow-search tier=3 proof=bash.home_search -->
Search inside a project directory.

<!-- rule work-run-writes tier=3 proof=bash.bash_engine -->
Use the workflow for writes to a lead’s or coordinator’s run on work.

<!-- rule preserve-vouch-switch tier=3 proof=bash.shartifact_switch -->
Only the operator can disable the personal publication check.

<!-- rule tested-dotfiles tier=3 proof=bash.apply -->
Use the tested dotfiles apply command.

<!-- rule deliver-command-guidance tier=3 proof=bash.door -->
When the coordinator supplies guidance for a command, stop and show it before execution.

## Model decisions

These proofs check the response to a positive and negative decision. They do not measure classifier accuracy.

<!-- rule check-assertions tier=3 proof=agent.unverified-assertion -->
Stop on a flagged unsupported assertion.

<!-- rule check-quantities tier=3 proof=agent.quantitative-show-work -->
Stop on a flagged figure whose calculation is missing.

<!-- rule check-empty-promises tier=3 proof=agent.empty-promise -->
Stop on a flagged promise to work differently that has no matching open task, card, lead, pull request, or code change behind it.

<!-- rule check-intent tier=3 proof=agent.intent-preservation -->
Refuse a delivery flagged for dropped intent.

<!-- rule check-claims tier=3 proof=agent.claim-check -->
Refuse a claim flagged as unsupported by its evidence.

## Claude seat permissions

The seat policy defines class membership. On the work computer each seat's settings file denies its classes, and these proofs check the rendered deny lists. Everywhere else there is one Claude set-up: the check of the caller refuses a read-only thread every class, and these proofs ask it.

<!-- rule deny-artifacts tier=3 proof=seat.artifact -->
Deny the built-in artifact tool.

<!-- rule deny-unused-tools tier=3 proof=seat.unused_orchestration -->
Deny unused orchestration tools.

<!-- rule deny-questions tier=3 proof=seat.user_question -->
Deny the blocking question tool.

<!-- rule deny-file-edits tier=3 proof=seat.file_write -->
Deny file edits and writes.

<!-- rule deny-notebook-edits tier=3 proof=seat.notebook_write -->
Deny notebook edits.

<!-- rule deny-worktrees tier=3 proof=seat.worktree -->
Deny worktree changes.

<!-- rule deny-scheduling tier=3 proof=seat.schedule -->
Deny scheduled jobs.

<!-- rule deny-agent-control tier=3 proof=seat.agent_control -->
Deny agent messages and stops.

<!-- rule deny-design-sync tier=3 proof=seat.design_sync -->
Deny design synchronization.

<!-- rule deny-thread-control tier=3 proof=seat.t3_orchestration -->
Deny every T3 tool but the one that hands back a result.

<!-- rule deny-notifications tier=3 proof=seat.notify -->
Deny push notifications to a read-only thread.

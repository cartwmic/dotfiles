#!/bin/sh
# ci-proof-shape.sh BASE_SHA HEAD_SHA: the CI step that runs check-proof-shape on a pull request (dotfiles#1926).
# It diffs from the merge base, so mock lines main removed after the branch point are not read as added. When the PR edits the check itself
# (check_proof_shape/ or the command), it runs the copy at BASE_SHA (main's), so a PR cannot loosen the check and pass itself.
# Run it from the repository root. Way back: put `python3 dot_local/bin/executable_check-proof-shape --base "$MERGE_BASE" --head "$HEAD_SHA"` back in the step.
set -eu
base=${1:?usage: ci-proof-shape.sh BASE_SHA HEAD_SHA}
head=${2:?usage: ci-proof-shape.sh BASE_SHA HEAD_SHA}
merge_base=$(git merge-base "$base" "$head")
echo "proof shape: diff $merge_base..$head (merge base of $base and the head)"
command=dot_local/bin/executable_check-proof-shape
if git diff --name-only "$merge_base" "$head" | grep -qE '^(dot_local/share/agent-harness/check_proof_shape/|dot_local/bin/executable_check-proof-shape$)'; then
  copy=$(mktemp -d)
  git archive "$base" dot_local/bin/executable_check-proof-shape dot_local/share/agent-harness/check_proof_shape | tar -x -C "$copy"
  command=$copy/dot_local/bin/executable_check-proof-shape
  echo "proof shape: the PR edits the check, so main's copy at $base runs it"
fi
python3 "$command" --base "$merge_base" --head "$head"

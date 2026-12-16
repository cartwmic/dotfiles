#!/bin/sh
# ci-proof-shape.sh BASE_SHA HEAD_SHA: the CI step that runs check-proof-shape on a pull request (dotfiles#1926).
# It diffs from the merge base, so mock lines main removed after the branch point are not read as added.
# The check always runs from a clean copy of its two paths (the library folder and the command) with `python3 -I`, so a stray module in the
# checkout (a uuid.py beside the library, say) cannot replace part of it. The copy comes from BASE_SHA (main) when the PR edits either path
# (a rename or a symlink counts as an edit), and from HEAD_SHA otherwise, so a PR cannot loosen the check and pass itself.
# Which copy judged goes in the check's log as check_from. Run it from the repository root.
# Way back: put `python3 dot_local/bin/executable_check-proof-shape --base "$MERGE_BASE" --head "$HEAD_SHA"` back in the step.
set -eu
base=${1:?usage: ci-proof-shape.sh BASE_SHA HEAD_SHA}
head=${2:?usage: ci-proof-shape.sh BASE_SHA HEAD_SHA}
merge_base=$(git merge-base "$base" "$head")
echo "proof shape: diff $merge_base..$head (merge base of $base and the head)"
paths="dot_local/bin/executable_check-proof-shape dot_local/share/agent-harness/check_proof_shape"
ref=$head
from="head:$head"
if git diff --name-only --no-renames "$merge_base" "$head" | grep -qE '^(dot_local/share/agent-harness/check_proof_shape(/|$)|dot_local/bin/executable_check-proof-shape$)'; then
  ref=$base
  from="main:$base"
  echo "proof shape: the PR edits the check, so main's copy at $base runs it"
fi
copy=$(mktemp -d)
trap 'rm -rf "$copy"' EXIT
# shellcheck disable=SC2086
git archive "$ref" $paths | tar -x -C "$copy"
CHECK_PROOF_SHAPE_FROM=$from python3 -I "$copy/dot_local/bin/executable_check-proof-shape" --base "$merge_base" --head "$head"

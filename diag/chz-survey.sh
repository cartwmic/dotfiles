#!/bin/bash
# every chezmoi-using suite of the macOS pool, one after another, under diag/chzshim; logs to $RUNNER_TEMP/chz
set -u
D=$RUNNER_TEMP/chz; mkdir -p "$D/bin"
export CHZ_REAL=$(command -v chezmoi)
cp diag/chzshim "$D/bin/chezmoi"
for s in tests/profiles tests/agent-events tests/t3-hub tests/mise tests/instances tests/agent-browser tests/pnpm-store tests/agent-docker tests/hub tests/launchd-reload tests/agent-scratch; do
  t=$(echo "$s" | tr / _)
  CHZ_TAG=$t CHZ_LOG="$D/$t.tsv" PATH="$D/bin:$PATH" GOMAXPROCS=1 python3 -m unittest discover -s "$s" >"$D/$t.out" 2>&1
  echo "SURVEY $s rc=$? calls=$(cat "$D/$t.tsv" 2>/dev/null | wc -l) $(tail -1 "$D/$t.out")"
done

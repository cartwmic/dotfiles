#!/bin/bash
set -uo pipefail; name=$1 sha=$2 end=$((SECONDS+60*$3)); last=
[[ $name =~ ^[[:alnum:]_.-]+$ ]] || exit 2
started=$(date -u +%FT%TZ)
receipt=$HOME/tmp/apply-$name
mkdir -p -m 700 "$receipt" || exit 1
finish_wait() {
  jq -cn --arg id "$name-$$" --arg utc "$started" --arg revision "$sha" --arg step "$last" \
    --argjson exit "$1" --argjson seconds "$SECONDS" \
    '{id:$id,utc:$utc,revision:$revision,action:"wait",step:$step,exit:$exit,seconds:$seconds}' >> "$receipt/actions.jsonl"
}
trap 'finish_wait "$?"' EXIT
while [ $SECONDS -lt $end ]; do
  if ! list=$(t3 workflow list) || [ -z "$list" ]; then now="t3 list failed"
  else now=$(grep -E '^\S+ +(running|paused|waiting|queued|pending|starting) +(review|land|change|vouch|merge-gate|watchdog-hourly|steward-\S+) ' <<<"$list" | awk '{print $3}' | sort | uniq -c | xargs); fi
  [ "$now" = "$last" ] || echo "$(date -u +%TZ) in the way: ${now:-nothing}"; last=$now
  [ -e "$HOME/tmp/need-word-$name" ] && now="the word of the Coordinator (need-word-$name) $now" && { [ "$now" = "$last" ] || echo "$(date -u +%TZ) in the way: $now"; last=$now; }
  if [ -z "$now" ]; then
    last=check-main
    [ "$(git -C ~/.local/share/chezmoi ls-remote origin refs/heads/main | cut -f1)" = "$sha" ] || { echo "STOP: main moved"; exit 1; }
    last=install
    echo "$(date -u +%TZ) start"; BLOCK='review|land|change|vouch|merge-gate|watchdog-hourly|steward-[^ ]+' bash "$(dirname "$0")/install-any.sh" "$name" "$sha" go; r=$?; echo "$(date -u +%TZ) install exit $r"
    grep -h "Workflows registered" ~/.t3/userdata/logs/boot-service.log | tail -2; exit $r
  fi
  sleep 10
done
echo "GAVE UP, still in the way: $last"; exit 3

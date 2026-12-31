#!/bin/bash
set -uo pipefail; name=$1 sha=$2 end=$((SECONDS+60*$3)); last=
unset FIRST; export RUN SKIP SAVE
while [ $SECONDS -lt $end ]; do
  m=$((10#$(date -u +%M) % 10))
  if ! list=$(t3 workflow list) || [ -z "$list" ]; then now="t3 list failed"
  else now=$(grep -E '^\S+ +(running|paused|waiting|queued|pending|starting) +(review|land|change|vouch|merge-gate|watchdog-hourly|steward-\S+) ' <<<"$list" | awk '{print $3}' | sort | uniq -c | xargs); fi
  [ "$now" = "$last" ] || echo "$(date -u +%TZ) in the way: ${now:-nothing}"; last=$now
  [ -e "$HOME/tmp/need-word-$name" ] && now="the word of the Coordinator (need-word-$name) $now" && { [ "$now" = "$last" ] || echo "$(date -u +%TZ) in the way: $now"; last=$now; }
  if [ -z "$now" ] && [ $m -le 4 ]; then
    [ "$(git -C ~/.local/share/chezmoi ls-remote origin refs/heads/main | cut -f1)" = "$sha" ] || { echo "STOP: main moved"; exit 1; }
    echo "$(date -u +%TZ) start"; BLOCK='review|land|change|vouch|merge-gate|watchdog-hourly|steward-[^ ]+' bash "$(dirname "$0")/install-any.sh" "$name" "$sha" go; r=$?; echo "$(date -u +%TZ) install exit $r"
    grep -h "Workflows registered" ~/.t3/userdata/logs/boot-service.log | tail -2; exit $r
  fi
  sleep 10
done
echo "GAVE UP, still in the way: $last"; exit 3

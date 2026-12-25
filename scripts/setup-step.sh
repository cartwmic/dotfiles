#!/bin/sh
# errexit: not used because this script must outlive a failing step to write its record.
# Runs one step of setting up a computer and leaves one JSON line about it in ~/.local/state/mise-bootstrap/steps.jsonl: the step, ok, failed or
# stopped, and for a step that did not end well its last lines without secrets. The step keeps its output on the screen and its exit code; when the
# record cannot be written, the step runs all the same. Plain sh with the tools macOS and a fresh Linux have. Used by run_onchange_after_10_mise_bootstrap.sh.tmpl and, on a
# machine set up with the README's block, by chezmoi for every .sh script (its `interpreters` setting).
#
#   setup-step.sh mise ARGS...            run a mise command; its reason comes from mise's own log file, so mise keeps the terminal
#   setup-step.sh --task SCRIPT           run a mise task's script (mise calls this through MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS and sets MISE_TASK_NAME)
#   setup-step.sh --script FILE           run one of chezmoi's scripts; one that runs at every apply leaves a line only when it does not end well
#   setup-step.sh --failed NAME           record a step that failed before it could run; the reason comes on stdin
#
# SETUP_RUN, when set, is the id that ties the lines of one run together.
set -u

# The shapes learnings-monitor/capture.mjs and agent_check/usecases/engine.py filter, for sed: neither node nor python is there on a fresh machine.
# Then the value of every environment variable that is named like a secret, whatever it looks like.
without_secrets() {
  esc="$(printf '\033')"
  name='[A-Za-z0-9_-]*([Tt][Oo][Kk][Ee][Nn]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Pp][Aa][Ss][Ss]([Ww][Oo][Rr][Dd]|[Ww][Dd]|[Pp][Hh][Rr][Aa][Ss][Ee])|[Kk][Ee][Yy])[A-Za-z0-9_-]*'
  value="(\"[^\"]*\"|'[^']*'|[^[:space:],;&]+)"
  tr '\r' '\n' | sed -E \
    -e "s/$esc\[[0-9;?]*[A-Za-z]//g" \
    -e '/-----BEGIN .*PRIVATE KEY/,/-----END .*PRIVATE KEY/d' \
    -e 's/([Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]["'\'']?[[:space:]]*[:=]).*/\1 [redacted]/' \
    -e 's/([Bb][Ee][Aa][Rr][Ee][Rr][[:space:]]+)[A-Za-z0-9._~+\/=-]+/\1[redacted]/g' \
    -e 's/([A-Za-z][A-Za-z0-9+.-]*:\/\/)[^\/@[:space:]]+@/\1[redacted]@/g' \
    -e "s/(proxy[^']*)'.*'/\1[redacted]/" \
    -e 's/(https?:\/\/[^?[:space:]]*\?)[^[:space:]]*/\1[redacted]/g' \
    -e "s/(${name}[\"']?[[:space:]]*[:=][[:space:]]*)$value/\1[redacted]/g" \
    -e "s/(--${name}[[:space:]]+)$value/\1[redacted]/g" \
    -e 's/(^|[^A-Za-z0-9])(sk-|xox[baprs]-|glpat-|npm_|ops_|eyJ|AKIA|ASIA|AGE-SECRET-KEY-)[A-Za-z0-9._-]{12,}/\1[redacted]/g' \
    -e 's/(gh[pousr]_|github_pat_)[A-Za-z0-9_]+/[redacted]/g' \
    -e 's/op:\/\/[^[:space:]"]+/[redacted]/g' |
    awk 'BEGIN { for (k in ENVIRON) if (toupper(k) ~ /TOKEN|SECRET|PASS|KEY|CREDENTIAL|PROXY/ && length(ENVIRON[k]) >= 8 && !index("[redacted]", ENVIRON[k])) secret[ENVIRON[k]] }
      { for (s in secret) while (i = index($0, s)) $0 = substr($0, 1, i - 1) "[redacted]" substr($0, i + length(s)); print }'
}

# The last 20 lines of stdin, as the inside of a JSON string.
last_lines() {
  without_secrets | tr '\t' ' ' | tr -cd '\n\040-\176' | grep -v '^ *$' | tail -n 20 | cut -c 1-500 | sed 's/[\\"]/\\&/g' |
    awk '{ printf "%s%s", (NR > 1 ? "\\n" : ""), $0 }'
}

# record NAME STATUS LOG
record() (
  umask 077
  LC_ALL=C; export LC_ALL
  dir="${XDG_STATE_HOME:-$HOME/.local/state}/mise-bootstrap"
  case "$2" in 0) result=ok ;; 129 | 130 | 143) result=stopped ;; *) result=failed ;; esac
  why=""
  [ "$2" -eq 0 ] || why=",\"last_lines\":\"$(last_lines < "$3")\""
  mkdir -p "$dir" &&
    printf '{"ts":"%s","action":"setup_step","run":"%s","step":"%s","result":"%s","status":%d,"seconds":%d%s}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      "${SETUP_RUN:-}" "$1" "$result" "$2" "$(($(date +%s) - started))" "$why" >> "$dir/steps.jsonl"
) 2>/dev/null

# run_recorded NAME COMMAND...: the command, with its output on the screen and in the log.
run_recorded() {
  name="$1"
  shift
  if [ -z "$tmp" ] || ! mkfifo "$tmp/out" "$tmp/err" 2>/dev/null; then
    "$@" || status=$?
    return 0
  fi
  # Open both ends of each pipe in this shell first (through a brief O_RDWR open) and unlink the pipe paths so neither tee nor the step can block in open().
  if [ -t 1 ] && [ -t 2 ]; then
    # One pipe on a terminal so stdout and stderr keep their order.
    exec 3<>"$tmp/out" 4<"$tmp/out" 5>"$tmp/out" 3>&-
    rm -f "$tmp/out" "$tmp/err"
    { tee -a "$tmp/log" <&4 4<&-; [ ! -d "$tmp" ] || : > "$tmp/d1"; } 5>&- &
    p1=$!
    p2=""
    exec 4<&-
    { "$@" >&5 2>&5 5>&-; } 2>/dev/null || status=$? # the outer 2> hides bash's own "Terminated" line
    exec 5>&-
    : > "$tmp/d2"
  else
    exec 3<>"$tmp/out" 4<"$tmp/out" 5>"$tmp/out" 3>&-
    exec 3<>"$tmp/err" 6<"$tmp/err" 7>"$tmp/err" 3>&-
    rm -f "$tmp/out" "$tmp/err"
    { tee -a "$tmp/log" <&4 4<&-; [ ! -d "$tmp" ] || : > "$tmp/d1"; } 5>&- 6<&- 7>&- &
    p1=$!
    { tee -a "$tmp/log" <&6 >&2 6<&-; [ ! -d "$tmp" ] || : > "$tmp/d2"; } 4<&- 5>&- 7>&- &
    p2=$!
    exec 4<&- 6<&-
    { "$@" >&5 2>&7 5>&- 7>&-; } 2>/dev/null || status=$? # the outer 2> hides bash's own "Terminated" line
    exec 5>&- 7>&-
  fi
  # Up to 5 seconds for the last lines: a service the step started may keep the pipe open for good.
  tries=0
  until { [ -e "$tmp/d1" ] && [ -e "$tmp/d2" ]; } || [ "$tries" -ge 50 ]; do
    tries=$((tries + 1))
    sleep 0.1
  done
  if [ -e "$tmp/d1" ] && [ -e "$tmp/d2" ]; then
    if [ -n "$p2" ]; then wait "$p1" "$p2"; else wait "$p1"; fi 2>/dev/null || true
  fi
  if [ "$status" -ne 0 ] || [ "$only_failures" = no ]; then record "$name" "$status" "$tmp/log"; fi
}

started="$(date +%s)"
status=0
only_failures=no
mode="$1"
[ "$mode" = mise ] || shift

tmp_base="${TMPDIR:-/tmp}"
tmp="$(mktemp -d "${tmp_base%/}/setup-step.XXXXXX" 2>/dev/null)" && : > "$tmp/log" || tmp=""
trap '[ -z "$tmp" ] || rm -rf "$tmp"' EXIT
# A signal reaches the step too; this script outlives it to write the line.
trap : HUP INT TERM

case "$mode" in
  --failed)
    [ -z "$tmp" ] || { cat > "$tmp/log"; record "$1" 1 "$tmp/log"; }
    ;;
  --task)
    unset MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS # for this task only, not for what a mise call inside it starts
    run_recorded "${MISE_TASK_NAME:-task}" sh -o errexit -c "$@"
    ;;
  --script)
    name="$(basename "$1" | sed 's/^[0-9]*\.//')" # chezmoi runs a copy named <number>.<script>
    if [ "$name" = 10_mise_bootstrap.sh ]; then
      "$@" || status=$? # it records its own steps
    else
      ls "${CHEZMOI_SOURCE_DIR:-.}"/run_on*_"$name"* >/dev/null 2>&1 || only_failures=yes
      run_recorded "$name" "$@"
    fi
    ;;
  mise)
    if [ -z "$tmp" ]; then
      "$@" || status=$?
    else
      MISE_LOG_FILE="$tmp/log" "$@" || status=$?
      # The tasks of a `mise run` that worked have written their own lines.
      case "$2 $status" in "run 0") ;; *) record "$*" "$status" "$tmp/log" ;; esac
    fi
    ;;
esac
exit "$status"

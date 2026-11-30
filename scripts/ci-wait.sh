# Sourced by scripts/ci-linux.sh. `ci_wait NAME PID STARTED` waits for a background test run and, when it failed, sets status=1 and prints the line that
# scripts/ci-par.py prints for a failed suite: `FAIL NAME (exit N, S.0s)`. The merge gate (dot_local/bin/executable_ci-main-status, FAIL_LINE) reads the
# failed suites of a red main from those lines, so a test run that does not go through ci-par must print one too, or its failure is invisible to the gate.
# STARTED is `date +%s` when the run began (ci-linux.sh runs under /bin/sh, which is dash on Ubuntu and has no $SECONDS). tests/ci-main-status/test_ci_linux_fail_lines.py keeps ci-linux.sh to this rule.
ci_wait() {
  ci_wait_rc=0
  wait "$2" || ci_wait_rc=$?
  if [ "$ci_wait_rc" -ne 0 ]; then
    status=1
    printf 'FAIL %s (exit %s, %s.0s)\n' "$1" "$ci_wait_rc" "$(($(date +%s) - $3))"
  fi
}

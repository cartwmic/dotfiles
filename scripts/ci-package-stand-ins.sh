#!/bin/sh
# errexit: not used because a readlink that fails on another process must not stop the stand-in before its record and exit 127; a failed install exits where it happens.
# Stand-ins for the system packages that CI installs on one Linux leg only (PACKAGE_LEG in scripts/ci-par.py). ci.yml runs this on every other leg:
#   install   before the tests: put this file where each package puts its command, so a test finds the command and runs instead of skipping
#   check     after the tests: exit 1 when one of them was called
# Under a command's name (zsh, lsof, ...) this file is the stand-in: it records the command and its caller, never the arguments (the job's log is
# public), and fails.
log=${CI_PACKAGE_CALLS:-/tmp/ci-package-calls}   # tests set CI_PACKAGE_CALLS
case "${0##*/} ${1:-}" in
  "ci-package-stand-ins.sh install")
    [ "${GITHUB_ACTIONS:-}" = true ] || { echo "ci-package-stand-ins: install replaces commands in /usr/bin, so it runs on a GitHub machine only" >&2; exit 2; }
    for path in /usr/bin/zsh /usr/bin/lsof /usr/bin/rsync /usr/bin/bwrap /usr/sbin/sshd; do sudo install -m 755 "$0" "$path" || exit; done
    exit 0 ;;
  "ci-package-stand-ins.sh "*)
    [ -s "$log" ] || exit 0
    echo "FAIL system-packages (exit 1, 0.0s): a test called a command that only one leg has (PACKAGE_LEG in scripts/ci-par.py):"
    sort "$log" | uniq -c
    echo "Move the tests that call it to a suite folder in PACKAGE_SUITES there (a Node or Bun test as a Python test)."
    echo "For a new folder, add it to PACKAGE_SUITES and to the suite list in scripts/ci-linux.sh."
    exit 1 ;;
esac
PATH=/usr/bin:/bin   # a caller can have its own
caller=
pid=$$
while [ "${pid:-0}" -gt 1 ]; do   # up through the processes, to the suite
  out=$(readlink "/proc/$pid/fd/1") dir=$(readlink "/proc/$pid/cwd")
  case "$out" in */ci-par-suites-*) caller=$(basename "$out" | sed 's/^[0-9]*\.//; s|=|/|g'); break ;; esac   # scripts/ci-par-suites.py, out_file
  case "$dir" in */tests/*) caller=${caller:-tests/${dir##*/tests/}} ;; esac   # a split or sharded suite runs in its folder
  pid=$(sed -n 's/^PPid:[[:space:]]*//p' "/proc/$pid/status")
done
echo "${0##*/} called by ${caller:-$(cat "/proc/$PPID/comm") in $PWD}" >>"$log"
echo "${0##*/}: only one CI leg has this command (scripts/ci-package-stand-ins.sh)" >&2
exit 127

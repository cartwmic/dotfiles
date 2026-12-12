#!/bin/sh
set -u
fail=0
O=${KGATE_OUT:-/out}; mkdir -p "$O"
W=$(mktemp -d)
CI=scripts/ci-par-suites.py
HG=dot_local/bin/executable_heavy-gate
CODE="scripts/ci-par-suites.py dot_local/bin/executable_heavy-gate"
# 0. keep the fixed files; the main copies are untracked files made before launch (git show faaeb1338:<path>)
cp -p "$CI" "$W/fixed-ci"; cp -p "$HG" "$W/fixed-hg"
# 1. red: main's code (the untracked copies), new tests
cp kgate-1826-main-ci-par-suites.py "$CI"; cp kgate-1826-main-executable_heavy-gate "$HG"
red() {   # $1 dir, $2 file, $3 test, $4 expected assertion, $5 log name
  python3 -m unittest discover -v -s "$1" -p "$2" -k "$3" > "$O/$5" 2>&1; rc=$?
  if [ "$rc" -ne 0 ] && grep -q "$4" "$O/$5"; then echo "RED-AS-EXPECTED $3"; else echo "RED-UNEXPECTED $3 rc=$rc"; fail=1; fi
}
red tests/ci-par test_ci_par_suites.py test_a_suite_that_finds_no_tests_fails_with_unittests_exit_5 'AssertionError: 0 != 5' red-ci-par.log
red tests/heavy-gate test_heavy_gate.py test_an_inherited_FLOOR_KB_does_not_lower_the_floor 'AssertionError: 0 != 76' red-heavy-gate.log
cp -p "$W/fixed-ci" "$CI"; cp -p "$W/fixed-hg" "$HG"
# 2. green: each affected suite once, with the fixes; exit 0 AND the new test's own "ok" line
green() {   # $1 dir, $2 new test name, $3 log name
  python3 -m unittest discover -v -s "$1" > "$O/$3" 2>&1; rc=$?
  if [ "$rc" -eq 0 ] && grep -Eq "^$2 \(.*\) \.\.\. ok$" "$O/$3"; then echo "GREEN-OK $1 $2"; else echo "GREEN-FAIL $1 rc=$rc"; fail=1; fi
  grep -E '^Ran [0-9]+ tests' "$O/$3"; grep -cE '^(FAIL|ERROR): ' "$O/$3" | sed 's/^/failures+errors: /'
}
green tests/ci-par test_a_suite_that_finds_no_tests_fails_with_unittests_exit_5 green-ci-par.log
green tests/heavy-gate test_an_inherited_FLOOR_KB_does_not_lower_the_floor_and_still_reaches_the_job green-heavy-gate.log
# 3. every ci-par group of ci-linux.sh finds at least one test (loader errors and non-zero exits rejected before a count is read)
python3 -I - > "$O/count.log" 2>&1 <<'EOF' || fail=1
import importlib.machinery, importlib.util, subprocess, sys
ld = importlib.machinery.SourceFileLoader("test_changed", "scripts/test-changed")
spec = importlib.util.spec_from_loader("test_changed", ld); tc = importlib.util.module_from_spec(spec); ld.exec_module(tc)
counter = ("import sys, unittest\nl = unittest.TestLoader(); s = l.discover(sys.argv[1], sys.argv[2])\n"
           "sys.exit(3) if l.errors else sys.exit(4) if s.countTestCases() == 0 else print(s.countTestCases())")
groups = tc.ci_par_groups(open("scripts/ci-linux.sh").read()); total = 0; bad = []
for folder, args in groups:
    d, _, pat = args[-1].partition(":")
    p = subprocess.run([sys.executable, "-c", counter, d, pat or "test*.py"], capture_output=True, text=True)
    if p.returncode != 0: bad.append((folder, p.returncode)); continue   # checked before any count is read
    total += int(p.stdout.split()[-1])
print("GROUPS", len(groups), "TOTAL", total, "BAD", bad); sys.exit(1 if bad or not groups else 0)
EOF
grep '^GROUPS' "$O/count.log" || { echo "COUNT-CRASHED"; fail=1; }
exit $fail

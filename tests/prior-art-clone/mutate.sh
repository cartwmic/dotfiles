# mutate.sh: run the suite against copies of the command with the delete, the cap or the signal handler cut out. Every mutant must be FAILED. Run from the repo root through kgate (it edits the file in place and restores it):
#   run-and-wake -- kgate -- sh tests/prior-art-clone/mutate.sh
set -u
F=dot_local/bin/executable_prior-art-clone
cp "$F" /tmp/pac-orig
run() {
  echo "=== MUTANT: $1"
  cp /tmp/pac-orig "$F"
  python3 - "$F" "$2" "$3" <<'PY'
import sys
p, old, new = sys.argv[1:]
s = open(p).read(); assert old in s, old; open(p, "w").write(s.replace(old, new))
PY
  python3 -m unittest discover -s tests/prior-art-clone 2>&1 | grep -E '^(FAIL|ERROR):|^Ran|^OK|^FAILED' | grep -v 'RedControls'
}
echo "=== UNMUTATED"; python3 -m unittest discover -s tests/prior-art-clone 2>&1 | grep -E '^Ran|^OK|^FAILED'
run "no delete" "cleaned, safe = remove_folder(folder, base)" "cleaned, safe = False, True"
run "no cap" "if folder_bytes(folder) > cap_bytes:" "if False:"
run "no signal handler" "signal.signal(sig, on_signal)" "pass"
cp /tmp/pac-orig "$F"

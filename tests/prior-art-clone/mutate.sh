# mutate.sh: run the suite against copies of the command with the delete, the cap or the signal handler cut out. Every mutant must be FAILED. Run from the repo root through kgate (it edits the file in place and restores it):
#   run-and-wake -- kgate -- sh tests/prior-art-clone/mutate.sh
set -u
F=dot_local/bin/executable_prior-art-clone
cp "$F" /tmp/pac-orig  # the pod's throwaway copy of the tree, not your checkout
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
run "no final read" 'if outcome in ("ok", "cmd-failed") and record["bytes"] > cap_bytes:' "if False:"
run "no nice" "if shutil.which(tool[0]) for word in tool" "if False for word in tool"
run "no backoff" "self.interval = max(self.floor, 4 * took)" "self.interval = self.floor"
run "no home check" 'if home != Path("/") and Path(base).resolve().is_relative_to(home):' "if False:"
cp /tmp/pac-orig "$F"

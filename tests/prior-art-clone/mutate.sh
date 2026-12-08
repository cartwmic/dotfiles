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
run "no delete" "cleaned, safe = remove_folder(folder, base, made)" "cleaned, safe = False, True"
run "no cap" "if watch.bytes() > cap_bytes:" "if False:"
run "no signal handler" "signal.signal(sig, on_signal)" "pass"
run "no read at process end" "return code, watch.bytes() > cap_bytes" "return code, False"
run "no signal mask" "signal.pthread_sigmask(signal.SIG_BLOCK, held)" "pass"
run "no group kill" "        if proc is not None:
            kill_group(proc)" "        if proc is not None and proc.poll() is None:
            kill_group(proc)"
run "no inode check" "and (now.st_dev, now.st_ino) == made" ""
run "no resolved temp dir" "base = os.path.realpath(tempfile.gettempdir())" "base = tempfile.gettempdir()"
run "no nice" "if shutil.which(tool[0]) for word in tool" "if False for word in tool"
run "no backoff" "self.interval = max(self.floor, 4 * took)" "self.interval = self.floor"
run "no home check" 'if home != Path("/") and Path(base).is_relative_to(home):' "if False:"
cp /tmp/pac-orig "$F"

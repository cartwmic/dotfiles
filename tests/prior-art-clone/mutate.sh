#!/bin/sh
# mutate.sh: run the suite against copies of the command with one protection cut out at a time. Every mutant must turn the suite red.
# Exit 0 when the unmutated suite passes and every mutant was applied and killed; exit 1 otherwise. It edits the command in place and puts it back when it ends
# or is interrupted, so run it on a throwaway copy of the tree: through kgate, from the repo root:
#   run-and-wake -- kgate -- sh tests/prior-art-clone/mutate.sh
set -u
F=dot_local/bin/executable_prior-art-clone
orig=$(mktemp /tmp/pac-orig.XXXXXX)
out=$(mktemp /tmp/pac-out.XXXXXX)
cp "$F" "$orig"
trap 'cp "$orig" "$F"; rm -f "$orig" "$out"' EXIT
trap 'exit 130' INT TERM
survived=0
broken=0
suite() { python3 -m unittest discover -s tests/prior-art-clone >"$out" 2>&1; }
summary() { grep -E '^(Ran|OK|FAILED|FAIL:|ERROR:)' "$out" | grep -v 'RedControls'; }

echo "=== UNMUTATED"
if suite; then summary; else summary; echo "NOT GREEN: the suite fails before any mutation"; broken=$((broken + 1)); fi

run() {
  echo "=== MUTANT: $1"
  cp "$orig" "$F"
  if ! python3 - "$F" "$2" "$3" <<'PY'
import sys
path, old, new = sys.argv[1:]
text = open(path).read()
assert old in text, "text to cut not found: " + old
open(path, "w").write(text.replace(old, new))
PY
  then
    echo "NOT APPLIED"
    broken=$((broken + 1))
    return
  fi
  if suite; then
    echo "SURVIVED: the suite stayed green"
    survived=$((survived + 1))
  fi
  summary
}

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
run "no du error handling" "except OSError:  # no du to run" "except ZeroDivisionError:  # no du to run"
run "no signal code mapping" "code = 128 - code if code < 0 else code" "code = code"

echo "=== mutants that stayed green: $survived; not applied or suite not green: $broken"
[ "$survived" -eq 0 ] && [ "$broken" -eq 0 ]

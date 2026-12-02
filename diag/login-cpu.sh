#!/bin/bash
# Splits test_login_fill's cpu: Chrome (whole tree), each node run, and the rest (the test's Python, the fake op, the page server).
set -u
W=$RUNNER_TEMP/cpuwrap; mkdir -p "$W"
PY=$(command -v python3)
export CPUWRAP_REAL_node=$(command -v node) CPUWRAP_REAL_chrome="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
git show HEAD~2:tests/agent-browser/test_login_fill.py >tests/agent-browser/old_login_fill.py
for i in 1 2 3 4 5 6; do
  case $i in 1|4|5) pat=old_login_fill.py;; *) pat=test_login_fill.py;; esac
  export CPUWRAP_LOG=$RUNNER_TEMP/cpu-$i.log; : >"$CPUWRAP_LOG"
  for t in node chrome; do
    { printf '#!%s\n' "$PY"; printf 'BAKED = {"node": "%s", "chrome": "%s", "log": "%s"}\n' "$CPUWRAP_REAL_node" "$CPUWRAP_REAL_chrome" "$CPUWRAP_LOG"; cat diag/cpuwrap.py; } >"$W/$t"
    chmod +x "$W/$t"
  done
  PAT=$pat PATH="$W:$PATH" AGENT_CHROME_APP="$W/chrome" "$PY" - <<'PY'
import os, resource, subprocess, sys
r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests/agent-browser", "-p", os.environ["PAT"]], capture_output=True, text=True)
ru = resource.getrusage(resource.RUSAGE_CHILDREN)
print(r.stderr.strip().splitlines()[-1]); print("\n".join(l for l in r.stderr.splitlines() if l.startswith(("FAIL:", "ERROR:", "AssertionError", "KeyError")))[:3000])
open(os.environ["CPUWRAP_LOG"], "a").write("TOTAL %.0f\n" % (1000 * (ru.ru_utime + ru.ru_stime)))
PY
  awk -v i=$i -v pat=$pat '{s[$1]+=$2; n[$1]++} END {for (k in s) printf "LOGINCPU run %d " pat " %s n=%d ms=%d\n", i, k, n[k], s[k]}' "$CPUWRAP_LOG" | sort
done

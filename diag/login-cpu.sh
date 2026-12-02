#!/bin/bash
# Same-VM A/B of test_login_fill's Chrome flags: variant files written here from the committed test, run in turn, Chrome tree and total cpu.
set -u
W=$RUNNER_TEMP/cpuwrap; mkdir -p "$W"
PY=$(command -v python3)
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
T=tests/agent-browser/test_login_fill.py
cp $T tests/agent-browser/va_login.py
sed 's/"--mute-audio", /"--mute-audio", "--disable-gpu", /' $T >tests/agent-browser/vb_login.py
sed 's/"--mute-audio", /"--mute-audio", "--disable-gpu", "--disable-software-rasterizer", "--disable-dev-shm-usage", "--disable-renderer-backgrounding", "--disable-background-timer-throttling", /' $T >tests/agent-browser/vc_login.py
grep -c disable-gpu tests/agent-browser/v?_login.py
for i in 1 2 3 4 5 6 7 8 9; do
  case $((i % 3)) in 1) pat=va_login.py;; 2) pat=vb_login.py;; 0) pat=vc_login.py;; esac
  LOG=$RUNNER_TEMP/cpu-$i.log; : >"$LOG"
  for t in node chrome; do
    { printf '#!%s\n' "$PY"; printf 'BAKED = {"node": "%s", "chrome": "%s", "log": "%s"}\n' "$(command -v node)" "$CHROME" "$LOG"; cat diag/cpuwrap.py; } >"$W/$t"
    chmod +x "$W/$t"
  done
  PAT=$pat LOG=$LOG PATH="$W:$PATH" AGENT_CHROME_APP="$W/chrome" "$PY" - <<'PY'
import os, resource, subprocess, sys
r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests/agent-browser", "-p", os.environ["PAT"]], capture_output=True, text=True)
ru = resource.getrusage(resource.RUSAGE_CHILDREN)
print(r.stderr.strip().splitlines()[-1])
open(os.environ["LOG"], "a").write("TOTAL %.0f\n" % (1000 * (ru.ru_utime + ru.ru_stime)))
PY
  awk -v i=$i -v pat=$pat '{s[$1]+=$2; n[$1]++} END {for (k in s) printf "LOGINCPU run %d %s %s n=%d ms=%d\n", i, pat, k, n[k], s[k]}' "$LOG" | sort
done

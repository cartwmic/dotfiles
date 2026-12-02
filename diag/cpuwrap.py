"""cpuwrap.py: run REAL with this script's argv, forward SIGTERM/SIGINT to it, and append 'NAME user+sys ms' of its whole subtree (the
reaped children) to $CPUWRAP_LOG. Installed as a copy named after the tool, with CPUWRAP_REAL_<NAME> naming the real binary."""
import os, resource, signal, subprocess, sys
name = os.environ.get("CPUWRAP_NAME_" + os.path.basename(sys.argv[0]).replace("-", "_").replace(" ", "_"), os.path.basename(sys.argv[0]))
real = os.environ["CPUWRAP_REAL_" + name]
p = subprocess.Popen([real] + sys.argv[1:])
for s in (signal.SIGTERM, signal.SIGINT):
    signal.signal(s, lambda n, f: p.send_signal(n))
while True:
    try:
        rc = p.wait()
        break
    except InterruptedError:
        continue
ru = resource.getrusage(resource.RUSAGE_CHILDREN)
with open(os.environ["CPUWRAP_LOG"], "a") as f:
    f.write("%s %.0f\n" % (name, 1000 * (ru.ru_utime + ru.ru_stime)))
sys.exit(rc if rc >= 0 else 128 - rc)

import resource, subprocess, sys, os
NODE = os.environ.get("NODE", "node")
def cpu(args, n=40):
    b = resource.getrusage(resource.RUSAGE_CHILDREN)
    for _ in range(n):
        subprocess.run(args, capture_output=True)
    a = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (a.ru_utime + a.ru_stime - b.ru_utime - b.ru_stime) / n * 1000
for c in ["0", "globalThis.fetch", "fetch('http://127.0.0.1:9/').catch(()=>{})", "new WebSocket('ws://127.0.0.1:9/x').onerror=()=>{}",
          "require('node:http').get('http://127.0.0.1:9/').on('error',()=>{})"]:
    print("%6.1f ms  %s" % (cpu([NODE, "-e", c]), c))
print("%6.1f ms  agent-login (no Chrome on the port)" % cpu([NODE, "./dot_local/bin/executable_agent-login", "username", "x"]))

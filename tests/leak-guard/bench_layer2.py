#!/usr/bin/env python3
"""Step 0, layer 2 alone (AGENT-219): times a real pre-push on a work-mode.jsonl-sized diff, through the installed hook. Prints counts and seconds only.

    bench_layer2.py [--exact-flags]

Makes a temp bare remote and a clone, adds tests/golden-effects/work-mode.jsonl and docs/profiles.md in one commit, installs a pre-push hook that
runs this checkout's guard, and pushes. Terms: 2,119 made-up plain terms (bench_layer1.py make-terms, none hit). Context: one made-up line.
LEAK_GUARD_CONFIG_DIR and XDG_STATE_HOME point into the temp dir, so ~/.local/state/leak-guard/log.jsonl is not touched. The run reads
duration_s, claude_s and chunks from the temp log.jsonl. Each chunk is a real claude call (public repo content only).

The guard passes `--setting-sources ""` to claude. On the builder host that returns 401 (invalid key) for every call, so the real path never
judges. Unless --exact-flags is given, a shim on PATH drops that one pair and runs the same claude; the rest of the guard's path is unchanged.
The output says which one ran.
"""
import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
GUARD = os.path.join(REPO, "dot_local", "bin", "executable_leak-guard")
FILES = ["tests/golden-effects/work-mode.jsonl", "docs/profiles.md"]
SHIM = '''#!/usr/bin/env python3
# Bench shim (AGENT-219): drops the guard's `--setting-sources ""` pair; every other argument passes unchanged.
import os, sys
WRAPPER = %r
args, keep, i = sys.argv[1:], [], 0
while i < len(args):
    if args[i] == "--setting-sources":
        i += 2
        continue
    keep.append(args[i])
    i += 1
os.execv(WRAPPER, [WRAPPER] + keep)
'''
HOOK = '#!/bin/sh\nexec python3 %s pre-push "$1" "$2"\n' % GUARD
CONTEXT = "Work details: the names of the employer's internal systems, clients, projects, people, hosts and internal URLs or ticket ids."


def run(cmd, env=None, cwd=None, check=True):
    return subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)


def git(cwd, *args, check=True, env=None):
    return run(["git", "-C", cwd] + list(args), env=env, check=check)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--exact-flags", action="store_true", help="no shim: the guard's own claude flags")
    ap.add_argument("--context", default=CONTEXT, help="the context line the judge is given (default: a generic work-details line)")
    args = ap.parse_args()
    claude = shutil.which("claude")
    if not claude:
        raise SystemExit("claude is not on PATH; layer 2 cannot run on this host")
    with tempfile.TemporaryDirectory() as tmp:
        cfg, state, bin_dir = os.path.join(tmp, "config"), os.path.join(tmp, "state"), os.path.join(tmp, "bin")
        for d in (cfg, state, bin_dir):
            os.makedirs(d)
        terms = os.path.join(tmp, "terms.txt")
        subprocess.run([sys.executable, os.path.join(HERE, "bench_layer1.py"), "make-terms", terms, "--seed", "219", "--dots", "0", "--shape", "A"],
                       check=True, stdout=subprocess.DEVNULL)
        shutil.copy(terms, os.path.join(cfg, "terms"))
        with open(os.path.join(cfg, "context"), "w") as f:
            f.write(args.context + "\n")
        env = dict(os.environ, LEAK_GUARD_CONFIG_DIR=cfg, XDG_STATE_HOME=state)
        remote, work = os.path.join(tmp, "remote.git"), os.path.join(tmp, "work")
        run(["git", "init", "-q", "--bare", remote])
        run(["git", "init", "-q", work])
        git(work, "config", "user.email", "bench@example.invalid")
        git(work, "config", "user.name", "bench")
        git(work, "remote", "add", "origin", remote)
        with open(os.path.join(work, "README"), "w") as f:
            f.write("init\n")
        git(work, "add", "README")
        git(work, "commit", "-q", "-m", "init")
        git(work, "push", "-q", "--no-verify", "origin", "HEAD:refs/heads/main", env=env)
        for rel in FILES:
            os.makedirs(os.path.dirname(os.path.join(work, rel)), exist_ok=True)
            with open(os.path.join(work, rel), "wb") as f:
                f.write(subprocess.run(["git", "-C", REPO, "show", "HEAD:" + rel], stdout=subprocess.PIPE, check=True).stdout)
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "add the two files")
        hook = os.path.join(work, ".git", "hooks", "pre-push")
        with open(hook, "w") as f:
            f.write(HOOK)
        os.chmod(hook, 0o755)
        if not args.exact_flags:
            shim = os.path.join(bin_dir, "claude")
            with open(shim, "w") as f:
                f.write(SHIM % claude)
            os.chmod(shim, os.stat(shim).st_mode | stat.S_IXUSR)
            env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        t0 = time.time()
        push = git(work, "push", "origin", "HEAD:refs/heads/main", check=False, env=env)
        if push.returncode and not os.path.exists(os.path.join(state, "leak-guard", "log.jsonl")):
            raise SystemExit("push failed before the guard ran: %s" % push.stderr.decode(errors="replace").strip()[-300:])
        wall = round(time.time() - t0, 1)
        entries = [json.loads(l) for l in open(os.path.join(state, "leak-guard", "log.jsonl"))] if os.path.exists(
            os.path.join(state, "leak-guard", "log.jsonl")) else []
        pre = [e for e in entries if e.get("mode") == "pre-push"]
        if not pre:
            raise SystemExit("no pre-push record in the temp log; push exit %d" % push.returncode)
        e = pre[-1]
        print("flags: %s" % ("the guard's own" if args.exact_flags else "guard's flags minus --setting-sources (shim)"))
        print("terms: 2119 made-up plain terms, none hit; diff: work-mode.jsonl + profiles.md, one commit; context: %s" % ("default" if args.context == CONTEXT else "custom"))
        print("verdict=%s layer=%s findings=%s" % (e.get("verdict"), e.get("layer"), e.get("findings")))
        print("duration_s=%s claude_s=%s chunks=%s wall_s=%s push_exit=%d" % (e.get("duration_s"), e.get("claude_s"), e.get("chunks"), wall,
                                                                             push.returncode))
    return 0


if __name__ == "__main__":
    sys.exit(main())

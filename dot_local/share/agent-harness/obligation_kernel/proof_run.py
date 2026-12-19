#!/usr/bin/env python3
"""Isolated proof runner for obligation suite receipts. Standard library only.

Usage:
  proof_run.py --nonce ID --skip-parser {unittest,unittest-counted,pytest,obl-replay,declared} [--watch PATH ...] -- CMD [ARGS ...]

Runs CMD with a disposable HOME and Node compile cache, digests the watched paths before
and after, counts skips with the named parser, removes HOME and checks that it is gone. Output is
passed through to stdout, and one final line `OBL-RECEIPT <json>` records what happened.

Exit status is 0 only when CMD exits 0, the skip parser finds a count of zero, the watched paths did
not change, and teardown is clean. Any other result exits 1, and the receipt says why. A skip count
that cannot be parsed fails closed.

A directory watch covers Git-tracked working files. Explicit file watches always cover the named
file. The receipt logs the tracked Git input tree, file count, cache path and elapsed milliseconds.
Set PROOF_SCRATCH_COMPILE_CACHE=0 on the runner to turn off the cache.
"""

import argparse
import hashlib
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import re

ENV_BASE = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
ISOLATED_ENV = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "OBL_LOG", "TMPDIR", "TEMP", "TMP", "NODE_COMPILE_CACHE")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# The hard cap on one run, the idle guard, and the one switch that turns both guards off (logged by the host, recorded here).
DEADLINE_S = 300
DEADLINE_OFF_ENV = "SUITE_RECEIPT_DEADLINE_OFF"
SLOT_CPUS = 4
IDLE_MIN_WALL_S = 30
IDLE_MAX_UTIL = 0.15
DRAIN_S = 5
CPU_MAX = "/sys/fs/cgroup/cpu.max"
CPU_STAT = "/sys/fs/cgroup/cpu.stat"


class Stopped(Exception):
    """A stop signal arrived. Cleanup runs first, then the receipt says so."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def stop_on_signal(signum, frame):
    raise Stopped(signum)


def parse_env(pairs):
    """(allowed NAME=VALUE dict, reasons). A bad name, a repeated name or an isolated name is refused, never passed on."""
    env, reasons = {}, []
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not ENV_NAME.fullmatch(name) or name in ISOLATED_ENV or name in env:
            reasons.append("env-refused")
        else:
            env[name] = value
    return env, reasons


def command_env(scratch, allowed):
    """The only environment CMD gets: a fixed base, the allowed pairs, and every home-like variable inside `scratch`."""
    config, state = os.path.join(scratch, "config"), os.path.join(scratch, "state")
    os.makedirs(config)
    os.makedirs(state)
    env = dict(ENV_BASE)
    env.update(allowed)
    env.update(HOME=scratch, XDG_CONFIG_HOME=config, XDG_STATE_HOME=state, OBL_LOG=os.path.join(state, "obl.jsonl"),
               TMPDIR=scratch, TEMP=scratch, TMP=scratch)
    if os.environ.get("PROOF_SCRATCH_COMPILE_CACHE") != "0":
        env["NODE_COMPILE_CACHE"] = os.path.join(scratch, "node-compile-cache")
    return env


def tracked_files(directory):
    """Git index membership only. Read current bytes separately, excluding gitlinks as kgate does."""
    rows = subprocess.check_output(["git", "-C", directory, "ls-files", "--stage", "-z"], stderr=subprocess.DEVNULL)
    for row in rows.split(b"\0"):
        if not row or row.startswith(b"160000 "):
            continue
        meta, name = row.split(b"\t", 1)
        if not meta.endswith(b" 0"):
            raise OSError("unmerged proof input")
        yield os.fsdecode(name)


def input_tree(scratch):
    """Use Git's raw-byte tree format like kgate, without writing the checkout's index or objects."""
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if root.returncode:
        return None, 0  # standalone command outside a checkout
    directory = os.fsdecode(root.stdout.removesuffix(b"\n"))
    files = [os.fsencode(name) for name in tracked_files(directory) if os.path.lexists(os.path.join(directory, name))]
    with tempfile.TemporaryDirectory(dir=scratch) as db:
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": scratch, "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "init", "--quiet", "--bare", "--template=", db], env=env, check=True)
        os.makedirs(os.path.join(db, "info"), exist_ok=True)
        with open(os.path.join(db, "info", "attributes"), "w") as f:
            f.write("* -text -eol -filter -ident -working-tree-encoding\n")
        # --info-only computes each blob ID without copying any file contents to scratch.
        # --missing-ok then writes the tree from those IDs without requiring stored blobs.
        git = ["git", "--git-dir=" + db, "--work-tree=" + directory]
        subprocess.run([*git, "update-index", "--info-only", "--add", "-z", "--stdin"], cwd=directory, env=env,
                       input=b"".join(name + b"\0" for name in files), check=True)
        tree = subprocess.check_output([*git, "write-tree", "--missing-ok"], cwd=directory, env=env)
    return tree.decode().strip(), len(files)


def watch_digests(paths):
    """Digest of each watched path; a path that cannot be read digests as 'unreadable' (so it never matches a good one)."""
    out = {}
    for p in paths:
        try:
            out[p] = digest_path(p)
        except (OSError, subprocess.CalledProcessError):
            out[p] = "unreadable"
    return out


def digest_path(path):
    """Hash explicit files directly and directory watches by tracked name and working contents."""
    h = hashlib.sha256()
    if os.path.realpath(path) != os.path.abspath(path):
        raise OSError("watch crosses a symlink")
    if os.path.isdir(path):
        for name in tracked_files(path):
            full = os.path.join(path, name)
            if os.path.realpath(full) != os.path.abspath(full) or not os.path.isfile(full):
                raise OSError("watched input is not a regular file")
            h.update(os.fsencode(name) + b"\0")
            with open(full, "rb") as f:
                h.update(hashlib.file_digest(f, "sha256").digest())
    elif os.path.isfile(path):
        with open(path, "rb") as f:
            h.update(f.read())
    else:
        return "absent"
    return h.hexdigest()


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def count_skips(parser, output, declared_text):
    """Return the skip count for a parser, or None when it cannot be parsed (fail closed)."""
    if parser in ("unittest", "unittest-counted"):
        # One aggregate count and one verdict line. Plain unittest reads a bare OK as zero skips.
        # unittest-counted needs the explicit `OK (skipped=N)` line, so a bare OK cannot pass.
        lines = output.splitlines()
        counts = [n for n, line in enumerate(lines) if line.startswith("Ran ")]
        verdicts = [n for n, line in enumerate(lines) if re.match(r"^(?:OK|FAILED)\b", line)]
        if len(counts) != 1 or len(verdicts) != 1 or counts[0] >= verdicts[0]:
            return None
        if not re.fullmatch(r"Ran [1-9][0-9]* tests?(?: in [0-9]+(?:\.[0-9]+)?s)?", lines[counts[0]]):
            return None
        verdict = lines[verdicts[0]]
        if verdict == "OK" and parser == "unittest":
            return 0
        match = re.fullmatch(r"OK \(skipped=([0-9]+)\)", verdict)
        return int(match[1]) if match else None
    if parser == "pytest":
        if not re.search(r"^=+ .* in [0-9.]+s.*=+$", output, re.M):
            return None
        m = re.search(r"(\d+) skipped", output)
        return int(m.group(1)) if m else 0
    if parser == "obl-replay":
        m = re.search(r"^replays: (\d+)/(\d+) as recorded$", output, re.M)
        if not m or m.group(1) != m.group(2):
            return None
        return 0
    if parser == "declared":
        counts = re.findall(r"^OBL-SKIPS (\d+)$", declared_text, re.M)
        return int(counts[0]) if len(counts) == 1 else None
    return None


def cgroup_text():
    try:
        with open("/proc/self/cgroup", "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def read_text(path):
    """The file's text, or None when it cannot be read. The guards fail open on None; the deadline does not need it."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def deadline_for(off, asked):
    """The run's cap in seconds, or None when the guards are off. `asked` can only lower the cap, and it must be a finite number above 0."""
    if off:
        return None
    if asked is None:
        return DEADLINE_S
    if isinstance(asked, bool) or not isinstance(asked, (int, float)) or not math.isfinite(asked) or asked <= 0:
        raise ValueError("--deadline-s must be a finite number above 0")
    return min(asked, DEADLINE_S)


def cpu_util(cpu_s, wall_s, cpus):
    """CPU seconds used over the run, as a share of all its CPUs, to 3 places. None when any input is missing or unusable."""
    if cpu_s is None or wall_s is None or cpus is None or wall_s <= 0 or cpus < 1:
        return None
    return round(cpu_s / (wall_s * cpus), 3)


def idle_reason(off, wall_s, cpus, util):
    """'idle-cpu' when a run on more than one 4-CPU slot, lasting IDLE_MIN_WALL_S or more, used under IDLE_MAX_UTIL of its CPUs. Otherwise None."""
    if off or util is None or cpus is None:
        return None
    if cpus > SLOT_CPUS and wall_s >= IDLE_MIN_WALL_S and util < IDLE_MAX_UTIL:
        return "idle-cpu"
    return None


def cpus_of(cpu_max_text, cpu_count):
    """The CPUs the container may use, from cgroup v2 cpu.max ("quota period", or "max" for no limit). None when unknown."""
    if cpu_max_text is None:
        return None
    parts = cpu_max_text.split()
    if len(parts) != 2:
        return None
    if parts[0] == "max":
        return cpu_count
    try:
        quota, period = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return math.ceil(quota / period)


def cpu_usage_s(cpu_stat_text):
    """Seconds of CPU the cgroup has used (usage_usec from cpu.stat), or None."""
    if cpu_stat_text is None:
        return None
    for line in cpu_stat_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "usage_usec":
            try:
                return int(parts[1]) / 1e6
            except ValueError:
                return None
    return None


def kill_group(proc):
    """SIGKILL the child's process group. It may already be gone."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_bounded(proc, deadline, reasons):
    """(exit code, output bytes, killed) for a started child. Past `deadline` its group is killed and what it wrote is kept.
    Communicate returns the cumulative output each time, so the latest value is the whole output: never join two of them."""
    if deadline is None:
        out, _ = proc.communicate()
        return proc.returncode, out or b"", False
    try:
        out, _ = proc.communicate(timeout=deadline)
        return proc.returncode, out or b"", False
    except subprocess.TimeoutExpired:
        reasons.append("deadline")
    kill_group(proc)
    try:
        out, _ = proc.communicate(timeout=DRAIN_S)
    except subprocess.TimeoutExpired as drain:
        reasons.append("drain-timeout")   # a process that left the group still holds the pipe: stop waiting for it
        out = drain.stdout
    return proc.returncode, out or b"", True


def reap(proc):
    """Kill what is left of the child's process group, close its pipe and wait for it. Runs on every exit path, before scratch is removed."""
    if proc is None:
        return
    kill_group(proc)
    if proc.stdout is not None:
        proc.stdout.close()
    proc.wait()


def main():
    t0 = time.monotonic()
    parser = argparse.ArgumentParser(description="Isolated proof runner for obligation receipts.")
    parser.add_argument("--skip-parser", required=True, choices=["unittest", "unittest-counted", "pytest", "obl-replay", "declared"])
    parser.add_argument("--watch", action="append", default=[], help="a path whose digest must not change")
    parser.add_argument("--env", action="append", default=[], metavar="NAME=VALUE", help="a variable CMD may see; nothing else from the host")
    parser.add_argument("--nonce", required=True, help="the host's per-run token, echoed in the receipt")
    parser.add_argument("--deadline-s", type=float, default=None, help="a lower cap than 300 s (tests only; hosts never send it)")
    parser.add_argument("--deadline-off", action="store_true", help="turn off the deadline and idle guards (the host logs it)")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    allowed, reasons = parse_env(args.env)
    off = args.deadline_off or os.environ.get(DEADLINE_OFF_ENV) == "1"
    try:
        deadline = deadline_for(off, args.deadline_s)
    except ValueError as e:
        parser.error(str(e))
    cpu_before = cpu_usage_s(read_text(CPU_STAT))
    cpus = cpus_of(read_text(CPU_MAX), os.cpu_count())

    # Cleanup runs on every path: a spawn error, a stop signal or a failed watch read all reach the finally block.
    scratch = tempfile.mkdtemp(prefix="obl-home-")
    previous = {s: signal.signal(s, stop_on_signal) for s in STOP_SIGNALS}
    ran, output, watched_before, proc, killed = None, b"", {}, None, False
    tree, file_count, env = None, 0, {}
    try:
        try:
            tree, file_count = input_tree(scratch)
        except (OSError, subprocess.CalledProcessError):
            reasons.append("input-tree-unreadable")
        watched_before = watch_digests(args.watch)
        if not cmd:
            reasons.append("no-command")
        else:
            try:
                env = command_env(scratch, allowed)
                proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError:
                reasons.append("spawn-failed")
            else:
                ran, output, killed = run_bounded(proc, deadline, reasons)
    except Stopped as stop:
        reasons.append("signal-%d" % stop.signum)
    finally:
        reap(proc)
        shutil.rmtree(scratch, ignore_errors=True)
        teardown_clean = not os.path.exists(scratch)
        for s, handler in previous.items():
            signal.signal(s, handler)
    if not teardown_clean:
        reasons.append("teardown-failed")
    watched_after = watch_digests(args.watch)
    if "unreadable" in watched_before.values() or watched_before != watched_after:
        reasons.append("watched-changed")

    # The idle guard: CPU used over the whole run, as a share of the container's CPUs. Unmeasured (no child, or no cgroup file) means no guard.
    wall_s = round(time.monotonic() - t0, 3)
    cpu_after = cpu_usage_s(read_text(CPU_STAT)) if proc is not None else None
    cpu_s = None if cpu_before is None or cpu_after is None else cpu_after - cpu_before
    util = cpu_util(cpu_s, wall_s, cpus)
    idle = idle_reason(off, wall_s, cpus, util)
    if idle:
        reasons.append(idle)

    text = output.decode("utf-8", errors="replace")
    skips = None
    if ran is not None:
        if ran != 0 and not killed:   # a killed run's code is the kill, and the reason is `deadline`
            reasons.append("exit-" + str(ran))
        skips = count_skips(args.skip_parser, text, text if args.skip_parser == "declared" else "")
        if skips is None:
            reasons.append("skips-unparsable")
        elif skips != 0:
            reasons.append("skips-" + str(skips))

    # Inline delivery (`python3 -c <bytes>`) has no __file__, so the self-hash is null there. The
    # delivering wrapper (proof_receipt.py) binds the digest of the bytes it ships instead.
    runner_sha256 = None
    if "__file__" in globals():
        with open(__file__, "rb") as f:
            runner_sha256 = hashlib.sha256(f.read()).hexdigest()

    cgroup = cgroup_text()
    if not cgroup:
        reasons.append("cgroup-unreadable")

    # CMD's bytes go out first, unchanged, then one newline, so the receipt is always the last line of its own.
    # The host drops that one newline again (proof_receipt.py split_receipt); the receipt's counts exclude it.
    sys.stdout.buffer.write(output + b"\n")
    sys.stdout.flush()
    receipt = {
        "ok": not reasons,
        "reasons": reasons,
        "nonce": args.nonce,
        "runner_sha256": runner_sha256,
        "cmd": cmd,
        "exit": ran,
        "output_bytes": len(output),
        "output_sha256": digest_bytes(output),
        "env_names": sorted(allowed),
        "env_sha256": digest_bytes(json.dumps(allowed, sort_keys=True).encode("utf-8")),
        "skip_parser": args.skip_parser,
        "skips": skips,
        "home_removed": teardown_clean,
        "hostname": socket.gethostname(),
        "cgroup": cgroup,
        "cgroup_sha256": digest_bytes(cgroup.encode("utf-8")),
        "watched_before": watched_before,
        "watched_after": watched_after,
        "input_tree": tree,
        "tracked_file_count": file_count,
        "node_compile_cache": env.get("NODE_COMPILE_CACHE"),
        "elapsed_ms": round(wall_s * 1000),
        "wall_s": wall_s,
        "cpus": cpus,
        "cpu_util": util,
        "deadline_s": deadline,
        "deadline_off": off,
    }
    print("OBL-RECEIPT " + json.dumps(receipt, sort_keys=True), flush=True)
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

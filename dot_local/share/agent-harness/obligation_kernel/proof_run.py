#!/usr/bin/env python3
"""Isolated proof runner for obligation suite receipts. Standard library only.

Usage:
  proof_run.py --nonce ID --skip-parser {unittest,pytest,obl-replay,declared} [--watch PATH ...] -- CMD [ARGS ...]

Runs CMD with a disposable HOME, records the cgroup and hostname, digests the watched paths before
and after, counts skips with the named parser, removes HOME and checks that it is gone. Output is
passed through to stdout, and one final line `OBL-RECEIPT <json>` records what happened.

Exit status is 0 only when CMD exits 0, the skip parser finds a count of zero, the watched paths did
not change, and teardown is clean. Any other result exits 1, and the receipt says why. A skip count
that cannot be parsed fails closed.
"""

import argparse
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import re

ENV_BASE = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
ISOLATED_ENV = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "OBL_LOG", "TMPDIR", "TEMP", "TMP")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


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
    return env


def watch_digests(paths):
    """Digest of each watched path; a path that cannot be read digests as 'unreadable' (so it never matches a good one)."""
    out = {}
    for p in paths:
        try:
            out[p] = digest_path(p)
        except OSError:
            out[p] = "unreadable"
    return out


def digest_path(path):
    """Return a sha256 over a file, or over a directory's sorted relative names and contents."""
    def onerror(error):
        raise error

    h = hashlib.sha256()
    if os.path.realpath(path) != os.path.abspath(path):
        raise OSError("watch crosses a symlink")
    if os.path.isdir(path):
        for root, dirs, files in os.walk(path, onerror=onerror):
            if any(os.path.islink(os.path.join(root, name)) for name in dirs + files):
                raise OSError("watch contains a symlink")
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(root, name)
                h.update(os.path.relpath(full, path).encode("utf-8") + b"\0")
                with open(full, "rb") as f:
                    h.update(f.read())
                h.update(b"\0")
    elif os.path.isfile(path):
        with open(path, "rb") as f:
            h.update(f.read())
    else:
        return "absent"
    return h.hexdigest()


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def count_skips(parser, output, declared_text, cmd=()):
    """Return the skip count for a parser, or None when it cannot be parsed (fail closed). `cmd` is CMD's argv (ci-suite needs it)."""
    if parser == "unittest":
        # The selected workflow suite emits one aggregate count and an explicit skip total.
        # Ordinary unittest also allows a bare OK when nothing was skipped.
        lines = output.splitlines()
        counts = [n for n, line in enumerate(lines) if line.startswith("Ran ")]
        verdicts = [n for n, line in enumerate(lines) if re.match(r"^(?:OK|FAILED)\b", line)]
        if len(counts) != 1 or len(verdicts) != 1 or counts[0] >= verdicts[0]:
            return None
        if not re.fullmatch(r"Ran [1-9][0-9]* tests?(?: in [0-9]+(?:\.[0-9]+)?s)?", lines[counts[0]]):
            return None
        verdict = lines[verdicts[0]]
        if verdict == "OK" and tuple(cmd) != ("scripts/ci-suite", "tests/t3-workflows"):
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


def main():
    parser = argparse.ArgumentParser(description="Isolated proof runner for obligation receipts.")
    parser.add_argument("--skip-parser", required=True, choices=["unittest", "pytest", "obl-replay", "declared"])
    parser.add_argument("--watch", action="append", default=[], help="a path whose digest must not change")
    parser.add_argument("--env", action="append", default=[], metavar="NAME=VALUE", help="a variable CMD may see; nothing else from the host")
    parser.add_argument("--nonce", required=True, help="the host's per-run token, echoed in the receipt")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    allowed, reasons = parse_env(args.env)

    # Cleanup runs on every path: a spawn error, a stop signal or a failed watch read all reach the finally block.
    scratch = tempfile.mkdtemp(prefix="obl-home-")
    previous = {s: signal.signal(s, stop_on_signal) for s in STOP_SIGNALS}
    ran, output, watched_before = None, b"", {}
    try:
        watched_before = watch_digests(args.watch)
        if not cmd:
            reasons.append("no-command")
        else:
            try:
                proc = subprocess.run(cmd, env=command_env(scratch, allowed), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                ran, output = proc.returncode, proc.stdout
            except OSError:
                reasons.append("spawn-failed")
    except Stopped as stop:
        reasons.append("signal-%d" % stop.signum)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        teardown_clean = not os.path.exists(scratch)
        for s, handler in previous.items():
            signal.signal(s, handler)
    if not teardown_clean:
        reasons.append("teardown-failed")
    watched_after = watch_digests(args.watch)
    if "unreadable" in watched_before.values() or watched_before != watched_after:
        reasons.append("watched-changed")

    text = output.decode("utf-8", errors="replace")
    skips = None
    if ran is not None:
        if ran != 0:
            reasons.append("exit-" + str(ran))
        skips = count_skips(args.skip_parser, text, text if args.skip_parser == "declared" else "", cmd)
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
    }
    print("OBL-RECEIPT " + json.dumps(receipt, sort_keys=True), flush=True)
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

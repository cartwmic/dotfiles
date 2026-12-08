#!/usr/bin/env python3
"""hook-compile-cache-bench.py: what Node's compile cache saves on each call of the coordinator's Node hook, and what that is across the pod.

    hook-compile-cache-bench.py bench [--calls 30] [--event agent|session|prompt] [--repo DIR]
    hook-compile-cache-bench.py volume [--hours 24] [--projects DIR] [--save-agent S] [--save-session S] [--save-prompt S]

`bench` runs the real hook entry point (`<repo>/src/t3-hook/hook.ts`, default ~/git/coordinator) through `sh -c`, the way the harness starts it, with one fixed
input, in three arms that take turns so a busy minute hits all three alike:
  off   the launcher with the NODE_COMPILE_CACHE assignment taken out (what ran before the cache)
  cold  the launcher with an empty cache folder every call (the first call after a pod roll)
  warm  the launcher with a cache folder filled by one call that is not counted (every call after that)
The launcher is read from .chezmoitemplates/node_hook_launcher, so the bench runs the words the installs write. Each call's wall time and CPU time (user plus system, all
threads, children included) come from the kernel's counters for the child (`getrusage`). The input is a PreToolUse call of the Agent tool (`--event agent`, default), a
session start (`--event session`, which asks the T3 CLI for the thread, so its CPU includes that child; the child does the same work in every arm, so the difference
between arms is still the cache) or one of the six per-prompt runs (`--event prompt`: UserPromptSubmit, `--part reseat --page 2 --of 6`). The hook runs with a scratch state folder and a made-up thread id; nothing it writes reaches the real state. Every call must print the
same bytes as the first one, and exit 0 with nothing on stderr, or the bench stops and says so: a saving measured on a hook that answered differently is no saving.

`volume` counts the hook runs Claude Code recorded in its own session records (`<projects>/**/*.jsonl`, nested helper sessions included): one `hook_success` attachment for
each PreToolUse and SessionStart run of a `src/t3-hook/hook.ts` command, windowed by the record's own timestamp. UserPromptSubmit runs are not recorded there. The installed
settings run the hook six times for each prompt, so the bench counts the user prompts in the same records (a message of the user that is not a tool result, in a session that is not a
helper's) and takes six runs for each: a computed count, and an upper bound, since a message that is not a prompt would be counted. With `--save-agent`, `--save-session` and
`--save-prompt` (CPU seconds saved per run, from `bench`) it multiplies each rate by its saving: that is a computed number, not a measured one.

Log: one JSON line per invocation to ${XDG_STATE_HOME:-~/.local/state}/agent-ops/hook-compile-cache-bench.jsonl (HOOK_CACHE_BENCH_LOG moves it): utc, cmd, outcome (ok, failed,
error, usage or interrupted), duration_ms, the numbers printed, and a reason for each outcome that is not ok. An unwritable log never changes the result. Exit 0 ok, 1 a bench that could not be
trusted or run, 2 usage (`--calls` below 1, `--hours` of 0 or less, an unknown option), 130 Ctrl-C (logged as interrupted).
"""
import argparse
import datetime
import glob
import json
import os
import re
import resource
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / ".chezmoitemplates/node_hook_launcher"
HOOK_MARK = "src/t3-hook/hook.ts"
CALLS = {
    "agent": ('{"hook_event_name":"PreToolUse","session_id":"bench-session","tool_name":"Agent",'
              '"tool_input":{"subagent_type":"reader","description":"find a file","prompt":"find the file that sets the timeout"},"cwd":"/tmp"}'),
    "session": '{"hook_event_name":"SessionStart","session_id":"bench-session","source":"startup","cwd":"/tmp"}',
    "prompt": '{"hook_event_name":"UserPromptSubmit","session_id":"bench-session","prompt":"please look at the failing test","cwd":"/tmp"}',
}
ARGS = {"prompt": ["--part", "reseat", "--page", "2", "--of", "6"]}
RUNS_PER_PROMPT = 6  # the UserPromptSubmit entries the installs write: one --reseat-pages run and five --part reseat pages
THREAD = "bench-thread-0001"
STARTED = time.monotonic()  # every log line carries the time since the script started
ARMS = ("off", "cold", "warm")


def launcher_words():
    """The words the personal installs put before the hook path: the template file with its template actions (the comment and the profile test) taken out."""
    return " ".join(re.sub(r"\{\{.*?\}\}", "", LAUNCHER.read_text(), flags=re.S).split())  # one line: a newline would end the assignment's command


class BenchError(Exception):
    """A bench that could not be trusted or run; the message is the reason and goes in the log line."""


def without_cache(words):
    stripped = re.sub(r'^NODE_COMPILE_CACHE="[^"]*"\s+', "", words)
    if stripped == words:
        raise BenchError("the launcher has no NODE_COMPILE_CACHE assignment to take out")
    return stripped


def one_call(words, hook, state, cache_home, call, args=()):
    """(wall seconds, cpu seconds, exit code, stdout, stderr) for one run of the hook command."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("T3CODE", "COORDINATOR", "NODE_", "XDG_CACHE"))}
    env.update(COORDINATOR_STATE_DIR=state, T3CODE_THREAD_ID=THREAD)
    if cache_home:
        env["XDG_CACHE_HOME"] = cache_home
    command = " ".join([words, shlex.quote(hook)] + [shlex.quote(a) for a in args])
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.perf_counter()
    done = subprocess.run(["sh", "-c", command], input=call, env=env, capture_output=True, text=True, timeout=120)
    wall = time.perf_counter() - start
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    return wall, cpu, done.returncode, done.stdout, done.stderr


def summary(rows):
    walls, cpus = [r[0] for r in rows], [r[1] for r in rows]
    return {"calls": len(rows), "wall_median": statistics.median(walls), "cpu_median": statistics.median(cpus),
            "wall_total": sum(walls), "cpu_total": sum(cpus)}


def bench(calls, event, repo):
    hook = str(Path(repo) / HOOK_MARK)
    if not os.path.isfile(hook):
        raise BenchError("no hook at " + hook)
    words = launcher_words()
    scratch = tempfile.mkdtemp(prefix="hook-cache-bench-")
    try:
        state = os.path.join(scratch, "state")
        warm_home = os.path.join(scratch, "warm")
        text = {"off": without_cache(words), "cold": words, "warm": words}
        reference = one_call(text["warm"], hook, state, warm_home, CALLS[event], ARGS.get(event, ()))  # fills the warm folder; not counted
        if reference[2] != 0 or reference[4] != "":
            raise BenchError("the first call exited %s with stderr %r" % (reference[2], reference[4][:200]))
        rows = {arm: [] for arm in ARMS}
        for i in range(calls):
            for arm in ARMS:
                home = os.path.join(scratch, "cold-%d" % i) if arm == "cold" else warm_home
                row = one_call(text[arm], hook, state, home, CALLS[event], ARGS.get(event, ()))
                if (row[2], row[3], row[4]) != (0, reference[3], ""):
                    raise BenchError("%s call %d exited %s, stderr %r, and its output %s the first call's"
                                     % (arm, i + 1, row[2], row[4][:200], "matched" if row[3] == reference[3] else "differed from"))
                rows[arm].append(row)
                if arm == "cold":
                    shutil.rmtree(home, ignore_errors=True)  # an empty folder for each call, and the disk is not kept
        return {arm: summary(rows[arm]) for arm in ARMS}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def print_bench(result, event, calls):
    print("event %s, %d calls per arm (each arm's calls took turns); CPU is user plus system seconds, all threads" % (event, calls))
    print("%-5s %12s %12s %12s %12s" % ("arm", "wall/call", "cpu/call", "wall total", "cpu total"))
    for arm in ARMS:
        s = result[arm]
        print("%-5s %11.3fs %11.3fs %11.2fs %11.2fs" % (arm, s["wall_median"], s["cpu_median"], s["wall_total"], s["cpu_total"]))
    off, warm = result["off"], result["warm"]
    saved = off["cpu_median"] - warm["cpu_median"]
    print("warm against off: CPU %.3fs less per call (%.0f%%), wall %.3fs less per call (medians)" % (
        saved, 100 * saved / off["cpu_median"], off["wall_median"] - warm["wall_median"]))


def hook_runs(projects, hours, now=None):
    """({event: count of recorded runs of the hook}, number of user prompts) in the last `hours` hours, by each record's own timestamp."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    since = now - datetime.timedelta(hours=hours)
    counts, prompts = {}, 0
    for path in glob.glob(os.path.join(projects, "**", "*.jsonl"), recursive=True):
        if datetime.datetime.fromtimestamp(os.path.getmtime(path), datetime.timezone.utc) < since:
            continue
        helper = "%ssubagents%s" % (os.sep, os.sep) in path
        with open(path, errors="replace") as handle:
            for line in handle:
                is_hook = HOOK_MARK in line and '"hook_success"' in line
                is_prompt = not helper and '"type":"user"' in line.replace(" ", "")
                if not (is_hook or is_prompt):
                    continue
                try:
                    record = json.loads(line)
                    stamp = datetime.datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
                except (ValueError, KeyError, TypeError):
                    continue
                if not since <= stamp <= now:
                    continue
                if is_hook and isinstance(record.get("attachment"), dict):
                    attachment = record["attachment"]
                    if attachment.get("type") == "hook_success" and HOOK_MARK in attachment.get("command", ""):
                        counts[attachment["hookEvent"]] = counts.get(attachment["hookEvent"], 0) + 1
                elif is_prompt and record.get("type") == "user":
                    content = (record.get("message") or {}).get("content")
                    if isinstance(content, str) or (isinstance(content, list) and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)):
                        prompts += 1
    return counts, prompts


def print_volume(counts, prompts, hours, saves):
    minutes = hours * 60
    counts = dict(counts, UserPromptSubmit=prompts * RUNS_PER_PROMPT)
    print("hook runs in the last %g hours (%d minutes). PreToolUse and SessionStart are counted in Claude's session records (measured);" % (hours, minutes))
    print("UserPromptSubmit is %d user prompts x %d runs each (computed, an upper bound)" % (prompts, RUNS_PER_PROMPT))
    total = 0.0
    for event in sorted(counts):
        rate = counts[event] / minutes
        line = "%-16s %6d runs  %.3f per minute" % (event, counts[event], rate)
        save = saves.get(event)
        if save is not None:
            total += rate * save
            line += "  x %.3f cpu-s saved per run = %.3f cpu-s per minute (computed)" % (save, rate * save)
        print(line)
    if saves:
        print("computed: %.3f cpu-seconds per minute saved, %.4f of one core" % (total, total / 60))
    return total


def write_log(entry):
    try:
        path = os.environ.get("HOOK_CACHE_BENCH_LOG") or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                                                                       "agent-ops", "hook-compile-cache-bench.jsonl")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)  # a bare file name has no folder part
        entry = dict(entry, duration_ms=round((time.monotonic() - STARTED) * 1000), utc=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"))
        with open(path, "a") as handle:
            handle.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def at_least(minimum, kind, strict=False):
    """An argparse type: a number of `kind` above `minimum` (strict) or at least it."""
    def parse(text):
        try:
            value = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a number" % text)
        if value < minimum or (strict and value == minimum):
            raise argparse.ArgumentTypeError("must be %s %g, got %s" % ("above" if strict else "at least", minimum, text))
        return value
    return parse


class Parser(argparse.ArgumentParser):
    """A usage error is a log line too (outcome usage, with the reason), and then argparse's own message and exit code 2."""

    def error(self, message):
        words = self.prog.split()
        write_log({"cmd": words[1] if len(words) > 1 else None, "outcome": "usage", "reason": message})
        super().error(message)


def main(argv):
    parser = Parser(prog="hook-compile-cache-bench.py")
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=Parser)
    b = sub.add_parser("bench")
    b.add_argument("--calls", type=at_least(1, int), default=30)
    b.add_argument("--event", choices=sorted(CALLS), default="agent")
    b.add_argument("--repo", default=os.path.expanduser("~/git/coordinator"))
    v = sub.add_parser("volume")
    v.add_argument("--hours", type=at_least(0, float, strict=True), default=24)
    v.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    v.add_argument("--save-agent", type=float, help="CPU seconds saved per PreToolUse run (from bench)")
    v.add_argument("--save-session", type=float, help="CPU seconds saved per SessionStart run (from bench --event session)")
    v.add_argument("--save-prompt", type=float, help="CPU seconds saved per UserPromptSubmit run (from bench --event prompt)")
    args = parser.parse_args(argv)

    def done(entry):
        write_log(dict(entry, cmd=args.cmd))

    try:
        if args.cmd == "bench":
            result = bench(args.calls, args.event, args.repo)
            print_bench(result, args.event, args.calls)
            done({"event": args.event, "calls": args.calls, "outcome": "ok", "result": result})
            return 0
        saves = {"PreToolUse": args.save_agent, "SessionStart": args.save_session, "UserPromptSubmit": args.save_prompt}
        counts, prompts = hook_runs(args.projects, args.hours)
        total = print_volume(counts, prompts, args.hours, {k: v for k, v in saves.items() if v is not None})
        done({"hours": args.hours, "runs": counts, "prompts": prompts, "cpu_seconds_saved_per_minute": total, "outcome": "ok"})
        return 0
    except BenchError as error:
        print("bench stopped: %s" % error, file=sys.stderr)
        done({"outcome": "failed", "reason": str(error)})
        return 1
    except KeyboardInterrupt:  # Ctrl-C: the same record as every other way out, then the shell's usual code for it
        print("bench interrupted", file=sys.stderr)
        done({"outcome": "interrupted", "reason": "KeyboardInterrupt"})
        return 130
    except Exception as error:  # anything else is a fault in the bench or the machine: say what, in the log, and let it show
        done({"outcome": "error", "reason": "%s: %s" % (type(error).__name__, error)})
        raise


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

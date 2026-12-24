#!/usr/bin/env python3
"""Claude Code Stop hook for lead threads: a lead's turn may end only when something will wake it, an ask that names it is open, or a state note was accepted.

The rule, and every read behind it, is `coordinator t3 turn-end` in the coordinator checkout (src/t3-hook/turn-end.ts); this script holds none of it. It does what the
coordinator cannot: counts this thread's running run-and-wake and kgate jobs (stop_running_jobs.py --count, beside it) and passes the number as `--jobs N`, and it knows
whether this stop follows its own refusal: Claude Code sets `stop_hook_active` in the hook input when the session is already continuing because a Stop hook blocked it. That is
`--continued`: the coordinator then lets the end through and reports it. No refusal is stored anywhere. No message text is read.

Where it runs: the user-level settings.json (dot_claude/modify_settings.json.tmpl), which every T3 provider instance reads, so a lead thread on the default `claudeAgent` instance gets it too. No seat file registers it.
Whether a thread is a lead is the coordinator's answer (`coordinator t3 turn-end` reads T3's parent field), but T3 calls every top-level thread a lead, Michael's own sessions included. So this script skips, before any call is made:
- COORDINATOR_SEAT builder, planner, reviewer, scout, computer (worker seats), coordinator (the coordinator instance has no lead check), homelab-chat (its settings deny the ledger and state-note calls the refusal asks for);
- a session with no seat that is not a lead workstream's thread: it has no COORDINATOR_SEAT=lead and the ledger (<state>/ledger.sqlite, table `workstreams`) has no workstream whose `conversation` is `t3:<thread>`. That is a session Michael opens himself.
- a one-shot `claude -p` that a lead's shell started (hill-climb's judge, a ticket lookup). It inherits the lead's COORDINATOR_SEAT and T3CODE_THREAD_ID and loads this same Stop group, but it is not the lead's session: its end is not the lead's turn end. T3 starts its own Claude sessions as a streaming SDK child
  (`claude --input-format stream-json ...`, no `-p`; its parent is the T3 server). The hook finds the claude process it runs under (the nearest claude ancestor, read with `ps`) and skips when that process was started with `-p`/`--print` and without `--input-format`. Env cannot tell the two apart (a nested run inherits every variable
  T3 sets), so the command line of the session's own claude process is the signal. A claude process that cannot be found or read counts as the T3 session: the thread is asked.
A skipped session exits 0 and writes nothing. COORDINATOR_SEAT=lead always goes to the coordinator. A no-seat session goes there when the ledger names it a lead workstream's thread, and also when the ledger cannot be read (missing file, no table, locked): an unreadable
ledger never hides a lead. Claude Code's own helpers (the Agent tool's subagents) do not fire the Stop hook; their end is a SubagentStop, which nothing here registers.

Arguments: --repo COORDINATOR_CHECKOUT --state COORDINATOR_STATE_DIR (the settings.json group renders both per profile). The session's COORDINATOR_STATE_DIR wins when set.
Optional: --escalation native-t3 (rendered on `personal` only). The coordinator's refusal tells a lead to record its decision with `ledger open`, which is the work path; on personal a lead hands a decision up with `t3_thread_send`
("Escalation (native T3)" in `profile-personal.md`). With this flag the script rewrites each line of the refusal that names `ledger open` into that instruction before it goes out. No flag, no rewrite (`axon-work-computer`).
Output: exit 2 and the refusal on stderr to keep the session going, else exit 0. It fails open. With no T3CODE_THREAD_ID, or no repo or state argument, the end is allowed and
nothing is written (this is not a lead session, or it is not set up). Once a thread and both arguments are there, an end that is allowed because the check could not run (a missing
checkout or state directory, a command that fails, times out or is missing, output it cannot read) writes one JSON line to <state>/t3-hook/turn-end-adapter.jsonl, as does an end
the coordinator would have refused after a refusal already went out. Each line has `ts`, `adapter`, `thread`, `outcome` ("allowed"), `cause` ("check-failed" or "after-refusal"),
`reason` and `duration_ms`. A refusal is never issued on a stop that follows one (`stop_hook_active`), whatever the coordinator answers.
Test hooks: LEAD_TURN_END_NODE names the node binary; LEAD_TURN_END_PS names the ps binary (a missing one means the claude process cannot be read, so the thread is asked); LEAD_TURN_END_TIMEOUT is the command's time limit in seconds (default 30).
"""
import json
import os
import re
import subprocess
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))

# COORDINATOR_SEAT values (set in each seat file's `env`, and by `coordinator t3 setup`) of sessions that are never asked.
SKIPPED_SEATS = frozenset(["builder", "planner", "reviewer", "scout", "computer", "coordinator", "homelab-chat"])


def is_lead_workstream(state, thread):
    """True when the ledger has a workstream whose conversation is `t3:<thread>`, False when it has none, None when the ledger cannot be read (then the thread is asked about)."""
    path = os.path.join(state, "ledger.sqlite")
    if not os.path.isfile(path):
        return None
    try:
        db = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True, timeout=2)
        try:
            return db.execute("SELECT 1 FROM workstreams WHERE conversation = ? LIMIT 1", ("t3:" + thread,)).fetchone() is not None
        finally:
            db.close()
    except sqlite3.Error:
        return None


def claude_command(env):
    """The argument list of the claude process this hook runs under (the nearest ancestor whose program is `claude`), or None when there is none or it cannot be read."""
    ps = env.get("LEAD_TURN_END_PS") or "ps"
    pid = os.getppid()
    for _ in range(8):
        try:
            done = subprocess.run([ps, "-o", "ppid=,args=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        fields = done.stdout.strip().split(None, 1)
        if done.returncode != 0 or len(fields) < 2 or not fields[0].isdigit():
            return None
        words = fields[1].split()
        if words and os.path.basename(words[0]) == "claude":
            return words[1:]
        pid = int(fields[0])
        if pid <= 1:
            return None
    return None


def started_by_a_shell(env):
    """True when this session is a one-shot `claude -p` (not T3's streaming SDK child): its claude process has -p or --print and no --input-format."""
    words = claude_command(env)
    if words is None:
        return False
    return any(w in ("-p", "--print") for w in words) and not any(w == "--input-format" or w.startswith("--input-format=") for w in words)


# What a personal lead is told in place of the coordinator's "record the decision with `ledger open`" line ("Escalation (native T3)" in profile-personal.md).
NATIVE_ASK = "Ask: hand the decision up with `t3_thread_send` to the pinned Coordinator thread, one question in plain words with your recommendation (a lead never asks Michael itself), then stop."


def native_t3(message):
    """The refusal with each line that names `ledger open` replaced by the native T3 way to ask (its list number kept)."""
    lines = []
    for line in message.splitlines():
        if "ledger open" in line:
            number = re.match(r"\s*\d+\.\s+", line)
            line = (number.group(0) if number else "") + NATIVE_ASK
        lines.append(line)
    return "\n".join(lines)


def option(argv, name):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def count_jobs(env):
    """This thread's running jobs, or 0 when they cannot be counted."""
    script = os.path.join(HERE, "stop_running_jobs.py")
    if not os.path.isfile(script):
        return 0
    try:
        done = subprocess.run([sys.executable, script, "--count"], capture_output=True, text=True, timeout=10, env=env)
        n = int(done.stdout.strip())
        return n if done.returncode == 0 and n > 0 else 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


class CheckFailed(Exception):
    """The check could not give an answer; the message is the reason that goes in the log."""


def log_line(state, thread, cause, reason, started):
    """One line in <state>/t3-hook/turn-end-adapter.jsonl. The log is best effort: a line that cannot be written never changes the answer."""
    try:
        folder = os.path.join(state, "t3-hook")
        os.makedirs(folder, exist_ok=True)
        line = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "adapter": "claude-stop-hook", "thread": thread, "outcome": "allowed",
                "cause": cause, "reason": reason, "duration_ms": int((time.monotonic() - started) * 1000)}
        with open(os.path.join(folder, "turn-end-adapter.jsonl"), "a", encoding="utf8") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError:
        pass


def ask(argv, hook_input, env, thread, repo, state):
    """The coordinator's answer for this end: (refusal text or None, reason it did not refuse though it was asked to, or None). Raises CheckFailed when there is no answer."""
    cli = os.path.join(repo, "src", "coordinatord", "cli.ts")
    if not os.path.isfile(cli):
        raise CheckFailed("coordinator checkout not found: " + cli)
    child = {**env, "COORDINATOR_STATE_DIR": state}
    continued = hook_input.get("stop_hook_active") is True
    command = [env.get("LEAD_TURN_END_NODE") or "node", "--experimental-strip-types", "--disable-warning=ExperimentalWarning", cli, "t3", "turn-end",
               "--thread", thread, "--jobs", str(count_jobs(child))]
    if continued:
        command.append("--continued")
    limit = float(env.get("LEAD_TURN_END_TIMEOUT") or 30)
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=limit, env=child)
    except subprocess.TimeoutExpired:
        raise CheckFailed("the command timed out after %g s" % limit)
    except OSError as error:
        raise CheckFailed("the command could not start: %s" % error)
    lines = done.stdout.strip().splitlines()
    try:
        answer = json.loads(lines[-1]) if lines else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or not isinstance(answer.get("answer"), str):
        tail = (done.stderr.strip().splitlines() or [""])[-1][:200]
        raise CheckFailed("no readable answer (exit %s)%s" % (done.returncode, ": " + tail if tail else ""))
    message = answer.get("message")
    if answer["answer"] != "refuse" or not isinstance(message, str) or not message:
        return None, None
    if continued:
        return None, "the coordinator refused a stop that already followed a refusal"
    return message, None


def refusal(argv, hook_input, env):
    """The coordinator's refusal text, or None to let the end stand (writing the log line when the end stands for a reason worth a record)."""
    thread = env.get("T3CODE_THREAD_ID")
    if env.get("COORDINATOR_SEAT") in SKIPPED_SEATS:
        return None
    repo, state = option(argv, "--repo"), env.get("COORDINATOR_STATE_DIR") or option(argv, "--state")
    if not thread or not repo or not state:
        return None
    if started_by_a_shell(env):
        return None
    if env.get("COORDINATOR_SEAT") != "lead" and is_lead_workstream(state, thread) is False:
        return None
    started = time.monotonic()
    try:
        if not os.path.isdir(state):
            raise CheckFailed("state directory not found: " + state)
        message, capped = ask(argv, hook_input, env, thread, repo, state)
    except CheckFailed as error:
        log_line(state, thread, "check-failed", str(error), started)
        return None
    except Exception as error:  # a fault in this script itself is a failed check too, not a trap for the lead
        log_line(state, thread, "check-failed", "hook error: %s: %s" % (type(error).__name__, error), started)
        return None
    if capped:
        log_line(state, thread, "after-refusal", capped, started)
    if message is not None and option(argv, "--escalation") == "native-t3":
        message = native_t3(message)
    return message


def main(argv=()):
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        hook_input = json.loads(raw) if raw.strip() else {}
        if not isinstance(hook_input, dict):
            hook_input = {}
        message = refusal(list(argv), hook_input, dict(os.environ))
    except Exception:
        return 0
    if message is None:
        return 0
    sys.stderr.write(message + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Seat stop proof, from the outside: seat_stop.py run in a deployed-layout HOME with real stop payloads.

Run: python3 tests/seat-guard/test_seat_stop.py. Covers the builder rule (a running run-and-wake job of this thread refuses, a finished one
allows), builder_small resolving to builder, both harness shapes (Claude exit 2 and Antigravity continue JSON), Antigravity turn-end gating,
unknown and other seats (allow), a policy that does not check (allow, logged policy_problem), and that each stop writes a kind "stop" line.
The lead's refusal is covered with a stub coordinator (LEAD_TURN_END_NODE), with a continued stop on each harness. deployed_stop_checks covers the
deployed-copy limit-cell proof and two seeded faults: seat_stop importing the kernel from the checkout, and check() swapped for load().
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from deployed_home import make_home  # noqa: E402

THREAD = "thread:seat-stop-test"
JOB = "20261116T180000Z-seatst"
FAILS, RAN = [], []


def check(ok, what):
    RAN.append(what)
    if not ok:
        FAILS.append(what)
        print("FAIL: " + what)


def lines(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def stop(home, seat, args, payload, log, extra=None):
    env = {"PATH": os.environ["PATH"], "HOME": home, "SEAT_GUARD_LOG": log, "COORDINATOR_SEAT": seat, "STOP_JOBS_THREAD": THREAD}
    env.update(extra or {})
    script = os.path.join(home, ".local/share/agent-harness/seats/seat_stop.py")
    return subprocess.run(["python3", "-I", script] + args, input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=120)


def main():
    parent = tempfile.mkdtemp(prefix="seat-stop-test-")
    home = make_home(parent)
    log = os.path.join(parent, "stop.jsonl")
    rw = os.path.join(parent, "rw")
    kg = os.path.join(parent, "kg")
    os.makedirs(os.path.join(kg, "active"))
    os.makedirs(rw)
    open(os.path.join(rw, "log.jsonl"), "w").close()
    extra = {"RUN_AND_WAKE_STATE": rw, "KGATE_STATE": kg}
    sleeper = subprocess.Popen(["sleep", "120"], env=dict(os.environ, RUN_AND_WAKE_JOB=JOB, **{}), start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not open("/proc/%d/cmdline" % sleeper.pid, "rb").read().startswith(b"sleep"):
            time.sleep(0.01)
        with open(os.path.join(rw, "log.jsonl"), "a") as f:
            f.write(json.dumps({"ts": "2026-11-16T18:00:00.000Z", "job": JOB, "event": "start", "cmd": ["heavy-gate", "--", "npm", "test"], "cwd": "/x",
                                "pane": None, "session": None, "thread": THREAD, "pid": sleeper.pid, "output": "o.log", "boot": None}) + "\n")
        claude = {"stop_hook_active": False}
        anti_stop = {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}

        p = stop(home, "builder", ["--harness", "claude"], claude, log, extra)
        check(p.returncode == 2 and JOB in p.stderr, "claude builder with a running job refuses (exit %d)" % p.returncode)
        p = stop(home, "builder_small", ["--harness", "claude"], claude, log, extra)
        check(p.returncode == 2 and JOB in p.stderr, "claude builder_small runs the builder rule and refuses (exit %d)" % p.returncode)
        p = stop(home, "builder", ["--harness", "antigravity"], anti_stop, log, extra)
        out = json.loads(p.stdout) if p.stdout.strip().startswith("{") else {}
        check(p.returncode == 0 and out.get("decision") == "continue" and JOB in out.get("reason", ""), "antigravity builder refuses with continue JSON (exit %d)" % p.returncode)
        p = stop(home, "builder", ["--harness", "antigravity"], {"hookEventName": "Stop", "terminationReason": "MAX_TOKENS"}, log, extra)
        check(p.returncode == 0 and p.stdout.strip() == "{}", "antigravity non-NO_TOOL_CALL allows with {} (%r)" % p.stdout)
        # the lead: a stub coordinator answers "refuse"; a stop that already follows a refusal is allowed on both harnesses
        stub = os.path.join(parent, "lead-stub.sh")
        with open(stub, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' '{\"answer\":\"refuse\",\"message\":\"LEAD-STUB-REFUSAL open threads\"}'\n")
        os.chmod(stub, 0o755)
        repo = os.path.join(parent, "coord")
        os.makedirs(os.path.join(repo, "src", "coordinatord"))
        open(os.path.join(repo, "src", "coordinatord", "cli.ts"), "w").close()
        state = os.path.join(parent, "coord-state")
        os.makedirs(state)
        lead_extra = dict(extra, T3CODE_THREAD_ID="thread:lead-stub", LEAD_TURN_END_NODE=stub)
        p = stop(home, "lead", ["--harness", "claude", "--repo", repo, "--state", state], claude, log, lead_extra)
        check(p.returncode == 2 and "LEAD-STUB-REFUSAL" in p.stderr, "claude lead refuses once with the coordinator's message (exit %d)" % p.returncode)
        p = stop(home, "lead", ["--harness", "claude", "--repo", repo, "--state", state], {"stop_hook_active": True}, log, lead_extra)
        check(p.returncode == 0, "claude lead allows a stop that follows its refusal (exit %d)" % p.returncode)
        p = stop(home, "lead", ["--harness", "antigravity", "--repo", repo, "--state", state], anti_stop, log, lead_extra)
        out = json.loads(p.stdout) if p.stdout.strip().startswith("{") else {}
        check(p.returncode == 0 and out.get("decision") == "continue" and "LEAD-STUB-REFUSAL" in out.get("reason", ""), "antigravity lead refuses with continue JSON (exit %d)" % p.returncode)
        p = stop(home, "lead", ["--harness", "antigravity", "--repo", repo, "--state", state], dict(anti_stop, executionNum=1), log, lead_extra)
        check(p.returncode == 0 and p.stdout.strip() == "{}", "antigravity lead allows executionNum 1 with {} (%r)" % p.stdout)
        p = stop(home, "lead", ["--harness", "antigravity", "--repo", repo, "--state", state], dict(anti_stop, continuationActive=True), log, lead_extra)
        check(p.returncode == 0 and p.stdout.strip() == "{}", "antigravity lead allows continuationActive with {} (%r)" % p.stdout)
        # the same job ended: the stop is allowed
        sleeper.kill()
        sleeper.wait(timeout=10)
        p = stop(home, "builder", ["--harness", "claude"], claude, log, extra)
        check(p.returncode == 0, "claude builder allows once the job has ended (exit %d)" % p.returncode)
        p = stop(home, "bogus", ["--harness", "claude"], claude, log, extra)
        check(p.returncode == 0, "an unknown seat allows (exit %d)" % p.returncode)
        p = stop(home, "coordinator", ["--harness", "claude"], claude, log, extra)
        check(p.returncode == 0, "the coordinator seat has no turn-end rule here and allows (exit %d)" % p.returncode)
        p = stop(home, "builder", ["--harness", "claude"], "not json", log, extra)
        check(p.returncode == 0, "bad stdin never traps a stop (exit %d)" % p.returncode)
        rows = [r for r in lines(log) if r.get("kind") == "stop"]
        check(len(rows) >= 7 and all({"id", "ts", "kind", "seat", "resolved_seat", "harness", "outcome", "reason", "duration_ms"} <= set(r) for r in rows),
              "every stop writes one kind stop line with the fields (%d)" % len(rows))
        # a policy that does not check: the stop allows and the line says policy_problem
        seats = os.path.join(home, ".local/share/agent-harness/seats/seats.json")
        text = open(seats, encoding="utf-8").read()
        broken = text.replace('"deny_tool_classes": ["artifact", "unused_orchestration", "user_question", "file_write"]', '"deny_tool_classes": ["no_such_class"]', 1)
        check(broken != text, "the seeded policy fault applied to the coordinator seat")
        open(seats, "w", encoding="utf-8").write(broken)
        sleeper = subprocess.Popen(["sleep", "120"], env=dict(os.environ, RUN_AND_WAKE_JOB=JOB), start_new_session=True)
        time.sleep(0.2)
        with open(os.path.join(rw, "log.jsonl"), "a") as f:
            f.write(json.dumps({"ts": "2026-11-16T18:00:00.000Z", "job": JOB, "event": "start", "cmd": ["x"], "cwd": "/x", "pane": None, "session": None,
                                "thread": THREAD, "pid": sleeper.pid, "output": "o.log", "boot": None}) + "\n")
        p = stop(home, "builder", ["--harness", "claude"], claude, log, extra)
        last = lines(log)[-1]
        check(p.returncode == 0 and last.get("reason", "").startswith("policy_problem"), "a policy that does not check allows and logs policy_problem (%s)" % last.get("reason"))
    finally:
        sleeper.kill()
    deployed_stop_checks(parent)
    check(len(RAN) >= 10, "every stop case ran (%d)" % len(RAN))
    print("%d checks, %d failed" % (len(RAN), len(FAILS)))
    return 1 if FAILS else 0


CHECKOUT_SEATS = os.path.abspath(os.path.join(HERE, "..", "..", "dot_local", "share", "agent-harness", "seats"))
SEAT_STOP_PATH = os.path.join(".local", "share", "agent-harness", "seats", "seat_stop.py")
LIMIT_CELL = {"state": "limit", "doc": "no/such/doc.md", "test": "no/such/test.py"}


def start_job(rw):
    """A live run-and-wake job of THREAD (a sleep process, logged as started in rw). The caller kills it."""
    proc = subprocess.Popen(["sleep", "120"], env=dict(os.environ, RUN_AND_WAKE_JOB=JOB), start_new_session=True)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not open("/proc/%d/cmdline" % proc.pid, "rb").read().startswith(b"sleep"):
        time.sleep(0.01)
    with open(os.path.join(rw, "log.jsonl"), "a") as f:
        f.write(json.dumps({"ts": "2026-11-16T18:00:00.000Z", "job": JOB, "event": "start", "cmd": ["x"], "cwd": "/x", "pane": None, "session": None,
                            "thread": THREAD, "pid": proc.pid, "output": "o.log", "boot": None}) + "\n")
    return proc


def mutate_json(home, change):
    path = os.path.join(home, ".local/share/agent-harness/seats/seats.json")
    data = json.load(open(path, encoding="utf-8"))
    change(data)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def seed_stop_fault(home, old, new):
    """Swap one line of the deployed seat_stop.py; True only when the old text occurs exactly once."""
    path = os.path.join(home, SEAT_STOP_PATH)
    text = open(path, encoding="utf-8").read()
    if text.count(old) != 1:
        return False
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.replace(old, new))
    return True


def builder_small_stop(home, parent, name):
    """builder_small's Claude stop with a running job, on the deployed home. Returns (refused, exit code, the stop line's reason)."""
    rw = os.path.join(parent, name + "-rw")
    kg = os.path.join(parent, name + "-kg")
    os.makedirs(os.path.join(kg, "active"))
    os.makedirs(rw)
    open(os.path.join(rw, "log.jsonl"), "w").close()
    log = os.path.join(parent, name + ".jsonl")
    job = start_job(rw)
    try:
        p = stop(home, "builder_small", ["--harness", "claude"], {"stop_hook_active": False}, log,
                 {"RUN_AND_WAKE_STATE": rw, "KGATE_STATE": kg})
    finally:
        job.kill()
        job.wait(timeout=10)
    stops = [r for r in lines(log) if r.get("kind") == "stop"]
    reason = stops[-1].get("reason", "") if stops else ""
    return p.returncode == 2 and JOB in p.stderr, p.returncode, reason


def deployed_stop_checks(parent):
    """Plan check 4, deployed copy (HOME is a deployed tree, REPO is None): the limit-cell seats.json the guard proof uses does not stop builder_small's
    refusal. Seeded fault 1 (seat_stop imports the kernel from the checkout, which checks the deployed seats.json with that REPO) must turn that case
    into an allow with policy_problem. Seeded fault 2 (check() swapped for a bare load()) must let a seats.json that does not check through as a refusal."""
    home = make_home(tempfile.mkdtemp(prefix="seat-stop-limit-", dir=parent))
    mutate_json(home, lambda d: d["conformance"]["claude"].__setitem__("tool_classes", dict(LIMIT_CELL)))
    refused, code, reason = builder_small_stop(home, parent, "limit")
    check(refused and not reason.startswith("policy_problem"), "deployed limit-cell seats.json: builder_small refuses a running job, not policy_problem (exit %d, %s)" % (code, reason[:60]))

    faulty = make_home(tempfile.mkdtemp(prefix="seat-stop-checkout-", dir=parent))
    mutate_json(faulty, lambda d: d["conformance"]["claude"].__setitem__("tool_classes", dict(LIMIT_CELL)))
    applied = seed_stop_fault(faulty, "    sys.path.insert(0, HERE)\n", "    sys.path.insert(0, HERE)\n    sys.path.insert(0, %r)\n" % CHECKOUT_SEATS)
    check(applied, "seeded fault 1 (kernel from the checkout) applies to the deployed seat_stop.py")
    refused, code, reason = builder_small_stop(faulty, parent, "checkout")
    check(not refused and reason.startswith("policy_problem"), "seeded fault 1: the checkout kernel makes the limit-cell case allow with policy_problem (exit %d, %s)" % (code, reason[:60]))

    def bad_class(d):
        d["seats"]["builder"]["deny_tool_classes"] = ["no_such_class"]

    clean_bad = make_home(tempfile.mkdtemp(prefix="seat-stop-bad-", dir=parent))
    mutate_json(clean_bad, bad_class)
    refused, code, reason = builder_small_stop(clean_bad, parent, "badclass")
    check(not refused and reason.startswith("policy_problem"), "a seats.json that does not check: builder_small allows and logs policy_problem (exit %d, %s)" % (code, reason[:60]))

    swapped = make_home(tempfile.mkdtemp(prefix="seat-stop-load-", dir=parent))
    mutate_json(swapped, bad_class)
    applied = seed_stop_fault(swapped, "seat_policy.check(seat_policy.load(os.path.join(HERE, \"seats.json\")))",
                              "seat_policy.load(os.path.join(HERE, \"seats.json\"))")
    check(applied, "seeded fault 2 (check swapped for load) applies to the deployed seat_stop.py")
    refused, code, reason = builder_small_stop(swapped, parent, "load")
    check(not (not refused and reason.startswith("policy_problem")), "seeded fault 2: the same seats.json is not caught by load() (exit %d, %s)" % (code, reason[:60]))


class SeatStopProof(unittest.TestCase):
    def test_seat_stop_proof(self):
        self.assertEqual(main(), 0)


if __name__ == "__main__":
    sys.exit(main())

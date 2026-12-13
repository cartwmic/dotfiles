#!/usr/bin/env python3
"""Seat guard proof, from the outside: the rendered scout hook command run through sh with real payloads, in a throwaway HOME.

Run: python3 tests/seat-guard/test_seat_guard.py. Exit 0 only when every case ran and passed. Covers cases.json (allow and deny per
seat class, Claude and Cursor), the failure rules (policy, kernel, mapper, harness, stdin, guard file), owner sessions, replay,
a 32-way concurrent log write, the no-bodies-logged rule and the warm-latency gate (100 ms). Run this file directly on the
hook host to enforce the latency budget. Suite discovery reports the same measurements under shared runner load.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from deployed_home import apply_home, make_home, render_scout_command  # noqa: E402

SENTINEL = "SENTINEL-7f3a9c2e51"
FAILS = []
RAN = []


def check(ok, what):
    RAN.append(what)
    if not ok:
        FAILS.append(what)
        print("FAIL: " + what)


def run(cmd, env_extra, stdin, home, log, extra_env=None):
    env = {"PATH": os.environ["PATH"], "HOME": home, "SEAT_GUARD_LOG": log}
    env.update(env_extra)
    env.update(extra_env or {})
    return subprocess.run(["sh", "-c", cmd], input=stdin, capture_output=True, text=True, env=env, timeout=60)


def lines(log):
    if not os.path.exists(log):
        return []
    with open(log, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def tolerant_rows(log):
    """The log's JSON object rows, for the Cursor owner evidence only: a missing file, a directory or an unreadable log gives no rows, and a bad line is skipped."""
    try:
        with open(log, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return []
    rows = []
    for x in text.splitlines():
        try:
            row = json.loads(x)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def before_ids_of(log):
    """The ids of the rows in the log now. A later row is fresh only when its id is not in this set."""
    return {r["id"] for r in tolerant_rows(log) if isinstance(r.get("id"), str) and r["id"]}


def cursor_owner_verdict(p, log, before_ids, tool):
    """Proof credit for a Cursor owner reply. A silent exit 1 earns "credit" only with exactly one fresh record from this call, an owner row
    with the same tool name. Anything else is "inconclusive" (missing, stale, unwritable or mismatched evidence). It never says "denied"."""
    if not (p.returncode == 1 and p.stdout == "" and p.stderr == ""):
        return "inconclusive"
    fresh = [r for r in tolerant_rows(log) if isinstance(r.get("id"), str) and r["id"] and r["id"] not in before_ids]
    if len(fresh) != 1:
        return "inconclusive"
    r = fresh[0]
    matches = (r.get("kind") == "tool" and r.get("rule") == "owner" and r.get("outcome") == "allow" and r.get("seat") == ""
               and r.get("harness") == "cursor" and r.get("tool") == tool)
    return "credit" if matches else "inconclusive"


def guard_path(home):
    return os.path.join(home, ".local/share/agent-harness/seats/seat_guard.py")


def harness_cmd(scout_cmd, harness, home=None):
    """The scout hook for `harness`. Claude runs the rendered seat-file command (its wrapper turns a guard exit other than 0 into exit 2).
    Cursor has no seat-file wrapper in this run (its hooks.json command is the Cursor adapter run's), so the guard runs directly."""
    if harness == "claude":
        return scout_cmd
    return 'python3 -I "%s" --harness %s --seat scout' % (guard_path(home), harness)


def owner_cmd(scout_cmd, harness, home):
    return 'python3 -I "%s" --harness %s' % (guard_path(home), harness)


def answer_text(p, harness):
    return p.stderr if harness == "claude" else p.stdout


def main(*, enforce_latency):
    parent = tempfile.mkdtemp(prefix="seat-guard-test-")
    home = make_home(parent)
    log = os.path.join(parent, "log.jsonl")
    scout_cmd = render_scout_command(parent)
    check("--seat scout" in scout_cmd and "seat_guard.py" in scout_cmd, "the rendered scout hook runs the guard with --seat scout")
    cases = json.loads((Path(HERE) / "cases.json").read_text(encoding="utf-8"))
    check(len(cases) >= 20, "the cases file has its cases (%d)" % len(cases))
    check(all(SENTINEL in json.dumps(c["payload"]) for c in cases), "the sentinel is in every case payload (the no-bodies check has a subject in each case)")
    for case in cases:
        harness = case["harness"]
        seat = case["seat"]
        if seat == "scout":
            cmd = harness_cmd(scout_cmd, harness, home)
        elif seat is None:
            cmd = owner_cmd(scout_cmd, harness, home)
        else:
            cmd = 'python3 -I "%s" --harness %s --seat %s' % (guard_path(home), harness, seat)
        env_extra = case["env"] if "env" in case else ({"COORDINATOR_SEAT": seat} if seat else {})
        if seat is None:
            env_extra = {}
        before = len(lines(log))
        p = run(cmd, env_extra, json.dumps(case["payload"]), home, log)
        name = case["name"]
        check(p.returncode == case["exit"], "%s: exit %d, want %d (%s)" % (name, p.returncode, case["exit"], p.stderr[-200:]))
        text = answer_text(p, harness)
        if case["outcome"] == "deny":
            check(case["rule"] in text, "%s: the answer names rule %s" % (name, case["rule"]))
        else:
            # An allow prints nothing: Claude exits 0, Cursor exits 1 ("no opinion"), and neither may print the deny JSON or a reason.
            check(p.stdout == "" and p.stderr == "", "%s: an allow prints nothing on stdout or stderr (%r, %r)" % (name, p.stdout[-120:], p.stderr[-120:]))
        new = lines(log)[before:]
        check(len(new) == 1, "%s: exactly one log line (%d)" % (name, len(new)))
        if len(new) == 1:
            r = new[0]
            check(r.get("outcome") == case["outcome"] and r.get("rule") == case["rule"], "%s: log outcome %s rule %s" % (name, r.get("outcome"), r.get("rule")))
            check(r.get("class") == case["class"], "%s: log class %r, want %r" % (name, r.get("class"), case["class"]))
            check(r.get("seat") == (seat or ""), "%s: log seat %r" % (name, r.get("seat")))
            check(r.get("harness") == harness, "%s: log harness" % name)
            if "mapped" in case:
                check(r.get("mapped") == case["mapped"], "%s: mapped %r, want %r" % (name, r.get("mapped"), case["mapped"]))
    # Cursor parity: the guard's Cursor mapper and the browse-only guard's core_payload give the same name for each shared case.
    import importlib.util
    spec = importlib.util.spec_from_file_location("browse_only_guard", os.path.join(REPO, "dot_cursor/hooks/executable_browse_only_guard.py"))
    browse = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(browse)
    mapper_spec = importlib.util.spec_from_file_location("cursor_mapper", os.path.join(REPO, "dot_local/share/agent-harness/seats/mappers/cursor.py"))
    mapper = importlib.util.module_from_spec(mapper_spec)
    mapper_spec.loader.exec_module(mapper)
    shared = [{"tool_name": "Shell", "tool_input": {"command": "ls"}}, {"tool_name": "Read", "tool_input": {"file_path": "x"}},
              {"tool_name": "Write", "tool_input": {}}, {"tool_name": "Edit", "tool_input": {}}, {"tool_name": "MCP:hindsight-x", "tool_input": {}},
              {"tool_name": "CallDynamicTool", "tool_input": {"namespace": "hindsight", "toolName": "recall", "arguments": {}}},
              {"tool_name": "CallDynamicTool", "tool_input": {}}]
    for payload in shared:
        core = browse.core_payload(payload)
        raw, mapped = mapper.read(payload)
        expect = core["tool_name"] if core is not None else raw
        check(mapped == expect, "cursor parity for %s: guard %s, browse-only guard %s" % (payload["tool_name"], mapped, expect))
    # Failure rules: each with a seat set (deny) and with no seat (owner). One case per rule and harness.
    faults = {
        "policy_missing": (lambda h, hv: os.remove(os.path.join(h, ".local/share/agent-harness/seats/seats.json")), "policy_problem"),
        "policy_unparsable": (lambda h, hv: write(h, "seats/seats.json", "{"), "policy_problem"),
        "kernel_missing": (lambda h, hv: os.remove(os.path.join(h, ".local/share/agent-harness/seats/seat_policy.py")), "crash"),
        "kernel_syntax_error": (lambda h, hv: write(h, "seats/seat_policy.py", "def (\n"), "crash"),
        "mapper_missing": (lambda h, hv: os.remove(os.path.join(h, ".local/share/agent-harness/seats/mappers/%s.py" % hv)), "crash"),
        "mapper_broken": (lambda h, hv: write(h, "seats/mappers/%s.py" % hv, "def (\n"), "crash"),
        "bad_stdin": (None, "crash"),
    }
    for harness in ("claude", "cursor"):
        for fault, (break_it, rule) in faults.items():
            fresh = make_home(tempfile.mkdtemp(prefix="seat-guard-fault-"))
            flog = os.path.join(os.path.dirname(fresh), "fault.jsonl")
            if break_it is not None:
                break_it(fresh, harness)
            stdin = "not json" if fault == "bad_stdin" else json.dumps({"tool_name": "Read"})
            seat_p = run(harness_cmd(scout_cmd, harness, fresh), {"COORDINATOR_SEAT": "scout"}, stdin, fresh, flog)
            ok = (seat_p.returncode == 2 and "seat guard" in seat_p.stderr) if harness == "claude" else (seat_p.returncode == 0 and '"permission": "deny"' in seat_p.stdout)
            check(ok, "fault %s (%s): seat set denies in the harness shape (exit %d)" % (fault, harness, seat_p.returncode))
            rows = lines(flog)
            check(len(rows) == 1 and rows[0]["rule"] in (rule, "policy_problem", "crash") and rows[0]["outcome"] == "deny",
                  "fault %s (%s): one deny line (%s)" % (fault, harness, [r.get("rule") for r in rows]))
            before_ids = before_ids_of(flog)
            owner_p = run(owner_cmd(scout_cmd, harness, fresh), {}, stdin, fresh, flog)
            want = (owner_p.returncode == 0 and owner_p.stderr == "") if harness == "claude" else (owner_p.returncode == 1 and owner_p.stdout == "")
            check(want, "fault %s (%s): no seat set gives the owner answer (exit %d)" % (fault, harness, owner_p.returncode))
            if harness == "cursor":
                verdict = cursor_owner_verdict(owner_p, flog, before_ids, None if fault == "bad_stdin" else "Read")
                check(verdict == "credit", "fault %s (cursor): owner answer earns credit only with a fresh matching record (%s)" % (
                    fault, verdict if verdict == "credit" else "inconclusive: no fresh matching record"))
            shutil.rmtree(fresh, ignore_errors=True)
    # Cursor owner evidence: a silent exit 1 earns credit only with a fresh matching record. Three real calls: a, a valid owner call with a writable
    # log (credit); b, a valid owner call whose log is a directory (the real answer is unchanged, the verdict is inconclusive); c, a broken silent
    # stub with a stale line (inconclusive, the log is unchanged). "old" is the naive check (exit 1 and empty stdout), which accepts b and c.
    ev_home = make_home(tempfile.mkdtemp(prefix="seat-guard-evidence-"))
    ev_cmd = owner_cmd(scout_cmd, "cursor", ev_home)
    ev_payload = json.dumps({"tool_name": "Read"})
    ev_dir = tempfile.mkdtemp(prefix="seat-guard-evidence-logs-")
    log_a = os.path.join(ev_dir, "a.jsonl")
    pa = run(ev_cmd, {}, ev_payload, ev_home, log_a)
    va = cursor_owner_verdict(pa, log_a, set(), "Read")
    print("cursor-owner-evidence a old=%s verdict=%s" % (pa.returncode == 1 and pa.stdout == "", va))
    check(va == "credit", "cursor owner evidence a: a valid owner call with a fresh matching record earns credit (%s)" % va)
    log_b = os.path.join(ev_dir, "b-is-a-directory")
    os.mkdir(log_b)
    pb = run(ev_cmd, {}, ev_payload, ev_home, log_b)
    vb = cursor_owner_verdict(pb, log_b, before_ids_of(log_b), "Read")
    print("cursor-owner-evidence b old=%s verdict=%s" % (pb.returncode == 1 and pb.stdout == "", vb))
    check(pb.returncode == 1 and pb.stdout == "" and pb.stderr == "", "cursor owner evidence b: the real owner answer is unchanged (exit %d)" % pb.returncode)
    check(vb == "inconclusive", "cursor owner evidence b: an unwritable log gives no credit (%s)" % vb)
    log_c = os.path.join(ev_dir, "c.jsonl")
    with open(log_a, "rb") as f:
        stale = f.read()
    with open(log_c, "wb") as f:
        f.write(stale)  # the owner row of case a, already in the log before the stub runs, so it is stale
    before_c = before_ids_of(log_c)
    pc = run('python3 -I -c "import sys; sys.stdin.read(); sys.exit(1)"', {}, ev_payload, ev_home, log_c)
    vc = cursor_owner_verdict(pc, log_c, before_c, "Read")
    with open(log_c, "rb") as f:
        after_c = f.read()
    print("cursor-owner-evidence c old=%s verdict=%s" % (pc.returncode == 1 and pc.stdout == "", vc))
    check(vc == "inconclusive", "cursor owner evidence c: a broken silent stub with a stale line gives no credit (%s)" % vc)
    check(after_c == stale, "cursor owner evidence c: the stub writes nothing to the log")
    # Unknown --harness with a seat set: the claude shape (exit 2) is the fail-closed answer, and exactly one crash line is logged for the seat.
    bogus_log = os.path.join(parent, "bogus-seat.jsonl")
    bogus = run('python3 -I "%s" --harness bogus --seat scout' % guard_path(home), {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}), home, bogus_log)
    bogus_rows = lines(bogus_log)
    check(bogus.returncode == 2 and "seat guard: crash: ValueError" in bogus.stderr,
          "bogus --harness with a seat set denies in the claude shape (exit %d, stderr %r)" % (bogus.returncode, bogus.stderr[-120:]))
    check(len(bogus_rows) == 1 and bogus_rows[0]["rule"] == "crash" and bogus_rows[0]["outcome"] == "deny" and bogus_rows[0]["seat"] == "scout"
          and bogus_rows[0]["harness"] == "claude" and bogus_rows[0]["reason"] == "crash: ValueError",
          "bogus --harness with a seat set logs one crash deny for scout as claude (%s)" % [(r.get("rule"), r.get("seat"), r.get("harness")) for r in bogus_rows])
    # Unknown --harness with no seat: the owner answer (allow, exit 0, nothing on stdout or stderr) and one owner line.
    bogus_owner_log = os.path.join(parent, "bogus-owner.jsonl")
    bogus_owner = run('python3 -I "%s" --harness bogus' % guard_path(home), {}, json.dumps({"tool_name": "Read"}), home, bogus_owner_log)
    owner_rows = lines(bogus_owner_log)
    check(bogus_owner.returncode == 0 and bogus_owner.stdout == "" and bogus_owner.stderr == "",
          "bogus --harness with no seat is the owner answer (exit %d)" % bogus_owner.returncode)
    check(len(owner_rows) == 1 and owner_rows[0]["rule"] == "owner" and owner_rows[0]["outcome"] == "allow" and owner_rows[0]["seat"] == "",
          "bogus --harness with no seat logs one owner allow (%s)" % [(r.get("rule"), r.get("outcome")) for r in owner_rows])
    # The guard file missing: the wrapper's own deny, and no log line.
    gone = make_home(tempfile.mkdtemp(prefix="seat-guard-gone-"))
    os.remove(os.path.join(gone, ".local/share/agent-harness/seats/seat_guard.py"))
    glog = os.path.join(os.path.dirname(gone), "gone.jsonl")
    g = run(scout_cmd, {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}), gone, glog)
    check(g.returncode == 2 and "seat guard missing" in g.stderr and not os.path.exists(glog), "guard file missing: exit 2, 'seat guard missing', no log line")
    # Time stamps: BSD-style, empty and garbage T0 allow, with wall_ms null.
    for label, t0 in (("t0_bsd_suffix", "1765397322123456789N"), ("t0_empty", ""), ("t0_garbage", "garbage")):
        tlog = os.path.join(parent, label + ".jsonl")
        py = "python3 -I %s/seats/seat_guard.py --harness claude --seat scout" % os.path.join(home, ".local/share/agent-harness")
        p = run(py, {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}), home, tlog, {"SEAT_GUARD_T0": t0})
        rows = lines(tlog)
        check(p.returncode == 0 and len(rows) == 1 and rows[0]["wall_ms"] is None, "%s: allow still allows, wall_ms null" % label)
    # Replay: equal, tampered, unknown id, changed policy, not replayable.
    allow_rows = [r for r in lines(log) if r["outcome"] == "allow" and r["rule"] == "allowed_class"]
    deny_rows = [r for r in lines(log) if r["outcome"] == "deny" and r["rule"] == "not_allowed_class"]
    owner_rows = [r for r in lines(log) if r["rule"] == "owner"]
    guard = os.path.join(home, ".local/share/agent-harness/seats/seat_guard.py")
    env = {"PATH": os.environ["PATH"], "HOME": home, "SEAT_GUARD_LOG": log}
    def replay(rid):
        return subprocess.run(["python3", "-I", guard, "--replay", rid], capture_output=True, text=True, env=env, timeout=60).returncode
    check(bool(allow_rows) and replay(allow_rows[0]["id"]) == 0, "replay of an allow call exits 0")
    check(bool(deny_rows) and replay(deny_rows[0]["id"]) == 0, "replay of a deny call exits 0")
    check(replay("no-such-id") == 2, "replay of an unknown id exits 2")
    check(bool(owner_rows) and replay(owner_rows[0]["id"]) == 4, "replay of an owner line exits 4 (not replayable)")
    mismatch_rows = [r for r in lines(log) if r["rule"] == "seat_mismatch"]
    check(bool(mismatch_rows) and replay(mismatch_rows[0]["id"]) == 4, "replay of a seat_mismatch line exits 4 (not replayable)")
    run(harness_cmd(scout_cmd, "claude", home), {"COORDINATOR_SEAT": "scout"}, "not json", home, log)  # a crash line in the same log
    crash_rows = [r for r in lines(log) if r["rule"] == "crash"]
    check(bool(crash_rows) and replay(crash_rows[-1]["id"]) == 4, "replay of a crash line exits 4 (not replayable)")
    tampered = os.path.join(parent, "tampered.jsonl")
    rows = lines(log)
    for r in rows:
        if r["id"] == allow_rows[0]["id"]:
            r["outcome"] = "deny"
    with open(tampered, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    env["SEAT_GUARD_LOG"] = tampered
    check(replay(allow_rows[0]["id"]) == 1, "replay of a tampered outcome exits 1")
    env["SEAT_GUARD_LOG"] = log
    pl = os.path.join(parent, "policy-problem.jsonl")
    pfault = make_home(tempfile.mkdtemp(prefix="seat-guard-pp-"))
    os.remove(os.path.join(pfault, ".local/share/agent-harness/seats/seats.json"))
    # Replay from an owner shell must never turn an error into a successful match.
    for script, args, label in (
        (guard, ["--replay"], "missing replay ID"),
        (guard, ["--replay=bad"], "malformed replay option"),
        (guard, ["--replay", allow_rows[0]["id"], "--seat", "scout"], "mixed replay and hook options"),
        (guard_path(pfault), ["--replay", allow_rows[0]["id"]], "missing policy during replay"),
    ):
        result = subprocess.run(["python3", "-I", script, *args], capture_output=True, text=True, env=env, timeout=60)
        check(result.returncode == 4 and result.stderr.strip() and not result.stdout,
              "%s reports a replay error on stderr and exits 4 (exit %d)" % (label, result.returncode))
    seats_path = os.path.join(home, ".local/share/agent-harness/seats/seats.json")
    with open(seats_path, "a") as f:
        f.write("\n")
    check(replay(allow_rows[0]["id"]) == 3, "replay after seats.json changed exits 3")
    run(harness_cmd(scout_cmd, "claude", pfault), {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}), pfault, pl)
    pp = [r for r in lines(pl) if r["rule"] == "policy_problem"]
    check(len(pp) == 1 and subprocess.run(["python3", "-I", guard_path(pfault), "--replay", pp[0]["id"]], capture_output=True, text=True,
          env={"PATH": os.environ["PATH"], "HOME": pfault, "SEAT_GUARD_LOG": pl}).returncode == 4, "replay of a policy_problem line exits 4")
    # Concurrent log: 32 guards at once, one line each, all parse, all ids distinct.
    clog = os.path.join(parent, "concurrent.jsonl")
    procs = []
    for i in range(32):
        if i % 3 == 0:  # a third of the calls are Cursor's, on the same log
            cmd = 'python3 -I "%s" --harness cursor --seat scout' % guard_path(home)
            payload = json.dumps({"tool_name": "Shell" if i % 2 else "Write", "tool_input": {"command": SENTINEL}})
        else:
            cmd = scout_cmd
            payload = json.dumps({"tool_name": "Read" if i % 2 else "Write", "tool_input": {"content": SENTINEL}})
        procs.append(subprocess.Popen(["sh", "-c", cmd], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True,
                                      env={"PATH": os.environ["PATH"], "HOME": home, "SEAT_GUARD_LOG": clog, "COORDINATOR_SEAT": "scout"}))
        procs[-1].stdin.write(payload)
        procs[-1].stdin.close()
    for pr in procs:
        pr.wait(timeout=60)
    crows = lines(clog)
    check(len(crows) == 32 and len({r["id"] for r in crows}) == 32, "32 concurrent guards write 32 lines with 32 distinct ids (%d)" % len(crows))
    # No bodies or secrets logged.
    check(os.path.exists(log) and os.path.getsize(log) > 0 and SENTINEL not in Path(log).read_text(encoding="utf-8"), "the sentinel in tool input never reaches the log")
    # Latency: 50 warm runs of the whole hook command; the first run is cold and reported, not gated.
    lat_log = os.path.join(parent, "lat.jsonl")
    times = []
    cold = None
    for i in range(51):
        t = time.monotonic()
        p = run(scout_cmd, {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}), home, lat_log)
        elapsed = (time.monotonic() - t) * 1000
        check(p.returncode == 0, "timed scout Read %d allowed (exit %d)" % (i, p.returncode))
        if i == 0:
            cold = elapsed
        else:
            times.append(elapsed)
    times.sort()
    samples = lines(lat_log)
    check(len(samples) == 51 and all(r["outcome"] == "allow" for r in samples), "cold and 50 warm reads logged as allowed")
    walls = sorted(r["wall_ms"] for r in samples[1:] if r["wall_ms"] is not None)
    durs = sorted(r["duration_ms"] for r in samples[1:])
    print("latency: cold %.1f ms; 50 warm calls, wall p50 %.1f p95 %.1f max %.1f ms; logged wall_ms p50 %s max %s; duration_ms p50 %s max %s" % (
        cold, times[25], times[47], times[-1], walls[25] if walls else None, walls[-1] if walls else None,
        durs[25], durs[-1]))
    if enforce_latency:
        check(times[47] <= 100, "warm hook p95 %.1f ms over 50 runs is within 100 ms (max %.1f ms, printed)" % (times[47], times[-1]))
    inventory_check(home)
    deployed_repo_check(parent)
    applied_check(parent)
    seeded_faults_check(parent)
    check(len(RAN) >= 60, "every case ran (%d checks)" % len(RAN))
    print("%d checks, %d failed" % (len(RAN), len(FAILS)))
    return 1 if FAILS else 0


def inventory_check(home):
    """Every name in scout_tools.json (a real scout session's init list) maps to a tool class. A class scout does not allow is denied by omission, so it need not be in a list."""
    seats_dir = os.path.join(home, ".local/share/agent-harness/seats")
    inv = os.path.join(HERE, "scout_tools.json")
    probe = (
        "import sys, json\n"
        "sys.dont_write_bytecode = True\n"
        "sys.path.insert(0, %r)\n"
        "import seat_policy as k\n"
        "p = k.check()\n"
        "with open(%r) as f: names = json.load(f)\n"
        "print(json.dumps({'names': names, 'unclassed': [n for n in names if k.tool_class(p, n) is None]}))\n"
    ) % (seats_dir, inv)
    out = subprocess.run(["python3", "-I", "-c", probe], capture_output=True, text=True, timeout=60)
    check(out.returncode == 0, "the inventory probe runs against the deployed kernel (%s)" % out.stderr[-200:])
    if out.returncode != 0:
        return
    got = json.loads(out.stdout)
    check(len(got["names"]) > 0, "the scout inventory is not empty")
    # Every name has a tool class. A class scout does not allow is denied by omission (not_allowed_class), so it need not be in either list.
    check(not got["unclassed"], "every scout inventory name has a tool class; without one: %s" % got["unclassed"])


def deployed_repo_check(parent):
    """Rule 4 of the deployed copy: REPO is None there, and a limit cell whose files do not exist does not stop the guard from allowing scout Read,
    while the checkout's kernel, run on the same file, reports the missing files."""
    home = make_home(tempfile.mkdtemp(prefix="seat-guard-limit-", dir=parent))
    seats_dir = os.path.join(home, ".local/share/agent-harness/seats")
    repo = subprocess.run(["python3", "-I", "-c", "import sys; sys.dont_write_bytecode=True; sys.path.insert(0, %r); import seat_policy; print(seat_policy.REPO)" % seats_dir],
                          capture_output=True, text=True, timeout=60)
    check(repo.stdout.strip() == "None", "the deployed kernel has REPO None (%r)" % repo.stdout.strip())
    path = os.path.join(seats_dir, "seats.json")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    data["conformance"]["claude"]["tool_classes"] = {"state": "limit", "doc": "no/such/doc.md", "test": "no/such/test.py"}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    log = os.path.join(parent, "limit.jsonl")
    p = run('python3 -I "%s" --harness claude --seat scout' % guard_path(home), {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}), home, log)
    rows = lines(log)
    check(p.returncode == 0 and rows and rows[-1]["rule"] == "allowed_class", "deployed guard with a missing-files limit cell allows scout Read (rule allowed_class, exit %d)" % p.returncode)
    checkout = subprocess.run(["python3", "-I", os.path.join(REPO, "dot_local/share/agent-harness/seats/seat_policy.py"), "--policy", path],
                              capture_output=True, text=True, timeout=60, env=dict(os.environ, SEAT_POLICY_LOG=os.path.join(parent, "policy.jsonl")))
    check(checkout.returncode == 1 and "does not exist" in checkout.stderr, "the checkout's kernel on the same file exits 1 with 'does not exist' (exit %d)" % checkout.returncode)
    # Seeded fault: the deployed guard imports the kernel from the checkout. The guard checks the deployed seats.json (the limit cell), with the
    # checkout's REPO, so the missing files give policy_problem and the scout Read is denied. The clean copy above allows it.
    faulty = make_home(tempfile.mkdtemp(prefix="seat-guard-checkout-", dir=parent))
    mutate_policy(faulty, lambda d: d["conformance"]["claude"].__setitem__("tool_classes", {"state": "limit", "doc": "no/such/doc.md", "test": "no/such/test.py"}))
    gpath = guard_path(faulty)
    text = Path(gpath).read_text(encoding="utf-8")
    marker = "    sys.path.insert(0, HERE)\n"
    check(text.count(marker) == 1, "the checkout-import fault applies to the deployed seat_guard.py (marker count %d)" % text.count(marker))
    text = text.replace(marker, marker + "    sys.path.insert(0, %r)\n" % os.path.join(REPO, "dot_local", "share", "agent-harness", "seats"))
    with open(gpath, "w", encoding="utf-8") as f:
        f.write(text)
    flog = os.path.join(parent, "checkout-import.jsonl")
    p = run('python3 -I "%s" --harness claude --seat scout' % gpath, {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}), faulty, flog)
    rows = lines(flog)
    check(p.returncode == 2 and rows and rows[-1]["rule"] == "policy_problem", "seeded fault: the checkout kernel makes scout Read a policy_problem deny (exit %d, rule %s)" % (
        p.returncode, rows[-1]["rule"] if rows else None))


def mutate_policy(home, change):
    path = os.path.join(home, ".local/share/agent-harness/seats/seats.json")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    change(data)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


SEEDED = {
    # Read is renamed out of its class: scout's Read maps to no class, so the restricted seat denies it (not_allowed_class).
    "rename_read": (lambda d: d["tool_classes"]["read"]["harnesses"].__setitem__("claude", ["ReadRenamed", "WebFetch", "WebSearch"]), "not_allowed_class"),
    # Read also in shell: one name in two classes is a problem, so the guard denies with policy_problem.
    "duplicate_tool": (lambda d: d["tool_classes"]["shell"]["harnesses"]["claude"].append("Read"), "policy_problem"),
    # native_deny must be a boolean: a string is a problem, so the guard denies with policy_problem.
    "native_deny_yes": (lambda d: d["harnesses"]["claude"].__setitem__("native_deny", "yes"), "policy_problem"),
}


def seeded_faults_check(parent):
    """Each seeded fault, on a fresh deployed home, makes scout's Read case fail (the answer is a deny with the expected rule), and the
    clean home allows it. No fault leaves a __pycache__ in the deployed tree."""
    clean = make_home(tempfile.mkdtemp(prefix="seat-guard-clean-", dir=parent))
    cp = run('python3 -I "%s" --harness claude --seat scout' % guard_path(clean), {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}),
             clean, os.path.join(parent, "clean-seed.jsonl"))
    check(cp.returncode == 0, "seeded faults: the clean deployed home allows scout Read (exit %d)" % cp.returncode)
    for name, (change, want_rule) in SEEDED.items():
        home = make_home(tempfile.mkdtemp(prefix="seat-guard-seed-", dir=parent))
        mutate_policy(home, change)
        flog = os.path.join(parent, "seed-%s.jsonl" % name)
        p = run('python3 -I "%s" --harness claude --seat scout' % guard_path(home), {"COORDINATOR_SEAT": "scout"}, json.dumps({"tool_name": "Read"}),
                home, flog)
        rows = lines(flog)
        check(p.returncode == 2 and rows and rows[-1]["rule"] == want_rule and rows[-1]["outcome"] == "deny",
              "seeded fault %s: scout Read is denied by %s (exit %d, rule %s)" % (name, want_rule, p.returncode, rows[-1]["rule"] if rows else None))
        pyc = [root for root, dirs, _ in os.walk(home) if "__pycache__" in dirs]
        check(not pyc, "seeded fault %s: no __pycache__ in the deployed tree (%s)" % (name, pyc))


REPO = os.path.abspath(os.path.join(HERE, "..", ".."))


def write(home, rel, text):  # noqa: D103
    with open(os.path.join(home, ".local/share/agent-harness", rel), "w") as f:
        f.write(text)


APPLIED_FILES = ("seat_policy.py", "seat_guard.py", "seat_stop.py", "seats.json", "CONTRACT.md", "mappers/claude.py", "mappers/cursor.py")


def applied_check(parent):
    """Plan check (e): `chezmoi apply --exclude=scripts,externals` of the personal profile into a scratch HOME puts the kernel, the guard, the stop,
    the mappers and seats.json in place; the applied kernel has REPO None; the applied guard allows a scout Read and writes its one log line under
    the scratch XDG_STATE_HOME, not the real one."""
    home = apply_home(tempfile.mkdtemp(prefix="seat-guard-applied-", dir=parent))
    seats = os.path.join(home, ".local/share/agent-harness/seats")
    for rel in APPLIED_FILES:
        check(os.path.isfile(os.path.join(seats, rel)), "chezmoi apply put seats/%s in the scratch HOME" % rel)
    check(os.path.isfile(os.path.join(home, ".local/share/agent-harness/hooks/stop_running_jobs.py")), "chezmoi apply put the hooks folder in the scratch HOME")
    repo = subprocess.run(["python3", "-I", "-c", "import sys; sys.dont_write_bytecode=True; sys.path.insert(0, %r); import seat_policy; print(seat_policy.REPO)" % seats],
                          capture_output=True, text=True, timeout=60)
    check(repo.stdout.strip() == "None", "the applied kernel has REPO None (%r)" % repo.stdout.strip())
    state = os.path.join(os.path.dirname(home), "state")
    log = os.path.join(state, "agent-harness", "seat-guard.jsonl")
    cmd = 'python3 -I "%s" --harness claude --seat scout' % os.path.join(seats, "seat_guard.py")
    env = {"PATH": os.environ["PATH"], "HOME": home, "XDG_STATE_HOME": state, "COORDINATOR_SEAT": "scout"}
    p = subprocess.run(["sh", "-c", cmd], input=json.dumps({"tool_name": "Read"}), capture_output=True, text=True, env=env, timeout=60)
    rows = lines(log)
    check(p.returncode == 0 and rows and rows[-1]["rule"] == "allowed_class",
          "the applied guard allows scout Read and logs it under XDG_STATE_HOME (exit %d, log %s)" % (p.returncode, os.path.isfile(log)))


class SeatGuardProof(unittest.TestCase):
    def test_seat_guard_proof(self):
        self.assertEqual(main(enforce_latency=False), 0)


if __name__ == "__main__":
    sys.exit(main(enforce_latency=True))

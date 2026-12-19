"""Run the signed Watchdog journeys on independent, disposable loopback servers."""
import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import contextlib
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from scratch import FIXTURES, Scratch, read_rows, write_json
import history, liveness, measures, receipts, repeats, triage

SETUP = "setup-sha256 setup-stage setup-server setup-workflow-registered scratch-threads main-drift structural-delivery fixtures-present PRIVACY".split()
REQUIRED = set("""R1-R2 B1-empty B1-card ledger-missing L1 L4 L5 L6-L9 R4-R5 R6-R9
    B1-faults B1-wrong-thread B1-retry false-alert B1-send L8-ledger B1-receipts L1-ledger
    L2-L3 B1-main-receipt D1 D1-routine R3""".split())
GROUPS = {}
for module in (measures, receipts, repeats, history, liveness, triage):
    assert not GROUPS.keys() & module.GROUPS.keys(), "duplicate journey"
    GROUPS.update(module.GROUPS)


def git(*args):
    return subprocess.check_output(["git", *args])


def runtime(root, sha):
    pin = tomllib.loads(git("show", sha + ":.chezmoidata.toml").decode())["t3Pin"]
    version, digest = pin["version"], pin["sha256X64"]
    assert re.fullmatch("[a-f0-9]{64}", digest) and re.fullmatch(r"[A-Za-z0-9.-]+", version)
    archive = f"t3-{version}-linux-x64.tar.gz"
    # The repository pins the archive. Only extract from a verified descriptor
    # into the current job, never execute files from the shared cache.
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    cache = cache / "watchdog-t3"
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / digest
    with (cache / (digest + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        hit = dest.is_file()
        if not hit:
            with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
                try:
                    url = f"https://github.com/pingdotgg/t3code/releases/download/v{version}/{archive}"
                    subprocess.run(["curl", "-fsSL", "--max-time", "300", url], stdout=tmp, check=True)
                    tmp.seek(0)
                    assert hashlib.file_digest(tmp, "sha256").hexdigest() == digest, "release digest mismatch"
                    os.replace(tmp.name, dest)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        with dest.open("rb") as payload:
            if hashlib.file_digest(payload, "sha256").hexdigest() != digest:
                dest.unlink()
                raise ValueError("cached runtime digest mismatch, discarded")
            print("T3 archive verified", version, "cache", "hit" if hit else "miss", flush=True)
            payload.seek(0)
            (root / "runtime").mkdir()
            subprocess.run(["tar", "xzf", "-", "--strip-components=1", "-C", root / "runtime"],
                           stdin=payload, check=True)


def stage(root, sha):
    home = root / "template"
    base = home / ".t3"
    (base / "userdata").mkdir(parents=True)
    write_json(base / "userdata/settings.json", {"workflowsEnabled": True})
    approvals = home / ".config/agent-harness"
    approvals.mkdir(parents=True)
    (approvals / "schedule-approvals.yaml").write_text("""version: 1
schedules:
  watchdog-hourly:
    kind: t3-workflow
    schedule: "every 10 minutes"
    enabled: true
    approved_by: scratch-driver
    approved_at: "2026-12-14"
""")
    archive = git("archive", sha, "dot_t3/workflows", "dot_local/share/agent-harness")
    subprocess.run(["tar", "xf", "-", "-C", root], input=archive, check=True)
    (root / "dot_t3/workflows").rename(base / "workflows")
    (root / "dot_local").rename(home / ".local")
    copy = base / "workflows/watchdog.ts"
    if not copy.exists():
        copy = base / "workflows/stewards.ts"
    src = git("show", sha + ":dot_t3/workflows/" + copy.name)
    timer = b'    triggers: [every("10 minutes")],\n'
    assert copy.read_bytes() == src and src.count(timer) == 1, "unexpected staged workflow or timer"
    before, after = src.split(timer)
    assert before.rsplit(b"workflow(", 1)[-1].lstrip().startswith(b'"watchdog-hourly",')
    copy.write_bytes(before + after)
    assert copy.read_bytes() == before + after, "unexpected change in disposable workflow"
    print("Only the scratch timer was removed. The scheduled trigger was not exercised.")
    pattern = r'const MAIN_THREAD_ID *= *"([0-9a-f-]{36})"'
    main, = re.findall(pattern, (base / "workflows/decision.ts").read_text())
    if copy.name == "watchdog.ts":
        src += (base / "workflows/stewards.ts").read_bytes()
        src += (home / ".local/share/agent-harness/workflow_clients/watchdog-scan.ts").read_bytes()
    targets = re.findall(pattern, src.decode())
    assert not targets or targets == [main], "different Main destinations"
    return main, src.decode(), bool(targets)


def fixtures():
    rows = read_rows(FIXTURES / "r1-plan-failures.jsonl")
    ends = [r for r in rows if r["kind"] == "end-plan-failed"]
    def in_hour(r):
        return "2026-12-12T18:51:45" <= r["utc"] < "2026-12-12T19:51:46"
    assert len(ends) == 28 and sum(map(in_hour, ends)) == 27
    assert len({r["item"] for r in rows if "item" in r}) == 14
    passes = [r["run"] for r in rows if in_hour(r) and r["workflow"] == "change" and
              r["stage"] == "plan-gate" and r["outcome"] == "passed-after-revise"]
    assert len(passes) == len(set(passes)) == 4 and not set(passes).intersection(r["run"] for r in ends)
    assert len(triage.windows()) == 3
    assert sum(r["kind"] == "recorded-watchdog-row" for r in read_rows(FIXTURES / "d1-recorded-scans.jsonl")) == 6


def privacy(ids):
    names = [Path.home().name, subprocess.check_output(["id", "-un"], text=True).strip()]
    accounts = {n for n in names if len(n) >= 3 and n not in {"home", "root", "tmp"}}
    if os.getenv("OBL_OPEN_DENY_FILE"):
        ids.update(line.strip() for line in Path(os.environ["OBL_OPEN_DENY_FILE"]).read_text().splitlines())
    private = re.compile(r"coordinator[-]workspace|/(?:home|Users)/|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|mcp[:]|\.jsonl:[0-9]+", re.I)
    # The baseline supplies the old workflows. Both comparisons use the driver and fixtures at HEAD.
    git("-C", HERE, "diff", "--quiet", "HEAD", "--", ".")
    for name in git("-C", HERE, "ls-tree", "-r", "--name-only", "HEAD").decode().splitlines():
        path = HERE / name
        for line, content in enumerate(path.read_text().splitlines(), 1):
            # The worker login can match the runtime name. Ignore only the actual imports and launch.
            account_text = content
            if name in {"threads.py", "handoffs.py"}:
                account_text = re.sub(r"""require\('[n]ode:(?:fs|sqlite)'\)|\["[n]ode", "-e", """, "", content)
            assert not any(n in account_text for n in accounts), f"account in {name} line {line}"
            assert not private.search(content) and not any(v and v in content for v in ids), (
                f"private reference in {path.name} line {line}")


def worker(name, root, port, main, strict):
    started = time.monotonic()
    ids = []
    started_runs = 0
    work = root / "homes" / name
    stage_name = "setup-server"
    try:
        s = Scratch(root, work, port, main, strict)
        with s.server():
            ids.extend([s.coord, s.main_real])
            if name == "ledger-exit":
                ids.extend((s.ops / "handoffs").read_text().splitlines())
            stage_name = "journey"
            try:
                GROUPS[name][1](s)
                assert s.runs, "no workflow ran"
                assert len(list(work.glob("*.status"))) == len(s.runs), "incomplete scan evidence"
            finally:
                started_runs = len(s.runs)
                ids.extend(s.runs)
        return ids, started_runs, None
    except Exception as err:
        file, line, *_ = traceback.extract_tb(err.__traceback__)[-1]
        reason = type(err).__name__
        if isinstance(err, (AssertionError, TimeoutError, KeyError, ValueError, TypeError)):
            reason += " " + str(err)[:210]
        print("Stopped", name, Path(file).name, line, type(err).__name__, flush=True)
        return ids, started_runs, (stage_name, f"{name} {Path(file).name}:{line} {reason}")
    finally:
        os.chdir(root)
        if work.exists():
            shutil.rmtree(work)
        assert not work.exists()
        print("Finished", name, round(time.monotonic() - started, 1), "seconds", flush=True)


def ports(count):
    with contextlib.ExitStack() as stack:
        result = []
        for _ in range(count):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            result.append(sock.getsockname()[1])
        return result


def replay(args, root):
    assert {row for rows, _ in GROUPS.values() for row in rows} == REQUIRED, "incomplete journey list"
    sha = git("rev-parse", "--verify", args.ref + "^{commit}").decode().strip()
    runtime(root, sha)
    main, source, has_main = stage(root, sha)
    fixtures()
    ids = {main}
    privacy(ids.copy())  # Reject static matches before starting servers. Check generated ids after teardown.
    errors = {}
    if not has_main:
        errors["main-drift"] = ["no Main destination in the staged watchdog"]
    alert = re.search(r'askOwner\(\s*"watchdog-alert"', source)
    if (source.count("sendToThread(") != 2 or 'deliverNotice("coordinator-reply"' not in source or
            not alert or "notify: false" not in source[alert.start():alert.start() + 900]):
        errors["structural-delivery"] = ["check steward reply and watchdog card routing"]
    assert all(re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in GROUPS), "unsafe journey path"
    (root / "homes").mkdir()
    # Launch the longest chains first so short comparisons can fill the remaining slots.
    names = sorted(GROUPS, key=lambda name: name not in {
        "ledger-exit", "dl-complete", "r3-progress", "r6-gate-transfer", "b1-coord-send-read",
        "b1-main-escalation", "b1-coord-pre-send-alias", "b1-retry-second"})
    if args.ref == "main" and not has_main:
        # The historical comparison needs only R1, L1 and both halves of D1.
        # Unsupported rows remain explicit failures. HEAD always runs every group.
        names = ["historical-chain", "liveness-l1", *(n for n in GROUPS if n.startswith("window-"))]
        for row in REQUIRED - {"R1-R2", "L1", "D1", "D1-routine"}:
            errors[row] = ["no feature on main"]
    print(f"Running {len(names)} independent journeys on {args.jobs} workers", flush=True)
    completed = 0
    # Each process owns its environment, port, recipients and disk state for exactly one journey.
    with ProcessPoolExecutor(max_workers=args.jobs, max_tasks_per_child=1) as pool:
        futures = {pool.submit(worker, name, root, port, main, args.ref == "HEAD"): name
                   for name, port in zip(names, ports(len(names)))}
        for future in as_completed(futures):
            name = futures[future]
            observed, count, problem = future.result()
            ids.update(observed)
            completed += count
            if problem:
                stage_name, detail = problem
                if stage_name != "journey":
                    for row in ("setup-server", "scratch-threads", "setup-workflow-registered"):
                        errors.setdefault(row, []).append(detail)
                for row in GROUPS[name][0]:
                    errors.setdefault(row, []).append(detail)
    assert not any((root / "homes").iterdir()), "scratch home left behind"
    print("Manual workflow runs started", completed)
    if not completed:
        errors.setdefault("setup-workflow-registered", []).append("no identified manual run")
    if len(ids) == 1:
        errors.setdefault("PRIVACY", []).append("missing scratch identifiers")
    privacy(ids)
    return errors


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Assertions are required")
    parser = argparse.ArgumentParser()
    parser.add_argument("--ref", choices=["HEAD", "main"], default="HEAD")
    parser.add_argument("--jobs", type=int, default=max(1, int(os.getenv("CI_PAR_JOBS", "8")) // 2))
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("positive worker count required")
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="obl-open.", dir="/tmp") as folder:
        problems = replay(args, Path(folder))
    assert not Path(folder).exists()
    print("Scratch removed. Elapsed seconds", round(time.monotonic() - start, 1))
    for name in SETUP + sorted(REQUIRED):
        if name in problems:
            print("FAIL", name, " | ".join(problems[name]))
        else:
            print("PASS", name)
    print("LIVE I1 requires the approved installation.")
    print(f"TOTALS pass={len(SETUP) + len(REQUIRED) - len(problems)} fail={len(problems)}")
    sys.exit(int(bool(problems)))

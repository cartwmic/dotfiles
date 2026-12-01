#!/usr/bin/env python3
"""Per-step check for the macOS mise-tests climb: run the real job on a GitHub macOS runner and print its wall-clock.

Takes the working tree as it is (tracked and untracked, not ignored), commits it to a private ref on a throwaway branch with every job in
.github/workflows/ci.yml except `mise-tests` (and `plan`, which it needs) switched off, pushes that branch, dispatches the workflow on it, waits for
the mise-tests job and prints, as the last lines:
    WORK ran=<tests run, all suites>
    ERRORS n=<failed tests, plus 1 when the job did not end green>
    SCORE seconds=<mise-tests job, started_at to completed_at>
A 429 from a tool download is retried once and printed as FLAKE-429 (the failed attempt is not scored). No sleep loops: gh run watch does the waiting.
Never touches the climb branch or the working tree. Needs gh logged in and push access to origin.
"""
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

REPO = "cartwmic/dotfiles"
HOLDOUT_BRANCH = "mac-climb-holdout"
RUN_BRANCH = "mac-climb-run"
RUNS = 4   # measured runs started at the same moment, one branch each (the workflow's concurrency group is per ref); median wins
WAIT_FOR_RUNNER_S = 40 * 60   # relock 13: the score pairs inside one job, so a long queue costs time but not accuracy


def sh(*a, **kw):
    return subprocess.run(list(a), capture_output=True, text=True, **kw)


def root():
    return sh("git", "rev-parse", "--show-toplevel").stdout.strip()


def snapshot(rootdir, keep=("plan", "mise-tests"), extra_job=None, order="BSSB"):
    """A commit of the working tree on a private index, with the other jobs disabled. Returns the commit id."""
    idx = tempfile.mktemp(prefix="climbidx.")
    env = dict(os.environ, GIT_INDEX_FILE=idx)
    try:
        subprocess.run(["git", "read-tree", "HEAD"], cwd=rootdir, env=env, check=True)
        subprocess.run(["git", "add", "-A", "-f", "--", ".hill-climb/mac-tests/check", ".hill-climb/mac-tests/holdout/index.tsv", ".hill-climb/mac-tests/holdout/run.sh", ".hill-climb/mac-tests/holdout/*.patch", "."], cwd=rootdir, env=env, check=True)
        tree = subprocess.run(["git", "write-tree"], cwd=rootdir, env=env, capture_output=True, text=True, check=True).stdout.strip()
    finally:
        if os.path.exists(idx):
            os.unlink(idx)
    # Switch off every job but plan and mise-tests: drop the job's own one-line `if:` and put `if: false` first.
    ci = sh("git", "show", tree + ":.github/workflows/ci.yml", cwd=rootdir).stdout
    out, job, in_jobs = [], None, False
    for line in ci.split("\n"):
        if line == "jobs:":
            in_jobs = True
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line) if in_jobs else None
        if m:
            job = m.group(1)
        off = in_jobs and job not in (None,) + tuple(keep)
        if off and re.match(r"^    if:", line):
            continue
        out.append(line)
        if m and off:
            out.append("    if: false")
    new = "\n".join(out)
    if "mise-tests" in keep:
        head = sh("git", "rev-parse", "HEAD", cwd=rootdir).stdout.strip()
        base_ci = sh("git", "show", "HEAD:.github/workflows/ci.yml", cwd=rootdir).stdout
        new = add_pairs(new, ci, base_ci, head, order)
    if extra_job:
        new = new.rstrip("\n") + "\n\n" + extra_job
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=rootdir, input=new, capture_output=True, text=True, check=True).stdout.strip()
    env = dict(os.environ, GIT_INDEX_FILE=tempfile.mktemp(prefix="climbidx."))
    try:
        subprocess.run(["git", "read-tree", tree], cwd=rootdir, env=env, check=True)
        subprocess.run(["git", "update-index", "--cacheinfo", "100644,%s,.github/workflows/ci.yml" % blob], cwd=rootdir, env=env, check=True)
        tree2 = subprocess.run(["git", "write-tree"], cwd=rootdir, env=env, capture_output=True, text=True, check=True).stdout.strip()
    finally:
        os.path.exists(env["GIT_INDEX_FILE"]) and os.unlink(env["GIT_INDEX_FILE"])
    head = sh("git", "rev-parse", "HEAD", cwd=rootdir).stdout.strip()
    c = subprocess.run(["git", "-c", "user.name=climb", "-c", "user.email=climb@example.com", "commit-tree", tree2, "-p", head, "-m", "mac climb check run"],
                       cwd=rootdir, capture_output=True, text=True, check=True).stdout.strip()
    return c


POOL_START = "      - name: macOS suites at once"
POOL_END = "      - name: work-profile scripts, golden effects"


def pool_step(ci):
    """The text of the pool step in a ci.yml (from its `- name:` to the next step)."""
    i = ci.index(POOL_START)
    step = ci[i:ci.index("\n      - ", i + 1) + 1]
    # comment lines at step level (6 spaces) just before the next step belong to that step, not to this one's run block (main's
    # golden step has such a preamble since #1280; carried into a pair step they ended its block scalar and broke the YAML)
    lines = step.rstrip("\n").split("\n")
    while lines and re.match(r"^      #", lines[-1]):
        lines.pop()
    return "\n".join(lines) + "\n"


def pair_step(ci, side, n, base_sha):
    """The pool step of one tree, renamed, run again with its output kept off the job log: it prints one line, PAIR <side> <n> cpu=<pool cpu-s>.
    side base runs in a worktree of the base commit (the snapshot's parent), side step in the checkout itself."""
    step = pool_step(ci)
    step = step.replace(POOL_START, "      - name: climb pair %s %d (not scored as tests; only its pool cpu)" % (side, n) + "\n        if: ${{ !cancelled() }}\n        #", 1)
    step = step.replace("${{ runner.temp }}/golden-effects", "${{ runner.temp }}/golden-pair-%s-%d" % (side, n))
    out = "$RUNNER_TEMP/pair-%s-%d.log" % (side, n)
    if side == "base":
        pre = ('[ -d "$RUNNER_TEMP/pair-base" ] || { git fetch -q --depth 1 origin %s && git worktree add -q --detach "$RUNNER_TEMP/pair-base" %s; }\n'
               '          cd "$RUNNER_TEMP/pair-base"\n          ' % (base_sha, base_sha))
    else:
        pre = ""
    a = "        run: |\n          scripts/mise-tests-par.py <<'EOF'\n"
    assert step.count(a) == 1, "pool step shape changed"
    step = step.replace(a, "        run: |\n          %sscripts/mise-tests-par.py > \"%s\" 2>&1 <<'EOF' || true\n" % (pre, out))
    # per command its cpu (PAIRCMD), then one line: the pool's cpu, the tests it ran and how many failed (a pair pool that crashed or
    # skipped tests must not read as cheap). The summariser is the check's own file, in this checkout whichever side ran.
    step = step.rstrip("\n") + "\n" + '          python3 "$GITHUB_WORKSPACE/.hill-climb/mac-tests/check/pairsum.py" %s %d "%s"\n' % (side, n, out)
    return step


def add_pairs(new, step_ci, base_ci, base_sha, order="BSSB"):
    """Paired scoring (coordinator, 05:13Z): four pools in this one job on this one VM, so the VM-to-VM spread cancels in step/base.
    The main pool step is step 1. BSSB: base 1 before it, step 2 and base 2 at the end. SBBS: base 1, base 2, step 2 at the end.
    Pools get cheaper as the job runs, and not in a straight line (relock 11: ~341, 337, 325, 310 by position), so one order alone is
    biased (BSSB read an unchanged tree +1.5%); half the VMs run each order and the bias cancels."""
    b1, s2, b2 = pair_step(base_ci, "base", 1, base_sha), pair_step(step_ci, "step", 2, base_sha), pair_step(base_ci, "base", 2, base_sha)
    tail = s2 + b2 if order == "BSSB" else b1 + b2 + s2
    if order == "BSSB":
        i = new.index(POOL_START)
        new = new[:i] + b1 + new[i:]
    # end of the mise-tests job: the next top-level job, or the end of the file
    j = new.index("\n  mise-tests:\n")
    m = re.search(r"\n  [A-Za-z0-9_-]+:\s*\n", new[j + 2:])
    k = j + 2 + m.start() + 1 if m else len(new)
    body = new[:k].rstrip("\n") + "\n"
    return body + tail + ("\n" + new[k:] if m else "")


def one_attempt(rootdir, keep=("plan", "mise-tests"), extra_job=None, branch=RUN_BRANCH):
    BRANCH = branch
    commit = snapshot(rootdir, keep, extra_job, order="SBBS" if branch[-1:] in ("1", "3") else "BSSB")
    p = sh("git", "push", "-q", "-f", "origin", "%s:refs/heads/%s" % (commit, BRANCH), cwd=rootdir)
    if p.returncode:
        raise RuntimeError("push failed: " + p.stderr)
    before = {r["databaseId"] for r in json.loads(sh("gh", "run", "list", "-R", REPO, "-w", "CI", "-b", BRANCH, "-L", "20", "--json", "databaseId").stdout or "[]")}
    d = sh("gh", "workflow", "run", "ci.yml", "-R", REPO, "--ref", BRANCH)
    if d.returncode:
        raise RuntimeError("dispatch failed: " + d.stderr)
    run_id = None
    for _ in range(30):
        rs = json.loads(sh("gh", "run", "list", "-R", REPO, "-w", "CI", "-b", BRANCH, "-L", "20", "--json", "databaseId,headSha").stdout or "[]")
        new = [r["databaseId"] for r in rs if r["databaseId"] not in before and r["headSha"] == commit]
        if new:
            run_id = max(new)
            break
        time.sleep(2)
    if not run_id:
        raise RuntimeError("no run appeared")
    print("run", run_id, "commit", commit[:10], "branch", BRANCH, flush=True)
    w = subprocess.run(["gh", "run", "watch", str(run_id), "-R", REPO, "--interval", "15"], capture_output=True, text=True, timeout=WAIT_FOR_RUNNER_S + 40 * 60)
    jobs = json.loads(sh("gh", "run", "view", str(run_id), "-R", REPO, "--json", "jobs").stdout)["jobs"]
    if extra_job:
        return run_id, [j for j in jobs if j["name"].startswith("mise-holdout")]
    job = next(j for j in jobs if j["name"] == "mise-tests")
    created = json.loads(sh("gh", "run", "view", str(run_id), "-R", REPO, "--json", "createdAt").stdout)["createdAt"]
    job["queued_s"] = secs({"startedAt": created, "completedAt": job["startedAt"]}) if job.get("startedAt") else None
    return run_id, job


def logtext(job_id):
    p = subprocess.run(["gh", "api", "--allow-escape-sequences", "repos/%s/actions/jobs/%s/logs" % (REPO, job_id)], capture_output=True, text=True)
    return re.sub(r"\x1b\[[0-9;]*m", "", p.stdout)


def secs(job):
    f = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
    return (f(job["completedAt"]) - f(job["startedAt"])).total_seconds()


def holdout(r):
    """The macOS mutant holdout on a snapshot of the tree: every mutant the baseline killed must still be killed. Exit 0 only then."""
    base = set((Path(__file__).resolve().parent / "baseline-killed.txt").read_text().split())
    job_yaml = (Path(__file__).resolve().parent / "holdout-job.yml").read_text()
    run_id, jobs = one_attempt(r, keep=("plan", "mise-holdout"), extra_job=job_yaml, branch=HOLDOUT_BRANCH)
    killed, seen = set(), set()
    for j in jobs:
        for kind, mid in re.findall(r"^(?:[0-9T:.Z-]* ?)(KILLED|SURVIVED) (m\d+)", logtext(j["databaseId"]), re.M):
            seen.add(mid)
            if kind == "KILLED":
                killed.add(mid)
    lost = sorted(base - killed)
    print("HOLDOUT run=%s killed=%d of baseline %d, lost=%d %s, mutants seen=%d" % (run_id, len(killed), len(base), len(lost), " ".join(lost), len(seen)))
    sys.exit(1 if lost or len(seen) < 54 else 0)


def scored(r, branch):
    """One measured run on its own branch. Returns a dict, or None when the job was cancelled or never got a runner."""
    for attempt in (1, 2):
        run_id, job = one_attempt(r, branch=branch)
        if job["conclusion"] in ("success", "failure"):
            text = logtext(job["databaseId"])
            for _ in range(4):   # the job log can lag the job's end; an empty log is not a run with no tests
                if re.search(r"^[0-9T:.Z-]* ?Ran \d+ tests? in", text, re.M):
                    break
                time.sleep(10)
                text = logtext(job["databaseId"])
            else:
                print("no test output in the log of run %s; run not scored" % run_id, file=sys.stderr, flush=True)
                return None
            if job["conclusion"] == "failure" and attempt == 1 and re.search(r"\b429\b", text):
                print("FLAKE-429 run", run_id, "(not scored; retrying once)", flush=True)
                continue
            ran = sum(int(x) for x in re.findall(r"^[0-9T:.Z-]* ?Ran (\d+) tests? in", text, re.M))
            failed = re.findall(r"^[0-9T:.Z-]* ?((?:FAIL|ERROR): .*)$", text, re.M)
            # pool CPU: the sum of the per-command "cpu N s" that scripts/mise-tests-par.py prints for each suite (user+sys of the command)
            cpu = sum(int(x) for x in re.findall(r"\(exit -?\d+, \d+ s, cpu (\d+) s\)", text))
            # the golden-effects guard (owner, 04:08Z): every run of the two work-profile scripts must equal the locked golden
            golden_ok = bool(re.search(r"^[0-9T:.Z-]* ?GOLDEN ok ", text, re.M))
            if not golden_ok:
                failed = failed + ["GOLDEN: " + "; ".join(re.findall(r"^[0-9T:.Z-]* ?(GOLDEN DIFF .*)$", text, re.M)[:3])]
            found = re.findall(r"^[0-9T:.Z-]* ?PAIR (base|step) (\d) cpu=(\d+) ran=(\d+) failed=(\d+)$", text, re.M)
            pair = {(sd, int(n)): int(c) for sd, n, c, _, _ in found}
            pran = {(sd, int(n)): int(r_) for sd, n, _, r_, _ in found}
            # the main pool's tests: every "Ran" before the focus step (the focus test runs alone after the pool)
            fi = text.find("test_no_focus_steal.py")
            pool_ran = sum(int(x) for x in re.findall(r"^[0-9T:.Z-]* ?Ran (\d+) tests? in", text[:fi] if fi > 0 else text, re.M))
            for sd, n, _, r_, f_ in found:
                if int(f_):
                    failed = failed + ["PAIR %s %s: %s failed" % (sd, n, f_)]
            if pran.get(("step", 2)) != pool_ran:
                failed = failed + ["PAIR step 2 ran %s, the main pool %d" % (pran.get(("step", 2)), pool_ran)]
            if pran.get(("base", 1)) != pran.get(("base", 2)) or not pran.get(("base", 1)):
                failed = failed + ["PAIR base pools ran %s and %s" % (pran.get(("base", 1)), pran.get(("base", 2)))]
            pair[("step", 1)] = cpu
            # Relock 13 (coordinator 09:08Z): per-command ratios. Each pool command's cpu in the four pools of this one VM job:
            # r_c = (s1 + s2) / (b1 + b2), and the run's ratio is their geometric mean weighted by the command's base cpu, so one
            # command that ran slow in one pool moves the ratio by its share in log terms, not by its raw seconds.
            cmds = {}
            for sd, n, c, cmd in re.findall(r"^[0-9T:.Z-]* ?PAIRCMD (base|step) (\d) (\d+)\t(.*)$", text, re.M):
                cmds.setdefault(cmd, {})[(sd, int(n))] = int(c)
            # the main pool's own lines (the pair pools' output goes to files; only their PAIRCMD lines reach the log)
            for cmd, c in re.findall(r"^[0-9T:.Z-]* ?(?:##\[group\])?(python3 .*?) \(exit -?\d+, \d+ s, cpu (\d+) s\)$", text, re.M):
                cmds.setdefault(cmd, {})[("step", 1)] = int(c)
            num = den = 0.0
            for cmd, v in cmds.items():
                if len(v) == 4:
                    b, st = v[("base", 1)] + v[("base", 2)], v[("step", 1)] + v[("step", 2)]
                    if b > 0 and st > 0:
                        num += b * math.log(st / b)
                        den += b
            if len(pair) == 4 and all(pair.values()) and den:
                ratio = math.exp(num / den)
            else:
                ratio = None
                failed = failed + ["PAIR: missing pair pools %s" % sorted(pair)]
            return {"ratio": ratio, "pair": pair, "run": run_id, "ran": ran, "failed": failed, "queued": job.get("queued_s"), "seconds": secs(job), "cpu": cpu,
                    "errors": len(failed) + (1 if job["conclusion"] != "success" else 0)}
        print("job ended %s (no runner or cancelled), run %s" % (job["conclusion"], run_id), file=sys.stderr, flush=True)
        return None


def removed_ids(r):
    lst = Path(r) / ".hill-climb/mac-tests/removed.tsv"
    return {l.split("\t")[0] for l in lst.read_text().splitlines() if l.strip()} if lst.exists() else set()


def golden_locked(r):
    """The tree's tests/golden-effects must be byte for byte the copy locked in this check: a step cannot move the golden. The one change
    allowed (relock 13): the records of a test listed in removed.tsv are dropped, and nothing else moves. removed_credit checks each listed
    removal against the kill table, and an unverified one is an error."""
    here = Path(__file__).resolve().parent / "golden"
    tree = Path(r) / "tests/golden-effects"
    names = sorted(p.name for p in here.glob("*.jsonl"))
    gone = removed_ids(r)

    def expect(n):
        return "".join(l for l in (here / n).read_text().splitlines(True) if json.loads(l)["test"] not in gone).encode()
    return names and names == sorted(p.name for p in tree.glob("*.jsonl")) and all(expect(n) == (tree / n).read_bytes() for n in names)


# Relock 14: one locked kill table per suite (check/kill-tables/<suite>.json, killmatrix.py output); the tree's copy is tests/<suite>/kill-table.json.
KILL_TABLES = Path(__file__).resolve().parent / "kill-tables"


def present_ids(r, suite, ids):
    """The ids (module.Class.method) whose method is still defined inside its class in tests/<suite>/<module>.py."""
    out, texts = set(), {}
    for tid in ids:
        mod, cls, meth = tid.rsplit(".", 2)
        if mod not in texts:
            f = Path(r) / "tests" / suite / (mod + ".py")
            texts[mod] = f.read_text() if f.exists() else ""
        m = re.search(r"(?ms)^class %s\b.*?(?=^class |\Z)" % re.escape(cls), texts[mod])
        if m and re.search(r"(?m)^    def %s\(" % re.escape(meth), m.group(0)):
            out.add(tid)
    return out


def removed_credit(r):
    """Relock 13/14 (coordinator 08:06Z and 12:33Z, owner 03:44Z mutant rule): a test may leave only when the tests that stay kill every
    mutant it kills. .hill-climb/mac-tests/removed.tsv lists each removed id (id, step, reason); the suite's kill table (killmatrix output,
    in the commit at tests/<suite>/kill-table.json, equal to the copy locked in check/kill-tables) gives each test's kills. A listed id
    counts toward WORK only when exactly one locked table has it, it is gone from its class, it kills at least one mutant (a test that
    kills none is a gap in the mutant set, not a removal), and every mutant it killed is killed by a test still present. Else an error."""
    lst = Path(r) / ".hill-climb/mac-tests/removed.tsv"
    if not lst.exists():
        return 0, []
    tables, bad = {}, []
    for f in sorted(KILL_TABLES.glob("*.json")):
        suite = f.stem
        locked = f.read_text()
        tree = Path(r) / "tests" / suite / "kill-table.json"
        if not tree.exists() or tree.read_text() != locked:
            bad.append("tests/%s/kill-table.json is missing or differs from the locked kill table" % suite)
            continue
        kt = json.loads(locked)
        present = present_ids(r, suite, kt["cost"])
        left = {m for m, ids in kt["kills"].items() if any(t in present for t in ids)}
        tables[suite] = (kt, present, left)
    if bad:
        return 0, bad
    n = 0
    for line in lst.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        tid = line.split("\t")[0]
        found = [s for s, (kt, _, _) in tables.items() if tid in kt["cost"]]
        if len(found) != 1:
            bad.append("%s: in %d kill tables, not exactly one" % (tid, len(found)))
            continue
        kt, present, left = tables[found[0]]
        mine = [m for m, ids in kt["kills"].items() if tid in ids]
        if tid in present:
            bad.append("%s: listed as removed but still in the test file" % tid)
        elif not mine:
            bad.append("%s: kills no mutant (a gap in the mutant set, not a removal)" % tid)
        else:
            lost = [m for m in mine if m not in left]
            if lost:
                bad.append("%s: its removal loses mutants %s" % (tid, lost))
            else:
                n += 1
    return n, bad


def main():
    from concurrent.futures import ThreadPoolExecutor
    r = root()
    if not golden_locked(r):
        print("tests/golden-effects differs from the golden locked in the check", file=sys.stderr)
        print("ERRORS n=1")
        sys.exit(3)
    if "--holdout" in sys.argv:
        holdout(r)
        return
    with ThreadPoolExecutor(RUNS) as pool:
        results = list(pool.map(lambda i: scored(r, "%s-%d" % (RUN_BRANCH, i)), range(RUNS)))
    good = [x for x in results if x]
    for x in good:
        print("RUN %s cpu=%d seconds=%.0f queued=%s errors=%d ran=%d ratio=%s pair=b1 %s s1 %s s2 %s b2 %s %s" % (x["run"], x["cpu"], x["seconds"], x["queued"], x["errors"], x["ran"],
              "%.4f" % x["ratio"] if x["ratio"] else None, *(x["pair"].get(k) for k in (("base", 1), ("step", 1), ("step", 2), ("base", 2))), "; ".join(f[:140] for f in x["failed"])))
    if len(good) < 2:
        print("fewer than 2 of %d runs finished" % RUNS, file=sys.stderr)
        sys.exit(4)
    med = lambda v: v[len(v) // 2] if len(v) % 2 else sum(v[len(v) // 2 - 1:len(v) // 2 + 1]) / 2
    secs_sorted = sorted(x["seconds"] for x in good)
    cpu_sorted = sorted(x["cpu"] for x in good)
    print("SPREAD seconds min=%.0f median=%.0f max=%.0f; cpu min=%d max=%d of %d runs" % (secs_sorted[0], med(secs_sorted), secs_sorted[-1], cpu_sorted[0], cpu_sorted[-1], len(good)))
    credit, bad = removed_credit(r)
    for b in bad:
        print("REMOVED " + b, file=sys.stderr)
    print("WORK ran=%d" % (min(x["ran"] for x in good) + credit))
    print("ERRORS n=%d" % (max(x["errors"] for x in good) + len(bad)))
    # Scored on pool CPU-s, not wall (coordinator, 03:30Z): the cut the bar needs is a CPU cut, and CPU is steadier than wall on the runner.
    # Paired (coordinator, 05:13Z): each VM runs base, step, step, base pools; its ratio step/base cancels that VM's speed. Score = the best so far
    # times the median ratio, so a step is kept only when it beats its own base on the same machines. The relock measures base against base.
    ratios = sorted(x["ratio"] for x in good if x["ratio"])
    if len(ratios) < 2:
        print("fewer than 2 runs gave a ratio", file=sys.stderr)
        sys.exit(4)
    best = json.loads((Path(__file__).resolve().parents[1] / "card.json").read_text())["best"]["score"]
    print("PAIRED ratios=%s median=%.4f best=%.1f" % (" ".join("%.4f" % q for q in ratios), med(ratios), best))
    print("SCORE cpu_s=%.0f" % (best * med(ratios)))


main()

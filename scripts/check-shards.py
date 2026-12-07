#!/usr/bin/env python3
"""Fail the run when the CI shards did not run every unit of the suite exactly once.

usage: check-shards.py [--linux scripts/ci-linux.sh] --shards N DIR

The `tests` job runs scripts/ci-linux.sh as N shards (CI_SHARD=K/N, dealt by scripts/ci-par.py). Each shard leaves a folder DIR/shard-K with
  report.json  what ci-par wrote (CI_SHARD_REPORT): the units dealt to the shard, the ones that ran, their seconds, and whether it ran the extras
  rc           the exit code of scripts/ci-linux.sh on that shard
  log.txt      everything it printed
  extras.txt   receipts for the work outside ci-par (the node and bun tests, the timing-waits lint, the kgate timing tail): one `NAME: ran, exit N`
               line each on the shard that ran them, `extras: not on this shard` on the others (written by ci-linux.sh after each wait)

The expected units are not a stored list: they come from THIS commit's scripts/ci-linux.sh, through `ci-par.py --units` with the arguments of its ci-par
call, so the list that is dealt and the list that is checked are one. It fails (exit 1) when
  - a shard has no report, or its ci-linux.sh exited non-zero (its whole log is replayed below, so the merge gate reads its FAIL lines and `FAILED (...)` summaries);
  - a unit was dealt to no shard (lost) or to two (doubled), or a shard was dealt one that is not expected;
  - a unit dealt to a shard did not run there;
  - the number of shards that ran the extras is not exactly one, or that shard has no receipt for one of them, or no TIMING-WAITS line in its log.
It prints the shard times, the suite counts (by parent: a split suite counts once) and the unit total.
"""
import argparse
import json
import os
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
EXTRAS = ("node-and-bun-tests", "lint-timing-waits", "kgate-timing-tail")


def ci_par_args(text):
    """The arguments of the ci-par call in ci-linux.sh's text (the first `scripts/ci-par.py` command, continued lines joined), as a list."""
    for line in text.replace("\\\n", " ").splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "scripts/ci-par.py" not in stripped:
            continue
        tokens = shlex.split(stripped.split("||", 1)[0], comments=True)
        if "scripts/ci-par.py" in tokens:
            return tokens[tokens.index("scripts/ci-par.py") + 1:]
    raise ValueError("no scripts/ci-par.py command in the runner script")


def expected_units(linux_text, repo):
    """The unit list `ci-par.py --units` gives for ci-linux.sh's own arguments."""
    r = subprocess.run([sys.executable, os.path.join(repo, "scripts", "ci-par.py"), "--units", *ci_par_args(linux_text)], cwd=repo, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"ci-par.py --units failed (exit {r.returncode}): {r.stdout}{r.stderr}")
    return json.loads(r.stdout)["units"]


def read_shard(folder):
    """(report dict or None, rc int or None, log text, extras text) from one shard's folder; a missing file is None or ''."""
    def text(name):
        try:
            with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return None
    report = text("report.json")
    try:
        report = json.loads(report) if report else None
    except ValueError:
        report = None
    rc = (text("rc") or "").strip()
    return report, int(rc) if rc.lstrip("-").isdigit() else None, text("log.txt") or "", text("extras.txt") or ""


def check(units, shard_data, n):
    """(problems, summary lines) for the expected `units` and `shard_data` {K: (report, rc, log, extras)} of shards 1..n."""
    problems, lines = [], []
    keys = [u["key"] for u in units]
    dealt = {}   # unit key -> shards that were dealt it
    extras_shards = []
    for k in range(1, n + 1):
        report, rc, log, extras = shard_data.get(k, (None, None, "", ""))
        if report is None:
            problems.append(f"shard {k}: no report (the shard did not get as far as ci-par, or the artifact is missing)")
        else:
            for key in report["assigned"]:
                dealt.setdefault(key, []).append(k)
            for key in sorted(set(report["assigned"]) - set(report["ran"])):
                problems.append(f"shard {k}: dealt {key!r} but it did not run there")
            if report.get("extras"):
                extras_shards.append(k)
        if rc is None:
            problems.append(f"shard {k}: no exit code recorded")
        elif rc:
            problems.append(f"shard {k}: scripts/ci-linux.sh exited {rc}")
            lines.append(f"::group::shard {k}: the whole log of the failed shard\n{log}\n::endgroup::")
            if "FAIL " not in log:
                lines.append(f"FAIL shard-{k} (exit {rc}, 0.0s)")   # a failure no suite is named for: the merge gate then refuses to call it unrelated
    for key in keys:
        if key not in dealt:
            problems.append(f"lost: {key!r} was dealt to no shard")
        elif len(dealt[key]) > 1:
            problems.append(f"doubled: {key!r} was dealt to shards {dealt[key]}")
    for key in sorted(set(dealt) - set(keys)):
        problems.append(f"unexpected: {key!r} was dealt to shard {dealt[key]} and is not in ci-linux.sh's list")
    if len(extras_shards) != 1:
        problems.append(f"the node and bun tests and the lints must run on exactly one shard; {len(extras_shards)} did ({extras_shards})")
    else:
        k = extras_shards[0]
        _, _, log, extras = shard_data[k]
        for name in EXTRAS:
            if f"{name}: ran, exit " not in extras:
                problems.append(f"shard {k} has the extras but no receipt for {name}")
        if "TIMING-WAITS " not in log:
            problems.append(f"shard {k} has the extras but its log has no TIMING-WAITS line (the lint did not print)")
        for j in range(1, n + 1):
            if j != k and "ran, exit" in shard_data.get(j, (None, None, "", ""))[3]:
                problems.append(f"shard {j} has a receipt for work that belongs to shard {k}")
    parents = {}
    for u in units:
        parents.setdefault(u["parent"], set()).add(u["kind"])
    plain = sum(1 for u in units if u["kind"] == "suite")
    lines.append(f"units: {len(keys)} expected, {sum(1 for key in keys if len(dealt.get(key, [])) == 1)} dealt exactly once; "
                 f"suites by parent: {len(parents)} ({plain} plain, {sum(1 for p in parents.values() if p == {'split'})} split, "
                 f"{sum(1 for p in parents.values() if p == {'shards'})} sharded, {sum(1 for p in parents.values() if p == {'per-test'})} per-test)")
    for k in range(1, n + 1):
        report, rc, _, extras = shard_data.get(k, (None, None, "", ""))
        if report:
            lines.append(f"shard {k}/{n}: {len(report['assigned'])} units, ci-par wall {report['wall']} s, exit {rc}, extras {'yes' if report.get('extras') else 'no'}")
            lines += [f"  {x}" for x in extras.splitlines() if x]
    return problems, lines


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--linux", default=os.path.join(HERE, "ci-linux.sh"), help="the runner script whose ci-par call names the units (default: scripts/ci-linux.sh)")
    ap.add_argument("--shards", type=int, required=True, metavar="N")
    ap.add_argument("dir", metavar="DIR")
    args = ap.parse_args()
    with open(args.linux) as f:
        units = expected_units(f.read(), os.path.dirname(HERE))
    data = {k: read_shard(os.path.join(args.dir, f"shard-{k}")) for k in range(1, args.shards + 1)}
    problems, lines = check(units, data, args.shards)
    print("\n".join(lines))
    for p in problems:
        print(f"check-shards: {p}")
    print("check-shards: " + ("FAILED: " + str(len(problems)) + " problem(s)" if problems else f"every one of {len(units)} units ran exactly once across {args.shards} shards"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""check-test-ids.py --platform linux|macos IDS_DIR [--skips FILE] [--dump FILE] [--baseline FILE]: check what a CI job's test processes recorded in IDS_DIR.

The mistake it catches: a runner or a filter that leaves tests out, or a test that starts skipping without anyone saying so. Every unittest process of the job
(scripts/unittest-ids.py, scripts/ci-par-suites.py, scripts/ci-par-fork.py; see scripts/ci_ids.py) wrote one sidecar file; node and bun wrote junit files. This fails when
  - IDS_DIR holds no sidecar, or a junit file the platform needs is missing or holds no testcase (a check that finds nothing must not pass);
  - a process ran an id it did not discover, discovered an id it did not run, or ran one twice;
  - one `suite::id` was run by two processes of the job (an id is only unique inside its suite folder, so every id is keyed `suite::id`);
  - a test skipped that scripts/ci-expected-skips.txt does not list for this platform, or a listed skip did not skip (remove the line).
A test that passed under one name and is gone is NOT seen here: its id leaves the discovered and the ran list together. That is what --baseline is for.

scripts/ci-expected-skips.txt: one skip a line, `PLATFORM ID REASON` (PLATFORM linux or macos; ID `suite::test id`, or `node::<junit file stem>::<repo-relative test file>::<classname>::<name>` for a node or bun skip;
the reason is for people; a node test name has its white space made `_`, so an id is one word). A skip not listed is printed as a line ready to paste.

--dump FILE      write every id the job ran, one a line, sorted (the migration baseline).
--baseline FILE  also fail on an id in FILE (an earlier --dump of the same platform) that this job did not run. A one-time proof, run from a shell when the runner changes; CI does not use it.
--moved FILE     with --baseline: scripts/ci-moved-tests.txt, `ID FROM TO REASON` a line (FROM and TO linux or macos), the tests the owner moved between platforms. A baseline id this job did not run
                 is forgiven only when a row moves it FROM this platform and --other-dump (the TO platform's --dump) holds it; a row without that, or a row that moves an id TO this platform
                 that this job did not run, is a problem: a move that lands nowhere is a dropped test. A row for an id the baseline does not hold is a problem too (a stale row).
--other-dump FILE  the other platform's --dump, for --moved.
Exit 0 clean, 1 a problem, 2 misuse.
"""
import argparse
import glob
import json
import os
import sys
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
JUNIT_NEEDED = {"linux": ("node-isolated.xml", "node-shared.xml", "bun.xml"), "macos": ()}


def read_sidecars(ids_dir):
    """([sidecar dicts], [problems])."""
    out, problems = [], []
    for path in sorted(glob.glob(os.path.join(ids_dir, "*.json"))):
        try:
            with open(path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("not a sidecar object")
            out.append(data)
        except (OSError, ValueError) as e:
            problems.append(f"unreadable sidecar {os.path.basename(path)}: {e}")
    return out, problems


REPO = os.path.dirname(HERE)


def test_file(path):
    """The repo-relative path of a junit `file` attribute, so two files named index.test.ts stay two ids. A relative path (bun writes them) is read from the repo root; a path outside the repo keeps its basename."""
    if not path:
        return ""
    full = os.path.normpath(path if os.path.isabs(path) else os.path.join(REPO, path))
    if os.path.commonpath([REPO, full]) == REPO:
        return os.path.relpath(full, REPO)
    return os.path.basename(path)


def read_junit(ids_dir, platform):
    """({junit file: [(name, skipped)]}, [problems]): node's and bun's testcases."""
    found, problems = {}, []
    for name in JUNIT_NEEDED[platform]:
        path = os.path.join(ids_dir, name)
        try:
            cases = [("_".join(f'{test_file(c.get("file", ""))}::{c.get("classname", "")}::{c.get("name", "")}'.split()), c.find("skipped") is not None)
                     for c in ET.parse(path).getroot().iter("testcase")]
        except (OSError, ET.ParseError) as e:
            problems.append(f"junit file {name} is missing or unreadable: {e}")
            continue
        if not cases:
            problems.append(f"junit file {name} holds no testcase")
        found[name] = cases
    return found, problems


def read_skips(path, platform):
    """{id: reason} listed for this platform."""
    listed = {}
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 2)
            if len(parts) < 3 or parts[0] not in JUNIT_NEEDED:
                raise ValueError(f"{path}:{n}: want `linux|macos ID REASON`, got {line!r}")
            if parts[0] == platform:
                listed[parts[1]] = parts[2]
    return listed


def read_moved(path):
    """[(id, from, to)] from scripts/ci-moved-tests.txt; ValueError on a row that is not `ID FROM TO REASON`."""
    rows = []
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 3)
            if len(parts) < 4 or parts[1] not in JUNIT_NEEDED or parts[2] not in JUNIT_NEEDED or parts[1] == parts[2]:
                raise ValueError(f"{path}:{n}: want `ID linux|macos linux|macos REASON` (two different platforms), got {line!r}")
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def baseline_problems(base, ran, platform, moved, other):
    """Problems of the one-time migration proof: baseline ids this job did not run, less the moves that land on the other platform."""
    ran, problems = set(ran), []
    moved_out = {i: to for i, frm, to in moved if frm == platform}
    for i in sorted(base - ran):
        if i not in moved_out:
            problems.append(f"in the baseline, not run: {i}")
        elif other is None:
            problems.append(f"moved to {moved_out[i]} but --other-dump was not given to prove it runs there: {i}")
        elif i not in other:
            problems.append(f"moved to {moved_out[i]} but not run there: {i}")
    for i, frm, to in moved:
        if i not in base and i not in ran:
            problems.append(f"{frm} -> {to} row for an id the baseline does not hold (stale row): {i}")
        if to == platform and i not in ran:
            problems.append(f"moved here from {frm} but not run here: {i}")
    return problems


def check(sidecars, junit, listed):
    """(problems, ran ids sorted, unlisted skips as `id reason`)."""
    problems, ran_ids, skipped = [], {}, {}
    if not sidecars:
        problems.append("no sidecar file: no unittest process recorded its ids")
    for sc in sidecars:
        unit = sc.get("unit", "?")
        ran = [f"{unit}::{r[0]}" for r in sc.get("ran", [])]
        disc = [f"{unit}::{i}" for i in sc.get("discovered", [])]
        for i in sorted(set(disc) - set(ran)):
            problems.append(f"discovered but not run: {i}  ({' '.join(sc.get('argv', []))[:100]})")
        for i in sorted(set(ran) - set(disc)):
            problems.append(f"run but not discovered: {i}")
        for i in sorted({i for i in ran if ran.count(i) > 1}):
            problems.append(f"run twice by one process: {i}")
        for i in sorted(set(ran)):
            if i in ran_ids:
                problems.append(f"run by two processes: {i}")
            ran_ids[i] = True
        for tid, outcome, reason in sc.get("ran", []):
            if outcome == "skipped":
                skipped[f"{unit}::{tid}"] = reason
    for fname, cases in junit.items():
        stem = fname[:-4]
        for name, skip in cases:
            if f"node::{stem}::{name}" in ran_ids:
                problems.append(f"run twice (same junit id): node::{stem}::{name}")
            ran_ids[f"node::{stem}::{name}"] = True
            if skip:
                skipped[f"node::{stem}::{name}"] = "skipped"
    unlisted = [f"{i} {r}" for i, r in sorted(skipped.items()) if i not in listed]
    for i in sorted(set(listed) - set(skipped)):
        problems.append(f"listed as skipped but did not skip (remove it from scripts/ci-expected-skips.txt): {i}")
    return problems, sorted(ran_ids), unlisted


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--platform", required=True, choices=sorted(JUNIT_NEEDED))
    ap.add_argument("ids_dir")
    ap.add_argument("--skips", default=os.path.join(HERE, "ci-expected-skips.txt"))
    ap.add_argument("--dump")
    ap.add_argument("--baseline")
    ap.add_argument("--moved")
    ap.add_argument("--other-dump")
    args = ap.parse_args()
    try:
        listed = read_skips(args.skips, args.platform)
    except (OSError, ValueError) as e:
        print(f"check-test-ids: {e}", file=sys.stderr)
        return 2
    sidecars, problems = read_sidecars(args.ids_dir)
    junit, more = read_junit(args.ids_dir, args.platform)
    found, ran, unlisted = check(sidecars, junit, listed)
    problems += more + found
    if args.baseline:
        with open(args.baseline) as f:
            base = {line.strip() for line in f if line.strip()}
        try:
            moved = read_moved(args.moved) if args.moved else []
            other = None
            if args.other_dump:
                with open(args.other_dump) as f:
                    other = {line.strip() for line in f if line.strip()}
        except (OSError, ValueError) as e:
            print(f"check-test-ids: {e}", file=sys.stderr)
            return 2
        problems += baseline_problems(base, ran, args.platform, moved, other)
    if args.dump:
        with open(args.dump, "w") as f:
            f.write("".join(i + "\n" for i in ran))
    for p in problems:
        print(f"TEST IDS: {p}")
    if unlisted:
        print(f"TEST IDS: {len(unlisted)} skipped test(s) not in scripts/ci-expected-skips.txt for {args.platform}; if each skip is right, paste:")
        for u in unlisted:
            print(f"{args.platform} {u}")
    ok = not problems and not unlisted
    print(f"check-test-ids {args.platform}: {len(ran)} ids run in {len(sidecars)} processes and {len(junit)} junit files, {len(listed)} skips listed, "
          + ("clean" if ok else f"{len(problems) + (1 if unlisted else 0)} problem(s)"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

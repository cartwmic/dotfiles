#!/usr/bin/env python3
"""Linux-host check of the holdout: which mutants does a suite kill HERE, judged against this host's own baseline failures?

run.sh calls any failing test a kill. On Linux a few suites fail on a clean tree (tests/mise: install-rust; tests/hub: ApplyPathTest), so this
tool runs each suite on an unmutated copy first and counts only NEW failures as a kill. Phase 1 runs for real; phase 2 reruns the survivors
with tools/fakedarwin (sys.platform and uname say Darwin) so some macOS-only tests run. Fake mode is an aid, not the macOS run.

Usage: python3 linux_check.py [--jobs N] [ids...]      Writes tools/linux_check.json and prints a table.
"""
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
ROOT = HERE.parents[2]
FAKE = HERE / "tools" / "fakedarwin"
WORK = HERE / "scratch-check"
LIMIT = 300
FAIL = re.compile(r"^(?:FAIL|ERROR): (.+)$", re.M)


def rows():
    out = []
    for line in (HERE / "index.tsv").read_text().splitlines():
        f = line.split("\t")
        out.append((f[0], f[1], f[2].split(","), f[3]))
    return out


def copy_tree(dest, patch=None):
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    arc = subprocess.Popen(["git", "-C", str(ROOT), "archive", "HEAD"], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=arc.stdout, check=True)
    arc.wait()
    subprocess.run("git init -q && git add -A && git -c user.name=h -c user.email=h@h commit -q -m base", shell=True, cwd=dest, check=True)
    if patch:
        subprocess.run(["git", "apply", str(patch)], cwd=dest, check=True)
        assert subprocess.run(["git", "status", "--porcelain"], cwd=dest, capture_output=True, text=True).stdout.strip(), patch


def run_suite(tree, suite, fake):
    env = dict(os.environ)
    if fake:
        env["PATH"] = str(FAKE / "bin") + os.pathsep + env["PATH"]
        env["PYTHONPATH"] = str(FAKE)
    t = time.time()
    try:
        p = subprocess.run(["python3", "-m", "unittest", "discover", "-s", suite], cwd=tree, env=env, capture_output=True, text=True, timeout=LIMIT)
        text, rc = p.stderr + p.stdout, p.returncode
    except subprocess.TimeoutExpired:
        return {"timeout": True, "failed": [], "ran": 0, "skipped": 0, "secs": LIMIT}
    ran = re.findall(r"^Ran (\d+) test", text, re.M)
    skipped = re.findall(r"skipped=(\d+)", text)
    return {"timeout": False, "rc": rc, "failed": sorted(set(FAIL.findall(text))), "ran": int(ran[-1]) if ran else 0,
            "skipped": int(skipped[-1]) if skipped else 0, "secs": round(time.time() - t), "tail": text[-1500:]}


def refuse_off_kgate():
    """Six parallel suite runs on the agent host took its load to 42. This tool runs only in a kgate pod (kgate sets KGATE_OUT there)."""
    if os.environ.get("KGATE_OUT"):
        return
    here = Path(__file__).resolve()
    sys.stderr.write("linux_check.py: refusing to run off a kgate pod (host load). Run it on kgate:\n"
                     "  cd %s && run-and-wake -- kgate --cpu 4 -- python3 %s --jobs 4\n" % (ROOT, here.relative_to(ROOT)))
    sys.exit(2)


def main():
    refuse_off_kgate()
    args = sys.argv[1:]
    jobs = 4
    if "--jobs" in args:
        i = args.index("--jobs")
        jobs = int(args[i + 1])
        del args[i:i + 2]
    table = rows()
    if args:
        want = {"m%02d" % int(a.lstrip("m")) for a in args}
        table = [r for r in table if r[0] in want]
    suites = sorted({s for r in table for s in r[2]})
    WORK.mkdir(exist_ok=True)
    result = {"baseline": {}, "mutants": {}}
    with cf.ThreadPoolExecutor(jobs) as ex:
        base_tree = WORK / "base"
        copy_tree(base_tree)
        futs = {(s, fake): ex.submit(run_suite, base_tree, s, fake) for s in suites for fake in (False, True)}
        for (s, fake), f in futs.items():
            result["baseline"]["%s|%s" % (s, "fake" if fake else "real")] = f.result()
        print("baseline done", flush=True)

        def one(row, fake):
            mid, _, ss, _ = row
            patch = next(HERE.glob(mid + "-*.patch"))
            tree = WORK / (mid + ("f" if fake else "r"))
            copy_tree(tree, patch)
            out = {"killed_by": [], "ran": 0, "skipped": 0}
            for s in ss:
                b = result["baseline"]["%s|%s" % (s, "fake" if fake else "real")]
                r = run_suite(tree, s, fake)
                out["ran"] += r["ran"]
                out["skipped"] += r["skipped"]
                new = sorted(set(r["failed"]) - set(b["failed"]))
                if r["timeout"] and not b["timeout"]:
                    new = ["TIMEOUT"]
                if new:
                    out["killed_by"].append({"suite": s, "tests": new[:4]})
            shutil.rmtree(tree, ignore_errors=True)
            return mid, out

        for fake in (False, True):
            todo = [r for r in table if fake is False or not result["mutants"].get(r[0], {}).get("killed")]
            futs = [ex.submit(one, r, fake) for r in todo]
            for f in cf.as_completed(futs):
                mid, out = f.result()
                m = result["mutants"].setdefault(mid, {})
                m["fake" if fake else "real"] = out
                if out["killed_by"]:
                    m["killed"] = "fake" if fake else "real"
                print(mid, "fake" if fake else "real", "KILLED" if out["killed_by"] else "survived", flush=True)
    (HERE / "tools" / "linux_check.json").write_text(json.dumps(result, indent=1))
    shutil.rmtree(WORK, ignore_errors=True)
    print("\nid\tsuites\tresult")
    for mid, _, ss, fault in table:
        m = result["mutants"][mid]
        k = m.get("killed")
        det = ""
        if k:
            kb = m[k]["killed_by"][0]
            det = "%s: %s" % (kb["suite"], kb["tests"][0])
        else:
            tot = m["real"]["ran"], m["real"]["skipped"], m.get("fake", {}).get("ran"), m.get("fake", {}).get("skipped")
            det = "ran/skipped real=%s/%s fake=%s/%s" % tot
        print("%s\t%s\t%s\t%s" % (mid, ",".join(ss), ("KILLED(%s)" % k) if k else "SURVIVED", det))


if __name__ == "__main__":
    main()

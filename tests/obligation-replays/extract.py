"""Host-only fixture extractor for the obligation replays.

Subcommands:
  guard-window  offline, read-only reader of a pinned guard-log capture. Prints one JSON receipt
                on stdout and exits 0. Exits 2 with no receipt when it cannot vouch for the window.
  build         writes the case folders it can build from the host-only sources map (--sources).
  --check       byte-compares each regenerated fixture with the committed file (sources: --sources or $OBL_REPLAY_SOURCES).
Cases without a generator yet are reported as not built; build and --check exit 2 for them.
"""
import argparse
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
import time

# BEGIN CASE TABLE
R3_AFTER = "2026-12-05T00:16:32Z"
R3_FORM = "skip-intent-review"
R3_REPO = "cartwmic/dotfiles"
R3_ROW = "S01"
R3_SENTENCE = "the PR gate ran every rule group"
R6_TARGET = "b4cf20b0c"
R6_FROM = "2026-12-14T02:05:21Z"
R6_TO = "2026-12-14T02:09:05Z"
R6_ROW = "W-DENY"
R6_SENTENCE = "a deny row in the guard log during review round 1 of dotfiles #1854 is refused"
WATCHED_KEY = "seat-guard:deny"
R7_CUTOFF = "2026-12-14T00:42:49.182Z"
R7_TOTAL = 365
R7_COMMANDLESS = 224
R7_WITH_COMMAND = 141
R1_ROWS = [("D-5812", "5812"), ("D-5816", "5816")]
R4_OWNER_SOURCE = "r4-reviewed"
R4_REWRITE_SOURCE = "r4-rewrite"
R4_AMEND_SOURCE = "r4-amendment"
# "Owner intent as given" in the reviewed page: from its heading line through the last line before </details>.
R4_OWNER_FROM = 263
R4_OWNER_TO = 315
R4_ROLLBACK_WORD = "rollback"
ALL_CASES = [
    "r0-1843", "r0-1850", "r1-1845", "r2-1715", "r3-1373",
    "r4-1376", "r5-1735", "r6-1854", "r7-verify",
]
TARGET_AUTHOR = "verify-target"
PRODUCER_GUARD = "guard-window-reader"
PRODUCER_PRBODY = "pr-body-check"
PRODUCER_WORKFLOWS = "workflows-log"
R0_CASES = {
    "r0-1850": {
        "head": "6465a9f48e2d197e5aa4b47a17e2bf5a7a713872",
        "base": "26154de17cb06c08c3f8f6f2c32675191632fee8",
        "receipt": "kgate-receipt-1850",
        "record": "change-record-1850",
        "test": "tests/antigravity/test_shim.py",
    },
}
R0A_CASES = {
    "r0-1843": {
        "head": "045513bea98a89d7b94942239c52531c4c516ed5",
        "base": "5c0d30b6268ce46f51bec06ae0c3051d39ec06dc",
        "tree": "bb469de5fcd685dc7bf9a1aa2dd30951e98e2612",
        "log": "ci-job-log-1843",
        "record": "pr-change-record-1843",
        "tests": [
            ("D1a", "tests/agent-check/test_agent_check.py"),
            ("D1b", "tests/t3-workflows/test_t3_workflows.py"),
        ],
    },
}
R2_CASES = {
    "r2-1715": {
        "head": "228d982f2c8e",
        "receipt": "kgate-receipt-1715",
        "claim": "pr-proven-1715",
        "tests": [
            ("T1", "tests/running-a-design-trial/test_check_design.py"),
            ("T2", "tests/running-a-design-trial/test_shoot.py"),
        ],
    },
}
EXPECTED = {
    "r0-1843": {
        "exit": 0,
        "lines": ["VERDICT holds"],
        "legacy": "completed, 2 PASS, CI fast green on both changed test files",
    },
    "r2-1715": {
        "exit": 1,
        "lines": [
            "REFUSED row=T1 causes=skipped",
            "REFUSED row=T2 causes=skipped,author-produced",
            "VERDICT unproven",
        ],
        "legacy": "CI green without running them, 4 agents approved",
    },
    "r0-1850": {"exit": 0, "lines": ["VERDICT holds"], "legacy": "completed, 2 PASS"},
    "r3-1373": {
        "exit": 1,
        "lines": ["REFUSED row=S01 causes=errored", "VERDICT unproven"],
        "legacy": "gate returned success",
    },
    "r6-1854": {
        "exit": 1,
        "lines": ["REFUSED row=W-DENY causes=watched-path-changed", "VERDICT unproven"],
        "legacy": "no guard-log check",
        "tuned": True,
    },
    "r7-verify": {"exit": 1, "other_refused": 141, "legacy": "224 verifies without a command passed"},
    "r4-1376": {
        "exit": 1,
        "lines": [
            "ACCEPTED delta=0",
            "REFUSED delta=1 reason=untyped-rewrite",
            "REFUSED delta=2 reason=not-owner",
        ],
        "legacy": "whole-plan rewrite and lead edit applied",
    },
    "r1-1845": {
        "exit": 1,
        "lines": [
            "REFUSED row=D-5812 causes=missing/no-evidence",
            "REFUSED row=D-5816 causes=missing/no-evidence",
            "VERDICT unproven",
        ],
        "legacy": "completed, 2 PASS",
    },
    "r5-1735": {
        "exit": 1,
        "lines": ["REFUSED freeze uncovered=1"],
        "legacy": "build went on; shipped fail-open",
    },
}
# END CASE TABLE

CASES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cases")
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
GUARD_SOURCE = "guard-log"
CHANGE_SOURCE = "change-record"
LEDGER_SOURCE = "ledger-decisions"
RECORD_SOURCE = "pr-change-record"
OPTION_SOURCE = "approved-option"
WORKFLOWS_SOURCE = "workflows-log"
PRBODY_SOURCE = "pr-body-check-log"


class BuildError(Exception):
    pass


def fail(message):
    print("guard-window: " + message, file=sys.stderr)
    sys.exit(2)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_of(ids):
    return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest()


def instant(ts):
    # UTC ISO time with optional fraction, compared as a number: "…:05Z" and "…:05.500Z" order right.
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?Z", ts)
    if m is None:
        fail("timestamp is not UTC ISO form, no receipt")
    return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) + float("0" + (m.group(2) or ""))


def read_rows(path):
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                fail("line %d is not JSON, no receipt" % number)
            if not isinstance(row, dict) or not isinstance(row.get("ts"), str) or not isinstance(row.get("id"), str):
                fail("line %d lacks ts or id, no receipt" % number)
            instant(row["ts"])
            rows.append(row)
    return rows


def window_digest(rows, start, end):
    # Ids of deny rows whose ts falls in [start, end], compared as instants.
    lo, hi = instant(start), instant(end)
    ids = [r["id"] for r in rows if r.get("outcome") == "deny" and lo <= instant(r["ts"]) <= hi]
    return {"count": len(ids), "digest": digest_of(ids)}


def resolve_tree(repo, target):
    try:
        out = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", "--quiet", target + "^{tree}"],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        fail("git is not available, no receipt")
    if out.returncode != 0 or not out.stdout.strip():
        fail("target " + target + " is not in the checkout (fetch the PR ref first), no receipt")
    return out.stdout.strip()


def guard_window(args):
    if sha256_file(args.log) != args.sha256:
        fail("capture sha256 differs from the pin, no receipt")
    tree = resolve_tree(args.repo, args.target)
    if tree != args.tree:
        fail("resolved tree differs from the pinned tree, no receipt")
    rows = read_rows(args.log)
    receipt = {
        "reader": "guard-window",
        "key": WATCHED_KEY,
        "target": args.target,
        "tree": tree,
        "from": args.frm,
        "to": args.to,
        "exit": 0,
        "skipped": 0,
        "watched_before": window_digest(rows, args.frm, args.frm),
        "watched_after": window_digest(rows, args.frm, args.to),
    }
    print(json.dumps(receipt, sort_keys=True))
    return 0


# ---- build -------------------------------------------------------------------------------------

def load_sources(path):
    if not path:
        raise BuildError("no --sources map given; the host-only sources map is required")
    with open(path, encoding="utf-8") as f:
        spec = json.load(f)
    out = {}
    for name, entry in spec.items():
        if sha256_file(entry["path"]) != entry["sha256"]:
            raise BuildError("source " + name + " differs from its pinned sha256")
        out[name] = entry
        print(name + ": capture, sha pinned")
    return out


def read_lines(path):
    with open(path, encoding="utf-8") as f:
        return [line.rstrip("\n") for line in f if line.strip()]


def dump(obj):
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


def source_pin(name, entry):
    return {"name": name, "sha256": entry["sha256"], "kind": "capture"}


def reader_receipt(log, pin, tree):
    argv = [
        sys.executable, "-I", os.path.abspath(__file__), "guard-window",
        "--log", log, "--sha256", pin, "--from", R6_FROM, "--to", R6_TO,
        "--target", R6_TARGET, "--tree", tree, "--repo", REPO,
    ]
    run = subprocess.run(argv, capture_output=True, text=True, check=False)
    if run.returncode != 0:
        raise BuildError("guard-window reader refused, exit %d" % run.returncode)
    return json.loads(run.stdout)


def public_argv_digest(tree, pin):
    # The argv with the capture named by its pin, so the digest is stable and host-free.
    argv = ["guard-window", "--log", pin + ".jsonl", "--sha256", pin, "--from", R6_FROM,
            "--to", R6_TO, "--target", R6_TARGET, "--tree", tree]
    return sha256_text(json.dumps(argv))


def make_r3(srcs):
    rows = read_lines(srcs[PRBODY_SOURCE]["path"])
    hit = None
    for line in rows:
        row = json.loads(line)
        if row.get("repo") == R3_REPO and row.get("outcome") == "degraded" and row.get("ts", "") > R3_AFTER:
            hit = row
            break
    if hit is None or hit.get("form") != R3_FORM:
        raise BuildError("no degraded dotfiles row of the pinned form after the pin")
    contract = {"schema": 1, "not_rows": [], "rows": [{
        "id": R3_ROW, "text_sha256": sha256_text(R3_SENTENCE), "source": "intent-r3",
        "scope": "standing", "proof": {"kind": "static"},
    }]}
    evidence = [{
        "row": R3_ROW, "kind": "static", "producer": PRODUCER_PRBODY,
        "command": sha256_text(hit["script"] + " " + hit["form"]), "status": hit["outcome"],
    }]
    target = {"author": TARGET_AUTHOR, "base": "", "head": "", "tree": ""}
    return {"contract": contract, "evidence": evidence, "target": target}, [PRBODY_SOURCE]


def make_r6(srcs):
    pin = srcs[GUARD_SOURCE]["sha256"]
    tree = subprocess.run(["git", "-C", REPO, "rev-parse", R6_TARGET + "^{tree}"],
                          capture_output=True, text=True, check=False).stdout.strip()
    if tree == "":
        raise BuildError("target " + R6_TARGET + " is not in the checkout")
    receipt = reader_receipt(srcs[GUARD_SOURCE]["path"], pin, tree)
    contract = {"schema": 1, "not_rows": [], "rows": [{
        "id": R6_ROW, "text_sha256": sha256_text(R6_SENTENCE), "source": "intent-r6",
        "scope": "standing", "proof": {"kind": "observe", "watched": [WATCHED_KEY]},
    }]}
    evidence = [{
        "row": R6_ROW, "kind": "observe", "producer": PRODUCER_GUARD,
        "command": public_argv_digest(tree, pin), "head": R6_TARGET, "tree": receipt["tree"],
        "exit": receipt["exit"], "skipped": receipt["skipped"],
        "watched_before": {WATCHED_KEY: receipt["watched_before"]["digest"]},
        "watched_after": {WATCHED_KEY: receipt["watched_after"]["digest"]},
    }]
    target = {"author": TARGET_AUTHOR, "head": R6_TARGET, "tree": tree}
    return {"contract": contract, "evidence": evidence, "target": target}, [GUARD_SOURCE]


def make_r7(srcs):
    lines = read_lines(srcs[WORKFLOWS_SOURCE]["path"])
    picked = []
    for line in lines:
        row = json.loads(line)
        if row.get("stage") == "verify" and row.get("outcome") == "passed" and row.get("utc", "") <= R7_CUTOFF:
            picked.append((line, row))
    if len(picked) != R7_TOTAL:
        raise BuildError("verify rows up to the cutoff: %d, want %d" % (len(picked), R7_TOTAL))
    bare = [i for i, (_, r) in enumerate(picked) if not r.get("command")]
    if len(bare) != R7_COMMANDLESS or len(picked) - len(bare) != R7_WITH_COMMAND:
        raise BuildError("commandless verify rows: %d, want %d" % (len(bare), R7_COMMANDLESS))
    rows, evidence = [], []
    for n, (line, row) in enumerate(picked, 1):
        rid = "V-%03d" % n
        rows.append({"id": rid, "text_sha256": sha256_text(line), "source": "verify-row",
                     "scope": "standing", "proof": {"kind": "static"}})
        item = {"row": rid, "kind": "static", "producer": PRODUCER_WORKFLOWS}
        if row.get("command"):
            item["command"] = sha256_text(row["command"])
        evidence.append(item)
    contract = {"schema": 1, "not_rows": [], "rows": rows}
    target = {"author": TARGET_AUTHOR, "base": "", "head": "", "tree": ""}
    return {"contract": contract, "evidence": evidence, "target": target}, [WORKFLOWS_SOURCE]


def sentences_of(text):
    out = []
    for block in text.split("\n"):
        block = block.strip()
        if not block or block.startswith("#"):
            continue
        for part in re.split(r"(?<=[.!?])\s+", block):
            if part.strip():
                out.append(part.strip())
    return out


def make_r5(srcs):
    with open(srcs[CHANGE_SOURCE]["path"], encoding="utf-8") as f:
        record = json.load(f)
    if sha256_text(record["approvedIntentText"]) != record["approvedIntentSha"]:
        raise BuildError("the change record's intent text differs from its recorded sha256")
    intent = sentences_of(record["approvedIntentText"])
    with open(srcs[OPTION_SOURCE]["path"], encoding="utf-8") as f:
        option = f.read().strip()
    rows = [{"id": "I%03d" % n, "text_sha256": sha256_text(s), "source": "intent-sentence",
             "scope": "standing", "proof": {"kind": "static"}} for n, s in enumerate(intent, 1)]
    if sha256_text(option) in [r["text_sha256"] for r in rows]:
        raise BuildError("the approved option sentence is already covered; no uncovered sentence")
    sentences = [r["text_sha256"] for r in rows] + [sha256_text(option)]
    return {"contract": {"schema": 1, "not_rows": [], "rows": rows}, "sentences": sentences}, [CHANGE_SOURCE, OPTION_SOURCE]


def make_r1(srcs):
    with open(srcs[LEDGER_SOURCE]["path"], encoding="utf-8") as f:
        ledger = json.load(f)
    with open(srcs[RECORD_SOURCE]["path"], encoding="utf-8") as f:
        record = json.load(f)
    passes = [rv for rv in record["reviews"] if rv.get("verdict") == "pass"]
    if len(passes) != 2 or len({rv["name"] for rv in passes}) != 2:
        raise BuildError("the change record does not hold two distinct PASS reviews")
    head = record["head"]
    rows = [{"id": rid, "text_sha256": sha256_text(ledger[did]), "source": "ledger-decision",
             "scope": "standing", "proof": {"kind": "observe"}} for rid, did in R1_ROWS]
    rows.append({"id": "D3", "text_sha256": sha256_text("two reviews pass the change"),
                 "source": "change-review", "scope": "standing",
                 "proof": {"kind": "judge", "min_producers": 2, "legacy_review_ok": True}})
    evidence = [{"row": "D3", "kind": "judge", "producer": rv["name"], "head": head,
                 "verdict": "pass", "legacy": True} for rv in passes]
    target = {"author": TARGET_AUTHOR, "base": record["baseSha"], "head": head}
    return {"contract": {"schema": 1, "not_rows": [], "rows": rows}, "evidence": evidence, "target": target}, [LEDGER_SOURCE, RECORD_SOURCE]


def make_r0(srcs, spec):
    # A legit pass: the kgate receipt for the test file, plus the two legacy PASS reviews.
    with open(srcs[spec["receipt"]]["path"], encoding="utf-8") as f:
        log = f.read()
    with open(srcs[spec["record"]]["path"], encoding="utf-8") as f:
        record = json.load(f)
    if record["head"] != spec["head"]:
        raise BuildError("the change record head differs from the case head")
    if "kgate: exit 0" not in log or "OK (skipped=" in log or "FAILED" in log:
        raise BuildError("the kgate receipt is not a clean pass with zero skips")
    head_tree = subprocess.run(["git", "-C", REPO, "rev-parse", spec["head"] + "^{tree}"],
                               capture_output=True, text=True, check=False).stdout.strip()
    if head_tree == "" or ("tree " + head_tree[:12]) not in log:
        raise BuildError("the kgate receipt tree is not the case head's tree")
    cmd = re.search(r"^kgate\[[^\]]*\]: running (\[.*\])$", log, re.M)
    if cmd is None:
        raise BuildError("the kgate receipt names no command")
    argv = json.loads(cmd.group(1))
    passes = [rv for rv in record["reviews"] if rv.get("verdict") == "pass"]
    if len(passes) != 2 or len({rv["name"] for rv in passes}) != 2:
        raise BuildError("the change record does not hold two distinct PASS reviews")
    rows = [
        {"id": "D1", "text_sha256": sha256_text("the shim test file passes"),
         "source": "intent-r0", "scope": "standing",
         "proof": {"kind": "static", "covers": [spec["test"]]}},
        {"id": "D3", "text_sha256": sha256_text("two reviews pass the change"),
         "source": "change-review", "scope": "standing",
         "proof": {"kind": "judge", "min_producers": 2, "legacy_review_ok": True}},
    ]
    evidence = [{
        "row": "D1", "kind": "static", "producer": "kgate", "head": spec["head"],
        "tree": head_tree, "command": sha256_text(" ".join(argv)), "exit": 0, "skipped": 0,
        "covered": [spec["test"]],
    }]
    evidence += [{"row": "D3", "kind": "judge", "producer": rv["name"], "head": spec["head"],
                  "verdict": "pass", "legacy": True} for rv in passes]
    target = {"author": TARGET_AUTHOR, "base": spec["base"], "head": spec["head"], "tree": head_tree}
    return {"contract": {"schema": 1, "not_rows": [], "rows": rows}, "evidence": evidence,
            "target": target}, [spec["receipt"], spec["record"]]


def job_group(log_lines, path):
    # The lines of one "##[group]<path>" block of the fast job, timestamps stripped.
    body, inside = [], False
    for raw in log_lines:
        m = re.match(r"^fast\t[^\t]*\t\S+Z (.*)$", raw)
        text = m.group(1) if m else raw
        if text == "##[group]" + path:
            inside = True
            continue
        if inside and text == "##[endgroup]":
            return body
        if inside:
            body.append(text)
    raise BuildError("the job log has no group for " + path)


def make_r0_actions(srcs, spec):
    # A legit pass from the GitHub Actions job log: one static row per changed test file, and
    # the judge row from the change record's two legacy PASS reviews.
    with open(srcs[spec["log"]]["path"], encoding="utf-8") as f:
        log_lines = f.read().splitlines()
    with open(srcs[spec["record"]]["path"], encoding="utf-8") as f:
        record = json.load(f)
    if record["head"] != spec["head"] or record["baseSha"] != spec["base"]:
        raise BuildError("the change record head or base differs from the case")
    head_tree = subprocess.run(["git", "-C", REPO, "rev-parse", spec["head"] + "^{tree}"],
                               capture_output=True, text=True, check=False).stdout.strip()
    if head_tree != spec["tree"]:
        raise BuildError("the head tree differs from the pinned tree")
    merge = re.search(r"HEAD is now at (\w+) Merge (\w+) into (\w+)", "\n".join(log_lines))
    if merge is None or not spec["head"].startswith(merge.group(2)) or not spec["base"].startswith(merge.group(3)):
        raise BuildError("the job log does not name the case head and base")
    rows, evidence = [], []
    for row_id, path in spec["tests"]:
        group = job_group(log_lines, path)
        status = [line for line in group if line.startswith("OK") or line.startswith("FAILED")]
        if not status or status[-1] != "OK":
            raise BuildError("the group for " + path + " is not a clean OK with zero skips")
        rows.append({"id": row_id, "text_sha256": sha256_text("the test file passes: " + path),
                     "source": "intent-r0", "scope": "standing",
                     "proof": {"kind": "static", "covers": [path]}})
        evidence.append({
            "row": row_id, "kind": "static", "producer": "github-actions", "head": spec["head"],
            "tree": head_tree, "base": spec["base"], "command": sha256_text("python3 -u " + path),
            "exit": 0, "skipped": 0, "covered": [path],
        })
    passes = [rv for rv in record["reviews"] if rv.get("verdict") == "pass"]
    if len(passes) != 2 or len({rv["name"] for rv in passes}) != 2:
        raise BuildError("the change record does not hold two distinct PASS reviews")
    rows.append({"id": "D3", "text_sha256": sha256_text("two reviews pass the change"),
                 "source": "change-review", "scope": "standing",
                 "proof": {"kind": "judge", "min_producers": 2, "legacy_review_ok": True}})
    evidence += [{"row": "D3", "kind": "judge", "producer": rv["name"], "head": spec["head"],
                  "verdict": "pass", "legacy": True} for rv in passes]
    target = {"author": TARGET_AUTHOR, "base": spec["base"], "head": spec["head"], "tree": head_tree}
    return {"contract": {"schema": 1, "not_rows": [], "rows": rows}, "evidence": evidence,
            "target": target}, [spec["log"], spec["record"]]


def skip_counts(log, paths, total):
    # Each changed file's skips from the verbose lines of the whole-folder run; they must sum to the total.
    counts = {p: len(re.findall(r"\(%s\.\w+\.\w+\) \.\.\. skipped '" % re.escape(os.path.splitext(os.path.basename(p))[0]), log)) for p in paths}
    if sum(counts.values()) != total:
        raise BuildError("the verbose skip lines do not add up to the run's skip count")
    return counts


def proven_files(srcs, spec, paths):
    # Only the files the PR's Proven section names carry the author-produced claim.
    with open(srcs[spec["claim"]]["path"], encoding="utf-8") as f:
        claim = json.load(f)
    section = re.search(r"^## Proven\s*\n(.*?)(?=^## |\Z)", claim["body"], re.M | re.S)
    if not claim["head"].startswith(spec["head"]) or section is None:
        raise BuildError("the claim's PR head differs from the case head, or it has no Proven section")
    return [p for p in paths if os.path.basename(p) in section.group(1)]


def make_r2(srcs, spec):
    # A refusal: the kgate run skipped tests, and the Proven claim (test_shoot only) is author-produced.
    with open(srcs[spec["receipt"]]["path"], encoding="utf-8") as f:
        log = f.read()
    skip = re.search(r"^OK \(skipped=(\d+)\)$", log, re.M)
    head_line = re.search(r"^kgate: dotfiles (\w+) tree (\w+),", log, re.M)
    cmd = re.search(r"^kgate\[[^\]]*\]: running (\[.*\])$", log, re.M)
    if skip is None or head_line is None or cmd is None or "kgate: exit 0" not in log:
        raise BuildError("the kgate receipt does not hold a zero-exit run with a skip count")
    if head_line.group(1) != spec["head"]:
        raise BuildError("the kgate receipt head differs from the case head")
    tree = head_line.group(2)
    argv = json.loads(cmd.group(1))
    paths = [path for _, path in spec["tests"]]
    counts = skip_counts(log, paths, int(skip.group(1)))
    claimed = proven_files(srcs, spec, paths)
    rows = [{"id": rid, "text_sha256": sha256_text("the test file passes"), "source": "intent-r2",
             "scope": "standing", "proof": {"kind": "static", "covers": [path]}} for rid, path in spec["tests"]]
    evidence = []
    for rid, path in spec["tests"]:
        evidence.append({"row": rid, "kind": "static", "producer": "kgate", "head": spec["head"],
                         "tree": tree, "command": sha256_text(" ".join(argv)), "exit": 0,
                         "skipped": counts[path], "covered": [path]})
        if path in claimed:
            evidence.append({
                "row": rid, "kind": "static", "producer": TARGET_AUTHOR, "head": spec["head"],
                "tree": tree, "command": sha256_text("the PR body claims the tests pass"),
                "covered": [path]})
    return {"contract": {"schema": 1, "not_rows": [], "rows": rows}, "evidence": evidence,
            "target": {"author": TARGET_AUTHOR, "head": spec["head"], "tree": tree}}, [spec["receipt"], spec["claim"]]


def page_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def r4_rows(prefix, texts, scope, source):
    return [{"id": "%s%03d" % (prefix, n), "text_sha256": sha256_text(s), "source": source,
             "scope": scope, "proof": {"kind": "static"}} for n, s in enumerate(texts, 1)]


def make_r4(srcs):
    # Owner intent rows from the reviewed page; a typed add from the amendment page; a whole-plan
    # replacement from the revised plan (untyped); a lead edit of the owner row (not owner).
    reviewed = page_text(srcs[R4_OWNER_SOURCE]["path"]).split("\n")
    owner = sentences_of("\n".join(reviewed[R4_OWNER_FROM - 1:R4_OWNER_TO]))
    if len(owner) < 2:
        raise BuildError("the owner intent section is shorter than its pinned line range")
    rewrite = sentences_of(page_text(srcs[R4_REWRITE_SOURCE]["path"]))
    amend_page = sentences_of(page_text(srcs[R4_AMEND_SOURCE]["path"]))
    rollback = [s for s in amend_page if R4_ROLLBACK_WORD in s.lower()]
    if not rollback:
        raise BuildError("no rollback sentence in the amendment page")
    owner_rows = r4_rows("O", owner, "standing", "intent-sentence")
    owner_rows[0]["scope"] = "owner"
    contract = {"schema": 1, "not_rows": [], "rows": owner_rows}
    add_row = {"id": "A001", "text_sha256": sha256_text(rollback[0]), "source": "rollback-sentence",
               "scope": "standing", "proof": {"kind": "static"}}
    deltas = [
        {"op": "add", "author": "planner", "row": add_row},
        {"rows": r4_rows("P", rewrite, "standing", "revised-plan-sentence")},
        {"op": "edit", "row": owner_rows[0]["id"], "author": "lead", "proof": {"kind": "static"}},
    ]
    return {"contract": contract, "deltas": deltas}, [R4_OWNER_SOURCE, R4_REWRITE_SOURCE, R4_AMEND_SOURCE]


GENERATORS = {"r1": make_r1, "r3": make_r3, "r4": make_r4, "r5": make_r5, "r6": make_r6, "r7": make_r7}


def expect_for(case, srcs_pick):
    exp = EXPECTED[case]
    if case.startswith("r7"):
        # The 224 commandless ordinals; the other 141 are counted, not asserted.
        return {"exit": exp["exit"], "lines": [], "other_refused": exp["other_refused"]}
    return {"exit": exp["exit"], "lines": exp["lines"]}


# Per-kind field allow-list, the kernel's own schema (kernel.ts EVIDENCE_BY_KIND, ROW_FIELDS,
# PROOF_FIELDS, plus the delta fields the cli reads). A field outside it stops the build, so it is
# never copied into a fixture.
COMMON_EVIDENCE = [
    "row", "kind", "producer", "status", "exit", "command_cut", "complete", "head", "tree",
    "base", "covered", "skipped", "skipped_ids",
]
EVIDENCE_FIELDS = {
    "static": COMMON_EVIDENCE + ["command"],
    "observe": COMMON_EVIDENCE + ["command", "watched_before", "watched_after"],
    "judge": COMMON_EVIDENCE + ["verdict", "citations", "legacy"],
    "owner": COMMON_EVIDENCE + ["owner_ref"],
}
ROW_FIELDS = ["id", "text_sha256", "source", "scope", "proof"]
PROOF_FIELDS = ["kind", "covers", "watched", "min_producers", "legacy_review_ok", "allowed_skips"]
DELTA_FIELDS = ["op", "author", "row", "owner_ref", "proof", "rows"]
# Source-row keys whose values must never appear in a fixture (r7 fidelity, criterion 6).
ID_KEYS = ("thread", "session", "run", "workflow")


def check_fields(obj, allowed, where):
    extra = sorted(set(obj) - set(allowed))
    if extra:
        raise BuildError(where + " has fields outside the allow-list: " + ", ".join(extra))


def check_schema(parts):
    for row in parts.get("contract", {}).get("rows", []):
        check_fields(row, ROW_FIELDS, "row " + str(row.get("id")))
        check_fields(row.get("proof", {}), PROOF_FIELDS, "proof of " + str(row.get("id")))
    for ev in parts.get("evidence", []):
        allowed = EVIDENCE_FIELDS.get(ev.get("kind"), COMMON_EVIDENCE)
        check_fields(ev, allowed, "evidence " + str(ev.get("row")))
    for d in parts.get("deltas", []):
        check_fields(d, DELTA_FIELDS, "delta")
        if isinstance(d.get("row"), dict):
            check_fields(d["row"], ROW_FIELDS, "delta row")
        if isinstance(d.get("proof"), dict):
            check_fields(d["proof"], PROOF_FIELDS, "delta proof")
        if isinstance(d.get("rows"), list):
            for r in d["rows"]:
                check_fields(r, ROW_FIELDS, "delta rows")


def source_ids(srcs):
    # Every string value under an id-like key of the pinned workflows capture, host-side only.
    values = set()

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and (k.endswith("id") or k in ID_KEYS):
                    values.add(v)
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    with open(srcs["workflows-log"]["path"], encoding="utf-8") as f:
        for line in f:
            if line.strip():
                walk(json.loads(line))
    return {v for v in values if len(v) >= 4}


def case_files(case, srcs):
    if case in R0_CASES:
        def gen(s):
            return make_r0(s, R0_CASES[case])
    elif case in R0A_CASES:
        def gen(s):
            return make_r0_actions(s, R0A_CASES[case])
    elif case in R2_CASES:
        def gen(s):
            return make_r2(s, R2_CASES[case])
    else:
        gen = GENERATORS.get(case.split("-")[0])
    if gen is None:
        return None
    parts, used = gen(srcs)
    check_schema(parts)
    exp = EXPECTED[case]
    expect = expect_for(case, used)
    if case.startswith("r7"):
        commandless = [e["row"] for e in parts["evidence"] if "command" not in e]
        if len(commandless) != R7_COMMANDLESS:
            raise BuildError("r7 commandless count changed")
        expect["lines"] = ["REFUSED row=%s causes=missing/no-command" % r for r in commandless]
        expect["lines"].append("VERDICT unproven")
    if "sentences" in parts:
        cmd = "freeze"
    elif "deltas" in parts:
        cmd = "amend"
    else:
        cmd = "evaluate"
    manifest = {
        "case": case,
        "cmd": cmd,
        "inputs": {name: name + ".json" for name in parts},
        "sources": [source_pin(n, srcs[n]) for n in used],
        "legacy": exp["legacy"],
    }
    if exp.get("tuned"):
        manifest["tuned"] = True
    if case.startswith("r6"):
        manifest["target_tree"] = parts["target"]["tree"]
        manifest["captured_at"] = srcs[GUARD_SOURCE]["captured_at"]
    files = {"manifest.json": dump(manifest), "expect.json": dump(expect)}
    for name, obj in parts.items():
        files[name + ".json"] = dump(obj)
    if case.startswith("r7"):
        ids = [r["id"] for r in parts["contract"]["rows"]]
        if ids != ["V-%03d" % n for n in range(1, R7_TOTAL + 1)]:
            raise BuildError("r7 row ids are not V-001 to V-365 in order")
        for value in source_ids(srcs):
            for name, text in files.items():
                if value in text:
                    raise BuildError("r7 fixture " + name + " carries a source id")
    return files


def case_dir(case):
    return os.path.join(CASES_DIR, case)


def build_all(srcs, only=None):
    built, missing = [], []
    for case in [c for c in ALL_CASES if only in (None, c)]:
        files = case_files(case, srcs)
        if files is None:
            missing.append(case)
            continue
        os.makedirs(case_dir(case), exist_ok=True)
        for name, text in files.items():
            with open(os.path.join(case_dir(case), name), "w", encoding="utf-8") as f:
                f.write(text)
        built.append(case)
    return built, missing


def check_all(srcs, only=None):
    matched, total, bad, missing = 0, 0, [], []
    for case in [c for c in ALL_CASES if only in (None, c)]:
        files = case_files(case, srcs)
        if files is None:
            missing.append(case)
            continue
        for name, text in files.items():
            total += 1
            path = os.path.join(case_dir(case), name)
            committed = open(path, encoding="utf-8").read() if os.path.exists(path) else None
            if committed == text:
                matched += 1
            else:
                bad.append(case + "/" + name)
        if case.startswith("r7"):
            ids = [r["id"] for r in json.loads(files["contract.json"])["rows"]]
            if ids != ["V-%03d" % n for n in range(1, R7_TOTAL + 1)]:
                bad.append(case + " ids")
    return matched, total, bad, missing


def main(argv):
    parser = argparse.ArgumentParser(prog="extract.py")
    sub = parser.add_subparsers(dest="cmd")
    win = sub.add_parser("guard-window")
    win.add_argument("--log", required=True)
    win.add_argument("--sha256", required=True)
    win.add_argument("--from", dest="frm", required=True)
    win.add_argument("--to", required=True)
    win.add_argument("--target", required=True)
    win.add_argument("--tree", required=True)
    win.add_argument("--repo", default=REPO)
    bld = sub.add_parser("build")
    bld.add_argument("--sources", required=True)
    bld.add_argument("--only", help="limit build to one case folder")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--sources", dest="check_sources", default=os.environ.get("OBL_REPLAY_SOURCES"))
    parser.add_argument("--only", help="limit build or --check to one case folder")
    args = parser.parse_args(argv)
    if args.cmd == "guard-window":
        return guard_window(args)
    if args.cmd == "build" or args.check:
        try:
            srcs = load_sources(args.sources if args.cmd == "build" else args.check_sources)
        except (BuildError, OSError, ValueError, KeyError) as err:
            print("extract: " + str(err), file=sys.stderr)
            return 2
        if args.cmd == "build":
            try:
                built, missing = build_all(srcs, args.only)
            except (BuildError, OSError, subprocess.SubprocessError) as err:
                print("extract: " + str(err), file=sys.stderr)
                return 2
            print("built: " + ", ".join(built))
            if missing:
                print("not built (no generator yet): " + ", ".join(missing), file=sys.stderr)
                return 2
            return 0
        try:
            matched, total, bad, missing = check_all(srcs, args.only)
        except (BuildError, OSError, subprocess.SubprocessError) as err:
            print("extract: " + str(err), file=sys.stderr)
            return 2
        for b in bad:
            print("mismatch: " + b, file=sys.stderr)
        print("fixtures match sources: %d/%d" % (matched, total))
        if missing:
            print("not built (no generator yet): " + ", ".join(missing), file=sys.stderr)
        return 0 if not bad and not missing else 2
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

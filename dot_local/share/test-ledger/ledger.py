"""test-ledger core: which tests ran on no cluster node, and whether the approved list covers them.

Pure functions. The CLI (dot_local/bin/executable_test-ledger) reads the run file and the row files and calls judge().
Nothing here talks to the cluster, GitHub or a status API.

Row file (one per python process, written by the hook, not by an agent): JSON lines, one row each
    {"test_id": "<file>::<unittest id>", "result": "passed|failed|skipped|unrecorded", "reason": "...", "real_path": false}
then one totals line that must be the last line:
    {"kind": "totals", "rows": <number of row lines before it>}
A file with no totals line, or whose row count differs from it, is refused.

Run file (written by the runner, read by judge):
    {"commit": "<sha>", "pr": <int or null>, "suites": "all" | [<suite>...],
     "jobs": [{"node": "<name>", "job_id": "<kgate job id>", "state": "done|timeout", "exit": <int or null>}]}
A job with state "timeout" is dropped whole: its files are not read and its node is listed as missing.

Approved list entries (TOML, [[entry]] tables):
    slug, reason, tests (list of ids or globs), skip_reason (optional regex on the skip reason),
    decision ("merge-gate:dotfiles#<PR>/<slug>"), ends (UTC date YYYY-MM-DD; valid through that day).
Only the decision form, the PR number, the slug, the end date and the glob/regex syntax are checked here.
The approval-record checks (who approved, which head) are NOT in this module yet.

Gate rule (owner's words): a test is not run only if it has at least one row, every row is skipped or unrecorded,
and no valid entry covers it. A test with a passed row on any node is run. A test with only failed rows is not judged.
"""

import ast
import datetime
import fnmatch
import json
import re

ROW_RESULTS = ("passed", "failed", "skipped", "unrecorded")
SKIP_LIKE = ("skipped", "unrecorded")
DECISION = re.compile(r"^merge-gate:dotfiles#(\d+)/([a-z0-9][a-z0-9-]*)$")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Refused(Exception):
    """The run or a row file cannot be trusted. The caller must refuse the whole run, not judge part of it."""


def read_rows(text, source):
    """Parse one row file. Refuses a file with no totals line, a count mismatch, or a row that is not a result row."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise Refused(f"{source}: empty row file")
    objs = []
    for line in lines:
        try:
            objs.append(json.loads(line))
        except ValueError as err:
            raise Refused(f"{source}: unparseable line ({err})")
    totals = objs[-1]
    if not isinstance(totals, dict) or totals.get("kind") != "totals" or not isinstance(totals.get("rows"), int):
        raise Refused(f"{source}: no totals line at the end")
    rows = objs[:-1]
    if len(rows) != totals["rows"]:
        raise Refused(f"{source}: {len(rows)} row lines, totals line says {totals['rows']}")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("test_id"), str) or row.get("result") not in ROW_RESULTS:
            raise Refused(f"{source}: not a result row: {row!r}")
        if not isinstance(row.get("reason", ""), str):
            raise Refused(f"{source}: reason is not a string: {row!r}")
    return rows


def count_real_path(source):
    """How many functions in a Python source text carry @real_path or @real_path(). Static: no test is run.

    Counts the decorator by its name only. A lint that rejects other spellings is not built yet.
    """
    count = 0
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if isinstance(target, ast.Name) and target.id == "real_path":
                    count += 1
    return count


def check_entries(raw_entries, pr, today):
    """Split the list into (valid, invalid). valid entries are dicts with compiled skip_re; invalid ones name why."""
    valid, invalid = [], []
    for index, entry in enumerate(raw_entries):
        slug = entry.get("slug") if isinstance(entry, dict) else None

        def bad(why, slug=slug, index=index):
            invalid.append({"slug": slug if isinstance(slug, str) else f"entry {index + 1}", "why": why})

        if not isinstance(entry, dict):
            bad("not a table")
            continue
        if not isinstance(slug, str) or not SLUG.match(slug):
            bad("slug missing or malformed")
            continue
        decision = entry.get("decision")
        match = DECISION.match(decision) if isinstance(decision, str) else None
        if not match:
            bad("decision missing or not merge-gate:dotfiles#<PR>/<slug>")
            continue
        if pr is None or int(match.group(1)) != pr:
            bad(f"decision names PR {match.group(1)}, this run is PR {pr}")
            continue
        if match.group(2) != slug:
            bad(f"decision names group {match.group(2)}, entry is {slug}")
            continue
        ends = entry.get("ends")
        if not isinstance(ends, str) or not DATE.match(ends):
            bad("ends missing or not a YYYY-MM-DD date")
            continue
        try:
            end = datetime.date.fromisoformat(ends)
        except ValueError:
            bad("ends is not a real date")
            continue
        if end < today:
            bad(f"expired {ends}")
            continue
        if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
            bad("reason missing")
            continue
        tests = entry.get("tests")
        if not isinstance(tests, list) or not tests or not all(isinstance(t, str) and t for t in tests):
            bad("tests must be a non-empty list of ids or globs")
            continue
        skip_re = None
        if entry.get("skip_reason") is not None:
            try:
                skip_re = re.compile(entry["skip_reason"])
            except (TypeError, re.error) as err:
                bad(f"skip_reason is not a regex ({err})")
                continue
        valid.append({"slug": slug, "reason": entry["reason"], "tests": tests, "ends": ends, "skip_re": skip_re})
    return valid, invalid


def covering_slug(test_id, rows, valid):
    """The slug of the first valid entry that covers this test, or None. rows are the test's (node, result, reason) rows."""
    for entry in valid:
        if not any(fnmatch.fnmatchcase(test_id, glob) for glob in entry["tests"]):
            continue
        if entry["skip_re"] is not None and not any(
            entry["skip_re"].search(reason) for _node, result, reason in rows if result in SKIP_LIKE
        ):
            continue
        return entry["slug"]
    return None


def judge(run, node_rows, raw_entries, today):
    """Judge one run. node_rows maps each finished node to its parsed rows. Returns the judgement dict.

    Refuses (raises Refused) when no finished node returned any rows.
    """
    pr = run.get("pr")
    by_test = {}
    for node, rows in node_rows.items():
        for row in rows:
            by_test.setdefault(row["test_id"], []).append((node, row["result"], row.get("reason", "")))
    if not any(node_rows.values()):
        raise Refused("no finished node returned any rows")
    valid, invalid = check_entries(raw_entries, pr, today)

    not_run, approved, failed, skipped, ran = [], [], [], [], 0
    for test_id in sorted(by_test):
        rows = by_test[test_id]
        ran += 1
        results = {result for _node, result, _reason in rows}
        if "passed" in results:
            continue
        if "failed" in results:
            failed.append(test_id)
            continue
        skipped.append(test_id)
        slug = covering_slug(test_id, rows, valid)
        if slug is None:
            reasons = sorted({reason for _node, _result, reason in rows if reason})
            not_run.append({
                "test_id": test_id,
                "nodes": sorted({node for node, _r, _s in rows}),
                "reason": reasons[0] if reasons else "",
            })
        else:
            approved.append({"test_id": test_id, "slug": slug})

    timed_out = [job for job in run.get("jobs", []) if job.get("state") == "timeout"]
    job_exit = ",".join(
        f"{job.get('node')}:{'timeout' if job.get('state') == 'timeout' else job.get('exit')}"
        for job in run.get("jobs", [])
    )
    commit_line = (
        f"test-ledger: commit={run.get('commit')} suites={run.get('suites')} nodes={len(node_rows)} "
        f"nodes_missing={len(timed_out)} ran={ran} failed={len(failed)} "
        f"skipped={len(skipped)} skipped_approved={len(approved)} not_run_anywhere={len(not_run)} "
        f"list_size={len(valid)} job_exit={job_exit}"
    )
    return {
        "commit": run.get("commit"),
        "pr": pr,
        "pass": not not_run and not invalid,
        "not_run": not_run,
        "invalid_entries": invalid,
        "skipped_approved": approved,
        "failed_not_judged": failed,
        "counts": {
            "ran": ran, "failed": len(failed), "skipped": len(skipped),
            "skipped_approved": len(approved), "not_run_anywhere": len(not_run), "list_size": len(valid),
        },
        "commit_line": commit_line,
    }


def explain(test_id, node_rows, raw_entries, pr, today):
    """Why one test was or was not judged: its rows per node, and each list entry checked against it.

    Same rules as judge(); read-only. Returns a dict, never a status.
    """
    rows = []
    for node in sorted(node_rows):
        for row in node_rows[node]:
            if row["test_id"] == test_id:
                rows.append({"node": node, "result": row["result"], "reason": row.get("reason", "")})
    valid, invalid = check_entries(raw_entries, pr, today)
    checks = []
    for entry in valid:
        if not any(fnmatch.fnmatchcase(test_id, glob) for glob in entry["tests"]):
            checks.append({"slug": entry["slug"], "covers": False, "why": "no tests glob matches this id"})
        elif entry["skip_re"] is not None and not any(
            entry["skip_re"].search(r["reason"]) for r in rows if r["result"] in SKIP_LIKE
        ):
            checks.append({"slug": entry["slug"], "covers": False,
                           "why": "skip_reason regex matches none of its skip reasons"})
        else:
            checks.append({"slug": entry["slug"], "covers": True, "why": "covers"})
    for item in invalid:
        checks.append({"slug": item["slug"], "covers": False, "why": "not valid: " + item["why"]})
    results = {r["result"] for r in rows}
    if not rows:
        verdict = "no rows: not judged"
    elif "passed" in results:
        verdict = "passed on some node: run, not judged as missing"
    elif "failed" in results:
        verdict = "failed rows only: not judged by this gate"
    else:
        slug = covering_slug(test_id, [(r["node"], r["result"], r["reason"]) for r in rows], valid)
        verdict = (f"skipped on every node, covered by {slug}" if slug else
                   "not run: skipped or unrecorded on every node and no valid entry covers it")
    return {"test_id": test_id, "verdict": verdict, "rows": rows, "entries": checks}

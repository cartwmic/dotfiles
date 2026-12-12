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
Only the decision form, the PR number, the slug, the end date and the glob/regex syntax are checked here by check_entries.
confirm_entries() checks the approval records (kind list-entry, list-merged, reconfirm) in the approvals file. judge()
does not read that file; gate (the CLI) passes it only the entries that confirm_entries kept.
silent_suites() is the full-run check that every suite on the run list recorded at least one row.

Gate rule (owner's words, intent point 2): every test must have a passed row on at least one node. A test with a failed row
and no passed row fails the run, and no list entry covers it. A test with only skipped or unrecorded rows is not run, unless
a valid entry covers it. A test with a passed row on any node is fine.
"""

import ast
import datetime
import subprocess
from collections import Counter
import fnmatch
import glob
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET

ROW_RESULTS = ("passed", "failed", "skipped", "unrecorded")
SKIP_LIKE = ("skipped", "unrecorded")
DECISION = re.compile(r"^merge-gate:dotfiles#(\d+)/([a-z0-9][a-z0-9-]*)$")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Refused(Exception):
    """The run or a row file cannot be trusted. The caller must refuse the whole run, not judge part of it."""


class JobRows(list):
    """The rows of one job. ended_early lists the row files whose process died part-way (see parse_row_file)."""

    def __init__(self, rows=(), ended_early=()):
        super().__init__(rows)
        self.ended_early = list(ended_early)


def _check_row(row, source):
    if not isinstance(row, dict) or not isinstance(row.get("test_id"), str) or row.get("result") not in ROW_RESULTS:
        raise Refused(f"{source}: not a result row: {row!r}")
    if not isinstance(row.get("reason", ""), str):
        raise Refused(f"{source}: reason is not a string: {row!r}")
    return row


def parse_row_file(text, source):
    """(rows, ended) for one Python row file. ended is None for a finished file, else {"pid", "last_test"}.

    A finished file ends with a totals line whose count matches its rows. A file that begins with a start line and has no totals
    line is ended early: its process died part-way. Its rows are kept. A test it started and did not finish gets an unrecorded row,
    and last_test names it ("between tests" when none was running). Any other file with no totals line is refused, as is a count mismatch.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise Refused(f"{source}: empty row file")
    objs = []
    for line in lines:
        try:
            objs.append(json.loads(line))
        except ValueError as err:
            raise Refused(f"{source}: unparseable line ({err})")
    first, last = objs[0], objs[-1]
    starts = isinstance(first, dict) and first.get("kind") == "start" and isinstance(first.get("pid"), int)
    finished = isinstance(last, dict) and last.get("kind") == "totals" and isinstance(last.get("rows"), int)
    if not finished and not starts:
        raise Refused(f"{source}: no totals line at the end")
    body = objs[1:] if starts else objs
    if finished:
        body = body[:-1]
    rows, pending = [], None
    for obj in body:
        kind = obj.get("kind") if isinstance(obj, dict) else None
        if kind == "started":
            if not isinstance(obj.get("test_id"), str):
                raise Refused(f"{source}: started line without a test id: {obj!r}")
            pending = obj["test_id"]
            continue
        if kind in ("start", "totals"):
            raise Refused(f"{source}: {kind} line in the middle of the file")
        row = _check_row(obj, source)
        rows.append(row)
        if row["test_id"] == pending:
            pending = None
    if finished:
        if len(rows) != last["rows"]:
            raise Refused(f"{source}: {len(rows)} row lines, totals line says {last['rows']}")
        return rows, None
    if pending is not None:
        rows.append({"test_id": pending, "result": "unrecorded", "reason": "process ended during this test", "real_path": False})
    return rows, {"pid": first["pid"], "last_test": pending if pending is not None else "between tests"}


def read_rows(text, source):
    """Parse one finished row file. Refuses a file with no totals line, a count mismatch, a row that is not a result row, and an
    ended-early file (use read_job_rows for a folder: it reports those)."""
    rows, ended = parse_row_file(text, source)
    if ended is not None:
        raise Refused(f"{source}: ended early (pid {ended['pid']}, last test {ended['last_test']})")
    return rows


def relative_id(path, root):
    """A test file as the row ids name it: relative to the pod's tree when it lies under it (node and bun write absolute paths)."""
    if not root or not os.path.isabs(path):
        return path
    rel = os.path.relpath(path, root)
    return path if rel.startswith("..") else rel


def junit_cases(xml_text, root):
    """(file, classname, name, result, reason) for each <testcase> of one junit report, in document order.
    The file is the case's own `file` attribute, else its suite's `file` or `name` (node writes file= on each case; bun's layout is checked on the cluster)."""
    tree = ET.fromstring(xml_text)  # raises ET.ParseError
    cases = []

    def walk(node, inherited):
        here = node.get("file") or (node.get("name") if node.tag == "testsuite" else None) or inherited
        for child in node:
            if child.tag == "testcase":
                kids = {kid.tag: kid for kid in child}
                if "skipped" in kids:
                    result, reason = "skipped", kids["skipped"].get("message", "")
                elif "failure" in kids or "error" in kids:
                    result = "failed"
                    reason = (kids.get("failure") if "failure" in kids else kids["error"]).get("message", "")
                else:
                    result, reason = "passed", ""
                file_ = relative_id(child.get("file") or here or "", root)
                cases.append((file_, child.get("classname", ""), child.get("name", ""), result, reason))
            else:
                walk(child, here)

    walk(tree, "")
    return cases


def js_rows(start, xml_text, source):
    """The rows of one JS test process: its junit cases, plus the rule for a named file that ran no case.
    xml_text is None when the process wrote no junit file. Such a process, or one whose junit does not parse, gives one
    `unrecorded` row per named file (judge counts it as not run); a valid report with no case for a named file gives a skip row."""
    root = start["root"]
    files = [relative_id(name, root) for name in start["files"]]
    cases = None
    if xml_text is not None:
        try:
            cases = junit_cases(xml_text, root)
        except ET.ParseError:
            cases = None
    if cases is None:
        named = files or ["(no file named)"]
        return [{"test_id": "%s::(no junit output)" % name, "result": "unrecorded", "reason": "runner wrote no results", "real_path": False}
                for name in named]
    rows = [{"test_id": "%s::%s > %s" % (file_, classname, name), "result": result, "reason": reason, "real_path": False}
            for file_, classname, name, result, reason in cases]
    seen = {file_ for file_, _, _, _, _ in cases}
    for name in files:
        if name not in seen:
            rows.append({"test_id": "%s::(no test cases)" % name, "result": "skipped", "reason": "no test cases", "real_path": False})
    return rows


def read_js_rows(folder):
    """The JS rows of one job's test-results folder: each js-<pid>.start (written by the wrapper) with its js-<pid>.xml."""
    rows = []
    for start_path in sorted(glob.glob(os.path.join(folder, "js-*.start"))):
        try:
            with open(start_path, encoding="utf-8") as f:
                start = json.load(f)
        except (OSError, ValueError) as err:
            raise Refused(f"{start_path}: start file cannot be read: {err}")
        if (not isinstance(start, dict) or not isinstance(start.get("root"), str)
                or not isinstance(start.get("files"), list) or not all(isinstance(name, str) for name in start["files"])):
            raise Refused(f"{start_path}: start file is not {{root, files}}")
        text = None
        xml_path = start_path[:-len(".start")] + ".xml"
        if os.path.exists(xml_path):
            with open(xml_path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        rows.extend(js_rows(start, text, start_path))
    return rows


def read_job_rows(folder):
    """Every row of one job's test-results folder: the Python rows (py-*.jsonl) and the JS rows (js-*.start with their xml).
    The result is a JobRows: its ended_early lists the Python row files that ended early, as {"file", "pid", "last_test"}."""
    rows, ended_early = [], []
    for path in sorted(glob.glob(os.path.join(folder, "py-*.jsonl"))):
        with open(path, encoding="utf-8") as f:
            file_rows, ended = parse_row_file(f.read(), path)
        rows.extend(file_rows)
        if ended is not None:
            ended_early.append({"file": os.path.basename(path), **ended})
    return JobRows(rows + read_js_rows(folder), ended_early)


def _is_real_path_decorator(dec):
    target = dec.func if isinstance(dec, ast.Call) else dec
    return isinstance(target, ast.Name) and target.id == "real_path"


def real_path_names(source):
    """Qualified names (Class.func) of the test functions in a Python source text that carry @real_path or @real_path().

    Static: the source is parsed, no test runs. A function nested inside another function is not counted. Counts the decorator by its name only; the lint in
    tests/test-ledger/test_real_path_lint.py rejects every other spelling in tests/.
    """
    tree = ast.parse(source)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    names = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                _is_real_path_decorator(dec) for dec in node.decorator_list):
            parts = [node.name]
            nested = False  # a function defined inside a function is a helper, not a test the runner collects
            cur = parents.get(node)
            while cur is not None:
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    nested = True
                if isinstance(cur, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    parts.append(cur.name)
                cur = parents.get(cur)
            if not nested:
                names.append(".".join(reversed(parts)))
    return sorted(names)


def count_real_path(source):
    """How many functions in a Python source text carry @real_path or @real_path(). Static: no test is run."""
    return len(real_path_names(source))


def git_real_path_names(repo, sha):
    """'<file>::<Class.func>' for every @real_path function in tests/**/*.py at a commit. Reads git objects; runs no test."""
    listing = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "-z", "--name-only", sha, "--", "tests"],
                             capture_output=True)
    if listing.returncode != 0:
        raise Refused(f"git ls-tree {sha} failed: {listing.stderr.decode('utf-8', 'replace').strip()}")
    names = []
    for path in listing.stdout.decode("utf-8").split("\0"):
        if not path.endswith(".py"):
            continue
        shown = subprocess.run(["git", "-C", repo, "show", f"{sha}:{path}"], capture_output=True)
        if shown.returncode != 0:
            raise Refused(f"git show {sha}:{path} failed")
        text = shown.stdout.decode("utf-8", "replace")
        try:
            found = real_path_names(text)
        except SyntaxError:
            if "real_path" in text:
                raise Refused(f"{sha}:{path} does not parse, so its real-path marks cannot be counted")
            continue
        names.extend(f"{path}::{name}" for name in found)
    return names


def realpath_check(repo, head, base, approvals, pr):
    """The real-path count at the merge base and at the head. A drop is refused unless a matching accept record exists.

    The removed set is the marked names at base that are not marked at head (multiset, so duplicates count).
    The accept record must name this PR, this head, both counts and the removed-set hash (kind realpath-drop).
    """
    base_names = git_real_path_names(repo, base)
    head_names = git_real_path_names(repo, head)
    base_count, head_count = len(base_names), len(head_names)
    removed = sorted((Counter(base_names) - Counter(head_names)).elements())
    result = {"base": base_count, "head": head_count, "drop": head_count < base_count, "removed": removed,
              "drop_accepted": False, "ask": None}
    if not result["drop"]:
        return result
    removed_hash = hashlib.sha256(json.dumps(removed).encode("utf-8")).hexdigest()
    result["removed_hash"] = removed_hash
    result["drop_accepted"] = any(
        rec.get("kind") == "realpath-drop" and rec.get("choice") == "accept" and rec.get("pr") == pr
        and rec.get("head") == head and rec.get("base_count") == base_count
        and rec.get("head_count") == head_count and rec.get("removed_hash") == removed_hash
        for rec in approvals)
    result["ask"] = (f"real-path tests: {base_count} at the merge base, {head_count} here, "
                     f"removed: {', '.join(removed[:10])}")
    return result


def entry_hash(entry):
    """sha256 of an entry's reason, tests, skip_reason and ends: the hash the approval records name."""
    body = {key: entry.get(key) for key in ("reason", "tests", "skip_reason", "ends")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def main_keys(raw_entries, base_entries):
    """(slug, hash) of each entry that is unchanged from the merge-base list (already on main). Others are in the diff."""
    base = {(e.get("slug"), entry_hash(e)) for e in base_entries if isinstance(e, dict)}
    return {(e.get("slug"), entry_hash(e)) for e in raw_entries if isinstance(e, dict) and (e.get("slug"), entry_hash(e)) in base}


def read_approvals(text, source):
    """Parse the approvals file (JSON lines). Refuses a line that is not a JSON object with a kind."""
    records = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError as err:
            raise Refused(f"{source}: unparseable approval record ({err})")
        if not isinstance(rec, dict) or not isinstance(rec.get("kind"), str):
            raise Refused(f"{source}: approval record is not an object with a kind: {rec!r}")
        records.append(rec)
    return records


def _main_entry_confirmed(slug, entry_hash_value, decision_pr, approvals, merged_on_main):
    """A main entry counts through a reconfirm record (any run), or through its own list-entry record plus list-merged.

    merged_on_main(sha) says whether a list-merged commit is on main at the run's merge base. It is called only for a
    list-merged record that matches, and a False answer means the entry is not confirmed.
    """
    if any(r.get("kind") == "reconfirm" and r.get("slug") == slug and r.get("entry_hash") == entry_hash_value
           and r.get("choice") == "approve" for r in approvals):
        return True
    for rec in approvals:
        if (rec.get("kind") == "list-entry" and rec.get("pr") == decision_pr and rec.get("slug") == slug
                and rec.get("entry_hash") == entry_hash_value and rec.get("choice") == "approve"):
            if any(m.get("kind") == "list-merged" and m.get("pr") == decision_pr and m.get("head") == rec.get("head")
                   and isinstance(m.get("merge_commit"), str) and m.get("merge_commit")
                   and merged_on_main(m["merge_commit"]) for m in approvals):
                return True
    return False


def confirm_entries(raw_entries, approvals, pr, head, run_id, mains, today, merged_on_main):
    """Which valid entries count for this run, and the questions merge-gate must put to the owner.

    Returns (kept, asks, unconfirmed). kept are raw entries (pass them to judge with earlier_ok=mains).
    An entry in the diff (not in mains) counts only through a list-entry record for this PR, this run's head and run_id,
    its slug and its hash. It is always in asks, whether or not a record exists. A main entry counts through a reconfirm
    record, or through its list-entry record plus a list-merged record for the PR its decision names, whose merge_commit
    merged_on_main(sha) must confirm is on main. An unconfirmed main entry is in asks as "reconfirm". Nothing here writes
    a record and nothing here runs git: the caller supplies merged_on_main.
    """
    valid, _invalid = check_entries(raw_entries, pr, today, mains)
    kept, asks, unconfirmed = [], [], []
    for entry in valid:
        raw = entry["raw"]
        slug, digest = entry["slug"], entry_hash(raw)
        ask = {"slug": slug, "reason": entry["reason"], "ends": entry["ends"], "tests": entry["tests"]}
        if (slug, digest) in mains:
            decision_pr = int(DECISION.match(raw["decision"]).group(1))
            if _main_entry_confirmed(slug, digest, decision_pr, approvals, merged_on_main):
                kept.append(raw)
                continue
            ask["kind"] = "reconfirm"
            asks.append(ask)
            unconfirmed.append({"slug": slug, "why": "approval record missing; run merge-gate to reconfirm"})
            continue
        ask["kind"] = "list-entry"
        asks.append(ask)
        if run_id and head and any(r.get("kind") == "list-entry" and r.get("pr") == pr and r.get("head") == head
                                   and r.get("run") == run_id and r.get("slug") == slug
                                   and r.get("entry_hash") == digest and r.get("choice") == "approve"
                                   for r in approvals):
            kept.append(raw)
        else:
            unconfirmed.append({"slug": slug, "why": "no approval record for this PR and run; merge-gate must ask"})
    return kept, asks, unconfirmed


def is_missing(job):
    """A job whose node gave no result: any state that is present and not `done` (timeout, not_scheduled, unavailable).

    A job with no state (an older run file) is not missing, so its rows are read as before.
    """
    state = job.get("state")
    return state is not None and state != "done"


def silent_suites(run_list, node_rows):
    """Suites on the run list that recorded no rows on any finished node (a full run only).

    A row's test_id starts with its file's path relative to the repo root, so a suite is silent when no row's path is
    under it. run_list is the suite folders the runner ran; the runner takes them from scripts/check-ci-coverage.py's
    runner_specs, the same parser the coverage check uses.
    """
    paths = {row["test_id"].split("::", 1)[0] for rows in node_rows.values() for row in rows}
    silent = []
    for suite in run_list:
        # The run file stores each suite as [folder, pattern] (runner.run_list_for); the folder alone is named.
        name = suite[0] if isinstance(suite, (list, tuple)) else suite
        folder = name.rstrip("/")
        if not any(p == folder or p.startswith(folder + "/") for p in paths):
            silent.append(name)
    return silent


def check_entries(raw_entries, pr, today, earlier_ok=frozenset()):
    """Split the list into (valid, invalid). valid entries are dicts with compiled skip_re and the raw table as "raw"; invalid
    ones name why. A slug used by an earlier entry is invalid, whether or not that earlier entry is valid.

    earlier_ok holds (slug, hash) of entries already on main: their decision may name an earlier PR, not this one.
    """
    valid, invalid, seen = [], [], set()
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
        if slug in seen:
            bad("duplicate slug: an earlier entry in the list has it")
            continue
        seen.add(slug)
        decision = entry.get("decision")
        match = DECISION.match(decision) if isinstance(decision, str) else None
        if not match:
            bad("decision missing or not merge-gate:dotfiles#<PR>/<slug>")
            continue
        if (slug, entry_hash(entry)) not in earlier_ok and (pr is None or int(match.group(1)) != pr):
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
        valid.append({"slug": slug, "reason": entry["reason"], "tests": tests, "ends": ends, "skip_re": skip_re, "raw": entry})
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


def judge(run, node_rows, raw_entries, today, earlier_ok=frozenset(), silent=None):
    """Judge one run. node_rows maps each finished node to its parsed rows. Returns the judgement dict.

    Refuses (raises Refused) when no finished node returned any rows. earlier_ok: see check_entries.
    judge does not read approval records; gate passes it only the entries confirm_entries kept.
    silent: the silent suites (silent_suites), or None when the run has no run list to check them against.
    """
    pr = run.get("pr")
    by_test = {}
    for node, rows in node_rows.items():
        for row in rows:
            by_test.setdefault(row["test_id"], []).append((node, row["result"], row.get("reason", "")))
    if not any(node_rows.values()):
        raise Refused("no finished node returned any rows")
    valid, invalid = check_entries(raw_entries, pr, today, earlier_ok)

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

    # A row file that ended early fails the run on its own: no other node's pass and no list entry can turn it into a pass.
    ended = [dict(info, node=node) for node, rows in node_rows.items() for info in getattr(rows, "ended_early", [])]
    timed_out = [job for job in run.get("jobs", []) if is_missing(job)]
    job_exit = ",".join(
        f"{job.get('node')}:{job.get('state') if is_missing(job) else job.get('exit')}"
        for job in run.get("jobs", [])
    )
    silent_count = "unchecked" if silent is None else len(silent)
    commit_line = (
        f"test-ledger: run_id={run.get('run_id', 'unknown')} commit={run.get('commit')} suites={run.get('suites')} nodes={len(node_rows)} "
        f"nodes_missing={len(timed_out)} ran={ran} failed={len(failed)} "
        f"skipped={len(skipped)} skipped_approved={len(approved)} not_run_anywhere={len(not_run)} "
        f"silent_suites={silent_count} list_size={len(valid)} job_exit={job_exit} "
        f"wall_s={run.get('wall_s', 'unknown')} ended_early={len(ended)}"
    )
    return {
        "commit": run.get("commit"),
        "pr": pr,
        "pass": not not_run and not failed and not invalid and not ended,
        "not_run": not_run,
        "invalid_entries": invalid,
        "skipped_approved": approved,
        "failed_tests": failed,
        "ended_early": ended,
        "counts": {
            "ran": ran, "failed": len(failed), "skipped": len(skipped),
            "skipped_approved": len(approved), "not_run_anywhere": len(not_run), "list_size": len(valid),
            "ended_early": len(ended),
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
        verdict = "failed on some node and passed on none: fails the gate, and no list entry covers it"
    else:
        slug = covering_slug(test_id, [(r["node"], r["result"], r["reason"]) for r in rows], valid)
        verdict = (f"skipped on every node, covered by {slug}" if slug else
                   "not run: skipped or unrecorded on every node and no valid entry covers it")
    return {"test_id": test_id, "verdict": verdict, "rows": rows, "entries": checks}

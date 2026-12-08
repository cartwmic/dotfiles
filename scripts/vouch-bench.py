#!/usr/bin/env python3
"""vouch-bench.py: profile the `vouch` workflow and measure its exit gate (dotfiles#1324, Phase 4 step 1.1a).

    vouch-bench.py profile PROJECTS_DIR [--outs DIR ...]   where reader time goes (read-only; starts no run)
    vouch-bench.py stage CORPUS.json --root DIR [--batch B]  copy each document into its own fresh directory
    vouch-bench.py run BATCH --root DIR [--shadow] [--reader-effort E] [--no-second-read]   start one `vouch` workflow per staged document, 3 at a time, and wait
    vouch-bench.py shadow-stage BATCH --root DIR             stage the final bytes of each fast-passed document as batch BATCH-shadow
    vouch-bench.py report BATCH [--shadow] [--root DIR]        the gate: pass rate within 2 rounds and median runtime, joined to vouch.jsonl

Corpus: a JSON list of {"name", "source", "project", "instructions", "contextPaths"}; `source` must be the writer's first-submission bytes
(a run's `outDir/r1/<file>`), never a version that already passed. `project` must be a T3 project ID, not a name or a path ("chezmoi" and "dotfiles" both
failed with "Project ... was not found" and paused the run at its first reader). `t3 project` has no `list`; read the ID from `t3 thread list --json --project <id or a path inside the project>`
(each thread carries `projectId`) or from the `Bar:` line of a brief. The dotfiles project's ID is 730d83a2-1058-4a12-a481-611a938243bc: `t3 thread list --json --project 730d83a2-1058-4a12-a481-611a938243bc`
printed threads each holding `"projectId": "730d83a2-1058-4a12-a481-611a938243bc"`. A fresh directory per document means an earlier `.vouch` record cannot
decide a result. `run` starts `t3 workflow start vouch` with level sign-off, maxRounds 2 and fast true, so "passes within 2 rounds" is the
runtime's own stop condition. `--reader-effort low|medium|high|xhigh` sets the effort of the fast readers for the batch (the workflow's `readerEffort`; refused with `--shadow`,
whose runs keep the seat's own effort) and is logged as `reader_effort`. `--no-second-read` starts the batch with the workflow's `secondRead: false` (the way back to recording a repair with no second read; refused with `--shadow`, which never repairs) and `second_read` is logged on the batch row. A run that T3 reports `paused` because an agent hit its 20-minute limit (a failed step saying "it was not done after 20m") has finished and will not resume: `run` frees its slot, cancels it,
records it in vouch-bench-paused.jsonl (next to the logs; VOUCH_BENCH_PAUSED moves it), and `report` counts it as NOT passed with its elapsed time. A run paused for any other reason (a wrong project ID: "Project X was not found.")
is a setup fault, not a slow run: `run` frees the slot, leaves the run open to inspect, reports it as `paused-setup: <why>`, exits 1, and `report` does not count it. `shadow-stage` (after a batch) copies the FINAL bytes of each fast-passed document into batch BATCH-shadow, and `run BATCH-shadow --shadow`
runs them with fast false and maxRounds 1 (named vouch-bench-BATCH-sNN): three full readers on the exact bytes that passed. `shadow_not_passed_rate` is the share of fast passes that the shadow run does not pass. It is an UPPER BOUND on escapes, not the escape rate: the shadow readers use the original
prompts (no drift rule) and read hours after the document's snapshot, so a drift finding fails them too. `report --shadow` lists each shadow run's reports so a real escape (a wrong count,
verdict or fact) can be told from drift by reading them.

The gate (the Owner Intent): at least 90% of runs pass within 2 rounds and the median runtime is under 15 minutes, over at least 10 runs;
fewer than 10 runs is "unproven". A pass counts only when it joins a vouch.jsonl `verify` row (outcome pass, exit 0, same file name and fp) made inside
that run's own start to end window, so an old pass of the same bytes cannot count. Median runtime is over every run, failures included.
Logs it reads: ${XDG_STATE_HOME:-~/.local/state}/agent-ops/workflows.jsonl and vouch.jsonl (WORKFLOWS_LOG and VOUCH_LOG move them). T3_BIN names `t3`.
Log it writes: one JSON line per invocation to ${XDG_STATE_HOME:-~/.local/state}/agent-ops/vouch-bench.jsonl (VOUCH_BENCH_LOG moves it): utc, cmd, batch,
outcome (ok, failed, error or usage), exit, duration_ms and the command's counts (the gate verdict for `report`). An unwritable log never changes the result.
"""
import argparse
import datetime
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time

GATE_RATE = 0.9
GATE_MEDIAN_MS = 15 * 60 * 1000
GATE_MIN_RUNS = 10
WINDOW_SLACK_S = 2.0
TERMINAL = {"completed", "succeeded", "success", "failed", "cancelled", "canceled", "stopped", "error", "errored"}
FINISHED_NO_END = {"paused"}  # an agent hit its 20-minute limit: the run writes no end row and does not resume. It is finished, and it did not pass.
READER_EFFORTS = ("low", "medium", "high", "xhigh")


def state_dir():
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "agent-ops")


def workflows_log():
    return os.environ.get("WORKFLOWS_LOG") or os.path.join(state_dir(), "workflows.jsonl")


def vouch_log():
    return os.environ.get("VOUCH_LOG") or os.path.join(state_dir(), "vouch.jsonl")


def paused_log():
    return os.environ.get("VOUCH_BENCH_PAUSED") or os.path.join(state_dir(), "vouch-bench-paused.jsonl")


def bench_log():
    return os.environ.get("VOUCH_BENCH_LOG") or os.path.join(state_dir(), "vouch-bench.jsonl")


LOG_EXTRA = {}  # what the running command adds to its log line: counts, the gate verdict


def append_bench_log(cmd, batch, outcome, code, started, reason=None):
    """One JSON line per invocation, so a run of the bench can be replayed and counted after the terminal closes. Never fatal."""
    row = {"utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "cmd": cmd, "batch": batch, "outcome": outcome,
           "exit": code, "duration_ms": int((time.time() - started) * 1000), **LOG_EXTRA}
    if reason:
        row["reason"] = reason[:300]
    try:
        os.makedirs(os.path.dirname(bench_log()), exist_ok=True)
        with open(bench_log(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


def read_jsonl(path):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


def parse_utc(text):
    """Epoch seconds of an ISO-8601 UTC stamp, with or without fractional seconds."""
    dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)).timestamp()


def median(values):
    return statistics.median(values) if values else None


# ---- profile ----------------------------------------------------------------------------------------------------------------------


def first_token(command):
    """The command a shell line runs: the first word, with `cd X &&` and env assignments skipped."""
    for part in re.split(r"&&|;|\|\|", command or ""):
        words = part.split()
        while words and (re.fullmatch(r"\w+=\S*", words[0]) or words[0] == "cd"):
            words = words[2:] if words[0] == "cd" else words[1:]
        if words:
            return os.path.basename(words[0])
    return ""


def message_text(row):
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def is_reader_session(rows):
    first = next((r for r in rows if r.get("type") == "user"), None)
    text = message_text(first) if first else ""
    return text.startswith("Seat: Builder (small)") and "You are a fresh vouch reader" in text


def first_user_row(path, limit=200):
    """The first `user` row of a transcript, read from its top only: a transcript is never read whole just to find out what it is."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        for _, line in zip(range(limit), fh):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "user":
                return row
    return None


def analyze_session(rows):
    """Seconds of tool wait (a tool call to its result) against the rest (model turns and gaps), and the commands run."""
    stamps = [parse_utc(r["timestamp"]) for r in rows if r.get("timestamp") and r.get("type") in ("user", "assistant")]
    if len(stamps) < 2:
        return None
    started = {}
    wait = 0.0
    commands = {}
    calls = 0
    for r in rows:
        content = (r.get("message") or {}).get("content")
        if not isinstance(content, list) or not r.get("timestamp"):
            continue
        for block in content:
            if block.get("type") == "tool_use":
                started[block.get("id")] = parse_utc(r["timestamp"])
                calls += 1
                if block.get("name") == "Bash":
                    token = first_token((block.get("input") or {}).get("command", ""))
                    commands[token] = commands.get(token, 0) + 1
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in started:
                wait += max(0.0, parse_utc(r["timestamp"]) - started[block["tool_use_id"]])
    wall = max(stamps) - min(stamps)
    return {"wall_s": wall, "tool_wait_s": wait, "model_gap_s": max(0.0, wall - wait), "tool_calls": calls, "commands": commands}


BUCKETS = (
    ("drift", re.compile(r"snapshot|out of date|mtime|has since|now open|now merged|moved after|drift", re.I)),
    ("pre-existing", re.compile(r"has no step|does not exist|never (was|existed)|round 1'?s? (copy|file|text)|is not done|still waiting|already wrong|not in the source|no such", re.I)),
    ("nit", re.compile(r"typo|wording|phrasing|style|formatting|capitali[sz]", re.I)),
)


def bucket(item):
    """A keyword guess at what a round-2+ repair item is: drift, an error round 1 missed, or a nit; anything else is "unclassified" (a defect in the repaired text, or a round-1 miss the words do not show). Spot-check by hand."""
    for name, pattern in BUCKETS:
        if pattern.search(item):
            return name
    return "unclassified"


def repair_items(markdown):
    """Each numbered item of the `## Repairs` section, with its continuation lines, up to the next heading (notes after it are not repairs)."""
    section = re.split(r"^(?:#+\s*)?Repairs\s*:?\s*$", markdown, maxsplit=1, flags=re.I | re.M)
    if len(section) < 2:
        return []
    body = re.split(r"^#+\s", section[1], maxsplit=1, flags=re.M)[0]
    items = []
    for line in body.splitlines():
        if re.match(r"^\d+[.)]\s+", line):
            items.append(line)
        elif items and line.strip():
            items[-1] += "\n" + line
    return [i.strip() for i in items]


def cmd_profile(args):
    sessions = []
    for dirpath, _dirs, files in os.walk(args.projects_dir):
        for name in files:
            if name.endswith(".jsonl"):
                full = os.path.join(dirpath, name)
                head = first_user_row(full)  # most transcripts are not readers: look at the top of each before parsing any whole
                if not head or not is_reader_session([head]):
                    continue
                rows = read_jsonl(full)
                if is_reader_session(rows):
                    found = analyze_session(rows)
                    if found:
                        sessions.append(found)
    commands = {}
    for s in sessions:
        for token, n in s["commands"].items():
            commands[token] = commands.get(token, 0) + n
    total_wall = sum(s["wall_s"] for s in sessions)
    summary = {
        "reader_sessions": len(sessions),
        "median_wall_s": median([s["wall_s"] for s in sessions]),
        "median_tool_wait_s": median([s["tool_wait_s"] for s in sessions]),
        "median_model_gap_s": median([s["model_gap_s"] for s in sessions]),
        "tool_wait_share": (sum(s["tool_wait_s"] for s in sessions) / total_wall) if total_wall else None,
        "median_tool_calls": median([s["tool_calls"] for s in sessions]),
        "commands": dict(sorted(commands.items(), key=lambda kv: -kv[1])[:12]),
        "round2_plus_repair_buckets": {},
    }
    counts = {}
    for out in args.outs or []:
        for dirpath, _dirs, files in os.walk(out):
            m = re.search(r"[\\/]r(\d+)[\\/]checks$", dirpath)
            if m and int(m.group(1)) >= 2:
                for name in files:
                    with open(os.path.join(dirpath, name), encoding="utf-8", errors="replace") as fh:
                        for item in repair_items(fh.read()):
                            counts[bucket(item)] = counts.get(bucket(item), 0) + 1
    summary["round2_plus_repair_buckets"] = counts
    LOG_EXTRA.update({"reader_sessions": len(sessions)})
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


# ---- stage and run ----------------------------------------------------------------------------------------------------------------


def batch_dir(root, batch):
    return os.path.join(root, batch)


def stage_documents(corpus, root, batch):
    """Copy each document into root/batch/NN/<base>; returns the manifest rows."""
    manifest = []
    os.makedirs(batch_dir(root, batch), exist_ok=True)  # a corpus with no usable document still gets an (empty) manifest
    for i, doc in enumerate(corpus, start=1):
        slot = os.path.join(batch_dir(root, batch), "%02d" % i)
        shutil.rmtree(slot, ignore_errors=True)
        os.makedirs(slot)
        base = os.path.basename(doc["source"])
        target = os.path.join(slot, base)
        shutil.copyfile(doc["source"], target)
        manifest.append({**doc, "n": i, "file": target, "base": base, "run": "vouch-bench-%s-%02d" % (batch, i)})
    with open(os.path.join(batch_dir(root, batch), "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1)
    return manifest


def cmd_stage(args):
    with open(args.corpus, encoding="utf-8") as fh:
        corpus = json.load(fh)
    batch = args.batch or time.strftime("%Y%m%d%H%M%S")
    missing = [d["source"] for d in corpus if not os.path.isfile(d.get("source", ""))]
    kept = [d for d in corpus if os.path.isfile(d.get("source", ""))]
    manifest = stage_documents(kept, args.root, batch)
    LOG_EXTRA.update({"batch": batch, "staged": len(manifest), "dropped_no_source": len(missing)})
    print(json.dumps({"batch": batch, "staged": len(manifest), "dropped_no_source": missing}))
    return 0


def stage_shadow(manifest, passed_runs, root, batch):
    """Copy the final bytes (the staged file, repaired in place) of each fast-passed document into batch BATCH-shadow, named vouch-bench-BATCH-sNN."""
    shadow = []
    os.makedirs(batch_dir(root, batch + "-shadow"), exist_ok=True)  # no passes means an empty manifest, not a crash
    for doc in manifest:
        if doc["run"] not in passed_runs:
            continue
        slot = os.path.join(batch_dir(root, batch + "-shadow"), "%02d" % doc["n"])
        shutil.rmtree(slot, ignore_errors=True)
        os.makedirs(slot)
        target = os.path.join(slot, doc["base"])
        shutil.copyfile(doc["file"], target)
        shadow.append({**doc, "file": target, "run": "vouch-bench-%s-s%02d" % (batch, doc["n"])})
    with open(os.path.join(batch_dir(root, batch + "-shadow"), "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(shadow, fh, indent=1)
    return shadow


def cmd_shadow_stage(args):
    with open(os.path.join(batch_dir(args.root, args.batch), "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    rows = run_rows(read_jsonl(workflows_log()), r"vouch-bench-%s-\d+" % re.escape(args.batch))
    verify_rows = read_jsonl(vouch_log())
    passed = {r["run"] for r in rows if joined_pass(r, verify_rows) and r.get("rounds", 99) <= 2}
    shadow = stage_shadow(manifest, passed, args.root, args.batch)
    LOG_EXTRA.update({"staged": len(shadow)})
    print(json.dumps({"batch": args.batch + "-shadow", "staged": len(shadow)}))
    return 0


def start_payload(doc, fast, max_rounds, reader_effort=None, second_read=True):
    payload = {
        "name": doc["run"], "file": doc["file"], "writer": "bench-writer", "project": doc["project"], "bar": "shared", "level": "sign-off",
        "maxRounds": max_rounds, "outDir": os.path.join(os.path.dirname(doc["file"]), "vouch-out"),
        "contextPaths": doc.get("contextPaths", ""), "instructions": doc.get("instructions", ""), "fast": fast,
    }
    if reader_effort:
        payload["readerEffort"] = reader_effort
    if not second_read:
        payload["secondRead"] = False
    return payload


def extract_run_id(obj):
    if isinstance(obj, dict):
        for key in ("runId", "run_id", "id"):
            if isinstance(obj.get(key), str):
                return obj[key]
        for value in obj.values():
            found = extract_run_id(value)
            if found:
                return found
    return None


def run_status(obj):
    if isinstance(obj, dict):
        for key in ("status", "state"):
            if isinstance(obj.get(key), str):
                return obj[key].lower()
        for value in obj.values():
            found = run_status(value)
            if found:
                return found
    return None


def failed_step_details(shown):
    """The `detail` of every failed step in `t3 workflow show --json` output (a step says why it failed there, e.g. "Project dotfiles was not found.")."""
    steps = shown.get("steps") if isinstance(shown, dict) else None
    return [str(s.get("detail")) for s in steps or [] if isinstance(s, dict) and s.get("status") == "failed" and s.get("detail")]


def is_agent_timeout(details):
    """T3's words when an agent hit its `timeout`: "the agent's turn was stopped: it was not done after 20m". Anything else that pauses a run is a setup fault, not a slow run."""
    return bool(details) and all(re.search(r"not done after \d+\s*m", d) for d in details)


def has_end_row(run_name):
    return any(r.get("workflow") == "vouch" and r.get("run") == run_name and r.get("stage") == "end" for r in read_jsonl(workflows_log()))


def record_paused(batch, run, elapsed_ms):
    """A paused run has no end row; this row is how `report` counts it. Never fatal."""
    row = {"utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "batch": batch, "run": run, "elapsed_ms": int(elapsed_ms)}
    try:
        os.makedirs(os.path.dirname(paused_log()), exist_ok=True)
        with open(paused_log(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


def cmd_run(args):
    t3 = os.environ.get("T3_BIN", "t3")
    manifest_path = os.path.join(batch_dir(args.root, args.batch), "manifest.json")
    with open(manifest_path, encoding="utf-8") as fh:
        docs = json.load(fh)
    fast, max_rounds = (False, 1) if args.shadow else (True, 2)
    reader_effort = None if args.shadow else args.reader_effort
    second_read = not args.no_second_read
    active = []  # (doc, runId, started)
    queue = list(docs)
    deadline = time.time() + args.timeout
    results = {}
    while (queue or active) and time.time() < deadline:
        while queue and len(active) < 3:
            doc = queue.pop(0)
            started = subprocess.run([t3, "workflow", "start", "vouch", "--key", doc["run"], "--json", "--input", json.dumps(start_payload(doc, fast, max_rounds, reader_effort, second_read))],
                                     capture_output=True, text=True)
            try:
                run_id = extract_run_id(json.loads(started.stdout))
            except ValueError:
                run_id = None
            if started.returncode != 0 or not run_id:
                results[doc["run"]] = "start-failed: %s" % (started.stderr or started.stdout)[:200]
                continue
            active.append((doc, run_id, time.time()))
        still = []
        for doc, run_id, began in active:
            shown = subprocess.run([t3, "workflow", "show", "--json", run_id], capture_output=True, text=True)
            try:
                shown_obj = json.loads(shown.stdout)
            except ValueError:
                shown_obj = None
            status = run_status(shown_obj)
            if has_end_row(doc["run"]) or status in TERMINAL:
                results[doc["run"]] = status or "ended"
            elif status in FINISHED_NO_END:
                details = failed_step_details(shown_obj)
                if is_agent_timeout(details):
                    # a slow run: finished, not passed. Free the slot, count it in `report`, and do not leave the paused run open in T3
                    results[doc["run"]] = status
                    record_paused(args.batch, doc["run"], (time.time() - began) * 1000)
                    subprocess.run([t3, "workflow", "cancel", run_id], capture_output=True, text=True)
                else:
                    # a setup fault (a wrong project id, a missing seat file): not a result and not a failure of the workflow. Free the slot, leave the run open to inspect, exit 1
                    results[doc["run"]] = "paused-setup: %s" % ("; ".join(details) or "no failed step named")[:200]
            else:
                still.append((doc, run_id, began))
        active = still
        if queue or active:
            time.sleep(args.poll)
    for doc, _, _ in active:
        results[doc["run"]] = "timeout"
    LOG_EXTRA.update({"reader_effort": reader_effort, "second_read": None if args.shadow else second_read, "paused": sum(1 for v in results.values() if v in FINISHED_NO_END), "runs": len(results), "not_finished": sum(1 for v in results.values() if v.startswith(("start-failed", "timeout", "paused-setup")))})
    print(json.dumps(results, indent=1))
    return 0 if all(not v.startswith(("start-failed", "timeout", "paused-setup")) for v in results.values()) else 1


# ---- report -------------------------------------------------------------------------------------------------------------------------


def run_rows(workflow_rows, pattern):
    """The `end` row of every vouch run whose name matches, with its start to end window in epoch seconds."""
    found = []
    for r in workflow_rows:
        if r.get("workflow") == "vouch" and r.get("stage") == "end" and re.fullmatch(pattern, r.get("run", "")):
            end = parse_utc(r["utc"])
            found.append({**r, "window": (end - r.get("duration_ms", 0) / 1000.0 - WINDOW_SLACK_S, end + WINDOW_SLACK_S)})
    return found


def paused_rows(batch, workflow_rows, pattern):
    """A run `run` saw paused and that wrote no end row, as a row that did not pass: its elapsed time counts toward the median. The last record of a run wins."""
    ended = {r.get("run") for r in workflow_rows if r.get("workflow") == "vouch" and r.get("stage") == "end"}
    latest = {}
    for r in read_jsonl(paused_log()):
        # `run BATCH-shadow --shadow` records its pauses under "BATCH-shadow", while `report BATCH --shadow` asks for "BATCH": accept both
        if r.get("batch") in (batch, batch + "-shadow") and re.fullmatch(pattern, r.get("run", "")):
            latest[r["run"]] = r
    return [{"run": run, "stage": "end", "outcome": "paused", "passed": False, "rounds": 99, "duration_ms": r.get("elapsed_ms", 0)} for run, r in latest.items() if run not in ended]


def joined_pass(end_row, verify_rows):
    """A pass counts only when the workflow says passed AND a vouch.jsonl verify row (pass, exit 0, same name and fp) lies inside the run's window."""
    if not end_row.get("passed") or end_row.get("outcome") != "passed" or not end_row.get("fp"):
        return False
    lo, hi = end_row["window"]
    return any(
        v.get("action") == "verify" and v.get("outcome") == "pass" and v.get("exit") == 0 and v.get("fp") == end_row["fp"]
        and v.get("name") == end_row.get("file") and lo <= parse_utc(v["utc"]) <= hi
        for v in verify_rows
    )


def gate(rows, verify_rows):
    n = len(rows)
    passes = sum(1 for r in rows if joined_pass(r, verify_rows) and r.get("rounds", 99) <= 2)
    med = median([r.get("duration_ms", 0) for r in rows])
    rate = passes / n if n else 0.0
    if n < GATE_MIN_RUNS:
        verdict = "unproven"
    else:
        verdict = "pass" if rate >= GATE_RATE and med is not None and med < GATE_MEDIAN_MS else "fail"
    return {"runs": n, "passed_within_2_rounds": passes, "pass_rate": rate, "median_ms": med, "gate": verdict}


def cmd_report(args):
    workflow_rows = read_jsonl(workflows_log())
    verify_rows = read_jsonl(vouch_log())
    main = run_rows(workflow_rows, r"vouch-bench-%s-\d+" % re.escape(args.batch)) + paused_rows(args.batch, workflow_rows, r"vouch-bench-%s-\d+" % re.escape(args.batch))
    summary = gate(main, verify_rows)
    if args.shadow:
        shadow = run_rows(workflow_rows, r"vouch-bench-%s-s\d+" % re.escape(args.batch)) + paused_rows(args.batch, workflow_rows, r"vouch-bench-%s-s\d+" % re.escape(args.batch))
        fast_passed = [r for r in main if joined_pass(r, verify_rows) and r.get("rounds", 99) <= 2]
        shadow_passed = {"vouch-bench-%s-%s" % (args.batch, r["run"].rsplit("-s", 1)[1]) for r in shadow if joined_pass(r, verify_rows)}
        not_passed = [r for r in fast_passed if r["run"] not in shadow_passed]
        summary["shadow_runs"] = len(shadow)
        summary["shadow_not_passed_rate"] = (len(not_passed) / len(fast_passed)) if fast_passed else None
        summary["shadow_not_passed_over_20_percent"] = bool(fast_passed) and len(not_passed) / len(fast_passed) > 0.2
        if args.root:  # the reports of each shadow run that did not pass, to read for a real escape
            summary["shadow_reports_to_read"] = sorted(
                os.path.join(batch_dir(args.root, args.batch + "-shadow"), r["run"].rsplit("-s", 1)[1], "vouch-out", "r1", "checks") for r in shadow if not joined_pass(r, verify_rows)
            )
    LOG_EXTRA.update({k: summary[k] for k in ("runs", "passed_within_2_rounds", "pass_rate", "median_ms", "gate")})
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0 if summary["gate"] == "pass" else 1


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("profile")
    p.add_argument("projects_dir")
    p.add_argument("--outs", nargs="*")
    p = sub.add_parser("stage")
    p.add_argument("corpus")
    p.add_argument("--root", required=True)
    p.add_argument("--batch")
    p = sub.add_parser("run")
    p.add_argument("batch")
    p.add_argument("--root", required=True)
    p.add_argument("--shadow", action="store_true")
    p.add_argument("--reader-effort", choices=READER_EFFORTS, help="effort of the fast readers for this batch (the workflow's readerEffort); not with --shadow")
    p.add_argument("--no-second-read", action="store_true", help="start the runs with the workflow's secondRead: false (no second read of a repair); not with --shadow")
    p.add_argument("--poll", type=float, default=30.0)
    p.add_argument("--timeout", type=float, default=4 * 3600)
    p = sub.add_parser("shadow-stage")
    p.add_argument("batch")
    p.add_argument("--root", required=True)
    p = sub.add_parser("report")
    p.add_argument("batch")
    p.add_argument("--shadow", action="store_true")
    p.add_argument("--root")
    started = time.time()
    LOG_EXTRA.clear()
    try:
        args = parser.parse_args(argv)
        if args.cmd == "run" and args.shadow and args.reader_effort:
            parser.error("--reader-effort cannot be used with --shadow: shadow runs keep the seat's own effort")
        if args.cmd == "run" and args.shadow and args.no_second_read:
            parser.error("--no-second-read cannot be used with --shadow: shadow runs never repair")
    except SystemExit as exc:  # a usage error or --help: argparse exits; the attempt is still on record
        code = exc.code if isinstance(exc.code, int) else 2
        append_bench_log(next((a for a in argv if not a.startswith("-")), ""), None, "ok" if code == 0 else "usage", code, started)
        raise
    batch = getattr(args, "batch", None)
    try:
        code = {"profile": cmd_profile, "stage": cmd_stage, "run": cmd_run, "shadow-stage": cmd_shadow_stage, "report": cmd_report}[args.cmd](args)
    except Exception as exc:
        append_bench_log(args.cmd, batch, "error", 1, started, "%s: %s" % (type(exc).__name__, exc))
        raise
    append_bench_log(args.cmd, batch, "ok" if code == 0 else "failed", code, started)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

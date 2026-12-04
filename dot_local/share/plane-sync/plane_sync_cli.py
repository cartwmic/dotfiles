"""plane_sync_cli: the commands of plane-sync, the `all` run, `check`, exit codes and the run log lines.

  plane-sync github    [--probe] [--dry-run] [--project GH]
  plane-sync ticktick  [--probe] [--dry-run] [--project TT]
  plane-sync knowledge [--dry-run] [--source DIR] [--project AGENT]
  plane-sync check     [--json] [--sources github,ticktick]       never writes
  plane-sync all       [--scheduled] [--dry-run] [--sources github,ticktick,knowledge]

Exit codes: 0 ok (a budget stop with progress too), 1 failed or drift, 2 usage or refused, 3 cannot prove (check only).
Outcomes and streaks: see plane_sync_runlog. One deadline covers a whole `all` run: sources stop at SYNC_BUDGET_S (a later source that starts with no budget left is
`skipped-budget`), `check` has until RUN_DEADLINE_S, both under the service's TimeoutStartSec=840; SIGTERM writes one `failed` line with error_class `timeout`.
`all` outcome precedence: failed > partial-fetch > budget-stop > ok; it exits 1 for failed and partial-fetch, 0 otherwise.
A budget stop with work left and zero writes is `failed` (no-progress, or rate-limited when Plane throttled).
Run log line fields: ts, run_id, command, scheduled, dry_run, probe, outcome, duration_ms, deadline_s, counts{}, drift{}, consecutive_failures, error_class,
origin_main_sha, fetch_failed, and for `all` parts{name: {outcome, error_class, consecutive_failures, counts, ...}}. Counts, ids and error classes only: no title, body, token or email.
Environment (the tests use these): PLANE_SYNC_LOG, PLANE_SYNC_LOCK, PLANE_SYNC_APPROVALS, STEWARD_HOSTNAME, PLANE_SYNC_BUDGET_S, PLANE_SYNC_RUN_DEADLINE_S,
PLANE_SYNC_KNOWLEDGE_EVERY_HOURS, PLANE_SYNC_SOURCE_DIR, plus the ones in plane_sync_plane, plane_sync_github, plane_sync_ticktick and plane_sync_knowledge.
"""
import argparse
import json
import os
import signal
import sys
import time
import uuid
from datetime import datetime, timezone

import plane_sync_gate as gate
import plane_sync_knowledge as knowledge
import plane_sync_runlog as runlog
from plane_sync_engine import COUNTERS, DRIFT_CLASSES, Classes, Incomplete, blank_counts, build_plan, classify, execute
from plane_sync_github import GitHub, GhError, probe as github_probe
from plane_sync_model import hash16
from plane_sync_plane import Budget, BudgetStop, Clock, Failure, Plane, Project
from plane_sync_ticktick import NotConfigured, TickTick, probe as ticktick_probe

ALL_SOURCES = ("github", "ticktick", "knowledge")
CHECK_SOURCES = ("github", "ticktick")
SYNC_BUDGET_S = 600
RUN_DEADLINE_S = 780
KNOWLEDGE_EVERY_HOURS = 6
FAIL_OUTCOMES = ("failed", "partial-fetch")
CLOCK = Clock()   # the tests put a fake clock here


class Usage(Exception):
    pass


class Terminated(BaseException):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage(message)


def parser():
    top = Parser(prog="plane-sync", description="Deterministic, read-only-upstream mirror of GitHub issues, TickTick tasks and knowledge docs into the personal Plane. No model call.")
    sub = top.add_subparsers(dest="command", required=True, parser_class=Parser)
    for name, project in (("github", "GH"), ("ticktick", "TT")):
        p = sub.add_parser(name)
        p.add_argument("--probe", action="store_true", help="read-only capability report; writes nothing")
        p.add_argument("--dry-run", action="store_true", help="plan and print, write nothing to Plane")
        p.add_argument("--project", default=project)
    p = sub.add_parser("knowledge")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--source", default=None, help="a clone whose origin/main holds the docs")
    p.add_argument("--project", default=knowledge.PROJECT)
    p = sub.add_parser("check")
    p.add_argument("--json", action="store_true")
    p.add_argument("--sources", default=",".join(CHECK_SOURCES))
    p = sub.add_parser("all")
    p.add_argument("--scheduled", action="store_true", help="the timer: honour the approval row (enabled, hosts) and the knowledge cadence")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--sources", default=",".join(ALL_SOURCES))
    return top


def parse_sources(text, allowed):
    names = [s.strip() for s in text.split(",")]
    if not text.strip() or any(n not in allowed for n in names):
        raise Usage("--sources must be a comma list of %s" % ", ".join(allowed))
    return [n for n in allowed if n in names]


def env_number(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


# -- parts ---------------------------------------------------------------------------------------------------------------------------------------------------------

class Part:
    def __init__(self, outcome="ok", error_class=None, counts=None):
        self.outcome, self.error_class, self.counts = outcome, error_class, counts if counts is not None else {}
        self.seen, self.hidden, self.extra, self.writes = None, set(), {}, 0

    def entry(self, name):
        prior = runlog.streak(name)
        if self.outcome == "ok":
            streak = 0
        elif self.outcome in FAIL_OUTCOMES:
            streak = prior + 1
        else:
            streak = prior
        out = {"outcome": self.outcome, "error_class": self.error_class, "consecutive_failures": streak, "counts": self.counts}
        out.update(self.extra)
        return out


class Run:
    """What one process run shares: the clock, the budgets and the lazily made Plane client."""

    def __init__(self, dry_run=False, clock=None):
        self.clock = clock or Clock()
        self.dry_run = dry_run
        self.budget = Budget(env_number("PLANE_SYNC_BUDGET_S", SYNC_BUDGET_S), self.clock)
        self.plane_client = None
        self.today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.partial = {}

    def plane(self):
        if self.plane_client is None:
            self.plane_client = Plane(budget=self.budget, clock=self.clock)
        self.plane_client.budget = self.budget
        return self.plane_client


def open_project(plane, ident):
    found = plane.projects().get(ident.upper())
    if found is None:
        raise Failure("project-missing")
    return Project(plane, found)


def stop_outcome(exc, writes):
    """A budget stop with progress is `budget-stop`; with none it is a failure (no-progress, or rate-limited when Plane throttled)."""
    if writes > 0:
        return "budget-stop", exc.error_class
    return "failed", "rate-limited" if exc.error_class == "rate-limited" else "no-progress"


def sync_source(run, name, ident, adapter):
    part = Part(counts=blank_counts())
    plane = None
    writes_before = 0
    try:
        if hasattr(adapter, "configured"):
            adapter.configured()   # no token yet: skipped-unconfigured, before anything else is touched
        plane = run.plane()
        writes_before = plane.writes   # the Plane client is shared by every source of an `all` run: progress is this source's own writes
        project = open_project(plane, ident)
        scope = adapter.fetch()
        items = plane.issues(project.id)
        acts, _ = build_plan(adapter, scope, items, project, part.counts)
        part.seen = {k: hash16(r) for k, r in scope.records.items()}
        part.extra["skipped"] = scope.skipped
        execute(plane, project, acts, part.counts, part.hidden, run.dry_run, run.today)
        part.counts["lookups"] = adapter.lookups
    except NotConfigured as exc:
        part.outcome, part.error_class = "skipped-unconfigured", str(exc)
    except Incomplete as exc:
        part.outcome, part.error_class = "partial-fetch", exc.error_class
    except BudgetStop as exc:
        part.counts["lookups"] = adapter.lookups
        part.outcome, part.error_class = stop_outcome(exc, plane.writes - writes_before if plane else 0)
    except Failure as exc:
        part.outcome, part.error_class = "failed", exc.error_class
    except GhError as exc:
        part.outcome, part.error_class = "partial-fetch", exc.error_class
    part.writes = plane.writes - writes_before if plane else 0
    run.partial[name] = part.counts
    return part


def run_knowledge(run, args):
    part = Part(counts={"created": 0, "updated": 0, "unchanged": 0, "gone": 0, "warnings": 0})
    source = getattr(args, "source", None) or os.environ.get("PLANE_SYNC_SOURCE_DIR") or knowledge.DEFAULT_SOURCE
    try:
        sha, fetch_failed = knowledge.sync(source, run.dry_run, run.budget, part.counts, getattr(args, "project", None) or knowledge.PROJECT)
        part.extra["origin_main_sha"] = sha
        part.extra["fetch_failed"] = fetch_failed
        total = runlog.fetch_failure_streak() + 1 if fetch_failed else 0
        part.extra["fetch_failures"] = total
        if total >= knowledge.ORIGIN_STALE_AFTER:
            part.outcome, part.error_class = "failed", "origin-stale"
    except BudgetStop as exc:
        writes = part.counts["created"] + part.counts["updated"] + part.counts["gone"]
        part.outcome, part.error_class = stop_outcome(exc, 0 if run.dry_run else writes)
    except Failure as exc:
        part.outcome, part.error_class = "failed", exc.error_class
    return part


def make_adapter(name):
    return GitHub() if name == "github" else TickTick()


def run_source(run, name, args):
    if name == "knowledge":
        return run_knowledge(run, args)
    ident = getattr(args, "project", None) or ("GH" if name == "github" else "TT")
    return sync_source(run, name, ident, make_adapter(name))


# -- check -----------------------------------------------------------------------------------------------------------------------------------------------------------

class CheckResult:
    def __init__(self):
        self.classes = Classes()
        self.covered, self.skipped = [], []
        self.cannot_prove = None   # fetch | sync-budget | deadline
        self.error_class = None

    @property
    def exit_code(self):
        if self.error_class and self.error_class != "drift" and not self.cannot_prove:
            return 1
        if self.classes.drift > 0:
            return 1
        return 3 if self.cannot_prove else 0

    @property
    def outcome(self):
        if self.classes.drift > 0 or (self.error_class and not self.cannot_prove):
            return "failed"
        if self.cannot_prove == "sync-budget":
            return "pending-sync"
        return "partial-fetch" if self.cannot_prove else "ok"


MAX_ARCHIVE_LOOKUPS = 50   # one GET each, inside the 40 requests a minute pace: a first import with hundreds missing is not walked item by item


def archived_mirrors(plane, project, acts):
    """The keys of the `create` acts (open upstream, no mirror in the list) whose mirror Plane has, archived: the list hides an archived item, a lookup by external id
    does not. A standalone check has no sync pass to say so (the sync's own 409 does that inside `all`). Read only. A failed lookup leaves the key a missing_open, which is
    the safe reading; at most MAX_ARCHIVE_LOOKUPS are made, so a larger gap stays missing_open for the rest."""
    found = set()
    for act in [a for a in acts if a.kind == "create"][:MAX_ARCHIVE_LOOKUPS]:
        try:
            item = plane.find_by_external(project.id, act.key[0], act.key[1])
        except Failure:
            continue
        if item and item.get("archived_at"):
            found.add(act.key)
    return found


def run_check(sources, plane, started_at=None, seen=None, hidden=None, budget_stopped=(), excluded=None):
    result = CheckResult()
    started_at = started_at or runlog.utc_now()   # taken before any fetch, so an item created while this check reads is not mistaken for drift
    seen, hidden, excluded = seen or {}, hidden or {}, excluded or {}
    for name in sources:
        if name in excluded:
            result.skipped.append("%s:%s" % (name, excluded[name]))
            continue
        adapter = make_adapter(name)
        counts = blank_counts()
        try:
            if hasattr(adapter, "configured"):
                adapter.configured()   # same order as sync: an unconfigured source is skipped before Plane is touched
            project = open_project(plane, adapter.project_ident)
            scope = adapter.fetch()
            items = plane.issues(project.id)
            acts, hidden_listed = build_plan(adapter, scope, items, project, counts)
            archived = archived_mirrors(plane, project, acts) if name not in seen else set()
        except NotConfigured:
            result.skipped.append("%s:not-configured" % name)
            continue
        except Incomplete as exc:
            result.cannot_prove = result.cannot_prove or "fetch"
            result.error_class = result.error_class or exc.error_class
            continue
        except GhError as exc:
            result.cannot_prove = result.cannot_prove or "fetch"
            result.error_class = result.error_class or exc.error_class
            continue
        except BudgetStop:
            result.cannot_prove = "deadline"
            result.error_class = "cannot-prove:deadline"
            return result
        except Failure as exc:
            result.error_class = result.error_class or exc.error_class
            continue
        result.covered.append(name)
        result.skipped.extend(scope.skipped)
        classify(acts, hidden_listed, result.classes, seen.get(name), started_at,
                 set(hidden.get(name, ())) | archived, name in budget_stopped)
    if result.classes.counts["pending_sync"] and not result.cannot_prove:
        result.cannot_prove = "sync-budget"
    if result.cannot_prove and not result.error_class:
        result.error_class = "cannot-prove:%s" % result.cannot_prove
    if result.classes.drift > 0:
        result.error_class = "drift"
    return result


def check_entry(result):
    return {"outcome": result.outcome, "error_class": result.error_class, "counts": {}, "drift": dict(result.classes.counts)}


# -- records and printing ----------------------------------------------------------------------------------------------------------------------------------------

def base_record(command, args, started, run_id):
    return {"ts": runlog.utc_now(), "run_id": run_id, "command": command, "scheduled": bool(getattr(args, "scheduled", False)),
            "dry_run": bool(getattr(args, "dry_run", False)), "probe": bool(getattr(args, "probe", False))}


def finish(record, started, outcome, error_class=None, **more):
    record.update({"outcome": outcome, "duration_ms": round((time.monotonic() - started) * 1000), "error_class": error_class})
    record.update(more)
    runlog.append(record)


def one_line(name, entry):
    counts = " ".join("%s=%s" % (k, v) for k, v in sorted(entry.get("counts", {}).items()) if v)
    return "%s: %s%s%s" % (name, entry["outcome"], " (%s)" % entry["error_class"] if entry.get("error_class") else "", " " + counts if counts else "")


def exit_for(outcome):
    return 1 if outcome in FAIL_OUTCOMES else 0


def print_check(result, as_json):
    if as_json:
        print(json.dumps({"outcome": result.outcome, "error_class": result.error_class, "drift": result.classes.counts, "keys": result.classes.keys,
                          "covered": result.covered, "skipped": result.skipped, "exit": result.exit_code}, indent=2, sort_keys=True))
        return
    shown = " ".join("%s=%d" % (k, v) for k, v in result.classes.counts.items() if v) or "no drift"
    print("check: %s (%s); covered: %s; skipped: %s" % (result.outcome, shown, ",".join(result.covered) or "none", ",".join(result.skipped) or "none"))
    if result.error_class:
        print("check: %s" % result.error_class)


# -- commands --------------------------------------------------------------------------------------------------------------------------------------------------------

def cmd_probe(run, args):
    if args.command == "github":
        report = github_probe()
        projects = run.plane().projects()
        report["plane_project"] = "present" if args.project.upper() in projects else "missing"
        print(json.dumps(report, indent=2, sort_keys=True))
        return ("failed", "project-missing") if report["plane_project"] == "missing" else ("ok", None)
    report = ticktick_probe()
    print(json.dumps(report, indent=2, sort_keys=True))
    return "ok", None


def command_source(args, started, run_id):
    record = base_record(args.command, args, started, run_id)
    run = Run(args.dry_run, CLOCK)
    record["deadline_s"] = run.budget.remaining()
    with runlog.run_lock() as got:
        if not got:
            finish(record, started, "skipped-locked")
            print("%s: another plane-sync run holds the lock; skipped" % args.command)
            return 0
        if getattr(args, "probe", False):
            try:
                outcome, error_class = cmd_probe(run, args)
            except NotConfigured as exc:
                outcome, error_class = "skipped-unconfigured", str(exc)
            except Incomplete as exc:
                outcome, error_class = "partial-fetch", exc.error_class
            except (Failure, GhError) as exc:
                outcome, error_class = "failed", exc.error_class
            finish(record, started, outcome, error_class)
            if outcome != "ok":
                print("%s probe: %s (%s)" % (args.command, outcome, error_class), file=sys.stderr)
            return exit_for(outcome)
        part = run_source(run, args.command, args)
        entry = part.entry(args.command)
        record.update({"counts": part.counts, "consecutive_failures": entry["consecutive_failures"]})
        for key in ("origin_main_sha", "fetch_failed", "fetch_failures", "skipped"):
            if key in part.extra:
                record[key] = part.extra[key]
        finish(record, started, part.outcome, part.error_class)
        print(one_line(args.command, entry))
        for note in part.extra.get("skipped", []):
            print("note: %s" % note)
        return exit_for(part.outcome)


def command_check(args, started, run_id):
    record = base_record("check", args, started, run_id)
    sources = parse_sources(args.sources, CHECK_SOURCES)
    run = Run(False, CLOCK)
    run.budget = Budget(env_number("PLANE_SYNC_RUN_DEADLINE_S", RUN_DEADLINE_S), run.clock)
    unfinished = {n for n in sources if (runlog.last_attempt(n) or {}).get("outcome") == "budget-stop"}   # a first sync still going: missing items are pending, not drift
    try:
        result = run_check(sources, run.plane(), budget_stopped=unfinished)
    except Failure as exc:
        result = CheckResult()
        result.error_class = exc.error_class
    prior = runlog.streak("check")
    finish(record, started, result.outcome, result.error_class, counts={}, drift=dict(result.classes.counts),
           consecutive_failures=0 if result.outcome == "ok" else prior + (1 if result.outcome in FAIL_OUTCOMES else 0), covered=result.covered, skipped=result.skipped)
    print_check(result, args.json)
    return result.exit_code


def knowledge_due(scheduled):
    if not scheduled:
        return True
    last = runlog.last_attempt("knowledge")
    if last is None:
        return True
    age = runlog.seconds_since(last.get("ts"))
    return age is None or age >= env_number("PLANE_SYNC_KNOWLEDGE_EVERY_HOURS", KNOWLEDGE_EVERY_HOURS) * 3600


def command_all(args, started, run_id):
    record = base_record("all", args, started, run_id)
    sources = parse_sources(args.sources, ALL_SOURCES)
    if args.scheduled:
        try:
            approved = gate.check()
        except gate.Unreadable:
            finish(record, started, "failed", "approvals-unreadable", counts={}, parts={})
            print("plane-sync: the approvals file is missing, unreadable or has no plane-sync entry", file=sys.stderr)
            return 1
        if not approved:
            finish(record, started, "skipped-disabled", None, counts={}, parts={})
            print("plane-sync: not approved to run on this host (schedule-approvals.yaml); skipped")
            return 0
    run = Run(args.dry_run, CLOCK)
    t0 = run.clock.monotonic()
    record["deadline_s"] = RUN_DEADLINE_S
    with runlog.run_lock() as got:
        if not got:
            finish(record, started, "skipped-locked", None, counts={}, parts={})
            print("plane-sync: another run holds the lock; skipped")
            return 0
        started_at = runlog.utc_now()
        parts, entries, seen, hidden = {}, {}, {}, {}
        budget_stopped, attempted = set(), False
        for name in ALL_SOURCES:
            if name not in sources:
                continue
            if name == "knowledge" and not knowledge_due(args.scheduled):
                parts[name] = Part("skipped-cadence")
            elif attempted and (budget_stopped or run.budget.exhausted()):
                parts[name] = Part("skipped-budget")   # the first source always runs, so a budget spent before it began is a no-progress failure, not a skip
            else:
                parts[name] = run_source(run, name, args)
                attempted = True
            if parts[name].outcome == "budget-stop":
                budget_stopped.add(name)
            seen[name], hidden[name] = parts[name].seen, parts[name].hidden
            entries[name] = parts[name].entry(name)
        result = None
        if not args.dry_run:
            run.budget = Budget(max(1.0, env_number("PLANE_SYNC_RUN_DEADLINE_S", RUN_DEADLINE_S) - (run.clock.monotonic() - t0)), run.clock)
            excluded = {n: "sync-%s" % parts[n].outcome for n in CHECK_SOURCES if n in parts and parts[n].outcome in FAIL_OUTCOMES}
            pending = budget_stopped | {n for n in CHECK_SOURCES if n in parts and parts[n].outcome == "skipped-budget"}
            try:
                result = run_check([s for s in CHECK_SOURCES if s in sources], run.plane(), started_at, {k: v for k, v in seen.items() if v is not None},
                                   hidden, pending, excluded)
            except Failure as exc:
                result = CheckResult()
                result.error_class = exc.error_class
            entries["check"] = check_entry(result)
            prior = runlog.streak("check")
            entries["check"]["consecutive_failures"] = 0 if result.outcome == "ok" else prior + (1 if result.outcome in FAIL_OUTCOMES else 0)
        outcomes = [e["outcome"] for e in entries.values()]
        error_class = next((e["error_class"] for e in entries.values() if e["outcome"] in FAIL_OUTCOMES and e["error_class"]), None)
        if result is not None and result.exit_code == 1 and not any(o in FAIL_OUTCOMES for o in outcomes):
            outcomes.append("failed")
        if result is not None and result.exit_code == 3 and result.cannot_prove != "sync-budget" and "failed" not in outcomes and "partial-fetch" not in outcomes:
            outcomes.append("partial-fetch")
            error_class = error_class or result.error_class
        outcome = "failed" if "failed" in outcomes else "partial-fetch" if "partial-fetch" in outcomes else "budget-stop" if "budget-stop" in outcomes else "ok"
        if outcome == "failed" and error_class is None:
            error_class = "drift" if result is not None and result.classes.drift else None
        counts = blank_counts()
        for part in parts.values():
            for k, v in part.counts.items():
                counts[k] = counts.get(k, 0) + v
        record.update({"counts": counts, "drift": dict(result.classes.counts) if result is not None else {}, "parts": entries,
                       "consecutive_failures": max((e["consecutive_failures"] for e in entries.values()), default=0)})
        if "knowledge" in parts and "origin_main_sha" in parts["knowledge"].extra:
            record["origin_main_sha"] = parts["knowledge"].extra["origin_main_sha"]
        finish(record, started, outcome, error_class)
        for name, entry in entries.items():
            print(one_line(name, entry))
        if result is not None:
            print_check(result, False)
        return exit_for(outcome)


def on_sigterm(signum, frame):
    raise Terminated()


def main(argv=None):
    started = time.monotonic()
    run_id = uuid.uuid4().hex[:12]
    try:
        args = parser().parse_args(argv)
    except Usage as exc:
        runlog.append({"ts": runlog.utc_now(), "run_id": run_id, "command": "usage", "scheduled": False, "dry_run": False, "outcome": "refused",
                       "duration_ms": round((time.monotonic() - started) * 1000), "error_class": "usage", "counts": {}})
        print("plane-sync: %s" % exc, file=sys.stderr)
        return 2
    signal.signal(signal.SIGTERM, on_sigterm)
    try:
        if args.command in ("github", "ticktick", "knowledge"):
            return command_source(args, started, run_id)
        if args.command == "check":
            return command_check(args, started, run_id)
        return command_all(args, started, run_id)
    except Usage as exc:
        runlog.append({"ts": runlog.utc_now(), "run_id": run_id, "command": args.command, "scheduled": False, "dry_run": False, "outcome": "refused",
                       "duration_ms": round((time.monotonic() - started) * 1000), "error_class": "usage", "counts": {}})
        print("plane-sync: %s" % exc, file=sys.stderr)
        return 2
    except Terminated:
        runlog.append({"ts": runlog.utc_now(), "run_id": run_id, "command": args.command, "scheduled": bool(getattr(args, "scheduled", False)),
                       "dry_run": bool(getattr(args, "dry_run", False)), "outcome": "failed", "duration_ms": round((time.monotonic() - started) * 1000),
                       "error_class": "timeout", "counts": {}})
        print("plane-sync: terminated; wrote a timeout line", file=sys.stderr)
        return 1

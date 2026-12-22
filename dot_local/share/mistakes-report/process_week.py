"""How the development process did: one section of the weekly page, counted from local logs. No model call.

read_process() reads the logs, build() counts them (pure), render() writes the html (pure). README.md, "How the process did", has the definitions.
The report runs on the pod, which also holds a daily copy of omarchy's logs: every log is read from both and an event in both counts once.
Every raw row goes through one pick_* function, which checks each field and keeps no free text. A row with a wrong shape is skipped and counted.
A number a log cannot give is a gap (a sentence saying why), never 0, and one that covers a single machine says which.
verdict() alone decides what is proposed for removal.
"""
import json
import math
import os
import re
import sys
from collections import Counter, namedtuple
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from statistics import median

READER_DIR = Path(__file__).resolve().parent.parent / "agent-harness/workflow_clients"   # fleet_sources.py: the shared reader of land's results

QUIET = timedelta(days=28)    # a guardrail with no catch for this long can be proposed for removal
MIN_SAMPLE = 20               # fewer graded refusals than this say nothing
FLAGGER, FLAGGER_PRS, FLAGGER_NEW = "land-flagger", 50, 3     # land's own rule (agent-harness change/CONTRACT.md): off if under 3 new findings in 50 PRs
PUBLIC, GRADER = "public-text-check", "utility-sample"
TOP = 12                      # code guardrails shown before the folded list

# key: (file, its plain name, what it measures). The file sits at the same place under ~/.local/state and under the copy of omarchy's logs, ~/omarchy-state.
# A file the copy does not hold yet reads as "not copied from omarchy".
LOGS = {"land": ("coordinator/actions.jsonl", "the landing log", "what land merged and refused"),
        "guard": ("agent-harness/guard.jsonl", "the refusal log", "refusals by code guardrails"),
        "models": ("agent-ops/agent-check.jsonl", "the small-model log", "small-model checks and their cost"),
        "samples": ("agent-ops/agent-check-utility.jsonl", "the weekly sample log", "which refusals were right"),
        "public": ("public-text-check/log.jsonl", "the public-text log", "checks of public text")}
CLOCK = "agent-ops/workflows.jsonl"      # gets rows every hour on both machines: its last row says how old the copy is
STALE = timedelta(hours=36)
SAMPLE_AGE = timedelta(days=14)          # the sampler runs weekly: an older sample says nothing about the check as it is now
REVIEW = ("agent-traces/emitted/review", "the review log", "review findings and escaped bugs")

# where land refused -> how the page says it. Any other stage in the log reads as "other"
STAGES = {"load": "before review: the PR or its description was not ready", "review": "in review: a reviewer failed it or did not finish",
          "adjudication": "after review: a finding was upheld and must be fixed", "compose": "in the tests with the latest main",
          "merge": "at the merge itself", "other": "at another step", "": "the log does not say where"}
# What each guardrail stops. A rule that is not here still gets its row, under its raw name.
WHAT = {
    "apply": "installing dotfiles that were never tested", "bad-ref": "a PR record for something that is not a PR", "comment-sync": "writing to a page or item with unread comments",
    "credential": "printing files that hold passwords or keys", "disposition-class-left": "marking a finding fixed while the same defect remains elsewhere",
    "docker": "running containers on the desktop instead of the cluster", "gh-surface-missing": "GitHub commands when the safety wrapper is missing",
    "head-runs": "a PR whose latest commit has failing or missing checks", "heavy": "heavy test and build jobs outside the queue",
    "heredoc": "shell text that would run commands by accident", "home_search": "slow searches of the whole home folder",
    "intent-file-missing": "a review with no readable statement of what was asked", "issue_body": "issues with an unchecked description",
    "key-malformed": "a PR with a badly written work-item line", "key-missing": "a PR with no work item", "kube": "commands aimed at the wrong cluster",
    "live_git": "git changes in a checkout that is in use", "merge": "merging without the required checks", "no-body": "checking a PR description that was not given",
    "no-intent-source": "a review with no record of what was asked", "none-refused": "a PR that claims it needs no work item", "op-shim": "password-manager calls from an agent's shell",
    "placeholder-author": "pushing commits with a blank or made-up author", "plane-key": "a PR whose work item cannot be found", "plane-page-deny": "publishing pages in the wrong place",
    "poll": "waiting in a sleep loop", "pr_body": "a PR with an unchecked description", "public_comment": "public comments that were not checked",
    "raw-claim": "a PR description with an unfilled placeholder", "raw_merge": "merging around land", "rollout": "restarting the agents' own host",
    "shartifact-vouch": "publishing a sign-off page nobody checked", "stash": "git stash, which can take another session's work", "status_write": "faking a passing check",
    "shartifact_switch": "old sharing commands that were replaced", "profile-unknown": "a PR check on a machine whose settings are not installed",
    "ledger-flag-unsupported": "a review option this machine does not support", "import-unsupported": "a PR-record option this machine does not support",
    "log-unwritable": "a report that could not be saved", "usage": "helper commands called with wrong arguments",
    "unverified-assertion": "replies that claim something works with no evidence", "quantitative-show-work": "numbers given with no source or arithmetic",
    "unlinked-report": "reports that do not link what they mention", "unvouched-artifact": "sharing a page nobody checked",
    "intent-preservation": "changes that drop something the owner asked for", "churn-judge": "review going in circles", "vouch": "vouching for a page that does not pass its check", "watchdog-triage": "rates how urgent an alert is",
    "quiet-judge": "sorts silent threads into done, waiting or stuck; it refuses nothing", "pragmatism": "changes bigger than the request needs",
    PUBLIC: "private names, paths or secrets in public text", FLAGGER: "a small model inside land that points reviewers at changes that may break the request", GRADER: "grades a sample of refusals as right or wrong; it refuses nothing",
    "other": "rules whose name in the log is not a plain identifier"}

# agent-check.jsonl: what each outcome means. "flagged" let the work go on; "passed" is a second flag after a refusal, which goes through; "" gave no answer.
OUTCOMES = {"refused": "refused", "let-through": "passed", **dict.fromkeys(("counted", "churn", "warn", "critical", "reassess"), "flagged"),
            **dict.fromkeys(("pass", "pass-retry", "pass-vouched", "progress", "clear", "info"), "clean"),
            **dict.fromkeys(("error", "error-let-through", "verify-error-let-through", "uncertain", "over-limit", "invalid-arg"), "")}
SORTER = "quiet"                                                     # this action sorts; it neither refuses nor flags
UPKEEP = {"bench", "prepare-rollback", "eval-bridge"}                # not checks
UNNAMED = {"triage": "watchdog-triage"}                              # an action that can leave its rule out -> the rule
MODES = {"off", "once", "count", "always", ""}


# ---------- cleaning: raw rows to typed ones (pure) ----------

Guard = namedtuple("Guard", "t name action model session")                          # model: agent-check wrote it, so its own log should have it too
Check = namedtuple("Check", "t name action kind cost off session")                  # kind: a value of OUTCOMES, "sorted" or "mode" (only a switch)
Sample = namedtuple("Sample", "t name n rate cost days unmatched errors")
Public = namedtuple("Public", "t outcome")
Land = namedtuple("Land", "t kind outcome run repo prs pr begin cost id result")    # result: a final row, for the shared reader; else None

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,60}")


def when(text):
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def text(r, key):
    v = r.get(key)
    if v is not None and not isinstance(v, str):
        raise ValueError(key)
    return v or ""


def number(r, key, kinds=(int, float)):
    """A finite number that is not negative, or None when the row has none."""
    v = r.get(key)
    if v is not None and (type(v) not in kinds or not math.isfinite(v) or v < 0):
        raise ValueError(key)
    return v


def one_of(value, known):
    if value not in known:
        raise ValueError("unknown value")
    return value


def rule_name(name):
    if not name:
        raise ValueError("no rule")
    return name if NAME.fullmatch(name) else "other"


def pick_guard(r):
    action = one_of(text(r, "action"), ("refuse", "deny", "override", "allow", "error"))
    row = Guard(when(r["ts"]), rule_name(text(r, "rule").split(":")[0]), action, text(r, "tool") == "agent-check", text(r, "session"))
    return None if action == "error" else row          # the guardrail itself broke: not a refusal


def pick_check(r):
    action, rule, outcome, mode = text(r, "action"), text(r, "rule"), text(r, "outcome"), text(r, "mode")
    if action in UPKEEP or rule == "all":
        return None
    if action == "mode":
        kind = one_of(outcome, ("mode-updated", "mode-reset")) and "mode"
    elif outcome.startswith("skipped-"):
        kind = ""
    elif action == SORTER and outcome != "error":
        kind = "sorted"
    else:
        kind = OUTCOMES[outcome]
    return Check(when(r["utc"]), rule_name(rule or UNNAMED.get(action, action if kind != "mode" else "")), action, kind, 0 if kind == "mode" else number(r, "cost_usd"), one_of(mode, MODES) == "off", text(r, "session"))


def pick_sample(r):
    if text(r, "action") != GRADER:
        return None
    n, rate = number(r, "sampled", (int,)), number(r, "upheld_rate")
    if n is None or (rate or 0) > 1:
        raise ValueError("sample")
    return Sample(when(r["ts"]), rule_name(text(r, "rule")), n, rate, number(r, "cost_usd"), *(number(r, k, (int,)) for k in ("window_days", "unmatched", "errors")))


def pick_public(r):
    return Public(when(r["utc"]), one_of(text(r, "outcome"), ("pass", "not-checked", "refused", "failed", "skipped")))


def pick_land(r):
    """ts, action, stage, outcome, run, change_id, repo, prs, duration_ms and failed_stage are enough for the changes table.
    pr says which PR of a batch was reviewed; without it, all of them. Only the flagger's row needs cost_usd, id and the flag-ruling rows."""
    action, stage, outcome = text(r, "action"), text(r, "stage"), text(r, "outcome")
    if action not in ("land", "flag-ruling") and (action, stage, outcome) != ("owner-override", "result", "approved"):
        return None
    t, run, repo, prs, pr = when(r["ts"]), text(r, "run"), text(r, "repo"), r.get("prs"), number(r, "pr", (int,))
    if prs is not None and not (isinstance(prs, list) and all(type(p) is int for p in prs)):
        raise ValueError("prs")
    result = None
    if stage == "result":
        failed = text(r, "failed_stage")
        result = {"ts": t.isoformat(), "action": action, "stage": stage, "outcome": outcome, "run": run, "change_id": text(r, "change_id"), "repo": repo, "prs": prs or [],
                  "failed_stage": failed if failed in STAGES else "other"}
    return Land(t, "%s/%s" % (action, stage), outcome, run, repo, tuple(prs or ()), pr, t - timedelta(milliseconds=number(r, "duration_ms") or 0),
                number(r, "cost_usd"), text(r, "id"), result)


PICKS = {"land": pick_land, "guard": pick_guard, "models": pick_check, "samples": pick_sample, "public": pick_public}


def frozen(v):
    """A parsed value as one that can be hashed: equal rows are equal whatever the order of their keys."""
    if isinstance(v, dict):
        return frozenset((k, frozen(x)) for k, x in v.items())
    return tuple(map(frozen, v)) if isinstance(v, list) else v


# ---------- reading ----------

@dataclass
class Machine:
    name: str
    root: str
    copied: bool = False


def machines(logs_root, copy_root=None, env=os.environ):
    """The machine this runs on, then the copy of omarchy's logs. On omarchy itself the local logs are the real ones, so there is no copy unless one is named."""
    here = (env.get("STEWARD_HOSTNAME") or os.uname().nodename).split(".")[0].lower()
    if here == "omarchy" and not copy_root:
        return [Machine("omarchy", str(logs_root))]
    return [Machine("the pod", str(logs_root)), Machine("omarchy", str(copy_root or Path(env.get("HOME") or Path.home()) / "omarchy-state"), True)]


@dataclass
class Part:
    """One log on one machine. where: " on the pod" when two machines are read, else empty."""
    log: str
    machine: str
    where: str = ""
    problem: str = ""
    rows: list = field(default_factory=list)
    keys: list = field(default_factory=list)       # what identifies each row, in the order of rows
    first: datetime = None
    last: datetime = None
    bad: list = field(default_factory=list)        # one time per row that was skipped: no later than this

    def gap(self, w):
        """Why this part cannot say anything about the window, or ""."""
        if self.problem:
            return "%s %s" % (self.log, self.problem)
        if self.first is None:
            return "%s has no rows for this%s" % (self.log, self.where)
        if self.first >= w[1]:
            return "%s starts on %s%s" % (self.log, day(self.first), self.where)
        if self.last < w[0]:
            return "%s stopped on %s%s" % (self.log, day(self.last), self.where)
        return ""


class Log:
    """One log on every machine it was read from. rows: each event once. A row that two machines both have is one event; equal rows on one machine are several."""

    def __init__(self, source, parts):
        self.source, self.name, self.parts, self.rows = source, source[1], parts, []
        seen = Counter()
        for p in parts:
            mine = Counter()
            for key, row in zip(p.keys, p.rows):
                mine[key] += 1
                if mine[key] > seen[key]:
                    self.rows.append(row)
            seen |= mine

    def gap(self, w):
        return coverage([self], w)[0]

    def scope(self, w):
        return coverage([self], w)[1]

    def within(self, w):
        return [r for r in self.rows if inside(r[0], w)]


def coverage(logs, w):
    """For a number that any of these logs can give: (why no machine can give it, or ""; what it leaves out: other machines, or the days before a log starts)."""
    parts = list(zip(*(log.parts for log in logs)))
    have = [each[0].machine for each in parts if any(not p.gap(w) for p in each)]
    if not have:
        return "; ".join(each[0].gap(w) for each in parts), ""
    late = [min((p for p in each if not p.gap(w)), key=lambda p: p.first) for each in parts if any(not p.gap(w) for p in each)]
    return "", "; ".join((["%s only" % " and ".join(have)] if len(have) < len(parts) else []) + ["since %s, when this log starts%s" % (day(p.first), p.where) for p in late if p.first > w[0]])


def inside(t, w):
    return w[0] <= t < w[1]


def day(t):
    return "%d %s" % (t.day, t.strftime("%b"))


def parse(lines, pick, part, now):
    """Fill part from the lines of a log. pick(row) -> a tuple that starts with a time, or None for a row that is not wanted.
    A last line that has no newline and does not parse was cut off by a copy or a write in progress: it is not counted as skipped."""
    waiting, cut = 0, False                        # rows skipped since the last good one: the next good one says how late they can be
    for line in lines:
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            row = pick(raw)
            if row and row[0] > now + timedelta(hours=1):
                raise ValueError("a time that has not come yet")
            key = raw.get("action_id") and (text(raw, "action_id"), text(raw, "rule"))
            key = hash(key or frozen(raw))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            waiting, cut = waiting + 1, not line.endswith("\n")
            continue
        if not row:
            continue
        part.bad += [row[0]] * waiting
        waiting = 0
        part.first, part.last = min(part.first or row[0], row[0]), max(part.last or row[0], row[0])
        part.rows.append(row)
        part.keys.append(key)
    part.bad += [now] * (waiting - cut)
    return part


def file_lines(machine, name):
    with open(Path(machine.root) / name, errors="replace") as fh:
        yield from fh


def read_process(where, now, lines=file_lines):
    """-> {key of LOGS: Log}. lines(machine, file name) gives the lines of one log; a test passes its own."""
    logs = {}
    for key, source in LOGS.items():
        parts = []
        for m in where:
            on = " on " + m.name if len(where) > 1 else ""
            part = Part(source[1], m.name, on)
            try:
                if key == "land":
                    shared_reader()
                parse(lines(m, source[0]), PICKS[key], part, now)
            except FileNotFoundError:
                part.problem = "is not copied from omarchy" if m.copied else "is missing%s" % (on or " on this machine")
            except ImportError:
                part.problem = "cannot be read: the shared reader fleet_sources.py is not installed"
            except OSError as e:
                part = Part(source[1], m.name, on, "cannot be read%s (%s)" % (on, type(e).__name__))
            parts.append(part)
        logs[key] = Log(source, parts)
    return logs


def read_clocks(where, now):
    """-> {machine name: the time of the newest row in its hourly workflow log, or None}. Rows are appended in order, so the end of the file is enough."""
    out = {}
    for m in where:
        try:
            with open(Path(m.root) / CLOCK, "rb") as fh:
                fh.seek(max(0, os.fstat(fh.fileno()).st_size - 65536))
                tail = fh.read().decode(errors="replace").splitlines(True)
        except OSError:
            tail = []
        out[m.name] = parse(tail, lambda r: (when(r["utc"]),), Part("", ""), now).last
    return out


def shared_reader():
    """fleet_sources.py, which also counts land's results for fleet-view and the daily digest."""
    if str(READER_DIR) not in sys.path:
        sys.path.append(str(READER_DIR))
    import fleet_sources
    return fleet_sources


def flagger_log(land):
    """The landing log as the flagger's row sees it. A file cut down to landings has no flagger costs or rulings, and must not read as "it found nothing"."""
    parts = []
    for p in land.parts:
        whole = not p.rows or any(r.kind == "land/flag" and r.cost is not None for r in p.rows)
        parts.append(p if whole else replace(p, rows=[], keys=[], problem="has no land-flagger costs%s" % p.where))
    return Log(land.source, parts)


# ---------- counting (pure) ----------

def cell(value=None, gap="", note=""):
    return {"value": value, "gap": gap, "note": note}


def noted(c, *notes):
    return {**c, "note": "; ".join(x for x in (*notes, c["note"]) if x)}


def merged_prs(results):
    """{(repo, pr): the record of its first merge}. An owner override that merged counts as a merge."""
    out = {}
    for rec in sorted(results["merged"], key=lambda r: r["dt"]):
        for pr in rec["prs"]:
            out.setdefault((rec["repo"], pr), rec)
    return out


def median_cell(merged, values, w, unit):
    """The median over the PRs merged in the window that have a value."""
    prs = [k for k, t in merged.items() if inside(t, w)]
    known = [values[k] for k in prs if k in values]
    if not prs:
        return cell("no PR merged")
    if not known:
        return cell(gap="the logs do not have it for any of the %d merged PRs" % len(prs))
    return cell(unit(median(known)), note="" if len(known) == len(prs) else "%d of %d PRs; the logs do not have the others" % (len(known), len(prs)))


def fmt_minutes(minutes):
    minutes = round(minutes)
    return "%d min" % minutes if minutes < 60 else "%d h %d min" % divmod(minutes, 60)


def changes(land, review, wins):
    """The rows about changes: merges, rounds, time to merge, refusals by stage, escaped bugs. -> [(label, definition, {week: cell})]."""
    final = [json.dumps(r.result) for r in land.rows if r.result]
    results = shared_reader().parse_actions_lines(final) if final else {"merged": [], "refused": []}
    first = merged_prs(results)
    merged = {k: rec["dt"] for k, rec in first.items()}
    started, tries = {}, {}
    for r in land.rows:
        for p in r.prs if r.kind != "owner-override/result" else ():            # an override is not a try at landing
            started[r.repo, p] = min(r.begin, started.get((r.repo, p), r.begin))
        for p in (r.prs if r.pr is None else (r.pr,)) if (r.kind, r.outcome) == ("land/review", "written") else ():
            if r.t <= merged.get((r.repo, p), r.t):
                tries.setdefault((r.repo, p), set()).add(r.run)
    for t, kind, item, round_ in review.rows:
        for repo, pr in merged:
            if kind == "round" and item == "%s#%s" % (repo.rsplit("/", 1)[-1], pr) and t <= merged[repo, pr]:
                tries.setdefault((repo, pr), set()).add("log round %s" % round_)
    rounds = {k: len(v) for k, v in tries.items()}
    minutes = {k: (t - started[k]).total_seconds() / 60 for k, t in merged.items() if k in started}
    stages = {name: Counter(r["failed_stage"] for r in results["refused"] if inside(r["dt"], w)) for name, w in wins.items()}

    def by_week(count):
        out = {}
        for name, w in wins.items():
            gap = land.gap(w)
            out[name] = cell(gap=gap) if gap else noted(count(name, w), land.scope(w))
        return out

    def merges(override):
        return by_week(lambda n, w: cell(sum(inside(r["dt"], w) and (r["action"] == "owner-override") == override for r in first.values())))

    rows = [("PRs merged by land", "land is the command that reviews a PR, tests it and merges it", merges(False)),
            ("PRs merged by the owner's override", "the owner let them merge past the review", merges(True)),
            ("Review rounds per merged PR", "median; a round is one try at landing in which a reviewer wrote a new review, or one round in the review log",
             by_week(lambda n, w: median_cell(merged, rounds, w, "{:g}".format))),
            ("Time to merge", "median; from the start of the first try at landing the PR to its merge, by land or by override. How long the PR was open before that is not in these logs",
             by_week(lambda n, w: median_cell(merged, minutes, w, fmt_minutes))),
            ("Tries at landing that were refused", "one PR can be refused several times", by_week(lambda n, w: cell(sum(stages[n].values()))))]
    for stage in sorted(set().union(*stages.values()), key=lambda s: (-stages["this"][s], -stages["last"][s], s)):
        rows.append(("— " + STAGES[stage], "", by_week(lambda n, w, s=stage: cell(stages[n][s]))))
    return rows + [("Escaped bugs", "defects found after a change passed review, each written into the review log by hand", escapes(review, wins))]


def escapes(review, wins):
    """Escapes are written by hand, so a long silence means nobody records them, not that there are none."""
    times = [r[0] for r in review.rows if r[1] == "escape"]
    silent = "" if any(t >= wins["this"][1] - QUIET for t in times) else "nobody has recorded one %s" % ("since " + day(max(times)) if times else "in the review log")
    out = {}
    for name, w in wins.items():
        gap = review.gap(w) or silent
        out[name] = cell(gap=gap) if gap else cell(sum(inside(t, w) for t in times), note=review.scope(w))
    return out


def calls(n):
    return "1 call" if n == 1 else "%d calls" % n


def spent(costs, log, w, note=""):
    """What these calls cost. A call with no price is never counted as free."""
    gap, known = log.gap(w), [c for c in costs if c is not None]
    if gap or (costs and not known):
        return cell(gap=gap or "no price logged for %s" % calls(len(costs)))
    return noted(cell("$%.2f" % sum(known), note="%s had no price" % calls(len(costs) - len(known)) if len(known) < len(costs) else ""), note, log.scope(w))


def flag_calls(flagger, w):
    return [r.cost for r in flagger.within(w) if (r.kind, r.outcome) == ("land/flag", "checked")]


def total_cost(logs, wins):
    flagger, out = flagger_log(logs["land"]), {}
    for name, w in wins.items():
        known, missing = [], []
        for log, costs in ((logs["models"], [r.cost for r in logs["models"].within(w)]), (logs["samples"], [r.cost for r in logs["samples"].within(w)]), (flagger, flag_calls(flagger, w))):
            c = spent(costs, log, w)
            known += [] if c["gap"] else [sum(x or 0 for x in costs)]
            missing += [c["gap"] or "%s: %s" % (log.name, c["note"])] if c["gap"] or c["note"] else []
        out[name] = cell("$%.2f" % sum(known), note="not all of it: " + "; ".join(missing) if missing else "") if known else cell(gap="; ".join(missing))
    return out


def guardrails(logs, wins, now):
    """One row per guardrail and small model that any log names. evidence, since, ran, off, samples and flags are what verdict() needs."""
    guard, models, public, samples, flagger = logs["guard"], logs["models"], logs["public"], logs["samples"], flagger_log(logs["land"])
    out = []

    def add(name, log, first, refused=(), flagged=None, passed=None, small=False, sorts="", also=None, **extra):
        """The three lists are times; None is something this log cannot say. first: the first record of this one. also: a second log that holds its refusals."""
        def weeks(times, sources):
            cells = {}
            for week, w in wins.items():
                gap, scope = coverage(sources, w)
                gap = gap or ("no record before %s" % day(first) if first >= w[1] else "")
                cells[week] = cell(gap=gap) if gap else cell(sorts) if sorts else cell(sum(inside(t, w) for t in times), note=scope)
            return cells
        out.append({"name": name, "what": WHAT.get(name, ""), "small": small, "sorts": bool(sorts), "caught": weeks(refused, [log, also] if also else [log]),
                    "flagged": None if flagged is None else weeks(flagged, [log]), "passed": None if passed is None else weeks(passed, [log]),
                    "catches": [*refused, *(flagged or ()), *(passed or ())], "evidence": log, "first": first, "ran": {}, "off": "", "right": "", "samples": {}, "cost": None, **extra})

    # agent-check writes each refusal to both logs. One that has its twin (same rule, time and session) in the small-model log is the same event.
    twins = Counter((r.name, r.t, r.session) for r in models.rows if r.kind == "refused")
    by_rule, extra_refusals = {}, {}
    for r in guard.rows:
        key = (r.name, r.t, r.session)
        if not r.model:
            by_rule.setdefault(r.name, []).append(r)
        elif r.action in ("refuse", "deny"):
            if twins[key]:
                twins[key] -= 1
            else:
                extra_refusals.setdefault(r.name, []).append(r.t)
    for name, rows in by_rule.items():
        ways_past = [r.t for r in rows if r.action == "override"]
        add(name, guard, min(r.t for r in rows), [r.t for r in rows if r.action in ("refuse", "deny")], passed=ways_past or None)
    if public.rows:
        add(PUBLIC, public, min(r.t for r in public.rows), [r.t for r in public.rows if r.outcome == "refused"], passed=[r.t for r in public.rows if r.outcome == "skipped"])

    this, checks = wins["this"], {name: [] for name in extra_refusals}
    for r in models.rows:
        if r.kind != "mode":
            checks.setdefault(r.name, []).append(r)
    replies = [r.cost for r in models.within(this) if r.action == "stop"]
    for name, rows in checks.items():
        times = {kind: [r.t for r in rows if r.kind == kind] for kind in ("refused", "flagged", "passed")}
        times["refused"] += extra_refusals.get(name, [])
        ran, states = {}, {}
        for p in models.parts:
            mine = sorted((r for r in p.rows if r.name == name), key=lambda r: r.t)
            answered = [r.t for r in mine if r.kind and r.kind != "mode"]
            if mine:
                states[p.machine] = (mine[-1].off, [r.t for r in mine if r.off], p.where)
            if answered:
                ran[p.machine] = (answered[0], answered[-1])
        off = [where for last, _, where in states.values() if last]
        cost = spent(replies, models, this, "shared by all the reply checks") if rows and rows[0].action == "stop" else spent([r.cost for r in rows if inside(r.t, this)], models, this)
        add(name, models, min([r.t for r in rows] + times["refused"]), **times, small=True, also=guard, ran=ran, cost=cost if rows else cell(gap=models.gap(this) or "the small-model log does not name it"),
            sorts="it sorts, it does not refuse" if any(r.kind == "sorted" for r in rows) else "",
            off="switched off" + ("" if len(off) == len(states) else " and".join(off)) if off else "", was_off=[t for _, times_off, _ in states.values() for t in times_off],
            refused_on={p.machine for log in (models, guard) for p in log.parts for r in p.rows
                        if r.name == name and r.t >= now - QUIET and (r.kind == "refused" if log is models else r.model and r.action in ("refuse", "deny"))})

    checked = {}                                                       # PR -> its checks by the flagger
    for r in flagger.rows:
        if (r.kind, r.outcome) == ("land/flag", "checked"):
            for pr in r.prs if r.pr is None else (r.pr,):
                checked.setdefault((r.repo, pr), []).append(r.t)
    if checked:
        latest = sorted(checked, key=lambda k: max(checked[k]))[-FLAGGER_PRS:]
        flags = {}
        for r in flagger.rows:
            if r.kind == "flag-ruling/review":
                flag = flags.setdefault((r.repo, r.pr, r.run, r.id), [r.t, False])
                flag[1] = flag[1] or r.outcome == "confirmed-new"
        judged = [new for (repo, pr, _, _), (_, new) in flags.items() if (repo, pr) in latest]
        add(FLAGGER, flagger, min(map(min, checked.values())), flagged=[t for t, _ in flags.values()], small=True, cost=spent(flag_calls(flagger, this), flagger, this),
            flags=(sum(judged), len(latest), min(min(checked[k]) for k in latest)),
            right="%d of %d found something the reviewers had not, in its latest %d PRs" % (sum(judged), len(judged), len(latest)) if judged else "")

    for row in out:
        got = {}                                                       # the latest sample on each machine, chosen before a shared one is counted once
        for p in samples.parts:
            for key, r in sorted(zip(p.keys, p.rows), key=lambda kr: kr[1].t):
                if r.name == row["name"]:
                    got[p.machine] = (key, r, p.where)
        row["right"] = row["right"] or "; ".join(sample_text(r, where) for _, r, where in {x[0]: x for x in got.values()}.values())
        row.update(samples={m: r for m, (_, r, _) in got.items()}, sample_log=samples)
    if samples.rows:
        add(GRADER, samples, min(r.t for r in samples.rows), small=True, sorts="it grades, it does not refuse", cost=spent([r.cost for r in samples.within(this)], samples, this))
    count = lambda c: c["value"] if isinstance(c["value"], int) else 0  # noqa: E731
    return sorted(out, key=lambda r: (-count(r["caught"]["this"]), -count(r["caught"]["last"]), r["name"]))


def sample_text(r, where=""):
    if not r.n or r.rate is None:
        return "nothing graded on %s%s" % (day(r.t), where)
    dates = "sampled on %s" % day(r.t) if r.days is None else "from %s to %s" % (day(r.t - timedelta(days=r.days)), day(r.t))
    return "%d of %d, %s%s" % (round(r.n * r.rate), r.n, dates, where)


def how_chosen(samples):
    """How the graded refusals were picked, in plain words. The method is the sampler's own (agent_check/usecases/utility_sample.py); the numbers are in its log rows."""
    if any(r.days is None or r.unmatched is None for r in samples):
        return "The log does not say how they were chosen"
    failed = sum(r.errors or 0 for r in samples)
    return ("They were not picked at random: the weekly check takes every refusal of those days for which it can find the corrected reply that followed. "
            "It could not find one for %d%s. A small model graded the refused replies, not a person"
            % (sum(r.unmatched for r in samples), ", and could not grade %d" % failed if failed else ""))


# ---------- what could be removed (pure) ----------

CAUGHT = "it caught something in the last 4 weeks, and no log says how often it was right"


def verdict(r, clocks, now):
    """The one place that decides whether a guardrail is proposed for removal. -> (why it is proposed or "", why it is not or "").
    A proposal makes a claim about a period: nothing caught in 28 days; most of one week's sample wrong; too little found in the latest 50 PRs (land-flagger's own rule).
    It stands only if, for that whole period, the check was on and every machine's log is there, fresh and readable. Any doubt means no proposal."""
    if r["sorts"] or r["name"] == "other":
        return "", ""
    start, logs = now - QUIET, [r["evidence"]]
    if r["name"] == FLAGGER:
        new, prs, start = r["flags"]
        if prs < FLAGGER_PRS or new >= FLAGGER_NEW:
            return "", "its own rule needs %d PRs and it has checked %d" % (FLAGGER_PRS, prs) if prs < FLAGGER_PRS else "it found something new often enough in its latest %d PRs" % prs
        why = "%d new findings in its latest %d PRs" % (new, prs)
    elif any(t >= start for t in r["catches"]):
        got = r["samples"]
        if not got:
            return "", CAUGHT
        if any(m not in got or now - got[m].t > SAMPLE_AGE for m in r["refused_on"]) or any(s.rate is None for s in got.values()):
            return "", "its latest sample is missing, empty or more than 2 weeks old on a machine where it refused something"
        if max(s.n for s in got.values()) < MIN_SAMPLE:
            return "", "fewer than %d refusals in its latest sample" % MIN_SAMPLE
        if any(round(s.n * s.rate) * 2 >= s.n for s in got.values()):
            return "", "at least half of the refusals in its latest sample were right"
        for p in r["sample_log"].parts:
            if p.problem or any(t >= got[p.machine].t for t in p.bad if p.machine in got):
                return "", "%s %s" % (p.log, p.problem or "has rows that could not be read" + p.where)
        start = min(s.t - timedelta(days=s.days or 7) for s in got.values())
        why = "too few of its sampled refusals were right: %s. %s" % (r["right"], how_chosen(set(got.values())))
    else:
        why = "nothing refused, flagged or let through in 4 weeks"

    if r["off"] or any(t >= start for t in r.get("was_off", ())):
        return "", "%s" % (r["off"] or "switched off for part of the time")
    for p in r["evidence"].parts:
        clock_time = clocks.get(p.machine)
        if clock_time is None or now - clock_time > STALE:
            return "", "the logs of %s are old or have no clock" % p.machine
        if p.problem or p.last is None:
            return "", "%s %s" % (p.log, p.problem or "has no rows" + p.where)
        if now - p.last > STALE:
            return "", "%s has nothing newer than %s%s" % (p.log, day(p.last), p.where)
        if p.first > start:
            return "", "%s starts only on %s%s" % (p.log, day(p.first), p.where)
        if any(t >= start for t in p.bad):
            return "", "%s has rows that could not be read%s" % (p.log, p.where)
    if r["small"] and r["name"] != FLAGGER:
        if not r["ran"] or any(first > start or now - last > timedelta(days=7) for first, last in r["ran"].values()):
            return "", "it did not run for all of that time"
    elif r["first"] > start:
        return "", "its first record is from %s" % day(r["first"])
    return why, ""


def build(logs, clocks, review, wins, now):
    """review: Log of (time, "round" or "escape", item, round) from the review log."""
    rows, proposed, thin = guardrails(logs, wins, now), [], {}
    for r in rows:
        why, why_not = verdict(r, clocks, now)
        if why:
            proposed.append((r["name"], why))
        elif why_not:
            thin.setdefault(why_not, []).append(r["name"])
    sources = [*logs.values(), review]
    return {"changes": changes(logs["land"], review, wins) + [("Cost of the small models", "an estimate: the provider's price for each check, or list price when it gave none", total_cost(logs, wins))],
            "guardrails": rows, "proposed": proposed, "thin": ["%s: %s" % ("%d guardrails" % len(names) if why == CAUGHT else ", ".join(names), why) for why, names in thin.items()],
            "missing": ["%s %s (%s). Not measured there: %s." % (log.name.capitalize(), p.problem, log.source[0], log.source[2]) for log in sources for p in log.parts if p.problem],
            "bad": ["%s%s: %d" % (log.name, p.where, len(p.bad)) for log in sources for p in log.parts if p.bad],
            "ages": [(log.name, [(p.machine, "not read" if p.problem else ("last row " + age(p.last, now) if p.last else "no rows")) for p in log.parts]) for log in sources],
            "clocks": [clock(name, t, now) for name, t in clocks.items()]}


def age(t, now):
    hours = max(0, (now - t).total_seconds() / 3600)
    return "%d min ago" % (hours * 60) if hours < 1 else "%d h ago" % hours if hours < 72 else "%d days ago" % (hours // 24)


def clock(name, t, now):
    """(sentence, whether it needs attention). A log that is quiet is not stale: only the clock, which gets rows every hour, tells."""
    if t is None:
        return "The logs of %s have no clock (%s is missing or empty), so their age is not known." % (name, CLOCK), True
    if now - t > STALE:
        return "The logs of %s are old: the newest row is from %s. This week's counts leave out what happened there since." % (name, age(t, now)), True
    return "The logs of %s run up to %s." % (name, age(t, now)), False


# ---------- the section (pure) ----------

def show(c):
    if c["gap"]:
        return '<span class="small">not measured: %s</span>' % escape(c["gap"])
    return "%s%s" % (escape(str(c["value"])), '<br><span class="small">%s</span>' % escape(c["note"]) if c["note"] else "")


def both_weeks(weeks):
    """This week's number with last week's under it. One gap that holds for both is said once."""
    if weeks is None:
        return "not measured"
    this, last = show(weeks["this"]), show(weeks["last"])
    return this if weeks["this"]["gap"] and this == last or isinstance(weeks["this"]["value"], str) else '%s<br><span class="small">last week:</span> %s' % (this, last)


def guard_table(rows, small):
    out = ['<div class="wrap"><table><tr><th>Guardrail</th><th>Refused</th>%s<th>Let through</th>%s</tr>'
           % (("<th>Flagged only</th>", "<th>How many refusals were right</th><th>Estimated cost this week</th>") if small else ("", ""))]
    for r in rows:
        name = "%s<code>%s</code>%s" % ("%s<br>" % escape(r["what"][0].upper() + r["what"][1:]) if r["what"] else "", escape(r["name"]), " · " + escape(r["off"]) if r["off"] else "")
        cells = [name, both_weeks(r["caught"])]
        if small:
            cells += [both_weeks(r["flagged"])] if not r["sorts"] else ["—"]
        cells += [both_weeks(r["passed"])] if not r["sorts"] else ["—"]
        if small:
            cells += [escape(r["right"] or "no sample"), show(r["cost"])]
        out.append("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in cells))
    return "".join(out) + "</table></div>"


def render(p):
    h = escape
    out = ["<section><h2>How the process did</h2>"]
    out.append("<p>%s</p>" % h(" ".join(text for text, _ in p["clocks"])))
    alarms = [text for text, alarm in p["clocks"] if alarm] + p["missing"] + (["Rows skipped because they could not be read or had a wrong shape: %s." % ", ".join(p["bad"])] if p["bad"] else [])
    if alarms:
        out.append('<div class="card"><strong>Logs this page could not read in full, or that are old</strong><ul>%s</ul></div>' % "".join("<li>%s</li>" % h(m) for m in alarms))
    out.append('<div class="wrap"><table><tr><th>What</th><th>This week</th><th>Last week</th></tr>')
    for label, what, weeks in p["changes"]:
        out.append('<tr><td><strong>%s</strong>%s</td><td>%s</td><td>%s</td></tr>'
                   % (h(label), '<br><span class="small">%s</span>' % h(what) if what else "", show(weeks["this"]), show(weeks["last"])))
    out.append("</table></div>")

    out.append("<h2>Guardrails you could remove</h2>")
    out.append("<ul>%s</ul>" % "".join("<li><code>%s</code> (%s): %s.</li>" % (h(n), h(WHAT.get(n, "no description")), h(why)) for n, why in p["proposed"])
               if p["proposed"] else "<p>None this week.</p>")
    out.append('<p class="small">These are proposals. Nothing is removed unless you decide it. The rule: propose a guardrail when it refused, flagged and let through nothing in 4 weeks, '
               "or when its latest weekly sample holds at least %d refusals and fewer than half were right. <code>%s</code> has its own rule: fewer than %d new findings in its latest %d PRs. "
               "Nothing is proposed when a log for that time is missing, old or not fully readable, or when the check was off. "
               "A guardrail against a rare but serious mistake can be worth keeping with no catch.</p>" % (MIN_SAMPLE, FLAGGER, FLAGGER_NEW, FLAGGER_PRS))
    if p["thin"]:
        out.append('<details><summary>Not proposed, and why</summary><ul class="small">%s</ul></details>' % "".join("<li>%s.</li>" % h(x) for x in p["thin"]))

    ages = "".join("<li>%s. %s</li>" % (h(name[0].upper() + name[1:]), h(", ".join("%s: %s" % pair for pair in parts))) for name, parts in p["ages"])
    small, code = [r for r in p["guardrails"] if r["small"]], [r for r in p["guardrails"] if not r["small"]]
    out.append("<h2>What each guardrail caught and cost</h2><h3>Small models</h3>")
    out.append(guard_table(small, True) if small else "<p>Not measured: no log here names one.</p>")
    out.append("<h3>Checks done by code</h3><p class=\"small\">These call no model, so they have no model cost.</p>")
    out.append(guard_table(code[:TOP], False) if code else "<p>Not measured: no log here names one.</p>")
    if code[TOP:]:
        out.append("<details><summary>%d more that refused less</summary>%s</details>" % (len(code) - TOP, guard_table(code[TOP:], False)))
    out.append('<p class="small">Flagged only: it saw a problem and let the work go on. Let through: the work went on after a refusal, or someone used a logged way past the check; “not measured” means it writes no record of that. '
               "A guardrail that has never refused anything leaves no record, so it is not listed. The agents' time spent on a refusal is not measured.</p>")
    out.append('<details><summary>How old each log is</summary><ul class="small">%s</ul><p class="small">Some logs are quiet for days: an old last row alone does not mean a log is broken.</p></details></section>' % ages)
    return "".join(out)

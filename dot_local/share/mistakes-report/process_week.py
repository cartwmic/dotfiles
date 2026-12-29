"""How the development process did: one section of the page, counted from local logs. No model call.

read_process() reads the logs, build() counts them (pure), render() writes the html (pure). README.md, "How the process did", has the definitions.
The report runs on omarchy and reads its logs. On any other machine it also reads a copy of omarchy's logs: every log is read from both and an event in both counts once.
Every raw row goes through one pick_* function, which checks each field and keeps no free text. A row with a wrong shape is skipped and counted.
Every number passes through figure(): one a log cannot give is a gap (a sentence saying why), never 0, and one that covers a single machine says which.
verdict() alone decides what is proposed for removal, and lacking() whether the evidence for it is complete.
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

WEEK = timedelta(days=7)
QUIET = 4 * WEEK              # a guardrail with no catch for this long can be proposed for removal
MIN_SAMPLE = 20               # fewer graded refusals than this say nothing
PUBLIC, GRADER, FLAGGER = "public-text-check", "utility-sample", "land-flagger"
TOP = 12                      # code guardrails shown before the folded list

# key: (file, its plain name, what it measures). The file sits at the same place under ~/.local/state and under the copy of omarchy's logs, ~/omarchy-state.
# A file the copy does not hold yet reads as "not copied from omarchy".
LOGS = {"land": ("coordinator/actions.jsonl", "the landing log", "what land merged and refused"),
        "guard": ("agent-harness/guard.jsonl", "the refusal log", "refusals by code guardrails"),
        "models": ("agent-ops/agent-check.jsonl", "the small-model log", "small-model checks and their cost"),
        "samples": ("agent-ops/agent-check-utility.jsonl", "the weekly sample log", "which refusals were right"),
        "public": ("public-text-check/log.jsonl", "the public-text log", "checks of public text")}
CLOCK = "agent-ops/workflows.jsonl"      # gets rows every hour on both machines: its last row says how old the logs are, except a copied landing log, which comes on its own (Part.made)
STALE = timedelta(hours=36)
SAMPLE_AGE = timedelta(days=14)          # the sampler runs weekly: an older sample says nothing about the check as it is now
REVIEW = ("agent-traces/emitted/review", "the review log", "review findings and escaped bugs")

# where land refused -> how the page says it. Any other stage in the log reads as "other"
STAGES = {"load": "before the tests: the PR, its description or its review was not ready, or another run had the PR", "review": "in review: a reviewer failed it or did not finish",
          "adjudication": "after review: a finding was upheld and must be fixed", "compose": "in the tests with the latest main",
          "merge": "at the merge itself, or T3 stopped during the try", "other": "at another step", "": "the log does not say where"}
# What each guardrail stops. A rule that is not here still gets its row, under its raw name.
WHAT = {
    "apply": "installing dotfiles that were never tested", "bad-ref": "a PR record for something that is not a PR", "comment-sync": "writing to a page or item with unread comments",
    "credential": "printing files that hold passwords or keys", "disposition-class-left": "marking a finding fixed while the same defect remains elsewhere",
    "docker": "running containers on the desktop instead of the cluster", "gh-surface-missing": "GitHub commands when the safety wrapper is missing",
    "head-runs": "a PR whose latest commit has failing or missing checks", "heavy": "heavy test and build jobs outside the queue",
    "heredoc": "shell text that would run commands by accident", "home_search": "slow searches of the whole home folder",
    "intent-file-missing": "a review with no readable statement of what was asked", "issue_body": "issues with an unchecked description",
    "launch": "starting another agent with a brief that did not pass its check", "key-malformed": "a PR with a badly written work-item line", "key-missing": "a PR with no work item", "kube": "commands aimed at the wrong cluster",
    "live_git": "git changes in a checkout that is in use", "merge": "merging without the required checks", "no-body": "checking a PR description that was not given",
    "no-intent-source": "a review with no record of what was asked", "none-refused": "a PR that claims it needs no work item", "op-shim": "password-manager calls from an agent's shell",
    "placeholder-author": "pushing commits with a blank or made-up author", "plane-key": "a PR whose work item cannot be found", "plane-page-deny": "publishing pages in the wrong place",
    "poll": "waiting in a sleep loop", "pr_body": "a PR with an unchecked description", "public_comment": "public comments that were not checked",
    "raw-claim": "a PR description with an unfilled placeholder", "raw_merge": "merging around land", "rollout": "restarting the agents' own host",
    "shartifact-vouch": "publishing a sign-off page nobody checked", "stash": "git stash, which can take another session's work", "status_write": "writing a commit status",
    "shartifact_switch": "old sharing commands that were replaced", "profile-unknown": "a PR check on a machine whose settings are not installed",
    "ledger-flag-unsupported": "a review option this machine does not support", "import-unsupported": "a PR-record option this machine does not support",
    "log-unwritable": "a report that could not be saved", "usage": "helper commands called with wrong arguments",
    "unverified-assertion": "replies that claim something works with no evidence", "quantitative-show-work": "numbers given with no source or arithmetic",
    "empty-promise": "replies that promise a new way of working with nothing real behind them",
    "unlinked-report": "reports that do not link what they mention", "unvouched-artifact": "sharing a page nobody checked",
    "intent-preservation": "changes that drop something the owner asked for", "churn-judge": "review going in circles", "vouch": "vouching for a page that does not pass its check", "watchdog-triage": "rates how urgent an alert is",
    "quiet-judge": "sorts silent threads into done, waiting or stuck; it refuses nothing", "pragmatism": "changes bigger than the request needs",
    PUBLIC: "private names, paths or secrets in public text", FLAGGER: "a small model that points reviewers at changes that may break the request", GRADER: "grades a sample of refusals as right or wrong; it refuses nothing",
    "other": "rules whose name in the log is not a plain identifier"}

# agent-check.jsonl: what each outcome means. "flagged" let the work go on; "passed" is a second flag after a refusal, which goes through; "" gave no answer.
OUTCOMES = {"refused": "refused", "dodged-retry": "refused", "let-through": "passed", "dodged-retry-exhausted": "passed",
            **dict.fromkeys(("counted", "churn", "warn", "critical", "reassess"), "flagged"),
            **dict.fromkeys(("pass", "pass-retry", "pass-vouched", "pass-backed", "followed-through", "progress", "clear", "info"), "clean"),
            **dict.fromkeys(("error", "error-let-through", "verify-error-let-through", "uncertain", "over-limit", "invalid-arg"), "")}
SORTER, STUCK = "quiet", "handoff"                                   # this action sorts silent threads and never refuses; this answer raises a flag: the thread is stuck
UPKEEP = {"bench", "prepare-rollback", "eval-bridge"}                # not checks
UNNAMED = {"triage": "watchdog-triage"}                              # an action that can leave its rule out -> the rule
ANSWERS = {"refused", "flagged", "passed", "clean", "sorted"}
MODES = ("off", "once", "count", "always", "")
NOTES = {"told", "reseat", "unsourced", "slow", "not-judged"}        # guard.jsonl: what the check on agents' briefs notes there (its refusals name a door, not a rule), a safety check that was slow, and a call of a tool that no guard knows. None is a refusal
# actions.jsonl: every row that land (before and since #2122) and the review command write under these actions. Any other row of theirs is one that cannot be read; other actions are not used here.
STEP = ("ok", "refused")
REPAIR = "caused-by/after-merge"                                    # what a merged repair says of the fault it repairs
LANDED = {"land/load": (*STEP, "started"), "land/flag": (*STEP, "checked", "abstain"), "land/review": (*STEP, "written", "cache-miss", "reused"), "land/adjudication": STEP,
          "land/compose": (*STEP, "tested"), "land/merge": (*STEP, "sending"), "land/cleanup": (*STEP, "deleted", "failed"), "land/land": STEP, "land/after-merge": STEP,
          "land/result": ("merged", "refused"), "owner-override/result": ("approved",), "flag-ruling/review": ("confirmed-new", "duplicate", "dismissed"),
          "review/load": STEP, "review/selection": (*STEP, "reading"), "review/hint": (*STEP, "checked", "abstain"), "review/review": (*STEP, "recorded", "incomplete", "unchanged"), "review/finish": STEP, "review/agent-cases": (*STEP, "started", "nothing"), "review/notice": STEP, "review/circles": (*STEP, "progress", "churn", "uncertain"),
          "review/result": ("reviewed", "incomplete", "refused", "failed", "cancelled"), REPAIR: ("fault", "not-recent", "missing")}
HINTS = (("land/flag", "checked"), ("review/hint", "checked"))       # the rows in which the flagger answered


# ---------- cleaning: raw rows to typed ones (pure) ----------

Guard = namedtuple("Guard", "t name kind model session")                            # kind: as in Check. model: agent-check wrote it, so its own log should have it too
Check = namedtuple("Check", "t name action kind cost off session")                  # kind: a value of OUTCOMES, "sorted", or "mode" (a switch) and "skipped", which are not calls
Sample = namedtuple("Sample", "t name n rate cost days unmatched errors")
Public = namedtuple("Public", "t outcome")
Land = namedtuple("Land", "t kind outcome run repo prs pr begin cost id round positive result cause named look serious reading")    # result: a final row, for the shared reader; else "". cause, named: what a repair says of its fault

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,60}")
CHANGE = re.compile(r"[\w-]+/[\w.-]+#[0-9]+")          # OWNER/REPO#N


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
    return known[known.index(value)]               # ValueError when it is not there


def rule_name(name):
    if not name:
        raise ValueError("no rule")
    return name if NAME.fullmatch(name) else "other"


def may_hold(s):
    """Whether a sample holds a refusal, graded or not. A number it does not give is unknown, and unknown is not none."""
    return s.n > 0 or s.unmatched != 0 or s.errors != 0


def pick_guard(r):
    if text(r, "action") in NOTES:
        return None
    kind = {"refuse": "refused", "deny": "refused", "override": "passed", "allow": "clean", "error": ""}[text(r, "action")]
    rule = text(r, "rule").split(":")[0] or text(r, "door")
    if rule == "merge":
        rule = {"a commit status written by an agent": "status_write", "raw merge outside land": "raw_merge"}.get(r.get("reason"), rule)
    elif rule == "heavy" and text(r, "matched").partition(" ")[0] == "docker":
        rule = "docker"
    elif rule == "pr_body" and "issue-create" in text(r, "effects").split():
        rule = "issue_body"
    row = Guard(when(r["ts"]), rule_name(rule), kind, text(r, "tool") == "agent-check", text(r, "session"))
    if row.model and kind != "refused":
        raise ValueError("agent-check writes only refusals here")
    return row if kind else None          # the guardrail itself broke: not a refusal


def pick_check(r):
    action, rule, outcome, mode = text(r, "action"), text(r, "rule"), text(r, "outcome"), text(r, "mode")
    if action in UPKEEP or rule == "all" or r.get("by_hand"):
        return None
    if action == "confirm":
        one_of(outcome, ("selected", "invalid-arg"))
        return None
    if action == "mode":
        kind = one_of(outcome, ("mode-updated", "mode-reset")) and "mode"
    elif outcome.startswith("skipped-"):
        kind = "skipped"
    elif action == SORTER and outcome != "error":
        kind = "flagged" if outcome == STUCK else "sorted"
    else:
        kind = OUTCOMES[outcome]
    if kind == "mode" and not mode:
        raise ValueError("a switch that does not say its position")
    return Check(when(r["utc"]), rule_name(rule or UNNAMED.get(action, action if kind != "mode" else "")), action, kind, number(r, "cost_usd"), one_of(mode, MODES) == "off", text(r, "session"))


def pick_sample(r):
    one_of(text(r, "action"), (GRADER,))
    n, rate = number(r, "sampled", (int,)), number(r, "upheld_rate")
    if n is None or (rate or 0) > 1 or not 0 < (1 if r.get("window_days") is None else r["window_days"]) <= 366:
        raise ValueError("sample")
    return Sample(when(r["ts"]), rule_name(text(r, "rule")), n, rate, number(r, "cost_usd"), *(number(r, k, (int,)) for k in ("window_days", "unmatched", "errors")))


def pick_public(r):
    return Public(when(r["utc"]), one_of(text(r, "outcome"), ("pass", "not-checked", "refused", "failed", "skipped")))


def pick_land(r):
    """README.md, "Two machines", lists the fields the page needs. pr says which PR was reviewed. Only the flagger's figures need cost_usd, positive, id and the flag-ruling rows."""
    action, stage, outcome = text(r, "action"), text(r, "stage"), text(r, "outcome")
    if action not in ("land", "review", "flag-ruling", "owner-override", "caused-by"):
        return None
    kind, t, run, repo, pr = "%s/%s" % (action, stage), when(r["ts"]), text(r, "run"), text(r, "repo"), number(r, "pr", (int,))
    prs = [pr] if action == "review" else r.get("prs")
    cost, flag, round_, positive = number(r, "cost_usd"), text(r, "id"), number(r, "round", (int,)), r.get("positive")
    if prs is not None and not (isinstance(prs, list) and all(type(p) is int for p in prs)):
        raise ValueError("prs")
    if not (run and repo) or outcome not in LANDED.get(kind, ()) or outcome in ("merged", "approved", "sending") and not prs:
        raise ValueError("a row that does not say what landed")
    if not prs and pr is None and (kind, outcome) != ("land/result", "refused"):          # a refused try counts by itself; any other row counts for its PRs
        raise ValueError("a row that names no PR")
    if kind == "review/review" and outcome in ("recorded", "incomplete") and round_ is None:
        raise ValueError("a review that does not say its round")
    if kind == "flag-ruling/review" and (pr is None or not flag):
        raise ValueError("a flag that does not say where")
    if type(positive) is not bool and (positive is not None or (kind, outcome) == HINTS[1]):
        raise ValueError("an answer that does not say whether it flagged")
    cause, named = text(r, "cause"), r.get("named")
    if action == "caused-by" and (pr is None or type(named) not in (bool, type(None)) or bool(cause) != (outcome == "fault") or cause and not CHANGE.fullmatch(cause)):
        raise ValueError("a repair that does not say which PR it is, or which change caused the fault")
    result = ""
    if stage == "result" and action != "review":
        if not shared_reader().has_evidence(r):          # the shared reader would leave it out without a word
            raise ValueError("a landing without its merge hash, or an override without its card and reason")
        failed = text(r, "failed_stage")
        result = json.dumps({"ts": t.isoformat(), "action": action, "stage": stage, "outcome": outcome, "run": run, "change_id": text(r, "change_id"), "repo": repo, "prs": prs or [],
                  "merge_sha": text(r, "merge_sha"), "card": text(r, "card"), "reason": "given" if r.get("reason") else "",          # never the text of the reason
                  "failed_stage": failed if failed in STAGES else "other"})
    reading = None
    if kind == "review/selection" and outcome == "reading" and r.get("claude_at") and r.get("claude_reset") and number(r, "claude_left") is not None:
        reading = (when(r["claude_at"]), when(r["claude_reset"]), r["claude_left"])
    return Land(t, kind, outcome, run, repo, tuple(prs or ()), pr if stage == "review" or action == "caused-by" else None, t - timedelta(milliseconds=number(r, "duration_ms")), cost or (None if action == "review" else cost), flag, round_, positive, result, cause, named, text(r, "look"), r.get("serious") if type(r.get("serious")) is bool else None, reading)        # no duration is a TypeError: when it began is unknown. The review command writes 0 for a call with no price


PICKS = {"land": pick_land, "guard": pick_guard, "models": pick_check, "samples": pick_sample, "public": pick_public}


# ---------- reading ----------

Machine = namedtuple("Machine", "name root copied", defaults=(False,))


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
    clock: datetime = None                         # the newest row of the machine's hourly log
    problem: str = ""
    rows: list = field(default_factory=list)
    keys: list = field(default_factory=list)       # what identifies each row, in the order of rows
    first: datetime = None
    last: datetime = None
    bad: list = field(default_factory=list)        # one (no earlier than, no later than) per row that was skipped
    made: datetime = None                          # only for a copied landing log: when the copy was made. It then says how old this log is, not the clock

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

    def doubts(self, w):
        """What can be missing from the window although this part covers it."""
        bad, known = sum(low < w[1] and high >= w[0] for low, high in self.bad), self.made or self.clock
        old = "%s was last copied from %s on %s" % (self.log, self.machine, day(self.made)) if self.made else "the logs of %s %s" % (self.machine, "are old" if self.clock else "have no clock")
        return (["%d row%s of %s could not be read%s" % (bad, "" if bad == 1 else "s", self.log, self.where)] if bad else []) + ([old] if not known or w[1] - known > STALE else [])

    def lacks(self, start, now):
        """What this part lacks as evidence for all of the time from start to now, or ""."""
        found = self.gap((start, now)) or "; ".join(self.doubts((start, now)))
        if not found and (self.first >= start or now - (self.made or self.last) > STALE):
            return "%s %s%s" % (self.log, "starts only on " + day(self.first) if self.first >= start else "has nothing newer than " + day(self.last), self.where)
        return found


class Log:
    """One log on every machine it was read from. rows: each event once. A row that two machines both have is one event; equal rows on one machine are several."""

    def __init__(self, source, parts):
        self.source, self.name, self.parts = source, source[1], parts
        found = {}
        for p in parts:
            mine = Counter()
            for key, row in zip(p.keys, p.rows):
                mine[key] += 1
                found.setdefault((key, mine[key]), row)
        self.rows = list(found.values())


def inside(t, w):
    return w[0] <= t < w[1]


def day(t):
    return "%d %s" % (t.day, t.strftime("%b"))


def parse(lines, pick, part, now):
    """Fill part from the lines of a log. pick(row) -> a tuple that starts with a time, or None for a row that is not wanted.
    A row that cannot be read is skipped. It lies between the good row before it and the one after; a last row that was cut off lies between the last good one and now."""
    before, waiting = datetime.min.replace(tzinfo=timezone.utc), 0
    for line in lines:
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            row = pick(raw)
            if row and row[0] > now + timedelta(hours=1):
                raise ValueError("a time that has not come yet")
            # Landing rows are copied cut down, so what the page uses of one identifies it; every one has a run. The other logs are copied whole.
            key = hash(row if isinstance(row, Land) else (text(raw, "action_id"), text(raw, "rule")) if raw.get("action_id") else json.dumps(raw, sort_keys=True))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            waiting += 1
            continue
        if not row:
            continue
        part.bad += [(before, row[0])] * waiting
        before, waiting = row[0], 0
        part.first, part.last = min(part.first or row[0], row[0]), max(part.last or row[0], row[0])
        part.rows.append(row)
        part.keys.append(key)
    part.bad += [(before, now)] * waiting
    return part


def file_lines(machine, name, tail=None):
    """The lines of a file, or of its last bytes."""
    with open(Path(machine.root) / name, "rb") as fh:
        if tail:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - tail))
        yield from (line.decode(errors="replace") for line in fh)


def file_time(machine, name):
    """When a file was last written. A copied landing log is replaced as a whole, so for it this is when the copy was made."""
    return datetime.fromtimestamp((Path(machine.root) / name).stat().st_mtime, timezone.utc)


def read_process(where, now, lines=file_lines, made=file_time):
    """-> {key of LOGS: Log}. lines(machine, file name, tail) gives the lines of one log and made(machine, file name) its age; a test passes its own."""
    parts = {key: [] for key in LOGS}
    for m in where:
        on = " on " + m.name if len(where) > 1 else ""
        try:
            clock = parse(lines(m, CLOCK, 65536), lambda r: (when(r["utc"]),), Part("", ""), now).last      # rows are appended in order: the end is enough
        except OSError:
            clock = None
        for key, source in LOGS.items():
            part = Part(source[1], m.name, on, clock)
            try:
                if key == "land":
                    shared_reader()
                    part.made = made(m, source[0]) if m.copied else None
                parse(lines(m, source[0]), PICKS[key], part, now)
            except FileNotFoundError:
                part.problem = "is not copied from omarchy" if m.copied else "is missing%s" % (on or " on this machine")
            except ImportError:
                part.problem = "cannot be read: the shared reader fleet_sources.py is not installed"
            except OSError as e:
                part = Part(source[1], m.name, on, clock, "cannot be read%s (%s)" % (on, type(e).__name__))
            parts[key].append(part)
    return {key: Log(source, parts[key]) for key, source in LOGS.items()}


def shared_reader():
    """fleet_sources.py, which also reads land's results for fleet-view."""
    if str(READER_DIR) not in sys.path:
        sys.path.append(str(READER_DIR))
    import fleet_sources
    return fleet_sources


# ---------- counting (pure) ----------

def joined(*texts):
    return "; ".join(filter(None, texts))


def cell(value=None, gap="", note=""):
    return {"value": value, "gap": gap, "note": note}


def figure(c, logs, w):
    """Every number on the page passes here: a cell counted from these logs, as far as they can support it for the window. On each machine any one of them is enough.
    When something may be missing, a number says what and a zero becomes a gap."""
    each = [[p for p in parts if not p.gap(w)] for parts in zip(*(log.parts for log in logs))]
    if not any(each):
        return cell(gap="; ".join(p.gap(w) for p in logs[0].parts))
    if c["gap"]:
        return c
    doubts = list(dict.fromkeys(d for parts in each for p in parts for d in p.doubts(w)))
    if doubts and c["value"] in (0, "$0.00", "no PR merged"):
        return {**c, "value": None, "gap": "nothing found, but " + "; ".join(doubts)}
    late = [min(parts, key=lambda p: p.first) for parts in each if parts]
    notes = [c["note"], "" if all(each) else "%s only" % " and ".join(p.machine for p in late),
             *("since %s, when this log starts%s" % (day(p.first), p.where) for p in late if p.first > w[0]), *doubts]
    return {**c, "note": joined(*notes)}


def merged_prs(results):
    """{(repo, pr): the record of its first merge}. An owner override that merged counts as a merge."""
    out = {}
    for rec in sorted(results["merged"], key=lambda r: r["dt"]):
        for pr in rec["prs"]:
            out.setdefault((rec["repo"], pr), rec)
    return out


def median_cell(merged, values, w, unit, lost, note=""):
    """The median over the PRs merged in the window that have a value. lost: the merges that may be missing, in words. note: what else the values leave out."""
    prs = [k for k, t in merged.items() if inside(t, w)]
    known = [values[k] for k in prs if k in values]
    if not prs:
        return cell(gap=lost) if lost else cell("no PR merged")
    if not known:
        return cell(gap=joined("the logs do not have it for any of the %d merged PRs" % len(prs), lost, note))
    return cell(unit(median(known)), note=joined("" if len(known) == len(prs) else "%d of %d PRs; the logs do not have the others" % (len(known), len(prs)), lost, note))


def fmt_minutes(minutes):
    minutes = round(minutes)
    return "%d min" % minutes if minutes < 60 else "%d h %d min" % divmod(minutes, 60)


def changes(land, review, wins):
    """The rows about changes: merges, rounds, time to merge, refusals by stage. -> [(label, definition, {week: cell})]."""
    final = [r.result for r in land.rows if r.result]
    results = shared_reader().parse_actions_lines(final) if final else {"merged": [], "refused": []}
    first = merged_prs(results)
    merged = {k: rec["dt"] for k, rec in first.items()}
    started, tries, unnamed, sent = {}, {}, {}, {}
    for r in land.rows:
        if (r.kind, r.outcome) == ("land/merge", "sending"):                    # land asked GitHub to merge; what came of it is in a later row, or nowhere
            sent.update({(r.repo, p, r.run): r.t for p in r.prs})
        for p in r.prs if r.kind != "owner-override/result" else ():            # an override is neither a review nor a try at landing
            started[r.repo, p] = min(r.begin, started.get((r.repo, p), r.begin))
        new = r.kind == "review/review" and r.look != "first" and r.outcome in ("recorded", "incomplete")                    # a round that is run again keeps its number
        if new or (r.kind, r.outcome) == ("land/review", "written"):            # a review of a batch that does not name its PR counts for none of them
            out = tries if r.pr is not None or len(r.prs) == 1 else unnamed
            for p in r.prs if r.pr is None else (r.pr,):
                if r.t <= merged.get((r.repo, p), r.t):
                    out.setdefault((r.repo, p), set()).add("round %d" % r.round if new else r.run)
    for t, kind, item, round_, _ in review.rows:
        for repo, pr in merged:
            if kind == "round" and item == "%s#%s" % (repo.rsplit("/", 1)[-1], pr) and t <= merged[repo, pr]:
                tries.setdefault((repo, pr), set()).add("log round %s" % round_)
    rounds = {k: len(v) for k, v in tries.items()}
    minutes = {k: (sent.get((*k, first[k]["run"]), t) - started[k]).total_seconds() / 60 for k, t in merged.items() if k in started}
    stages = {name: Counter(r["failed_stage"] for r in results["refused"] if inside(r["dt"], w)) for name, w in wins.items()}

    def by_week(count):
        return {name: figure(count(name, w), [land], w) for name, w in wins.items()}

    def merges(override):
        return by_week(lambda n, w: cell(sum(inside(r["dt"], w) and (r["action"] == "owner-override") == override for r in first.values()), note="" if override else unknown(w)))

    def unknown(w):
        lost = len({(repo, p) for (repo, p, _), t in sent.items() if inside(t, w) and (repo, p) not in merged})
        return "for %d more PR%s a merge was sent, by land or by override, and no final row says that it went through" % (lost, "" if lost == 1 else "s") if lost else ""

    def left_out(w):
        lost = len(set().union(*(runs for k, runs in unnamed.items() if k in merged and inside(merged[k], w))))
        return joined("%d %s with a review that does not say which PR of its batch it was for, not counted" % (lost, "try" if lost == 1 else "tries") if lost else "",
                      *(p.gap(w) or joined(*p.doubts(w)) for p in review.parts))

    def claude_rate(_, w):
        readings = sorted({r.reading for r in land.rows if r.reading and inside(r.reading[0], w)})
        hours = points = 0
        for (start, reset, left), (end, renewal, remaining) in zip(readings, readings[1:]):
            if end > start and end < reset and abs((reset - renewal).total_seconds()) <= 300 and remaining <= left:
                hours += (end - start).total_seconds() / 3600
                points += left - remaining
        return cell("%.2f" % (points / hours), note="%.1f hours measured" % hours) if hours else cell(gap="no paired readings")

    rows = [("PRs merged by land", "land is the command that tests a PR and merges it", merges(False)),
            ("PRs merged by the owner's override", "the owner let them merge past the review", merges(True)),
            ("Claude allowance points per hour", "all account use between review selections within the same renewal period", by_week(claude_rate)),
            ("Review rounds per merged PR", "median whole rounds, excluding first checks of repairs. Includes earlier landing attempts with a new review and rounds in the review log",
             by_week(lambda n, w: median_cell(merged, rounds, w, "{:g}".format, unknown(w), left_out(w)))),
            ("Time to merge", "median; from the start of the first review or the first try at landing, whichever came first, to the merge, by land or by override. How long the PR was open before that is not in these logs",
             by_week(lambda n, w: median_cell(merged, minutes, w, fmt_minutes, unknown(w)))),
            ("Tries at landing that were refused", "one PR can be refused several times", by_week(lambda n, w: cell(sum(stages[n].values()))))]
    for stage in sorted(set().union(*stages.values()), key=lambda s: (-stages["this"][s], -stages["last"][s], s)):
        rows.append(("— " + STAGES[stage], "", by_week(lambda n, w, s=stage: cell(stages[n][s]))))
    return rows


def repairs(land, wins):
    """The rows about faults that got past review, from what land logs of each merged repair. land began to log that later than the rest, and a copy can lack those rows:
    so they are a log of their own here, which starts at its first row on each machine."""
    mine = [r for r in land.rows if r.kind == REPAIR]
    record = Log(land.source, [replace(p, log="the record of repairs", first=min((r.t for r in p.rows if r.kind == REPAIR), default=None)) for p in land.parts])

    def by_week(count):
        return {name: figure(count([r for r in mine if inside(r.t, w)]), [record], w) for name, w in wins.items()}

    def number(outcome):
        return by_week(lambda rows: cell(sum(r.outcome == outcome for r in rows)))

    def seen(rows, field="named"):
        said = [getattr(r, field) for r in rows if r.outcome == "fault"]
        yes, unknown = said.count(True), said.count(None)
        return cell(gap="not known for %d of %d" % (unknown, len(said))) if unknown and not yes else cell(yes, note="not known for %d of them" % unknown if unknown else "")

    return [("Faults that got past review", "merged repairs that name the change that brought the fault in", number("fault")),
            ("Serious faults found after merge", "as classified by the merged repair", by_week(lambda rows: seen(rows, "serious"))),
            ("— a reviewer had named it", "as the repair says", by_week(seen)),
            ("Repairs that do not say which change caused the fault", "merged fixes with no “Caused by” line in the description, or with one that cannot be read", number("missing"))]


def calls(n):
    return "1 call" if n == 1 else "%d calls" % n


def spent(costs, log, w, note=""):
    """What these calls cost. A call with no price is never counted as free."""
    known = [c for c in costs if c is not None]
    if costs and not known:
        return figure(cell(gap="no price logged for %s" % calls(len(costs))), [log], w)
    return figure(cell(dollars(sum(known)), note=joined(note, len(known) < len(costs) and "%s had no price" % calls(len(costs) - len(known)))), [log], w)


def dollars(x):
    return "under $0.01" if 0 < x < 0.01 else "$%.2f" % x


def total_cost(costs, wins):
    """costs: [(log, its rows that are calls)]."""
    out = {}
    for name, w in wins.items():
        total, missing = 0, []
        for log, rows in costs:
            mine = [r.cost for r in rows if inside(r.t, w)]
            c = spent(mine, log, w)
            total += 0 if c["gap"] else sum(x or 0 for x in mine)
            missing += [c["gap"], c["note"] and "%s: %s" % (log.name, c["note"])]
        missing = joined(*missing)
        out[name] = cell(gap=missing) if missing and not total else cell(dollars(total), note=missing and "not all of it: " + missing)
    return out


def guardrails(logs, wins):
    """-> (one row per guardrail and small model that any log names, the cost of all the small models). seen, catches, and samples are what verdict() needs."""
    guard, models, public, samples, land = (logs[key] for key in ("guard", "models", "public", "samples", "land"))
    out = []

    def add(name, sources, state, caught=(), flagged=None, passed=None, small=False, sorts="", **extra):
        """sources: the logs that hold its refusals; the first has its rows. state(row) -> (off, answered) for its own rows, else None.
        The three lists are times; None is something this log cannot say. Only a check done by code leaves no row when it finds nothing."""
        seen = {p.machine: sorted((r.t, *state(r)) for r in p.rows if state(r)) for p in sources[0].parts}
        every = [x for rows in seen.values() for x in rows]
        each = small or name == PUBLIC

        def weeks(times, sources, instead=""):
            cells = {}
            for week, w in wins.items():
                n, ran = sum(inside(t, w) for t in times), any(ok and inside(t, w) for t, _, ok in every)
                gap = "" if n or ran else "it gave no answer in that time" if each else "no record before %s" % day(min(every)[0]) if min(every)[0] >= w[1] else ""
                cells[week] = figure(cell(None if gap else instead or n, gap), sources, w)
            return cells
        off = [p.where for p in sources[0].parts if seen[p.machine] and seen[p.machine][-1][1]]
        out.append({"name": name, "what": WHAT.get(name, ""), "small": small, "sorts": bool(sorts), "caught": weeks(caught, sources, sorts),
                    "flagged": None if flagged is None else weeks(flagged, sources[:1]), "passed": None if passed is None else weeks(passed, sources[:1]),
                    "catches": [*caught, *(flagged or ()), *(passed or ())], "logs": sources, "seen": seen, "each": each, "refusals": [[] for _ in samples.parts], "right": "", "cost": None,
                    "off": "switched off" + ("" if len(off) == sum(map(bool, seen.values())) else " and".join(off)) if off else "", **extra})

    def costs(rows, log, note=""):
        """What the calls of each week cost. The note holds for both weeks and is said once."""
        return {week: spent([r.cost for r in rows if inside(r.t, w)], log, w, note if week == "this" else "") for week, w in wins.items()}

    # agent-check writes each refusal to both logs. One that has its twin (same rule, time and session) in the small-model log is the same event.
    twins = Counter((r.name, r.t, r.session) for r in models.rows if r.kind == "refused")
    by_rule, checks = {}, {}
    for r in models.rows:
        if r.kind != "mode":
            checks.setdefault(r.name, []).append(r)
    for r in guard.rows:
        key = (r.name, r.t, r.session)
        if not r.model:
            by_rule.setdefault(r.name, []).append(r)
        elif r.kind == "refused" and twins[key]:
            twins[key] -= 1
        elif r.kind == "refused":
            checks.setdefault(r.name, []).append(Check(r.t, r.name, "", "refused", None, False, r.session))
    for name, rows in by_rule.items():
        add(name, [guard], lambda r, n=name: (False, False) if r.name == n and not r.model else None, [r.t for r in rows if r.kind == "refused"],
            passed=[r.t for r in rows if r.kind == "passed"] or None)
    if public.rows:
        add(PUBLIC, [public], lambda r: (False, r.outcome in ("pass", "refused")), [r.t for r in public.rows if r.outcome == "refused"],
            passed=[r.t for r in public.rows if r.outcome == "skipped"])

    held = [{(r.name, r.t, r.session) for r in (*m.rows, *g.rows) if r.kind == "refused"} for m, g in zip(models.parts, guard.parts)]      # which refusals each machine has
    called = [r for r in models.rows if r.kind not in ("mode", "skipped")]
    for name, rows in checks.items():
        stop = any(r.action == "stop" for r in rows)
        mine = [r for r in called if (r.action == "stop" if stop else r.name == name)]
        add(name, [models, guard], lambda r, n=name: (r.off, r.kind in ANSWERS) if r.name == n else None, *([r.t for r in rows if r.kind == kind] for kind in ("refused", "flagged", "passed")),
            small=True, refusals=[[r.t for r in rows if r.kind == "refused" and (r.name, r.t, r.session) in mine] for mine in held], sorts="it sorts, it does not refuse" if any(r.action == SORTER for r in rows) else "", cost=costs(mine, models, "shared by all the reply checks" if stop else ""))

    asked = [r for r in land.rows if (r.kind, r.outcome) in HINTS]
    if asked:                                                          # land wrote a ruling on each flag; the review command writes the flag itself, in its hint row
        flags = {(r.repo, r.pr, r.run, r.id): r.t for r in reversed(land.rows) if r.kind == "flag-ruling/review"}
        add(FLAGGER, [land], lambda r: (False, True) if (r.kind, r.outcome) in HINTS else None, flagged=[*flags.values(), *(r.t for r in asked if r.positive)], small=True,
            cost=costs(asked, land), right="not measured")

    for row in out:
        got = {}                                                       # the newest sample on each machine, chosen before a shared one is counted once
        for p in samples.parts:
            for key, r in sorted(zip(p.keys, p.rows), key=lambda kr: kr[1].t):
                if r.name == row["name"]:
                    got[p.machine] = (key, r, p.where)
        row["right"] = row["right"] or "; ".join(sample_text(r, where) for _, r, where in {x[0]: x for x in got.values()}.values())
        row["samples"] = {m: r for m, (_, r, _) in got.items()}
        held = [[s.t for s in p.rows if s.name == row["name"] and may_hold(s)] for p in samples.parts]       # a sample can hold refusals that no log shows
        row["catches"] += sum(held, [])
        row["refusals"] = [logged + sampled for logged, sampled in zip(row["refusals"], held)]
    if samples.rows:
        add(GRADER, [samples], lambda r: (False, True), small=True, sorts="it grades, it does not refuse", cost=costs(samples.rows, samples))
    count = lambda c: c["value"] if isinstance(c["value"], int) else 0  # noqa: E731
    return sorted(out, key=lambda r: (-count(r["caught"]["this"]), -count(r["caught"]["last"]), r["name"])), total_cost([(models, called), (samples, samples.rows), (land, asked)], wins)


def sample_text(r, where=""):
    if not r.n or r.rate is None:
        return "%s on %s%s" % ("%d graded, but not how many were right," % r.n if r.n else "nothing graded", day(r.t), where)
    dates = "sampled on %s" % day(r.t) if r.days is None else "from %s to %s" % (day(r.t - timedelta(days=r.days)), day(r.t))
    return "%d of %d, %s%s" % (round(r.n * r.rate), r.n, dates, where)


def how_chosen(samples):
    """How the sampler (agent_check/usecases/utility_sample.py) picked the graded refusals, in plain words."""
    failed = sum(r.errors for r in samples)
    return ("They were not picked at random: the weekly check takes every refusal of those days for which it can find the corrected reply that followed. "
            "It could not find one for %d%s. A small model graded the refused replies, not a person"
            % (sum(r.unmatched for r in samples), ", and could not grade %d" % failed if failed else ""))


# ---------- what could be removed (pure) ----------

CAUGHT = "it caught something in the last 4 weeks, and no log says how often it was right"
SILENT = "it caught nothing in 4 weeks, but its log cannot show that it ran"


def lacking(r, start, now, logs):
    """The one test of the evidence for a claim about the time from start to now: what is missing on which machine, or "". README.md, "Removal proposals", has it as a table.
    logs: what the claim rests on; the first has the check's own rows."""
    weeks = math.ceil((now - start) / WEEK)        # the period is made up to whole weeks
    start = now - weeks * WEEK

    def faults(i, p):
        yield from (log.parts[i].lacks(start, now) for log in logs)
        mine = r["seen"][p.machine]
        before = [off for t, off, _ in mine if t < start]
        if not before:
            yield "it has no record before %s%s" % (day(start), p.where)
        if before[-1] or any(off for t, off, _ in mine if t >= start):
            yield "it was off for some or all of that time" + p.where
        answered = {min((t - start) // WEEK, weeks - 1) for t, _, ok in mine if ok and t >= start}
        for n in sorted(set(range(weeks)) - answered) if r["each"] else ():
            yield "it gave no answer from %s to %s%s" % (day(start + n * WEEK), day(start + (n + 1) * WEEK), p.where)

    return joined(*(next(filter(None, faults(i, p)), "") for i, p in enumerate(logs[0].parts)))


def sample_fault(s, p, now):
    """Why the newest sample of one machine cannot be used, or "". p: that machine's part of the sample log."""
    since = (s.t if s else now - SAMPLE_AGE, now)
    return p.gap(since) or "; ".join(p.doubts(since)) or ("it has no sample from the last 2 weeks" + p.where if not s or now - s.t > SAMPLE_AGE else
        "its newest sample holds fewer than %d graded refusals%s" % (MIN_SAMPLE, p.where) if s.n < MIN_SAMPLE else
        "its newest sample does not say how it was chosen" + p.where if None in (s.rate, s.days, s.unmatched, s.errors) else "")


def mostly_wrong(r, samples, now):
    """The claim that fewer than half of a small model's refusals were right. -> as verdict(). A machine with no sample supports it only when the check refused nothing there: then there was nothing to sample."""
    newest = [r["samples"].get(p.machine) for p in samples.parts]
    faults = [sample_fault(s, p, now) for s, p in zip(newest, samples.parts)]
    good = {s: p.where for s, p, fault in zip(newest, samples.parts, faults) if not fault}
    if not good:
        return "", joined(*faults)
    start, empty = min(s.t - timedelta(days=s.days) for s in good), ""
    missing = lacking(r, start, now, r["logs"][:1])
    if missing:
        return "", missing
    for i, (p, fault) in enumerate(zip(samples.parts, faults)):
        if fault:
            if any(t >= start for t in r["refusals"][i]):
                return "", "no usable sample covers its refusals since %s: %s" % (day(start), fault)
            if p.doubts((start, now)):                     # a sample that could not be read can hold refusals
                return "", joined(*p.doubts((start, now)))
            empty = ". It refused nothing%s since %s, so there was nothing to sample" % (p.where, day(start))
    if any(round(s.n * s.rate) * 2 >= s.n for s in good):
        return "", "at least half of the refusals in its newest sample were right"
    return "too few of its sampled refusals were right: %s%s. %s" % ("; ".join(sample_text(s, where) for s, where in good.items()), empty, how_chosen(good)), ""


def verdict(r, samples, now):
    """The one place that decides whether a guardrail is proposed for removal. -> (why it is proposed or "", why it is not or "")."""
    if r["sorts"] or r["name"] in ("other", FLAGGER):
        return "", "no log says whether its flags were right" if r["name"] == FLAGGER else ""
    if any(t >= now - QUIET for t in r["catches"]):
        return mostly_wrong(r, samples, now) if r["samples"] and r["small"] else ("", CAUGHT)
    unread = joined(*(d for p in samples.parts for d in p.doubts((now - QUIET, now)))) if r["small"] else ""         # the same
    missing = lacking(r, now - QUIET, now, r["logs"]) or unread or ("" if r["each"] else SILENT)
    return ("", missing) if missing else ("nothing refused, flagged or let through in 4 weeks", "")


def build(logs, review, wins, now):
    """review: the Log of the review log."""
    (rows, cost), proposed, thin = guardrails(logs, wins), [], {}
    for r in rows:
        why, why_not = verdict(r, logs["samples"], now)
        if why:
            proposed.append((r["name"], why))
        elif why_not:
            thin.setdefault(why_not, []).append(r["name"])
    silent = thin.pop(SILENT, [])
    sources = [*logs.values(), review]
    return {"changes": [*changes(logs["land"], review, wins), *repairs(logs["land"], wins),
                        ("Cost of the small models", "an estimate: the provider's price for each check, or list price when it gave none", cost)],
            "guardrails": rows, "proposed": proposed, "silent": silent, "thin": ["%s: %s" % ("%d guardrails" % len(names) if why == CAUGHT else ", ".join(names), why) for why, names in thin.items()],
            "missing": ["%s %s (%s). Not measured there: %s." % (log.name.capitalize(), p.problem, log.source[0], log.source[2]) for log in sources for p in log.parts if p.problem],
            "bad": ["%s%s: %d" % (log.name, p.where, len(p.bad)) for log in sources for p in log.parts if p.bad],
            "ages": [(log.name, [(p.machine, "not read" if p.problem else ("last row " + age(p.last, now) if p.last else "no rows")) for p in log.parts]) for log in sources],
            "clocks": [*(clock(p.machine, p.clock, now) for p in logs["land"].parts), *(copy_age(p, now) for p in logs["land"].parts if p.made)]}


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


def copy_age(p, now):
    """As clock(), for a landing log that was copied. Fresh or old, the page says up to when it runs."""
    old = now - p.made > STALE
    return "%s%s of %s was last copied %s: what landed or was reviewed there since is not counted." % (p.log[0].upper(), p.log[1:], p.machine, age(p.made, now)), old


# ---------- the section (pure) ----------

def show(c):
    if c["gap"]:
        return '<span class="small">not measured: %s</span>' % escape(joined(c["gap"], c["note"]))
    return "%s%s" % (escape(str(c["value"])), '<br><span class="small">%s</span>' % escape(c["note"]) if c["note"] else "")


def both_weeks(weeks):
    """This week's number with last week's under it. One gap that holds for both is said once."""
    if weeks is None:
        return "not measured"
    this, last = show(weeks["this"]), show(weeks["last"])
    return this if weeks["this"]["gap"] and this == last else '%s<br><span class="small">last week:</span> %s' % (this, last)


def guard_table(rows, small):
    out = ['<div class="wrap"><table><tr><th>Guardrail</th><th>Refused</th>%s<th>Let through</th>%s</tr>'
           % (("<th>Flags sent for review</th>", "<th>How many refusals were right</th><th>Estimated cost</th>") if small else ("", ""))]
    for r in rows:
        name = "%s<code>%s</code>%s" % ("%s<br>" % escape(r["what"][0].upper() + r["what"][1:]) if r["what"] else "", escape(r["name"]), " · " + escape(r["off"]) if r["off"] else "")
        cells = [name, show(r["caught"]["this"]) if r["sorts"] else both_weeks(r["caught"])]
        if small:
            cells += ["—" if r["sorts"] and r["flagged"] is None else both_weeks(r["flagged"])]
        cells += [both_weeks(r["passed"])] if not r["sorts"] else ["—"]
        if small:
            cells += [escape(r["right"] or "no sample"), both_weeks(r["cost"])]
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
    if p["silent"]:
        out.append("<p>Caught nothing in 4 weeks, but not proposed: %s. Their log gets a row only when they stop something, so it cannot show that they ran.</p>" % ", ".join("<code>%s</code>" % h(n) for n in p["silent"]))
    out.append('<p class="small">These are proposals. Nothing is removed unless you decide it. The rule: propose a guardrail that logs each check when it refused, flagged and let through nothing in 4 weeks, '
               "and no weekly sample from that time holds a refusal, or when its newest weekly sample holds at least %d graded refusals and fewer than half were right. "
               "The evidence must be complete on every machine: logs that are up to date, fully readable and start before that time, and an answer in every week with no time off. A machine where the check refused nothing needs no sample. "
               "A guardrail against a rare but serious mistake can be worth keeping with no catch.</p>" % MIN_SAMPLE)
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
    out.append('<p class="small">Flags sent for review: it raised a flag and did not itself refuse. The flag does not say how the work ended. Let through: the work went on after a refusal, or someone used a logged way past the check; “not measured” means it writes no record of that. '
               "A guardrail that has never refused anything leaves no record, so it is not listed. The agents' time spent on a refusal is not measured.</p>")
    out.append('<details><summary>How old each log is</summary><ul class="small">%s</ul><p class="small">Some logs are quiet for days: an old last row alone does not mean a log is broken.</p></details></section>' % ages)
    return "".join(out)

"""How the development process did: one section of the weekly page, counted from local logs. No model call.

read_process() reads the logs, build() counts them (pure), render() writes the html (pure). README.md, "How the process did", has the definitions.
The report runs on the pod, which also holds a daily copy of omarchy's logs: every log is read from both and a row in both counts once.
Two rules hold everywhere here. A number a log cannot give is a gap (a sentence saying why), never 0, and one that covers a single machine says which.
Only counts, rule names and dates leave this file: no reason, command or message text from a log is kept.
"""
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from statistics import median

READER_DIR = Path(__file__).resolve().parent.parent / "agent-harness/workflow_clients"   # fleet_sources.py: the shared reader of land's results

QUIET = timedelta(days=28)    # a guardrail with no catch for this long is proposed for removal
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
REVIEW = ("agent-traces/emitted/review", "the review log", "review findings and escaped bugs")

STAGES = {"load": "before review: the PR or its description was not ready", "review": "during review: a reviewer failed it or did not finish",
          "adjudication": "after review: a finding was upheld and must be fixed", "compose": "while testing it together with the latest main",
          "merge": "at the merge itself", "other": "at a step the log does not name", "stage not logged": "the log does not say at which stage"}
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
    "intent-preservation": "changes that drop something the owner asked for", "churn-judge": "review going in circles", "watchdog-triage": "rates how urgent an alert is",
    "quiet-judge": "sorts silent threads into done, waiting or stuck; it refuses nothing", "pragmatism": "changes bigger than the request needs",
    PUBLIC: "private names, paths or secrets in public text", FLAGGER: "points reviewers at changes that may break the request", GRADER: "grades a sample of refusals as right or wrong; it refuses nothing"}

# agent-check.jsonl: which outcomes of each action are a catch. An action that only sorts has none. Actions that are upkeep, not checks, are left out.
CATCHES = {"stop": {"refused"}, "intent": {"refused"}, "churn": {"churn"}, "triage": {"warn", "critical"}, "pragmatism": {"reassess"}, "quiet": None}
UPKEEP = {"mode", "bench", "prepare-rollback", "eval-bridge"}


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
    """One log on one machine. where: " on the pod" when two machines are read, else empty. rows leaves out what another machine's part already has."""
    log: str
    machine: str
    where: str = ""
    problem: str = ""
    rows: list = field(default_factory=list)
    first: datetime = None
    last: datetime = None
    bad: int = 0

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
    """One log on every machine it was read from. rows: small tuples (time, ...), each row once."""

    def __init__(self, source, parts):
        self.source, self.name, self.parts = source, source[1], parts
        self.rows = [r for p in parts for r in p.rows]

    def gap(self, w):
        """Why no machine can say anything about the window, or "" when at least one can."""
        gaps = [p.gap(w) for p in self.parts]
        return "" if "" in gaps else "; ".join(gaps)

    def scope(self, w):
        """The machines a number covers, when it does not cover them all."""
        have = [p.machine for p in self.parts if not p.gap(w)]
        return "" if len(have) in (0, len(self.parts)) else "%s only" % " and ".join(have)

    def covers(self, start, w):
        return all(not p.gap(w) and p.first <= start for p in self.parts)

    def within(self, w):
        return [r for r in self.rows if w[0] <= r[0] < w[1]]


def day(t):
    return "%d %s" % (t.day, t.strftime("%b"))


def when(text):
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def parse(lines, pick, part, seen=None):
    """Fill part from lines. pick(row) -> a tuple that starts with a time, or None for a row that is not wanted.
    seen: Counter of the lines another machine gave; a line found there is one row in both files, so it is not counted again. -> Counter of these lines.
    A last line that does not parse was cut off by a copy or a write in progress: it is skipped."""
    mine, broken = Counter(), False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        part.bad += broken
        broken = False
        try:
            got = pick(json.loads(line))
        except (ValueError, TypeError, KeyError, AttributeError):
            broken = True
            continue
        if not got:
            continue
        part.first, part.last = min(part.first or got[0], got[0]), max(part.last or got[0], got[0])
        key = hash(line)
        mine[key] += 1
        if not seen or mine[key] > seen[key]:
            part.rows.append(got)
    return mine


def read_log(where, key, pick):
    """One log from every machine -> Log."""
    source, parts, seen = LOGS[key], [], None
    for m in where:
        on = " on " + m.name if len(where) > 1 else ""
        part = Part(source[1], m.name, on)
        try:
            with open(Path(m.root) / source[0], errors="replace") as fh:
                seen = parse(fh, pick, part, seen)
        except FileNotFoundError:
            part.problem = "is not copied from omarchy" if m.copied else "is missing%s" % (on or " on this machine")
        except OSError as e:
            part.problem = "cannot be read%s (%s)" % (on, type(e).__name__)
        parts.append(part)
    return Log(source, parts)


def last_time(path):
    """The time of the newest row in a workflow log, or None. Rows are appended in order, so the end of the file is enough."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - 65536))
            tail = fh.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    part = Part("", "")
    parse(tail, lambda r: (when(r["utc"]),), part)
    return part.last


def pick_guard(r):
    if r["action"] == "error":          # the guardrail itself broke: not a refusal
        return None
    return when(r["ts"]), str(r["rule"]).split(":")[0], r["action"], r.get("tool") == "agent-check"


def pick_model(r):
    if r["action"] in UPKEEP or r.get("rule") == "all":
        return None
    return when(r["utc"]), r.get("rule") or r["action"], r["action"], r["outcome"], float(r.get("cost_usd") or 0), r.get("mode") == "off"


def pick_sample(r):
    return when(r["ts"]), r["rule"], int(r["sampled"]), r["upheld_rate"], float(r.get("cost_usd") or 0), r.get("window_days"), r.get("unmatched"), r.get("errors") or 0


def pick_public(r):
    return when(r["utc"]), r["outcome"]


def pick_land(r):
    """The rows the shared reader leaves out: when each try began, which tries wrote a new review, and the flagger. The results come from the shared reader.
    ts, action, stage, outcome, run, repo, prs and duration_ms are enough for the changes table. pr says which PR of a batch was reviewed; without it, all of them.
    Only the flagger's row needs cost_usd, id and the flag-ruling rows."""
    if r.get("action") not in ("land", "flag-ruling"):
        return None
    t = when(r["ts"])
    return (t, "%s/%s" % (r.get("action"), r.get("stage")), r.get("outcome"), str(r.get("run")), str(r.get("repo")), tuple(r.get("prs") or ()), r.get("pr"),
            t - timedelta(milliseconds=r.get("duration_ms") or 0), r.get("cost_usd"), r.get("id"))


def flagger_log(land):
    """The landing log as the flagger's row sees it. A file cut down to landings has no flagger costs or rulings, and must not read as "it found nothing"."""
    parts = []
    for p in land.parts:
        whole = not p.rows or any(r[1] == "land/flag" and r[8] is not None for r in p.rows)
        parts.append(replace(p, rows=p.rows if whole else [], problem=p.problem or ("" if whole else "has no land-flagger costs%s" % p.where)))
    return Log(land.source, parts)


def pick_result(r):
    """A final landing row, kept whole for the shared reader."""
    return (when(r["ts"]), json.dumps(r)) if r.get("stage") == "result" else None


def read_results(where):
    """land's merges and refusals through the shared reader (fleet_sources.py). -> (results, problem)."""
    if str(READER_DIR) not in sys.path:
        sys.path.append(str(READER_DIR))
    try:
        import fleet_sources
    except ImportError:
        return {"merged": [], "refused": []}, "cannot be read: the shared reader fleet_sources.py is not installed"
    return fleet_sources.parse_actions_lines([r[1] for r in read_log(where, "land", pick_result).rows]), ""


def read_process(where):
    """-> (logs, land's results, {machine name: time of its clock's last row}) for build()."""
    results, problem = read_results(where)
    picks = {"land": pick_land, "guard": pick_guard, "models": pick_model, "samples": pick_sample, "public": pick_public}
    logs = {key: read_log(where, key, pick) for key, pick in picks.items()}
    if problem:
        logs["land"] = Log(LOGS["land"], [Part(p.log, p.machine, p.where, p.problem or problem) for p in logs["land"].parts])
    return logs, results, {m.name: last_time(Path(m.root) / CLOCK) for m in where}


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
    prs = [k for k, t in merged.items() if w[0] <= t < w[1]]
    known = [values[k] for k in prs if k in values]
    if not prs:
        return cell("no PR merged")
    if not known:
        return cell(gap="the logs do not have it for any of the %d merged PRs" % len(prs))
    return cell(unit(median(known)), note="" if len(known) == len(prs) else "%d of %d PRs; the logs do not have the others" % (len(known), len(prs)))


def fmt_minutes(minutes):
    minutes = round(minutes)
    return "%d min" % minutes if minutes < 60 else "%d h %d min" % divmod(minutes, 60)


def changes(land, results, review, wins):
    """The rows about changes: merges, rounds, time to merge, refusals by stage, escaped bugs. -> [(label, definition, {week: cell})]."""
    first = merged_prs(results)
    merged = {k: rec["dt"] for k, rec in first.items()}
    started, tries = {}, {}
    for t, kind, outcome, run, repo, prs, pr, begin, _cost, _id in land.rows:
        for p in prs:
            started[repo, p] = min(begin, started.get((repo, p), begin))
        for p in (prs if pr is None else (pr,)) if kind == "land/review" and outcome == "written" else ():
            if t <= merged.get((repo, p), t):
                tries.setdefault((repo, p), set()).add(run)
    for t, kind, item, round_ in review.rows:
        for repo, pr in merged:
            if kind == "round" and item == "%s#%s" % (repo.rsplit("/", 1)[-1], pr) and t <= merged[repo, pr]:
                tries.setdefault((repo, pr), set()).add("log round %s" % round_)
    rounds = {k: len(v) for k, v in tries.items()}
    minutes = {k: (t - started[k]).total_seconds() / 60 for k, t in merged.items() if k in started}
    stages = {name: Counter(r["failed_stage"] or "stage not logged" for r in results["refused"] if w[0] <= r["dt"] < w[1]) for name, w in wins.items()}

    def by_week(count):
        out = {}
        for name, w in wins.items():
            gap = land.gap(w)
            late = ["since %s, when this log starts%s" % (day(p.first), p.where) for p in land.parts if not p.gap(w) and p.first > w[0]]
            out[name] = cell(gap=gap) if gap else noted(count(name, w), land.scope(w), *late)
        return out

    def merges(override):
        return by_week(lambda n, w: cell(sum(w[0] <= r["dt"] < w[1] and (r["action"] == "owner-override") == override for r in first.values())))

    rows = [("PRs merged by land", "they passed its review", merges(False)),
            ("PRs merged by the owner's override", "the owner let them merge past the review", merges(True)),
            ("Review rounds per merged PR", "median; a round is one try at landing in which a reviewer wrote a new review, or one round in the review log",
             by_week(lambda n, w: median_cell(merged, rounds, w, "{:g}".format))),
            ("Time to merge", "median; from the start of the first try at landing the PR to its merge, by land or by override. How long the PR was open before that is not in these logs",
             by_week(lambda n, w: median_cell(merged, minutes, w, fmt_minutes))),
            ("Tries at landing that were refused", "one PR can be refused several times", by_week(lambda n, w: cell(sum(stages[n].values()))))]
    for stage in sorted(set().union(*stages.values()), key=lambda s: (-stages["this"][s], -stages["last"][s], s)):
        rows.append(("— " + stage, STAGES.get(stage, ""), by_week(lambda n, w, s=stage: cell(stages[n][s]))))
    return rows + [("Escaped bugs", "defects found after a change passed review, each written into the review log by hand", escapes(review, wins))]


def escapes(review, wins):
    """Escapes are written by hand, so a long silence means nobody records them, not that there are none."""
    times = [t for t, kind, _, _ in review.rows if kind == "escape"]
    silent = "" if any(t >= wins["this"][1] - QUIET for t in times) else "nobody has recorded one %s" % ("since " + day(max(times)) if times else "in the review log")
    out = {}
    for name, w in wins.items():
        gap = review.gap(w) or silent
        out[name] = cell(gap=gap) if gap else cell(sum(w[0] <= t < w[1] for t in times), note=review.scope(w))
    return out


def guardrails(logs, results, wins, now):
    """One row per guardrail and small model that any log names."""
    guard, models, public, flagger = logs["guard"], logs["models"], logs["public"], flagger_log(logs["land"])
    quiet = (now - QUIET, now + timedelta(seconds=1))
    out = []

    def add(name, log, catches, small, sorts="", **extra):
        """catches: the times it refused or flagged. sorts: for one that never refuses, what it does instead."""
        first = extra.pop("first")
        caught = {}
        for week, w in wins.items():
            why = log.gap(w) or ("" if first < w[1] else "no record before %s" % day(first))
            caught[week] = cell(gap=why) if why else cell(sorts or sum(w[0] <= t < w[1] for t in catches), note="" if sorts else log.scope(w))
        covered = first <= quiet[0] and log.covers(quiet[0], wins["this"])
        out.append({"name": name, "what": WHAT.get(name, ""), "small": small, "caught": caught, "covered": covered,
                    "catches": sum(quiet[0] <= t < quiet[1] for t in catches), "sorts": bool(sorts), "off": False, "right": "", "scope": log.scope(wins["this"]), "bypassed": None, "cost": None, **extra})

    def dollars(log, amount, text="$%.2f"):
        """This week's cost from one log, with the machine it covers when that is not all of them."""
        if log.gap(wins["this"]):
            return "not measured"
        scope = log.scope(wins["this"])
        return text % amount + (", " + scope if scope else "")

    def this_week(rows, at):
        return sum(r[at] or 0 for r in rows if wins["this"][0] <= r[0] < wins["this"][1])

    def off(name):
        """Switched off on every machine that ran it."""
        last = [max((r for r in p.rows if r[1] == name), key=lambda r: r[0], default=None) for p in models.parts]
        return all(r[5] for r in last if r)

    stop_cost = sum(r[4] for r in models.within(wins["this"]) if r[2] == "stop")
    by_rule = {}
    for r in models.rows:
        by_rule.setdefault(r[1], []).append(r)
    for name, rows in by_rule.items():
        action = rows[-1][2]
        wanted = CATCHES.get(action, {"refused"})
        cost = dollars(models, stop_cost, "$%.2f shared by all the reply checks") if action == "stop" else dollars(models, this_week(rows, 4))
        add(name, models, [r[0] for r in rows if wanted and r[3] in wanted], True, sorts="" if wanted else "it sorts, it does not refuse",
            first=min(r[0] for r in rows), off=off(name), cost=cost)

    by_rule = {}
    for r in guard.rows:
        if not (r[3] and r[1] in {x["name"] for x in out}):          # agent-check writes its refusals to both logs: count them once
            by_rule.setdefault(r[1], []).append(r)
    for name, rows in by_rule.items():
        ways_past = [r[0] for r in rows if r[2] == "override"]
        gap = guard.gap(wins["this"])
        add(name, guard, [r[0] for r in rows if r[2] in ("refuse", "deny")], rows[-1][3], first=min(r[0] for r in rows),
            bypassed=sum(wins["this"][0] <= t < wins["this"][1] for t in ways_past) if ways_past and not gap else None,
            cost="not measured" if rows[-1][3] else None)

    if public.rows:
        gap = public.gap(wins["this"])
        add(PUBLIC, public, [r[0] for r in public.rows if r[1] == "refused"], False, first=min(r[0] for r in public.rows),
            bypassed=None if gap else sum(r[1] == "skipped" for r in public.within(wins["this"])))

    flag_rows = [r for r in flagger.rows if r[1] == "land/flag"]
    if flag_rows:
        flags = {}
        for r in flagger.rows:
            if r[1] == "flag-ruling/review":
                seen = flags.setdefault((r[3], r[6], r[9]), [r[0], False])
                seen[1] = seen[1] or r[2] == "confirmed-new"
        new, prs = sum(f[1] for f in flags.values()), len({(r[4], r[6]) for r in flag_rows if r[2] == "checked"})
        add(FLAGGER, flagger, [f[0] for f in flags.values()], True, first=min(r[0] for r in flag_rows),
            right="%d of %d found something the reviewers had not" % (new, len(flags)) if flags else "",
            cost=dollars(flagger, this_week(flag_rows, 8)), prs=prs, new=new)

    samples = logs["samples"]
    latest = {}                                                       # rule -> {machine: its latest sample}
    for part in samples.parts:
        for r in sorted(part.rows, key=lambda r: r[0]):
            if quiet[0] <= r[0] < quiet[1] and r[2] and r[3] is not None:
                latest.setdefault(r[1], {})[part.machine] = r
    for row in out:
        got = latest.get(row["name"])
        if got:
            right, n, scope = sum(round(r[2] * r[3]) for r in got.values()), sum(r[2] for r in got.values()), samples.scope(quiet)
            row.update(right="%d of %d sampled, %s%s" % (right, n, day(max(r[0] for r in got.values())), ", " + scope if scope else ""), sample=(right, n), chosen=how_chosen(got.values()))
    if samples.rows:
        add(GRADER, samples, [], True, sorts="it grades, it does not refuse", first=min(r[0] for r in samples.rows),
            cost=dollars(samples, this_week(samples.rows, 4)))
    count = lambda c: c["value"] if isinstance(c["value"], int) else 0  # noqa: E731
    return sorted(out, key=lambda r: (-count(r["caught"]["this"]), -count(r["caught"]["last"]), r["name"]))


def how_chosen(samples):
    """How the graded refusals were picked, in plain words. The method is the sampler's own (agent_check/usecases/utility_sample.py); the numbers are in its log rows."""
    if any(r[5] is None or r[6] is None for r in samples):
        return "The log does not say how they were chosen."
    missed, failed = sum(r[6] for r in samples), sum(r[7] for r in samples)
    return ("They were not picked at random: the weekly check takes every refusal of the last %d days for which it can find the corrected reply that followed. "
            "It could not find one for %d%s. A small model graded the refused replies, not a person"
            % (max(r[5] for r in samples), missed, ", and could not grade %d" % failed if failed else ""))


def proposals(rows, now):
    """The removal rule printed on the page. -> (proposed [(name, why)], what there is too little data for [sentence])."""
    proposed, thin = [], []
    live = [r for r in rows if not r["off"]]
    for r in live:
        right, n = r.get("sample", (0, 0))
        if n >= MIN_SAMPLE and right * 2 < n:
            proposed.append((r["name"], "only %d of %d sampled refusals were right. %s" % (right, n, r["chosen"].rstrip("."))))
        elif not r["sorts"] and r["covered"] and not r["catches"]:
            proposed.append((r["name"], "no catch in 4 weeks"))
        if r["name"] == FLAGGER and r["new"] < FLAGGER_NEW:
            if r["prs"] >= FLAGGER_PRS:
                proposed.append((FLAGGER, "%d new findings in %d PRs" % (r["new"], r["prs"])))
            else:
                thin.append("%s has checked %d PRs; its own rule needs %d." % (FLAGGER, r["prs"], FLAGGER_PRS))
    young = [r for r in live if not r["sorts"] and not r["covered"] and not r["catches"]]
    if young:
        thin.append("%d with no catch in the last 4 weeks do not have 4 full weeks of log from every machine, so the no-catch rule does not apply yet: %s."
                    % (len(young), ", ".join(r["name"] for r in young)))
    small = [r for r in live if 0 < r.get("sample", (0, 0))[1] < MIN_SAMPLE]
    if small:
        thin.append("Too few sampled refusals to judge: %s." % ", ".join(r["name"] for r in small))
    unsampled = sum(1 for r in live if not r["sorts"] and "sample" not in r and r["name"] != FLAGGER)
    if unsampled:
        thin.append("For %d no log says which refusals were right, so only the no-catch rule can propose them." % unsampled)
    return proposed, thin


def build(logs, results, clocks, review, wins, now):
    """review: Log of (time, "round" or "escape", item, round) from the review log."""
    rows = guardrails(logs, results, wins, now)
    proposed, thin = proposals(rows, now)
    sources = [*logs.values(), review]
    cost = {}
    for name, w in wins.items():
        parts = [(logs["models"], 4), (logs["samples"], 4), (flagger_log(logs["land"]), 8)]
        gaps = [log.gap(w) for log, _ in parts if log.gap(w)]
        total = sum(r[i] or 0 for log, i in parts for r in log.within(w))
        partial = ["%s covers %s" % (log.name, log.scope(w)) for log, _ in parts if log.scope(w)]
        cost[name] = cell(gap="; ".join(gaps)) if len(gaps) == len(parts) else cell("$%.2f" % total, note="not all of it: " + "; ".join(gaps + partial) if gaps + partial else "")
    return {"changes": changes(logs["land"], results, review, wins) + [("Cost of the small models", "list price of every check they made", cost)],
            "guardrails": rows, "proposed": proposed, "thin": thin,
            "missing": ["%s %s (%s). Not measured there: %s." % (log.name.capitalize(), p.problem, log.source[0], log.source[2]) for log in sources for p in log.parts if p.problem],
            "bad": ["%s%s: %d" % (log.name, p.where, p.bad) for log in sources for p in log.parts if p.bad],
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


def guard_table(rows):
    out = ['<div class="wrap"><table><tr><th>Guardrail</th><th>Refused or flagged this week</th><th>Last week</th><th>How many were right</th><th>Logged ways past it this week</th><th>Cost this week</th></tr>']
    for r in rows:
        label = "%s<code>%s</code>%s" % ("%s<br>" % escape(r["what"][0].upper() + r["what"][1:]) if r["what"] else "", escape(r["name"][:60]), " · switched off" if r["off"] else "")
        out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                   % (label, show(r["caught"]["this"]), show(r["caught"]["last"]), escape(r["right"] or "no sample"),
                      "not measured" if r["bypassed"] is None else escape(", ".join(x for x in (str(r["bypassed"]), r["scope"]) if x)), escape(r["cost"] or "no model")))
    return "".join(out) + "</table></div>"


def render(p):
    h = escape
    out = ["<section><h2>How the process did</h2>"]
    out.append("<p>%s</p>" % h(" ".join(text for text, _ in p["clocks"])))
    alarms = [text for text, alarm in p["clocks"] if alarm] + p["missing"]
    if alarms:
        out.append('<div class="card"><strong>Logs this page could not read, or that are old</strong><ul>%s</ul></div>' % "".join("<li>%s</li>" % h(m) for m in alarms))
    out.append('<div class="wrap"><table><tr><th>What</th><th>This week</th><th>Last week</th></tr>')
    for label, what, weeks in p["changes"]:
        out.append('<tr><td><strong>%s</strong>%s</td><td>%s</td><td>%s</td></tr>'
                   % (h(label), '<br><span class="small">%s</span>' % h(what) if what else "", show(weeks["this"]), show(weeks["last"])))
    out.append("</table></div>")

    out.append("<h2>Guardrails you could remove</h2>")
    out.append("<ul>%s</ul>" % "".join("<li><code>%s</code> (%s): %s.</li>" % (h(n), h(WHAT.get(n, "no description")), h(why)) for n, why in p["proposed"])
               if p["proposed"] else "<p>None this week.</p>")
    out.append('<p class="small">These are proposals. Nothing is removed unless you decide it. The rule: propose a guardrail when it caught nothing in 4 weeks, '
               "or when at least %d of its refusals were sampled and fewer than half were right. <code>%s</code> has its own rule: fewer than %d new findings in %d PRs. "
               "A guardrail against a rare but serious mistake can be worth keeping with no catch.</p>" % (MIN_SAMPLE, FLAGGER, FLAGGER_NEW, FLAGGER_PRS))
    if p["thin"]:
        out.append('<p class="small">Too little data: %s</p>' % h(" ".join(p["thin"])))

    ages = "".join("<li>%s. %s</li>" % (h(name[0].upper() + name[1:]), h(", ".join("%s: %s" % pair for pair in parts))) for name, parts in p["ages"])
    small, code = [r for r in p["guardrails"] if r["small"]], [r for r in p["guardrails"] if not r["small"]]
    out.append("<h2>What each guardrail caught and cost</h2><h3>Small models</h3>")
    out.append(guard_table(small) if small else "<p>Not measured: no log here names one.</p>")
    out.append("<h3>Checks done by code</h3>")
    out.append(guard_table(code[:TOP]) if code else "<p>Not measured: no log here names one.</p>")
    if code[TOP:]:
        out.append("<details><summary>%d more that refused less</summary>%s</details>" % (len(code) - TOP, guard_table(code[TOP:])))
    out.append('<p class="small">A guardrail that has never refused anything leaves no record, so it is not listed. “Not measured” under ways past means the guardrail writes no record when someone gets past it. '
               "Cost is what the model calls cost; the agents' time spent on a refusal is not measured.%s</p>"
               % (" Lines that could not be read: %s." % h(", ".join(p["bad"])) if p["bad"] else ""))
    out.append('<details><summary>How old each log is</summary><ul class="small">%s</ul><p class="small">Some logs are quiet for days: an old last row alone does not mean a log is broken.</p></details></section>' % ages)
    return "".join(out)

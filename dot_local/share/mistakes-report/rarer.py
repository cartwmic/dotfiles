"""Do failures get rarer?: the first section of the page. No model call. README.md, "Do failures get rarer?", has the definitions.

section() reads the board (plane-item), the agents' case runs (a log) and GitHub (gh); everything between those reads and the html is pure.
Refusals are counted by process_week.guardrails(), so a number here is the number in the guardrail tables, with the same "not measured".
"""
import json
import os
import re
import subprocess
import time
from collections import Counter, namedtuple
from datetime import timedelta
from html import escape

import process_week as pw

REPO = "cartwmic/dotfiles"
NEEDED = 10                   # changes in a row that only added tests, before the owner is asked
LISTED = 1000                 # merged PRs that are asked of GitHub, newest first
CALL_SECONDS = 60             # one call of plane-item or gh
BOARD_SECONDS = 300           # after this no further item is read: the whole report has 15 minutes
BUSY_SECONDS, PAUSES = 61, 5  # Plane answers 60 requests a minute and reading one item takes several: wait a minute when it says so, this many times in one run
CASES = (pw.CLOCK, "the agents' case log", "how agents did on their cases")

COUNTED = re.compile(r"Counted by: (?:(guard|agent-check) (\S+?)|(seen))(\. Harm: high)?\.?")
FINISHED_AT = re.compile(r"Happened (\d+) times in the week it was finished\.")
HAS_CASE = re.compile(r"Has a case: \S.*")
GIVEN = "Given to:"
SEEN = re.compile(r"Seen again(?: \((\d{1,4})\))?:")
DONE = "What the owner now has, checked against their words:"      # plane-item writes this comment when it finishes an item; `show` gives no other date for that
SIGNED = "Closed by the owner:"
DECIDES = "The owner decides whether this goes on."


class Unread(Exception):
    """The board or GitHub could not be read. The text goes to the run record, never to the page."""


# ---------- the edges ----------

def call(cmd):
    """The JSON that a command prints."""
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=CALL_SECONDS, stdin=subprocess.DEVNULL, env={**os.environ, "GH_CALLER": "mistakes-report"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unread("%s: %s" % (cmd[0], type(e).__name__)) from e
    if done.returncode != 0:
        raise Unread("%s exited %d: %s" % (cmd[0], done.returncode, done.stderr.strip()[:400]))
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise Unread("%s printed no JSON" % cmd[0]) from None


def read_board(key, ask=call, pause=time.sleep, clock=time.monotonic):
    """-> [(child, its comments, or None when they could not be read)] open ones first, then the newest closed ones, and what went wrong. Raises Unread when the parent cannot be read."""
    pauses, hung, faults, stop = PAUSES, False, [], clock() + BOARD_SECONDS

    def show(*args):
        nonlocal pauses
        while True:
            try:
                return ask(["plane-item", "show", *args])
            except Unread as e:
                if "answered 429" not in str(e) or not pauses or clock() > stop:
                    raise
                pauses -= 1
                pause(BUSY_SECONDS)

    parent = show(key, "--no-comments")
    try:
        children = [{k: c[k] for k in ("key", "title", "group")} for c in parent["children"]]
    except (TypeError, KeyError) as e:
        raise Unread("plane-item printed something else than an item") from e
    out = []
    number = lambda c: int(c["key"].rsplit("-", 1)[1])  # noqa: E731
    for child in sorted(children, key=lambda c: (1, -number(c)) if c["group"] in ("completed", "cancelled") else (0, number(c))):
        comments = None
        if not hung and clock() > stop:
            faults.append("the board took longer than %d seconds" % BOARD_SECONDS)
            hung = True
        if not hung:                        # after one that hung, the others would only take the time the page needs
            try:
                comments = show(child["key"])["comments"]
            except (Unread, TypeError, KeyError) as e:
                faults.append(str(e))
                hung = isinstance(e.__cause__, subprocess.TimeoutExpired)
        out.append((child, comments))
    return out, faults


def read_cases(where, now, lines=pw.file_lines):
    """The Log of the agents' case runs on every machine."""
    parts = []
    for m in where:
        part = pw.Part(CASES[1], m.name, " on " + m.name if len(where) > 1 else "")
        try:
            pw.parse((line for line in lines(m, CASES[0]) if '"agent-cases"' in line), pick_run, part, now)      # the same file has the rows of every other workflow
        except OSError as e:
            part.problem = "is missing" if isinstance(e, FileNotFoundError) else "cannot be read (%s)" % type(e).__name__
            part.problem += part.where
        parts.append(part)
    return pw.Log(CASES, parts)


# ---------- the board (pure) ----------

Failure = namedtuple("Failure", "key title group how harm seen case given done low signed bad")
# how: (kind, rule), or None. seen: the times of `Seen again:`, a time stands as often as its comment says. case: when the newest case was named. given: when it was last given to an agent. done: when it was last finished. low: its count in that week. signed: the owner finished it when it was last finished. bad: lines and comments that could not be read; None: the item itself


def pick_failure(child, comments):
    how, harm, seen, case, given, done, low, signed, bad, odd, rows = None, False, [], None, None, None, 0, False, 0, 0, []
    for c in comments or ():
        try:
            rows.append((pw.when(c["created_at"]), c["text"].strip()))
        except (TypeError, KeyError, ValueError, AttributeError):
            bad += 1
    for t, text in sorted(rows):
        done, signed = (t, SIGNED in text) if text.startswith(DONE) else (done, signed)
        for line in map(str.strip, text.splitlines()):
            m = SEEN.match(line)
            seen += [t] * int(m[1] or 1) if m else []
            given = t if line.startswith(GIVEN) else given
            m = COUNTED.fullmatch(line)
            if m:
                odd = 0                         # the line that was wrong is corrected
                how, harm = (m[1] or m[3], m[2] or ""), bool(m[4])
            odd += line.startswith("Counted by:") and not m
            case = t if HAS_CASE.fullmatch(line) else case
            m = FINISHED_AT.fullmatch(line)
            low = int(m[1]) if m else low
    return Failure(child["key"], str(child["title"]), child["group"], how, harm, seen, case, given, done, low, signed, None if comments is None else bad + odd)


def tally(f, logs, rails, name, w):
    """How often this failure happened in the window: a cell. rails: {(kind, rule): {window name: cell}}."""
    if f.bad is None:
        return pw.cell(gap="its item on the board could not be read")
    if f.how is None:
        return pw.cell(gap="not counted yet")
    kind, rule = f.how
    if kind == "seen":
        if not f.bad and (not f.seen or w[1] <= min(f.seen)):          # nobody had begun to count it: that is no week without it
            return pw.cell(gap="not counted yet")
        n = sum(pw.inside(t, w) for t in f.seen)
        note = "%d of its comments or lines could not be read" % f.bad if f.bad else ""
        return pw.cell(gap="nothing found, but " + note) if note and not n else pw.cell(n, note=note)
    found = rails.get((kind, rule), {}).get(name)
    if found is None:
        return pw.figure(pw.cell(gap="this log has no record of the rule"), [logs["guard" if kind == "guard" else "models"]], w)
    return found if found["gap"] or isinstance(found["value"], int) else pw.cell(gap="this check refuses nothing")


def taken(f):
    """An agent has it: it is in work, and was not only reopened after it was finished. An item that could not be read counts as in work."""
    return f.group == "started" and not (f.done and (f.given is None or f.given < f.done))


def live_since(f, now):
    return bool(taken(f) and f.given and f.case and f.case >= f.given and timedelta(0) < now - f.case < pw.WEEK)


def per_day(n, days):
    return "0 a day" if n == 0 else "%.1f a day" % (n / days)


def in_work(f, this, before, now):
    """-> (a sentence for the Coordinator, who decides; the two counts if plane-item may finish it; its step, or "?" when the item could not be read). It may when its case was named when it was given out or later, at least a week ago, and
    it happened less often this week than in the week before it was given out. A failure that was quiet in both weeks stays open: nothing shows that it is repaired."""
    name = "“%s” (%s%s)" % (f.title, f.key, ", high harm" if f.harm else "")
    if f.bad is None:
        return name + " is in work, and its item could not be read.", None, "?"
    if f.bad and not (f.given and f.case and f.case >= f.given):       # the line that seems to be missing can stand in what could not be read
        return name + " is in work. %d of its comments or lines could not be read." % f.bad, None, "?"
    if not f.given:
        return name + " is in work, and no “Given to:” line says since when.", None, "no date"
    n, was = this["value"], before["value"]
    live = f.case and f.case >= f.given
    waited = live and now - f.case >= pw.WEEK
    free = waited and n is not None and was is not None and n < was
    step = "no case" if not live else "live" if not waited else "not measured" if n is None else "no week to compare" if was is None else "can be finished" if free else "not rarer"
    if live_since(f, now):
        days = (now - f.case).total_seconds() / 86400
        was_text = "not measured" if was is None else "%s (%s)" % (times(was), per_day(was, 7))
        now_text = "not measured" if n is None else "%s since %s%s" % (times(n), pw.day(f.case), " (%s)" % per_day(n, days) if days >= 1 else "")
        said = "%s was given out on %s: %s in the week before, %s. It cannot be finished yet; the next repair can start." % (name, pw.day(f.given), was_text, now_text)
    else:
        said = "%s was given out on %s: %s in the week before, %s this week. %s." % (
            name, pw.day(f.given), *("not measured" if x is None else times(x) for x in (was, n)), "It can be finished" if free else "It cannot be finished yet" + ("; the next repair can start" if live else ": no “Has a case:” line since then"))
    return said, [was, n] if free else None, step


def board(items, logs, wins, now):
    """items: as read_board() gives them."""
    failures = [pick_failure(*item) for item in items]
    # Cancelling closes no counted failure: it stands here as one that nobody has.
    failures = [f if f.group != "cancelled" else f._replace(group="unstarted") for f in failures if f.group != "cancelled" or f.how or f.bad is None]
    since = {f.done: (max(f.done, wins["this"][0]), now + timedelta(seconds=1)) for f in failures if f.done and f.group == "completed"}
    live_cases = {f.case: (f.case, now + timedelta(seconds=1)) for f in failures if live_since(f, now)}
    windows = {**wins, **{("given", f.given): (f.given - pw.WEEK, f.given) for f in failures if f.given}, **{("done", t): w for t, w in since.items()}, **{("before", t): (t - pw.WEEK, t) for t in since}, **{("after", t): w for t, w in live_cases.items()}}
    kinds = {id(logs["guard"]): "guard", id(logs["models"]): "agent-check"}
    rails = {(kinds[id(r["logs"][0])], r["name"]): r["caught"] for r in pw.guardrails(logs, windows)[0] if id(r["logs"][0]) in kinds}
    rows = []
    for f in failures:
        cells = {week: tally(f, logs, rails, week, w) for week, w in wins.items()}
        if live_since(f, now):
            after = tally(f, logs, rails, ("after", f.case), live_cases[f.case])
            days = (now - f.case).total_seconds() / 86400
            since_note = "since %s, %s" % (pw.day(f.case), per_day(after["value"], days)) if after["value"] is not None and days >= 1 else "since %s" % pw.day(f.case)
            cells["this"] = {**after, "note": pw.joined(after["note"], since_note)}
            if cells["last"]["value"] is not None:
                cells["last"] = {**cells["last"], "note": pw.joined(cells["last"]["note"], per_day(cells["last"]["value"], 7))}
        rows.append((f, cells))
    count = lambda cells, week="this": cells[week]["value"] or 0  # noqa: E731
    back = [(f, tally(f, logs, rails, ("done", f.done), since[f.done])) for f in failures if f.done in since]
    low = lambda f: f.low if not f.signed else tally(f, logs, rails, ("before", f.done), (f.done - pw.WEEK, f.done))["value"] or 0  # noqa: E731  the owner's own closing has no count
    back = [(f, c) for f, c in back if (c["value"] or 0) > low(f)]
    open_again = [f for f, _ in back]
    ranked = sorted((r for r in rows if r[0].group != "completed" or r[0] in open_again), key=lambda r: (not count(r[1]), not r[0].harm, bool(r[1]["this"]["gap"]), -count(r[1]), r[0].title))
    most = [r for r in ranked if count(r[1]) == max(count(c) for _, c in ranked)]          # the first of the list can be a rare one with high harm: it does not hide the most frequent one
    def daily(f, cells, week):
        v = count(cells, week)
        if week == "this" and live_since(f, now):
            days = (now - f.case).total_seconds() / 86400
            return 0 if days < 1 else v / days
        return v / 7
    stuck = next((r for r in (*most, *ranked[:1]) if 0 < count(r[1], "last") and daily(r[0], r[1], "last") <= daily(r[0], r[1], "this")), None)
    work = {f.key: in_work(f, cells["this"], tally(f, logs, rails, ("given", f.given), (f.given - pw.WEEK, f.given)) if f.given else None, now) for f, cells in ranked if taken(f)}
    unread = any(f.bad is None for f in failures)      # then another one could be the first: nobody is sent to a substitute
    first = None if unread else next(((f, count(cells)) for f, cells in ranked if count(cells) and not taken(f)), None)
    return {"ranked": ranked, "back": back, "undated": [f.title for f, c in rows if f.group == "completed" and not f.done and count(c)], "stuck": stuck, "most": stuck in most, "stuck_live": bool(stuck and live_since(stuck[0], now)),
            "todo": [said for said, _, _ in work.values()] + (["The first that nobody has: “%s” (%s), %s this week%s." % (first[0].title, first[0].key, times(first[1]), ", high harm" if first[0].harm else "")] if first else []),
            "finished": sorted((r for r in rows if r[0].group == "completed" and r[0] not in open_again), key=lambda r: (-count(r[1]), -count(r[1], "last"), r[0].title)),
            "state": {**{key: step for key, (_, _, step) in work.items()}, "nobody has": "?" if unread else first[0].key if first else None},
            "fell": {key: counts for key, (_, counts, _) in work.items() if counts},
            "returned": [f.title for f in open_again if f.case],
            "unknown": [f.title for f, cells in rows if f.group == "completed" and f.case and cells["this"]["gap"] and f.bad is not None] + [f.title for f in failures if f.bad is None], "bad": sum(f.bad or 0 for f in failures)}


# ---------- the agents (pure) ----------

Run = namedtuple("Run", "t agent version outcome daily cost")
Result = namedtuple("Result", "t run repair agents moved chance")
OUTCOMES = ("right", "wrong", "no-answer", "no-grade")


def score(m, side):
    right = pw.number(m, side, (int,))
    total = pw.number(m, side + "Total", (int,)) if side + "Total" in m else 3
    if total is None or total < 3 or right is None or right > total:
        raise ValueError("invalid case score")
    return right, total


def pick_run(r):
    if pw.text(r, "workflow") != "agent-cases" or pw.text(r, "why") == "building":
        return None
    if r.get("stage") == "result" and (r.get("why") == "daily" or r.get("repair") is True):
        if not any(k in r for k in ("agents", "moved", "chance")):
            return None
        if not (pw.text(r, "run") and isinstance(r["agents"], list) and all(pw.NAME.fullmatch(a) for a in r["agents"])
                and isinstance(r["moved"], list) and pw.number(r, "chance", (int,)) is not None):
            raise ValueError("invalid case result")
        for m in r["moved"]:
            before, old_total = score(m, "before")
            now, new_total = score(m, "now")
            if not all(pw.text(m, k) for k in ("agent", "case", "model", "key")) or (
                    3 * abs(before * new_total - now * old_total) < 2 * old_total * new_total):
                raise ValueError("invalid case comparison")
        return Result(pw.when(r.get("utc") or r["ts"]), r["run"], r.get("repair") is True, r["agents"], r["moved"], r["chance"])
    if pw.text(r, "action") != "case" or r.get("old") is True:
        return None
    version = str(r["version"]) if type(r["version"]) is int else pw.text(r, "version")
    if not (pw.NAME.fullmatch(pw.text(r, "agent")) and version):
        raise ValueError("a run that does not say what was run")
    return Run(pw.when(r.get("utc") or r["ts"]), r["agent"], version, pw.one_of(pw.text(r, "outcome"), OUTCOMES), r.get("why") == "daily", pw.number(r, "cost_usd"))


def movements(results):
    """Of the comparisons by hand: the same one can be asked for again."""
    return list({(m["agent"], m["case"], m["model"], m["key"]): m for r in results for m in r.moved}.values())


def totals(results, answers):
    """answers: those of the daily runs, also of one that was stopped, because the next run uses them."""
    n = Counter(r.outcome for r in answers)
    return dict(agents=len({a for r in results for a in r.agents}), right=n["right"], wrong=n["wrong"],
                cost_usd=round(sum(r.cost or 0 for r in answers), 6), unpriced=sum(r.cost is None for r in answers),
                moved=[m for r in results for m in r.moved], chance=sum(r.chance for r in results))


def moves_text(moved):
    parts = []
    for title, worse in (("Worse", True), ("Better", False)):
        names = []
        for m in moved:
            before, old_total = score(m, "before")
            now, new_total = score(m, "now")
            if (before * new_total > now * old_total) == worse:
                names.append(f"{m['agent']}, {m['case']} ({m['model']}) {before}/{old_total} → {now}/{new_total}")
        if names:
            parts.append(title + ": " + ", ".join(names) + ".")
    return " ".join(parts) or "No change of two thirds or more."


def daily_text(d):
    cost = "$%.2f" % d["cost_usd"]
    if d["unpriced"]:
        cost = "at least %s (%d unpriced)" % (cost, d["unpriced"])
    return "%d changed agent%s tested, %d right, %d wrong, %s without the grading. %s %d smaller differences could be chance." % (
        d["agents"], "" if d["agents"] == 1 else "s", d["right"], d["wrong"], cost, moves_text(d["moved"]), d["chance"])


def agents(log, wins):
    each = {}
    runs = [r for r in log.rows if isinstance(r, Run)]
    results = [r for r in log.rows if isinstance(r, Result)]
    for r in sorted(runs, key=lambda r: r.t):
        each.setdefault(r.agent, []).append(r)
    table, start = [], wins["this"][0]
    for name, mine in sorted(each.items()):
        order, cells = list(dict.fromkeys(r.version for r in mine)), []
        for part, none in (([r for r in mine if r.t >= start], "not run this week"), ([r for r in mine if r.t < start], "not run before this week")):
            newest = max((r.version for r in part), key=order.index, default=None)
            n = Counter(r.outcome for r in part if r.version == newest)
            answered = n["right"] + n["wrong"]
            cells.append(pw.joined("%d of %d" % (n["right"], answered) if answered else "no answered run", "%d with no answer" % n["no-answer"], n["no-grade"] and "%d not graded" % n["no-grade"]) if part else none)
        table.append((name, *cells))
    bad = sum(len(p.bad) for p in log.parts)
    gaps = ["%s %s" % (p.log, p.problem) for p in log.parts if p.problem] + (["%d rows of %s could not be read" % (bad, CASES[1])] if bad else [])
    daily = [r for r in results if not r.repair]
    repairs = [r for r in results if r.repair]
    figures = None
    answers = [r for r in runs if r.daily]
    if (daily or answers) and not gaps:
        figures = {"week": totals([r for r in daily if r.t >= start], [r for r in answers if r.t >= start]), "all": totals(daily, answers)}
    return {"table": table, "daily": figures, "gaps": gaps,
            "repairs": None if gaps else {"runs": len(repairs), "moved": movements(repairs)}}


# ---------- changes that only added tests ----------

def only_adds_tests(files):
    """files: the rows of GitHub's list of a PR's files. A file moved here from another folder, or removed, is not an added test; nor is text alone."""
    return any(not f["filename"].endswith(".md") for f in files) and all(f["status"] in ("added", "modified") and f["filename"].startswith("tests/") for f in files)


def blamed(listed, causes):
    """The numbers of the PRs of this repository that a later one reverted, or that a repair names as the cause of its fault. causes: OWNER/REPO#N, as land logged them."""
    out = {int(c.split("#")[1]) for c in causes if c.lower().startswith(REPO + "#")}
    for pr in listed:
        n, title, body = pr["number"], pr["title"], pr["body"] or ""
        found = re.findall(r"^Caused by:[ \t]*([\w-]+/[\w.-]+)?#([0-9]+)", body, re.I | re.M)[:1]
        if title.lower().startswith("revert"):
            named = re.findall(r"^Reverts[ \t]+([\w-]+/[\w.-]+)?#([0-9]+)", body, re.I | re.M) + [("", x) for x in re.findall(r"(?<![\w/.-])#([0-9]+)", title)]
            same = [p["number"] for p in listed if p["number"] < n and title.startswith('Revert "%s"' % p["title"])]       # GitHub's own title for a revert has the title of the other and no number
            found += named or [("", x) for x in sorted(same)[-1:]]
        out |= {int(x) for repo, x in found if (repo or REPO).lower() == REPO}
    return out


def added_tests(land, now, ask=call):
    """-> (the cell, the day of the oldest merge that was looked at, what went wrong)."""
    final = [r.result for r in land.rows if r.result]
    merged = pw.merged_prs(pw.shared_reader().parse_actions_lines(final)) if final else {}
    mine = sorted(((rec["dt"], pr) for (repo, pr), rec in merged.items() if repo.lower() == REPO), reverse=True)
    if not mine:
        return pw.figure(pw.cell(gap="the landing log has no merge of this repository"), [land], (now - pw.WEEK, now)), None, ""
    try:
        listed = ask(["gh", "pr", "list", "--repo", REPO, "--state", "merged", "--limit", str(LISTED), "--json", "number,title,body,deletions"])
        found, bad, n, oldest = {pr["number"]: pr for pr in listed}, blamed(listed, [r.cause for r in land.rows if r.cause]), 0, None
        for t, pr in mine:
            if pr not in found and len(listed) >= LISTED and pr < min(found):
                break                                          # older than what was asked
            oldest = t
            if found[pr]["deletions"] == 0 and only_adds_tests([f for page in ask(["gh", "api", "--paginate", "--slurp", "repos/%s/pulls/%d/files?per_page=100" % (REPO, pr)]) for f in page]):
                if pr in bad:
                    break
                n += 1
                if n == NEEDED:
                    break
    except (Unread, TypeError, KeyError, AttributeError, ValueError) as e:
        return pw.cell(gap="GitHub could not be read"), None, "%s: %s" % (type(e).__name__, e)
    return pw.figure(pw.cell(n), [land], (oldest or now, now)), oldest and pw.day(oldest), ""


# ---------- the section (pure) ----------

def times(n):
    return "once" if n == 1 else "%d times" % n


def first_lines(b):
    """What stands first on the page, in plain words. b: board(), or None."""
    out = []
    if b and b["stuck"]:
        f, cells = b["stuck"]
        if b.get("stuck_live"):
            this_text = "%s (%s)" % (times(cells["this"]["value"]), cells["this"]["note"])
            last_text = "%s the week before (%s)" % (times(cells["last"]["value"]), cells["last"]["note"])
        else:
            this_text = "%s this week" % times(cells["this"]["value"])
            last_text = "%s the week before" % times(cells["last"]["value"])
        out.append("The %s has not moved for a week: “%s” happened %s and %s, and %s." % (
            "most frequent failure" if b["most"] else "failure at the top of the list", f.title, this_text, last_text, "its repair is not finished" if taken(f) else "nobody is working on it"))
    if b and b["returned"]:
        out.append("Failures that have a case and came back: %d (%s). %s" % (len(b["returned"]), named(b["returned"]), DECIDES))
    return out


def named(titles):
    return ", ".join("“%s”" % t for t in titles)


def show(c):
    return "not counted yet" if c["gap"] == "not counted yet" else pw.show(c)


def render(b, why, a, added, since):
    """why: what the page says in place of the failures when b is None."""
    h, out = escape, ["<section><h2>Do failures get rarer?</h2><h3>Failures on the board</h3>"]
    if b is None:
        out.append("<p>%s</p>" % h(why))
    else:
        if b["ranked"] or b["finished"]:
            out.append('<div class="wrap"><table><tr><th>Failure</th><th>This week</th><th>The week before</th></tr>%s</table></div>' % "".join(
                "<tr><td><strong>%s</strong>%s</td><td>%s</td><td>%s</td></tr>" % (h(f.title), '<br><span class="small">%s</span>' % note if note else "", show(c["this"]), show(c["last"]))
                for rows, finished in ((b["ranked"], False), (b["finished"], True)) for f, c in rows for note in ["finished" if finished else "high harm" if f.harm else ""]))
            out.append('<p class="small">Those that happened this week come first: high harm, then the most frequent.</p>')
            out += ["<p>%s</p>" % h(x) for x in b["todo"] or ["An item could not be read, so this page does not say which failure comes next." if b["state"]["nobody has"] == "?" else "Nothing to repair: no open failure happened this week, and no finished one came back." if all(not c["this"]["gap"] for _, c in b["ranked"]) else "Nothing to give out: no failure that could be counted happened this week."]]
        else:
            out.append("<p>No open failure is on the board.</p>")
        out += ["<p>“%s” came back: %s this week after it was finished on %s.</p>" % (h(f.title), times(c["value"]), pw.day(f.done)) for f, c in b["back"]]
        if b["undated"]:
            out.append('<p class="small">Finished, with a count this week, but the board does not say when they were finished: %s.</p>' % h(named(b["undated"])))
        if b["bad"]:
            out.append('<p class="small">Comments or lines on the board that could not be read: %d.</p>' % b["bad"])

    out.append("<h3>Right answers of each agent on its cases</h3>")
    if a["table"]:
        out.append('<div class="wrap"><table><tr><th>Agent</th><th>This week</th><th>Before</th></tr>%s</table></div>' % "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % h(x) for x in row) for row in a["table"]))
        out.append('<p class="small">Each figure is of the newest version that was run in that time.</p>')
    else:
        out.append("<p>%s.</p>" % h("Not measured: " + "; ".join(a["gaps"]) if a["gaps"] else "No cases run yet"))
    if a["table"] and a["gaps"]:
        out.append('<p class="small">Not in these figures: %s.</p>' % h("; ".join(a["gaps"])))

    out.append("<h3>Do the tests tell us anything useful?</h3>")
    if a["gaps"]:
        out.append("<p>Not measured.</p>")
    else:
        if a["daily"]:
            for label, key in (("This week", "week"), ("Since the start", "all")):
                out.append("<p>%s: %s</p>" % (label, h(daily_text(a["daily"][key]))))
        else:
            out.append("<p>No daily test has run yet.</p>")
        repairs = a["repairs"]
        out.append("<p>Repairs tried by hand: %d. %s</p>" % (repairs["runs"], h(moves_text(repairs["moved"])) if repairs["runs"] else ""))

    out.append("<h3>Changes that only added tests</h3><p>One after the other, leaving out all other changes, with none reverted and none named as the cause of a fault: %s</p><p class=\"small\">%d in a row are needed before the owner is asked.%s</p>" % (
        "at least %d" % NEEDED if added["value"] == NEEDED else pw.show(added), NEEDED, " Counted back from the newest merge to the one of %s." % h(since) if since else ""))

    out.append("<h3>When it comes back to the owner</h3>")
    if b is None:
        out.append("<p>Failures that have a case and came back: %s</p>" % h(why))
    else:
        n = len(b["returned"])
        out.append("<p>Failures that have a case and came back: %s.%s%s</p>" % (
            "not measured" if b["unknown"] and not n else "%d%s" % (n, h(" (%s)" % named(b["returned"])) if n else ""), " " + DECIDES if n else "",
            h(" Not known for %s." % named(b["unknown"])) if b["unknown"] else ""))
    return "".join(out) + "</section>"


def section(key, where, logs, wins, now, *, on_board=None):
    """-> (the lines that stand first on the page, the html of the section, its part of the run record). key: the board item whose children are the failures, or ""."""
    b, why, faults = None, "Not set up.", []
    if key:
        try:
            items, faults = read_board(key)
            b = board(items, logs, wins, now)
            if on_board:
                on_board(b)
        except Unread as e:
            why, faults = "Not measured: the board could not be read.", [str(e)]
    a = agents(read_cases(where, now), wins)
    added, since, fault = added_tests(logs["land"], now)
    lines = first_lines(b)
    return lines, render(b, why, a, added, since), {"failures": {"board": "read" if b else "not read" if key else "not set up", "open": len(b["ranked"]) if b else None, "came_back": len(b["returned"]) if b else None,
                                                                 "daily": a["daily"], "repairs": a["repairs"], "added_tests": added["value"], "first_lines": lines, "todo": b["todo"] if b else [], "state": b["state"] if b else None, "fell": b["fell"] if b else {}, "agents": a["table"], "faults": [*faults, *filter(None, [fault])]}}

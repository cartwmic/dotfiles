"""Do failures get rarer?: the first section of the weekly page. No model call. README.md, "Do failures get rarer?", has the definitions.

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
from fractions import Fraction
from html import escape

import process_week as pw

REPO = "cartwmic/dotfiles"
NEEDED = 10                   # changes in a row that only added tests, before the owner is asked
SAME = 5                      # changes to agents in a row that made no difference, before the owner is asked
LISTED = 1000                 # merged PRs that are asked of GitHub, newest first
CALL_SECONDS = 60             # one call of plane-item or gh
BOARD_SECONDS = 300           # after this no further item is read: the whole report has 15 minutes
BUSY_SECONDS, PAUSES = 61, 5  # Plane answers 60 requests a minute and reading one item takes several: wait a minute when it says so, this many times in one run
CASES = (pw.CLOCK, "the agents' case log", "how agents did on their cases")

COUNTED = re.compile(r"Counted by: (?:(guard|agent-check) (\S+?)|(seen))(\. Harm: high)?\.?")
BEFORE = 4                    # weeks before a case, the worst of which a repair is measured against
FELL = re.compile(r"Count fell: \d+ to (\d+)\b.*")
HAS_CASE = re.compile(r"Has a case: \S.*")
GIVEN = "Given to:"
SEEN = re.compile(r"Seen again(?: \((\d{1,4})\))?:")
DONE = "What the owner now has, checked against their words:"      # plane-item writes this comment when it finishes an item; `show` gives no other date for that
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
    """-> [(child, its comments, or None when they could not be read)] without the cancelled ones, open ones first, then the newest finished ones, and what went wrong. Raises Unread when the parent cannot be read."""
    pauses, hung, faults, stop = PAUSES, False, [], clock() + BOARD_SECONDS

    def show(*args):
        nonlocal pauses
        while True:
            try:
                return ask(["plane-item", "show", *args])
            except Unread as e:
                if "answered 429" not in str(e) or not pauses:
                    raise
                pauses -= 1
                pause(BUSY_SECONDS)

    parent = show(key, "--no-comments")
    try:
        children = [{k: c[k] for k in ("key", "title", "group")} for c in parent["children"] if c["group"] != "cancelled"]
    except (TypeError, KeyError) as e:
        raise Unread("plane-item printed something else than an item") from e
    out = []
    number = lambda c: int(c["key"].rsplit("-", 1)[1])  # noqa: E731
    for child in sorted(children, key=lambda c: (1, -number(c)) if c["group"] == "completed" else (0, number(c))):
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

Failure = namedtuple("Failure", "key title group how harm seen case done low bad")
# how: (kind, rule), or None. seen: the times of `Seen again:`, a time stands as often as its comment says. case: when the newest case was named, None when that was before it was last given out or finished: it belongs to an earlier repair. done: when it was last finished. low: the lower count it was finished with. bad: lines and comments that could not be read; None: the item itself


def pick_failure(child, comments):
    how, harm, seen, cases, done, given, low, bad, odd, rows = None, False, [], [], None, None, 0, 0, 0, []
    for c in comments or ():
        try:
            rows.append((pw.when(c["created_at"]), c["text"].strip()))
        except (TypeError, KeyError, ValueError, AttributeError):
            bad += 1
    for t, text in sorted(rows):
        done = t if text.startswith(DONE) else done
        for line in map(str.strip, text.splitlines()):
            m = SEEN.match(line)
            seen += [t] * int(m[1] or 1) if m else []
            given = t if line.startswith(GIVEN) else given
            m = COUNTED.fullmatch(line)
            if m:
                odd = 0                         # the line that was wrong is corrected
                how, harm = (m[1] or m[3], m[2] or ""), bool(m[4])
            odd += line.startswith("Counted by:") and not m
            cases += [t] if HAS_CASE.fullmatch(line) else []
            m = FELL.fullmatch(line)
            low = int(m[1]) if m else low
    case = max(cases, default=None)
    begun = [t for t in (given, done) if t] if child["group"] != "completed" else []
    case = None if case and begun and case < max(begun) else case
    return Failure(child["key"], str(child["title"]), child["group"], how, harm, seen, case, done, low, None if comments is None else bad + odd)


def tally(f, logs, rails, name, w):
    """How often this failure happened in the window: a cell. rails: {(kind, rule): {window name: cell}}."""
    if f.bad is None:
        return pw.cell(gap="its item on the board could not be read")
    if f.how is None:
        return pw.cell(gap="not counted yet")
    kind, rule = f.how
    if kind == "seen":
        n = sum(pw.inside(t, w) for t in f.seen)
        note = "%d of its comments or lines could not be read" % f.bad if f.bad else ""
        return pw.cell(gap="nothing found, but " + note) if note and not n else pw.cell(n, note=note)
    found = rails.get((kind, rule), {}).get(name)
    if found is None:
        return pw.figure(pw.cell(gap="this log has no record of the rule"), [logs["guard" if kind == "guard" else "models"]], w)
    return found if found["gap"] or isinstance(found["value"], int) else pw.cell(gap="this check refuses nothing")


def worst(cells):
    """The highest count of some weeks; a week that was not measured is left out."""
    return max((c for c in cells if not c["gap"]), key=lambda c: c["value"], default=cells[0])


def fell(this, was):
    """Also when it did not happen at all, whatever is known of before: a rare failure can have a quiet month before its case."""
    return not this["gap"] and (this["value"] == 0 or not was["gap"] and this["value"] < was["value"])


def handing_out(ranked, cased):
    """What the Coordinator now does, a sentence each. One repair at a time: an item in work holds the next one back until it fell. One that cannot be measured holds nothing back."""
    out, held, was_of = [], False, {f.key: (c, was) for f, c, was in cased}
    for f, cells in ranked:
        if f.group != "started":
            continue
        name, (this, was) = "“%s” (%s)" % (f.title, f.key), was_of.get(f.key, (None, None))
        if not this:
            held = True
            out.append("%s is being repaired. Nothing else is started until its case is there and it has fallen." % name)
        elif fell(this, was):
            out.append("%s fell from %d to %d in the week after its repair: finish it with plane-item." % (name, was["value"] or 0, this["value"]))
        elif this["gap"] or was["gap"]:
            out.append("%s has its case, but whether it fell is not measured: correct its “Counted by:” line." % name)
        else:
            held = True
            out.append("%s has its case and did not fall (%s this week, %s in the worst of the four weeks before the case): its repair did not work, give it out again." % (name, times(this["value"]), times(was["value"])))
    waiting = next((f for f, cells in ranked if cells["this"]["value"] and f.group != "started"), None)
    if waiting and not held:
        out.append("Next to repair: “%s” (%s)." % (waiting.title, waiting.key))
    return out


def board(items, logs, wins, now):
    """items: as read_board() gives them."""
    failures = [pick_failure(*item) for item in items]
    before = {(f.key, n): (max(f.case - (n + 1) * pw.WEEK, f.done or f.case - BEFORE * pw.WEEK), f.case - n * pw.WEEK) for f in failures if f.case and f.case < wins["this"][0] and f.group != "completed" for n in range(BEFORE)}
    before = {k: w for k, w in before.items() if w[0] < w[1]}         # only what happened since it was last finished: an earlier repair is not this one's
    since = {f.done: (max(f.done, wins["this"][0]), now + timedelta(seconds=1)) for f in failures if f.done and f.group == "completed"}
    windows = {**wins, **{("case", t): w for t, w in before.items()}, **{("done", t): w for t, w in since.items()}}
    kinds = {id(logs["guard"]): "guard", id(logs["models"]): "agent-check"}
    rails = {(kinds[id(r["logs"][0])], r["name"]): r["caught"] for r in pw.guardrails(logs, windows)[0] if id(r["logs"][0]) in kinds}
    rows = [(f, {week: tally(f, logs, rails, week, w) for week, w in wins.items()}) for f in failures]
    count = lambda cells, week="this": cells[week]["value"] or 0  # noqa: E731
    back = [(f, tally(f, logs, rails, ("done", f.done), since[f.done])) for f in failures if f.done in since]
    back = [(f, c) for f, c in back if (c["value"] or 0) > f.low]
    open_again = [f for f, _ in back]
    ranked = sorted((r for r in rows if r[0].group != "completed" or r[0] in open_again), key=lambda r: (not count(r[1]), not r[0].harm, bool(r[1]["this"]["gap"]), -count(r[1]), r[0].title))
    top = next((r for r in ranked if count(r[1])), None)
    stuck = top and 0 < count(top[1], "last") <= count(top[1])
    cased = [(f, cells["this"], worst([tally(f, logs, rails, ("case", (f.key, n)), before[f.key, n]) for n in range(BEFORE) if (f.key, n) in before])) for f, cells in rows if (f.key, 0) in before]
    return {"ranked": ranked, "back": back, "undated": [f.title for f, c in rows if f.group == "completed" and not f.done and count(c)], "stuck": top if stuck else None,
            "todo": handing_out(ranked, cased),
            "finished": sorted((r for r in rows if r[0].group == "completed" and r[0] not in open_again), key=lambda r: (-count(r[1]), -count(r[1], "last"), r[0].title)),
            "fell": {f.key: [was["value"] or 0, c["value"]] for f, c, was in cased if fell(c, was)},
            "returned": [f.title for f in open_again if f.case],
            "unknown": [f.title for f, cells in rows if f.group == "completed" and f.case and cells["this"]["gap"] and f.bad is not None] + [f.title for f in failures if f.bad is None], "bad": sum(f.bad or 0 for f in failures)}


# ---------- the agents (pure) ----------

Run = namedtuple("Run", "t agent case version key outcome")
OUTCOMES = ("right", "wrong", "no-answer", "no-grade")


def pick_run(r):
    if pw.text(r, "workflow") != "agent-cases" or pw.text(r, "action") != "case":
        return None
    version = str(r["version"]) if type(r["version"]) is int else pw.text(r, "version")
    row = Run(pw.when(r.get("utc") or r["ts"]), pw.text(r, "agent"), pw.text(r, "case"), version, pw.text(r, "key"), pw.one_of(pw.text(r, "outcome"), OUTCOMES))
    if not (pw.NAME.fullmatch(row.agent) and row.case and row.version and row.key):
        raise ValueError("a run that does not say what was run")
    return row


def by_version(runs):
    """{version: its runs}, the version that was run first comes first."""
    out = {}
    for r in sorted(runs, key=lambda r: r.t):
        out.setdefault(r.version, []).append(r)
    return out


def differences(runs):
    """One agent's changes, oldest first: [(when, whether a case was right more or less often, or None when no case was answered both before and after)].
    A change is a version with another key for a case than the version before it. A version with no answer is passed over."""
    out, keys, results = [], {}, {}
    for mine in by_version(runs).values():
        new_keys, answers = {r.case: r.key for r in mine}, {}
        for r in mine:
            if r.outcome in ("right", "wrong"):
                answers.setdefault(r.case, []).append(r.outcome == "right")
        new = {c: Fraction(sum(a), len(a)) for c, a in answers.items()}
        if not new:
            continue
        if any(new_keys[c] != keys[c] for c in new_keys.keys() & keys.keys()):
            both = new.keys() & results.keys()
            out.append((mine[0].t, any(new[c] != results[c] for c in both) if both else None))
            keys, results = {}, {}
        keys, results = {**keys, **new_keys}, {**results, **new}
    return out


def agents(log, wins):
    each = {}
    for r in log.rows:
        each.setdefault(r.agent, []).append(r)
    table, start = [], wins["this"][0]
    for name, runs in sorted(each.items()):
        order, cells = list(by_version(runs)), []
        for part, none in (([r for r in runs if r.t >= start], "not run this week"), ([r for r in runs if r.t < start], "not run before this week")):
            newest = max((r.version for r in part), key=order.index, default=None)
            n = Counter(r.outcome for r in part if r.version == newest)
            answered = n["right"] + n["wrong"]
            cells.append(pw.joined("%d of %d" % (n["right"], answered) if answered else "no answered run", "%d with no answer" % n["no-answer"], n["no-grade"] and "%d not graded" % n["no-grade"]) if part else none)
        table.append((name, *cells))
    changes = [same for _, same in sorted((c for runs in each.values() for c in differences(runs)), key=lambda c: c[0])]
    bad = sum(len(p.bad) for p in log.parts)
    gaps = ["%s %s" % (p.log, p.problem) for p in log.parts if p.problem] + (["%d rows of %s could not be read" % (bad, CASES[1])] if bad else [])
    return {"table": table, "changes": len(changes), "differed": changes.count(True), "unknown": changes.count(None), "same": len(changes) >= SAME and set(changes[-SAME:]) == {False}, "gaps": gaps}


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


def first_lines(b, a):
    """What stands first on the page, in plain words. b: board(), or None."""
    out = []
    if b and b["stuck"]:
        f, cells = b["stuck"]
        out.append("The failure at the top of the list has not moved for a week: “%s” happened %s this week and %s the week before, and %s." % (
            f.title, times(cells["this"]["value"]), times(cells["last"]["value"]), "its repair is not finished" if f.group == "started" else "nobody is working on it"))
    if a["same"]:
        out.append("The newest %d changes to agents made no difference to any case. %s" % (SAME, DECIDES))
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
            out += ["<p>%s</p>" % h(x) for x in b["todo"] or ["Nothing to repair: no open failure happened this week, and no finished one came back." if all(not c["this"]["gap"] for _, c in b["ranked"]) else "Nothing to give out: no failure that could be counted happened this week."]]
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

    out.append("<h3>Changes that only added tests</h3><p>One after the other, leaving out all other changes, with none reverted and none named as the cause of a fault: %s</p><p class=\"small\">%d in a row are needed before the owner is asked.%s</p>" % (
        "at least %d" % NEEDED if added["value"] == NEEDED else pw.show(added), NEEDED, " Counted back from the newest merge to the one of %s." % h(since) if since else ""))

    out.append("<h3>When it comes back to the owner</h3>")
    if a["table"]:
        out.append("<p>Changes to agents with cases since the start: %d; in %d of them a case came out differently.%s%s</p>" % (
            a["changes"], a["differed"], " In %d no case was answered both before and after." % a["unknown"] if a["unknown"] else "", " The newest %d all came out the same. %s" % (SAME, DECIDES) if a["same"] else ""))
    else:
        out.append("<p>Changes to agents with cases since the start: %s.</p>" % ("not measured" if a["gaps"] else "no cases run yet"))
    if b is None:
        out.append("<p>Failures that have a case and came back: %s</p>" % h(why))
    else:
        n = len(b["returned"])
        out.append("<p>Failures that have a case and came back: %s.%s%s</p>" % (
            "not measured" if b["unknown"] and not n else "%d%s" % (n, h(" (%s)" % named(b["returned"])) if n else ""), " " + DECIDES if n else "",
            h(" Not known for %s." % named(b["unknown"])) if b["unknown"] else ""))
    return "".join(out) + "</section>"


def section(key, where, logs, wins, now):
    """-> (the lines that stand first on the page, the html of the section, its part of the run record). key: the board item whose children are the failures, or ""."""
    b, why, faults = None, "Not set up.", []
    if key:
        try:
            items, faults = read_board(key)
            b = board(items, logs, wins, now)
        except Unread as e:
            why, faults = "Not measured: the board could not be read.", [str(e)]
    a = agents(read_cases(where, now), wins)
    added, since, fault = added_tests(logs["land"], now)
    lines = first_lines(b, a)
    return lines, render(b, why, a, added, since), {"failures": {"board": "read" if b else "not read" if key else "not set up", "open": len(b["ranked"]) if b else None, "came_back": len(b["returned"]) if b else None,
                                                                 "agent_changes": a["changes"], "added_tests": added["value"], "first_lines": lines, "todo": b["todo"] if b else [], "fell": b["fell"] if b else {}, "agents": a["table"], "faults": [*faults, *filter(None, [fault])]}}

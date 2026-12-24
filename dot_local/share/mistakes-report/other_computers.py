"""The other linked computers on the weekly page: a small table for each, and which of them speak against removing a guardrail. Pure: it reads no file and calls nothing.

others: [{"name", "counts"}] with what steward-checks/count_days.py printed on that computer, or [{"name", "notRead"}] with the reason. The workflow has checked the counts (workflow_clients/look-back.ts).
"""
from collections import Counter
from html import escape

REFUSALS = ("refused actions", "small-model checks", "public-text checks")      # the logs that say what a guardrail stopped


def against(name, others):
    """Why this guardrail must not be proposed for removal, or "". A log that does not exist there says nothing."""
    for o in others:
        if "counts" not in o:
            return "%s was not read" % o["name"]
        c = o["counts"]
        for log in REFUSALS:
            if log in c["failed"] or c["logs"].get(log, {}).get("skipped"):
                return "the %s of %s could not be read in full" % (log, o["name"])
        if c["refused"].get(name) or c["small_models"].get(name, {}).get("refused"):
            return "it stopped something on %s" % o["name"]
    return ""


def each(numbers):
    return ", ".join("%s %d" % pair for pair in sorted(numbers.items(), key=lambda kv: (-kv[1], kv[0])))


def rows(c):
    """-> [(what, the log it comes from, the number in words)]"""
    runs = [(status, n) for statuses in c["t3_runs"].values() for status, n in statuses.items()]
    failed, refused, models = sum(n for status, n in runs if status == "failed"), c["refused"], c["small_models"].values()
    outcomes = sum((Counter(o) for o in c["scheduled"].values()), Counter())
    return [("T3 runs", "T3 runs", "%d%s" % (sum(n for _, n in runs), ", of which %d failed" % failed if failed else "")),
            ("Scheduled runs", "scheduled runs", each(outcomes) or "0"),
            ("Refused actions", "refused actions", "%d%s" % (sum(refused.values()), ": " + each(refused) if refused else "")),
            ("Small-model checks", "small-model checks", "%d calls, %d refused, $%.2f" % tuple(sum(m[k] for m in models) for k in ("calls", "refused", "usd"))),
            ("Refused public texts", "public-text checks", "%d" % refused.get("public-text-check", 0)),
            ("Landings", "landings", "%d landed, %d refused" % (c["landed"], c["landings_refused"])),
            ("Failed tool calls", "Claude session files", "%d" % c["failed_tool_calls"])]


def number(c, log, said):
    """The number, or why there is none: a log that is not there or cannot be read never shows as 0."""
    if log in c["missing"]:
        return "no such log there"
    if log in c["failed"]:
        return "could not be read (%s)" % c["failed"][log]
    skipped = c["logs"].get(log, {}).get("skipped")
    return "%s (%d row%s could not be read)" % (said, skipped, "" if skipped == 1 else "s") if skipped else said


def render(others):
    if not others:
        return ""
    out = ["<section><h2>The other computers</h2>"]
    for o in others:
        out.append("<h3>%s</h3>" % escape(o["name"]))
        if "counts" not in o:
            out.append("<p>Not read: %s.</p>" % escape(o["notRead"]))
            continue
        c = o["counts"]
        out.append('<p class="small">Counted there from %s to %s (UTC).</p><div class="wrap"><table>' % (escape(c["from"]), escape(c["to"])))
        out += ["<tr><td><strong>%s</strong></td><td>%s</td></tr>" % (what, escape(number(c, log, said))) for what, log, said in rows(c)]
        out.append("</table></div>")
    return "".join(out) + '<p class="small">The refused actions include those of the small models and of the public-text check.</p></section>'

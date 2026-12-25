#!/usr/bin/env python3
"""Local GitHub CLI transcript backed by real Git objects. No network or credentials."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

args = sys.argv[1:]


def hold():
    """Never answer before the test is over, unless it names this stop in "go": T3 was killed while this command ran."""
    stop = json.loads(Path("cut").read_text())["id"]
    Path("cut").rename("held")
    parent = os.getppid()
    while not Path("go-" + stop).exists() and os.getppid() == parent:
        if Path("over").exists():
            sys.exit(1)
        time.sleep(0.02)


if Path("over").exists():  # The test ended, and nothing answers any more.
    sys.exit(1)
with open("calls", "a") as out:
    print(json.dumps(args), file=out)
if Path(sys.argv[0]).name in ("gh", "t3") and Path("cut").exists():
    cut = json.loads(Path("cut").read_text())
    seen = sum(any(cut["text"] in arg for arg in json.loads(line)) for line in Path("calls").read_text().splitlines())
    if any(cut["text"] in arg for arg in args) and seen == cut["count"] and not cut["after"]:
        hold()


def git(*argv):
    return subprocess.check_output(["git", *argv], text=True).strip()


def save():
    """Swap the file in one step: `land` checks several PRs at a time, and another call must never read half of it."""
    new = Path("snapshot-%d" % os.getpid())
    new.write_text(json.dumps(data))
    new.replace("snapshot")


def emit(value):
    print(json.dumps(value))
    sys.exit()


if Path(sys.argv[0]).name == "land_backend.py":
    requested, fault = args
    turn = {"modelSelection": {"model": requested}}
    if fault == "projected":
        turn.update(activeAttemptId="attempt", providerModel=requested)
    elif fault != "missing-model":
        turn.update(executedModel=requested + {"wrong-model": "-other", "effort": "-xhigh"}.get(fault, ""))
    emit(turn)

if Path(sys.argv[0]).name == "t3":
    if args[:3] in (["workflow", "start", "land"], ["workflow", "start", "review"]):
        Path("launch").write_text(args[args.index("--input") + 1])
        emit({"runId": "landing"})
    if args[:3] == ["workflow", "start", "agent-cases"]:
        with open("cases", "a") as out:
            print(json.dumps([args[args.index("--key") + 1], json.loads(args[args.index("--input") + 1])]), file=out)
        sys.exit(1) if Path("no-cases").exists() else emit({"runId": "cases-run"})
    # A run no test listed in "runs" has ended. None is a run T3 does not know.
    if args[:2] == ["workflow", "show"]:
        data = json.loads(Path("snapshot").read_text())
        if data["fault"] == "taken" and "reviewed" in data:
            Path(data["take"]).write_text(data["entry"])
        run = json.loads(Path("runs").read_text()).get(args[2], {"status": "completed", "endedAt": "then"})
        emit({"run": run}) if run else sys.exit(1)
    if args[:2] == ["workflow", "questions"]:
        emit([])
    assert args[:3] == ["workflow", "start", "decision"]
    Path("decision").write_text(args[args.index("--input") + 1])
    key = args[args.index("--key") + 1]
    for prefix, card in (("land-intent-reserved-", "reserved"), ("land-finding-", "risk")):
        if key.startswith(prefix):
            emit({"runId": card})
    # Each distinct intent opens its own card, even for a batch answer, and so does each distinct question about the fit.
    ids = Path("decision-ids")
    cards = json.loads(ids.read_text()) if ids.exists() else {}
    kind = "fits" if key.startswith("land-fits-") else "card"
    count = sum(card.startswith(kind) for card in cards.values())
    cards.setdefault(key, kind + ("-" + str(count + 1) if count else ""))
    ids.write_text(json.dumps(cards))
    emit({"runId": cards[key]})

if args[:2] == ["repo", "view"]:
    print("cartwmic/dotfiles")
    sys.exit()
if Path(sys.argv[0]).name == "plane-item" and args[:1] == ["show"]:
    emit({"key": args[1], "title": "Price", "messages": [], "off_t3": True})
data = json.loads(Path("snapshot").read_text())
if Path(sys.argv[0]).name == "gh":
    # "failRead" is the one GitHub call that fails, counted from the start.
    asked = sum(json.loads(line)[0] in ("api", "pr") for line in Path("calls").read_text().splitlines())
    if data["fault"] == "down" or asked == data.get("failRead"):
        sys.exit(1)
if Path(sys.argv[0]).name == "plane-item":
    if args == ["exists", "AGENT-467"]:
        sys.exit(1 if data["fault"] == "plane" else 0)
    assert args[1] == "AGENT-467" and args[0] in ("comment", "transition")
    with open("plane", "a") as out:
        print(json.dumps([*args, sys.stdin.read() if args[0] == "comment" else ""]), file=out)
    sys.exit(1 if data["fault"] == "plane-down" else 0)
if args[:2] == ["pr", "view"]:
    emit(data[args[2]])
if args[0] == "api":
    if args[1] == "graphql":
        assert "reviews(" in " ".join(args)
        emit({"data": {"repository": {"pullRequest": {"reviews": {
            "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})
    if args[-1] == ".private":
        emit(False)
    if args[1] == "--paginate":
        if args[-1] == "graphql":
            nodes = [{"isResolved": False, "comments": {"nodes": [{"fullDatabaseId": n, "createdAt": "2026-01-01T00:00:00Z", "body": "why?", "author": {"login": login}}]}}
                     for n, login in enumerate(data.get("threads", []) + (data.get("integrationThreads", []) if "pr=9" in args else []))]
            if data["fault"] == "threads-unreadable":
                emit({"data": {"repository": None}})
            emit({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": nodes, "pageInfo": {"hasNextPage": False}}}}}})
        # "late" is a comment that arrives while the checks run. "commentsOn" is the only PR that has them.
        if "/issues/%s" % data.get("commentsOn", "") in args[-1] and (data["fault"] != "late" or data.get("reads")):
            emit(data.get("comments", []))
        emit([])
    route = args[1].split("/", 3)[-1]
    if route == "commits/main":
        if data["fault"] == "move":
            original = data["base"]
            data["base"] = data["moved"]
            save()
            emit({"sha": original})
        emit({"sha": data["base"]})
    if route == "branches/main/protection/required_status_checks":
        if data["fault"] == "plan-limit":
            print("gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)", file=sys.stderr)
            sys.exit(1)
        if data["fault"] == "network":
            print("gh: connection failed", file=sys.stderr)
            sys.exit(1)
        if data["fault"].startswith("unprotected") or data["fault"] == "forbidden":
            code = 403 if data["fault"] == "forbidden" else 404
            print("gh: request failed (HTTP %d)" % code, file=sys.stderr)
            sys.exit(1)
        if data["fault"] == "protection-changed":
            data["fault"] = "non-strict"
            save()
            emit({"contexts": ["build", "test", "land/reviewed"], "strict": True})
        checks = {"contexts": ["build", "test", "land/reviewed"]}
        if data["fault"] != "missing-strict":
            checks["strict"] = data["fault"] != "non-strict"
        emit(checks)
    if route.startswith("actions/workflows"):
        if data["fault"] == "unprotected-404":
            print("gh: Not Found (HTTP 404)", file=sys.stderr)
            sys.exit(1)
        pages = [{"workflows": [{"state": "disabled_manually"}]}]
        if data["fault"] == "unprotected-registering":
            pages.append({"workflows": [{"state": "active"}]})
        emit(pages if "--paginate" in args and "--slurp" in args else pages[0])
    if route.startswith("pulls?state=open&"):
        assert "--paginate" in args and "--slurp" in args
        # Newest first and on two pages, as GitHub gives them.
        found = [dict(data[key], number=int(key), head={"ref": "work", **data[key]["head"]}) for key in sorted(data, key=len) if key.isdigit() and data[key]["state"] == "open"][::-1]
        emit([found[:2], found[2:]])
    if route.startswith("pulls/"):
        target = data[route.split("/")[1]]
        if target.get("merged") and data["fault"] in ("merge-lag", "merge-timeout"):
            reads = data.get("merge_reads", 0)
            data["merge_reads"] = reads + 1
            save()
            if reads == 0 or data["fault"] == "merge-timeout":
                emit(dict(target, merged=False))
            if reads == 1:
                emit(dict(target, merge_commit_sha=None))
        emit(target)
    if route.startswith("statuses/"):
        assert "context=land/reviewed" in args and "state=success" in args
        if data["fault"] == "status-failed":
            sys.exit(1)
        data["reviewed"] = route.split("/")[1]
        save()
        emit({})
    if route.startswith("commits/"):
        head = route.split("/")[1]
        if data["fault"] in ("unprotected-empty", "unprotected-404", "unprotected-registering"):
            if "/statuses?" in route:
                emit([[]])
            if "check-runs" in route and data["fault"] != "unprotected-registering":
                emit([{"check_runs": []}])
        if data["fault"] == "unprotected-delayed" and ("/statuses?" in route or "check-runs" in route):
            # The two source heads advertise distinct signals. The integration starts empty,
            # then gets one check, both checks, and finally the commit status.
            first, second = (data[k]["head"]["sha"] for k in ("7", "8"))
            integration = head == data["9"]["head"]["sha"]
            if integration and "check-runs" in route:
                data["round"] = data.get("round", 0) + 1
                save()
            step = data.get("round", 0)
            if "/statuses?" in route:
                emit([[{"context": "external", "state": "success"}]] if head == second or (integration and step >= 4) else [[]])
            names = ["build"] if head == first else ["test"] if head == second else ["build", "test"][:max(0, step - 1)]
            runs = [{"name": name, "head_sha": head, "status": "completed", "conclusion": "success"} for name in names]
            if head == first or (integration and step >= 2):
                runs.append({**data["conditionalCheck"], "head_sha": head, "status": "completed"})
            emit([{"check_runs": runs}])
        if "/statuses?" in route:
            state = "failure" if data["fault"] == "unprotected-status" else "success"
            emit([[{"context": "external", "state": state}], [{"context": "external", "state": "failure"}]])
        if "check-runs" in route:
            assert "--paginate" in args and "--slurp" in args
            reads = data.get("reads", 0)
            data["reads"] = reads + 1
            save()
            # "breaks" is a file that fails the tests in a combined commit, and "checks" says what a head's own tests gave.
            combined = "9" in data and data["9"]["head"]["sha"] == head
            broken = combined and data.get("breaks") and git("ls-tree", "--name-only", head, *data["breaks"])
            if broken and "repaired" in data:  # Another change repairs main while these tests run.
                data["base"] = data.pop("repaired")
                save()
            own = data.get("checks", {}).get(head)
            delayed = data["fault"] in ("delayed", "unprotected-registering")
            if delayed and reads == 0:
                emit([{"check_runs": []}])
            pending = delayed and reads == 1 or own == "pending"
            names = ["ci-ok"] if args[1].startswith("repos/cartwmic/dotfiles/") else ["build", "test"]
            pages = [{"check_runs": [{"app": {"slug": "github-actions"}, "name": name,
                      "status": "in_progress" if pending else "completed",
                      "head_sha": "0" * 40 if data["fault"] == "wrong-head" else head,
                      "conclusion": None if pending else "failure" if data["fault"] in ("red", "unprotected-red") or broken or own == "failure" else "success"}]}
                     for name in names]
            pages[0]["check_runs"].append({"name": "land/reviewed", "status": "queued",
                                           "app": {"slug": "github-actions"}, "head_sha": head})
            for number, run in enumerate(pages[0]["check_runs"]):
                run["id"] = 100 + number
            # What an earlier (id 1) or a later (id 999) test run of the same head gave.
            pages[0]["check_runs"][:0] = [{**pages[0]["check_runs"][0], "id": int(run), "conclusion": how} for run, how in data.get("again", {}).get(head, {}).items()]
            if broken:  # The other jobs of the run and how each ended.
                pages[0]["check_runs"] += [{"name": name, "status": "completed", "conclusion": how, "app": {"slug": "github-actions"}, "head_sha": head}
                                           for name, how in data.get("jobs", {}).items()]
            emit(pages)
        parent = "0" * 40 if data["fault"] == "race" else git("rev-parse", head + "^")
        emit({"sha": head, "parents": [{"sha": parent}], "commit": {"tree": {"sha": git("rev-parse", head + "^{tree}")}}})
if args[:2] == ["pr", "create"]:
    ref = args[args.index("--head") + 1]
    head = git("ls-remote", "origin", "refs/heads/" + ref).split()[0]
    data["9"] = dict(data["7"], head=dict(data["7"]["head"], sha=head), body=args[args.index("--body") + 1])
    save()
    print("https://github.com/cartwmic/dotfiles/pull/9")
    sys.exit()
if args[:2] == ["pr", "merge"]:
    if data["fault"] == "merge-refused":
        sys.exit(1)
    target = data[args[2]]
    head = target["head"]["sha"]
    assert data.get("reviewed") == (None if "--admin" in args else head)
    assert head == args[args.index("--match-head-commit") + 1]
    assert "--squash" in args or "--merge" in args
    merged = git("commit-tree", git("rev-parse", head + "^{tree}"), "-p", data["base"], "-m", "merged")
    target.update(merged=True, merge_commit_sha=merged, state="closed")
    save()
    if Path("cut").exists() and json.loads(Path("cut").read_text())["after"]:
        hold()
    sys.exit(data["fault"] == "merge-error")
raise ValueError(args)

#!/usr/bin/env python3
"""Local GitHub CLI transcript backed by real Git objects. No network or credentials."""
import json
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
with open("calls", "a") as out:
    print(json.dumps(args), file=out)


def git(*argv):
    return subprocess.check_output(["git", *argv], text=True).strip()


def emit(value):
    print(json.dumps(value))
    sys.exit()


if Path(sys.argv[0]).name == "t3":
    if args[:3] == ["workflow", "start", "land"]:
        Path("launch").write_text(args[args.index("--input") + 1])
        emit({"runId": "landing"})
    assert args[:3] == ["workflow", "start", "decision"]
    Path("decision").write_text(args[args.index("--input") + 1])
    emit({"runId": "card"})

if args[:2] == ["repo", "view"]:
    print("cartwmic/dotfiles")
    sys.exit()
data = json.loads(Path("snapshot").read_text())
if args[0] == "api":
    if args[1] == "--paginate":
        if "/issues/" in args[2] and data["fault"] == "unread":
            emit([{"id": 5, "body": "please read", "user": {"login": "owner"}}])
        emit([])
    route = args[1].split("/", 3)[-1]
    if route == "commits/main":
        emit({"sha": data["base"]})
    if route.startswith("pulls/"):
        emit(data[route.split("/")[1]])
    if route.startswith("statuses/"):
        assert "context=land/reviewed" in args
        emit({})
    if route.startswith("commits/"):
        head = route.split("/")[1]
        if "check-runs" in route:
            emit({"check_runs": [{"app": {"slug": "github-actions"}, "name": "ci-ok",
                                  "head_sha": head, "conclusion": "failure" if data["fault"] == "red" else "success"}]})
        parent = "0" * 40 if data["fault"] == "race" else git("rev-parse", head + "^")
        emit({"sha": head, "parents": [{"sha": parent}], "commit": {"tree": {"sha": git("rev-parse", head + "^{tree}")}}})
if args[:2] == ["pr", "checks"]:
    assert "--required" in args and "--watch" in args
    sys.exit()
if args[:2] == ["pr", "create"]:
    ref = args[args.index("--head") + 1]
    head = git("ls-remote", "origin", "refs/heads/" + ref).split()[0]
    data["9"] = dict(data["7"], head=dict(data["7"]["head"], sha=head), body=args[args.index("--body") + 1])
    Path("snapshot").write_text(json.dumps(data))
    print("https://github.com/cartwmic/dotfiles/pull/9")
    sys.exit()
if args[:2] == ["pr", "merge"]:
    target = data[args[2]]
    head = target["head"]["sha"]
    assert head == args[args.index("--match-head-commit") + 1]
    assert "--squash" in args or "--merge" in args
    merged = git("commit-tree", git("rev-parse", head + "^{tree}"), "-p", data["base"], "-m", "merged")
    target.update(merged=True, merge_commit_sha=merged)
    Path("snapshot").write_text(json.dumps(data))
    sys.exit()
raise ValueError(args)

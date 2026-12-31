#!/usr/bin/env python3
"""Local GitHub CLI transcript backed by real Git objects. No network or credentials.

Supports both standalone invocation (as gh, t3, plane-item, or land_backend.py) and
persistent `--serve DIR` mode so test_land_workflow.py avoids paying Python startup
hundreds of times per test while keeping the exact same dispatch and file semantics.
"""
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()


class _Done(Exception):
    def __init__(self, code=0):
        self.code = code


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _hold(cwd, client_pid, server_ppid=None):
    """Never answer before the test is over, unless it names this stop in "go": T3 was killed while this command ran."""
    cut_path = cwd / "cut"
    stop = json.loads(cut_path.read_text())["id"]
    cut_path.rename(cwd / "held")
    go_path = cwd / ("go-" + stop)
    over_path = cwd / "over"
    while not go_path.exists():
        if over_path.exists():
            raise _Done(1)
        if client_pid is not None and not _pid_alive(client_pid):
            raise _Done(1)
        if server_ppid is not None and os.getppid() != server_ppid:
            raise _Done(1)
        time.sleep(0.02)


def dispatch(prog_name, args, cwd, stdin_text, client_pid=None, server_ppid=None):
    """Run one CLI invocation against `cwd` and return `(exit_code, stdout, stderr)`."""
    cwd = Path(cwd)
    out_buf = io.StringIO()
    err_buf = io.StringIO()

    def emit(value):
        out_buf.write(json.dumps(value) + "\n")
        raise _Done(0)

    def git(*argv):
        return subprocess.check_output(["git", *argv], cwd=str(cwd), text=True).strip()

    def save(data):
        """Swap the file in one step: `land` checks several PRs at a time, and another call must never read half of it."""
        new = cwd / ("snapshot-%d-%d" % (os.getpid(), threading.get_ident()))
        new.write_text(json.dumps(data))
        new.replace(cwd / "snapshot")

    try:
        if prog_name == "land_backend.py":
            requested, fault = args
            turn = {"modelSelection": {"model": requested}}
            if fault == "projected":
                turn.update(activeAttemptId="attempt", providerModel=requested)
            elif fault != "missing-model":
                turn.update(executedModel=requested + {"wrong-model": "-other", "effort": "-xhigh"}.get(fault, ""))
            emit(turn)

        hold_before = False
        with _LOCK:
            if (cwd / "over").exists():  # The test ended, and nothing answers any more.
                raise _Done(1)
            calls_path = cwd / "calls"
            with open(calls_path, "a") as out:
                print(json.dumps(args), file=out)
            cut_path = cwd / "cut"
            if prog_name in ("gh", "t3") and cut_path.exists():
                cut = json.loads(cut_path.read_text())
                calls = [json.loads(line) for line in calls_path.read_text().splitlines()]
                if following := cut.get("following"):
                    # The final PR read follows the second owner comment check.
                    checks = [i for i, call in enumerate(calls) if any(following in arg for arg in call)]
                    calls = calls[checks[1] + 1:] if len(checks) >= 2 else []
                def matches(call):
                    return any(arg.endswith(cut["text"]) if following else cut["text"] in arg for arg in call)
                if matches(args) and sum(map(matches, calls)) == cut["count"] and not cut["after"]:
                    hold_before = True
        if hold_before:
            _hold(cwd, client_pid, server_ppid)

        hold_after = False
        with _LOCK:
            if prog_name == "t3":
                if args[:3] in (["workflow", "start", "land"], ["workflow", "start", "review"]):
                    (cwd / "launch").write_text(args[args.index("--input") + 1])
                    emit({"runId": "landing"})
                if args[:3] == ["workflow", "start", "agent-cases"]:
                    (cwd / "cases").touch()
                    emit({"runId": "cases-run"})
                # A run no test listed in "runs" has ended. None is a run T3 does not know.
                if args[:2] == ["workflow", "show"]:
                    data = json.loads((cwd / "snapshot").read_text())
                    if data["fault"] == "taken" and "reviewed" in data:
                        Path(data["take"]).write_text(data["entry"])
                    run = json.loads((cwd / "runs").read_text()).get(args[2], {"status": "completed", "endedAt": "then"})
                    if run:
                        emit({"run": run})
                    raise _Done(1)
                if args[:2] == ["workflow", "questions"]:
                    emit([])
                assert args[:3] == ["workflow", "start", "decision"]
                (cwd / "decision").write_text(args[args.index("--input") + 1])
                key = args[args.index("--key") + 1]
                for prefix, card in (("land-intent-reserved-", "reserved"), ("land-finding-", "risk")):
                    if key.startswith(prefix):
                        emit({"runId": (cwd / "risk-id").read_text() if card == "risk" and (cwd / "risk-id").exists() else card})
                # Each distinct intent opens its own card, even for a batch answer, and so does each distinct question about the fit.
                ids = cwd / "decision-ids"
                cards = json.loads(ids.read_text()) if ids.exists() else {}
                kind = "fits" if key.startswith("land-fits-") else "card"
                count = sum(card.startswith(kind) for card in cards.values())
                cards.setdefault(key, kind + ("-" + str(count + 1) if count else ""))
                ids.write_text(json.dumps(cards))
                emit({"runId": cards[key]})

            if args[:2] == ["repo", "view"]:
                out_buf.write("cartwmic/dotfiles\n")
                raise _Done(0)
            if prog_name == "plane-item" and args[:1] == ["show"] and args[1] != "TASK-8":
                snap = json.loads((cwd / "snapshot").read_text()) if (cwd / "snapshot").exists() else {}
                item_cfg = (snap.get("plane_items") or {}).get(args[1])
                if isinstance(item_cfg, dict):
                    if item_cfg.get("exit"):
                        raise _Done(int(item_cfg["exit"]))
                    emit({"key": args[1], "title": args[1], "group": item_cfg.get("group", "started"), "messages": [], "off_t3": True, "comments": []})
                emit({"key": args[1], "title": args[1], "messages": [], "off_t3": True, "comments": []})
            data = json.loads((cwd / "snapshot").read_text())
            if prog_name == "gh":
                # "failRead" is the one GitHub call that fails, counted from the start.
                asked = sum(json.loads(line)[0] in ("api", "pr") for line in (cwd / "calls").read_text().splitlines())
                if data["fault"] == "down" or asked == data.get("failRead"):
                    raise _Done(1)
            if prog_name == "plane-item":
                if args[1] == "TASK-8":
                    shared = cwd / "shared-list"
                    rows = json.loads(shared.read_text()) if shared.exists() else []
                    if args[0] == "show":
                        emit({"key": args[1], "group": "started", "comments": rows})
                    assert args[0] == "comment"
                    rows.append({"id": str(len(rows) + 1), "text": stdin_text})
                    shared.write_text(json.dumps(rows))
                    lost = cwd / "lose-confirmation"
                    if lost.exists():
                        lost.unlink()
                        raise _Done(1)
                    raise _Done(0)
                if args == ["exists", "AGENT-467"]:
                    raise _Done(1 if data["fault"] == "plane" else 0)
                assert args[1] == "AGENT-467" and args[0] in ("comment", "transition")
                with open(cwd / "plane", "a") as out:
                    print(json.dumps([*args, stdin_text if args[0] == "comment" else ""]), file=out)
                raise _Done(1 if data["fault"] == "plane-down" else 0)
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
                if "mini" in data:
                    mini = data["mini"]
                    target = data[str(mini["run"]["pull_requests"][0]["number"])]
                    if mini.get("watch") and "/check-runs?" in route:
                        app = {"slug": "github-actions"}
                        finished = (cwd / "sent").exists()
                        aggregate = dict(mini["aggregate"][0], id=45, app=app)
                        if finished:
                            aggregate.update(status="completed", conclusion="success")
                        emit([{"check_runs": [dict(mini["job"], app=app), aggregate]}])
                    if args[1] == "repos/cartwmic/dotfiles":
                        emit(mini["repository"])
                    if route == "user":
                        emit({"id": mini["account"]})
                    if route == "actions/workflows/ci.yml/runs?event=pull_request&head_sha=" + target["head"]["sha"] + "&per_page=100":
                        emit({"total_count": 1, "workflow_runs": [mini["run"]]})
                    if route == "actions/runs/33/attempts/2/jobs?per_page=100":
                        job = mini["job"]
                        jobs = [job] + mini.get("aggregate", [])
                        emit({"total_count": len(jobs), "jobs": jobs})
                    if route == "commits/" + target["merge_commit_sha"] + "/statuses?per_page=100":
                        pending = cwd / "pending"
                        history = mini.get("history", {}).get(target["merge_commit_sha"], [])
                        emit([[json.loads(pending.read_text())] if pending.exists() else [], mini.get("statuses", []) + history])
                    if route == "check-runs/44/annotations":
                        emit([] if mini.get("external") else [{"message": "The job was not acquired by Runner of type hosted even after multiple attempts"}])
                    if route == "statuses/" + target["merge_commit_sha"]:
                        row = dict(arg.split("=", 1) for arg in args if "=" in arg)
                        row["creator"] = {"id": mini["account"]}
                        if row["state"] == "pending":
                            row["id"] = 45
                            (cwd / "pending").write_text(json.dumps(row))
                        else:
                            (cwd / "sent").write_text(json.dumps(row))
                        emit(row)
                if route == "commits/main":
                    if data["fault"] == "move":
                        original = data["base"]
                        data["base"] = data["moved"]
                        save(data)
                        emit({"sha": original})
                    emit({"sha": data["base"]})
                if route == "branches/main/protection/required_status_checks":
                    if data["fault"] == "plan-limit":
                        err_buf.write("gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)\n")
                        raise _Done(1)
                    if data["fault"] == "network":
                        err_buf.write("gh: connection failed\n")
                        raise _Done(1)
                    if data["fault"].startswith("unprotected") or data["fault"] == "forbidden":
                        code = 403 if data["fault"] == "forbidden" else 404
                        err_buf.write("gh: request failed (HTTP %d)\n" % code)
                        raise _Done(1)
                    if data["fault"] == "protection-changed":
                        data["fault"] = "non-strict"
                        save(data)
                        emit({"contexts": ["build", "test", "land/reviewed"], "strict": True})
                    checks = {"contexts": ["build", "test", "land/reviewed"]}
                    if data["fault"] != "missing-strict":
                        checks["strict"] = data["fault"] != "non-strict"
                    emit(checks)
                if route.startswith("actions/workflows"):
                    if data["fault"] == "unprotected-404":
                        err_buf.write("gh: Not Found (HTTP 404)\n")
                        raise _Done(1)
                    pages = [{"workflows": [{"state": "disabled_manually"}]}]
                    if data["fault"] in ("unprotected-registering", "unprotected-active"):
                        pages.append({"workflows": [{"state": "active"}]})
                    if data["fault"] == "unprotected-none":
                        pages = [{"workflows": []}]
                    total = sum(len(page["workflows"]) for page in pages)
                    for page in pages:
                        page["total_count"] = total + int(data["fault"] == "unprotected-incomplete")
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
                        save(data)
                        if reads == 0 or data["fault"] == "merge-timeout":
                            emit(dict(target, merged=False))
                        if reads == 1:
                            emit(dict(target, merge_commit_sha=None))
                    if not target.get("merged") and "merge_commit_sha" not in target:
                        target = dict(target, merge_commit_sha="b" * 40,
                                      base={"repo": {"owner": {"id": 8123}}, **target["base"]})
                    emit(target)
                if route.startswith("statuses/"):
                    assert "context=land/reviewed" in args and "state=success" in args
                    if data["fault"] == "status-failed":
                        raise _Done(1)
                    data["reviewed"] = route.split("/")[1]
                    save(data)
                    emit({})
                if route.startswith("commits/"):
                    head = route.split("/")[1]
                    if data["fault"] == "unprotected-third-failure":
                        if "/statuses?" in route:
                            if head == data["9"]["head"]["sha"]:
                                data["polls"] = data.get("polls", 0) + 1
                                save(data)
                                if data["polls"] >= 3:
                                    emit([[{"context": "external", "state": "failure"}]])
                            emit([[]])
                        if "check-runs" in route:
                            emit([{"check_runs": []}])
                    if data["fault"] == "unprotected-late-source":
                        if "/statuses?" in route:
                            if data.get("reviewed") and head == data["8"]["head"]["sha"]:
                                emit([[{"context": "source-only", "state": "success"}]])
                            emit([[]])
                        if "check-runs" in route:
                            emit([{"check_runs": []}])
                    if data["fault"] in ("unprotected-late-failure", "unprotected-late-pending"):
                        if "/statuses?" in route:
                            if head == data.get("reviewed"):
                                emit([[{"context": "external", "state": data["fault"].split("-")[-1]}]])
                            emit([[]])
                        if "check-runs" in route:
                            emit([{"check_runs": []}])
                    if data["fault"] in ("unprotected-empty", "unprotected-404", "unprotected-registering",
                                         "unprotected-none", "unprotected-active", "unprotected-incomplete"):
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
                            save(data)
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
                        save(data)
                        # "breaks" is a file that fails the tests in a combined commit, and "checks" says what a head's own tests gave.
                        combined = "9" in data and data["9"]["head"]["sha"] == head
                        broken = combined and data.get("breaks") and git("ls-tree", "--name-only", head, *data["breaks"])
                        if broken and "repaired" in data:  # Another change repairs main while these tests run.
                            data["base"] = data.pop("repaired")
                            save(data)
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
                        if "macSuite" in data:
                            ok = pages[0]["check_runs"][0]
                            ok["check_suite"] = {"id": 71}
                            pages[0]["check_runs"].append({**ok, "name": "mise-tests", "id": 44,
                                "check_suite": {"id": data["macSuite"]}, "conclusion": data.get("macResult", "cancelled")})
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
                save(data)
                out_buf.write("https://github.com/cartwmic/dotfiles/pull/9\n")
                raise _Done(0)
            if args[:2] == ["pr", "merge"]:
                if data["fault"] == "merge-refused":
                    raise _Done(1)
                target = data[args[2]]
                head = target["head"]["sha"]
                assert data.get("reviewed") == (None if "--admin" in args else head)
                assert head == args[args.index("--match-head-commit") + 1]
                assert "--squash" in args or "--merge" in args
                merged = git("commit-tree", git("rev-parse", head + "^{tree}"), "-p", data["base"], "-m", "merged")
                target.update(merged=True, merge_commit_sha=merged, state="closed")
                save(data)
                if (cwd / "cut").exists() and json.loads((cwd / "cut").read_text())["after"]:
                    hold_after = True
                else:
                    raise _Done(1 if data["fault"] == "merge-error" else 0)
            if not hold_after:
                raise ValueError(args)
        if hold_after:
            _hold(cwd, client_pid, server_ppid)
            raise _Done(1 if data["fault"] == "merge-error" else 0)
    except _Done as done:
        return int(done.code), out_buf.getvalue(), err_buf.getvalue()
    except Exception as exc:
        err_buf.write(f"{type(exc).__name__}: {exc}\n")
        return 1, out_buf.getvalue(), err_buf.getvalue()
    return 0, out_buf.getvalue(), err_buf.getvalue()


def reply(stdout, stderr, rc):
    def escape(text):
        return text.replace("\\", "\\\\").replace("\n", "\\n").replace("\0", "\\0000")

    return f"{escape(stdout)}\n{escape(stderr)}\n{rc}\n"


def _handle_request(sock_dir, req_id, server_ppid):
    q_path = sock_dir / ("q." + req_id)
    r_path = sock_dir / ("r." + req_id)
    rc, stdout, stderr = 1, "", ""
    try:
        raw = q_path.read_bytes()
        head, _, rest = raw.partition(b"\n")
        prog_name = head.decode("utf-8", "replace")
        cwd_b, _, rest = rest.partition(b"\n")
        cwd = cwd_b.decode("utf-8", "replace")
        ppid_b, _, rest = rest.partition(b"\n")
        argc_b, _, rest = rest.partition(b"\n")
        argc = int(argc_b)
        parts = rest.split(b"\x00", argc)
        args = [p.decode("utf-8", "replace") for p in parts[:argc]]
        stdin_text = parts[argc].decode("utf-8", "replace") if len(parts) > argc else ""
        client_pid = int(req_id) if req_id.isdigit() else None
        rc, stdout, stderr = dispatch(prog_name, args, cwd, stdin_text, client_pid=client_pid, server_ppid=server_ppid)
    except Exception as exc:
        stderr = f"{type(exc).__name__}: {exc}\n"
        rc = 1
    try:
        with open(r_path, "w", encoding="utf-8") as rf:
            q_path.unlink()
            r_path.unlink()
            rf.write(reply(stdout, stderr, rc))
    except OSError:
        pass


def serve(sock_dir):
    sock_dir = Path(sock_dir)
    sock_dir.mkdir(parents=True, exist_ok=True)
    req_fifo = sock_dir / "req"
    if not req_fifo.exists():
        os.mkfifo(req_fifo, 0o600)
    server_ppid = os.getppid()
    fd = os.open(req_fifo, os.O_RDWR)
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    with os.fdopen(fd, "r", encoding="utf-8", buffering=1) as fh:
        for line in fh:
            req_id = line.strip()
            if not req_id or req_id == "STOP":
                break
            threading.Thread(target=_handle_request, args=(sock_dir, req_id, server_ppid), daemon=True).start()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
        sys.exit(0)
    prog = Path(sys.argv[0]).name
    stdin_text = sys.stdin.read() if prog == "plane-item" and len(sys.argv) > 1 and sys.argv[1] == "comment" else ""
    rc, stdout, stderr = dispatch(prog, sys.argv[1:], os.getcwd(), stdin_text, client_pid=os.getppid())
    if stdout:
        sys.stdout.write(stdout)
    if stderr:
        sys.stderr.write(stderr)
    sys.exit(rc)

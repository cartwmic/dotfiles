#!/usr/bin/env python3
"""pr_plane_key.py: the personal-profile half of `pr-body-check` (rendered into the shim by chezmoi on `personal` only; the work profile never gets this file).

usage: pr_plane_key.py gate     [pr-body-check arguments]   the Plane key gate: every PR body names a real Plane work item
       pr_plane_key.py degraded [pr-body-check arguments]   the body rules that run on personal, where the coordinator's pr-body-check.ts is not run

`gate` reads the body the arguments name: the file of `--body-file F`, else the pull request of `REPO PR` (or `--pr N [--repo R]`), read with `gh pr view`. The body must hold a line
`Plane: PROJ-N` (a project identifier, a dash, a sequence number). Each key is checked with `plane-item exists KEY`, the one place that talks to Plane. A body with no such line, a malformed
key, a key Plane does not have, a Plane error of any kind (4xx, 5xx, timeout, key refused), a missing `plane-item` and an unreadable body are all a refusal (exit 1, or 127 for a missing
helper, 2 for arguments the gate cannot read): the gate never passes on an error.

Every deferred finding in the body must also name a live Plane work item: a line starting with `DEFER` must read exactly `DEFER (PROJ-N): text` (fenced code and inline code spans are
ignored, list and quote marks and bold are stripped, `DEFERRED` and a lowercase `defer` are not deferrals), and each key is read with `plane-item show KEY --no-comments`: exit 3 (no such item)
refuses as `defer-plane-key`, a Done or Cancelled item as `defer-closed`, a malformed line as `defer-malformed`, and Plane that cannot be read (any other exit) as `defer-unverified`: a
deferral never passes on a key nobody could check. The same grammar runs on review replies in workflow_clients/plane-lifecycle.ts (tests/t3-workflows/defer_cases.json drives both).

`Plane: none` (or no Plane line at all) is accepted for one thing only: a script-made pin or release PR, found by its title, its head branch and every changed file together, from the
pull request itself (so only where a PR exists: the `REPO PR` forms). The four kinds are written below (PIN_KINDS); a normal PR with `Plane: none` is refused. Every use is logged as `exempt`.

`degraded` is what `pr-body-check` runs on `personal` after the gate (the coordinator's pr-body-check.ts and the legacy coordinator checkout are not used there): the checks that need only text or GitHub. It refuses a
body that still holds a raw claim token (the expansion needs the coordinator's claims store), copies the body to `--claims-out` for `pr-open`, and, in the merge form, requires the head's
own check runs to be complete and green (`gh pr view --json statusCheckRollup`: none, pending or red is a refusal, as nothing else then looks at the PR's head). It prints and logs the
rules it did not run (LOST). Public-text and the review-thread checks are already native in the shim and run either way.

Log: one JSON line per run in ${XDG_STATE_HOME:-~/.local/state}/agent-harness/pr-body-check.jsonl (PR_BODY_CHECK_LOG names another file): time, mode, form, repo, PR number, outcome
(`ok`, `exempt`, `refused`, `degraded`), the reason, a kind for an exemption, the keys checked and the duration. Never a body, a title or a token.
Environment (the tests use these): PR_BODY_CHECK_GH (the gh binary), PR_BODY_CHECK_PLANE_ITEM (the plane-item binary), PR_BODY_CHECK_REFUSE (the agent-refuse binary), PR_BODY_CHECK_TIMEOUT (seconds, default 90).
Exit 0 passed, 1 refused, 2 arguments the gate cannot read, 127 a helper is missing.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

TOOL = "pr-body-check"
KEY_LINE = re.compile(r"^\s*Plane:[ \t]*(.*?)[ \t\r]*$", re.I | re.M)
KEY = re.compile(r"[A-Za-z][A-Za-z0-9]*-[0-9]+")
VALUE_FLAGS = {"body-file", "claims-out", "commits-file", "diff-file", "files-file", "head", "pr", "repo", "base", "title", "owner-approved"}
TIMEOUT = int(os.environ.get("PR_BODY_CHECK_TIMEOUT") or 90)  # seconds for one gh or plane-item call; the tests shorten it
DEFAULT_OWNER = "cartwmic"

# The script-made kinds, as the coordinator's intent-review-check.ts lists them (title, head branch and every changed file together). The loop-engine pin may also carry the two
# agent-kit pin files: loop_engine_bump.py --pr N and agent_kit_bump.py --pr N commit them onto the same PR (both scripts allow exactly that union).
KIT_PIN_FILES = ("dot_local/share/agent-kit/package.json", "dot_local/share/agent-kit/package-lock.json")
LOOP_ENGINE_SKILLS = "dot_local/share/agent-harness/canonical/skills/"
PIN_KINDS = (
    {"kind": "agent-kit-pin", "repo": "cartwmic/dotfiles", "title": re.compile(r"chore\(agent-kit\): pin @cartwmic/agent-kit \d+\.\d+\.\d+"), "branch": re.compile(r"agent-kit-v\d.*"),
     "files": lambda p: p in KIT_PIN_FILES},
    {"kind": "loop-engine-pin", "repo": "cartwmic/dotfiles", "title": re.compile(r"feat\(loop-engine\): (?:import v\d[\w.-]* skills; )?bump pins to \d[\w.-]*"),
     "branch": re.compile(r"loop-engine-v\d.*"), "files": lambda p: p == "dot_config/mise/config.toml" or p.startswith(LOOP_ENGINE_SKILLS) or p in KIT_PIN_FILES},
    {"kind": "agent-kit-release-prep", "repo": "cartwmic/agent-kit", "title": re.compile(r"release: v\d+\.\d+\.\d+"), "branch": None,
     "files": lambda p: p in ("package.json", "package-lock.json")},
    {"kind": "loop-engine-release-prep", "repo": "cartwmic/loop-engine", "title": re.compile(r"release: prepare v\d+\.\d+\.\d+"), "branch": None,
     "files": lambda p: p in ("CHANGELOG.md", "Cargo.lock", "Cargo.toml")},
)

# What the coordinator's pr-body-check.ts does that the personal run does not: named so the owner reads the loss, not guesses it.
LOST = (
    "principles table in the PR record (needs pr-record)", "bookkeeping and history in the body", "task ids in title, body and diff", "Decisions and Promises lines",
    "proven-head, description-checked and narrative-fresh rules (need the record or the claims store)", "record jobs and the per-change suite", "intent-review rule",
    "known-limits-record", "claim-token expansion",
)


class Refuse(Exception):
    def __init__(self, reason, message, code=1):
        super().__init__(message)
        self.reason, self.code = reason, code


def parse(argv):
    """The pr-body-check arguments the gate reads: repo, pr, body_file, claims_out, skip_review, flags (long name -> last value)."""
    flags, positional, i = {}, [], 0
    skip_review = False
    while i < len(argv):
        word = argv[i]
        if word == "--skip-intent-review":
            skip_review = True
        elif word.startswith("--") and word[2:].partition("=")[0] in VALUE_FLAGS:
            name, eq, value = word[2:].partition("=")
            if not eq:
                i += 1
                value = argv[i] if i < len(argv) else ""
            flags[name] = value
        elif word.startswith("--"):
            pass
        else:
            positional.append(word)
        i += 1
    repo, pr = flags.get("repo"), flags.get("pr")
    if len(positional) >= 2 and positional[1].isdigit():
        repo, pr = positional[0], positional[1]
    merge_form = len(positional) >= 2 and positional[1].isdigit() and not skip_review and "body-file" not in flags
    return {"repo": normal_repo(repo), "pr": pr if pr and pr.isdigit() else None, "body_file": flags.get("body-file"), "claims_out": flags.get("claims-out"),
            "skip_review": skip_review, "merge_form": merge_form}


def normal_repo(repo):
    if not repo:
        return None
    return repo if "/" in repo else "%s/%s" % (DEFAULT_OWNER, repo)


def form_name(args):
    if args["merge_form"]:
        return "merge"
    if args["body_file"]:
        return "body-file"
    return "skip-intent-review" if args["skip_review"] else "pr"


def gh_json(args, fields):
    gh = os.environ.get("PR_BODY_CHECK_GH") or "gh"
    cmd = [gh, "pr", "view", args["pr"], "--json", fields] + (["--repo", args["repo"]] if args["repo"] else [])
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refuse("gh-failed", "could not read PR #%s with gh (%s): the check does not pass on an unread PR" % (args["pr"], type(exc).__name__))
    if done.returncode != 0:
        raise Refuse("gh-failed", "gh pr view %s failed (exit %d): the check does not pass on an unread PR" % (args["pr"], done.returncode))
    try:
        data = json.loads(done.stdout)
    except ValueError:
        raise Refuse("gh-failed", "gh pr view %s did not answer JSON" % args["pr"])
    if not isinstance(data, dict):
        raise Refuse("gh-failed", "gh pr view %s answered something that is not an object" % args["pr"])
    return data


def gh_check_pages(args, sha):
    """Every page of the head's check runs, all attempts (filter=all), as `gh api --paginate --slurp` answers them. Same binary and timeout as gh_json. A list that cannot be read refuses as ambiguous: the check does not pass on a list nobody read."""
    gh = os.environ.get("PR_BODY_CHECK_GH") or "gh"
    cmd = [gh, "api", "--paginate", "--slurp", "repos/%s/commits/%s/check-runs?filter=all&per_page=100" % (BUDGET_REPO, sha)]
    prefix = "PR #%s head: %s (the head's check list was not read: " % (args["pr"], text_for("ambiguous"))
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refuse("head-runs", prefix + "%s)" % type(exc).__name__)
    if done.returncode != 0:
        raise Refuse("head-runs", prefix + "gh api exit %d)" % done.returncode)
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise Refuse("head-runs", prefix + "not JSON)")


def read_body(args, pr_facts):
    if args["body_file"]:
        if args["body_file"] == "-":
            raise Refuse("body-unreadable", "--body-file - was not buffered by the shim: the Plane gate cannot read it", 2)
        try:
            return Path(args["body_file"]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise Refuse("body-unreadable", "cannot read the body file %s (%s): the Plane gate does not pass on an unread body" % (args["body_file"], type(exc).__name__))
    if args["pr"]:
        return str(pr_facts().get("body") or "")
    raise Refuse("no-body", "no body to check: give `REPO PR`, `--pr N [--repo R]` or `--body-file F`", 2)


def script_kind(args, facts):
    """The PIN_KINDS entry that this PR is, else None: repo, title, head branch and every changed file must all match, and every changed file must have been listed."""
    files = facts.get("files")
    if not isinstance(files, list) or not files or facts.get("changedFiles") != len(files) or not args["repo"]:
        return None
    names = [f.get("path") for f in files if isinstance(f, dict)]
    if len(names) != len(files) or not all(isinstance(n, str) for n in names):
        return None
    title, branch = str(facts.get("title") or ""), str(facts.get("headRefName") or "")
    for kind in PIN_KINDS:
        if (kind["repo"].lower() == args["repo"].lower() and kind["title"].fullmatch(title) and (kind["branch"] is None or kind["branch"].fullmatch(branch))
                and all(kind["files"](n) for n in names)):
            return kind["kind"]
    return None


def plane_exists(key):
    binary = os.environ.get("PR_BODY_CHECK_PLANE_ITEM") or shutil.which("plane-item")
    if not binary or not (Path(binary).is_file() or shutil.which(binary)):
        raise Refuse("helper-missing", "plane-item is not on PATH (it ships with the dotfiles on personal): apply them", 127)
    try:
        done = subprocess.run([binary, "exists", key], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refuse("plane-error", "plane-item exists %s could not run (%s): the gate does not pass on a Plane error" % (key, type(exc).__name__))
    if done.returncode != 0:
        detail = " ".join((done.stderr or done.stdout or "").split())[:300]
        raise Refuse("plane-key", "Plane has no work item %s, or could not be read (plane-item exit %d: %s). Put a real `Plane: PROJ-N` line in the PR body; the gate does not pass on an error" % (key, done.returncode, detail))


DEFER_LINE = re.compile(r"^DEFER(?:\*\*|__)?[ \t]*\(([A-Za-z][A-Za-z0-9]*-[0-9]+)\)(?:\*\*|__)?:(?:\*\*|__)?[ \t]+(\S.*)$")
CLOSED_GROUPS = ("completed", "cancelled")


def parse_deferrals(text):
    """(valid [(KEY, text)], invalid [(line, reason)]): the same grammar as parseDeferrals in workflow_clients/plane-lifecycle.ts (tests/t3-workflows/defer_cases.json drives both)."""
    plain = re.sub(r"^(`{3,}|~{3,})[^\n]*\n[\s\S]*?^\1[^\n]*$", "", text, flags=re.M)
    plain = re.sub(r"`[^`\n]*`", "", re.sub(r"^(`{3,}|~{3,})[^\n]*\n[\s\S]*$", "", plain, count=1, flags=re.M))
    valid, invalid = [], []
    for raw in plain.split("\n"):
        line, prev = raw.strip(), None
        while prev != line:
            prev = line
            line = re.sub(r"^(?:[-*+]|\d+\.|>)[ \t]+", "", line).strip()
        line = re.sub(r"^(?:\*\*|__)+", "", line)
        if not re.match(r"^DEFER\b", line):
            continue
        found = DEFER_LINE.match(line)
        if found:
            valid.append((found.group(1).upper(), found.group(2).strip()))
        else:
            invalid.append((line[:120], "defer-malformed"))
    return valid, invalid


def plane_show(key):
    """`ok` (its group), `missing` (plane-item exit 3) or `unreachable` (any other failure) for one work item, read without its comments."""
    binary = os.environ.get("PR_BODY_CHECK_PLANE_ITEM") or shutil.which("plane-item")
    if not binary or not (Path(binary).is_file() or shutil.which(binary)):
        raise Refuse("helper-missing", "plane-item is not on PATH (it ships with the dotfiles on personal): apply them", 127)
    try:
        done = subprocess.run([binary, "show", key, "--no-comments"], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return "unreachable", ""
    if done.returncode == 3:
        return "missing", ""
    if done.returncode != 0:
        return "unreachable", ""
    try:
        return "ok", str(json.loads(done.stdout).get("group") or "")
    except (ValueError, AttributeError):
        return "unreachable", ""


def check_deferrals(text):
    """Refuses the first deferral that is malformed, has no Plane item, is on a closed item or could not be checked. Returns the deferred keys."""
    valid, invalid = parse_deferrals(text)
    if invalid:
        raise Refuse("defer-malformed", "a deferred finding must read exactly `DEFER (PROJ-N): text` (a Plane key, a colon, then the text), not `%s`" % invalid[0][0])
    seen = {}
    for key, _ in valid:
        if key not in seen:
            seen[key] = plane_show(key)
        status, group = seen[key]
        if status == "missing":
            raise Refuse("defer-plane-key", "`DEFER (%s)`: Plane has no work item %s. A deferred finding needs a live Plane item: create one, or fix the key" % (key, key))
        if status == "unreachable":
            raise Refuse("defer-unverified", "`DEFER (%s)`: Plane could not be read, so the key was not checked; the gate does not pass a deferral on a key nobody checked" % key)
        if group in CLOSED_GROUPS:
            raise Refuse("defer-closed", "`DEFER (%s)`: %s is already %s. Defer to an open Plane item" % (key, key, group))
    return sorted(seen)


def gate(args):
    """Returns (outcome, extra log fields). Raises Refuse."""
    cache = {}

    def facts():
        if "facts" not in cache:
            cache["facts"] = gh_json(args, "body,title,headRefName,files,changedFiles")
        return cache["facts"]

    pr_bound = bool(args["pr"]) and not args["body_file"]
    body = read_body(args, facts)
    lines = [m.group(1) for m in KEY_LINE.finditer(body)]
    keys = [v for v in lines if KEY.fullmatch(v)]
    nones = [v for v in lines if v.lower() == "none" or v.lower().startswith("none ")]
    bad = [v for v in lines if v not in keys and v not in nones]
    if bad:
        raise Refuse("key-malformed", "the `Plane:` line must be `Plane: PROJ-N` (the project's identifier, a dash, the item's number), not `Plane: %s`" % bad[0][:40])
    if nones or not keys:
        kind = script_kind(args, facts()) if pr_bound else None
        if kind and not keys:
            return "exempt", {"kind": kind}
        if nones and not kind:
            raise Refuse("none-refused", "`Plane: none` is accepted only for a script-made pin or release PR (title, branch and files all matching: agent-kit pin, Loop Engine pin, the two release-prep kinds), "
                         "and only where the PR exists (`pr-body-check REPO PR`). Name the Plane work item this PR is for: `Plane: PROJ-N`")
        if not keys:
            raise Refuse("key-missing", "the PR body has no `Plane: PROJ-N` line. Add the Plane work item this PR is for (create one in Plane if there is none), as its own line")
    for key in keys:
        plane_exists(key)
    return "ok", {"keys": keys, "defer_keys": check_deferrals(body)}


def degraded(args):
    problems = []
    if args["body_file"]:
        if args["body_file"] == "-":
            raise Refuse("body-unreadable", "--body-file - was not buffered by the shim", 2)
        try:
            text = Path(args["body_file"]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise Refuse("body-unreadable", "cannot read the body file %s (%s)" % (args["body_file"], type(exc).__name__))
        if re.search(r"\{\{\s*claim:", text):
            raise Refuse("raw-claim", "the body still holds a claim token: its expansion needs the coordinator's claims store, which the personal profile does not use. Write the evidence in plain text")
        if args["claims_out"]:
            try:
                Path(args["claims_out"]).write_text(text, encoding="utf-8")
            except OSError as exc:
                raise Refuse("claims-out", "cannot write --claims-out %s (%s)" % (args["claims_out"], type(exc).__name__), 2)
    if args["merge_form"]:
        head_runs(args)
    return problems


ADVISORY_CHECKS = frozenset({"ci-time-budget", "reached-lines"})
# The budget repo (AGENT-323): its PR timer is advisory under the new name, and its own names are read by required_budget only.
BUDGET_REPO = "cartwmic/dotfiles"
BUDGET_REPO_ADVISORY_CHECKS = frozenset({"fast-time-budget", "reached-lines"})
RESERVED_CHECKS = frozenset({"ci-time-budget", "tests"})
RUN_URL = re.compile(r"^https://github\.com/cartwmic/dotfiles/actions/runs/(\d+)/job/\d+", re.IGNORECASE)
REMEDY = ("gh run list -w ci.yml -e workflow_dispatch -c <sha>. Active? gh run watch <id> --exit-status --interval 60. Old head? git fetch origin && git merge origin/main && git push. "
          "Undispatched: gh workflow run ci.yml --ref <branch> once. Dispatched? Fix, new SHA, no repeat.")
# Byte-identical to dot_t3/workflows/merge-gate.ts BUDGET_TEXT; `<run-id>` is filled only with a run id parsed from a detailsUrl.
BUDGET_TEXT = {
    "missing": "No full CI. " + REMEDY,
    "ambiguous": "Ambiguous. " + REMEDY,
    "budget-absent": "No budget. " + REMEDY,
    "running": "full CI is still running (run <run-id>). Do not dispatch again. gh run watch <run-id> --exit-status --interval 60, then retry the merge.",
    "queued": "full CI is queued. Do not dispatch again. gh run list -w ci.yml -e workflow_dispatch -c <sha>, then gh run watch <id> --exit-status --interval 60, then retry the merge.",
    "failed": "full CI failed in run <run-id>; never dispatch on this head again. Why: gh run view <run-id> --log-failed. Fix (overrun = speed defect), commit, git fetch origin && git merge origin/main && git push, then gh workflow run ci.yml --ref <branch> once.",
    "failed-no-run": "full CI failed; never dispatch on this head again. Find the run: gh run list -w ci.yml -e workflow_dispatch -c <sha>. Why: gh run view <id> --log-failed. Fix, commit, git fetch origin && git merge origin/main && git push, then gh workflow run ci.yml --ref <branch> once.",
}


def check_name(entry):
    context = entry.get("context")
    return str(context if context is not None else entry.get("name", ""))


def is_status(entry):
    return "state" in entry or "context" in entry or entry.get("__typename") == "StatusContext"


def run_id(entry):
    match = RUN_URL.match(str(entry.get("detailsUrl") or ""))
    return match.group(1) if match else None


def conclusion(entry):
    return str(entry.get("conclusion") or "").upper()


def text_for(key, run=""):
    return BUDGET_TEXT[key].replace("<run-id>", run)


def required_budget(rollup):
    """The budget repo's same-run pair (AGENT-323), the same causes and texts as merge-gate.ts requiredBudget. Returns (state, kind, run id, detail); one read, so no waiting."""
    reserved = [e for e in rollup if isinstance(e, dict) and check_name(e) in RESERVED_CHECKS]
    if any(is_status(e) for e in reserved):
        return ("refuse", "ambiguous", None, text_for("ambiguous"))
    open_runs = [e for e in reserved if str(e.get("status") or "").upper() != "COMPLETED"]
    if open_runs:
        rid = run_id(open_runs[0])
        return ("pending", "running", rid, text_for("running", rid)) if rid else ("pending", "queued", None, text_for("queued"))
    budgets = [e for e in reserved if check_name(e) == "ci-time-budget"]
    tests = [e for e in reserved if check_name(e) == "tests"]
    if len(budgets) > 1 or len(tests) > 1:
        return ("refuse", "ambiguous", None, text_for("ambiguous"))
    if not budgets:
        if not tests:
            return ("refuse", "missing", None, text_for("missing"))
        only = tests[0]
        if conclusion(only) == "SUCCESS":
            return ("pending", "budget-absent", run_id(only), text_for("budget-absent"))
        if conclusion(only) == "SKIPPED":
            return ("refuse", "missing", None, text_for("missing"))
        rid = run_id(only)
        return ("refuse", "failed", rid, text_for("failed", rid)) if rid else ("refuse", "failed-no-run", None, text_for("failed-no-run"))
    budget_run = run_id(budgets[0])
    if not budget_run:
        return ("refuse", "ambiguous", None, text_for("ambiguous"))
    if not tests:
        return ("refuse", "missing", None, text_for("missing"))
    tests_run = run_id(tests[0])
    if not tests_run or tests_run != budget_run:
        return ("refuse", "ambiguous", None, text_for("ambiguous"))
    if conclusion(tests[0]) == "SKIPPED":
        return ("refuse", "missing", None, text_for("missing"))
    if conclusion(tests[0]) != "SUCCESS":
        return ("refuse", "failed", budget_run, text_for("failed", budget_run))
    if conclusion(budgets[0]) == "SKIPPED":
        return ("refuse", "missing", None, text_for("missing"))
    if conclusion(budgets[0]) != "SUCCESS":
        return ("refuse", "failed", budget_run, text_for("failed", budget_run))
    return ("ok", "ok", budget_run, "full CI passed in run %s" % budget_run)


HEX_HEAD = re.compile(r"[0-9a-f]+")


def ambiguous_budget():
    return ("refuse", "ambiguous", None, text_for("ambiguous"))


def budget_from_checks(rollup, pages, head):
    """The same-run pair from the PR head's own check list (AGENT-323, dotfiles only), the same rule as merge-gate.ts budgetFromChecks. `pages` is every page of
    `gh api --paginate --slurp .../commits/<head>/check-runs?filter=all&per_page=100`. The summary keeps its reserved StatusContexts only, so no result counts twice.
    A bad head, page, run or field refuses as ambiguous. Then required_budget reads the rows unchanged."""
    if not isinstance(head, str) or not HEX_HEAD.fullmatch(head):
        return ambiguous_budget()
    if not isinstance(pages, list) or not pages:
        return ambiguous_budget()
    runs, total = [], None
    for page in pages:
        if not isinstance(page, dict):
            return ambiguous_budget()
        count = page.get("total_count")
        if type(count) is not int or count < 0:
            return ambiguous_budget()
        if total is None:
            total = count
        elif count != total:
            return ambiguous_budget()
        listed = page.get("check_runs")
        if not isinstance(listed, list):
            return ambiguous_budget()
        runs.extend(listed)
    if len(runs) != total:
        return ambiguous_budget()
    mapped = []
    for run in runs:
        if not isinstance(run, dict) or not isinstance(run.get("name"), str) or run.get("head_sha") != head:
            return ambiguous_budget()
        if run["name"] not in RESERVED_CHECKS:
            continue
        status, concl, url = run.get("status"), run.get("conclusion"), run.get("details_url")
        if not isinstance(status, str) or (concl is not None and not isinstance(concl, str)) or (url is not None and not isinstance(url, str)):
            return ambiguous_budget()
        mapped.append({"name": run["name"], "status": status.upper(), "conclusion": (concl or "").upper(), "detailsUrl": url or ""})
    summary = [e for e in (rollup if isinstance(rollup, list) else []) if isinstance(e, dict) and check_name(e) in RESERVED_CHECKS and is_status(e)]
    return required_budget(mapped + summary)


def head_runs(args):
    """The PR head's own check runs must exist and be done and green: nothing else looks at them without the coordinator."""
    data = gh_json(args, "statusCheckRollup,headRefOid")
    rollup = data.get("statusCheckRollup")
    if not isinstance(rollup, list) or not rollup:
        raise Refuse("head-runs", "PR #%s has no check runs on its head: a merge needs the head's own CI, and the coordinator's head-runs rule is not here to say otherwise" % args["pr"])
    on_budget_repo = str(args.get("repo") or "").lower() == BUDGET_REPO
    if on_budget_repo:
        head = data.get("headRefOid")
        pages = gh_check_pages(args, head) if isinstance(head, str) and HEX_HEAD.fullmatch(head) else None
        state, _kind, _run, detail = budget_from_checks(rollup, pages, head)
        if state != "ok":
            raise Refuse("head-runs", "PR #%s head: %s" % (args["pr"], detail))
    advisory = BUDGET_REPO_ADVISORY_CHECKS if on_budget_repo else ADVISORY_CHECKS
    non_advisory = [e for e in rollup if not (isinstance(e, dict) and (e.get("name") in advisory or e.get("context") in advisory))]
    if on_budget_repo:
        non_advisory = [e for e in non_advisory if not (isinstance(e, dict) and check_name(e) in RESERVED_CHECKS)]
    if not non_advisory:
        raise Refuse("head-runs", "PR #%s has no non-advisory check runs on its head: a merge needs the head's own CI" % args["pr"])
    bad = []
    for entry in non_advisory:
        if not isinstance(entry, dict):
            bad.append("an unreadable entry")
        elif "state" in entry and "conclusion" not in entry:  # a commit status
            if str(entry.get("state")).upper() != "SUCCESS":
                bad.append("%s: %s" % (entry.get("context", "status"), entry.get("state")))
        elif str(entry.get("status")).upper() != "COMPLETED" or str(entry.get("conclusion")).upper() not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            bad.append("%s: %s/%s" % (entry.get("name", "check"), entry.get("status"), entry.get("conclusion") or "pending"))
    if bad:
        raise Refuse("head-runs", "PR #%s head checks are not all green: %s" % (args["pr"], "; ".join(bad[:5])))


def log(mode, args, started, outcome, reason=None, extra=None):
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    path = Path(os.environ.get("PR_BODY_CHECK_LOG") or Path(state) / "agent-harness/pr-body-check.jsonl")
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "script": TOOL, "mode": mode, "form": form_name(args), "repo": args["repo"], "pr": args["pr"],
              "outcome": outcome, "reason": reason, "duration_ms": round((time.monotonic() - started) * 1000)}
    record.update(extra or {})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def refuse(exc):
    """The refusal, said on stderr and counted in the guard log through agent-refuse (as every dotfiles command refuses); its exit code is returned."""
    binary = os.environ.get("PR_BODY_CHECK_REFUSE") or shutil.which("agent-refuse")
    if binary:
        try:
            return subprocess.run([binary, TOOL, exc.reason, str(exc.code), str(exc)], timeout=30).returncode
        except (OSError, subprocess.TimeoutExpired):
            pass
    print("%s: %s" % (TOOL, exc), file=sys.stderr)
    return exc.code


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("gate", "degraded"):
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    mode, args = argv[0], parse(argv[1:])
    started = time.monotonic()
    try:
        if mode == "gate":
            outcome, extra = gate(args)
            log(mode, args, started, outcome, None, extra)
            return 0
        degraded(args)
        print("pr-body-check: personal profile runs the native rules only, %d coordinator rules not run: %s" % (len(LOST), "; ".join(LOST)), file=sys.stderr)
        log(mode, args, started, "degraded", None, {"lost": len(LOST)})
        return 0
    except Refuse as exc:
        log(mode, args, started, "refused", exc.reason)
        return refuse(exc)
    except Exception as exc:  # an internal error is a refusal too: the gate never passes on one
        wrapped = Refuse("internal-error", "%s failed (%s: %s): the gate does not pass on an error" % (mode, type(exc).__name__, str(exc)[:120]))
        log(mode, args, started, "refused", wrapped.reason)
        return refuse(wrapped)


if __name__ == "__main__":
    sys.exit(main())

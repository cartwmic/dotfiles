#!/usr/bin/env python3
"""pr_plane_key.py: the personal-profile half of `pr-body-check` (rendered into the shim by chezmoi on `personal` only; the work profile never gets this file).

usage: pr_plane_key.py gate     [pr-body-check arguments]   the Plane key gate: every PR body names a real Plane work item
       pr_plane_key.py degraded [pr-body-check arguments]   the body rules that run on personal, where the coordinator's pr-body-check.ts is not run

`gate` reads the body the arguments name: the file of `--body-file F`, else the pull request of `REPO PR` (or `--pr N [--repo R]`), read with `gh pr view`. The body must hold a line
`Plane: PROJ-N` (a project identifier, a dash, a sequence number). Each key is checked with `plane-item exists KEY`, the one place that talks to Plane. A body with no such line, a malformed
key, a key Plane does not have, a Plane error of any kind (4xx, 5xx, timeout, key refused), a missing `plane-item` and an unreadable body are all a refusal (exit 1, or 127 for a missing
helper, 2 for arguments the gate cannot read): the gate never passes on an error.

Break-glass: a change that cannot wait (an outage fix) has no Plane item to name. The same `Break-glass: #<ledger decision id> <reason>` line that the review check reads (coordinator
scripts/intent-review-check.ts) is accepted in place of a Plane line, and is logged as `exempt` with kind `break-glass`, the decision number and the reason. Where it is read: the PR's agent
record (found with `pr-record path REPO#N`) in every form that names a PR; never the description, because the coordinator's bookkeeping rule refuses that line there. At create time there is
no PR and no record, so `--plane-break-glass '#<id> <reason>'` (`pr-open --break-glass` passes it) says it
instead. The gate checks that the line is well formed and that the decision exists: a read-only `ledger show decision N --json` (the ledger CLI is found the way ci-main-status finds it:
LEDGER_BIN, else $COORDINATOR_STATE_DIR/pane-bin/ledger, else `ledger` on PATH, else the state dir that holds one: coordinator, then coordinator-work). A decision the ledger does not have, a ledger that cannot run or answers with
anything but that decision, and a timeout are all a refusal: the gate fails closed. The review check does not run on personal merges (the coordinator's merge script runs it for the
coordinator repo only), so this lookup is the only check of the id there. A line with a key (good or bad) next to it is not rescued: the key is checked or refused as above.

`Plane: none` (or no Plane line at all) is accepted for one thing only: a script-made pin or release PR, found by its title, its head branch and every changed file together, from the
pull request itself (so only where a PR exists: the `REPO PR` forms). The four kinds are written below (PIN_KINDS); a normal PR with `Plane: none` is refused unless it declares break-glass. Every use is logged as `exempt`.

`degraded` is what `pr-body-check` runs on `personal` after the gate (the coordinator's pr-body-check.ts and the legacy coordinator checkout are not used there): the checks that need only text or GitHub. It refuses a
body that still holds a raw claim token (the expansion needs the coordinator's claims store), copies the body to `--claims-out` for `pr-open`, and, in the merge form, requires the head's
own check runs to be complete and green (`gh pr view --json statusCheckRollup`: none, pending or red is a refusal, as nothing else then looks at the PR's head). It prints and logs the
rules it did not run (LOST). Public-text, the stack map and the review-thread checks are already native in the shim and run either way.

Log: one JSON line per run in ${XDG_STATE_HOME:-~/.local/state}/agent-harness/pr-body-check.jsonl (PR_BODY_CHECK_LOG names another file): time, mode, form, repo, PR number, outcome
(`ok`, `exempt`, `refused`, `degraded`), the reason, a kind for an exemption (and, for break-glass, the decision number and its reason), the keys checked and the duration. Never a body, a title or a token.
Environment (the tests use these): PR_BODY_CHECK_GH (the gh binary), PR_BODY_CHECK_PLANE_ITEM (the plane-item binary), PR_BODY_CHECK_PR_RECORD (the pr-record binary), LEDGER_BIN (the ledger CLI), PR_BODY_CHECK_REFUSE (the agent-refuse binary), PR_BODY_CHECK_TIMEOUT (seconds, default 90).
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
VALUE_FLAGS = {"body-file", "claims-out", "commits-file", "diff-file", "files-file", "head", "pr", "repo", "base", "title", "owner-approved", "plane-break-glass"}
# The review check's grammar for the line (coordinator scripts/intent-review-check.ts, BREAK_GLASS): dotfiles cannot import that TypeScript, so this is the one copy here. Keep them equal.
BREAK_GLASS = re.compile(r"^Break-glass:\s*#(\d+)\s+(\S.*)$", re.M)
TIMEOUT = int(os.environ.get("PR_BODY_CHECK_TIMEOUT") or 90)  # seconds for one gh or plane-item call; the tests shorten it
DEFAULT_OWNER = "cartwmic"

# The script-made kinds, as the coordinator's intent-review-check.ts lists them (title, head branch and every changed file together). The loop-engine pin may also carry the two
# agent-kit pin files: loop_engine_bump.py --pr N and agent_kit_bump.py --pr N commit them onto the same PR (both scripts allow exactly that union).
KIT_PIN_FILES = ("dot_local/share/agent-kit/package.json", "dot_local/share/agent-kit/package-lock.json")
LOOP_ENGINE_SKILLS = "dot_local/share/agent-harness/canonical/skills/"
PIN_KINDS = (
    {"kind": "agent-kit-pin", "repo": "cartwmic/dotfiles", "title": re.compile(r"chore\(agent-kit\): pin @cartwmic/agent-kit \d+\.\d+\.\d+"), "branch": re.compile(r"agent-kit-v\d.*"),
     "files": lambda p: p in KIT_PIN_FILES},
    {"kind": "loop-engine-pin", "repo": "cartwmic/dotfiles", "title": re.compile(r"feat\(loop-engine\): import v\d[\w.-]* skills; bump pins to \d[\w.-]*"),
     "branch": re.compile(r"loop-engine-v\d.*"), "files": lambda p: p == "dot_config/mise/config.toml" or p.startswith(LOOP_ENGINE_SKILLS) or p in KIT_PIN_FILES},
    {"kind": "agent-kit-release-prep", "repo": "cartwmic/agent-kit", "title": re.compile(r"release: v\d+\.\d+\.\d+"), "branch": None,
     "files": lambda p: p in ("package.json", "package-lock.json")},
    {"kind": "loop-engine-release-prep", "repo": "cartwmic/loop-engine", "title": re.compile(r"release: prepare v\d+\.\d+\.\d+"), "branch": None,
     "files": lambda p: p in ("CHANGELOG.md", "Cargo.lock", "Cargo.toml")},
)

# What the coordinator's pr-body-check.ts does that the personal run does not: named so the owner reads the loss, not guesses it.
LOST = (
    "principles table in the PR record (needs pr-record)", "bookkeeping and history in the body", "task ids in title, body and diff", "Decisions and Promises lines against the ledger",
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
            "skip_review": skip_review, "merge_form": merge_form, "glass": flags.get("plane-break-glass")}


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


def break_glass_of(text):
    """The break-glass a text declares: (ledger decision id, reason), or None. The same line the review check reads."""
    m = BREAK_GLASS.search(text)
    return (int(m.group(1)), m.group(2).strip()) if m else None


def record_text(args):
    """The PR's agent record, found with `pr-record path REPO#N` (the one place that knows where it is); "" when there is none to read, which the caller treats as no declaration."""
    binary = os.environ.get("PR_BODY_CHECK_PR_RECORD") or shutil.which("pr-record")
    if not binary or not args["repo"] or not args["pr"]:
        return ""
    try:
        done = subprocess.run([binary, "path", "%s#%s" % (args["repo"], args["pr"])], capture_output=True, text=True, timeout=TIMEOUT)
        return Path(done.stdout.strip()).read_text(encoding="utf-8") if done.returncode == 0 and done.stdout.strip() else ""
    except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired):
        return ""


def ledger_bin():
    """The ledger CLI, found as ci-main-status finds it: LEDGER_BIN, else COORDINATOR_STATE_DIR's pane-bin/ledger, else `ledger` on PATH, else the personal or work state dir that holds one."""
    if os.environ.get("LEDGER_BIN"):
        return os.environ["LEDGER_BIN"]
    if os.environ.get("COORDINATOR_STATE_DIR"):
        return str(Path(os.environ["COORDINATOR_STATE_DIR"]) / "pane-bin/ledger")
    if shutil.which("ledger"):
        return "ledger"
    for name in ("coordinator", "coordinator-work"):  # the personal state dir, then the work Mac's (review-intent probes the same two)
        candidate = Path.home() / ".local/share" / name / "pane-bin/ledger"
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return "ledger"  # not found: running it fails, and the gate refuses


def decision_exists(number):
    """Raises Refuse unless the ledger holds decision `number`. Read-only (`ledger show decision N --json`); fails closed on a ledger that cannot run, a timeout, a missing decision and an answer that is not that decision."""
    binary = ledger_bin()
    fix = "A break-glass line must name a real ledger decision: log the reason with `ledger decide`, and use its id"
    try:
        done = subprocess.run([binary, "show", "decision", str(number), "--json"], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refuse("glass-ledger", "the ledger could not be asked about decision #%d (%s): the gate does not pass a break-glass line it cannot check. %s" % (number, type(exc).__name__, fix))
    if done.returncode != 0:
        detail = " ".join((done.stderr or done.stdout or "").split())[:200]
        raise Refuse("glass-decision", "the ledger has no decision #%d, or could not be read (ledger exit %d: %s). %s" % (number, done.returncode, detail, fix))
    try:
        row = json.loads(done.stdout)
    except ValueError:
        row = None
    if not isinstance(row, dict) or row.get("id") != number:
        raise Refuse("glass-decision", "the ledger's answer for decision #%d was not that decision: the gate does not pass a break-glass line it cannot check. %s" % (number, fix))


def declared_break_glass(args, pr_bound):
    """The break-glass this run declares: the create-time flag, else the record of a PR that exists. None when neither holds a well-formed line."""
    if args["glass"] is not None:
        return break_glass_of("Break-glass: " + args["glass"])
    return break_glass_of(record_text(args)) if pr_bound else None


def key_hint(args, pr_bound):
    """What a refusal for a missing Plane key adds: where the key usually is first, break-glass last."""
    where = ("put the line `Break-glass: #<decision id> <reason>` in the PR's agent record (`pr-record path %s#%s` prints where it goes)" % (args["repo"], args["pr"])
             if pr_bound and args["repo"] else
             "open the PR with `pr-open --break-glass '#<decision id> <reason>'`, then put the same `Break-glass:` line in the PR's agent record")
    return ("The key is usually the PR's own issue, mirrored in Plane project GH: `plane-item for-issue OWNER/REPO#N` prints it (`Plane: GH-N`). "
            "Only for a change that cannot wait (an outage fix) with no item to name, log the reason as a ledger decision and %s." % where)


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
        glass = declared_break_glass(args, pr_bound) if not keys else None
        if glass:
            decision_exists(glass[0])
            return "exempt", {"kind": "break-glass", "decision": glass[0], "reason": glass[1]}
        if nones and not kind:
            raise Refuse("none-refused", "`Plane: none` is accepted only for a script-made pin or release PR (title, branch and files all matching: agent-kit pin, Loop Engine pin, the two release-prep kinds), "
                         "and only where the PR exists (`pr-body-check REPO PR`). Name the Plane work item this PR is for: `Plane: PROJ-N`. " + key_hint(args, pr_bound))
        if not keys:
            raise Refuse("key-missing", "the PR body has no `Plane: PROJ-N` line. Add the Plane work item this PR is for, as its own line. " + key_hint(args, pr_bound))
    for key in keys:
        plane_exists(key)
    return "ok", {"keys": keys}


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


def head_runs(args):
    """The PR head's own check runs must exist and be done and green: nothing else looks at them without the coordinator."""
    rollup = gh_json(args, "statusCheckRollup,headRefOid").get("statusCheckRollup")
    if not isinstance(rollup, list) or not rollup:
        raise Refuse("head-runs", "PR #%s has no check runs on its head: a merge needs the head's own CI, and the coordinator's head-runs rule is not here to say otherwise" % args["pr"])
    bad = []
    for entry in rollup:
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

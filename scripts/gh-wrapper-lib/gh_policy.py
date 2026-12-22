"""The work-rules layer of the gh wrapper: four refusals that keep issues and pull requests in the one agreed form. docs/gh-wrapper.md.

A layer for lib/gh_layers.py: `before(call)` raises Stop(1, message) or lets the call go. It never edits the call. Each refusal says in one sentence what is
missing and what to run instead.

  pr create     refused unless the first line of the body is `Closes #N` or `Refs #N` and N is an open issue (not a pull request) of the repository.
  pr merge      refused with --merge or --rebase: every pull request lands as one squash commit.
  issue create  refused unless the body has the three parts Problem, Wanted and Done when, and the labels hold exactly one kind label.
  issue close   refused unless a merged pull request is linked to the issue, or the close says --reason "not planned" and gives a --comment, or it says
                --reason completed with a --comment that cites a merged pull request in the repository that mentions the issue.

It runs only where ~/.config/gh-wrapper/policy says `on` (the installer writes it from the profile: on for personal, off for the work Mac, whose repositories keep
their own tracker rules). Every refusal, every use of an exemption, and every allowed `issue close` is one line in <state>/gh-wrapper/policy.jsonl: {utc, rule,
outcome (refused|exempt|allowed), class, kind (the exemption or way used, else null; `check-error` for a close that crashed), pr (the cited pull request of a close
allowed by it, as OWNER/REPO#N, else null), who ($GH_CALLER, else null), reason (the kind,
else `rule-not-met`, or `unreadable-call`), marker (whether an agent's harness made the call)}. Never a title, a body or an issue number; for these four rules `pr` is the
one place a repository is logged. The agent-written header rule (gh_comment.py) is a layer of its own; it shares this file's switch, body reader and log. Its lines
have reasons of their own and the outcome `failed`, and for a `gh api` call their `class` holds the endpoint's path, which names the repository.

The flags come from the wrapper's own parse (call.parsed): this layer has no flag table. A call whose flags the wrapper could not read is refused for these four
commands, since nothing says whether it is a merge commit or an issue without a label. Issue and pull request state is read through the real gh (call.real).
A layer's own failure never changes a call (gh_layers): only the Stop here does. The one exception is `issue close`, which fails closed: a read that fails or a
crash inside the close decision refuses the call (kind `check-error`); the other three rules keep the seam's fail-open behaviour on a bug.
"""
import datetime
import json
import os
import re
import stat
import subprocess

from gh_layers import Stop

REFUSED = 1
READ_TIMEOUT = 30

# What each harness puts in the environment of the commands it runs: Claude Code, Codex, Cursor, Pi, Antigravity. Each name was read from a real session.
MARKERS = ("CLAUDECODE", "CODEX_THREAD_ID", "CURSOR_AGENT", "PI_CODING_AGENT", "ANTIGRAVITY_AGENT")

# ---- what is excused: the ONE place --------------------------------------------------------------------------------------------------------------------
# Each exemption is recognised by something a tool sets and a person does not type by accident, never by what the caller says it is.
#
# PR_WITHOUT_ISSUE: the kinds of pull request that need no issue (the owner's answer: release, pin-bump and revert pull requests, and nothing else), each as
# (kind, head regex, title regex). A pull request is exempt only when BOTH its branch and its title have the form the opening tool gives them, so an ordinary
# pull request with "release" in its title is still refused. Every pattern is the one the tool sets: scripts/release-after-merge.sh in Loop Engine and the agent-kit
# release (release/vX.Y.Z, "release: ..."), executable_agent_kit_bump.py (agent-kit-vX.Y.Z), executable_loop_engine_bump.py (loop-engine-vX.Y.Z),
# executable_t3_pin_check.py (t3-pin/<version>), and GitHub's own Revert button (revert-<number>-<branch>, Revert "<title>").
_VERSION = r"v\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?"
PR_WITHOUT_ISSUE = (
    ("release", r"^release/%s$" % _VERSION, r"^release: (?:prepare )?%s$" % _VERSION),
    ("agent-kit pin bump", r"^agent-kit-%s$" % _VERSION, r"^chore\(agent-kit\): pin @cartwmic/agent-kit \S+$"),
    ("loop-engine pin bump", r"^loop-engine-%s$" % _VERSION, r"^feat\(loop-engine\): (?:import %s skills; )?bump pins to \S+$" % _VERSION),
    ("t3 pin bump", r"^t3-pin/\S+$", r"^t3 pin: \S+$"),
    ("revert", r"^revert-\d+(?:-\S+)?$", r'^Revert ".+"$'),
)

KIND_LABELS = ("bug", "change", "flaky test", "docs", "question")
PARTS = ("Problem", "Wanted", "Done when")
CLOSE_LINE = re.compile(r"^(?:Closes|Refs) #(\d+)\s*$")


# ---- the rules: no I/O ---------------------------------------------------------------------------------------------------------------------------------

def values(flags, name):
    return [val for n, val in flags if n == name and val is not None]


class NotAFile(Exception):
    """Standard input, a pipe or a device: reading it here would leave gh an empty body, and an open pipe could hang the call."""


def read_regular(path):
    """The text of a regular file. Anything else raises NotAFile before it is opened; a file that cannot be read raises OSError."""
    if path == "-" or not stat.S_ISREG(os.stat(path).st_mode):
        raise NotAFile(path)
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def body_of(flags):
    """(text, problem): the body text the call sends, from --body or --body-file, or (None, why it cannot be read)."""
    for name in ("body", "body-file"):
        for val in values(flags, name):
            if name == "body":
                return val, None
            try:
                return read_regular(val), None
            except NotAFile:
                what = "the body comes from standard input, where" if val == "-" else "the body file is not a regular file (standard input or a pipe), so"
                return None, what + " it cannot be read before gh runs. Give it with --body-file FILE"
            except OSError as e:
                return None, "the body file cannot be read (%s)" % e.strerror
    return None, "there is no body, and gh would compose one (--fill, --template, --editor, --web) or ask for one"


def linked_issue(body):
    """The issue number on the first line of a body (`Closes #N` or `Refs #N`), or None."""
    m = CLOSE_LINE.match(body.split("\n", 1)[0].rstrip("\r"))
    return int(m.group(1)) if m else None


def missing_parts(body):
    """The parts of PARTS that have no heading in the body, as a line starting `## Problem`, `**Problem.**` or `__Problem__`, or a line that is `Problem` alone or starts
    `Problem:`, in any case. A sentence that merely starts with the word is not a heading."""
    found = []
    for part in PARTS:
        word = re.escape(part)
        pattern = r"^[ \t]*(?:#{1,6}[ \t]*%s\b|(?:\*\*|__)[ \t]*%s\b|%s[ \t]*(?:[.:]|$))" % (word, word, word)
        if not re.search(pattern, body, re.I | re.M):
            found.append(part)
    return found


def kind_labels(flags):
    """The kind labels among the --label values (a value may hold several, comma separated), as written, in order."""
    labels = [l.strip() for val in values(flags, "label") for l in val.split(",")]
    return [l for l in labels if l.lower() in KIND_LABELS]


def exempt_pr(title, head):
    """The kind of PR_WITHOUT_ISSUE this pull request is, or None."""
    for kind, head_form, title_form in PR_WITHOUT_ISSUE:
        if re.search(head_form, head) and re.search(title_form, title):
            return kind
    return None

CLOSE_REFUSAL = ("an issue closes only with a merged pull request linked to it (`Closes #N` in its body), or as `--reason \"not planned\"` with a `--comment` "
                 "that says why, or `--reason completed` with a `--comment` that cites a merged pull request in this repository that mentions the issue.")

# One scan, left to right, so a foreign reference is consumed whole and never leaves a bare `#N` behind. A number ends at a letter or digit (`#99` is not 9, a hex
# colour `#5c6370` is not 5); `(#9)`, `#9.`, `#9,` and `**#9**` still match.
_END = r"(?![A-Za-z0-9])"
REFERENCE = re.compile(
    r"(?P<url>https?://(?P<uhost>[^/\s]+)/(?P<urepo>[^/\s]+/[^/\s]+)/(?P<ukind>pull|issues)/(?P<unum>\d+))" + _END
    + r"|(?<![\w./-])(?P<rrepo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<rnum>\d+)" + _END
    + r"|(?<![\w/.#?&=-])#(?P<bnum>\d+)" + _END)


def references(text):
    """(kind, host, repo, number) for each reference in the text, in order: kind is `pull`, `issue`, `repo` (OWNER/REPO#N) or `bare` (#N); host and repo are None when
    the text does not say (compared case-insensitively)."""
    found = []
    for m in REFERENCE.finditer(text):
        if m.group("url"):
            found.append(("pull" if m.group("ukind") == "pull" else "issue", m.group("uhost").casefold(), m.group("urepo").casefold(), int(m.group("unum"))))
        elif m.group("rrepo"):
            found.append(("repo", None, m.group("rrepo").casefold(), int(m.group("rnum"))))
        else:
            found.append(("bare", None, None, int(m.group("bnum"))))
    return found


def cited_prs(comment, host, repo, issue_n):
    """The pull request numbers the comment cites in the issue's own repository, in order, once each. The issue itself and every other repository or host are dropped;
    an `/issues/N` URL is never a pull request."""
    host, repo = host.casefold(), repo.casefold()
    numbers = []
    for kind, h, r, n in references(comment):
        if kind == "issue" or n == issue_n or n in numbers:
            continue
        if kind == "pull" and (h, r) != (host, repo):
            continue
        if kind == "repo" and r != repo:
            continue
        numbers.append(n)
    return numbers


def mentions_issue(text, host, repo, n):
    """True when the text has a bare `#n` or an issue URL of this host and repository for n. `OWNER/REPO#n` is not a mention."""
    host, repo = host.casefold(), repo.casefold()
    return any((kind == "bare" and num == n) or (kind == "issue" and (h, r, num) == (host, repo, n)) for kind, h, r, num in references(text))


def close_way(flags, linked_merged, cited_merged):
    """(kind, pr) of the way this `issue close` is allowed, or (None, None). linked_merged() and cited_merged(comment) are reads, made only when the cheaper ways fail:
    cited_merged returns the OWNER/REPO#N of a cited merged pull request that mentions the issue, or None."""
    reason, comment = (values(flags, n) for n in ("reason", "comment"))
    if reason and reason[-1] == "not planned" and any(c.strip() for c in comment):
        return "not-planned", None
    if linked_merged():
        return "linked-pr", None
    if reason and reason[-1] == "completed" and comment and comment[-1].strip():
        pr = cited_merged(comment[-1])
        if pr:
            return "cited-merged-pr", pr
    return None, None


def refusal(klass, flags, issue_state):
    """The sentence to refuse with, or None to let the call go. `klass` is `pr create`, `pr merge` or `issue create` (`issue close` is judged by judge_close); `flags` the wrapper's parse.
    `issue_state` is a read the caller makes only when the rule needs it: issue_state(n) is the (state, url) of issue n or an error string."""
    if klass in ("pr create", "pr new"):
        body, problem = body_of(flags)
        if body is None:
            return "pr: %s. Open the pull request with `pr-open`, whose first body line is `Closes #N` or `Refs #N`." % problem
        n = linked_issue(body)
        if n is None:
            return ("this pull request is not linked to an issue: the first line of its body must be `Closes #N` or `Refs #N` for an open issue. "
                    "File one with `issue-open` (Problem, Wanted, Done when, one kind label), then open the pull request with `pr-open`.")
        state = issue_state(n)
        if isinstance(state, str):
            return "issue #%d cannot be read (%s), so the link on the first line of the body cannot be checked." % (n, state)
        if state[0] != "OPEN" or "/issues/" not in state[1]:
            return "#%d is not an open issue (it is a pull request or is closed): the first line of the body must be `Closes #N` or `Refs #N` for an open issue." % n
    elif klass == "pr merge":
        names = {n for n, _ in flags}
        if "rebase" in names:
            return "merges are squash only: `--rebase` is refused. Merge with `--squash`."
        if "merge" in names:
            return "merges are squash only: `--merge` is refused. Merge with `--squash`."
    elif klass in ("issue create", "issue new"):
        body, problem = body_of(flags)
        if body is None:
            return "issue: %s. Open the issue with `issue-open`, with a body file of Problem, Wanted and Done when." % problem
        lacking = missing_parts(body)
        if lacking:
            return "the issue body has no %s: it needs the three parts Problem, Wanted and Done when. Open it with `issue-open`." % " or ".join(lacking)
        kinds = kind_labels(flags)
        if len(kinds) != 1:
            return ("the issue needs exactly one kind label from %s, and has %d: add `--label <one of them>`. A label the repository lacks is created with "
                    "`gh label create <name> -R OWNER/REPO`." % (", ".join(KIND_LABELS), len(kinds)))
    return None


# ---- the edges: the switch, the real gh, the log -------------------------------------------------------------------------------------------------------

def marked(environ=os.environ):
    """True when a harness marker is set and not empty: an agent runs this call."""
    return any(environ.get(name) for name in MARKERS)


def enabled(environ=os.environ):
    try:
        with open(os.path.join(os.path.expanduser("~"), ".config", "gh-wrapper", "policy")) as f:
            return f.read().strip() == "on"
    except OSError:
        return False


def run_gh(call, *args):
    """(True, the real gh's standard output) or (False, why it failed). Never prompts."""
    env = dict(os.environ, GH_PROMPT_DISABLED="1")
    try:
        done = subprocess.run([call.real, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=READ_TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, "gh did not answer: %s" % (e.strerror if isinstance(e, OSError) else "timed out")
    if done.returncode != 0:
        err = done.stderr.decode(errors="replace").strip()
        return False, err.splitlines()[0][:200] if err else "gh exited %d" % done.returncode
    return True, done.stdout.decode(errors="replace")


def repo_args(flags):
    repo = values(flags, "repo")
    return ["-R", repo[-1]] if repo else []


def read_json(call, *args):
    """(document, None) from a real gh call that prints JSON, or (None, why not)."""
    ok, out = run_gh(call, *args)
    if not ok:
        return None, out
    try:
        return json.loads(out), None
    except ValueError:
        return None, "gh gave an answer this layer cannot read"


def read_issue(call, flags):
    def read(n):
        doc, why = read_json(call, "issue", "view", str(n), *repo_args(flags), "--json", "state,url")
        return why if doc is None else (doc.get("state"), doc.get("url") or "")
    return read


def read_linked_merged(call, flags, positionals):
    """True when a pull request that closes the issue is merged: the issue's own `closedByPullRequestsReferences`, then each one's state. Anything unreadable is not linked."""
    def read():
        if not positionals:
            return False
        doc, _ = read_json(call, "issue", "view", positionals[0], *repo_args(flags), "--json", "closedByPullRequestsReferences")
        refs = doc.get("closedByPullRequestsReferences") if isinstance(doc, dict) else None
        for ref in refs if isinstance(refs, list) else []:
            url = ref.get("url") if isinstance(ref, dict) else None
            if not isinstance(url, str) or not url:
                continue
            pr, _ = read_json(call, "pr", "view", url, "--json", "state")
            if isinstance(pr, dict) and pr.get("state") == "MERGED":
                return True
        return False
    return read


ISSUE_URL = re.compile(r"^https?://([^/]+)/([^/]+/[^/]+)/issues/(\d+)$")


def read_cited_merged(call, flags, positionals):
    """cited_merged(comment): the OWNER/REPO#N of the first pull request the comment cites that is merged, in the issue's repository, and mentions the issue; else None.
    Every read that fails or comes back in an unexpected shape counts as no."""
    def read(comment):
        if not positionals:
            return None
        doc, _ = read_json(call, "issue", "view", positionals[0], *repo_args(flags), "--json", "number,url")
        if not isinstance(doc, dict) or not isinstance(doc.get("number"), int) or isinstance(doc.get("number"), bool) or not isinstance(doc.get("url"), str):
            return None
        m = ISSUE_URL.match(doc["url"])
        if not m or int(m.group(3)) != doc["number"]:
            return None
        host, repo, number = m.group(1), m.group(2), doc["number"]
        for n in cited_prs(comment, host, repo, number):
            pr, _ = read_json(call, "pr", "view", str(n), "-R", "%s/%s" % (host, repo), "--json", "state,title,body")
            if not isinstance(pr, dict) or pr.get("state") != "MERGED":
                continue
            text = "\n".join(v if isinstance(v, str) else "" for v in (pr.get("title"), pr.get("body")))
            if mentions_issue(text, host, repo, number):
                return "%s#%d" % (repo, n)
        return None
    return read


def judge_close(call, flags, positionals):
    """(sentence or None, kind, pr) for an `issue close`: the refusal, or None to let it go; kind and pr are what the log says."""
    kind, pr = close_way(flags, read_linked_merged(call, flags, positionals), read_cited_merged(call, flags, positionals))
    return (None, kind, pr) if kind else (CLOSE_REFUSAL, None, None)


def log(rule, outcome, klass, kind=None, pr=None, environ=os.environ, reason=None):
    """One line of policy.jsonl. Without a `reason` of its own, a line says the exemption or way used, else that the rule was not met."""
    entry = {"utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "rule": rule, "outcome": outcome, "class": klass, "kind": kind, "pr": pr,
             "who": environ.get("GH_CALLER"), "reason": reason or kind or "rule-not-met", "marker": marked(environ)}
    state = os.path.join(environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "gh-wrapper")
    try:
        os.makedirs(state, mode=0o700, exist_ok=True)
        with open(os.path.join(state, "policy.jsonl"), "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass      # a log that cannot be written never changes the call


def log_check_failed(rule, error, klass=None):
    """The line of a header check that did not run (gh_comment.py and gh_layers.py). The reason is the exception's type: its message could hold a piece of the text."""
    log(rule, "failed", klass, reason=type(error).__name__)


# Why the wrapper could not parse a call (call.parsed is None) and what to do about it. gh_comment_check.py says the same.
UNREADABLE = "the command words do not come first, or a flag is not in the wrapper's table"
WORDS_FIRST = "Put `%s` right after `gh` and the flags after it, and use the long flags `gh %s --help` lists"

RULE_OF = {"pr create": "issue-first", "pr new": "issue-first", "pr merge": "squash-only", "issue create": "issue-form", "issue new": "issue-form", "issue close": "close-rule"}


def before(call):
    rule = RULE_OF.get(call.klass)
    if rule is None or not enabled():
        return
    if call.parsed is None:
        log(rule, "refused", call.klass, reason="unreadable-call")
        raise Stop(REFUSED, "gh-wrapper: refused `gh %s`: %s, so whether it follows the rules cannot be told. %s." % (call.klass, UNREADABLE, WORDS_FIRST % (call.klass, call.klass)))
    flags, positionals = call.parsed
    if any(n == "help" for n, _ in flags):
        return      # a help request changes nothing
    positionals = positionals[1:]      # the first is the verb itself
    if call.klass in ("pr create", "pr new"):
        title, head = (values(flags, n) for n in ("title", "head"))
        kind = exempt_pr(title[-1] if title else "", head[-1] if head else "")
        if kind:
            log(rule, "exempt", call.klass, kind)
            return
    if call.klass == "issue close":
        judge_issue_close(call, rule, flags, positionals)
        return
    sentence = refusal(call.klass, flags, read_issue(call, flags))
    if sentence:
        log(rule, "refused", call.klass)
        raise Stop(REFUSED, "gh-wrapper: refused `gh %s`: %s" % (call.klass, sentence))


def judge_issue_close(call, rule, flags, positionals):
    """`issue close` fails closed: the seam lets a call go when a layer crashes, so a crash here is turned into the refusal."""
    try:
        sentence, kind, pr = judge_close(call, flags, positionals)
    except Exception:
        sentence, kind, pr = CLOSE_REFUSAL, "check-error", None
    try:
        log(rule, "refused" if sentence else "allowed", call.klass, kind=kind, pr=pr)
    except Exception:
        pass      # a log that cannot be written never changes the call
    if sentence:
        raise Stop(REFUSED, "gh-wrapper: refused `gh %s`: %s" % (call.klass, sentence))

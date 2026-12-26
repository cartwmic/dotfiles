#!/usr/bin/env python3
"""comment-sync: check and acknowledge unread comments on a pull request or artifact.

usage: comment-sync check --pr OWNER/REPO#N [--from LOGIN] | --shartifact ID
       comment-sync ack   --pr OWNER/REPO#N | --shartifact ID [--ids ID,ID,...]

`check` reads pull request conversation comments (issue:<id>) and inline comments (review:<id>) through GitHub REST. It reads submitted reviews
(reviewsum:<id>) through GraphQL so `updatedAt` tracks edits to review summaries. Both use `gh api`. It also reads comments on a shartifacts page
(https://shartifacts.internal.cartwmic.com/api/artifacts/<id>/comments). It skips bots, an agent's comments and thread replies (they start with
the note of pr-thread-reply and name their own author; words a person later edits into one are not shown), drafts and empty COMMENTED reviews. Every other review is shown, also one without text or one that starts with the note. Unread items appear on stdout (id, author, time, excerpt) and the exit is 1.
None unread: exit 0.

`check` saves all observed items as pending, including read items. On a pull request each token is id@rev, where rev is the update time or, failing that,
the submission or creation time. Without a timestamp the token is the bare id. A bare seen id does not say which text was
read: the first check upgrades it to the comment's revision when GitHub gives the comment one time only, and shows a comment whose update time differs once more. Later edits are unread. On a shartifacts page the token is always the bare id, so an edit to a comment already read is not detected.
With `--from LOGIN`, `check` lists and saves only that person's comments and reviews, and also lists the review threads that person started and nobody resolved. `ack` does not clear a thread: resolve it on GitHub.
`ack` never fetches. It replaces older seen revisions with the pending tokens from the last check, leaving later edits for the next check.
With `--ids`, a full token selects that revision unless a newer revision is already seen; a bare id selects its pending revisions, or preserves an existing versioned seen revision, else selects the bare id itself.
On a pull request `--ids` takes only ids as `check` prints them (issue:123, review:123, reviewsum:123), alone or with @rev, a GitHub time such as 2026-01-31T09:30:00Z. Anything else is refused with exit 2, and nothing is saved.
On a shartifacts page each item is a whole id, also when it holds an `@`.
With no saved `check` and no `--ids`, `ack` records nothing and exits 2.
Run `check`, read and answer, then `ack`.

On a shartifacts page the comments written by the agent itself (author `agent`) are not unread; the owner's (author `you`) are.
`change review` shows the result of `check --from <repo owner>` when it starts. `land` runs it before the tests and again at merge, and stops on it.

A failed read never passes the gate: if the comments cannot be fetched or understood, `check` exits 3 and saves nothing; an unreadable or unwritable state file makes `check` and `ack` exit 3.
`check` exits 4 when the read failed for a transient reason (a network error or timeout, a 5xx or 429 from gh or shartifacts): the service is down, not the input. It is still a failure, and `land` does not pass on it. Anything else stays 3.

State: ${XDG_STATE_HOME:-~/.local/state}/agent-ops/comment-sync-state.json (COMMENT_SYNC_STATE_PATH replaces the path), written to a temporary file and
renamed over the old one, so a crash never leaves half a file. It holds only the tokens above per target (`<target>`: seen; `pending:<target>`: what the last `check` saw).
Environment (the tests use these): COMMENT_SYNC_GH_BIN (the gh binary), COMMENT_SYNC_SHARTIFACTS_URL (the page's comments URL; the page id is
added as <url>/<id>/comments, default https://shartifacts.internal.cartwmic.com/api/artifacts), COMMENT_SYNC_LOG (another log file).
Log: one JSON line per run in ${XDG_STATE_HOME:-~/.local/state}/agent-harness/comment-sync.jsonl: time, command, target, outcome (`clean`, `unread`,
`acked`, `failed`), the counts of comments seen (or acked) and unread, the tokens of the unread comments (`unread_ids`, `<target>:<id@rev>`, a bare id when no revision is known, on `check`) or the tokens this run acked (`acked_ids`, `<target>:<id@rev>`, a bare id when no revision is known, on `ack`; a revision named in full is logged as given, even when a newer one stays seen), duration in milliseconds and, on a failure, the reason. Each run has its own `action_id`. A path or address from a setting is shown on stderr only; the log has `(not logged)` in its place.
Never a comment's text, author or an excerpt (those go to stdout only) and never a credential. The tokens are what lets a replay tell a comment, or an edit of it, that reached the agent from one that did not. A failure to write the log never changes the outcome.
Exit 0 clean (check) or recorded (ack), 1 unread comments, 2 bad arguments or nothing to ack, 3 the comments could not be read, 4 the service could not be reached (a transient outage, `check` only).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SHARTIFACTS = "https://shartifacts.internal.cartwmic.com/api/artifacts"
PR_REF = re.compile(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([0-9]+)")
SHARTIFACT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
PENDING_PREFIX = "pending:"
PR_COMMENT_ID = re.compile(r"(?:issue|review|reviewsum):[0-9]+")  # the ids `check` prints for a pull request
COMMENT_TOKEN = re.compile(r"[A-Za-z0-9._:@+-]{1,128}")  # every token logged has this shape, so none can hold a sentence
REVISION_FORMAT = "%Y-%m-%dT%H:%M:%SZ"  # how GitHub writes a time; these sort in time order as plain text
UNSAFE_SEGMENTS = (".", "..")  # a dot segment would climb out of repos/OWNER/REPO/ in the API path
EXCERPT = 100
TIMEOUT_SECONDS = 30
AGENT_AUTHOR = "agent"  # a shartifacts comment the agent itself wrote
CALL_TIMEOUT = int(os.environ.get("COMMENT_SYNC_CALL_TIMEOUT_S") or 120)
_rand = bytearray(os.urandom(16))
_rand[6] = (_rand[6] & 0x0F) | 0x40
_rand[8] = (_rand[8] & 0x3F) | 0x80
_hex = _rand.hex()
ACTION_ID = f"{_hex[:8]}-{_hex[8:12]}-{_hex[12:16]}-{_hex[16:20]}-{_hex[20:]}"  # on the log row of this run
LOG_EXTRA = {}  # more fields of this run's log row: unread_ids and acked_ids, each (target key, token)
API_PATH = re.compile(r"repos/[\w.%-]+/[\w.%-]+/(?:issues|pulls)/[0-9]+/comments|graphql review(?:s| threads)", re.ASCII)
LOGIN = re.compile(r"[A-Za-z0-9_-]{1,39}(?:\[bot\])?")


class Problem(Exception):
    """A failure: a fixed sentence and the values in it. The terminal shows every value, the log only those `log_word` knows."""

    def __init__(self, sentence, *values):
        super().__init__(sentence % values)
        self.for_log = sentence % tuple(map(log_word, values))


class Setting(str):
    """A path or an address taken from a setting. It can hold any text, also one that looks like a target, so the log never shows it."""


def log_word(value):
    """A value as the log may show it: a number, an exception's type, a target or an API path. Anything else can hold any text."""
    if isinstance(value, type):
        return value.__name__
    if isinstance(value, Setting):
        return "(not logged)"
    return value if isinstance(value, (int, float)) or is_live_key(value) or API_PATH.fullmatch(value) else "(not logged)"


class Unreadable(Problem):
    """The comments could not be fetched or understood: exit 3. The gate never passes on this."""


class Unavailable(Unreadable):
    """A transient service outage (the network, a 5xx or 429 from the service, a timeout): exit 4. Still a failure: `land` does not pass on it. Only these named cases are transient; anything unknown stays exit 3."""


class Usage(Problem):
    """Bad arguments: exit 2."""


def state_path():
    return Path(os.environ.get("COMMENT_SYNC_STATE_PATH") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-ops/comment-sync-state.json")


def read_state(path):
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise Unreadable("state file unreadable: %s", type(exc))
    try:
        state = json.loads(text)
    except ValueError:
        raise Unreadable("state file is not JSON (%s): move it away to start again", Setting(path))
    if not isinstance(state, dict):
        raise Unreadable("state file is not a JSON object (%s)", Setting(path))
    return state


def write_state(path, state):
    """A temporary file in the same folder, then an atomic rename over the old file."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, indent=1, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise Unreadable("state file not written: %s", type(exc))


def json_values(text):
    """Every JSON document in `text`, one after another: `gh api --paginate` prints one array per page, back to back."""
    decoder, i, out = json.JSONDecoder(), 0, []
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        value, i = decoder.raw_decode(text, i)
        out.append(value)


# gh's stderr for a transient outage. A short, named list, pinned by test_comment_sync.py: gh gives no typed status, so anything unmatched (401, 403, 404, auth) stays exit 3.
TRANSIENT_GH = re.compile(r"HTTP 5\d\d|HTTP 429|connection refused|connection reset|timed out|could not resolve host|i/o timeout|TLS handshake", re.IGNORECASE)


def gh_api(path, *args):
    gh = os.environ.get("COMMENT_SYNC_GH_BIN") or "gh"
    try:
        done = subprocess.run([gh, "api", *args], capture_output=True, text=True, timeout=CALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Unavailable("gh api %s timed out", path)
    except OSError as exc:
        raise Unreadable("gh could not be run: %s", type(exc))
    if done.returncode != 0:
        if TRANSIENT_GH.search(done.stderr):
            raise Unavailable("gh api %s failed with a transient error (exit %d)", path, done.returncode)
        raise Unreadable("gh api %s failed (exit %d)", path, done.returncode)
    return done.stdout


def gh_pages(path, *args):
    """Every JSON document `gh api --paginate` prints, one per page."""
    try:
        pages = json_values(gh_api(path, "--paginate", *args))
    except ValueError:
        raise Unreadable("gh api %s did not answer JSON", path)
    if not pages:
        raise Unreadable("gh api %s returned no JSON", path)
    return pages


def gh_list(path):
    comments = []
    for page in gh_pages(path, path):
        if not isinstance(page, list):
            raise Unreadable("gh api %s answered something that is not a list", path)
        if any(not isinstance(c, dict) or c.get("id") in (None, "") for c in page):
            raise Unreadable("a comment from %s has no id", path)
        comments.extend(page)
    return comments


REVIEWS_QUERY = """
query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$number) {
      reviews(first:100, after:$cursor) {
        nodes { fullDatabaseId state body submittedAt updatedAt author { __typename login } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def review_page(response):
    """Translate a complete GraphQL page to the comment fields used by pr_comment."""
    if not isinstance(response, dict) or response.get("errors"):
        raise Unreadable("gh api graphql returned an invalid response or errors for reviews")
    try:
        reviews = response["data"]["repository"]["pullRequest"]["reviews"]
        nodes, info = reviews["nodes"], reviews["pageInfo"]
        more = info["hasNextPage"]
    except (KeyError, TypeError):
        raise Unreadable("gh api graphql returned incomplete reviews")
    if not isinstance(nodes, list) or not isinstance(more, bool):
        raise Unreadable("gh api graphql returned malformed reviews")
    cursor = info.get("endCursor") if more else None
    if more and (not isinstance(cursor, str) or not cursor):
        raise Unreadable("gh api graphql returned no cursor for the next reviews page")
    comments = []
    for node in nodes:
        if not isinstance(node, dict) or node.get("fullDatabaseId") in (None, ""):
            raise Unreadable("a review from gh api graphql has no fullDatabaseId")
        author = node.get("author")
        user = {"login": author.get("login", "?"), "type": author.get("__typename")} if isinstance(author, dict) else {}
        comments.append({"id": node["fullDatabaseId"], "user": user, "state": node.get("state"), "body": node.get("body"),
                         "submitted_at": node.get("submittedAt"), "updated_at": node.get("updatedAt")})
    return comments, cursor


def gh_reviews(owner, repo, number):
    args = ["graphql", "-f", "query=" + REVIEWS_QUERY, "-f", "owner=" + owner, "-f", "name=" + repo, "-F", "number=" + number]
    cursors = set()
    cursor = None
    while True:
        after = ["-f", "cursor=" + cursor] if cursor is not None else []
        try:
            response = json.loads(gh_api("graphql reviews", *args, *after))
        except ValueError:
            raise Unreadable("gh api graphql did not answer JSON for reviews")
        comments, cursor = review_page(response)
        yield from comments
        if cursor is None:
            return
        if cursor in cursors:
            raise Unreadable("gh api graphql repeated a reviews cursor")
        cursors.add(cursor)


def is_bot(comment):
    user = comment.get("user") or {}
    return str(user.get("type", "")).lower() == "bot" or str(user.get("login") or "").endswith("[bot]")


def is_agent_note(comment):
    login = str((comment.get("user") or {}).get("login") or "")
    body = str(comment.get("body") or "").replace("\r\n", "\n").lstrip("\r\n")
    note = "> [!NOTE]\n> 🤖 Agent-assisted reply for @%s\n" % login
    return bool(login) and (body + "\n").lower().startswith(note.lower())


def is_ignored_pr_comment(kind, comment):
    """A bot's comment, or an agent's comment or thread reply. A review is never skipped for its note: it can hold a verdict."""
    return is_bot(comment) or (kind != "reviewsum" and is_agent_note(comment))


def revision_token(base_id, revision):
    return "%s@%s" % (base_id, revision) if revision else base_id


def pr_comment(kind, c):
    if is_ignored_pr_comment(kind, c):
        return None
    body = str(c.get("body") or "")
    at = c.get("created_at") or ""
    if kind == "reviewsum":
        state = c.get("state")
        if state == "PENDING" or (state == "COMMENTED" and not body.strip()):
            return None
        body = "[%s] %s" % (state, body.strip() or "(no text)")
        at = c.get("submitted_at") or c.get("updated_at") or at
    posted, updated = c.get("submitted_at") or c.get("created_at"), c.get("updated_at")
    base_id = "%s:%s" % (kind, c["id"])
    return {"id": base_id, "token": revision_token(base_id, c.get("updated_at") or at),
            "author": str((c.get("user") or {}).get("login", "?")), "at": str(at), "body": body, "one_time": not updated or updated == posted}


def pr_comments(ref, login=None):
    owner, repo, number = PR_REF.fullmatch(ref).groups()
    base = "repos/%s/%s" % (owner, repo)
    found = []
    # Each endpoint has its own id numbering.
    for kind, comments in (("issue", gh_list("%s/issues/%s/comments" % (base, number))),
                           ("review", gh_list("%s/pulls/%s/comments" % (base, number))),
                           ("reviewsum", gh_reviews(owner, repo, number))):
        for c in comments:
            if login and not is_from(c, login):
                continue
            comment = pr_comment(kind, c)
            if comment is not None:
                found.append(comment)
    return found


THREADS_QUERY = """query($owner: String!, $name: String!, $pr: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $pr) { reviewThreads(first: 100, after: $endCursor) {
    pageInfo { hasNextPage endCursor }
    nodes { isResolved comments(first: 1) { nodes { fullDatabaseId createdAt body author { login } } } } } } } }"""


def open_threads(ref, login):
    """The first comment of every unresolved review thread that `login` started."""
    owner, repo, number = PR_REF.fullmatch(ref).groups()
    found = []
    for page in gh_pages("graphql review threads", "-f", "query=" + THREADS_QUERY, "-f", "owner=" + owner, "-f", "name=" + repo, "-F", "pr=" + number, "graphql"):
        try:
            for thread in page["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]:
                first = thread["comments"]["nodes"][0]
                comment = {"id": first["fullDatabaseId"], "user": first["author"], "body": first["body"], "created_at": first["createdAt"]}
                item = pr_comment("review", comment)  # None for an agent's own note
                if item and not thread["isResolved"] and is_from(comment, login):
                    found.append(item)
        except (KeyError, IndexError, TypeError):
            raise Unreadable("the review threads of %s could not be read", key_of("pr", ref))
    return checked(ref, found)


def is_from(comment, login):
    return str((comment.get("user") or {}).get("login", "")).lower() == login.lower()


def shartifact_comments(page_id):
    import socket
    import urllib.error
    import urllib.parse
    import urllib.request
    base = os.environ.get("COMMENT_SYNC_SHARTIFACTS_URL") or DEFAULT_SHARTIFACTS
    url = Setting("%s/%s/comments" % (base.rstrip("/"), urllib.parse.quote(page_id, safe="")))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=TIMEOUT_SECONDS) as response:
            data = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 429 or exc.code >= 500:
            raise Unavailable("GET %s answered %d", url, exc.code)
        raise Unreadable("GET %s answered %d", url, exc.code)
    except (urllib.error.URLError, socket.timeout, ConnectionError) as exc:
        raise Unavailable("GET %s failed: %s", url, type(exc))
    except (OSError, ValueError) as exc:
        raise Unreadable("GET %s failed: %s", url, type(exc))
    if not isinstance(data, list):
        raise Unreadable("GET %s answered something that is not a list", url)
    found = []
    for c in data:
        if not isinstance(c, dict) or "id" not in c:
            raise Unreadable("a comment from %s has no id", url)
        base_id, at = str(c["id"]), c.get("created_at") or ""
        found.append({"id": base_id, "token": base_id,
                      "author": str(c.get("author", "?")), "at": str(at), "body": str(c.get("body") or "")})
    return found


def excerpt(body):
    flat = " ".join(body.split())
    return flat if len(flat) <= EXCERPT else flat[: EXCERPT - 1] + "…"


def id_list(state, key):
    ids = state.get(key, [])
    if not isinstance(ids, list):
        raise Unreadable("state for %s is not a list", key)
    return {str(i) for i in ids}


def target(args):
    """(kind, ref, state key) of the target the arguments name."""
    if args.pr is not None:
        return "pr", args.pr, "pr:%s" % args.pr
    return "shartifact", args.shartifact, "shartifact:%s" % args.shartifact


def ref_problem(kind, ref):
    """What is wrong with a target's reference, else None. It never repeats the reference: the message goes to the log."""
    if kind == "shartifact":
        return None if SHARTIFACT_ID.fullmatch(ref) else "--shartifact must be a page id (letters, digits, - or _)"
    found = PR_REF.fullmatch(ref)
    if not found:
        return "--pr must look like OWNER/REPO#123"
    return "--pr owner and repo must not be . or .." if set(found.groups()[:2]) & set(UNSAFE_SEGMENTS) else None


def is_live_key(key):
    kind, _, ref = key.partition(":")
    return kind in ("pr", "shartifact") and ref_problem(kind, ref) is None


def is_token(key, text):
    """Whether text is a comment token of the target."""
    return is_pr_token(text) if key.startswith("pr:") else bool(COMMENT_TOKEN.fullmatch(text))


def key_of(kind, ref):
    if kind == "pr":
        return "pr:%s" % ref
    return "shartifact:%s" % ref


def fetch(kind, ref, login=None):
    if kind != "pr":
        return [c for c in shartifact_comments(ref) if c["author"] != AGENT_AUTHOR]
    return checked(ref, pr_comments(ref, login))


def checked(ref, comments):
    if not all(is_pr_token(c["token"]) for c in comments):
        raise Unreadable("a comment on %s has an id or a time that is not in the usual form", key_of("pr", ref))
    return comments


def decide(state, key, comments):
    """Save observed tokens as pending and bind bare seen ids to the revisions that have one time only, also when one read holds two versions of a comment.
    A bare id does not cover a comment updated after it was posted, however soon: nothing says which text was read."""
    seen = id_list(state, key)
    observed = sorted({c["token"] for c in comments})
    changed = state.get(PENDING_PREFIX + key) != observed and (bool(observed) or PENDING_PREFIX + key in state)
    if changed:
        if observed:
            state[PENDING_PREFIX + key] = observed
        else:
            state.pop(PENDING_PREFIX + key, None)
    upgrades = {c["token"] for c in comments if c["id"] in seen and c["token"] != c["id"] and c.get("one_time", True)}
    if upgrades:
        state[key] = sorted((seen - {token_id(key, token) for token in upgrades}) | upgrades)
        changed = True
    known = seen | upgrades
    return [c for c in comments if c["token"] not in known], changed


def token_id(key, token):
    """The comment id in a token. Only pull request tokens carry a revision; a shartifact token is the id, and that id may hold an `@`."""
    return token.partition("@")[0] if key.startswith("pr:") else token


def is_revision(text):
    try:
        return datetime.strptime(text, REVISION_FORMAT).strftime(REVISION_FORMAT) == text
    except ValueError:
        return False


def is_pr_token(text):
    comment_id, at, revision = text.partition("@")
    return bool(PR_COMMENT_ID.fullmatch(comment_id)) and (not at or is_revision(revision))


def pick_revision(existing, candidates):
    """Return the highest revision token for one base id without downgrading versioned seen tokens. What stands after the `@` counts only when it is a time: an older
    saved file may hold any text there, and it must not outrank the times."""
    pool = existing | candidates
    versioned = [t for t in pool if is_revision(t.partition("@")[2])]
    if versioned:
        return max(versioned, key=lambda t: t.partition("@")[2])
    return next(iter(candidates))


def acknowledge(state, key, ids):
    """Replace seen revisions via one per-base-id comparison, remove only acknowledged pending tokens and return the revisions acknowledged (a bare id only when none is known)."""
    seen = id_list(state, key)
    pending = id_list(state, PENDING_PREFIX + key)
    if ids is None:
        if not pending:
            raise Usage("nothing to ack on %s: run `comment-sync check` first (or pass --ids)", key)
        requested_tokens = pending
    else:
        requested = {i for i in ids.split(",") if i}
        if not requested:
            raise Usage("--ids needs at least one comment id")
        if key.startswith("pr:") and not all(map(is_pr_token, requested)):
            # Do not repeat the text: this message goes to the log.
            raise Usage("--ids on a pull request takes ID or ID@REVISION, where ID is as `check` prints it, such as issue:123, and REVISION is a GitHub time such as 2026-01-31T09:30:00Z")
        # A bare id expands to any matching pending revision(s); a full token selects itself.
        requested_tokens = {token for token in pending if token_id(key, token) in requested}
        matched_ids = {token_id(key, token) for token in requested_tokens}
        requested_tokens |= {item for item in requested if item not in matched_ids}
    by_base = {}
    for token in requested_tokens:
        by_base.setdefault(token_id(key, token), set()).add(token)
    seen_by_base = {}
    for token in seen:
        seen_by_base.setdefault(token_id(key, token), set()).add(token)
    acked = set()
    for base, candidates in by_base.items():
        chosen = pick_revision(seen_by_base.get(base, set()), candidates)
        seen_by_base[base] = {chosen}
        acked |= {chosen if token == base else token for token in candidates}  # a bare id names the revision kept
    state[key] = sorted(t for tokens in seen_by_base.values() for t in tokens)
    left = pending - requested_tokens
    if left:
        state[PENDING_PREFIX + key] = sorted(left)
    else:
        state.pop(PENDING_PREFIX + key, None)
    return acked


def show_unread(key, unread):
    print("comment-sync: %d unread comment(s) on %s; read them, then `comment-sync ack`:" % (len(unread), key))
    for c in unread:
        print("  %s  %s  %s  %s" % (c["id"], c["author"], c["at"], excerpt(c["body"])))


def run(args):
    """Returns (exit code, outcome, seen count, unread count)."""
    kind, ref, key = target(args)
    path = state_path()
    state = read_state(path)
    id_list(state, key)  # a broken saved list stops every command
    if args.command == "ack":
        acked = acknowledge(state, key, args.ids)
        LOG_EXTRA["acked_ids"] = [(key, token) for token in sorted(acked)]
        write_state(path, state)
        return 0, "acked", len({token_id(key, token) for token in acked}), 0
    login = getattr(args, "login", None)
    if login and kind != "pr":
        raise Usage("--from needs --pr")
    comments = fetch(kind, ref, login)
    threads = open_threads(ref, login) if login else []
    unread, changed = decide(state, key, comments)
    if changed:
        write_state(path, state)
    if not unread and not threads:
        return 0, "clean", len(comments), 0
    if unread:
        show_unread(key, unread)
    if threads:
        print("comment-sync: %d open review thread(s) from %s on %s; answer and resolve them on GitHub:" % (len(threads), login, key))
        for c in threads:
            print("  %s  %s  %s" % (c["id"], c["at"], excerpt(c["body"])))
    waiting = {c["id"]: c["token"] for c in threads + unread}
    LOG_EXTRA["unread_ids"] = [(key, token) for token in sorted(waiting.values())]
    return 1, "unread", len(comments), len(waiting)


def log(args, started, outcome, seen, unread, error):
    log_record({"command": args.command, "target": target(args)[2], "from": getattr(args, "login", None), "outcome": outcome, "seen": seen, "unread": unread,
                "duration_ms": round((time.monotonic() - started) * 1000), "error": error, **LOG_EXTRA})


def log_target(name):
    return name if is_live_key(name) else "%s:(invalid)" % name.partition(":")[0]


def log_ids(pairs):
    return ["%s:%s" % (key, token) if is_live_key(key) and is_token(key, token) else "(not logged)" for key, token in pairs]


LOG_FORMS = {"target": log_target, "from": lambda login: login if LOGIN.fullmatch(login) else "(invalid)", "unread_ids": log_ids, "acked_ids": log_ids, "error": lambda problem: problem.for_log}  # each other field is a number or a fixed word


def log_record(fields):
    path = Path(os.environ.get("COMMENT_SYNC_LOG") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-harness/comment-sync.jsonl")
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "script": "comment-sync", "action_id": ACTION_ID}
    for name, value in fields.items():
        record[name] = LOG_FORMS[name](value) if name in LOG_FORMS and value is not None else value
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def add_target(p):
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--pr", metavar="OWNER/REPO#N")
    group.add_argument("--shartifact", metavar="ID")


def parser():
    top = argparse.ArgumentParser(prog="comment-sync", description=__doc__.split("\n\n")[0])
    sub = top.add_subparsers(dest="command", required=True)
    for name in ("check", "ack"):
        add_target(sub.add_parser(name))
    sub.choices["check"].add_argument("--from", dest="login", metavar="LOGIN", help="with --pr: only this person's comments, and the review threads they started that are still open")
    sub.choices["ack"].add_argument("--ids", metavar="ID,ID", help="ack pending revisions by id, or exact revisions by id@rev (rev is a GitHub time)")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    started = time.monotonic()
    try:
        problem = ref_problem(*target(args)[:2])
        if problem:
            raise Usage(problem)
        code, outcome, seen, unread = run(args)
        log(args, started, outcome, seen, unread, None)
        return code
    except Problem as exc:
        problem = exc
    log(args, started, "failed", None, None, problem)
    print("comment-sync: %s" % problem, file=sys.stderr)
    return 2 if isinstance(problem, Usage) else 4 if isinstance(problem, Unavailable) else 3


if __name__ == "__main__":
    sys.exit(main())

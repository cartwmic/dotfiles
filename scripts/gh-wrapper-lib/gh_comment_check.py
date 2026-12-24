"""Does an agent's GitHub comment start with the agent-written header? docs/gh-wrapper.md, The agent-written header.

`before(call, rule)` raises Stop(1, message) or lets the call go; gh_comment.py calls it. It makes no network call and never edits the call. Its only I/O is reading the
regular files the call names. Standard input, a pipe, an editor and the browser are never read: text from there is refused, with a request to use a file.

  covered       pull request and issue comments, replies, review summaries, closing and reopening notes, new and edited, through `gh pr`, `gh issue` and `gh api` (REST, GraphQL)
  not covered   reads, help, deletions, resolving a thread, an approval without text; pull request and issue titles and descriptions; merge commit text

posts(call) finds the text a call sends, as [(kind, text)]: no text means the call is not covered. An empty list and an Unreadable are the only other answers. judge() turns
that into the ruling, and the kind picks the advice in the refusal.
"""
import json
import os
import posixpath
import re
# --- private-words: personal only (begin) ---
import subprocess
import tempfile
# --- private-words: personal only (end) ---
from collections import namedtuple
from urllib.parse import parse_qsl, unquote

import gh_agent_header
import gh_policy
from gh_layers import Stop
from gh_rewrite import TRUE_VALUES

NO_HEADER = "its text does not start with the agent-written header"
Ruling = namedtuple("Ruling", "outcome reason sentence kind")      # sentence and kind: None unless refused


class Unreadable(Exception):
    """The text (reason `unreadable-text`) or the call itself (`unreadable-call`) cannot be read before gh runs."""

    def __init__(self, kind, reason, sentence):
        super().__init__(reason)
        self.kind, self.reason, self.sentence = kind, reason, sentence


def no_text(kind, sentence):
    return Unreadable(kind, "unreadable-text", sentence + ", so the wrapper cannot read it before gh runs. Put the text in a file")


def no_call(sentence):
    return Unreadable("api", "unreadable-call", sentence)


def file_text(kind, path):
    try:
        if re.match(r"/dev/(?:stdin$|fd/)|/proc/[^/]+/fd/", os.path.abspath(path)):      # standard input by name, even when it is a file: reading it can move gh's place in it
            raise gh_policy.NotAFile(path)
        return gh_policy.read_regular(path)
    except gh_policy.NotAFile:
        raise no_text(kind, "its text comes from standard input or a pipe")
    except OSError as e:
        raise Unreadable(kind, "unreadable-text", "the file with its text cannot be read (%s)" % e.strerror)


# ---- gh pr and gh issue ----------------------------------------------------------------------------------------------------------------------------------

def switched_on(flags, name):
    """gh keeps the last value of a repeated switch; `--name` alone is on."""
    said = [val for n, val in flags if n == name]
    return bool(said) and (said[-1] is None or said[-1] in TRUE_VALUES)


def body_flags(kind, flags):
    """Every text the --body and --body-file flags give."""
    return gh_policy.values(flags, "body") + [file_text(kind, path) for path in gh_policy.values(flags, "body-file")]


def comment_texts(kind, flags):
    if switched_on(flags, "delete-last"):
        return []
    if switched_on(flags, "edit-last"):
        kind = "edit"
    if switched_on(flags, "editor") or switched_on(flags, "web"):
        raise no_text(kind, "its text is typed in an editor or the browser")
    texts = body_flags(kind, flags)
    if not texts:
        raise no_text(kind, "it has no text, or gh would ask for one")
    return [(kind, text) for text in texts]


def review_texts(kind, flags):
    texts = body_flags(kind, flags)
    if switched_on(flags, "approve") and not any(text.strip() for text in texts):
        return []
    if not texts:
        raise no_text(kind, "it has no text, or gh would ask for one")
    return [(kind, text) for text in texts]


def note_texts(kind, flags):
    return [(kind, text) for text in gh_policy.values(flags, "comment") if text.strip()]


COMMANDS = {"pr comment": ("reply", comment_texts), "issue comment": ("issue-comment", comment_texts), "pr review": ("review", review_texts),
            "pr close": ("note", note_texts), "pr reopen": ("note", note_texts), "issue close": ("note", note_texts), "issue reopen": ("note", note_texts)}


# ---- gh api: what the call sends -------------------------------------------------------------------------------------------------------------------------

class FileValue:
    """A `-F key=@path` value: read only when the check needs that key, so a file in any other field is left alone."""

    def __init__(self, path):
        self.path = path


def put(doc, key, val):
    """Set `a[b][c]` in nested dicts, the way gh builds JSON from fields. An array (`a[]`) is one entry, since only whether it holds anything matters here."""
    names = re.findall(r"[^\[\]]+|(?<=\[)(?=\])", key)
    for name in names[:-1]:
        inner = doc.get(name)
        if not isinstance(inner, dict):
            inner = doc[name] = {}
        doc = inner
    if names:
        doc[names[-1]] = val


def sent_parts(flags, endpoint):
    """What the call sends: (the fields, the query string, [each --input file]), all dicts. gh itself refuses a field given twice."""
    fields, query = {}, {}
    for name in ("raw-field", "field"):
        for kv in gh_policy.values(flags, name):
            key, eq, val = kv.partition("=")
            if key.endswith("[]") and not eq:      # gh sends `-F comments[]` as an empty list
                put(fields, key[:-2], [])
            else:
                put(fields, key, FileValue(val[1:]) if name == "field" and val.startswith("@") else val)
    for key, val in parse_qsl(endpoint.partition("?")[2], keep_blank_values=True):
        put(query, key, val)
    documents = []
    for path in gh_policy.values(flags, "input"):
        try:
            document = json.loads(file_text("api", path))
        except ValueError:
            document = None
        if not isinstance(document, dict):
            raise Unreadable("api", "unreadable-text", "its --input file is not a JSON object")
        documents.append(document)
    return fields, query, documents


def sent_documents(flags, endpoint):
    fields, query, inputs = sent_parts(flags, endpoint)
    return [d for d in (fields, query, *inputs) if d]


def as_text(kind, val):
    """The text of one value; a number, a list or a null is no text, so it has no header either."""
    if isinstance(val, FileValue):
        return file_text(kind, val.path)
    return val if isinstance(val, str) else ""


def bodies(kind, documents):
    """Every `body` the call sends. More than one place may give it, and which one GitHub keeps is not decided here, so each must have the header."""
    return [as_text(kind, d["body"]) for d in documents if d.get("body") is not None]


def body_or_refuse(kind, documents):
    texts = bodies(kind, documents)
    if not texts:
        raise no_text(kind, "the call names no `body`")
    return [(kind, text) for text in texts]


def api_review(documents):
    """A review: its main text needs the header, also when only line comments carry text. An approval, or a pending review, without any text passes."""
    kind = "review"
    texts = [text for text in bodies(kind, documents) if text.strip()]
    if texts:
        return [(kind, text) for text in texts]
    events = {as_text(kind, d["event"]).upper() for d in documents if d.get("event") is not None}
    if events <= {"APPROVE"} and not any(d.get("comments") or d.get("threads") for d in documents):
        return []
    raise Unreadable(kind, "no-header", "the review has no main text, and that is where the agent-written header goes")


# ---- gh api: REST ----------------------------------------------------------------------------------------------------------------------------------------

_REPO = r"(?:repos/[^/]+/[^/]+|repositories/[^/]+)/"
REST = tuple((re.compile(_REPO + path, re.I), kind) for path, kind in (
    (r"issues/[^/]+/comments", "either-comment"),      # a pull request is an issue here, and the path does not say which
    (r"pulls/[^/]+/comments(?:/[^/]+/replies)?", "reply"),
    (r"(?:issues|pulls)/comments/[^/]+", "edit"),
    (r"pulls/[^/]+/reviews/[^/]+", "edit"),
    (r"pulls/[^/]+/reviews(?:/[^/]+/events)?", "review"),
))


def rest_path(endpoint):
    """The endpoint as GitHub routes it: no scheme, host, query or `api/v3/`, percent signs decoded, `//`, `.` and `..` resolved."""
    path = unquote(re.split(r"[?#]", re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*", "", endpoint), maxsplit=1)[0])
    return re.sub(r"^api/v3/", "", posixpath.normpath("/" + path).strip("/"))


def rest_posts(method, path, flags, endpoint):
    if method in ("GET", "HEAD", "DELETE"):
        return []
    kind = next((kind for form, kind in REST if form.fullmatch(path)), None)
    if kind is None:
        return []
    documents = with_kind(kind, sent_documents, flags, endpoint)
    return api_review(documents) if kind == "review" else body_or_refuse(kind, documents)


def with_kind(kind, read, *args):
    """read(*args), with an Unreadable that names no kind of comment given this one, so the refusal's advice fits."""
    try:
        return read(*args)
    except Unreadable as e:
        raise Unreadable(kind, e.reason, e.sentence)


# ---- gh api: GraphQL -------------------------------------------------------------------------------------------------------------------------------------

MUTATIONS = {"addComment": "either-comment", "updateIssueComment": "edit", "addPullRequestReview": "review", "submitPullRequestReview": "review",
             "updatePullRequestReview": "edit", "addPullRequestReviewComment": "reply", "addPullRequestReviewThread": "reply",
             "addPullRequestReviewThreadReply": "reply", "updatePullRequestReviewComment": "edit"}
TOKEN = re.compile(r'[\s,\ufeff]+|#[^\n\r]*|(?P<block>"""(?:\\"""|(?!""").)*""")|(?P<string>"(?:[^"\\\n]|\\.)*")|(?P<var>\$\w+)|(?P<word>[\w.+-]+)|(?P<mark>[{}()\[\]:=!@&|])', re.S)
CLOSES = {"{": "}", "(": ")", "[": "]"}
UNKNOWN = object()      # a value the document does not show


def tokens(query):
    """[(kind, text)] of a GraphQL document without comments, commas and spaces. A character that starts no token is a ValueError."""
    found, at = [], 0
    while at < len(query):
        m = TOKEN.match(query, at)
        if not m:
            raise ValueError("not GraphQL")
        if m.lastgroup:
            found.append((m.lastgroup, m.group()))
        at = m.end()
    return found


class Reader:
    """Reads the root fields of every mutation in a document. Any surprise is a ValueError: the operation cannot be told."""

    def __init__(self, query):
        self.tokens, self.at = tokens(query), 0
        self.reads = False      # whether mutation_fields passed a query

    def peek(self):
        return self.tokens[self.at][1] if self.at < len(self.tokens) and self.tokens[self.at][0] in ("mark", "word") else None

    def take(self, want=None):
        if self.at >= len(self.tokens) or (want is not None and self.peek() != want):
            raise ValueError("not GraphQL")
        self.at += 1
        return self.tokens[self.at - 1]

    def skip_group(self):
        """Step over one bracketed group."""
        closers = [CLOSES[self.take()[1]]]
        while closers:
            kind, text = self.take()
            if kind == "mark" and text in CLOSES:
                closers.append(CLOSES[text])
            elif kind == "mark" and text in CLOSES.values() and text != closers.pop():
                raise ValueError("not GraphQL")

    def skip_directives(self):
        while self.peek() == "@":
            self.take()
            self.take()
            if self.peek() == "(":
                self.skip_group()

    def mutation_fields(self):
        """[(name, arguments)] of the root fields of the document's mutations."""
        found = []
        while self.at < len(self.tokens):
            word = self.peek()
            while self.peek() != "{":
                if self.peek() in ("(", "["):
                    self.skip_group()
                else:
                    self.take()
            self.reads = self.reads or word in ("query", "{")
            if word != "mutation":
                self.skip_group()
                continue
            self.take("{")
            while self.peek() != "}":
                found.append(self.field())
            self.take("}")
        return found

    def field(self):
        kind, name = self.take()
        if self.peek() == ":":
            self.take()
            kind, name = self.take()
        if kind != "word" or not re.fullmatch(r"[A-Za-z_]\w*", name):      # a spread (`...F`) hides which mutation runs
            raise ValueError("not a plain field")
        arguments = self.pairs("(") if self.peek() == "(" else {}
        self.skip_directives()
        if self.peek() == "{":
            self.skip_group()
        return name, arguments

    def pairs(self, opener):
        self.take(opener)
        found = {}
        while self.peek() != CLOSES[opener]:
            kind, name = self.take()
            if kind != "word":
                raise ValueError("not a name")
            self.take(":")
            if name in found:      # GitHub decides which of the two counts, or refuses both
                raise ValueError("a name given twice")
            found[name] = self.value()
        self.take(CLOSES[opener])
        return found

    def value(self):
        if self.peek() == "{":
            return self.pairs("{")
        if self.peek() == "[":
            self.take()
            found = []
            while self.peek() != "]":
                found.append(self.value())
            self.take("]")
            return found
        kind, text = self.take()
        if kind == "string":
            try:
                return json.loads(text)
            except ValueError:
                return UNKNOWN
        if kind == "var":
            return Variable(text[1:])
        if kind == "block":
            return UNKNOWN
        if kind != "word":
            raise ValueError("not a value")
        return None if text == "null" else text


class Variable:
    def __init__(self, name):
        self.name = name


def filled(val, variables):
    """A value with its variables put in, one level of an input object deep, which is as deep as any `body` stands."""
    if isinstance(val, Variable):
        return variables.get(val.name, UNKNOWN)
    if isinstance(val, dict):
        return {name: filled(inner, variables) for name, inner in val.items()}
    return val


def graphql_sent(flags, endpoint):
    """[(document, the variables GitHub reads with it)], one for each place the call gives GraphQL in.

    Only for the endpoint `graphql`, spelled so, does gh move every field but `query` and `operationName` under `variables`: `-f variables[body]=x` is then part of a
    variable that is itself named `variables`. For another spelling (`/graphql`, a full URL) it sends the fields as they are, and there, as in an --input file and the
    query string, the variables are what `variables` holds."""
    fields, query, inputs = sent_parts(flags, endpoint)
    sent = [(d, d.get("variables")) for d in (query, *inputs) if d]
    if fields and endpoint == "graphql" and not inputs:
        sent.append((fields, {name: val for name, val in fields.items() if name not in ("query", "operationName")}))
    elif fields:
        sent.append((fields, fields.get("variables")))
    return sent


def graphql_posts(flags, endpoint):
    try:
        sent = graphql_sent(flags, endpoint)
        texts = [as_text("api", document["query"]) for document, _ in sent if document.get("query") is not None]
    except Unreadable:
        sent = texts = [""]
    if not sent:
        return []      # nothing is sent, so nothing runs
    if not texts or not all(text.strip() for text in texts):
        raise no_call("the GraphQL operation cannot be told: its query is missing or cannot be read before gh runs. Give it with `-f query='...'` or `-F query=@FILE`")
    if not any(re.search(r"\bmutation\b", text) for text in texts):
        return []      # no document runs a mutation without this word
    if len(sent) > 1:
        raise no_call("the GraphQL operation cannot be told: the call gives it in more than one place, and nothing here says which one GitHub reads. "
                      "Give the query and its variables all as fields, or all in one --input file")
    variables = sent[0][1] if isinstance(sent[0][1], dict) else {}
    try:
        reader = Reader(texts[0])
        fields = reader.mutation_fields()
    except ValueError:
        raise no_call("the GraphQL operation cannot be told from its query text. Name each mutation as a plain field, without a fragment, and each argument once")
    found = []
    try:
        for name, arguments in fields:
            if name in MUTATIONS:
                found += mutation_posts(MUTATIONS[name], filled(arguments, variables).get("input", UNKNOWN))
        headless = next((kind for kind, text in found if not gh_agent_header.starts_with_header(text)), None)
        if reader.reads and headless:
            raise Unreadable(headless, "no-header", NO_HEADER)
    except Unreadable as e:
        if reader.reads:      # which of the two runs is not decided here (`operationName`, or GitHub's own answer), so the comment counts
            e.sentence += ". The document holds a query and also a comment mutation, and such a document is refused: to read, send the query in its own call, without the mutation"
        raise
    return found


def mutation_posts(kind, sent):
    unseen = "its text is not in the query or its variables as plain text"
    if not isinstance(sent, dict) or sent.get("body") is UNKNOWN or any(isinstance(sent.get("body"), t) for t in (dict, list)):
        raise no_text(kind, unseen)
    if kind == "review":
        if UNKNOWN in [sent.get(name) for name in ("event", "comments", "threads")]:
            raise no_text(kind, unseen)
        return api_review([sent])
    return body_or_refuse(kind, [sent])


# ---- the ruling ------------------------------------------------------------------------------------------------------------------------------------------

def api_posts(call):
    flags, positionals = call.parsed
    endpoint = positionals[0] if positionals else ""
    path = rest_path(endpoint)
    if path.lower() in ("graphql", "api/graphql"):
        return graphql_posts(flags, endpoint)
    return rest_posts(call.klass.split(" ")[1], path, flags, endpoint)


def posts(call):
    """[(kind, text)] of the comment text a call sends, empty for a call this check does not cover."""
    api = call.klass == "api" or call.klass.startswith("api ")
    if not api and call.klass not in COMMANDS:
        return []
    if call.parsed is None:
        if api:
            raise no_call("its method and path cannot be told. " + gh_policy.WORDS_FIRST % ("api", "api"))
        raise Unreadable(COMMANDS[call.klass][0], "unreadable-call", "%s, so its text cannot be told. %s" % (gh_policy.UNREADABLE, gh_policy.WORDS_FIRST % (call.klass, call.klass)))
    if any(name == "help" for name, _ in call.parsed[0]):
        return []
    if api:
        return api_posts(call)
    kind, read = COMMANDS[call.klass]
    return read(kind, call.parsed[0])


def judge(call, marker):
    """The Ruling on a call, or None for a call this check does not cover. The text is judged for a call without a marker too, so the log says what it was."""
    try:
        found = posts(call)
        if not found:
            return None
        bare = next((kind for kind, text in found if not gh_agent_header.starts_with_header(text)), None)
        if bare is None:
            return Ruling("allowed", "header", None, None)
        ruling = Ruling("refused", "no-header", NO_HEADER, bare)
    except Unreadable as e:
        ruling = Ruling("refused", e.reason, e.sentence, e.kind)
    return ruling if marker else Ruling("allowed", "no-marker", None, None)


REPLY_TOOL = ("Post it with `pr-thread-reply --repo OWNER/REPO --pr N --body-file FILE`, which adds the header (`--reply-to COMMENT_ID` for a reply, "
              "`--path PATH --line LINE` for a comment on a line).")
BY_HAND = ("Start the text with these two lines and a blank line after them:\n\n%s\n\nLOGIN is what `gh api user --jq .login` prints. " % (gh_agent_header.HEADER % "LOGIN"))
API_FILE = "`-F body=@FILE`, or as \"body\" in the `--input` JSON file"
FLAG = {"note": "`--comment \"$(cat FILE)\"`", "cli": "`--body-file FILE`", "api": API_FILE}


def advice(kind, api):
    by_hand = BY_HAND + "Then give the text with %s." % (FLAG["api"] if api else FLAG["note"] if kind == "note" else FLAG["cli"])
    if kind == "api":
        return "A comment, reply, review or edit an agent sends must start with the agent-written header. " + by_hand
    if kind == "reply":
        return REPLY_TOOL
    if kind == "either-comment":
        return "On a pull request: %s%s On an issue: %s%s" % (REPLY_TOOL[0].lower(), REPLY_TOOL[1:], by_hand[0].lower(), by_hand[1:])
    return by_hand


# --- private-words: personal only (begin) ---
def private_words(call, rule, notes, environ):
    """A closing or reopening note an agent sends is read by public-text-check first, as its other public texts are; a note that check does not pass is refused.
    gh itself says which repository the call goes to, so --repo, GH_REPO, a URL and the checkout count as they do for the post. The check lets a private repository be. Unlike the header check, this one asks GitHub."""
    group = call.klass.split(" ")[0]
    flags, positionals = call.parsed      # the first positional is the verb itself
    doc, _ = gh_policy.read_json(call, group, "view", *positionals[1:2], *gh_policy.repo_args(flags), "--json", "url")
    named = re.match(r"https?://[^/\s]+/([^/\s]+/[^/\s]+)/", str((doc or {}).get("url")))
    if not named:
        reason, said = "repository-unknown", "gh does not say which repository it goes to"
    else:
        try:      # an error that left this function would let the note out unread, so a full disk or a text that cannot be written refuses it too
            with tempfile.NamedTemporaryFile("w", prefix="gh-note-", encoding="utf-8") as f:
                f.write("\n".join(notes))
                f.flush()
                done = subprocess.run(["public-text-check", "--repo", named[1], "--caller", "gh-wrapper", "--file", "comment=" + f.name], stdin=subprocess.DEVNULL,
                                      capture_output=True, text=True, errors="replace", timeout=2 * gh_policy.READ_TIMEOUT)
            reason, said = (None, None) if done.returncode == 0 else ("private-words", done.stderr.strip() or "public-text-check gave no reason")
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            reason, said = "check-not-run", "public-text-check did not run (%s)" % type(e).__name__
    gh_policy.log(rule, "refused" if reason else "allowed", call.klass, environ=environ, reason=reason or "read")
    if reason:
        raise Stop(gh_policy.REFUSED, "gh-wrapper: refused `gh %s`: its note was not passed as free of private details, and it would be public.\n%s" % (call.klass, said))


# --- private-words: personal only (end) ---
def before(call, rule, environ=os.environ):
    marker = gh_policy.marked(environ)
    ruling = judge(call, marker)
    if ruling is None:
        return
    gh_policy.log(rule, ruling.outcome, call.klass, environ=environ, reason=ruling.reason)
    if ruling.outcome == "refused":
        api = call.klass.startswith("api")
        raise Stop(gh_policy.REFUSED, "gh-wrapper: refused `gh %s`: %s. %s" % ("api" if api else call.klass, ruling.sentence, advice(ruling.kind, api)))
# --- private-words: personal only (begin) ---
    if marker and COMMANDS.get(call.klass, ("",))[0] == "note":
        private_words(call, "private-words", [text for _, text in posts(call)], environ)
# --- private-words: personal only (end) ---

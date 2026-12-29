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
import stat
import subprocess
import sys
import tempfile
from urllib.parse import unquote_plus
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
        self.ops = []           # [(op_type, op_name_or_None)] for every operation in the document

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
            op_name = None
            if word in ("query", "mutation", "subscription"):
                self.take()
                if self.at < len(self.tokens) and self.tokens[self.at][0] == "word":
                    op_name = self.take()[1]
            if word in ("query", "mutation", "subscription", "{"):
                self.ops.append(("query" if word == "{" else word, op_name))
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


def _selected_query_only(doc, reader):
    """True when `operationName` is a plain string that uniquely selects a named `query` operation in a document where every operation is named."""
    op_raw = doc.get("operationName")
    if op_raw is None or not isinstance(op_raw, (str, FileValue)):
        return False
    op_name = as_text("api", op_raw).strip()
    if not op_name or not reader.ops or not all(name for _, name in reader.ops):
        return False
    return [kind for kind, name in reader.ops if name == op_name] == ["query"]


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
    if _selected_query_only(sent[0][0], reader):
        return []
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
UNKNOWN_REPO = "unknown.invalid/unknown"
PLACEHOLDERS = {"{owner}", ":owner", "{repo}", ":repo", "{branch}", ":branch"}
FIELD_PLACEHOLDER = re.compile(r":(?:owner|repo|branch)\b|\{(?:owner|repo|branch)\}", re.ASCII)
NODE_ID_FIELDS = ("subjectId", "id", "pullRequestId", "pullRequestReviewId", "pullRequestReviewThreadId", "pullRequestReviewCommentId", "inReplyTo", "discussionId", "commentId")
EXTRA_REST = tuple(re.compile(_REPO + path, re.I) for path in (r"commits/[^/]+/comments", r"comments/[^/]+"))
EXTRA_MUTATIONS = {"addDiscussionComment", "updateDiscussionComment"}
NODE_REPO_QUERY = (
    "query($id: ID!) { node(id: $id) {"
    " ... on Issue { repository { nameWithOwner } }"
    " ... on PullRequest { repository { nameWithOwner } }"
    " ... on IssueComment { repository { nameWithOwner } }"
    " ... on PullRequestReview { repository { nameWithOwner } }"
    " ... on PullRequestReviewComment { repository { nameWithOwner } }"
    " ... on PullRequestReviewThread { repository { nameWithOwner } }"
    " ... on Discussion { repository { nameWithOwner } }"
    " ... on DiscussionComment { discussion { repository { nameWithOwner } } }"
    " ... on Commit { repository { nameWithOwner } }"
    " ... on CommitComment { repository { nameWithOwner } }"
    " } }"
)

# Value flags for rewriting file arguments in call.args before gh runs (checked against scripts/gh-wrapper FLAGS in test_gh_comment_units.py).
_CLI_VALUE_FLAGS = {"attach", "body", "body-file", "repo"}
_CLI_VALUE_SHORTS = {"b": "body", "F": "body-file", "R": "repo"}
_API_VALUE_FLAGS = {"cache", "field", "header", "hostname", "input", "jq", "method", "preview", "raw-field", "template"}
_API_VALUE_SHORTS = {"F": "field", "H": "header", "q": "jq", "X": "method", "p": "preview", "f": "raw-field", "t": "template"}
_DISCUSSION_FLAGS = {"body": True, "body-file": True, "delete": False, "edit": False, "repo": True, "yes": False, "help": False}
_DISCUSSION_SHORTS = {"b": "body", "F": "body-file", "R": "repo", "h": "help"}


class PlaceholderValue:
    """An inline `-F` field value holding `{owner}`, `{repo}`, `{branch}`, `:owner`, `:repo` or `:branch`: refused only when it lands in posted comment/review text."""

    def __init__(self, raw):
        self.raw = raw


def _text_value(kind, val):
    """Like as_text(), but refuses a PlaceholderValue when it reaches posted comment or review text."""
    if isinstance(val, PlaceholderValue):
        raise Unreadable(kind, "unreadable-text", "inline -F field or URL query holds an owner, repo or branch placeholder that gh expands before posting; use -f for literal text or -F key=@FILE")
    return as_text(kind, val)


def _put_multi(doc, key, val):
    """Like put(), but preserves every entry of `[]` arrays as a Python list instead of overwriting."""
    names = re.findall(r"[^\[\]]+|(?<=\[)(?=\])", key)
    if not names:
        return
    cur = doc
    for i, name in enumerate(names[:-1]):
        if name == "":
            return
        nxt = names[i + 1]
        if nxt == "":
            arr = cur.get(name)
            if not isinstance(arr, list):
                arr = cur[name] = []
            rest = names[i + 2:]
            if not rest:
                arr.append(val)
                return
            entry = {}
            _put_multi(entry, "".join("[%s]" % s if j else s for j, s in enumerate(rest)), val)
            arr.append(entry)
            return
        inner = cur.get(name)
        if not isinstance(inner, dict):
            inner = cur[name] = {}
        cur = inner
    if names[-1] == "":
        return
    cur[names[-1]] = val


def _sent_parts_multi(flags, endpoint):
    """Like sent_parts(), preserving repeated `[]` array fields and marking inline `-F` placeholders as PlaceholderValue (judged only if used as posted text)."""
    fields, query = {}, {}
    for name in ("raw-field", "field"):
        for kv in gh_policy.values(flags, name):
            key, eq, val = kv.partition("=")
            if key.endswith("[]") and not eq:
                _put_multi(fields, key[:-2], [])
            elif name == "field" and val.startswith("@"):
                _put_multi(fields, key, FileValue(val[1:]))
            elif name == "field" and FIELD_PLACEHOLDER.search(val):
                _put_multi(fields, key, PlaceholderValue(val))
            else:
                _put_multi(fields, key, val)
    for part in endpoint.partition("?")[2].split("&"):
        if not part:
            continue
        raw_key, _, raw_val = part.partition("=")
        key, val = unquote_plus(raw_key), unquote_plus(raw_val)
        _put_multi(query, key, PlaceholderValue(val) if FIELD_PLACEHOLDER.search(raw_val) else val)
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


def _graphql_sent_multi(flags, endpoint):
    fields, query, inputs = _sent_parts_multi(flags, endpoint)
    sent = [(d, d.get("variables")) for d in (query, *inputs) if d]
    if fields and endpoint == "graphql" and not inputs:
        sent.append((fields, {name: val for name, val in fields.items() if name not in ("query", "operationName")}))
    elif fields:
        sent.append((fields, fields.get("variables")))
    return sent


def _filled_deep(val, variables):
    """Resolve GraphQL variables inside dicts and lists, so inline review comments (`comments`, `threads`) are read too."""
    if isinstance(val, Variable):
        return variables.get(val.name, UNKNOWN)
    if isinstance(val, dict):
        return {name: _filled_deep(inner, variables) for name, inner in val.items()}
    if isinstance(val, list):
        return [_filled_deep(item, variables) for item in val]
    return val


def _checked_bodies(kind, documents):
    return [_text_value(kind, d["body"]) for d in documents if d.get("body") is not None]


def _checked_body_or_refuse(kind, documents):
    texts = _checked_bodies(kind, documents)
    if not texts:
        raise no_text(kind, "the call names no `body`")
    return texts


def _checked_review_bodies(documents):
    texts = [t for t in _checked_bodies("review", documents) if t.strip()]
    if texts:
        return texts
    events = {_text_value("review", d["event"]).upper() for d in documents if d.get("event") is not None}
    if events <= {"APPROVE"} and not any(d.get("comments") or d.get("threads") for d in documents):
        return []
    raise Unreadable("review", "no-header", "the review has no main text, and that is where the agent-written header goes")


def _review_inline_texts(documents):
    """Every `body` inside `comments` and `threads` of a REST or GraphQL review (lists, single-object coercion, or FileValue JSON)."""
    texts = []
    for doc in documents:
        if not isinstance(doc, dict):
            continue
        for key in ("comments", "threads"):
            items = doc.get(key)
            if isinstance(items, FileValue):
                try:
                    items = json.loads(file_text("review", items.path))
                except ValueError:
                    raise no_text("review", "its review comments file is not valid JSON")
            if isinstance(items, PlaceholderValue):
                _text_value("review", items)
            if items is UNKNOWN:
                raise no_text("review", "its review comments are not shown as plain text")
            if isinstance(items, dict):
                items = [items] if "body" in items else list(items.values())
            if not isinstance(items, list):
                continue
            for item in items:
                if item is UNKNOWN:
                    raise no_text("review", "its review comment is not shown as plain text")
                if isinstance(item, dict) and item.get("body") is not None:
                    val = item["body"]
                    if val is UNKNOWN or isinstance(val, (dict, list)):
                        raise no_text("review", "its review comment text is not shown as plain text")
                    text = _text_value("review", val)
                    if text:
                        texts.append(text)
    return texts


def _parse_discussion_comment(args):
    """(flags, positionals) if args is a `gh discussion comment` command (mirroring Cobra's stripFlags command lookup, then parsing all flags), else None. Returns (None, None) when `discussion comment` has unreadable flags."""
    if not args:
        return None
    # Cobra's stripFlags resolves the command path before knowing subcommand flags:
    # --flag without '=' (except root --help/--version or discussion --help) and 2-char -x skip the next word.
    i, found = 0, []
    while i < len(args) and len(found) < 2:
        a = args[i]
        if a == "--":
            break
        if a.startswith("--"):
            name, eq, _ = a[2:].partition("=")
            bools = ("help", "version") if not found else ("help",)
            i += 1 if (eq or name in bools) else 2
        elif a.startswith("-"):
            i += 2 if len(a) == 2 else 1
        elif a:
            if (not found and a != "discussion") or (len(found) == 1 and a != "comment"):
                return None
            found.append(i)
            i += 1
        else:
            i += 1
    if len(found) < 2:
        return None
    rest = [a for k, a in enumerate(args) if k not in found]
    flags, positionals, i = [], [], 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            positionals += rest[i + 1:]
            break
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            if name not in _DISCUSSION_FLAGS:
                return None, None
            if _DISCUSSION_FLAGS[name] and not eq:
                if i + 1 >= len(rest):
                    return None, None
                i += 1
                flags.append((name, rest[i]))
            else:
                flags.append((name, val if eq else None))
        elif a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                if a[j] == "h":
                    return [("help", None)], positionals      # pflag's unregistered -h returns ErrHelp at once, before later flags
                if a[j] not in _DISCUSSION_SHORTS:
                    return None, None
                name = _DISCUSSION_SHORTS[a[j]]
                if _DISCUSSION_FLAGS[name]:
                    tail = a[j + 1:]
                    if tail:
                        flags.append((name, tail[1:] if tail.startswith("=") else tail))
                    elif i + 1 < len(rest):
                        i += 1
                        flags.append((name, rest[i]))
                    else:
                        return None, None
                    break
                if a[j + 1:j + 2] == "=":
                    flags.append((name, a[j + 2:]))
                    break
                flags.append((name, None))
                j += 1
        else:
            positionals.append(a)
        i += 1
    return flags, positionals


def _snapshot_file(path, state, call):
    """Copy a regular file into the call's private snapshot directory so gh posts the exact checked bytes. Registers _checked_dir on creation so cleanup runs even on failure."""
    if path == "-" or re.match(r"/dev/(?:stdin$|fd/)|/proc/[^/]+/fd/", os.path.abspath(path)):
        return path
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return path
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return path
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if state["dir"] is None:
        state["dir"] = tempfile.mkdtemp(prefix="gh-checked-")
        call._checked_dir = state["dir"]
    dest = os.path.join(state["dir"], "f%d" % state["n"])
    state["n"] += 1
    out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(out, view[written:])
    finally:
        os.close(out)
    return dest


def _snapshot_call(call):
    """Snapshot every regular file argument (`--body-file`, `--input`, `-F key=@path`) before any check reads it, rewriting call.args and call.parsed to point at the private copy."""
    if not hasattr(call, "args"):
        return
    disc = _parse_discussion_comment(call.args) if call.parsed is None and call.klass == "unrecognised" else None
    if disc is not None:
        dflags, _ = disc
        if dflags is None or switched_on(dflags, "help") or switched_on(dflags, "delete") or not any(n == "body-file" for n, _ in dflags):
            return
        api = False
        flags, positionals = dflags, None
    else:
        if call.parsed is None:
            return
        flags, positionals = call.parsed
        if any(name == "help" for name, _ in flags):
            return
        api = call.klass == "api" or call.klass.startswith("api ")
        if api:
            endpoint = positionals[0] if positionals else ""
            path = rest_path(endpoint)
            method = call.klass.split(" ")[1] if " " in call.klass else ""
            is_gql = path.lower() in ("graphql", "api/graphql")
            is_rest = method not in ("GET", "HEAD", "DELETE") and (any(f.fullmatch(path) for f, _ in REST) or any(f.fullmatch(path) for f in EXTRA_REST))
            if not (is_gql or is_rest) or not any(n in ("input", "field") for n, _ in flags):
                return
        elif call.klass in ("pr comment", "issue comment", "pr review"):
            if switched_on(flags, "delete-last") or not any(n == "body-file" for n, _ in flags):
                return
        else:
            return

    val_flags = _API_VALUE_FLAGS if api else _CLI_VALUE_FLAGS
    val_shorts = _API_VALUE_SHORTS if api else _CLI_VALUE_SHORTS
    state = {"dir": None, "n": 0}
    replaced = []      # [(flag_name, new_value)] in order, matching call.parsed flags

    def snap_value(name, raw):
        if api and name == "field":
            k, eq, v = raw.partition("=")
            if eq and v.startswith("@"):
                new_val = "%s=@%s" % (k, _snapshot_file(v[1:], state, call))
                replaced.append((name, new_val))
                return new_val
            replaced.append((name, raw))
            return raw
        if (api and name == "input") or (not api and name == "body-file"):
            new_val = _snapshot_file(raw, state, call)
            replaced.append((name, new_val))
            return new_val
        return raw

    new_args = list(call.args)
    i = 0
    while i < len(new_args):
        a = new_args[i]
        if a == "--":
            break
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            if name in val_flags:
                if eq:
                    new_val = snap_value(name, val)
                    if new_val != val:
                        new_args[i] = "--%s=%s" % (name, new_val)
                elif i + 1 < len(new_args):
                    new_val = snap_value(name, new_args[i + 1])
                    if new_val != new_args[i + 1]:
                        new_args[i + 1] = new_val
                    i += 1
        elif a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                ch = a[j]
                if ch in val_shorts:
                    name = val_shorts[ch]
                    rest = a[j + 1:]
                    if rest:
                        has_eq = rest.startswith("=")
                        raw = rest[1:] if has_eq else rest
                        new_val = snap_value(name, raw)
                        if new_val != raw:
                            new_args[i] = a[:j + 1] + ("=" if has_eq else "") + new_val
                    elif i + 1 < len(new_args):
                        new_val = snap_value(name, new_args[i + 1])
                        if new_val != new_args[i + 1]:
                            new_args[i + 1] = new_val
                        i += 1
                    break
                if a[j + 1:j + 2] == "=":
                    break
                j += 1
        i += 1

    if state["dir"] is not None:
        call.args = new_args
        if call.parsed is not None:
            it = iter(replaced)
            target_names = ("input", "field") if api else ("body-file",)
            new_flags = [(n, next(it)[1]) if n in target_names and v is not None else (n, v) for n, v in flags]
            call.parsed = (new_flags, positionals)


def _api_host_args(flags):
    hosts = gh_policy.values(flags, "hostname")
    return ["--hostname", hosts[-1]] if hosts else []


def _endpoint_host(endpoint, flags, environ):
    m = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://(?:[^@/\s]+@)?([^/?#:]+)", endpoint)
    if m:
        host = m.group(1).lower()
        return "github.com" if host == "api.github.com" else host
    hosts = gh_policy.values(flags, "hostname")
    if hosts:
        return hosts[-1].lower()
    return (environ.get("GH_HOST") or "github.com").lower()


def _same_host(host, environ):
    expected = (environ.get("GH_HOST") or "github.com").lower()
    return host.lower() in (expected, "api." + expected)


def _rest_repo(call, path, endpoint, flags, environ):
    """OWNER/REPO for a REST comment or review endpoint, UNKNOWN_REPO for another host, or None when gh cannot say."""
    m = re.match(r"repos/([^/]+)/([^/]+)/", path, re.I)
    if m:
        owner, repo = m.group(1), m.group(2)
        if not _same_host(_endpoint_host(endpoint, flags, environ), environ):
            return UNKNOWN_REPO
        if owner.lower() in PLACEHOLDERS or repo.lower() in PLACEHOLDERS:
            doc, _ = gh_policy.read_json(call, "api", *_api_host_args(flags), "repos/%s/%s" % (owner, repo))
            full = str((doc if isinstance(doc, dict) else {}).get("full_name") or "")
            return full if re.fullmatch(r"[^/\s]+/[^/\s]+", full) else None
        return "%s/%s" % (owner, repo)
    m = re.match(r"repositories/(\d+)/", path, re.I)
    if m:
        if not _same_host(_endpoint_host(endpoint, flags, environ), environ):
            return UNKNOWN_REPO
        doc, _ = gh_policy.read_json(call, "api", *_api_host_args(flags), "repositories/" + m.group(1))
        full = str((doc if isinstance(doc, dict) else {}).get("full_name") or "")
        return full if re.fullmatch(r"[^/\s]+/[^/\s]+", full) else None
    return None


def _node_repo(doc):
    """OWNER/REPO from a `node(id: $id)` GraphQL answer (including DiscussionComment.discussion.repository), or UNKNOWN_REPO when it cannot be read."""
    data = (doc if isinstance(doc, dict) else {}).get("data")
    node = data.get("node") if isinstance(data, dict) else None
    if not isinstance(node, dict):
        return UNKNOWN_REPO
    repo = node.get("repository")
    if not isinstance(repo, dict):
        disc = node.get("discussion")
        repo = disc.get("repository") if isinstance(disc, dict) else None
    full = str((repo if isinstance(repo, dict) else {}).get("nameWithOwner") or "")
    return full if re.fullmatch(r"[^/\s]+/[^/\s]+", full) else UNKNOWN_REPO


def _checked_mutation_texts(kind, sent):
    unseen = "its text is not in the query or its variables as plain text"
    if not isinstance(sent, dict) or sent.get("body") is UNKNOWN or any(isinstance(sent.get("body"), t) for t in (dict, list)):
        raise no_text(kind, unseen)
    if kind == "review":
        if UNKNOWN in [sent.get(name) for name in ("event", "comments", "threads")]:
            raise no_text(kind, unseen)
        return _checked_review_bodies([sent]) + _review_inline_texts([sent])
    return _checked_body_or_refuse(kind, [sent])


def _graphql_groups(call, flags, endpoint, environ, extra_only=False):
    """[(repo, [texts])] for every comment, review or discussion mutation in a GraphQL call. An unreadable node or foreign host falls back to UNKNOWN_REPO (checked as public)."""
    sent = _graphql_sent_multi(flags, endpoint)
    if not sent:
        return []
    raw_queries = [document["query"] for document, _ in sent if document.get("query") is not None]
    texts = [q.raw if isinstance(q, PlaceholderValue) else as_text("api", q) for q in raw_queries]
    if not texts or not any(re.search(r"\bmutation\b", t) for t in texts):
        return []
    if len(sent) > 1:
        raise no_call("the GraphQL operation cannot be told: the call gives it in more than one place")
    variables = sent[0][1] if isinstance(sent[0][1], dict) else {}
    try:
        reader = Reader(texts[0])
        fields = reader.mutation_fields()
    except ValueError:
        raise no_call("the GraphQL operation cannot be told from its query text")
    if _selected_query_only(sent[0][0], reader):
        return []
    allowed = EXTRA_MUTATIONS if extra_only else (set(MUTATIONS) | EXTRA_MUTATIONS)
    if isinstance(raw_queries[0], PlaceholderValue) and any(name in allowed for name, _ in fields):
        _text_value("api", raw_queries[0])
    host_args = _api_host_args(flags)
    same = _same_host(_endpoint_host(endpoint, flags, environ), environ)
    cache, by_repo = {}, {}
    for name, arguments in fields:
        if name not in allowed:
            continue
        kind = MUTATIONS.get(name, "either-comment")
        inp = _filled_deep(arguments, variables).get("input", UNKNOWN)
        mut_texts = _checked_mutation_texts(kind, inp)
        if not mut_texts:
            continue
        node_id = next((inp[k] for k in NODE_ID_FIELDS if isinstance(inp, dict) and isinstance(inp.get(k), str) and inp[k]), None)
        if same and node_id:
            if node_id not in cache:
                doc, _ = gh_policy.read_json(call, "api", *host_args, "graphql", "-f", "query=" + NODE_REPO_QUERY, "-f", "id=" + node_id)
                cache[node_id] = _node_repo(doc)
            repo = cache[node_id]
        else:
            repo = UNKNOWN_REPO
        by_repo.setdefault(repo, []).extend(mut_texts)
    return list(by_repo.items())


def _discussion_repo(call, flags, positionals, environ):
    """OWNER/REPO for `gh discussion comment`, UNKNOWN_REPO for another host/unresolved node, or None when gh cannot say."""
    target = positionals[0] if positionals else ""
    url = re.match(r"https?://([^/\s]+)/([^/\s]+/[^/\s]+)/discussions/", target)
    if url:
        return url[2] if _same_host(url[1], environ) else UNKNOWN_REPO
    if target and not target.isdigit():
        doc, _ = gh_policy.read_json(call, "api", "graphql", "-f", "query=" + NODE_REPO_QUERY, "-f", "id=" + target)
        return _node_repo(doc)
    repos = gh_policy.values(flags, "repo")
    if repos:
        val = repos[-1].strip()
        m = re.match(r"^(?:https?://)?([^/\s]+)/([^/\s]+/[^/\s]+?)(?:\.git)?/?$", val)
        if m:
            return m[2] if _same_host(m[1], environ) else UNKNOWN_REPO
        if re.fullmatch(r"[^/\s]+/[^/\s]+", val):
            return val
        return None
    doc, _ = gh_policy.read_json(call, "api", "repos/{owner}/{repo}")
    full = str((doc if isinstance(doc, dict) else {}).get("full_name") or "")
    return full if re.fullmatch(r"[^/\s]+/[^/\s]+", full) else None


def _run_public_text_check(repo, texts, environ):
    """(reason, message, pass_reason) from public-text-check on texts for repo. Forwards warnings (missing terms, PUBLIC_TEXT_SKIP) to stderr on pass."""
    try:      # an error that left this function would let the text out unread, so a full disk or a text that cannot be written refuses it too
        with tempfile.NamedTemporaryFile("w", prefix="gh-note-", encoding="utf-8") as f:
            f.write("\n".join(texts))
            f.flush()
            done = subprocess.run(["public-text-check", "--repo", repo, "--caller", "gh-wrapper", "--file", "comment=" + f.name], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, errors="replace", timeout=2 * gh_policy.READ_TIMEOUT, env=dict(environ))
        if done.returncode == 0:
            if done.stderr:
                sys.stderr.write(done.stderr)
            pass_reason = "skipped" if "PUBLIC_TEXT_SKIP" in done.stderr else ("missing-terms" if "private-terms file" in done.stderr else "read")
            return None, None, pass_reason
        return "private-words", done.stderr.strip() or "public-text-check gave no reason", None
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return "check-not-run", "public-text-check did not run (%s)" % type(e).__name__, None


def _extra_private_words(call, environ):
    """True when an uncovered call (`gh discussion comment`, or `gh api` commit/discussion comment) should be checked for private words."""
    if call.parsed is None:
        return call.klass == "unrecognised" and hasattr(call, "args") and _parse_discussion_comment(call.args) is not None
    if not call.klass.startswith("api "):
        return False
    flags, positionals = call.parsed
    if any(name == "help" for name, _ in flags):
        return False
    endpoint = positionals[0] if positionals else ""
    path = rest_path(endpoint)
    if path.lower() in ("graphql", "api/graphql"):
        return True
    method = call.klass.split(" ")[1]
    return method not in ("GET", "HEAD", "DELETE") and any(form.fullmatch(path) for form in EXTRA_REST)


def private_words(call, rule, environ, extra_only=False):
    """Every comment, reply, review, edit, commit comment, discussion comment or closing/reopening note an agent sends is read by public-text-check first, as its other public texts are; text that check does not pass is refused.
    gh itself says which repository the call goes to, so --repo, GH_REPO, a URL and the checkout count as they do for the post. The check lets a private repository be. Unlike the header check, this one asks GitHub."""
    api = call.klass.startswith("api")
    disc = _parse_discussion_comment(call.args) if extra_only and call.parsed is None and hasattr(call, "args") else None
    is_note = COMMANDS.get(call.klass, ("",))[0] == "note"
    what = "note" if is_note else "text"
    cmd_name = "discussion comment" if disc is not None else ("api" if api else call.klass)
    log_klass = "discussion comment" if disc is not None else call.klass
    reason = said = None
    pass_reason = "read"
    try:
        if disc is not None:
            dflags, dpos = disc
            if dflags is None:
                raise Unreadable("discussion", "unreadable-call", "its flags cannot be read before gh runs")
            if switched_on(dflags, "help") or switched_on(dflags, "delete"):
                return
            texts = [val if name == "body" else file_text("discussion", val) for name, val in dflags if name in ("body", "body-file")]
            if not texts or not texts[-1].strip():
                raise no_text("discussion", "it has no text, or gh would ask for one")
            repo = _discussion_repo(call, dflags, dpos, environ)
            groups = [(repo, texts)] if repo else None
        elif api:
            flags, positionals = call.parsed
            endpoint = positionals[0] if positionals else ""
            path = rest_path(endpoint)
            if path.lower() in ("graphql", "api/graphql"):
                groups = _graphql_groups(call, flags, endpoint, environ, extra_only=extra_only)
                if extra_only and not groups:
                    return
            else:
                fields, query, inputs = _sent_parts_multi(flags, endpoint)
                docs = [d for d in (fields, query, *inputs) if d]
                kind = next((k for form, k in REST if form.fullmatch(path)), None)
                if kind == "review":
                    texts = _checked_review_bodies(docs) + _review_inline_texts(docs)
                else:
                    texts = _checked_body_or_refuse(kind or "either-comment", docs)
                repo = _rest_repo(call, path, endpoint, flags, environ)
                groups = [(repo, texts)] if repo else None
        else:
            group = call.klass.split(" ")[0]
            flags, positionals = call.parsed      # the first positional is the verb itself
            texts = [text for _, text in posts(call)]
            doc, _ = gh_policy.read_json(call, group, "view", *positionals[1:2], *gh_policy.repo_args(flags), "--json", "url")
            named = re.match(r"https?://([^/\s]+)/([^/\s]+/[^/\s]+)/", str((doc if isinstance(doc, dict) else {}).get("url")))
            if not named:
                groups = None
            else:
                repo = named[2] if _same_host(named[1], environ) else UNKNOWN_REPO
                groups = [(repo, texts)]
        if groups is None:
            reason, said = "repository-unknown", "gh does not say which repository it goes to"
        else:
            for repo, texts in groups:
                reason, said, pr = _run_public_text_check(repo, texts, environ)
                if reason:
                    break
                if pr != "read":
                    pass_reason = pr
    except Unreadable as e:
        reason, said = e.reason, e.sentence
    except Exception as e:
        reason, said = "check-error", "private-words check failed (%s)" % type(e).__name__
    gh_policy.log(rule, "refused" if reason else "allowed", log_klass, environ=environ, reason=reason or pass_reason)
    if reason:
        raise Stop(gh_policy.REFUSED, "gh-wrapper: refused `gh %s`: its %s was not passed as free of private details, and it would be public.\n%s" % (cmd_name, what, said))


# --- private-words: personal only (end) ---
def before(call, rule, environ=os.environ):
    marker = gh_policy.marked(environ)
# --- private-words: personal only (begin) ---
    if marker:
        try:
            _snapshot_call(call)
        except OSError as e:
            gh_policy.log("private-words", "refused", call.klass, environ=environ, reason="check-not-run")
            raise Stop(gh_policy.REFUSED, "gh-wrapper: refused `gh %s`: its text was not passed as free of private details, and it would be public.\npublic-text-check did not run (%s)" % (
                "api" if call.klass.startswith("api") else call.klass, type(e).__name__))
# --- private-words: personal only (end) ---
    ruling = judge(call, marker)
    if ruling is None:
# --- private-words: personal only (begin) ---
        if marker and _extra_private_words(call, environ):
            private_words(call, "private-words", environ, extra_only=True)
# --- private-words: personal only (end) ---
        return
    gh_policy.log(rule, ruling.outcome, call.klass, environ=environ, reason=ruling.reason)
    if ruling.outcome == "refused":
        api = call.klass.startswith("api")
        raise Stop(gh_policy.REFUSED, "gh-wrapper: refused `gh %s`: %s. %s" % ("api" if api else call.klass, ruling.sentence, advice(ruling.kind, api)))
# --- private-words: personal only (begin) ---
    if marker:
        private_words(call, "private-words", environ)
# --- private-words: personal only (end) ---

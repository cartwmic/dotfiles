"""plane_sync_github: the GitHub adapter of plane-sync. Read only (grant #30 item 1): it never writes to GitHub.

Two functions may start `gh`, and only these: gh_get (argv `api <path>`, a GET) and gh_graphql (argv `api graphql -f query=<q>`, a query that is not a
write). Nothing else here spawns a process; tests/plane-sync/test_read_only.py walks the code to prove it. `gh` is the wrapper at ~/.local/share/gh-wrapper/bin/gh
(PLANE_SYNC_GH_BIN names another); its budget layer refuses reads below 600 remaining with exit 75, which this adapter reports as an incomplete fetch.

Scope (one function, github_scope, used by sync and check): the viewer's owned, unarchived, non-fork repositories and their OPEN issues, plus Projects v2 draft items.
GraphQL page sizes are pinned inside GitHub's 500,000-node cap: repositories 50, issues 100, labels 50 (100/100/100 fails with MAX_NODE_LIMIT_EXCEEDED).
Every connection is paged: repositories by cursor; issues past 100 in a repo by a per-repo query; labels past 50 by a node query. A cursor is put into the query text
itself, so the argv stays exactly `api graphql -f query=<q>`.
"""
import json
import os
import re
import subprocess

from plane_sync_engine import Incomplete, Resolution, Scope
from plane_sync_model import DONE_GROUPS, OPEN_GROUPS, normalize_github, split_github_key

# --- guard-begin ---
WRITE_WORDS = ("mutation", "subscription")


def graphql_is_read(query):
    """True only for a query document: its first token is `query` and it holds no write keyword."""
    text = query.strip().lower()
    return text.startswith("query") and not any(word in text for word in WRITE_WORDS)
# --- guard-end ---

SAFE_PATH = re.compile(r"^[A-Za-z0-9_.\-/%]+(\?[A-Za-z0-9_.=&%\-]*)?$")
REPO_PAGE, ISSUE_PAGE, LABEL_PAGE = 50, 100, 50
LOOKUP_ERRORS = (404, 410)

ISSUE_FIELDS = "id number title body state stateReason url createdAt updatedAt labels(first: %d) { pageInfo { hasNextPage endCursor } nodes { name } }" % LABEL_PAGE
ISSUES = "issues(states: OPEN, first: %d%%s) { pageInfo { hasNextPage endCursor } nodes { %s } }" % (ISSUE_PAGE, ISSUE_FIELDS)
Q_REPOS = ("query { viewer { repositories(ownerAffiliations: OWNER, isArchived: false, isFork: false, first: %d%%s) { pageInfo { hasNextPage endCursor } "
           "nodes { nameWithOwner %s } } } }") % (REPO_PAGE, ISSUES)
Q_REPO_ISSUES = 'query { repository(owner: %s, name: %s) { ' + ISSUES + ' } }'
Q_LABELS = "query { node(id: %s) { ... on Issue { labels(first: 100%s) { pageInfo { hasNextPage endCursor } nodes { name } } } } }"
DRAFT_ITEM = ("id isArchived type content { __typename ... on DraftIssue { title body createdAt updatedAt } "
              "... on Issue { number url repository { nameWithOwner } } }")
Q_PROJECTS = ("query { viewer { projectsV2(first: 20%s) { pageInfo { hasNextPage endCursor } nodes { id title url closed "
              "items(first: 100) { pageInfo { hasNextPage endCursor } nodes { " + DRAFT_ITEM + " } } } } } }")
Q_PROJECT_ITEMS = "query { node(id: %s) { ... on ProjectV2 { items(first: 100%s) { pageInfo { hasNextPage endCursor } nodes { " + DRAFT_ITEM + " } } } } }"
Q_NODE = "query { node(id: %s) { id } }"


class GhError(Exception):
    """`gh` failed. `status` is the HTTP status gh reported (404 for a missing item), `error_class` a label safe to log."""

    def __init__(self, error_class, status=None):
        super().__init__(error_class)
        self.error_class = error_class
        self.status = status


def gh_bin():
    return os.environ.get("PLANE_SYNC_GH_BIN", "gh")


def _run(argv):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        raise GhError("gh-unavailable")
    if done.returncode == 75:
        raise GhError("gh-budget")
    if done.returncode != 0:
        found = re.search(r"HTTP (\d{3})", done.stderr or "")
        raise GhError("gh-error", int(found.group(1)) if found else None)
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise GhError("gh-bad-json")


def gh_get(path):
    """GET one REST path through `gh api`. Refuses anything that could add a flag, a method, a body or the graphql endpoint."""
    if not SAFE_PATH.match(path) or path.startswith(("-", "graphql")):
        raise GhError("gh-bad-path")
    return _run([gh_bin(), "api", path])


def gh_graphql(query):
    """POST one GraphQL query through `gh api graphql -f query=...` (the wrapper counts it as a read). A document that is not a plain query is refused."""
    if not graphql_is_read(query):
        raise GhError("gh-not-a-read")
    data = _run([gh_bin(), "api", "graphql", "-f", "query=" + query])
    if isinstance(data, dict) and data.get("errors"):
        kinds = {str(e.get("type")) for e in data["errors"] if isinstance(e, dict)}
        raise GhError("gh-scope" if "INSUFFICIENT_SCOPES" in kinds else "gh-graphql-error")
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        raise GhError("gh-graphql-error")
    return data["data"]


def after(cursor):
    return ", after: %s" % json.dumps(cursor) if cursor else ""


def graphql(query):
    try:
        return gh_graphql(query)
    except GhError as exc:
        raise Incomplete(exc.error_class)


def collect_issues(repo, block, records):
    """Adds the issues of one `issues` connection (and every page of labels past the first) to records. Returns the connection's pageInfo."""
    for node in block.get("nodes") or []:
        labels = node.get("labels") or {}
        info = labels.get("pageInfo") or {}
        names = list(labels.get("nodes") or [])
        cursor = info.get("endCursor")
        while info.get("hasNextPage"):
            more = graphql(Q_LABELS % (json.dumps(node["id"]), after(cursor)))["node"]["labels"]
            names += more["nodes"]
            info = more["pageInfo"]
            cursor = info.get("endCursor")
        node = dict(node, labels=names)
        rec = normalize_github(node, "graphql", repo=repo)
        records[("github", rec["key"])] = rec
    return block.get("pageInfo") or {}


def draft_record(project, node):
    """A draft item as a record, an archived draft as a closed one (label project-archived); None for an item that is not a draft."""
    content = node.get("content") or {}
    if content.get("__typename") != "DraftIssue":
        return None
    archived = bool(node.get("isArchived"))
    return {"source": "github-project-draft", "key": "%s:%s" % (project["id"], node["id"]), "title": content.get("title") or "", "body": content.get("body") or "",
            "url": project.get("url"), "created_at": content.get("createdAt"), "updated_at": content.get("updatedAt"),
            "state": "closed" if archived else "open", "close_reason": "completed" if archived else "none", "labels": [], "due": None,
            "list": project.get("title"), "extra_labels": ["project-archived"] if archived else []}


def collect_projects(records, converted, skipped):
    cursor = None
    while True:
        try:
            data = gh_graphql(Q_PROJECTS % after(cursor))
        except GhError as exc:
            if exc.error_class == "gh-scope":
                skipped.append("github-drafts:no-scope")
                return
            raise Incomplete(exc.error_class)
        block = data["viewer"]["projectsV2"]
        for project in block.get("nodes") or []:
            items, info = project["items"], project["items"].get("pageInfo") or {}
            nodes = list(items.get("nodes") or [])
            while info.get("hasNextPage"):
                page = graphql(Q_PROJECT_ITEMS % (json.dumps(project["id"]), after(info.get("endCursor"))))["node"]["items"]
                nodes += page["nodes"]
                info = page["pageInfo"]
            for node in nodes:
                content = node.get("content") or {}
                if content.get("__typename") == "Issue":
                    repo = (content.get("repository") or {}).get("nameWithOwner")
                    if repo:
                        converted["%s:%s" % (project["id"], node["id"])] = ("%s#%d" % (repo, content["number"]), content.get("url"))
                    continue
                rec = draft_record(project, node)
                if rec:
                    records[("github-project-draft", rec["key"])] = rec
        if not (block.get("pageInfo") or {}).get("hasNextPage"):
            return
        cursor = block["pageInfo"].get("endCursor")


def github_scope(with_drafts=True):
    """The complete open set. Raises Incomplete on any short or failed page: nothing is then closed or vanished."""
    records, repos, converted, skipped = {}, set(), {}, []
    cursor = None
    while True:
        block = graphql(Q_REPOS % (after(cursor), ""))["viewer"]["repositories"]
        for repo in block.get("nodes") or []:
            name = repo["nameWithOwner"]
            repos.add(name)
            info = collect_issues(name, repo["issues"], records)
            owner, _, short = name.partition("/")
            while info.get("hasNextPage"):
                page = graphql(Q_REPO_ISSUES % (json.dumps(owner), json.dumps(short), after(info.get("endCursor"))))["repository"]["issues"]
                info = collect_issues(name, page, records)
        if not (block.get("pageInfo") or {}).get("hasNextPage"):
            break
        cursor = block["pageInfo"].get("endCursor")
    if with_drafts:
        collect_projects(records, converted, skipped)
    scope = Scope(records, repos, skipped)
    scope.converted = converted
    return scope


class GitHub:
    """The adapter the engine drives: fetch, needs_resolution, resolve."""
    name = "github"
    project_ident = "GH"
    sources = ("github", "github-project-draft")

    def __init__(self):
        self.lookups = 0
        self.repo_cache = {}

    def fetch(self):
        return github_scope()

    # -- which Plane items need a lookup ------------------------------------------------------------------------------------------------------------------

    @staticmethod
    def in_scope(scope, repo):
        return repo.lower() in {r.lower() for r in scope.in_scope_repos}

    def needs_resolution(self, key, group, scope):
        source, ident = key
        if source == "github-project-draft":
            return group in OPEN_GROUPS
        if group in OPEN_GROUPS:
            return True
        return group in DONE_GROUPS and not self.in_scope(scope, split_github_key(ident)[0])

    # -- lookups (read only) ------------------------------------------------------------------------------------------------------------------------------

    def get(self, path):
        self.lookups += 1
        try:
            return gh_get(path)
        except GhError as exc:
            if exc.status in LOOKUP_ERRORS:
                return None
            raise Incomplete(exc.error_class)

    def repo_info(self, repo):
        if repo not in self.repo_cache:
            self.repo_cache[repo] = self.get("repos/%s" % repo)
        return self.repo_cache[repo]

    def lookup_issue(self, repo, number, item, old, scope, taken):
        raw = self.get("repos/%s/issues/%d" % (repo, number))
        if raw is None:
            yield Resolution("vanished", item)
            return
        if "pull_request" in raw:
            return
        current = str(raw.get("repository_url", "")).split("/repos/")[-1] or repo
        new = ("github", "%s#%d" % (current, raw["number"]))
        rec = normalize_github(raw, "rest", repo=current)
        if rec["state"] == "closed":
            if new != old and not taken(new):
                yield Resolution("rekey", item, None, new)
            yield Resolution("closed", item, rec)
        elif not self.in_scope(scope, current):
            yield Resolution("out_of_scope", item)
        elif new != old:
            yield Resolution("collision" if taken(new) else "rekey", item, rec, new)
        else:
            yield Resolution("present", item, rec)

    def resolve(self, candidates, scope, taken):
        """candidates: (plane item, is_open) pairs. Yields Resolutions one at a time; the engine updates its effective index between them."""
        by_repo = {}
        for item, is_open in candidates:
            if item.get("external_source") == "github-project-draft":
                yield from self.resolve_draft(item, scope, taken)
            else:
                repo, number = split_github_key(item["external_id"])
                by_repo.setdefault(repo, []).append((item, number, is_open))
        for repo in sorted(by_repo):
            info = self.repo_info(repo)
            for item, number, is_open in by_repo[repo]:
                yield from self.resolve_one(item, is_open, repo, number, info, scope, taken)

    def resolve_one(self, item, is_open, repo, number, info, scope, taken):
        old = ("github", item["external_id"])
        if info is None:   # the repository answers 404: its open items vanished (nothing is read for a Done one)
            if is_open:
                yield Resolution("vanished", item)
            return
        full = info.get("full_name") or repo
        if full.lower() != repo.lower():   # renamed or transferred repository: same numbers, new name
            new = ("github", "%s#%d" % (full, number))
            if is_open and not self.in_scope(scope, full):   # moved out of the scope: flag it where it is, never re-key into a repository nobody lists
                yield Resolution("out_of_scope", item)
                return
            if taken(new):
                if is_open:
                    yield Resolution("collision", item, None, new)
                return
            yield Resolution("rekey", item, None, new)
            old, repo = new, full
            if is_open and new in scope.records:   # the open list already holds it under the new name: the re-key is all it needs, no per-issue call
                return
        if not is_open:   # a Done or Cancelled item is re-keyed at most, never reopened or flagged
            return
        if info.get("archived") or info.get("fork"):
            yield Resolution("out_of_scope", item)
            return
        yield from self.lookup_issue(repo, number, item, old, scope, taken)

    def resolve_draft(self, item, scope, taken):
        key = item["external_id"]
        if key in getattr(scope, "converted", {}):
            new_key, url = scope.converted[key]
            new = ("github", new_key)
            yield Resolution("converted" if taken(new) else "rekey", item, None, new, url)
            return
        self.lookups += 1
        try:
            data = graphql(Q_NODE % json.dumps(key.split(":", 1)[-1]))
        except Incomplete:
            raise
        if data.get("node") is None:
            yield Resolution("vanished", item)
        else:
            yield Resolution("out_of_scope", item)


def probe(gh_scope=None):
    """Read-only capability report: the scope's size, and a per-repo comparison of its open issues with a plain REST listing (PRs filtered out)."""
    scope = gh_scope or github_scope()
    per_repo = {}
    for (source, key) in scope.records:
        if source == "github":
            per_repo[split_github_key(key)[0]] = per_repo.get(split_github_key(key)[0], 0) + 1
    mismatches = []
    for repo in sorted(scope.in_scope_repos):
        listed, page = 0, 1
        while page <= 20:
            rows = gh_get("repos/%s/issues?state=open&per_page=100&page=%d" % (repo, page))
            listed += sum(1 for row in rows if "pull_request" not in row)
            if len(rows) < 100:
                break
            page += 1
        if listed != per_repo.get(repo, 0):
            mismatches.append((repo, per_repo.get(repo, 0), listed))
    return {"repos": len(scope.in_scope_repos), "open_issues": sum(per_repo.values()), "drafts": sum(1 for s, _ in scope.records if s == "github-project-draft"),
            "max_issues_in_one_repo": max(per_repo.values(), default=0), "mismatches": mismatches, "skipped": scope.skipped}

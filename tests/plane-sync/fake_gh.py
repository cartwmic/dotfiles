"""A fake `gh` for the plane-sync tests. Reads the JSON world named by FAKE_GH_WORLD, appends every argv to FAKE_GH_LOG, and answers the calls plane-sync makes:
`gh api graphql -f query=<q>` (repositories, per-repo issues, labels, Projects v2, node lookups) and `gh api <path>` (repos/o/r, repos/o/r/issues/N, repos/o/r/issues?state=open).
It pages exactly the way GitHub does with the page sizes plane-sync asks for (`first: N`), so the paging code is exercised for real."""
import json
import os
import re
import sys


def out(data):
    print(json.dumps(data))
    sys.exit(0)


def fail(status, code=1):
    print("gh: Not Found (HTTP %d)" % status if status == 404 else "gh: error (HTTP %d)" % status, file=sys.stderr)
    sys.exit(code)


def page(items, query, cursor_re=r'after: "(\d+)"'):
    first = int(re.search(r"first: (\d+)", query).group(1))
    found = re.search(cursor_re, query)
    start = int(found.group(1)) if found else 0
    chunk = items[start:start + first]
    more = start + first < len(items)
    return chunk, {"hasNextPage": more, "endCursor": str(start + first)}


def issue_node(i, label_cursor=None):
    labels = i.get("labels", [])
    return dict(i, labels={"pageInfo": {"hasNextPage": len(labels) > 50, "endCursor": "50"}, "nodes": [{"name": n} for n in labels[:50]]})


def issues_block(issues, query):
    open_issues = [i for i in issues if i["state"] == "OPEN"]
    chunk, info = page(open_issues, query.split("issues(")[1])
    return {"pageInfo": info, "nodes": [issue_node(i) for i in chunk]}


def graphql(world, query):
    if "projectsV2" in query and "viewer" in query:
        if world.get("projects_scope_error"):
            print(json.dumps({"errors": [{"type": "INSUFFICIENT_SCOPES", "message": "needs read:project"}]}))
            sys.exit(0)
        projects = world.get("projects", [])
        chunk, info = page(projects, query.split("projectsV2(")[1])
        nodes = []
        for p in chunk:
            nodes.append({"id": p["id"], "title": p["title"], "url": p["url"], "closed": False,
                          "items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": p["items"]}})
        out({"data": {"viewer": {"projectsV2": {"pageInfo": info, "nodes": nodes}}}})
    if "ProjectV2" in query:
        out({"data": {"node": None}})
    if "... on Issue" in query and "labels(first: 100" in query:
        node_id = json.loads(re.search(r"node\(id: (\"[^\"]*\")", query).group(1))
        for repo in world["repos"]:
            for i in repo["issues"]:
                if i["id"] == node_id:
                    chunk, info = page(i["labels"], query.split("labels(")[1])
                    out({"data": {"node": {"labels": {"pageInfo": info, "nodes": [{"name": n} for n in chunk]}}}})
        out({"data": {"node": None}})
    if re.search(r"query \{ node\(id: \"[^\"]*\"\) \{ id \} \}", query):
        node_id = json.loads(re.search(r"node\(id: (\"[^\"]*\")", query).group(1))
        exists = world.get("node_exists", {}).get(node_id, False)
        out({"data": {"node": {"id": node_id} if exists else None}})
    if "repository(owner:" in query:
        owner = json.loads(re.search(r"owner: (\"[^\"]*\")", query).group(1))
        name = json.loads(re.search(r"name: (\"[^\"]*\")", query).group(1))
        for repo in world["repos"]:
            if repo["nameWithOwner"] == "%s/%s" % (owner, name):
                out({"data": {"repository": {"issues": issues_block(repo["issues"], query)}}})
        out({"data": {"repository": None}})
    if "repositories(" in query:
        chunk, info = page(world["repos"], query.split("repositories(")[1])
        nodes = [{"nameWithOwner": r["nameWithOwner"], "issues": issues_block(r["issues"], "issues(states: OPEN, first: 100)")} for r in chunk]
        out({"data": {"viewer": {"repositories": {"pageInfo": info, "nodes": nodes}}}})
    fail(400)


def main():
    argv = sys.argv[1:]
    log = os.environ.get("FAKE_GH_LOG")
    if log:
        with open(log, "a") as handle:
            handle.write(json.dumps(argv) + "\n")
    with open(os.environ["FAKE_GH_WORLD"]) as handle:
        world = json.load(handle)
    needle = world.get("fail")
    if needle and needle["contains"] in " ".join(argv):
        fail(needle.get("status", 500), needle.get("code", 1))
    if argv[:2] != ["api", "graphql"] and argv[:1] != ["api"]:
        fail(400)
    if argv[:2] == ["api", "graphql"]:
        if len(argv) != 4 or argv[2] != "-f" or not argv[3].startswith("query="):
            fail(400)
        graphql(world, argv[3][len("query="):])
    if len(argv) != 2:
        fail(400)
    path = argv[1]
    found = re.fullmatch(r"repos/([^/]+/[^/]+)/issues/(\d+)", path)
    if found:
        key = "%s#%s" % (found.group(1), found.group(2))
        raw = world["rest_issues"].get(key)
        if raw is None:
            fail(404)
        out(raw)
    found = re.fullmatch(r"repos/([^/]+/[^/]+)/issues\?state=open&per_page=100&page=(\d+)", path)
    if found:
        repo = next((r for r in world["repos"] if r["nameWithOwner"] == found.group(1)), None)
        issues = [i for i in (repo or {"issues": []})["issues"] if i["state"] == "OPEN"]
        start = (int(found.group(2)) - 1) * 100
        out([{"number": i["number"]} for i in issues[start:start + 100]])
    found = re.fullmatch(r"repos/([^/]+/[^/]+)", path)
    if found:
        info = world["repo_info"].get(found.group(1), "missing")
        if info == "missing":
            repo = next((r for r in world["repos"] if r["nameWithOwner"] == found.group(1)), None)
            if repo is None:
                fail(404)
            info = {"full_name": repo["nameWithOwner"], "archived": False, "fork": False}
        if info is None:
            fail(404)
        out(info)
    fail(404)


if __name__ == "__main__":
    main()

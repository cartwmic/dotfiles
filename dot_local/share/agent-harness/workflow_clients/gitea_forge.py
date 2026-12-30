#!/usr/bin/env python3
"""Internal Gitea forge helper shared by dotfiles PR, issue, check, and land tools."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

GITEA_HOST_DEFAULT = "gitea.internal.cartwmic.com"
GITEA_API_DEFAULT = "https://gitea.internal.cartwmic.com/api/v1"
KNOWN_GITEA_REPOS = frozenset({"cartwmic/budget-steward"})
WIP_PREFIX = re.compile(r"^(?:\[wip\]|wip:)\s*", re.I)

_TOKEN_CACHE = {}


class GiteaError(Exception):
    def __init__(self, message, status=None, transient=False):
        super().__init__(message)
        self.status = status
        self.transient = transient


def gitea_api(host=None):
    override = os.environ.get("GITEA_API_URL") or os.environ.get("CI_MAIN_STATUS_GITEA_API")
    if override:
        return override.rstrip("/")
    chosen = (host or os.environ.get("GITEA_HOST") or GITEA_HOST_DEFAULT).strip().lower()
    if "://" in chosen:
        return chosen.rstrip("/") + "/api/v1"
    return f"https://{chosen}/api/v1"


def gitea_host():
    explicit = (os.environ.get("GITEA_HOST") or "").strip().lower()
    if explicit:
        return urllib.parse.urlparse(explicit).netloc.lower() if "://" in explicit else explicit
    override = os.environ.get("GITEA_API_URL") or os.environ.get("CI_MAIN_STATUS_GITEA_API")
    if override:
        parsed = urllib.parse.urlparse(override)
        if parsed.netloc:
            return parsed.netloc.lower()
    return GITEA_HOST_DEFAULT


def _matches_gitea_host(host):
    target = host.lower()
    target_name = target.split(":")[0]
    expected = gitea_host()
    expected_name = expected.split(":")[0]
    if target == expected or target_name == expected_name or target_name == GITEA_HOST_DEFAULT:
        return True
    parsed = urllib.parse.urlparse(gitea_api())
    return bool(parsed.netloc and (target == parsed.netloc.lower() or target_name == (parsed.hostname or "").lower()))


def parse_remote_url(raw):
    text = (raw or "").strip()
    if not text:
        return None
    m = re.match(r"^[a-z][a-z0-9+.-]*://(?:[^@/\s]+@)?([^/\s]+)/([^/\s]+)/([^/\s#?]+)", text, re.I)
    if m:
        host, owner, name = m.group(1).lower(), m.group(2), m.group(3)
    else:
        m = re.match(r"^(?:[^@/\s]+@)?([^/:\s]+):([^/\s]+)/([^/\s#?]+)$", text)
        if m:
            host, owner, name = m.group(1).lower(), m.group(2), m.group(3)
        else:
            m = re.match(r"^([^/\s]+)/([^/\s]+)/([^/\s#?]+)$", text)
            if m and ("." in m.group(1) or ":" in m.group(1) or m.group(1).lower() == "localhost"):
                host, owner, name = m.group(1).lower(), m.group(2), m.group(3)
            else:
                return None
    name = name[:-4] if name.endswith(".git") else name
    if not owner or not name:
        return None
    return host, f"{owner}/{name}"


def origin_remote(cwd=None):
    for argv in (["git", "remote", "get-url", "origin"], ["git", "config", "--get", "remote.origin.url"]):
        try:
            done = subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode == 0:
            parsed = parse_remote_url(done.stdout.strip())
            if parsed:
                return parsed
    return None


def _is_explicit_web_host_arg(raw):
    return bool(re.match(
        r"^(?:https?://|ssh://(?:[^@/\s]+@)?[^/\s]*\.[^/\s]+/|(?:[^/@:\s]+@)?[^/@:\s]*\.[^/@:\s]+:|[^/@:\s]+(?:\.[^/@:\s]+|:\d+)/[^/\s]+/[^/\s]+$)",
        raw,
        re.I,
    ))


def resolve_repo(spec=None, cwd=None):
    raw = (spec or "").strip()
    if raw:
        with_host = parse_remote_url(raw)
        if with_host:
            host, slug = with_host
            if _matches_gitea_host(host):
                api_host = gitea_host()
                return {"forge": "gitea", "host": api_host, "slug": slug, "repo_arg": f"{api_host}/{slug}"}
            if host.split(":")[0] == "github.com":
                return {"forge": "github", "host": "github.com", "slug": slug, "repo_arg": slug}
            if _is_explicit_web_host_arg(raw):
                raise ValueError(f"unsupported forge host '{host}' in '{raw}'")
            return {"forge": "github", "host": "github.com", "slug": slug, "repo_arg": slug}
        if not re.fullmatch(r"[^/\s]+/[^/\s]+", raw):
            raise ValueError(f"cannot read OWNER/REPO from '{raw}'")
        slug = raw[:-4] if raw.endswith(".git") else raw
        origin = origin_remote(cwd)
        if origin and origin[1].lower() == slug.lower():
            host = origin[0]
            if _matches_gitea_host(host):
                api_host = gitea_host()
                return {"forge": "gitea", "host": api_host, "slug": slug, "repo_arg": f"{api_host}/{slug}"}
            return {"forge": "github", "host": "github.com", "slug": slug, "repo_arg": slug}
        if slug.lower() in KNOWN_GITEA_REPOS:
            api_host = gitea_host()
            return {"forge": "gitea", "host": api_host, "slug": slug, "repo_arg": f"{api_host}/{slug}"}
        return {"forge": "github", "host": "github.com", "slug": slug, "repo_arg": slug}

    origin = origin_remote(cwd)
    if not origin:
        raise ValueError("no --repo and this directory has no git remote named origin")
    host, slug = origin
    if _matches_gitea_host(host):
        api_host = gitea_host()
        return {"forge": "gitea", "host": api_host, "slug": slug, "repo_arg": f"{api_host}/{slug}"}
    return {"forge": "github", "host": "github.com", "slug": slug, "repo_arg": slug}


def _scrub(text, token):
    if not token:
        return text
    return text.replace(token, "<token>")


def gitea_token(host=None):
    base = gitea_api(host)
    if base in _TOKEN_CACHE:
        return _TOKEN_CACHE[base]
    token = os.environ.get("GITEA_TOKEN") or os.environ.get("CI_MAIN_STATUS_GITEA_TOKEN")
    if not token:
        parsed = urllib.parse.urlparse(base)
        if parsed.hostname:
            ask = f"protocol={parsed.scheme}\nhost={parsed.netloc}\n\n"
            try:
                done = subprocess.run(
                    ["git", "credential", "fill"],
                    input=ask,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                    timeout=20,
                )
                for line in done.stdout.splitlines():
                    if line.startswith("password="):
                        token = line[len("password="):] or None
                        break
            except (OSError, subprocess.TimeoutExpired):
                token = None
    _TOKEN_CACHE[base] = token or None
    return _TOKEN_CACHE[base]


def request(method, path, body=None, host=None, timeout=30):
    base = gitea_api(host)
    rel = path if path.startswith("/") else "/" + path
    url = base + rel
    token = gitea_token(host)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "token " + token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return None
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace").strip()
            if err_body:
                parsed = json.loads(err_body)
                if isinstance(parsed, dict) and parsed.get("message"):
                    detail = f": {parsed['message']}"
        except Exception:
            pass
        hint = ""
        if not token and e.code in (401, 403, 404):
            hint = " (no Gitea token: set GITEA_TOKEN or a git credential for the Gitea host)"
        transient = e.code == 429 or 500 <= e.code <= 599
        raise GiteaError(_scrub(f"Gitea {method.upper()} {rel}: HTTP {e.code}{detail}{hint}", token), status=e.code, transient=transient)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise GiteaError(_scrub(f"Gitea {method.upper()} {rel} failed: {e}", token), transient=True)
    except ValueError as e:
        raise GiteaError(_scrub(f"Gitea {method.upper()} {rel} returned invalid JSON: {e}", token))


def paged(path, limit=50, host=None):
    items = []
    sep = "&" if "?" in path else "?"
    page = 1
    while True:
        chunk = request("GET", f"{path}{sep}page={page}&limit={limit}", host=host)
        if not chunk:
            break
        if not isinstance(chunk, list):
            raise GiteaError(f"Gitea GET {path} page {page} did not return a JSON list")
        items.extend(chunk)
        if len(chunk) < limit:
            break
        page += 1
    return items


def normalize_ts(value):
    if not value:
        return ""
    text = str(value).strip()
    if text.startswith("0001-01-01"):
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return text


def _read_body_file(path):
    if path == "-":
        return sys.stdin.read()
    return Path(path).read_text(encoding="utf-8")


def _cmd_resolve(args):
    repo = None
    cwd = None
    i = 0
    while i < len(args):
        if args[i] == "--repo" and i + 1 < len(args):
            repo = args[i + 1]
            i += 2
        elif args[i] == "--cwd" and i + 1 < len(args):
            cwd = args[i + 1]
            i += 2
        else:
            raise ValueError(f"unknown argument: {args[i]}")
    print(json.dumps(resolve_repo(repo, cwd)))


def _cmd_api(args):
    method = "GET"
    paginate = False
    host = None
    body = None
    endpoint = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-X", "--method") and i + 1 < len(args):
            method = args[i + 1]
            i += 2
        elif a == "--paginate":
            paginate = True
            i += 1
        elif a == "--host" and i + 1 < len(args):
            host = args[i + 1]
            i += 2
        elif a == "--input-json" and i + 1 < len(args):
            body = json.loads(args[i + 1])
            i += 2
        elif not a.startswith("-") and endpoint is None:
            endpoint = a
            i += 1
        else:
            raise ValueError(f"unknown argument: {a}")
    if not endpoint:
        raise ValueError("api requires an endpoint path")
    result = paged(endpoint, host=host) if paginate else request(method, endpoint, body=body, host=host)
    if result is not None:
        print(json.dumps(result))


def _cmd_pr_info(args):
    if len(args) != 2:
        raise ValueError("usage: pr-info REPO PR")
    info = resolve_repo(args[0])
    pull = request("GET", f"/repos/{info['slug']}/pulls/{args[1]}", host=info["host"])
    if not isinstance(pull, dict):
        raise GiteaError("malformed pull request response")
    state = str(pull.get("state") or "")
    merged = "true" if pull.get("merged") else "false"
    head_sha = str((pull.get("head") or {}).get("sha") or "")
    print(f"{state} {merged} {head_sha}")


def _cmd_default_branch(args):
    if len(args) != 1:
        raise ValueError("usage: default-branch REPO")
    info = resolve_repo(args[0])
    repo = request("GET", f"/repos/{info['slug']}", host=info["host"])
    branch = str((repo or {}).get("default_branch") or "")
    if not branch:
        raise GiteaError(f"could not determine default branch of {info['slug']}")
    print(branch)


def _cmd_pr_create(args):
    if not args:
        raise ValueError("usage: pr-create REPO --base B --head H --title T --body-file F [--draft]")
    info = resolve_repo(args[0])
    base = head = title = body_file = None
    draft = False
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--base" and i + 1 < len(args):
            base = args[i + 1]
            i += 2
        elif a == "--head" and i + 1 < len(args):
            head = args[i + 1]
            i += 2
        elif a == "--title" and i + 1 < len(args):
            title = args[i + 1]
            i += 2
        elif a == "--body-file" and i + 1 < len(args):
            body_file = args[i + 1]
            i += 2
        elif a == "--draft":
            draft = True
            i += 1
        else:
            raise ValueError(f"unknown argument: {a}")
    if not all((base, head, title, body_file)):
        raise ValueError("pr-create requires --base, --head, --title, and --body-file")
    api_title = title if not draft or WIP_PREFIX.match(title) else f"WIP: {title}"
    payload = {"title": api_title, "body": _read_body_file(body_file), "base": base, "head": head}
    created = request("POST", f"/repos/{info['slug']}/pulls", body=payload, host=info["host"])
    url = str((created or {}).get("html_url") or "")
    if not url:
        raise GiteaError("Gitea PR creation returned no html_url")
    print(url)


def _cmd_pr_edit(args):
    if len(args) < 2:
        raise ValueError("usage: pr-edit REPO PR --body-file F [--title T]")
    info = resolve_repo(args[0])
    pr = args[1]
    body_file = title = None
    i = 2
    while i < len(args):
        a = args[i]
        if a == "--body-file" and i + 1 < len(args):
            body_file = args[i + 1]
            i += 2
        elif a == "--title" and i + 1 < len(args):
            title = args[i + 1]
            i += 2
        else:
            raise ValueError(f"unknown argument: {a}")
    if not body_file:
        raise ValueError("pr-edit requires --body-file")
    payload = {"body": _read_body_file(body_file)}
    if title is not None:
        payload["title"] = title
    updated = request("PATCH", f"/repos/{info['slug']}/pulls/{pr}", body=payload, host=info["host"])
    url = str((updated or {}).get("html_url") or "")
    if not url:
        raise GiteaError("Gitea PR edit returned no html_url")
    print(url)


def _cmd_issue_create(args):
    if not args:
        raise ValueError("usage: issue-create REPO --title T --body-file F [--label L]... [--assignee A]... [--milestone M]")
    info = resolve_repo(args[0])
    title = body_file = milestone = None
    labels, assignees = [], []
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--title" and i + 1 < len(args):
            title = args[i + 1]
            i += 2
        elif a == "--body-file" and i + 1 < len(args):
            body_file = args[i + 1]
            i += 2
        elif a == "--label" and i + 1 < len(args):
            labels.extend(part.strip() for part in args[i + 1].split(",") if part.strip())
            i += 2
        elif a == "--assignee" and i + 1 < len(args):
            assignees.append(args[i + 1])
            i += 2
        elif a == "--milestone" and i + 1 < len(args):
            milestone = args[i + 1]
            i += 2
        elif a == "--project" and i + 1 < len(args):
            raise ValueError("--project is not supported on Gitea repositories")
        else:
            raise ValueError(f"unknown argument: {a}")
    if not title or not body_file:
        raise ValueError("issue-create requires --title and --body-file")
    payload = {"title": title, "body": _read_body_file(body_file)}
    if labels:
        existing = paged(f"/repos/{info['slug']}/labels", host=info["host"])
        by_name = {str(item.get("name", "")).lower(): item.get("id") for item in existing if isinstance(item, dict)}
        resolved_ids = []
        for label in labels:
            lid = by_name.get(label.lower())
            if lid is None:
                raise GiteaError(f"Gitea repository {info['slug']} has no label '{label}'")
            resolved_ids.append(lid)
        payload["labels"] = resolved_ids
    if assignees:
        payload["assignees"] = assignees
    if milestone:
        existing_ms = paged(f"/repos/{info['slug']}/milestones?state=all", host=info["host"])
        ms_id = next((m.get("id") for m in existing_ms if isinstance(m, dict) and str(m.get("title", "")).lower() == milestone.lower()), None)
        if ms_id is None:
            raise GiteaError(f"Gitea repository {info['slug']} has no milestone '{milestone}'")
        payload["milestone"] = ms_id
    created = request("POST", f"/repos/{info['slug']}/issues", body=payload, host=info["host"])
    url = str((created or {}).get("html_url") or "")
    if not url:
        raise GiteaError("Gitea issue creation returned no html_url")
    print(url)


COMMANDS = {
    "resolve": _cmd_resolve,
    "api": _cmd_api,
    "pr-info": _cmd_pr_info,
    "default-branch": _cmd_default_branch,
    "pr-create": _cmd_pr_create,
    "pr-edit": _cmd_pr_edit,
    "issue-create": _cmd_issue_create,
}


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in COMMANDS:
        print("usage: gitea_forge.py <" + "|".join(COMMANDS) + "> ...", file=sys.stderr)
        return 2
    try:
        COMMANDS[args[0]](args[1:])
        return 0
    except (ValueError, OSError, GiteaError) as exc:
        print(f"gitea_forge: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

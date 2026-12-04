"""plane_sync_knowledge: mirror the dotfiles docs into Pages of the Plane project AGENT, titled `kb: <path> [<hash8>]`.

Source is `origin/main` of a clone (default ~/.local/share/chezmoi, a clone of cartwmic/dotfiles), never the working tree: `git fetch --quiet origin main`, `git ls-tree`,
`git show origin/main:<path>`, `git rev-parse origin/main` (the only four git calls; the static test pins them in run_git). A clone sitting on a feature branch or with a dirty tree
changes nothing here. Pages are written only by shelling to `plane-page` (Plane CE has no Pages in its public API; plane-page signs in with the web session), so the one
read per run is `plane-page list`, and an unchanged run is exactly one plane-page call and zero writes.

Docs (a fixed list): docs/*.md, docs/plans/**/*.md, AGENTS.md, README.md, dot_local/share/agent-harness/design-principles.md, dot_local/share/agent-harness/seats/*.md, plus
one generated page `kb: qmd collections` from ~/.config/qmd/index.yml (local, not in git; missing: a warning). A removed doc gets the title prefix `[gone] ` and is never deleted.

A failed fetch is loud: it counts a warning, the run goes on from the last fetched origin/main, the run records origin_main_sha, and the third failed fetch in a row (in
the log) makes the part `failed` with error_class origin-stale.
"""
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from plane_sync_plane import BudgetStop, Failure

DEFAULT_SOURCE = "~/.local/share/chezmoi"
DEFAULT_PAGE_BIN = "~/.local/bin/plane-page"
PROJECT = "AGENT"
DOC_PATTERNS = [re.compile(p) for p in (r"^docs/[^/]+\.md$", r"^docs/plans/.+\.md$", r"^AGENTS\.md$", r"^README\.md$",
                                        r"^dot_local/share/agent-harness/design-principles\.md$", r"^dot_local/share/agent-harness/seats/[^/]+\.md$")]
TITLE = re.compile(r"^(\[gone\] )?kb: (.+?)(?: \[([0-9a-f]{8})\])?$")
ORIGIN_STALE_AFTER = 3
QMD_PATH = "qmd collections"


def git_args_ok(args):
    """The four git calls this adapter may make, nothing else."""
    args = tuple(args)
    return (args in (("fetch", "--quiet", "origin", "main"), ("ls-tree", "-r", "--name-only", "origin/main"), ("rev-parse", "origin/main"))
            or (len(args) == 2 and args[0] == "show" and args[1].startswith("origin/main:") and not args[1].startswith("origin/main:-")))


def run_git(source, *args):
    """`git -C <source> <one of the four read calls>`; returns stdout. Raises Failure on a non-zero exit (the caller decides how loud that is)."""
    if not git_args_ok(args):
        raise Failure("git-refused")
    try:
        done = subprocess.run(["git", "-C", str(source), *args], capture_output=True, text=True, timeout=120, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    except (OSError, subprocess.TimeoutExpired):
        raise Failure("git-unavailable")
    if done.returncode != 0:
        raise Failure("git-failed", status=done.returncode)
    return done.stdout


def run_plane_page(*args):
    """`plane-page list|create|update ...`; returns stdout. Raises Failure on a non-zero exit."""
    if not args or args[0] not in ("list", "create", "update"):
        raise Failure("plane-page-refused")
    binary = os.path.expanduser(os.environ.get("PLANE_SYNC_PLANE_PAGE_BIN", DEFAULT_PAGE_BIN))
    try:
        done = subprocess.run([binary, *args], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        raise Failure("plane-page-unavailable")
    if done.returncode != 0:
        raise Failure("plane-page-failed", status=done.returncode)
    return done.stdout


def title_for(path, content):
    return "kb: %s [%s]" % (path, hashlib.sha256(content.encode()).hexdigest()[:8])


def collect_docs(source, warnings):
    """{path: content} from origin/main, plus the qmd page. Reads git only."""
    docs = {}
    for path in run_git(source, "ls-tree", "-r", "--name-only", "origin/main").splitlines():
        if any(p.match(path) for p in DOC_PATTERNS):
            docs[path] = run_git(source, "show", "origin/main:" + path)
    qmd = Path(os.path.expanduser(os.environ.get("PLANE_SYNC_QMD_INDEX", "~/.config/qmd/index.yml")))
    try:
        docs[QMD_PATH] = "# qmd collections\n\n```yaml\n%s\n```\n" % qmd.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        warnings.append("qmd-index-missing")
    return docs


def parse_pages(listing):
    pages = {}
    for page in json.loads(listing) or []:
        found = TITLE.match(page.get("name") or "")
        if found:
            pages[found.group(2)] = {"id": page["id"], "name": page["name"], "gone": bool(found.group(1))}
    return pages


def sync(source, dry_run, budget, counts, project=PROJECT):
    """Runs the knowledge pass. Returns (sha, fetch_failed). Raises BudgetStop between plane-page calls when the budget is spent, Failure on a hard error."""
    source = Path(os.path.expanduser(str(source)))
    if not (source / ".git").exists() and not source.joinpath("HEAD").exists():
        raise Failure("source-missing")
    warnings = []
    fetch_failed = False
    try:
        run_git(source, "fetch", "--quiet", "origin", "main")
    except Failure:
        fetch_failed = True
        counts["warnings"] += 1
    try:
        sha = run_git(source, "rev-parse", "origin/main").strip()
    except Failure:
        raise Failure("origin-missing")
    docs = collect_docs(source, warnings)
    counts["warnings"] += len(warnings)
    pages = parse_pages(run_plane_page("list", "--project", project, "--json"))
    with tempfile.TemporaryDirectory() as tmp:
        for path in sorted(docs):
            title = title_for(path, docs[path])
            have = pages.get(path)
            if have and have["name"] == title:
                counts["unchanged"] += 1
                continue
            if budget.exhausted():
                raise BudgetStop("budget")
            file = Path(tmp) / "page.md"
            file.write_text(docs[path], encoding="utf-8")
            if have is None:
                counts["created"] += 1
                if not dry_run:
                    run_plane_page("create", "--project", project, "--name", title, "--file", str(file), "--json")
            else:
                counts["updated"] += 1
                if not dry_run:
                    run_plane_page("update", "--project", project, have["id"], "--name", title, "--file", str(file), "--json")
        for path in sorted(set(pages) - set(docs)):
            have = pages[path]
            if have["gone"]:
                continue
            if budget.exhausted():
                raise BudgetStop("budget")
            counts["gone"] = counts.get("gone", 0) + 1
            if not dry_run:
                run_plane_page("update", "--project", project, have["id"], "--name", "[gone] " + have["name"], "--json")
    return sha, fetch_failed

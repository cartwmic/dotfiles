"""A shartifacts page and its inline comments, from a saved export.

The file is JSON with `artifact` (what `get_artifact` returned: `id` and `revisions`, each with `version`, `title`, `kind`, `content`) and `comments` (what `artifact_comments` with
op `list` and `all: true` returned: `threads`). Either key alone is read, and so is a bare `get_artifact` or `artifact_comments` result. The latest revision is the page; a Markdown
page is split into blocks, any other kind is one unit. Each thread is one unit with its quote, status and replies, and an unresolved thread is marked as such.
The thread's field names are read loosely (`body` or `text`, `author` or `created_by`, `replies` or `comments`) because only an empty `threads` list was seen on real data.
"""
import json
import os
import re

from . import Document, Unit, blocks

KIND = "shartifact"
DESCRIBE = "a shartifacts page and its comments (saved get_artifact / artifact_comments JSON)"


def first(d, *names, default=""):
    for n in names:
        if d.get(n) not in (None, ""):
            return d[n]
    return default


def who(d):
    a = first(d, "author", "created_by", "user", "by")
    return a if isinstance(a, str) else first(a or {}, "name", "login", "id", default="unknown")


def thread_text(t):
    parts = []
    if first(t, "quote"):
        parts.append(f'On the page text: "{t["quote"]}"')
    if first(t, "element"):
        parts.append(f"Element: {t['element']}")
    status = "resolved" if t.get("resolved") or t.get("resolved_at") else "open"
    parts.append(f"Thread status: {status}" + (f" (page check: {t['status']})" if t.get("status") else ""))
    parts.append(f"{who(t)}: {first(t, 'body', 'text', 'comment')}")
    for r in first(t, "replies", "comments", "messages", default=[]):
        parts.append(f"  reply by {who(r)}: {first(r, 'body', 'text', 'comment')}")
    return "\n".join(parts)


def read(path):
    data = json.load(open(path, encoding="utf-8"))
    art = data.get("artifact") if "artifact" in data else (data if "revisions" in data else None)
    comments = data.get("comments") if "comments" in data else (data if "threads" in data else None)
    units = []
    if art:
        rev = max(art.get("revisions") or [{}], key=lambda r: r.get("version", 0))
        label = f"artifact:{art.get('id', os.path.basename(path))}:v{rev.get('version', '?')}"
        content = rev.get("content", "")
        if rev.get("kind", "markdown") == "markdown":
            content = re.sub(r"\A[ \t]*<!--\s*vouched-file:[^>]*-->[ \t]*\n", "\n", content)  # blank, not removed: line numbers stay the page's
            units += [Unit(ref, first(rev, "created_at", default="no time"), "document", body) for ref, body in blocks(content, label)]
        elif content:
            units.append(Unit(label, first(rev, "created_at", default="no time"), "document", f"({rev.get('kind')} page: {rev.get('title', '')})\n{content}"))
    for t in ((comments or {}).get("threads") or []):
        units.append(Unit(f"comment:{first(t, 'id', default='?')}", first(t, "created_at", "createdAt", default="no time"), who(t), thread_text(t)))
    if not units:
        raise ValueError(f"{path}: no artifact revisions and no comment threads to read")
    return Document(KIND, path, units, None)

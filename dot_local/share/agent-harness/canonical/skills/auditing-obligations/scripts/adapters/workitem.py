"""A GitHub issue or pull request, or a Plane work item, from a saved JSON read.

GitHub: `gh issue view N --json number,title,body,comments,state,url,createdAt,author` (or `gh pr view`): `title`, `body`, `comments` of `body`, `author.login`, `createdAt`.
Plane: the `workitem` tool's retrieve result (`name`, `description_stripped` or `description_html`, `sequence_id`) with a `comments` list added from the `workitem_comment` list
(`comment_stripped` or `comment_html`, `created_by` or `actor_detail`, `created_at`). The file may be one item or a list of items. The shape is told by its keys. The item text is one
unit and each comment is one; the item's state is kept in the first unit, since it is part of what the audit reads.
"""
import json

from . import Document, Unit, strip_html

KIND = "workitem"
DESCRIBE = "a GitHub or Plane work item (saved gh --json / Plane retrieve JSON)"


def person(x):
    if isinstance(x, str):
        return x
    x = x or {}
    return x.get("login") or x.get("display_name") or x.get("name") or x.get("id") or "unknown"


def item_units(d):
    if "number" in d and "body" in d:  # GitHub
        label = f"github:{d.get('url') or '#' + str(d['number'])}"
        head = f"{d.get('title', '')}\nState: {d.get('state', 'unknown')}\n\n{d.get('body') or ''}".strip()
        units = [Unit(label, d.get("createdAt", "no time"), person(d.get("author")), head)]
        for i, c in enumerate(d.get("comments") or [], 1):
            units.append(Unit(f"{label}#comment-{i}", c.get("createdAt", "no time"), person(c.get("author")), (c.get("body") or "").strip()))
        return units
    if "name" in d and ("description_stripped" in d or "description_html" in d or "sequence_id" in d or "project" in d):  # Plane
        label = f"plane:{d.get('project_detail', {}).get('identifier', '') or d.get('project', '')}-{d.get('sequence_id', d.get('id', '?'))}"
        body = d.get("description_stripped") or strip_html(d.get("description_html", ""))
        state = d.get("state_detail", {}).get("name") if isinstance(d.get("state_detail"), dict) else d.get("state")
        units = [Unit(label, d.get("created_at", "no time"), person(d.get("created_by")), f"{d['name']}\nState: {state or 'unknown'}\n\n{body}".strip())]
        for i, c in enumerate(d.get("comments") or [], 1):
            text = c.get("comment_stripped") or strip_html(c.get("comment_html", ""))
            units.append(Unit(f"{label}#comment-{i}", c.get("created_at", "no time"), person(c.get("actor_detail") or c.get("created_by")), text))
        return units
    raise ValueError("the item has neither a GitHub shape (number, body) nor a Plane shape (name and description or sequence_id)")


def read(path):
    data = json.load(open(path, encoding="utf-8"))
    units = []
    for d in data if isinstance(data, list) else [data]:
        try:
            units += item_units(d)
        except ValueError as e:
            raise ValueError(f"{path}: {e}")
    return Document(KIND, path, units, None)

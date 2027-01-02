"""plane_sync_model: the canonical record, the hash, the marker, the Plane body and the state table of plane-sync.

Contract (the one place it is written down; docs/plane-sync.md repeats it for people):

Canonical record (one dict per upstream item, GitHub or TickTick, built by one normaliser each):
  source        github | github-project-draft | ticktick        (Plane external_source)
  key           owner/repo#N | <projectNodeId>:<itemNodeId> | TickTick task id   (Plane external_id)
  title, body (null becomes ""), url, created_at, updated_at
  state         open | closed
  close_reason  none | completed | not_planned | duplicate
  labels        sorted upstream label or tag names
  due, list     TickTick due date and list name (None for GitHub)
  extra_labels  sync-owned labels the record asks for (project-archived)

hash16 is the first 16 hex digits of sha256 over the canonical JSON of {title, body, state, close_reason, labels, due, list, extra_labels}. No key, no url (a
rename or a transfer re-keys an item and never counts as upstream changing), no timestamps. State and close_reason are in it, so an upstream close and a later reopen
both move it.

Plane state group of a record: open -> backlog/unstarted/started; closed + completed -> completed (Done); closed + not_planned or duplicate -> cancelled (Cancelled).

The marker `plane-sync:v1:<hash16>` is a paragraph of its own in the Plane item's description_html, written last. It is rewritten on every upstream-driven change.
It is found anywhere in the description (the last one wins), not only at the end, so a note the owner adds after it does not hide it. Sync overwrites the whole
description whenever upstream changes: a note in Plane survives only until then.
"""
import hashlib
import html
import json
import re

MARKER_PREFIX = "plane-sync:v1:"
MARKER_RE = re.compile(r"<p[^>]*>\s*plane-sync:v1:([0-9a-f]{16})\s*</p>")
NAME_LIMIT = 255
LABEL_LIMIT = 255

OPEN_GROUPS = ("backlog", "unstarted", "started")
DONE_GROUPS = ("completed", "cancelled")

SRC_LABELS = {"github": "src:github", "github-project-draft": "src:github-draft", "ticktick": "src:ticktick"}
FLAG_LABELS = ("upstream-vanished", "upstream-out-of-scope", "project-archived")
OWNED_PREFIXES = ("gh:", "tt:", "list:")


def is_owned_label(name):
    """A label the sync manages: its source labels, its flags, and the gh:, tt: and list: families. No other label is ever touched."""
    return name in FLAG_LABELS or name in SRC_LABELS.values() or name.startswith(OWNED_PREFIXES)


def clip(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def plane_name(title):
    """Plane's issue name is at most 255 characters; a longer title is cut with an ellipsis (the full title is in the upstream item)."""
    return clip(title.strip() or "(untitled)", NAME_LIMIT)


def desired_labels(rec, flags=()):
    """The sync-owned label names a record asks for, plus flag labels (upstream-vanished, upstream-out-of-scope) the engine adds."""
    names = {SRC_LABELS[rec["source"]]}
    prefix = "tt:" if rec["source"] == "ticktick" else "gh:"
    names |= {clip(prefix + label, LABEL_LIMIT) for label in rec.get("labels", [])}
    if rec.get("list"):
        names.add(clip("list:" + rec["list"], LABEL_LIMIT))
    names |= set(rec.get("extra_labels", []))
    names |= set(flags)
    return names


def hash16(rec):
    core = {"title": rec["title"], "body": rec["body"], "state": rec["state"], "close_reason": rec["close_reason"], "labels": sorted(rec.get("labels", [])),
            "due": rec.get("due"), "list": rec.get("list"), "extra_labels": sorted(rec.get("extra_labels", []))}
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()[:16]


def incomplete16(rec):
    """The marker of an item whose labels could not all be put on: not hash16, so the item does not count as fully mirrored (no task is completed on it)."""
    return hashlib.sha256(("incomplete:" + hash16(rec)).encode()).hexdigest()[:16]


def plane_group(rec):
    """open | completed | cancelled."""
    if rec["state"] != "closed":
        return "open"
    return "cancelled" if rec["close_reason"] in ("not_planned", "duplicate") else "completed"


def safe_url(url):
    return url if isinstance(url, str) and re.match(r"https?://", url, re.I) else None


def build_body(rec, digest=None):
    """The Plane description_html: link, the body escaped inside <pre>, and the marker as the last paragraph. No markdown, nothing from upstream is markup."""
    digest = digest or hash16(rec)
    url = safe_url(rec.get("url"))
    link = '<p><a href="%s">upstream</a></p>' % html.escape(url, quote=True) if url else ""
    return "%s<pre>%s</pre><p>%s%s</p>" % (link, html.escape(rec["body"]), MARKER_PREFIX, digest)


def read_marker(description_html):
    """The digest of the last marker paragraph anywhere in the description, or None. Upstream text is escaped inside <pre>, so it cannot forge a paragraph."""
    found = MARKER_RE.findall(description_html or "")
    return found[-1] if found else None


def with_marker(description_html, digest):
    """The description with every marker paragraph dropped and one for `digest` appended; the text around it is kept."""
    return "%s<p>%s%s</p>" % (MARKER_RE.sub("", description_html or ""), MARKER_PREFIX, digest)


def swap_marker_url(description_html, url, digest):
    """A re-keyed item keeps its body; only the upstream link and the marker are rewritten (the marker stays what it was unless `digest` says otherwise)."""
    text = description_html or ""
    link = '<p><a href="%s">upstream</a></p>' % html.escape(url, quote=True) if safe_url(url) else ""
    text = re.sub(r'^<p><a href="[^"]*">upstream</a></p>', "", text)
    return link + with_marker(text, digest)


# --- GitHub normaliser: one function for the GraphQL and the REST shape -------------------------------------------------------------------------------------

def _label_names(raw):
    labels = raw.get("labels") or []
    if isinstance(labels, dict):
        labels = labels.get("nodes") or []
    names = []
    for label in labels:
        name = label.get("name") if isinstance(label, dict) else label
        if name:
            names.append(str(name))
    return sorted(set(names))


def _close_reason(raw, state):
    if state != "closed":
        return "none"
    reason = str(raw.get("stateReason", raw.get("state_reason")) or "").lower()
    if reason in ("not_planned", "duplicate"):
        return reason
    return "completed"  # completed, null (older issues) and anything else GitHub may add: finished


def normalize_github(raw, shape, repo=None):
    """GraphQL (`shape="graphql"`: OPEN, stateReason, url, createdAt, labels.nodes) and REST (`shape="rest"`: open, state_reason, html_url, created_at, labels list)
    to the one canonical record. `repo` is nameWithOwner; REST derives it from repository_url when not given. The same issue in both shapes gives the same hash."""
    state = "closed" if str(raw.get("state", "")).lower() == "closed" else "open"
    if repo is None:
        repo = str(raw.get("repository_url", "")).split("/repos/")[-1]
    return {"source": "github", "key": "%s#%d" % (repo, raw["number"]), "title": raw.get("title") or "", "body": raw.get("body") or "",
            "url": raw.get("url") if shape == "graphql" else raw.get("html_url"), "created_at": raw.get("createdAt") if shape == "graphql" else raw.get("created_at"),
            "updated_at": raw.get("updatedAt") if shape == "graphql" else raw.get("updated_at"), "state": state, "close_reason": _close_reason(raw, state),
            "labels": _label_names(raw), "due": None, "list": None, "extra_labels": []}


def split_github_key(key):
    repo, _, number = key.rpartition("#")
    return repo, int(number)

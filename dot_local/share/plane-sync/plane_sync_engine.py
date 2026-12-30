"""plane_sync_engine: the sync state machine and the read-only classification that `plane-sync check` shares with it.

The adapters (GitHub, TickTick) only read upstream: they return a Scope (the complete open set) and, for Plane items missing from it, Resolutions. This module turns
those plus the Plane listing into an ordered plan of actions and either executes it (sync) or classifies it (check, which never writes).

Pass order, fixed (one plan, one order):
  1 fetch the upstream scope and the Plane listing (one paged /issues/ read per project, zero per-item reads);
  2 resolve every Plane item missing from the open list (re-keys, closes, out-of-scope, vanish), updating the in-memory effective index at once;
  3 updates, reopens, state changes for present items;
  4 creates, last, so no item is created while its renamed or transferred twin is unresolved.

State table (Plane group x upstream x did the hash move):
  none                         open                create (marker, labels, one /links/ POST)       check: missing_open (drift)
  open                         open     same hash  none                                           ok
  open                         open     moved      update fields + marker                          stale (drift)
  done/cancelled               open     same hash  none (the owner closed it in Plane; ask #1387)  plane_done_upstream_open (not drift)
  done/cancelled               open     no marker  marker written back, state kept (the owner edited the description)  plane_done_upstream_open (not drift)
  done/cancelled               open     moved      reopen + update + marker                        stale (drift)
  open                         closed completed/null     Done, marker rewritten                    stale (drift)
  open                         closed not_planned/duplicate   Cancelled, marker rewritten          stale (drift)
  done/cancelled               closed              none                                            ok
  open, missing from open list resolved by the adapter: closed -> as above; out of scope -> label upstream-out-of-scope + one comment (out_of_scope_open, not drift);
                               renamed/transferred in scope -> re-key in place (stale); key already taken -> old Cancelled + comment (stale);
                               404/410 -> open + label upstream-vanished + one comment (vanished_open, not drift); other errors -> the pass ends partial-fetch.
A re-key never counts as the hash moving (key and url are not hashed): a Done item re-keyed stays Done. Gap, stated plainly: a Done item whose issue is transferred
between two in-scope repos while still open upstream reappears as a new key and gets a new open mirror (one lookup per Done item per run would cost too much).
Never: delete, Done or Cancelled for vanishing, create a project, unarchive.
"""
import html
from collections import namedtuple

from plane_sync_model import (DONE_GROUPS, FLAG_LABELS, OPEN_GROUPS, build_body, desired_labels, hash16, incomplete16, is_owned_label, plane_group, plane_name, read_marker,
                              swap_marker_url, with_marker)
from plane_sync_plane import Failure

COUNTERS = ("created", "updated", "unchanged", "reopened", "closed", "cancelled", "rekeyed", "vanished", "unvanished", "out_of_scope", "plane_hidden", "lookups", "warnings")
DRIFT_CLASSES = ("missing_open", "stale", "plane_done_upstream_open", "plane_hidden", "vanished_open", "out_of_scope_open", "pending_sync", "ignored_new", "changed_during_run")
PLACEHOLDER_MARKER = "0" * 16


class Incomplete(Exception):
    """An upstream fetch or lookup was incomplete or errored: the pass ends partial-fetch, nothing is closed or vanished."""

    def __init__(self, error_class="partial-fetch"):
        super().__init__(error_class)
        self.error_class = error_class


class Scope:
    def __init__(self, records, in_scope_repos=(), skipped=(), notes=()):
        self.records = records            # {(source, key): record}: the complete open set
        self.in_scope_repos = set(in_scope_repos)
        self.skipped = list(skipped)      # named so zero drift never claims what was not read
        self.notes = list(notes)


Resolution = namedtuple("Resolution", "kind item rec new url")
Resolution.__new__.__defaults__ = (None, None, None, None)   # kinds: closed present rekey collision converted out_of_scope vanished


class Act:
    def __init__(self, kind, stage, item=None, rec=None, key=None, new=None, cls=None, flags=None):
        self.kind, self.stage, self.item, self.rec, self.key, self.new, self.cls, self.flags = kind, stage, item, rec, key, new, cls, flags


def item_key(item):
    return (item.get("external_source"), item.get("external_id"))


def label_names(project, item):
    return {project.label_name[i] for i in item.get("labels") or [] if i in project.label_name}


def blank_counts():
    return {name: 0 for name in COUNTERS}


# -- planning (pure given the lookups the adapter makes) ---------------------------------------------------------------------------------------------------------

def build_plan(adapter, scope, items, project, counts):
    mine = [i for i in items if i.get("external_source") in adapter.sources and i.get("external_id")]
    index = {item_key(i): i for i in mine}
    eff = dict(index)
    present = dict(scope.records)
    acts = []
    hidden_seen = []

    candidates = []
    for k, item in index.items():
        if k in present:
            continue
        if item.get("archived_at"):
            counts["plane_hidden"] += 1
            hidden_seen.append(k)
            continue
        if getattr(adapter, "filed_label", None) and adapter.filed_label in label_names(project, item):
            continue   # completed in TickTick on purpose (plane_sync_ticktick_complete): leaving the open listing must not close the Plane item
        if getattr(adapter, "skip_vanished_lookups", False) and "upstream-vanished" in label_names(project, item):
            # Already known gone: no per-list lookups (a deleted task would otherwise cost one request per list on every run). The flag act keeps it in `check` as
            # vanished_open and, being already flagged, writes nothing. It comes back through the open listing (the unvanish path), never through a lookup.
            if project.group(item.get("state")) in OPEN_GROUPS:
                acts.append(Act("flag", 2, item, None, key=k, cls="vanished_open", flags=("upstream-vanished", True)))
            continue
        if adapter.needs_resolution(k, project.group(item.get("state")), scope):
            candidates.append((item, project.group(item.get("state")) in OPEN_GROUPS))

    for res in adapter.resolve(candidates, scope, lambda k: k in eff):
        item = res.item
        old = item_key(item)
        names = label_names(project, item)
        if res.kind == "closed":
            acts.append(Act("close", 2, item, res.rec, key=old))
        elif res.kind == "present":
            present[(res.rec["source"], res.rec["key"])] = res.rec
            eff.pop(old, None)
            eff[(res.rec["source"], res.rec["key"])] = item
        elif res.kind == "rekey":
            acts.append(Act("rekey", 2, item, res.rec, key=old, new=res.new))
            eff.pop(old, None)
            eff[res.new] = item
            if res.rec is not None and res.new not in present and res.rec["state"] == "closed":
                acts.append(Act("close", 2, item, res.rec, key=res.new))
        elif res.kind == "collision":
            acts.append(Act("cancel_transfer", 2, item, None, key=old, new=res.new))
            eff.pop(old, None)
        elif res.kind == "converted":
            acts.append(Act("retire", 2, item, None, key=old, new=res.new))
            eff.pop(old, None)
        elif res.kind in ("out_of_scope", "vanished"):
            flag = "upstream-out-of-scope" if res.kind == "out_of_scope" else "upstream-vanished"
            cls = "out_of_scope_open" if res.kind == "out_of_scope" else "vanished_open"
            acts.append(Act("flag", 2, item, None, key=old, new=res.new, cls=cls, flags=(flag, flag in names)))

    for k, rec in present.items():
        item = eff.get(k)
        if item is None:
            acts.append(Act("create", 4, None, rec, key=k))
            continue
        if item.get("archived_at"):
            if k not in hidden_seen:
                counts["plane_hidden"] += 1
                hidden_seen.append(k)
            continue
        group = project.group(item.get("state"))
        names = label_names(project, item)
        flagged = names & {"upstream-vanished", "upstream-out-of-scope"}
        marker = read_marker(item.get("description_html"))
        target = plane_group(rec)
        if marker is None and group in DONE_GROUPS and target == "open":
            acts.append(Act("rewrite_marker", 3, item, rec, key=k))   # a Done item whose marker is gone: the owner closed it, so write the marker back and keep it Done
        elif marker == incomplete16(rec) and group in OPEN_GROUPS and not project.lacks(desired_labels(rec)):
            acts.append(Act("update", 3, item, rec, key=k))   # its missing labels exist now
        elif marker in (hash16(rec), incomplete16(rec)):
            if group in OPEN_GROUPS and flagged:
                acts.append(Act("unvanish", 3, item, rec, key=k))
            elif group in DONE_GROUPS and target == "open":
                acts.append(Act("done_upstream_open", 3, item, rec, key=k))
            elif group in OPEN_GROUPS and target != "open":
                acts.append(Act("update", 3, item, rec, key=k))   # a closed record mirrored while still open (created before it was closed): set its state
            else:
                counts["unchanged"] += 1
        else:
            acts.append(Act("update", 3, item, rec, key=k))
    acts.sort(key=lambda a: a.stage)
    return acts, hidden_seen


# -- executing -----------------------------------------------------------------------------------------------------------------------------------------------

def comment_html(text):
    return "<p>%s</p>" % html.escape(text)


def merged_label_ids(project, item, names, create):
    """The item's own (not sync-owned) label ids plus the ids of the wanted sync-owned names."""
    keep = [i for i in item.get("labels") or [] if not (i in project.label_name and is_owned_label(project.label_name[i]))]
    return keep + project.ensure_labels(names, create)


def body(project, rec):
    """The description, after the labels were asked for: its marker says whether all of them exist."""
    return build_body(rec, incomplete16(rec) if project.lacks(desired_labels(rec)) else None)


def github_url_for(key):
    repo, _, number = key.rpartition("#")
    return "https://github.com/%s/issues/%s" % (repo, number)


def execute(plane, project, acts, counts, hidden_keys, dry_run, today, made_items=None):
    """Runs the plan in stage order. A BudgetStop raised by the client propagates; counts hold what was done before it.
    `made_items`, when given, receives {key: created item} for every create, so a caller can name the new Plane item."""
    for act in acts:
        rec, item = act.rec, act.item
        if act.kind == "create":
            if dry_run:
                counts["created"] += 1
                continue
            labels = project.ensure_labels(desired_labels(rec))
            payload = {"name": plane_name(rec["title"]), "description_html": body(project, rec), "labels": labels, "external_source": rec["source"], "external_id": rec["key"]}
            if plane_group(rec) != "open":
                payload["state"] = project.state_for(plane_group(rec))   # an already-archived draft is created Done, not Open
            try:
                made = plane.create_issue(project.id, payload)
            except Failure as exc:
                if exc.status == 409:
                    counts["plane_hidden"] += 1
                    hidden_keys.add(act.key)
                    continue
                raise
            counts["created"] += 1
            if made_items is not None and isinstance(made, dict):
                made_items[act.key] = made
            url = rec.get("url") or ""
            if url.lower().startswith(("http://", "https://")) and isinstance(made, dict) and made.get("id"):
                try:
                    plane.add_link(project.id, made["id"], url)
                except Failure:
                    counts["warnings"] += 1
        elif act.kind == "update":
            group = project.group(item.get("state"))
            target = plane_group(rec)
            payload = {"name": plane_name(rec["title"])}
            if target == "open" and group in DONE_GROUPS:
                payload["state"] = project.state_for("unstarted")
                counts["reopened"] += 1
            elif target != "open" and group != target:
                payload["state"] = project.state_for(target)
                counts["closed" if target == "completed" else "cancelled"] += 1
            else:
                counts["updated"] += 1
            if not dry_run:
                payload["labels"] = merged_label_ids(project, item, desired_labels(rec), True)
                payload["description_html"] = body(project, rec)
                plane.patch_issue(project.id, item["id"], {k: v for k, v in payload.items() if v is not None})
        elif act.kind == "close":
            target = plane_group(rec)
            counts["closed" if target == "completed" else "cancelled"] += 1
            if not dry_run:
                labels = merged_label_ids(project, item, desired_labels(rec), True)
                payload = {"state": project.state_for(target), "name": plane_name(rec["title"]), "description_html": body(project, rec), "labels": labels}
                plane.patch_issue(project.id, item["id"], {k: v for k, v in payload.items() if v is not None})
        elif act.kind == "rekey":
            counts["rekeyed"] += 1
            if not dry_run:
                src, key = act.new
                url = rec["url"] if rec else github_url_for(key)
                marker = read_marker(item.get("description_html")) or PLACEHOLDER_MARKER
                plane.patch_issue(project.id, item["id"], {"external_source": src, "external_id": key,
                                                           "description_html": swap_marker_url(item.get("description_html"), url, marker)})
        elif act.kind == "cancel_transfer":
            counts["cancelled"] += 1
            if not dry_run:
                plane.patch_issue(project.id, item["id"], {"state": project.state_for("cancelled")})
                plane.add_comment(project.id, item["id"], comment_html("transferred to %s; the new item is the live one" % act.new[1]))
        elif act.kind == "retire":
            counts["closed"] += 1
            if not dry_run:
                plane.patch_issue(project.id, item["id"], {"state": project.state_for("completed")})
                plane.add_comment(project.id, item["id"], comment_html("converted to %s; the issue is the live item" % act.new[1]))
        elif act.kind == "flag":
            flag, already = act.flags
            if already:
                continue
            if not dry_run and not project.ensure_labels({flag}):
                counts["warnings"] += 1   # else the comment would come again on every run: the label is how it is known to be there
                continue
            counts["vanished" if flag == "upstream-vanished" else "out_of_scope"] += 1
            if not dry_run:
                names = {n for n in label_names(project, item) if is_owned_label(n)} | {flag}
                plane.patch_issue(project.id, item["id"], {"labels": merged_label_ids(project, item, names, True)})
                what = ("upstream item not found on %s; left open until you say" if flag == "upstream-vanished"
                        else "upstream item is outside the synced scope (archived, forked or another owner) as of %s; left open") % today
                plane.add_comment(project.id, item["id"], comment_html(what))
        elif act.kind == "unvanish":
            counts["unvanished"] += 1
            if not dry_run:
                plane.patch_issue(project.id, item["id"], {"labels": merged_label_ids(project, item, desired_labels(rec), True)})
        elif act.kind == "done_upstream_open":
            counts["unchanged"] += 1
        elif act.kind == "rewrite_marker":
            counts["unchanged"] += 1
            if not dry_run:
                plane.patch_issue(project.id, item["id"], {"description_html": with_marker(item.get("description_html"), hash16(rec))})


# -- check classification (never writes) ----------------------------------------------------------------------------------------------------------------------

class Classes:
    def __init__(self):
        self.counts = {name: 0 for name in DRIFT_CLASSES}
        self.keys = {name: [] for name in DRIFT_CLASSES}

    def add(self, cls, key):
        self.counts[cls] += 1
        if len(self.keys[cls]) < 50:
            self.keys[cls].append(key)

    @property
    def drift(self):
        return self.counts["missing_open"] + self.counts["stale"]


def classify(acts, hidden_in_listing, classes, seen=None, started_at=None, hidden_keys=(), budget_stopped=False):
    """Fills `classes` from a plan. `seen` ({(source, key): hash}) and `started_at` come from the `all` run's sync pass; a standalone check has neither (it uses its own
    start time and the upstream timestamps). `hidden_keys` are the keys the sync pass saw answered 409. A budget-stopped sync makes drift-class items `pending_sync`."""
    def later(rec, field):
        stamp = (rec or {}).get(field)
        return bool(stamp and started_at and stamp > started_at)

    for k in hidden_in_listing:
        classes.add("plane_hidden", k[1])
    for act in acts:
        k = act.key if act.kind != "rekey" else act.new
        name = k[1] if k else ""
        if act.kind == "create":
            if act.key in hidden_keys:
                classes.add("plane_hidden", name)
            elif (seen is not None and act.key not in seen) or later(act.rec, "created_at"):
                classes.add("ignored_new", name)
            elif budget_stopped:
                classes.add("pending_sync", name)
            else:
                classes.add("missing_open", name)
        elif act.kind in ("update", "unvanish", "close", "rekey", "cancel_transfer", "retire"):
            rec = act.rec
            if act.kind in ("update", "unvanish") and rec is not None:
                moved = seen is not None and act.key in seen and seen[act.key] != hash16(rec)
                changed = moved or later(rec, "updated_at")
            elif act.kind == "close":
                changed = (seen is not None and act.key in seen) or later(rec, "updated_at")
            else:
                changed = seen is not None and act.new not in seen
            if changed:
                classes.add("changed_during_run", name)
            elif budget_stopped:
                classes.add("pending_sync", name)
            else:
                classes.add("stale", name)
        elif act.kind in ("done_upstream_open", "rewrite_marker"):
            classes.add("plane_done_upstream_open", name)
        elif act.kind == "flag":
            classes.add(act.cls, name)

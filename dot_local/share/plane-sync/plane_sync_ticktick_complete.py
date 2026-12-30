"""plane_sync_ticktick_complete: the one TickTick write of plane-sync, completing a task once its Plane item has been read back.

TickTick is Michael's general inbox; Plane tracks the coding work. After the sync pass has created or held the Plane item for an open TickTick task, this phase reads the
item back from Plane (a fresh GET by external_source=ticktick and external_id=the task id, checking the id and the marker) and only then completes the task with
POST /open/v1/project/{projectId}/task/{taskId}/complete. It never deletes a task. A failed create, a failed or mismatched read-back, a dry run, a probe or a partial sync
leaves the task open. Kept open on purpose, four reasons only within scope: a repeat rule, a reminder, a due date, a tag or list the board has no label for. Every other open task in scope is completed.
By default the scope is the TickTick list named `Personal` only: the other lists, and the Inbox, may be real to-do lists. A task outside the scope is still mirrored to Plane
and is kept open with `kept_open:list-not-in-scope`.

Each completion and each keep writes one line to the run log: {ts, run_id, command: "ticktick-complete", ticktick_id, plane_key, result} with result `completed`,
`kept_open:<reason>` or `complete_failed:<error>`. A failure never fails the Plane sync; the task stays open and the next run retries it.
Switches: PLANE_SYNC_TICKTICK_COMPLETE=0 turns the whole phase off with no other change. PLANE_SYNC_TICKTICK_COMPLETE_LISTS sets the lists in scope by exact name: unset means
`Personal` only, `*` means every list, `name,name` means those lists, an empty string means no list.
A completed task would otherwise leave the open listing and make the engine close its Plane item, so the item gets the plain label `ticktick-filed` first and the engine
leaves a filed item alone. A completion that fails takes the label off again, and a filed task kept open for any reason (a keep reason, or a list outside the scope) loses
the label on the run that keeps it, so a task the owner later completes by hand still closes its Plane item.
A 401 or 403 from TickTick (no write scope) stops the phase for the rest of the run: the other tasks log `complete_failed:ticktick-write-denied` with no label and no call.
"""
import os
import urllib.error
import urllib.request

import plane_sync_runlog as runlog
from plane_sync_model import SRC_LABELS, desired_labels, hash16, incomplete16, read_marker
from plane_sync_plane import BudgetStop, Failure, quote
from plane_sync_ticktick import TIMEOUT_SECONDS, TickTickHttp, base

FILED_LABEL = "ticktick-filed"
DEFAULT_LIST = "Personal"


def tt_complete(project_id, task_id, token):
    """The one TickTick write: a bodyless POST to the task's complete endpoint. Raises TickTickHttp for an HTTP status, Failure for an unusable id."""
    request = urllib.request.Request(base() + "/open/v1/project/" + quote(project_id) + "/task/" + quote(task_id) + "/complete",
                                     headers={"Authorization": "Bearer " + token, "Accept": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise TickTickHttp(exc.code)
    except (urllib.error.URLError, OSError, ValueError):
        raise TickTickHttp("unreachable")


def enabled():
    return os.environ.get("PLANE_SYNC_TICKTICK_COMPLETE", "1").strip() != "0"


def list_filter():
    """The lists in scope, by exact name. Unset means `Personal` only; a value with `*` in it means every list (None); `name,name` means those lists;
    an empty string means no list (an empty set)."""
    text = os.environ.get("PLANE_SYNC_TICKTICK_COMPLETE_LISTS")
    if text is None:
        return {DEFAULT_LIST}
    names = {n.strip() for n in text.split(",") if n.strip()}
    return None if "*" in names else names


def log_line(run, ticktick_id, plane_key, result):
    runlog.append({"ts": runlog.utc_now(), "run_id": getattr(run, "run_id", None), "command": "ticktick-complete", "ticktick_id": ticktick_id, "plane_key": plane_key,
                   "result": result})


def read_back(plane, project, rec):
    """The Plane item for the record read fresh, or a failure result string. Returns (item, None) or (None, result)."""
    try:
        item = plane.find_by_external(project.id, rec["source"], rec["key"])
    except Failure as exc:
        return None, "complete_failed:%s" % exc.error_class
    if item is None:
        return None, "complete_failed:readback-missing"
    if item.get("external_source") != rec["source"] or item.get("external_id") != rec["key"]:
        return None, "complete_failed:readback-mismatch"
    if item.get("archived_at"):
        return None, "complete_failed:plane-hidden"
    if read_marker(item.get("description_html")) == incomplete16(rec):
        return None, "complete_failed:ticket-lacks-label"
    if read_marker(item.get("description_html")) != hash16(rec):
        return None, "complete_failed:readback-mismatch"
    return item, None


def plane_key(project, item):
    return "%s-%s" % (project.identifier, item.get("sequence_id")) if item and item.get("sequence_id") else None


def run_phase(run, plane, project, adapter, scope, hidden, counts, skip_reason=None, known=None):
    """Runs after the sync pass. `hidden` holds the keys Plane hides (409 on create, archived in the listing). `known` maps a key to its Plane item
    (the listing plus what this run created), so every line names the Plane key when an item exists. Mutates `counts`. A BudgetStop propagates."""
    for name in ("ticktick_completed", "ticktick_kept_open", "ticktick_complete_failed", "ticktick_phase_skipped"):
        counts.setdefault(name, 0)
    if skip_reason:
        counts["ticktick_phase_skipped"] += 1
        log_line(run, None, None, "phase-skipped:%s" % skip_reason)
        return
    only = list_filter()
    denied = False
    for key, rec in scope.records.items():
        if only is not None and rec.get("list") not in only:
            counts["ticktick_kept_open"] += 1
            unfile(plane, project, (known or {}).get(key))
            log_line(run, rec["key"], plane_key(project, (known or {}).get(key)), "kept_open:list-not-in-scope")
            continue
        tid = rec["key"]
        reason = rec.get("tt_keep") or ("label-not-on-board" if project.lacks(desired_labels(rec) - set(SRC_LABELS.values())) else None)
        key_name = plane_key(project, (known or {}).get(key))
        if reason:
            counts["ticktick_kept_open"] += 1
            unfile(plane, project, (known or {}).get(key))
            log_line(run, tid, key_name, "kept_open:%s" % reason)
            continue
        result = None
        if key in hidden:
            result = "complete_failed:plane-hidden"
        elif denied:
            result = "complete_failed:ticktick-write-denied"   # no Plane read, no label, no TickTick call once the token is known unable to write
        else:
            item, result = read_back(plane, project, rec)
            if item is not None:
                key_name = plane_key(project, item) or key_name
                result = file_and_complete(plane, project, adapter, rec, item)
                denied = result in ("complete_failed:ticktick-http-401", "complete_failed:ticktick-http-403")
        if result == "completed":
            counts["ticktick_completed"] += 1
        else:
            counts["ticktick_complete_failed"] += 1
        log_line(run, tid, key_name, result)


def unfile(plane, project, item):
    """Takes `ticktick-filed` off an item whose task is open and now kept open, for a keep reason (the owner reopened it and gave it a due date, reminder or repeat) or
    because it is outside the list scope (reopened, or moved to another list), so completing it in TickTick later still closes the item. No call when the item does
    not carry the label. The listing copy can be stale (this run's sync pass may just have
    patched the item's labels), so the labels are read fresh from Plane before the PATCH; a PATCH built from the stale copy would undo the sync's own list and tag labels.
    Best effort: a failure is retried by the next run; a BudgetStop propagates."""
    if not item:
        return
    wanted = project.label_id.get(FILED_LABEL)
    if wanted is None or wanted not in (item.get("labels") or []):
        return
    try:
        fresh = plane.get_issue(project.id, item["id"])
        labels = list(fresh.get("labels") or []) if isinstance(fresh, dict) else None
        if labels is None or wanted not in labels:
            return
        plane.patch_issue(project.id, item["id"], {"labels": [l for l in labels if l != wanted]})
    except BudgetStop:
        raise
    except Failure:
        pass
    else:
        item["labels"] = [l for l in labels if l != wanted]


def file_and_complete(plane, project, adapter, rec, item):
    """Check the ids, label the item `ticktick-filed` (once), then complete the task. Returns the result string.
    The label keeps the engine from closing the item when the task leaves the open list, so it must never outlive a failed completion: any failure after this call
    added the label takes it off again (best effort; a failed take-off is retried by the next run, which finds the label already there and completes or takes it off again)."""
    project_id = rec.get("tt_project_id")
    if not project_id:
        return "complete_failed:no-project-id"
    try:
        quote(project_id), quote(rec["key"])   # an unusable id is refused before anything is written
    except Failure as exc:
        return "complete_failed:%s" % exc.error_class
    before = list(item.get("labels") or [])
    added = False
    try:
        filed = project.ensure_labels({FILED_LABEL})
        if not filed:
            return "complete_failed:label"
        wanted = filed[0]
        if wanted not in before:   # if it is already there, an earlier run's take-off failed: this run takes it off too on a failure
            plane.patch_issue(project.id, item["id"], {"labels": before + [wanted]})
            added = True
    except BudgetStop:
        raise
    except Failure:
        return "complete_failed:label"
    try:
        tt_complete(project_id, rec["key"], adapter.token)
    except TickTickHttp as exc:
        result = "complete_failed:ticktick-http-%s" % exc.status
    except Failure as exc:
        result = "complete_failed:%s" % exc.error_class
    else:
        return "completed"
    if wanted in before or added:
        try:
            plane.patch_issue(project.id, item["id"], {"labels": [l for l in before if l != wanted]})
        except BudgetStop:
            raise
        except Failure:
            pass
    return result

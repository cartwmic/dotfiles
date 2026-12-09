"""plane_sync_ticktick: the TickTick adapter of plane-sync. Read only: GET requests with an OAuth bearer token, no POST of any kind, no sign-in, no refresh grant. The one
TickTick write (completing a task after its Plane item is read back) lives in plane_sync_ticktick_complete; the token needs scopes tasks:read and tasks:write.

TickTick has no password login for the owner (Google sign-in only), so the Open API with an OAuth access token is the only way in. The token lives in 1Password item
developer/TickTick, concealed field `access_token` (owner-run steps: docs/plane-sync.md). It is read through op_read_cached.sh (12 h cache). On a 401 the cache is bypassed
once (`--refresh`) and the call retried once; a second 401 is `ticktick-auth` (the owner re-issues the token; the docs give no refresh grant and no lifetime).
Only an explicitly empty token (PLANE_SYNC_TICKTICK_TOKEN="" in the environment) or the first-ever 1Password read answering exit 66 (nothing cached on this host and
`op` says the item or field does not exist: the field is not set yet) is `skipped-unconfigured`. Every other secret failure (75 outage or timeout, 77 credential refused,
69 no service-account token, 2, 1, the helper missing or hanging) and any failure of the re-read after a 401 is a real failure: `failed`, exit 1, never a skip. So a first
read made during a 1Password outage fails closed instead of reading as "not configured" (op_read_cached.sh's exit codes: its header).

The API facts below came from secondary sources (the official page was not reachable when this was written); `plane-sync ticktick --probe` is the authority and prints what
really answers. It ran against the live Open API on 2026-12-04 (22:03Z): GET /open/v1/project and GET /open/v1/project/{id}/data answered, the Inbox was reachable, 2 projects and
9 undone tasks were read, every status was 0 and the timestamp fields were createdTime and modifiedTime. That matches the fixtures; the probe reads only undone tasks, so status 2,
-1 and completedTime are still fixture-only (a completed task is looked up per project only when one leaves the open listing). Endpoints: GET /open/v1/project (lists), GET /open/v1/project/{id}/data (the project and its undone tasks), GET /open/v1/project/{p}/task/{t} (one task;
404 when it is gone). Task fields used: id, projectId, title, content or desc, dueDate, status (0 open, 2 completed; -1 is read as an explicit cancellation if it ever
appears), tags, createdTime and modifiedTime (when present).

Inbox: `GET /open/v1/project/inbox/data` is tried first; if it fails, the optional 1Password field `inbox_project_id` is tried; if neither works the scope names
`ticktick-inbox:unreachable` in `skipped` and the summary says Inbox tasks are not mirrored. Never silent.

Completion vs vanish: an item that left the undone listing is looked up per project; completed -> Done, status -1 -> Cancelled, 404 everywhere -> stays open and is
labelled upstream-vanished (absence alone never closes anything).
"""
import json
import os
import urllib.error
import urllib.request

from plane_sync_engine import Incomplete, Resolution, Scope
from plane_sync_model import OPEN_GROUPS
from plane_sync_plane import Failure, op_read

DEFAULT_BASE = "https://api.ticktick.com"
TOKEN_REF = "op://developer/TickTick/access_token"
INBOX_REF = "op://developer/TickTick/inbox_project_id"
COMPLETED = (1, 2)
CANCELLED = (-1,)
TIMEOUT_SECONDS = 30


class NotConfigured(Exception):
    """No token in 1Password yet: the source is skipped, not failed."""


class TickTickHttp(Exception):
    def __init__(self, status):
        super().__init__("ticktick-http-%s" % status)
        self.status = status


def base():
    return os.environ.get("PLANE_SYNC_TICKTICK_BASE", DEFAULT_BASE).rstrip("/")


def tt_get(path, token):
    """The one function that talks to TickTick: a GET with a bearer token. Returns parsed JSON; raises TickTickHttp for an HTTP status."""
    request = urllib.request.Request(base() + path, headers={"Authorization": "Bearer " + token, "Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise TickTickHttp(exc.code)
    except (urllib.error.URLError, OSError, ValueError):
        raise TickTickHttp("unreachable")
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        raise TickTickHttp("bad-json")


def read_token(refresh=False):
    env = os.environ.get("PLANE_SYNC_TICKTICK_TOKEN")
    if env is not None and not refresh:
        if not env.strip():
            raise NotConfigured("ticktick-not-configured")
        return env.strip()
    try:
        return op_read(TOKEN_REF, refresh=refresh)
    except Failure as exc:
        # Exit 66 on the first read: nothing cached and `op` says the item or field does not exist, so it is not set up yet. Anything else (75 outage or timeout, 77 credential
        # refused, 69 no service-account token, 2 usage, 1 empty answer, 137 timeout, no status when the helper is missing or hangs) is a real failure, and so is any failure of a
        # refresh read: a token was already held, the owner did set it up.
        if exc.status == 66 and not refresh:
            raise NotConfigured("ticktick-not-configured")
        raise


def keep_reason(task):
    """Why an open task is not completed once filed, or None: a repeat rule, a reminder or a due date. Those three only."""
    if task.get("repeatFlag"):
        return "repeat"
    if task.get("reminders"):
        return "reminder"
    if task.get("dueDate"):
        return "due-date"
    return None


def normalize_ticktick(task, list_name, project_id):
    status = task.get("status", 0)
    closed = status != 0
    return {"tt_keep": keep_reason(task), "tt_project_id": None, "source": "ticktick", "key": str(task["id"]), "title": task.get("title") or "", "body": task.get("content") or task.get("desc") or "",
            "url": "https://ticktick.com/webapp/#p/%s/tasks/%s" % (task.get("projectId") or project_id, task["id"]),
            "created_at": task.get("createdTime"), "updated_at": task.get("modifiedTime"), "state": "closed" if closed else "open",
            "close_reason": ("not_planned" if status in CANCELLED else "completed") if closed else "none", "labels": sorted(set(task.get("tags") or [])),
            "due": task.get("dueDate"), "list": list_name, "extra_labels": []}


class TickTick:
    name = "ticktick"
    project_ident = "TT"
    sources = ("ticktick",)
    filed_label = "ticktick-filed"   # an item with this label was completed in TickTick on purpose: it leaves the open listing without closing the Plane item
    skip_vanished_lookups = True   # an item already labelled upstream-vanished costs no per-list lookups on later runs (it comes back only through the open listing)

    def __init__(self):
        self.lookups = 0
        self.refreshed = False
        self.token = None
        self.projects = []          # [(id, name)] read by fetch, used by resolve
        self.inbox_id = None

    # -- transport with the one-shot token refresh ---------------------------------------------------------------------------------------------------------

    def get(self, path):
        if self.token is None:
            self.token = read_token()
        try:
            return tt_get(path, self.token)
        except TickTickHttp as exc:
            if exc.status != 401:
                raise
        if self.refreshed:
            raise Failure("ticktick-auth")
        self.refreshed = True
        try:
            self.token = read_token(refresh=True)
        except NotConfigured:   # defensive: read_token never skips a refresh read, but a 401 with a held token is never "unconfigured"
            raise Failure("ticktick-auth")
        try:
            return tt_get(path, self.token)
        except TickTickHttp as exc:
            if exc.status == 401:
                raise Failure("ticktick-auth")
            raise

    def checked(self, path):
        """get() with every non-auth HTTP error turned into an incomplete fetch."""
        try:
            return self.get(path)
        except TickTickHttp as exc:
            raise Incomplete("ticktick-http-%s" % exc.status)

    def configured(self):
        """Raises NotConfigured when there is no token; reads nothing else."""
        if self.token is None:
            self.token = read_token()

    # -- scope ---------------------------------------------------------------------------------------------------------------------------------------------

    def inbox(self, skipped):
        """The Inbox project id when reachable, else None (and the skip is named). Literal `inbox` first, then the owner-supplied field."""
        candidates = ["inbox"]
        try:
            supplied = op_read(INBOX_REF) if "PLANE_SYNC_TICKTICK_INBOX" not in os.environ else os.environ["PLANE_SYNC_TICKTICK_INBOX"]
            if supplied.strip() and supplied.strip() != "inbox":
                candidates.append(supplied.strip())
        except Failure:
            pass
        for candidate in candidates:
            try:
                self.get("/open/v1/project/%s/data" % candidate)
                return candidate
            except TickTickHttp as exc:
                if exc.status in (400, 403, 404):
                    continue
                raise Incomplete("ticktick-http-%s" % exc.status)
        skipped.append("ticktick-inbox:unreachable")
        return None

    def fetch(self):
        self.configured()
        listed = self.checked("/open/v1/project")
        if not isinstance(listed, list):
            raise Incomplete("ticktick-bad-answer")
        self.projects = [(str(p["id"]), p.get("name") or "") for p in listed if p.get("id") and not p.get("closed")]
        skipped = []
        inbox = self.inbox(skipped)
        sources = list(self.projects) + ([(inbox, "Inbox")] if inbox and inbox not in {pid for pid, _ in self.projects} else [])
        self.inbox_id = inbox
        records = {}
        for pid, name in sources:
            data = self.checked("/open/v1/project/%s/data" % pid)
            for task in (data or {}).get("tasks") or []:
                if task.get("status", 0) == 0 and task.get("id"):
                    rec = normalize_ticktick(task, name, pid)
                    real = str(task.get("projectId") or ((data or {}).get("project") or {}).get("id") or "")
                    rec["tt_project_id"] = real if real and real != "inbox" else None   # never the literal `inbox` alias
                    records[("ticktick", rec["key"])] = rec
        scope = Scope(records, (), skipped)
        scope.project_ids = [pid for pid, _ in sources]
        scope.project_names = dict(sources)
        return scope

    def needs_resolution(self, key, group, scope):
        return group in OPEN_GROUPS

    def resolve(self, candidates, scope, taken):
        ids = getattr(scope, "project_ids", [pid for pid, _ in self.projects])
        names = getattr(scope, "project_names", dict(self.projects))
        for item, is_open in candidates:
            found = None
            for pid in ids:
                self.lookups += 1
                try:
                    found = (pid, self.get("/open/v1/project/%s/task/%s" % (pid, item["external_id"])))
                except TickTickHttp as exc:
                    if exc.status == 404:
                        continue
                    raise Incomplete("ticktick-http-%s" % exc.status)
                if found[1]:
                    break
                found = None
            if found is None:
                yield Resolution("vanished", item)
                continue
            pid, task = found
            rec = normalize_ticktick(task, names.get(pid, ""), pid)
            yield Resolution("closed" if rec["state"] == "closed" else "present", item, rec)


def probe():
    """Read-only capability report: which endpoints answer, task counts, which timestamp fields and statuses exist, the Inbox outcome. Writes nothing anywhere."""
    adapter = TickTick()
    adapter.configured()
    report = {"endpoints": {}, "projects": 0, "tasks": 0, "timestamp_fields": [], "statuses": [], "inbox": None, "task_fields": {}}
    scope = adapter.fetch()
    report["endpoints"] = {"project": True, "project/{id}/data": True}
    report["projects"] = len(adapter.projects)
    report["tasks"] = len(scope.records)
    report["inbox"] = "reachable" if adapter.inbox_id else "unreachable"
    fields, statuses, present = set(), set(), {}
    for pid in scope.project_ids:
        for task in (adapter.checked("/open/v1/project/%s/data" % pid) or {}).get("tasks") or []:
            fields |= {f for f in ("createdTime", "modifiedTime", "completedTime") if task.get(f)}
            statuses.add(task.get("status"))
            for field, value in task.items():   # keys and counts only, never values
                if value not in (None, "", [], {}):
                    present[field] = present.get(field, 0) + 1
    report["timestamp_fields"], report["statuses"] = sorted(fields), sorted(s for s in statuses if s is not None)
    report["task_fields"] = dict(sorted(present.items()))
    report["skipped"] = scope.skipped
    return report

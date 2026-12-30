"""plane_sync_plane: the Plane REST client of plane-sync (public API v1, X-API-Key), its request pacing, its budget and its secret reader.

Plane CE 1.5.1 answers 60 requests a minute (x-ratelimit-remaining and x-ratelimit-reset headers). This client paces itself to PACE_RPM requests a minute so the
interactive tools (plane-mcp, plane-item) sharing the key keep headroom. A 429 waits for Retry-After, else for X-RateLimit-Reset (an epoch); a second 429 for the same
request ends the pass as a budget stop with error_class rate-limited. Every wait is checked against the run budget first.

Environment (the tests use these): PLANE_BASE_URL, PLANE_WORKSPACE_SLUG (default personal), PLANE_API_KEY (skips 1Password), PLANE_SYNC_OP_HELPER,
PLANE_SYNC_PACE_RPM (0 = no pacing).
"""
import http.client
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE = "https://plane.internal.cartwmic.com"
DEFAULT_OP_HELPER = "~/.local/user_scripts/op_read_cached.sh"
OP_PLANE_KEY = "op://developer/Plane API token/credential"
PACE_RPM = 40
TIMEOUT_SECONDS = 30
PAGE_SIZE = 100
LABEL_COLOUR = "#7d8590"
MAX_RETRY_WAIT = 120


class Failure(Exception):
    """A call or a secret failed. `error_class` is a short label safe to log; `status` the HTTP status when there was one; `body` what Plane answered (parsed, never logged)."""

    def __init__(self, error_class, message=None, status=None, body=None):
        super().__init__(message or error_class)
        self.error_class = error_class
        self.status = status
        self.body = body


class BudgetStop(Exception):
    """The run budget (or a second 429) ended the pass. `error_class` is `budget` or `rate-limited`."""

    def __init__(self, error_class="budget"):
        super().__init__(error_class)
        self.error_class = error_class


class Clock:
    """Time and sleep in one place so the tests run in microseconds."""

    def monotonic(self):
        return time.monotonic()

    def wall(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)


class Budget:
    def __init__(self, seconds, clock=None):
        self.clock = clock or Clock()
        self.deadline = self.clock.monotonic() + seconds

    def remaining(self):
        return self.deadline - self.clock.monotonic()

    def exhausted(self):
        return self.remaining() <= 0

    def wait(self, seconds, error_class="budget"):
        """Sleep, or stop the pass when the sleep would end after the deadline."""
        if seconds <= 0:
            return
        if seconds >= self.remaining():
            raise BudgetStop(error_class)
        self.clock.sleep(seconds)


class Pacer:
    """A token bucket: `rpm` requests a minute, bursts of at most 10."""

    def __init__(self, rpm, clock):
        self.rate = rpm / 60.0 if rpm else 0
        self.capacity = float(min(10, rpm)) if rpm else 0
        self.tokens = self.capacity
        self.clock = clock
        self.at = clock.monotonic()

    def wait(self, budget):
        if not self.rate:
            return
        now = self.clock.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens < 1:
            budget.wait((1 - self.tokens) / self.rate)
            now = self.clock.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.at) * self.rate)
            self.at = now
        self.tokens -= 1


def quote(segment):
    text = str(segment)
    if text in ("", ".", ".."):
        raise Failure("bad-path", "refusing to put %r in a Plane API path" % text)
    return urllib.parse.quote(text, safe="")


def op_read(ref, refresh=False):
    """The one place a secret is read: ~/.local/user_scripts/op_read_cached.sh (12 h cache), `--refresh` to bypass the cache once. Raises Failure
    secret-unavailable:<item name> on any failure, with the helper's exit code in `status` (66 missing item or field, 77 credential refused, 75 outage or timeout, 69 no service-account token,
    see op_read_cached.sh's header; no status when the helper is missing or hangs). The value is never printed or logged."""
    helper = os.path.expanduser(os.environ.get("PLANE_SYNC_OP_HELPER", DEFAULT_OP_HELPER))
    item = ref.split("/")[3] if ref.count("/") >= 3 else "secret"
    argv = [helper] + (["--refresh"] if refresh else []) + [ref]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise Failure("secret-unavailable:%s" % item)
    if done.returncode != 0 or not done.stdout.strip():
        raise Failure("secret-unavailable:%s" % item, status=done.returncode)
    return done.stdout.strip()


class Plane:
    def __init__(self, base=None, workspace=None, key=None, budget=None, clock=None, rpm=None):
        self.base = (base or os.environ.get("PLANE_BASE_URL") or DEFAULT_BASE).rstrip("/")
        self.workspace = workspace or os.environ.get("PLANE_WORKSPACE_SLUG", "personal")
        self.key = key or os.environ.get("PLANE_API_KEY") or op_read(OP_PLANE_KEY)
        self.clock = clock or Clock()
        self.budget = budget or Budget(10 ** 9, self.clock)
        if rpm is None:
            rpm = int(os.environ.get("PLANE_SYNC_PACE_RPM", PACE_RPM))
        self.pacer = Pacer(rpm, self.clock)
        self.requests = 0
        self.writes = 0

    # -- transport ---------------------------------------------------------------------------------------------------------------------------------------

    def _http(self, method, path, body):
        headers = {"Accept": "application/json", "X-API-Key": self.key}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.headers, exc.read()
            finally:
                exc.close()
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
            raise Failure("plane-unreachable")

    def _wait_after_429(self, headers):
        """Seconds to wait: Retry-After, else X-RateLimit-Reset (an epoch) minus now, plus one second; at least 1, at most MAX_RETRY_WAIT."""
        after = headers.get("Retry-After")
        reset = headers.get("X-RateLimit-Reset")
        try:
            if after is not None:
                wait = float(after)
            elif reset is not None:
                wait = float(reset) - self.clock.wall() + 1
            else:
                wait = 5
        except ValueError:
            wait = 5
        return min(max(wait, 1), MAX_RETRY_WAIT)

    def request(self, method, path, body=None):
        for attempt in (0, 1):
            if self.budget.exhausted():
                raise BudgetStop("budget")
            self.pacer.wait(self.budget)
            status, headers, raw = self._http(method, path, body)
            self.requests += 1
            if status == 429:
                if attempt == 1:
                    raise BudgetStop("rate-limited")
                self.budget.wait(self._wait_after_429(headers), "rate-limited")
                continue
            break
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        if status >= 400:
            raise Failure("plane-http-%d" % status, "%s %s answered %d" % (method, path.split("?")[0], status), status, parsed)
        if method != "GET":
            self.writes += 1
        return parsed

    # -- paths -------------------------------------------------------------------------------------------------------------------------------------------

    def project_path(self, project_id, tail=""):
        return "/api/v1/workspaces/%s/projects/%s/%s" % (quote(self.workspace), quote(project_id), tail)

    @staticmethod
    def results(page):
        if isinstance(page, dict):
            page = page.get("results", [])
        if not isinstance(page, list):
            raise Failure("plane-bad-answer")
        return page

    # -- reads -------------------------------------------------------------------------------------------------------------------------------------------

    def projects(self):
        found = self.results(self.request("GET", "/api/v1/workspaces/%s/projects/" % quote(self.workspace)))
        return {str(p.get("identifier", "")).upper(): p for p in found}

    def paged(self, project_id, tail):
        cursor, seen, out = None, set(), []
        while True:
            query = {"per_page": PAGE_SIZE}
            if cursor:
                query["cursor"] = cursor
            page = self.request("GET", self.project_path(project_id, "%s?%s" % (tail, urllib.parse.urlencode(query))))
            out.extend(self.results(page))
            cursor = page.get("next_cursor") if isinstance(page, dict) and page.get("next_page_results") else None
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        return out

    def issues(self, project_id):
        """Every item of the project, read page by page (one request per 100 items). Zero per-item reads."""
        return self.paged(project_id, "issues/")

    def get_issue(self, project_id, issue_id):
        return self.request("GET", self.project_path(project_id, "issues/%s/" % quote(issue_id)))

    def find_by_external(self, project_id, source, external_id):
        """The item with this external source and id, archived ones included (the list hides them, this lookup does not: Plane CE 1.5.1 answers the item with
        `archived_at` set, probed 2026-12-04), or None when there is none (404). One GET; never writes."""
        query = urllib.parse.urlencode({"external_source": source, "external_id": external_id})
        try:
            found = self.request("GET", self.project_path(project_id, "issues/?%s" % query))
        except Failure as exc:
            if exc.status == 404:
                return None
            raise
        if isinstance(found, dict) and "results" in found:
            found = next((i for i in found["results"] if (i.get("external_source"), i.get("external_id")) == (source, external_id)), None)
        return found if isinstance(found, dict) and found.get("id") else None

    # -- writes ------------------------------------------------------------------------------------------------------------------------------------------

    def create_issue(self, project_id, payload):
        return self.request("POST", self.project_path(project_id, "issues/"), payload)

    def patch_issue(self, project_id, issue_id, payload):
        return self.request("PATCH", self.project_path(project_id, "issues/%s/" % quote(issue_id)), payload)

    def add_link(self, project_id, issue_id, url):
        return self.request("POST", self.project_path(project_id, "issues/%s/links/" % quote(issue_id)), {"url": url, "title": "upstream"})

    def add_comment(self, project_id, issue_id, text_html):
        return self.request("POST", self.project_path(project_id, "issues/%s/comments/" % quote(issue_id)), {"comment_html": text_html})


class Project:
    """One destination project: its id, its states (by group) and its labels (name to id), read once and created lazily."""

    def __init__(self, plane, info):
        self.plane = plane
        self.id = info["id"]
        self.identifier = info.get("identifier")
        states = plane.results(plane.request("GET", plane.project_path(self.id, "states/")))
        self.group_by_state = {s["id"]: s.get("group") for s in states}
        self.states = states
        labels = plane.paged(self.id, "labels/")
        self.label_id = {l["name"]: l["id"] for l in labels}
        self.label_name = {l["id"]: l["name"] for l in labels}
        self.labels_left_out = set()

    def group(self, state_id):
        return self.group_by_state.get(state_id, "backlog")

    def state_for(self, group):
        """The id of the first state in the group; `unstarted` falls back to `backlog`. None when the project has none."""
        order = {"completed": ("completed",), "cancelled": ("cancelled",), "unstarted": ("unstarted", "backlog"), "open": ("backlog", "unstarted")}[group]
        for wanted in order:
            for s in self.states:
                if s.get("group") == wanted:
                    return s["id"]
        return None

    def lacks(self, names):
        """The names this project has no label for."""
        return set(names) - set(self.label_id)

    def ensure_labels(self, names, create=True):
        """Label ids for the names, creating the missing ones (one POST each) unless create is False (dry run: the missing ones are left out).
        A name this account may not create (403) is left out, asked for once per run, and kept in `labels_left_out` for the run log."""
        ids = []
        for name in sorted(names):
            if name not in self.label_id and name not in self.labels_left_out and create:
                try:
                    made = self.plane.request("POST", self.plane.project_path(self.id, "labels/"), {"name": name, "color": LABEL_COLOUR})
                except Failure as exc:
                    if exc.status != 403:
                        raise
                    self.labels_left_out.add(name)
                    continue
                self.label_id[name] = made["id"]
                self.label_name[made["id"]] = name
            if name in self.label_id:
                ids.append(self.label_id[name])
        return ids

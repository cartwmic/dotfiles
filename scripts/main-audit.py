#!/usr/bin/env python3
"""Read-only, model-free audit of main, with four commands.

`collect` takes a raw snapshot of first-parent updates on main: GitHub GETs, git reads, gate reads and byte
copies of the journal and waiver source. `check` judges that snapshot offline. It contacts nothing.
`live-hash` compares the live files in the home folder with what chezmoi would write from origin/main. It
fetches origin/main (unless --no-fetch) and reads files; it contacts nothing else and makes no model calls.
`repo-settings` reads a GitHub repository's live settings through `gh` and compares them with expected.toml.
Design: docs/main-audit.md.

Exit: 0 clean and complete; 1 any discrepancy; 2 incomplete or unverified; 3 usage error, or a snapshot
file missing, altered or unlisted (each one is logged before the exit).
"""

import argparse
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
import urllib.parse
import uuid

API = "2022-11-28"
PLANE_CLIENT_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "plane-sync")
SHA = re.compile(r"^[0-9a-f]{40}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
NOTICE = re.compile(r"^More runs follow: pass --before (\S+) for the next page\.$")
PLANE_KEY = re.compile(r"[A-Z][A-Z0-9]*-\d+")
EXIT_OK, EXIT_DISC, EXIT_INC, EXIT_USAGE = 0, 1, 2, 3

DISCREPANCY = {
    "uncovered-update", "link-mismatch", "stale-approval", "record-mismatch", "content-mismatch",
    "foreign-status", "forged-record", "missing-required-status", "missing-waiver", "invalid-waiver",
    "waiver-reuse", "contract-mismatch", "plane-key-conflict", "deployment-regression", "premature-closure",
}
INCOMPLETE = {"incomplete", "tip-moved", "range-unbound", "producer-unverified", "ambiguous"}
COUNT_OF = {
    "uncovered-update": "uncovered", "stale-approval": "stale", "waiver-reuse": "waiver_reuse",
    "foreign-status": "foreign", "forged-record": "forged", "live-unverified": "outstanding_live",
    "deployment-regression": "deployment_regression", "premature-closure": "premature_closure",
}
COUNT_KEYS = ["discrepancies", "uncovered", "stale", "unverified", "waiver_reuse", "foreign", "forged",
              "outstanding_live", "deployment_regression", "premature_closure", "incomplete"]
RECORD_KEYS = ["head", "baseSha", "intentSha", "approvedIntentSha", "reviews", "outcome", "planeItem"]


class Usage(Exception):
    pass


def stamp(dt=None):
    dt = dt or datetime.datetime.now(datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(s):
    return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def sha_bytes(b):
    return hashlib.sha256(b).hexdigest()


def rb(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def jload(path):
    """A parsed JSON object, or None when the file is absent, unparsable or not an object. Every reader here
    expects an object, so a list or scalar is read exactly like an unreadable file, never a crash."""
    raw = rb(path)
    if raw is None:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def write_json(path, obj):
    write_bytes(path, (json.dumps(obj, indent=1, sort_keys=True) + "\n").encode())


def sh(cmd, timeout=900):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, b"", str(e).encode()


def gh_get(path):
    """GET one REST page with headers (-i). Returns (status, headers, body)."""
    code, out, _ = sh(["gh", "api", "-i", "-H", f"X-GitHub-Api-Version: {API}", path])
    cut, skip = out.find(b"\r\n\r\n"), 4
    if cut < 0:
        cut, skip = out.find(b"\n\n"), 2
    if cut < 0:
        return None, {}, b""
    lines = out[:cut].decode("latin-1").splitlines()
    status = None
    if lines and lines[0].startswith("HTTP/"):
        parts = lines[0].split()
        if len(parts) > 1 and parts[1].isdigit():
            status = int(parts[1])
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, out[cut + skip:]


def gh_pages(path):
    """Follow Link rel=next. Returns (pages, error). Each page: {link, items}."""
    pages = []
    for page in range(1, 51):
        status, headers, body = gh_get(f"{path}?per_page=100&page={page}")
        if status != 200:
            return pages, f"http {status}"
        try:
            data = json.loads(body)
        except ValueError:
            return pages, "unparsable page"
        link = headers.get("link")
        pages.append({"link": link, "items": data if isinstance(data, list) else []})
        if not link or 'rel="next"' not in link:
            return pages, None
    return pages, "page cap reached"


def pages_complete(obj):
    if not isinstance(obj, dict) or obj.get("api_version") != API:
        return False
    pages = obj.get("pages")
    if not isinstance(pages, list) or not pages:
        return False
    if not all(isinstance(pg, dict) and isinstance(pg.get("items"), list)
               and all(isinstance(i, dict) for i in pg["items"]) for pg in pages):
        return False
    last = pages[-1].get("link")
    return not (last and 'rel="next"' in last)


def page_items(obj):
    """Every object item on the pages of a GitHub read. A malformed page adds nothing; its read is already incomplete."""
    pages = obj.get("pages") if isinstance(obj, dict) else None
    if not isinstance(pages, list):
        return []
    return [i for pg in pages if isinstance(pg, dict) and isinstance(pg.get("items"), list)
            for i in pg["items"] if isinstance(i, dict)]


def ls_main(url):
    code, out, _ = sh(["git", "ls-remote", url, "refs/heads/main"])
    if code:
        return None
    parts = out.decode(errors="replace").split()
    return parts[0] if parts and SHA.match(parts[0]) else None


# ---------------------------------------------------------------- collect

def slim_pull(i):
    base = i.get("base") or {}
    return {"number": i.get("number"), "merged_at": i.get("merged_at"),
            "merge_commit_sha": i.get("merge_commit_sha"),
            "base": {"ref": base.get("ref"), "repo": {"full_name": ((base.get("repo") or {}).get("full_name"))}}}


def slim_status(i):
    c = i.get("creator") or {}
    return {"id": i.get("id"), "state": i.get("state"), "context": i.get("context"),
            "created_at": i.get("created_at"), "creator": {"id": c.get("id"), "login": c.get("login")}}


def snapshot_files(snap):
    """Every snapshot file's relative path, except the manifest and the git object store. collect and check share it."""
    out = []
    for root, dirs, names in os.walk(snap):
        dirs[:] = [d for d in dirs if d != "git.git"]
        for name in names:
            rel = os.path.relpath(os.path.join(root, name), snap)
            if rel != "manifest.json":
                out.append(rel)
    return out


def copy_log(snap, source, name, path, fail):
    """Keep a rotating or unreadable source incomplete without losing the other checks."""
    meta = {"path": path or None, "exists": False, "size_before": None, "size_after": None, "siblings": []}
    if path:
        try:
            with open(path, "rb") as stream:
                before = os.fstat(stream.fileno())
                data = stream.read()
            after = os.stat(path)
            meta.update(exists=True, size_before=before.st_size, size_after=after.st_size,
                        siblings=sorted(os.listdir(os.path.dirname(path) or ".")))
            if not os.path.samestat(before, after):
                fail(source, "file", "source replaced during read")
        except OSError as exc:
            fail(source, "file", type(exc).__name__)
        else:
            write_bytes(os.path.join(snap, source, name), data)
    write_json(os.path.join(snap, source, "file.json"), meta)


def slim_activity(a):
    return {"id": a.get("id"), "field": a.get("field"), "new_identifier": a.get("new_identifier"),
            "created_at": a.get("created_at")}


def collect_plane(snap, keys, fail):
    """Read-only Plane GETs through the existing plane-sync client: project states and paginated activities.
    An unavailable client, project, item or page is a failed read, so its checks stay unverified."""
    if not keys:
        return
    try:
        if PLANE_CLIENT_DIR not in sys.path:
            sys.path.insert(0, PLANE_CLIENT_DIR)
        import plane_sync_plane
        client = plane_sync_plane.Plane()
        projects = client.projects()
    except Exception as e:  # no client, no key or no network: every key stays unverified
        for key in sorted(keys):
            fail("plane", key, f"client unavailable: {type(e).__name__}")
        return
    cache = {}  # one states read and one issues read per project, not per key
    for key in sorted(keys):
        ident, _, num = key.rpartition("-")
        proj = projects.get(ident.upper())
        if proj is None or not num.isdigit():
            fail("plane", key, "project or number not found")
            continue
        pid = proj.get("id")
        try:
            if pid not in cache:
                cache[pid] = (list(client.results(client.request("GET", client.project_path(pid, "states/")))),
                              list(client.issues(pid)))
            states, items = cache[pid]
        except Exception as e:
            fail("plane", key, f"read failed: {type(e).__name__}")
            continue
        found = [i for i in items if str(i.get("sequence_id")) == num]
        if len(found) != 1:
            fail("plane", key, "work item not found exactly once")
            continue
        iid = found[0].get("id")
        pages, cursor, seen, complete = [], None, set(), False
        try:
            for _ in range(50):
                q = {"per_page": 100}
                if cursor:
                    q["cursor"] = cursor
                page = client.request("GET", client.project_path(
                    pid, "issues/%s/activities/?%s" % (iid, urllib.parse.urlencode(q))))
                # Stored raw: only an explicit false completes a read; a missing or non-boolean value stays incomplete.
                raw_more = page.get("next_page_results") if isinstance(page, dict) else None
                more = raw_more if isinstance(raw_more, bool) else None
                nxt = page.get("next_cursor") if isinstance(page, dict) else None
                pages.append({"results": [slim_activity(a) for a in client.results(page)],
                              "next_page_results": more, "next_cursor": nxt})
                if more is False:
                    complete = True
                    break
                if more is not True or not nxt or nxt in seen:
                    break
                seen.add(nxt)
                cursor = nxt
        except Exception as e:
            fail("plane", key, f"activity read failed: {type(e).__name__}")
        write_json(os.path.join(snap, "plane", f"{key}.json"), {
            "states": [{"id": s.get("id"), "group": s.get("group")} for s in states], "pages": pages})
        if not complete:
            fail("plane", key, "activity pages incomplete")


def collect(a):
    if not REPO.match(a.repo):
        raise Usage("--repo must be owner/name")
    if not SHA.match(a.base) or not SHA.match(a.tip):
        raise Usage("--base and --tip must be full 40-character lowercase SHAs")
    snap = os.path.abspath(a.out)
    if os.path.exists(snap) and os.listdir(snap):
        raise Usage("--out must be a new or empty directory")
    os.makedirs(snap, mode=0o700, exist_ok=True)
    os.chmod(snap, 0o700)
    started = stamp()
    failed = []

    def fail(source, key, reason):
        failed.append({"source": source, "key": key, "reason": reason})

    url = f"https://github.com/{a.repo}.git"
    gitdir = os.path.join(snap, "git.git")
    before = ls_main(url)
    code, _, _ = sh(["git", "clone", "--bare", "--quiet", url, gitdir])
    if code:
        print("collect: git clone failed; no manifest written (check will report incomplete)", file=sys.stderr)
        return EXIT_INC
    after = ls_main(url)
    if after is None:
        fail("git", "ls-remote", "observed tip unreadable")
    g = ["git", f"--git-dir={gitdir}"]
    if after:
        code, _, _ = sh(g + ["fetch", "--quiet", "--no-tags", url, "+refs/heads/main:refs/audit/observed-main"])
        if code:
            fail("git", "fetch-observed", "fetch failed")
    code, out, _ = sh(g + ["rev-list", "--first-parent", "--parents", f"{a.base}..{after or a.tip}"])
    if code:
        fail("git", "rev-list", "range unreadable")
    updates = [ln.split() for ln in out.decode(errors="replace").splitlines() if ln.strip()]

    status, _, body = gh_get("/user")
    if status == 200:
        try:
            u = json.loads(body)
            write_json(os.path.join(snap, "github", "producer.json"),
                       {"id": u.get("id"), "login": u.get("login"), "api_version": API})
        except ValueError:
            fail("github", "user", "unparsable")
    else:
        fail("github", "user", f"http {status}")

    linked = {}
    for mm in updates:
        m = mm[0]
        pages, err = gh_pages(f"/repos/{a.repo}/commits/{m}/pulls")
        if err:
            fail("github", f"commit-pulls/{m}", err)
        write_json(os.path.join(snap, "github", "commit-pulls", f"{m}.json"),
                   {"api_version": API, "pages": [{"link": p["link"], "items": [slim_pull(i) for i in p["items"]]}
                                                  for p in pages]})
        for it in [slim_pull(i) for pg in pages for i in pg["items"]]:
            if it.get("merge_commit_sha") == m and it.get("number") is not None:
                linked.setdefault(it["number"], None)

    heads = set()
    for n in sorted(linked):
        status, _, body = gh_get(f"/repos/{a.repo}/pulls/{n}")
        if status != 200:
            fail("github", f"pulls/{n}", f"http {status}")
            continue
        try:
            d = json.loads(body)
        except ValueError:
            fail("github", f"pulls/{n}", "unparsable")
            continue
        body_text = d.get("body") or ""
        body_keys = sorted({k for ln in body_text.splitlines() if ln.lstrip().startswith("Plane:")
                            for k in PLANE_KEY.findall(ln)})
        head_sha = (d.get("head") or {}).get("sha")
        if not isinstance(head_sha, str) or not SHA.fullmatch(head_sha):
            fail("github", f"pulls/{n}", "invalid PR head")
            head_sha = None
        if head_sha:
            heads.add(head_sha)
        write_json(os.path.join(snap, "github", "pulls", f"{n}.json"), {
            "api_version": API, "number": n, "merged": d.get("merged"), "merged_at": d.get("merged_at"),
            "merge_commit_sha": d.get("merge_commit_sha"), "head": {"sha": head_sha},
            "base": {"ref": (d.get("base") or {}).get("ref"), "sha": (d.get("base") or {}).get("sha")},
            "html_url": d.get("html_url"), "body_keys": body_keys})
        linked[n] = d.get("html_url")
        code, _, _ = sh(g + ["fetch", "--quiet", "--no-tags", url, f"+refs/pull/{n}/head:refs/audit/pr/{n}"])
        if code:
            fail("git", f"pr-head/{n}", "fetch failed")
        if head_sha:
            pages, err = gh_pages(f"/repos/{a.repo}/commits/{head_sha}/statuses")
            if err:
                fail("github", f"statuses/{head_sha}", err)
            write_json(os.path.join(snap, "github", "statuses", f"{head_sha}.json"), {
                "api_version": API,
                "pages": [{"link": p["link"], "items": [slim_status(i) for i in p["items"]]} for p in pages]})

    all_run_ids = set()
    for n, prurl in sorted(linked.items()):
        if not prurl:
            fail("gate", f"list/{n}", "no PR detail")
            continue
        before_id = None
        page_outs = []
        for k in range(20):
            cmd = ["t3", "workflow", "list", "--subject", prurl, "--status", "completed", "--limit", "50", "--json"]
            if before_id:
                cmd += ["--before", before_id]
            code, out, err = sh(cmd)
            base = os.path.join(snap, "gate", "list", str(n), str(k))
            write_bytes(base + ".stdout", out)
            write_bytes(base + ".stderr", err)
            write_bytes(base + ".exit", f"{code}\n".encode())
            write_bytes(base + ".before", (before_id or "").encode())
            page_outs.append(out)
            lines = err.decode(errors="replace").splitlines()
            m_notice = NOTICE.match(lines[0]) if len(lines) == 1 else None
            if not m_notice:
                break
            before_id = m_notice.group(1)
        ids = set()
        for out_k in page_outs:
            try:
                for item in json.loads(out_k or b"[]"):
                    if isinstance(item, dict) and isinstance(item.get("runId"), str) and SAFE_ID.match(item["runId"]):
                        ids.add(item["runId"])
            except ValueError:
                pass
        all_run_ids.update(ids)
        for rid in sorted(ids):
            code, out, err = sh(["t3", "workflow", "show", rid, "--json"])
            base = os.path.join(snap, "gate", "runs", rid)
            write_bytes(base + ".stdout", out)
            write_bytes(base + ".stderr", err)
            write_bytes(base + ".exit", f"{code}\n".encode())

    rec_dirs = [d for d in os.environ.get("MAIN_AUDIT_RECORDS_DIR", "").split(os.pathsep) if d]
    if not rec_dirs:
        fail("records", "dirs", "MAIN_AUDIT_RECORDS_DIR not set")
    for index, d in enumerate(rec_dirs):
        try:
            names = sorted(os.listdir(d))
        except OSError:
            fail("records", str(index), "record directory unreadable")
            continue
        for name in names:
            if name.endswith(".json"):
                data = rb(os.path.join(d, name))
                try:
                    obj = json.loads(data or b"")
                except ValueError:
                    obj = None
                if isinstance(obj, dict) and obj.get("head") in heads:
                    # Do not overwrite a same-named record from another source.
                    dest = f"{index}-{name}" if len(rec_dirs) > 1 else name
                    write_bytes(os.path.join(snap, "records", dest), data)
    keys = set()
    for n in sorted(linked):
        keys.update((jload(os.path.join(snap, "github", "pulls", f"{n}.json")) or {}).get("body_keys") or [])
    live_urls = {u for u in linked.values() if u}
    for rid in sorted(all_run_ids):
        show = run_show(snap, rid)
        if show and (show["run"].get("result") or {}).get("prUrl") in live_urls:
            keys |= gate_plane_keys(show)
    collect_plane(snap, {k for k in keys if PLANE_KEY.fullmatch(k)}, fail)
    fail("contract", "*", "contract and deploy sources are not collected in this build")

    copy_log(snap, "waivers", "source.jsonl", os.environ.get("MAIN_AUDIT_WAIVER_SOURCE"), fail)

    end = ls_main(url)
    if end is None:
        fail("git", "ls-remote-end", "end tip unreadable")
    elif end != after:
        code, _, _ = sh(g + ["fetch", "--quiet", "--no-tags", url, "+refs/heads/main:refs/audit/observed-main"])
        if code:
            fail("git", "fetch-end", "fetch failed")
    after = end
    jpath = os.environ.get("MAIN_AUDIT_JOURNAL") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
        "agent-ops", "workflows.jsonl")
    copy_log(snap, "journal", "workflows.jsonl", jpath, fail)
    journal_read_at = stamp()

    files = {rel: sha_bytes(rb(os.path.join(snap, rel)) or b"") for rel in snapshot_files(snap)}
    manifest = {"schema": 1, "repo": a.repo, "base": a.base, "tip": a.tip,
                "tip_seen_before": before, "tip_seen_after": after, "captured_at": started,
                "record_dirs": rec_dirs, "journal_read_at": journal_read_at, "failed_reads": failed, "files": files}
    write_json(os.path.join(snap, "manifest.json"), manifest)
    print(f"collect: wrote {snap} ({len(files)} files, {len(failed)} failed reads)")
    return EXIT_OK


# ---------------------------------------------------------------- check

class Run:
    def __init__(self, root):
        self.id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
        self.dir = os.path.join(root, self.id)
        os.makedirs(self.dir, mode=0o700)
        self.t0 = time.time()
        self.started = stamp()
        self.events = []
        self.counts = dict.fromkeys(COUNT_KEYS, 0)

    def emit(self, sl, m, p, pr, check, kind, expected, observed, evidence):
        if kind == "ok":
            outcome = "ok"
        elif kind in DISCREPANCY:
            outcome = "discrepancy"
        elif kind in INCOMPLETE:
            outcome = "incomplete"
        else:
            outcome = "unverified"
        self.events.append({"run_id": self.id, "utc": stamp(), "slice": sl, "update": m, "parent": p,
                            "pr": pr, "check": check, "kind": kind, "outcome": outcome,
                            "expected": expected, "observed": observed, "evidence": list(evidence)})
        if outcome == "discrepancy":
            self.counts["discrepancies"] += 1
        elif outcome == "incomplete":
            self.counts["incomplete"] += 1
        elif outcome == "unverified":
            self.counts["unverified"] += 1
        if kind in COUNT_OF:
            self.counts[COUNT_OF[kind]] += 1


class Ctx:
    def __init__(self, snap, man, run, pin, producer_id, journal, waivers):
        self.snap = snap
        self.man = man
        self.files = man.get("files", {})
        self.run = run
        self.pin = pin
        self.journal = journal
        self.jrows = journal["rows"] if journal["ok"] else []
        # Foreign-status rows count even from an incomplete journal: a row that exists is evidence.
        self.foreign_rows = [r for r in journal.get("any_rows", []) if r.get("action") == "foreign-status"]
        self.repo = man.get("repo")


def gate_list_ids(snap, n):
    """Returns (ids, reason). reason is empty only when the list is complete."""
    ids = []
    base = os.path.join(snap, "gate", "list", str(n))
    k = 0
    expect_before = b""
    while True:
        pre = os.path.join(base, str(k))
        code = rb(pre + ".exit")
        if code is None:
            if k == 0:
                return ids, "no gate list captured"
            return ids, f"page {k} missing after notice"
        bef = rb(pre + ".before")
        if bef is None or bef.strip() != expect_before:
            return ids, f"page {k} cursor does not match the preceding notice"
        if code.strip() != b"0":
            return ids, f"page {k} exit {code.strip().decode(errors='replace')}"
        try:
            items = json.loads(rb(pre + ".stdout") or b"")
        except ValueError:
            return ids, f"page {k} unparsed"
        if not isinstance(items, list) or not all(
                isinstance(x, dict) and isinstance(x.get("runId"), str) and isinstance(x.get("startedAt"), str)
                for x in items):
            return ids, f"page {k} shape"
        ids += [x["runId"] for x in items]
        try:
            err_lines = (rb(pre + ".stderr") or b"").decode("utf-8").splitlines()
        except UnicodeDecodeError:
            return ids, f"page {k} stderr undecodable"
        if not err_lines:
            if len(items) >= 50:
                return ids, f"page {k} full with no notice"
            return ids, ""
        m_notice = NOTICE.match(err_lines[0]) if len(err_lines) == 1 else None
        if not m_notice:
            return ids, f"page {k} unknown stderr"
        if not items or items[-1]["runId"] != m_notice.group(1):
            return ids, f"page {k} notice id differs from last run"
        expect_before = m_notice.group(1).encode()
        k += 1


def run_show(snap, rid):
    if not SAFE_ID.match(rid):
        return None
    base = os.path.join(snap, "gate", "runs", rid)
    if (rb(base + ".exit") or b"").strip() != b"0":
        return None
    try:
        obj = json.loads(rb(base + ".stdout") or b"")
    except ValueError:
        return None
    if isinstance(obj, dict) and isinstance(obj.get("run"), dict) and isinstance(obj.get("steps"), list):
        return obj
    return None


def discover(snap, n, prurl):
    """Returns (complete, reason, matches). Matches are parsed runs of this PR's merge-gate."""
    ids, reason = gate_list_ids(snap, n)
    complete = reason == ""
    matches = []
    for rid in ids:
        show = run_show(snap, rid)
        if show is None or show["run"].get("runId") != rid:
            complete = False
            reason = reason or f"run {rid} unparsed"
            continue
        r = show["run"]
        res = r.get("result") or {}
        if r.get("workflow") == "merge-gate" and r.get("status") == "completed" \
                and res.get("prUrl") == prurl and res.get("merged") is True:
            matches.append(show)
    return complete, reason, matches


def steps_named(show, name):
    return [s for s in show.get("steps", []) if isinstance(s, dict) and s.get("name") == name]


def norm_key(k):
    return str(k or "").strip().upper()


def gate_plane_keys(show):
    """Plane keys one gate run names: completed resolve-plane-key results (ok, with a key) and run.payload.planeItem.
    The live `t3 workflow show --json` run object has no payload field, so that source is read only when present."""
    keys = set()
    for s in steps_named(show, "resolve-plane-key"):
        res = s.get("result")
        if s.get("status") == "completed" and isinstance(res, dict) and res.get("ok") is True and res.get("key"):
            keys.add(norm_key(res["key"]))
    payload = (show.get("run") or {}).get("payload")
    if isinstance(payload, dict) and payload.get("planeItem"):
        keys.add(norm_key(payload["planeItem"]))
    keys.discard("")
    return keys


def record_of(show):
    steps = steps_named(show, "check-record")
    if len(steps) != 1 or steps[0].get("status") != "completed":
        return None, "check-record step missing or not completed"
    res = steps[0].get("result")
    if not isinstance(res, dict) or res.get("ok") is not True:
        return None, "check-record result not an object with ok"
    raw = res.get("json")
    if isinstance(raw, dict):
        return raw, ""
    if not isinstance(raw, str):
        return None, "json not text"
    if raw.endswith(("…", "...")) or len(raw) >= 8001:
        return None, "clipped"
    try:
        obj = json.loads(raw)
    except ValueError:
        return None, "unparseable json"
    return (obj, "") if isinstance(obj, dict) else (None, "json not an object")


def waiver_state(snap, man):
    """waiver_state_body plus `present`: whether the copied waiver source bytes exist in the snapshot."""
    st = waiver_state_body(snap, man)
    st["present"] = os.path.exists(os.path.join(snap, "waivers", "source.jsonl"))
    return st


def waiver_state_body(snap, man):
    fw = jload(os.path.join(snap, "waivers", "file.json"))
    if fw is None:
        return {"status": "incomplete", "reason": "waiver file.json unreadable"}
    if any(f.get("source") == "waivers" for f in (man or {}).get("failed_reads", [])):
        return {"status": "incomplete", "reason": "failed read recorded for waivers"}
    src_path = os.path.join(snap, "waivers", "source.jsonl")
    data = rb(src_path)
    if data is None:
        if fw.get("exists") is False:
            return {"status": "absent"}
        return {"status": "incomplete", "reason": "waiver copy missing"}
    # Same completeness test as the journal: no rotated sibling of the source file.
    base = os.path.basename(str(fw.get("path") or ""))
    rotated = [s for s in (fw.get("siblings") or []) if base and str(s).startswith(base + ".")]
    ok = bool(data) and data.endswith(b"\n") and fw.get("size_before") == fw.get("size_after") == len(data) \
        and not rotated
    rows = []
    if ok:
        for ln in data.splitlines():
            try:
                row = json.loads(ln)
            except ValueError:
                ok = False
                break
            if not isinstance(row, dict):
                ok = False
                break
            rows.append(row)
    if not ok:
        return {"status": "incomplete", "reason": "waiver source not complete"}
    return {"status": "complete", "rows": rows, "path": fw.get("path"), "size": len(data),
            "line_count": len(data.splitlines()), "content_sha256": sha_bytes(data)}


def lenient_rows(data):
    """Every line that parses as a JSON object, even from an incomplete journal. Used only to find foreign-status rows."""
    rows = []
    for ln in data.splitlines():
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def journal_state(snap, man):
    fj = jload(os.path.join(snap, "journal", "file.json"))
    data = rb(os.path.join(snap, "journal", "workflows.jsonl")) or b""
    state = {"ok": False, "path": (fj or {}).get("path"), "rows": [], "window": None, "size": len(data),
             "line_count": len(data.splitlines()), "content_sha256": sha_bytes(data),
             "any_rows": lenient_rows(data)}
    if fj is None or not data or not data.endswith(b"\n"):
        return state
    if fj.get("size_before") != fj.get("size_after") or fj.get("size_before") != len(data):
        return state
    path, siblings = fj.get("path"), fj.get("siblings")
    if not isinstance(path, str) or not os.path.basename(path) or not isinstance(siblings, list):
        return state
    if any(str(s).startswith(os.path.basename(path) + ".") for s in siblings):
        return state
    if any(f.get("source") == "journal" for f in man.get("failed_reads", [])):
        return state
    rows = []
    for ln in data.splitlines():
        try:
            row = json.loads(ln)
        except ValueError:
            return state
        if not isinstance(row, dict):
            return state
        rows.append(row)
    if not rows or safe_ts(rows[0].get("utc")) is None or safe_ts(man.get("journal_read_at")) is None:
        # Without a readable window start and read time the journal cannot prove an absence.
        return state
    state["ok"] = True
    state["rows"] = rows
    state["window"] = [rows[0]["utc"], man.get("journal_read_at")]
    return state


def judge_update(x, sl, m, p):
    def E(check, kind, pr=None, expected="", observed="", ev=()):
        x.run.emit(sl, m, p, pr, check, kind, expected, observed, [f"{r}#{x.files.get(r, '')}" for r in ev])

    cp = jload(os.path.join(x.snap, "github", "commit-pulls", f"{m}.json"))
    if not pages_complete(cp):
        E("link", "incomplete", observed="commit-pulls incomplete", ev=[f"github/commit-pulls/{m}.json"])
        return
    cand = [i for pg in cp["pages"] for i in pg.get("items", []) if i.get("merge_commit_sha") == m]
    valid = [i for i in cand if i.get("merged_at") and (i.get("base") or {}).get("ref") == "main"
             and ((i.get("base") or {}).get("repo") or {}).get("full_name") == x.repo]
    if not valid:
        E("link", "uncovered-update", expected="one merged PR", observed=f"{len(cand)} with this merge SHA, none valid",
          ev=[f"github/commit-pulls/{m}.json"])
        return
    if len(valid) > 1:
        E("link", "ambiguous", observed=f"{len(valid)} PRs", ev=[f"github/commit-pulls/{m}.json"])
        return
    n = valid[0]["number"]
    pr = jload(os.path.join(x.snap, "github", "pulls", f"{n}.json"))
    if pr is None or pr.get("api_version") != API:
        E("link", "incomplete", pr=n, observed="PR detail missing", ev=[f"github/pulls/{n}.json"])
        return
    expected = {"merged": True, "merge_commit_sha": m, "merged_at": valid[0]["merged_at"]}
    differences = {k: v for k, v in expected.items() if type(pr.get(k)) is not type(v) or pr.get(k) != v}
    if differences:
        E("link", "link-mismatch", pr=n, expected=differences, observed={k: pr.get(k) for k in differences},
          ev=[f"github/commit-pulls/{m}.json", f"github/pulls/{n}.json"])
        return
    E("link", "ok", pr=n, expected=m, observed=m, ev=[f"github/pulls/{n}.json"])
    if p is None:
        E("parent", "incomplete", pr=n, observed="no first parent", ev=[])
        return

    prurl = pr.get("html_url")
    head = pr["head"].get("sha") if isinstance(pr.get("head"), dict) else None
    if not isinstance(head, str) or not SHA.fullmatch(head):
        E("head", "incomplete", pr=n, observed="invalid PR head", ev=[f"github/pulls/{n}.json"])
        head = None
    merged_at = pr.get("merged_at")
    complete, reason, matches = discover(x.snap, n, prurl)
    single = len(matches) == 1
    if not complete:
        E("gate", "incomplete", pr=n, observed=reason, ev=[f"gate/list/{n}"])
        if len(matches) > 1:
            E("gate", "ambiguous", pr=n, observed=f"{len(matches)} runs parsed, discovery incomplete")
    elif not matches:
        E("gate", "no-gate-run", pr=n, expected="one merge-gate run", observed="none")
    elif len(matches) > 1:
        E("gate", "ambiguous", pr=n, observed=f"{len(matches)} runs")
    else:
        E("gate", "ok", pr=n, observed=matches[0]["run"]["runId"])

    R = None
    if single:
        show = matches[0]
        R, rreason = record_of(show)
        if R is None:
            E("record", "gate-record-unverified", pr=n, observed=rreason)
        else:
            if R.get("kitRun"):
                E("record", "kit-no-local-record", pr=n, observed="kit run")
            else:
                recs = []
                for name in sorted(os.listdir(os.path.join(x.snap, "records"))) if os.path.isdir(
                        os.path.join(x.snap, "records")) else []:
                    obj = jload(os.path.join(x.snap, "records", name))
                    if isinstance(obj, dict) and obj.get("head") == R.get("head"):
                        recs.append((name, obj))
                equal = [nm for nm, obj in recs if all(obj.get(k) == R.get(k) for k in RECORD_KEYS)]
                if not recs:
                    E("record", "record-unverified", pr=n, observed="no local record on this head")
                elif len(equal) == 1:
                    E("record", "ok", pr=n, observed=f"matched {equal[0]}", ev=[f"records/{equal[0]}"])
                elif len(equal) > 1:
                    E("record", "ambiguous", pr=n, observed=f"{len(equal)} equal records")
                else:
                    E("record", "record-mismatch", pr=n, observed=f"{len(recs)} records on head, none equal")
            if head and str(R.get("head") or "").lower() != head.lower():
                E("head", "stale-approval", pr=n, expected=head, observed=str(R.get("head")))
            bs = R.get("baseSha")
            if not bs:
                E("base", "kit-no-base", pr=n, observed="no baseSha")
            elif str(bs).lower() != p:
                E("base", "stale-approval", pr=n, expected=p, observed=str(bs))
            else:
                E("base", "ok", pr=n, expected=p, observed=p)
            if bs and R.get("head"):
                content(x, E, n, str(bs).lower(), str(R.get("head")).lower(), p, m)

    if head and complete and not matches:
        wstate = waiver_state(x.snap, x.man)
        if wstate["status"] == "absent":
            E("waiver", "waiver-unverified", pr=n, observed="no waiver source")
        elif wstate["status"] == "incomplete":
            E("waiver", "incomplete", pr=n, observed=wstate.get("reason", ""))
        else:
            rows = wstate["rows"]
            hits = [r for r in rows if r.get("repo") == x.repo and r.get("pr") == n
                    and str(r.get("head", "")).lower() == head.lower()]
            rids = [r.get("row_id") for r in rows]
            iids = [r.get("instruction_id") for r in rows]
            if any(v and rids.count(v) > 1 for v in rids) or any(v and iids.count(v) > 1 for v in iids):
                E("waiver", "waiver-reuse", pr=n, observed="repeated row_id or instruction_id in file")
            if not hits:
                E("waiver", "missing-waiver", pr=n, expected="one row for repo, PR and head", observed="0 rows")
            elif len(hits) > 1 or any(not all(str(h.get(k) or "").strip() for k in
                                              ["row_id", "instruction_id", "reason", "skipped_checks"])
                                      for h in hits):
                E("waiver", "invalid-waiver", pr=n, observed=f"{len(hits)} rows or blank fields")
            else:
                E("waiver", "waiver-authority-unverified", pr=n, observed="row present; authority not yet shipped")

    if head:
        statuses(x, E, n, head, prurl, merged_at, single and complete)
    if single:
        contract(x, E, n)
    closure(x, E, m, n, prurl, merged_at, R, matches, pr, complete)


def content(x, E, n, bs, rh, p, m):
    g = ["git", f"--git-dir={os.path.join(x.snap, 'git.git')}"]

    if not SHA.fullmatch(bs) or not SHA.fullmatch(rh):
        E("content", "content-unverified", pr=n, observed="recorded base or head is not a full commit ID")
        return

    def have(sha):
        return sh(g + ["cat-file", "-e", f"{sha}^{{commit}}"])[0] == 0

    if not have(bs) or not have(rh):
        E("content", "content-unverified", pr=n, observed="approved base or head not in snapshot", ev=[])
        return
    ca, a_, _ = sh(g + ["diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index", bs, rh])
    cb, b_, _ = sh(g + ["diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index", p, m])
    if ca or cb:
        E("content", "content-unverified", pr=n, observed="git diff failed", ev=[])
        return
    if a_ == b_:
        E("content", "ok", pr=n, observed=sha_bytes(b_))
    else:
        E("content", "content-mismatch", pr=n, expected=sha_bytes(a_), observed=sha_bytes(b_))


def statuses(x, E, n, head, prurl, merged_at, require_success):
    st = jload(os.path.join(x.snap, "github", "statuses", f"{head}.json"))
    complete_pages = pages_complete(st)
    gh_items = page_items(st)
    gate_items = [s for s in gh_items if str(s.get("context") or "").startswith("merge-gate/")]
    jr = x.jrows
    sev = [f"github/statuses/{head}.json"]
    jev = ["journal/workflows.jsonl"]
    posted = [r for r in jr if r.get("action") == "status-posted" and r.get("sha") == head and r.get("prUrl") == prurl]
    findings = 0
    for r in [r for r in x.foreign_rows if r.get("sha") == head and r.get("prUrl") == prurl]:
        E("status", "foreign-status", pr=n, expected="no foreign-status journal row for this head",
          observed=f"journal row id {r.get('id')} creator {r.get('creator')}", ev=jev)
        findings += 1
    if not complete_pages:
        E("status", "incomplete", pr=n, observed="status pages incomplete; absent rows are not inferred", ev=sev)
    window = x.journal.get("window")
    idless = [r for r in posted if not r.get("id")]
    for s in gate_items:
        sid = s.get("id")
        cid = str((s.get("creator") or {}).get("id") or "")
        desc = f"status {sid} creator {cid or 'none'} state {s.get('state')} context {s.get('context')}"
        if not cid:
            # A missing creator ID is unverified, not positive evidence of a foreign actor. A failed /user read
            # is a run-level producer-unverified only; it must not hide a visible wrong creator.
            E("status", "producer-unverified", pr=n, expected=f"creator {x.pin}", observed=desc, ev=sev)
            findings += 1
            continue
        if cid != str(x.pin):
            # A visible wrong creator stays visible, even on a partial page.
            E("status", "foreign-status", pr=n, expected=f"creator {x.pin}", observed=desc, ev=sev)
            findings += 1
            continue
        if any(str(r.get("id")) == str(sid) and r.get("state") == s.get("state")
               and r.get("context") == s.get("context") for r in posted):
            continue
        ts = safe_ts(s.get("created_at"))
        lo = safe_ts(window[0]) if window else None
        hi = safe_ts(window[1]) if window else None
        outside = ts is None or lo is None or hi is None or ts < lo or ts > hi
        idless_match = any(r.get("state") == s.get("state") and r.get("context") == s.get("context") for r in idless)
        # Page completeness gates only forged-record: a visible status the complete journal lacks is foreign.
        if (not x.journal["ok"]) or outside or idless_match:
            E("status", "producer-unverified", pr=n, expected="journal row for this status", observed=desc, ev=sev + jev)
        else:
            E("status", "foreign-status", pr=n, expected="journal row for this status", observed=desc, ev=sev + jev)
        findings += 1
    if x.journal["ok"] and complete_pages:
        # The whole triple, against every status on the head: a reused ID with another state or context is forged too.
        gh_keys = {(str(i.get("id")), i.get("state"), i.get("context")) for i in gh_items}
        for r in posted:
            if r.get("id") and (str(r.get("id")), r.get("state"), r.get("context")) not in gh_keys:
                E("status", "forged-record", pr=n,
                  expected=f"status {r.get('id')} {r.get('state')} {r.get('context')} on the head's GitHub pages",
                  observed=f"journal row id {r.get('id')} {r.get('state')} {r.get('context')}; no matching status",
                  ev=sev + jev)
                findings += 1
    if require_success and merged_at and complete_pages:
        mt = safe_ts(merged_at)
        passed = [s for s in gate_items if s.get("context") == "merge-gate/passed" and s.get("state") == "success"]
        # An unreadable or naive time is unverified: it is neither proof of a success nor a missing one.
        if mt is None or any(safe_ts(s.get("created_at")) is None for s in passed):
            E("status", "incomplete", pr=n, expected="readable merge and success times",
              observed="merged_at or a merge-gate/passed created_at unreadable or naive", ev=sev)
            findings += 1
        elif not [s for s in passed if safe_ts(s.get("created_at")) <= mt]:
            E("status", "missing-required-status", pr=n, expected="merge-gate/passed success before merge",
              observed=f"{len(gate_items)} merge-gate statuses", ev=sev)
            findings += 1
    if findings == 0 and complete_pages:
        E("status", "ok", pr=n, observed=f"{len(gate_items)} merge-gate statuses", ev=sev)


def contract(x, E, n):
    jr = jload(os.path.join(x.snap, "contract", str(n), "journal.json"))
    sb = rb(os.path.join(x.snap, "contract", str(n), "shartifacts.bytes"))
    pc = jload(os.path.join(x.snap, "contract", str(n), "plane-comments.json"))
    if jr is None or sb is None or pc is None:
        E("contract", "contract-unverified", pr=n, observed="contract sources absent")
        return
    pages = pc.get("pages")
    if not plane_pages_ok(pages) or pages[-1].get("next_page_results") is not False:
        E("contract", "incomplete", pr=n, observed="plane comments incomplete")
        return
    cur = jr.get("contractDigest")
    amendments = jr.get("amendments") or []
    if not is_digest(cur) or not isinstance(amendments, list):
        E("contract", "contract-mismatch", pr=n, observed="contract digest or amendment list malformed")
        return
    if sha_bytes(sb) != cur:
        E("contract", "contract-mismatch", pr=n, observed="digest of shartifacts copy differs")
        return
    for am in amendments:
        # Each amendment carries its own non-empty digest; a null digest must never match a comment lacking one.
        if not isinstance(am, dict) or not is_digest(am.get("digest")) or am.get("prev_digest") != cur:
            E("contract", "contract-mismatch", pr=n, observed="amendment malformed, chain gap or fork")
            return
        cur = am["digest"]
    comments = sorted([c for pg in pages for c in pg.get("results", []) if c.get("digest") == cur],
                      key=lambda c: (str(c.get("created_at")), str(c.get("id"))))
    if not comments:
        E("contract", "contract-mismatch", pr=n, observed="no witness for final digest")
        return
    wa = jr.get("witnessAuthorId")
    if not wa:
        E("contract", "witness-authority-unverified", pr=n, observed="witnessAuthorId empty")
    elif str(comments[0].get("created_by")) != str(wa):
        E("contract", "contract-mismatch", pr=n, observed="witness author differs")
    else:
        E("contract", "ok", pr=n, observed="witness matched")


def is_digest(v):
    return isinstance(v, str) and v != ""


def safe_ts(s):
    """An aware UTC time, or None. A naive or unreadable time is unverified, never a comparison crash."""
    try:
        t = parse_ts(s)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo is not None else None


def plane_pages_ok(pages):
    """Plane activity and comment pages both contain lists of result objects."""
    return isinstance(pages, list) and bool(pages) and all(
        isinstance(pg, dict) and isinstance(pg.get("results"), list)
        and all(isinstance(item, dict) for item in pg["results"]) for pg in pages)


def closure(x, E, m, n, prurl, merged_at, R, matches, pr, complete):
    # Without a gate run, the PR body's keys are the only source: no gate rows are invented.
    keys = {norm_key(k) for k in (pr.get("body_keys") or [])}
    moved = [r for r in x.jrows if r.get("workflow") == "merge-gate" and r.get("action") == "plane-done"
             and r.get("prUrl") == prurl and r.get("outcome") == "moved"]
    if matches:
        if R is not None and R.get("planeItem"):
            keys.add(norm_key(R["planeItem"]))
        if len(matches) == 1:
            keys |= gate_plane_keys(matches[0])
        keys |= {norm_key(key_of_row(r)) for r in moved}
    keys.discard("")
    if len(keys) > 1:
        E("key", "plane-key-conflict", pr=n, observed=",".join(sorted(keys)))
    elif keys:
        # The resolved key is logged even when the gate's record was clipped.
        E("key", "ok", pr=n, observed=next(iter(keys)))
    else:
        E("key", "closure-unverified", pr=n, observed="no Plane key")
    dep = jload(os.path.join(x.snap, "deploy", f"{m}.json"))
    state = deploy_state(dep, m)
    if state == "absent":
        E("deploy", "live-unverified", pr=n, observed="no deploy readback")
    elif state == "invalid":
        E("deploy", "incomplete", pr=n, observed="deploy readback is for another merge or malformed")
        E("deploy", "live-unverified", pr=n, observed="deploy readback unusable")
    elif state == "failure":
        E("deploy", "deployment-regression", pr=n, observed=f"readback failure for {m}")
    else:
        E("deploy", "ok", pr=n, observed=f"readback success for {m}")
    if len(keys) != 1:
        E("closure", "closure-unverified", pr=n, observed=f"{len(keys)} Plane keys")
        return
    key = next(iter(keys))
    if not PLANE_KEY.fullmatch(key):
        E("closure", "closure-unverified", pr=n, observed="invalid Plane key")
        return
    plane = jload(os.path.join(x.snap, "plane", f"{key}.json"))
    states = plane.get("states") if plane else None
    if not isinstance(states, list) or not all(isinstance(s, dict) for s in states):
        E("closure", "closure-unverified", pr=n, observed=f"Plane activity for {key} not collected or malformed")
        return
    pages = plane.get("pages")
    if not plane_pages_ok(pages) or pages[-1].get("next_page_results") is not False:
        E("closure", "incomplete", pr=n, observed=f"Plane activity for {key} incomplete")
        E("closure", "closure-unverified", pr=n, observed=f"Plane activity for {key} incomplete")
        return
    groups = {str(s.get("id")): s.get("group") for s in states}
    # Plane can record its activity after the local move acknowledgement. Bound both by
    # the successful run for this PR, without guessing a clock tolerance.
    mine = [r for r in moved if norm_key(key_of_row(r)) == key]
    gate = matches[0]["run"] if complete and len(matches) == 1 else None
    lo = safe_ts(merged_at)
    hi = safe_ts(gate.get("endedAt")) if gate else None
    moved_at = safe_ts(mine[0].get("utc")) if len(mine) == 1 else None
    if lo is None or hi is None or moved_at is None or not lo < moved_at <= hi:
        E("closure", "closure-unverified", pr=n, expected="one gate run and one successful move between merge and run end",
          observed=f"{len(matches)} matching runs, {len(mine)} moves for {key}, interval unverified")
        return
    refs = [f"plane/{key}.json", "journal/workflows.jsonl", f"gate/runs/{gate['runId']}.stdout"]
    acts = []
    for a in (a for pg in pages for a in pg.get("results", [])):
        if a.get("field") != "state":
            continue
        at = safe_ts(a.get("created_at"))
        group = groups.get(str(a.get("new_identifier")))
        if at is None or (lo < at <= hi and not group):
            E("closure", "closure-unverified", pr=n, observed=f"unresolved state change for {key}", ev=refs)
            return
        if lo < at <= hi and group == "completed":
            acts.append(at)
    if len(acts) != 1:
        E("closure", "closure-unverified", pr=n, expected="one completed transition after merge through gate end",
          observed=f"{len(acts)} matching transitions for {key}", ev=refs)
        return
    closed_at = acts[0]
    summary = f"closed {closed_at.isoformat()}, moved row matched"
    if state in ("absent", "invalid"):
        E("closure", "closure-unverified", pr=n, expected="successful readback by closure",
          observed=f"{summary}, readback {state}", ev=refs)
        return
    refs.append(f"deploy/{m}.json")
    summary += f", readback {state} at {dep['read_at']}"
    if state == "failure" or safe_ts(dep["read_at"]) > closed_at:
        E("closure", "premature-closure", pr=n, expected="successful readback by closure", observed=summary, ev=refs)
    else:
        E("closure", "ok", pr=n, observed=summary, ev=refs)


def key_of_row(r):
    return str(r.get("detail") or "").split(": ")[0].strip()


def deploy_state(dep, m):
    """absent | invalid | success | failure. A readback for another merge, a bad result or a bad time is invalid."""
    if dep is None:
        return "absent"
    if not isinstance(dep, dict) or safe_ts(dep.get("read_at")) is None:
        return "invalid"
    if dep.get("merge_sha") != m or dep.get("result") not in ("success", "failure"):
        return "invalid"
    return dep["result"]


def manifest_ok(man):
    if not man or man.get("schema") != 1 or not isinstance(man.get("files"), dict):
        return False
    for path, digest in man["files"].items():
        if not path or os.path.isabs(path) or ".." in path.split("/") or "\x00" in path:
            return False
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return False
    if not isinstance(man.get("repo"), str) or not REPO.fullmatch(man["repo"]):
        return False
    for key in ("base", "tip", "tip_seen_before", "tip_seen_after"):
        value = man.get(key)
        if value is None and key.startswith("tip_seen_"):
            continue  # A failed remote read is logged separately.
        if not isinstance(value, str) or not SHA.fullmatch(value):
            return False
    failed = man.get("failed_reads")
    return isinstance(failed, list) and all(isinstance(f, dict) for f in failed)


def check(a):
    snap = os.path.abspath(a.snapshot)
    man = jload(os.path.join(snap, "manifest.json"))
    log_root = os.path.expanduser(a.log_root or "~/.local/state/main-audit")
    os.makedirs(log_root, mode=0o700, exist_ok=True)
    run = Run(log_root)
    run.manifest_sha = sha_bytes(rb(os.path.join(snap, "manifest.json")) or b"")
    if not manifest_ok(man):
        run.emit("manifest", "", "", None, "manifest", "incomplete", "schema 1 manifest", "absent or malformed", [])
        return finish(run, None, None, None, a, 0, None, None, "", "invalid")
    # A listed file must match its hash, and any other file in the snapshot is unlisted. Each bad path is logged.
    listed = man.get("files") or {}
    bad = []
    for rel, h in listed.items():
        data = rb(os.path.join(snap, rel))
        if data is None or sha_bytes(data) != h:
            bad.append((rel, h, "absent" if data is None else sha_bytes(data)))
    for rel in snapshot_files(snap):
        if rel not in listed:
            bad.append((rel, "unlisted", sha_bytes(rb(os.path.join(snap, rel)) or b"")))
    if bad:
        for rel, expected, observed in bad:
            run.emit("manifest", "", "", None, "manifest", "incomplete", expected, observed, [f"{rel}#{observed}"])
        print(f"check: {len(bad)} snapshot file(s) absent, altered or unlisted; logged in run {run.id}", file=sys.stderr)
        return finish(run, man, None, None, a, 0, None, None, "", None, forced=EXIT_USAGE)
    base, tip = man["base"], man["tip"]
    before, after = man.get("tip_seen_before"), man.get("tip_seen_after")
    observed = after
    if before != after:
        run.emit("range", "", "", None, "range", "tip-moved", before, after, [])
    for f in man.get("failed_reads", []):
        run.emit("read", "", "", None, f.get("source", "?"), "incomplete", f.get("key", ""), f.get("reason", ""), [])

    journal = journal_state(snap, man)
    waivers = waiver_state(snap, man)
    producer = jload(os.path.join(snap, "github", "producer.json")) or {}
    pin = a.producer_id
    if str(producer.get("id")) != str(pin):
        run.emit("producer", "", "", None, "producer", "producer-unverified", pin, str(producer.get("id")), [])
    x = Ctx(snap, man, run, pin, producer.get("id"), journal, waivers)

    g = ["git", f"--git-dir={os.path.join(snap, 'git.git')}"]
    requested, post = [], []
    ok_range = True
    if observed:
        code, out, _ = sh(g + ["rev-list", "--first-parent", "--parents", f"{base}..{tip}"])
        if code:
            run.emit("range", "", "", None, "range", "incomplete", base, "requested range unreadable", [])
            ok_range = False
        else:
            requested = [ln.split() for ln in out.decode().splitlines() if ln.strip()]
        code, out, _ = sh(g + ["rev-list", "--first-parent", tip])
        chain_tip = out.decode().split() if code == 0 else []
        code2, out2, _ = sh(g + ["rev-list", "--first-parent", observed])
        chain_obs = out2.decode().split() if code2 == 0 else []
        if code or code2 or base not in chain_tip or tip not in chain_obs:
            run.emit("range", "", "", None, "range", "range-unbound", f"{base}..{tip}", observed, [])
            ok_range = False
        if observed and observed != tip:
            code3, out3, _ = sh(g + ["rev-list", "--first-parent", "--parents", f"{tip}..{observed}"])
            if code3:
                run.emit("range", "", "", None, "range", "incomplete", tip, observed, [])
            else:
                post = [ln.split() for ln in out3.decode().splitlines() if ln.strip()]
    else:
        run.emit("range", "", "", None, "range", "incomplete", "observed tip", "unreadable", [])
        ok_range = False
    if not requested and not post and ok_range:
        run.emit("range", "", "", None, "range", "empty-range", f"{base}..{tip}", "no updates", [])

    checked = 0
    for sl, items in (("requested", requested), ("post-tip", post)):
        for mm in items:
            judge_update(x, sl, mm[0], mm[1] if len(mm) > 1 else None)
            checked += 1
    return finish(run, man, journal, waivers, a, checked, len(requested), len(post), observed, None)


def finish(run, man, journal, waivers, a, checked, n_req, n_post, observed, absent, forced=None):
    with open(os.path.join(run.dir, "events.jsonl"), "w") as f:
        for ev in run.events:
            f.write(json.dumps(ev, sort_keys=True) + "\n")
    c = run.counts
    if forced is not None:
        code = forced
    elif absent or man is None:
        code = EXIT_INC
    elif c["discrepancies"] > 0:
        code = EXIT_DISC
    elif checked == 0 or c["incomplete"] or c["unverified"]:
        code = EXIT_INC
    else:
        code = EXIT_OK
    escalate = c["foreign"] + c["forged"] > 0
    rj = {
        "run_id": run.id, "started": run.started, "finished": stamp(),
        "duration_ms": int((time.time() - run.t0) * 1000),
        "revision": subprocess_rev(), "base": (man or {}).get("base"), "tip": (man or {}).get("tip"),
        "observed_tip": observed, "manifest_sha256": getattr(run, "manifest_sha", None),
        "producer_pin": a.producer_id if a else None, "record_dirs": (man or {}).get("record_dirs", []),
        "journal": {k: journal[k] for k in ["path", "size", "line_count", "content_sha256", "window"]} if journal else None,
        "waivers": ({k: waivers.get(k) for k in ["status", "path", "present", "size", "line_count", "content_sha256"]}
                    | {"rows": len(waivers.get("rows") or [])}) if waivers else None,
        "updates": {"requested": n_req, "post_tip": n_post, "checked": checked},
        "counts": c, "escalate": escalate, "exit": code,
    }
    write_json(os.path.join(run.dir, "run.json"), rj)
    print(f"run {run.id}: exit {code}; {len(run.events)} events; discrepancies {c['discrepancies']}; "
          f"incomplete {c['incomplete']}; unverified {c['unverified']}")
    if escalate:
        print(f"ESCALATE via the Coordinator: foreign {c['foreign']}, forged {c['forged']} (run {run.id}). Nothing was sent.")
    return code



# --- live-hash: the live home against what chezmoi would write from origin/main -------------
# Pure core (no I/O). An entry is (kind, digest, exec_bit): kind file|symlink|absent|other.
ABSENT = ("absent", None, False)
NEEDS_RAW = "needs-raw"
UNKNOWN = "unknown"
ATTR_PREFIXES = ("create_", "modify_", "remove_", "run_", "once_", "onchange_", "before_", "after_",
                 "encrypted_", "private_", "executable_", "empty_", "exact_", "readonly_", "symlink_")
# Read-only functions the repo's templates use (scanned, see docs/main-audit.md), plus Go's builtins
# and keywords. A name outside this set makes its template skipped, never rendered.
SAFE = frozenset("""
if else end range with define block template break continue nil true false and or not eq ne lt le gt ge
len index slice print printf println html js urlquery
default empty coalesce ternary required fail
string toString list dict get set unset hasKey keys values merge mergeOverwrite concat first last rest initial without
has hasPrefix hasSuffix contains lower upper title trim trimSuffix trimPrefix trimAll replace regexMatch
regexReplaceAll regexReplaceAllLiteral regexFind regexSplit split splitList join quote squote cat nospace
printf atoi int int64 float64 b64enc b64dec sha256sum sha1sum md5sum toJson fromJson toYaml fromYaml
toToml fromToml include includeTemplate stat glob lookPath base dir ext clean joinPath splitList
dig uniq sortAlpha until untilStep seq mustHas add sub mul div mod max min round floor ceil
semver semverCompare kindIs kindOf typeOf typeIs deepEqual
append prepend pick omit toPrettyJson regexFindAll
""".split())
# Templates the check does not render because each calls a command or a secret store, or fails closed
# (docs/main-audit.md, "Expected skipped list"). Owner ruling #6299 (design-principles §13): a run
# whose only skipped targets are these exits 0. Any other skipped target exits 2. Keys are home-relative paths.
EXPECTED_SKIPPED = frozenset({
    ".pi/agent/models.json",
    ".pi/agent/pi-sub-bar-settings.json",
})


def home_key(path, home):
    """Home-relative, slash-separated name of a target path."""
    return os.path.relpath(path, home).replace(os.sep, "/")


def attr_prefixes(basename):
    """Attribute prefixes of a chezmoi source name, up to `dot_` or the name (e.g. private_empty_dot_x)."""
    out, s = [], basename
    while True:
        for p in ATTR_PREFIXES:
            if s.startswith(p) and len(s) > len(p):
                out.append(p)
                s = s[len(p):]
                break
        else:
            return out


def select_targets(managed):
    """`chezmoi managed --path-style all` records -> absolute paths of the targets the daily check reads.
    modify_ and create_ targets are left out: their content is computed from the live file at apply time, so the
    live copy is by design not a fixed copy of origin/main."""
    out = []
    for rec in managed.values():
        base = os.path.basename(rec["sourceRelative"])
        if base.startswith("modify_") or base.startswith("create_"):
            continue
        out.append(rec["absolute"])
    return sorted(out)


_TOKEN = re.compile(r"""
    (?P<comment>/\*.*?\*/)
  | (?P<dq>"(?:\\.|[^"\\\n])*")
  | (?P<raw>`[^`]*`)
  | (?P<ch>'(?:\\.|[^'\\\n])*')
  | (?P<field>\.[A-Za-z_]\w*)
  | (?P<var>\$[A-Za-z_]\w*|\$)
  | (?P<ident>[A-Za-z_]\w*)
  | (?P<num>\d[\w.]*)
  | (?P<ws>\s+)
  | (?P<end>}})
  | (?P<other>.)
""", re.X | re.S)


def _actions(text):
    """Only a standalone }} ends an action. Strings and comments consume their own delimiters."""
    actions = []
    pos = 0
    while (start := text.find("{{", pos)) != -1:
        tokens = []
        for m in _TOKEN.finditer(text, start + 2):
            if m.lastgroup == "end":
                pos = m.end()
                break
            if m.lastgroup not in ("comment", "ws"):
                tokens.append((m.lastgroup, m.group()))
        else:
            return None
        actions.append(tokens)
    return actions


def _scan(text, templates, seen):
    actions = _actions(text)
    if actions is None:
        return True  # unterminated action: fail closed
    defs = set()
    for toks in actions:
        for i, (kind, val) in enumerate(toks):
            if kind == "ident" and val in ("define", "block") and i + 1 < len(toks) and toks[i + 1][0] in ("dq", "raw"):
                defs.add(toks[i + 1][1][1:-1])
    for toks in actions:
        for i, (kind, val) in enumerate(toks):
            if kind != "ident":
                continue
            if val in ("template", "includeTemplate"):
                if i + 1 >= len(toks) or toks[i + 1][0] not in ("dq", "raw"):
                    return True                      # dynamic name: fail closed
                name = toks[i + 1][1][1:-1]
                if name in defs or name in seen:
                    continue
                if name not in templates:
                    return True                      # names nothing we can read: fail closed
                if _scan(templates[name], templates, seen | {name}):
                    return True
            elif val not in SAFE:
                return True
    return False


def runs_command(text, templates=None, basename=None):
    """True when a template could run a command, reach a secret store or do anything but read locally.
    Allowlist: every bare identifier in an action must be in SAFE, and each template/includeTemplate must name
    a known literal. `encrypted_` sources are always true (dump would run age or gpg)."""
    if basename is not None and "encrypted_" in attr_prefixes(basename):
        return True
    return _scan(text, templates or {}, frozenset())


def sha_digest(text_or_bytes):
    b = text_or_bytes.encode("utf-8") if isinstance(text_or_bytes, str) else text_or_bytes
    return hashlib.sha256(b).hexdigest()


def expected_entry(rec):
    """One `chezmoi dump --format json` record -> entry, NEEDS_RAW, or UNKNOWN (never a guess)."""
    kind = rec.get("type")
    if kind == "file":
        contents = rec.get("contents")
        if not isinstance(contents, str) or not isinstance(rec.get("perm"), int):
            return UNKNOWN
        if "\ufffd" in contents:
            return NEEDS_RAW                          # JSON replaced invalid UTF-8: read the raw bytes instead
        return ("file", sha_digest(contents), bool(rec["perm"] & 0o100))
    if kind == "symlink":
        link = rec.get("linkname")
        if not isinstance(link, str) or "\ufffd" in link:
            return UNKNOWN
        return ("symlink", sha_digest(link), False)
    if kind == "remove":
        return ABSENT
    return UNKNOWN                                    # dir, script, or anything new


def resolve_omitted(cat_exit, cat_bytes, source_basename):
    """A selected target that a successful dump left out. A template that renders empty (without `empty_`)
    is listed by managed but omitted from dump; its `chezmoi cat` is exit 0 with no bytes, so chezmoi would
    remove the target. Anything else is UNKNOWN (counted as unreadable)."""
    if cat_exit != 0 or cat_bytes != b"":
        return UNKNOWN
    if "empty_" in attr_prefixes(source_basename):
        return UNKNOWN
    return ABSENT


def compare_targets(expected, live):
    """Two maps path -> (kind, digest, exec_bit) to a sorted list of (kind, path) findings.
    Kinds: differs, missing, type-changed. A live path that is not expected gives no finding."""
    findings = []
    for path in sorted(expected):
        ek, edig, eexec = expected[path]
        lk, ldig, lexec = live.get(path, ABSENT)
        if ek == "absent":
            if lk != "absent":
                findings.append(("type-changed", path))
        elif lk == "absent":
            findings.append(("missing", path))
        elif lk == "other" or lk != ek:
            findings.append(("type-changed", path))
        elif ldig != edig or lexec != eexec:
            findings.append(("differs", path))
    return findings


def live_hash_exit(expected, findings, unreadable, skipped):
    """Same order as `check`: any drift is 1; otherwise 2 when nothing was expected, any target was unreadable,
    or a skipped template is outside EXPECTED_SKIPPED; otherwise 0. `skipped` holds home-relative names.
    A skip inside EXPECTED_SKIPPED is reviewed and is not an error, so `error` is None for it."""
    unreviewed = sorted(set(skipped) - EXPECTED_SKIPPED)
    if not expected:
        error = {"stage": "empty-expected", "detail": "chezmoi expected no targets"}
    elif unreadable:
        error = {"stage": "unreadable", "detail": f"{len(unreadable)} target(s) unreadable"}
    elif unreviewed:
        error = {"stage": "skipped", "detail": f"{len(unreviewed)} template(s) skipped outside the expected list"}
    else:
        error = None
    if findings:
        return EXIT_DISC, error
    if error is not None:
        return EXIT_INC, error
    return EXIT_OK, None

# --- live-hash: the I/O shell -----------------------------------------------------------------
# Exit: 0 no drift and every target read; 1 any drift; 2 could not finish or something skipped or unreadable (never a
# clean 0); 3 usage error. One log line per run (on every path past argument parsing) to <log-root>/live-hash.jsonl.
LIVE_HASH_KEYS = ["ts", "ref", "checked", "drift", "exit", "duration_ms", "unreadable", "unreadable_paths",
                  "skipped_count", "skipped_paths", "error"]
PROXY = "http://127.0.0.1:9"   # a closed port: any network reach from chezmoi fails loudly
XDG_KEYS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")


class LiveHashFail(Exception):
    def __init__(self, stage, detail):
        super().__init__(detail)
        self.stage, self.detail = stage, str(detail)[:200]


def first_line(data):
    text = (data.decode("utf-8", "replace") if isinstance(data, bytes) else data).strip().splitlines()
    return (text[0] if text else "")[:200]


# Under the unit's TimeoutStartSec (300 s), so a hung command fails here and writes its log line; systemd would
# otherwise kill the run first, with no line.
RUN_TIMEOUT_S = 240


def run_cmd(args, env, cwd, stage):
    try:
        p = subprocess.run(args, capture_output=True, env=env, cwd=cwd, timeout=RUN_TIMEOUT_S)
    except FileNotFoundError:
        raise LiveHashFail(stage, f"{args[0]} not found")
    except subprocess.TimeoutExpired:
        raise LiveHashFail(stage, f"{args[0]} timed out after {RUN_TIMEOUT_S} s")
    except OSError as e:
        raise LiveHashFail(stage, f"{args[0]}: {type(e).__name__}")
    return p.returncode, p.stdout, p.stderr


def chezmoi_env(home):
    """Every chezmoi call: HOME is the home under test, XDG dirs unset, and no network (closed proxy)."""
    env = {k: v for k, v in os.environ.items() if k not in XDG_KEYS}
    env.update({"HOME": home, "HTTPS_PROXY": PROXY, "HTTP_PROXY": PROXY, "https_proxy": PROXY,
                "http_proxy": PROXY, "NO_PROXY": "", "GIT_TERMINAL_PROMPT": "0"})
    return env


def git_env():
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def template_map(export):
    """Text of every file in the export, by source path; .chezmoitemplates files also by their bare name."""
    out = {}
    for root, _dirs, files in os.walk(export):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, export).replace(os.sep, "/")
            with open(full, "rb") as fh:
                text = fh.read().decode("utf-8", "replace")
            out[rel] = text
            if rel.startswith(".chezmoitemplates/"):
                out[name] = text
    return out


def config_json(tmp, cfg_path, env):
    """The chezmoi config as JSON with its hooks removed. chezmoi converts it, so no YAML or TOML parser is needed here."""
    fmt = {".yaml": "fromYaml", ".yml": "fromYaml", ".toml": "fromToml", ".json": "fromJson"}.get(
        os.path.splitext(cfg_path)[1].lower())
    if fmt is None:
        raise LiveHashFail("config", f"{cfg_path}: not .yaml, .yml, .toml or .json")
    empty, src = os.path.join(tmp, "empty.json"), os.path.join(tmp, "empty-src")
    with open(empty, "w") as fh:
        fh.write("{}\n")
    os.makedirs(src, exist_ok=True)
    expr = "{{ include " + json.dumps(cfg_path) + " | " + fmt + " | toJson }}"
    code, out, err = run_cmd(["chezmoi", "--no-tty", "--config", empty, "--config-format", "json", "--source", src,
                              "--persistent-state", os.path.join(tmp, "conv.boltdb"),
                              "--cache", os.path.join(tmp, "conv-cache"), "execute-template", expr],
                             env, tmp, "config")
    if code != 0:
        raise LiveHashFail("config", f"{cfg_path}: exit {code}: {first_line(err)}")
    try:
        data = json.loads(out)
    except ValueError:
        raise LiveHashFail("config", f"{cfg_path}: did not convert to JSON")
    for key in [k for k in data if k.lower() == "hooks"]:
        del data[key]
    path = os.path.join(tmp, "chezmoi.json")
    write_json(path, data)
    return path


def live_entry(path):
    """The live copy of one target, read without following links: (kind, digest, exec_bit), or ABSENT."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ABSENT
    if stat.S_ISREG(st.st_mode):
        with open(path, "rb") as fh:
            return ("file", sha_digest(fh.read()), bool(st.st_mode & stat.S_IXUSR))
    if stat.S_ISLNK(st.st_mode):
        return ("symlink", hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest(), False)
    return ("other", None, False)


def externals_standin(export, tmp):
    """No network for externals. Each archive table's url in the export's .chezmoiexternal.toml points at a local
    .tar.gz in the temp dir, holding one empty file per `include` pattern (`**` -> f, `*` -> x) under
    `stripComponents` top folders. The file itself stays, so an `include ".chezmoiexternal.toml"` still renders."""
    for directory, _, files in os.walk(export):
        if ".chezmoiexternal.toml" in files:
            path = os.path.join(directory, ".chezmoiexternal.toml")
            if not os.path.islink(path):
                # Each source directory numbers its archive tables from zero.
                _standin_file(path, tempfile.mkdtemp(dir=tmp))


def _standin_file(path, tmp):
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    blocks = re.split(r"(?m)^(?=\[)", text)
    for n, block in enumerate(blocks):
        url = re.search(r'(?m)^(\s*url\s*=\s*)"[^"]*"', block)
        if not url:
            continue
        inc = re.search(r"(?m)^\s*include\s*=\s*(\[[^\]]*\])", block)
        try:
            patterns = json.loads(inc.group(1)) if inc else []
        except ValueError:
            patterns = []
        strip = re.search(r"(?m)^\s*stripComponents\s*=\s*(\d+)", block)
        top = ["top"] * (int(strip.group(1)) if strip else 0)
        archive = os.path.join(tmp, f"external-standin-{n}.tar.gz")
        with tarfile.open(archive, "w:gz") as tf:
            for pat in patterns:
                parts = [p.replace("**", "f").replace("*", "x") for p in pat.split("/") if p not in ("", "**")]
                info = tarfile.TarInfo("/".join(top + parts))
                tf.addfile(info, io.BytesIO(b""))
        block = block[:url.start()] + url.group(1) + json.dumps("file://" + archive) + block[url.end():]
        blocks[n] = block
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(blocks))


def dump_isolating(base, cenv, tmp, paths, out, unreadable):
    """One `chezmoi dump` for the paths. If it fails, halve the list until each failing path stands alone: a failing
    template is named (unreadable) and the rest still dump, in a few calls rather than one per target."""
    code, data, err = run_cmd(base + ["dump", "--format", "json", "--exclude", "scripts,externals,dirs", "--"] + paths,
                              cenv, tmp, "dump")
    if code == 0:
        try:
            out.update(json.loads(data))
        except ValueError:
            raise LiveHashFail("dump", "output did not parse")
        return
    if len(paths) == 1:
        unreadable[paths[0]] = first_line(err) or f"exit {code}"
        return
    mid = len(paths) // 2
    dump_isolating(base, cenv, tmp, paths[:mid], out, unreadable)
    dump_isolating(base, cenv, tmp, paths[mid:], out, unreadable)


def live_hash_run(a, home, repo, tmp, rec):
    if shutil.which("chezmoi") is None:
        raise LiveHashFail("chezmoi-missing", "chezmoi is not on PATH")
    cenv, genv = chezmoi_env(home), git_env()
    if not a.no_fetch:
        code, _out, err = run_cmd(["git", "-C", repo, "fetch", "origin", "main"], genv, None, "fetch")
        if code != 0:
            raise LiveHashFail("fetch", f"exit {code}: {first_line(err)}")
    code, out, _err = run_cmd(["git", "-C", repo, "rev-parse", "--verify", "--quiet", a.ref + "^{commit}"],
                              genv, None, "ref")
    if code != 0 or not out.strip():
        raise LiveHashFail("ref", a.ref)
    sha = out.decode().strip()
    rec["ref"] = sha
    code, data, err = run_cmd(["git", "-C", repo, "archive", sha], genv, None, "export")
    if code != 0:
        raise LiveHashFail("export", f"exit {code}: {first_line(err)}")
    export = os.path.join(tmp, "export")
    os.makedirs(export)
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        if hasattr(tarfile, "data_filter"):
            tf.extractall(export, filter="data")
        else:
            tf.extractall(export)
    externals_standin(export, tmp)
    cfg_path = a.config or next(
        (p for p in (os.path.join(os.path.expanduser("~"), ".config", "chezmoi", "chezmoi." + ext)
                     for ext in ("yaml", "yml", "toml", "json")) if os.path.isfile(p)), None)
    if cfg_path is None or not os.path.isfile(cfg_path):
        raise LiveHashFail("config", f"no chezmoi config at {cfg_path or 'the default paths'}")
    cfg = config_json(tmp, os.path.abspath(cfg_path), cenv)
    base = ["chezmoi", "--no-tty", "--config", cfg, "--config-format", "json", "--source", export,
            "--destination", home, "--persistent-state", os.path.join(tmp, "state.boltdb"),
            "--cache", os.path.join(tmp, "cache")]
    code, out, err = run_cmd(base + ["managed", "--include", "files,symlinks", "--exclude", "externals",
                                     "--path-style", "all", "--format", "json"], cenv, tmp, "managed")
    if code != 0:
        raise LiveHashFail("managed", f"exit {code}: {first_line(err)}")
    try:
        managed = json.loads(out)
    except ValueError:
        raise LiveHashFail("managed", "output did not parse")
    chosen = select_targets(managed)
    if not chosen:
        raise LiveHashFail("select-empty", "chezmoi managed listed no file or symlink targets")
    by_abs = {r["absolute"]: r for r in managed.values()}
    templates = template_map(export)
    skipped, dump_paths = [], []
    for path in chosen:
        src = by_abs[path]["sourceRelative"]
        name = os.path.basename(src)
        if src.endswith(".tmpl") or "encrypted_" in attr_prefixes(name):
            if runs_command(templates.get(src, ""), templates, name):
                skipped.append(path)
                continue
        dump_paths.append(path)
    unreadable, expected, dumped = {}, {}, {}
    if dump_paths:
        dump_isolating(base, cenv, tmp, dump_paths, dumped, unreadable)
    for path in dump_paths:
        if path in unreadable:
            continue
        key = home_key(path, home)
        if key in dumped:
            entry = expected_entry(dumped[key])
            if entry == NEEDS_RAW:
                c3, raw, _e = run_cmd(base + ["cat", "--", path], cenv, tmp, "dump")
                if c3 != 0:
                    unreadable[path] = f"cat exit {c3}"
                    continue
                entry = ("file", sha_digest(raw), bool(dumped[key].get("perm", 0) & 0o100))
            if entry == UNKNOWN:
                unreadable[path] = f"unsupported dump type {dumped[key].get('type')!r}"
                continue
            expected[path] = entry
        else:   # a successful dump left it out: a template that renders empty
            c4, raw, _e = run_cmd(base + ["cat", "--", path], cenv, tmp, "dump")
            entry = resolve_omitted(c4, raw, os.path.basename(by_abs[path]["sourceRelative"]))
            if entry == UNKNOWN:
                unreadable[path] = f"omitted from dump; cat exit {c4}"
            else:
                expected[path] = entry
    live = {}
    for path in dump_paths:
        if path in unreadable:
            continue
        try:
            live[path] = live_entry(path)
        except OSError as e:
            unreadable[path] = type(e).__name__
    cmp_expected = {p: e for p, e in expected.items() if p not in unreadable}
    findings = compare_targets(cmp_expected, {p: live[p] for p in cmp_expected if p in live})
    unreadable_paths, skipped_paths = sorted(unreadable), sorted(skipped)
    code, error = live_hash_exit(expected, findings, unreadable_paths,
                                 [home_key(p, home) for p in skipped_paths])
    for kind, path in findings:
        print(f"{kind}\t{path}")
    for path in unreadable_paths:
        print(f"unreadable\t{path}\t{unreadable[path]}")
    for path in skipped_paths:
        print(f"skipped\t{path}")
    print(f"checked {len(cmp_expected)}, drift {len(findings)}, ref {sha}")
    rec.update(checked=len(cmp_expected), drift=len(findings), unreadable=len(unreadable_paths),
               unreadable_paths=[{"path": p, "reason": unreadable[p]} for p in unreadable_paths],
               skipped_count=len(skipped_paths), skipped_paths=skipped_paths, error=error)
    return code


def live_hash(a):
    home = os.path.abspath(os.path.expanduser(a.home))
    repo = os.path.abspath(os.path.expanduser(a.repo))
    log_root = os.path.abspath(os.path.expanduser(a.log_root or os.path.join("~", ".local", "state", "main-audit")))
    rec = {"ts": stamp(), "ref": None, "checked": 0, "drift": 0, "exit": EXIT_INC, "duration_ms": 0,
           "unreadable": 0, "unreadable_paths": [], "skipped_count": 0, "skipped_paths": [], "error": None}
    t0 = time.time()
    code, tmp = EXIT_INC, None
    try:
        tmp = tempfile.mkdtemp(prefix="main-audit-live-hash-")
        code = live_hash_run(a, home, repo, tmp, rec)
    except LiveHashFail as e:
        rec["error"] = {"stage": e.stage, "detail": e.detail}
        print(f"live-hash: {e.stage}: {e.detail}", file=sys.stderr)
        code = EXIT_INC
    except Exception as e:
        # An error the run did not expect is still "could not finish": exit 2 and logged as internal. Python's own
        # exit 1 would read as drift to the unit and the journal, so the traceback goes to stderr and the code is 2.
        rec["error"] = {"stage": "internal", "detail": f"{type(e).__name__}: {e}"[:200]}
        traceback.print_exc()
        code = EXIT_INC
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    rec["exit"] = code
    rec["duration_ms"] = int((time.time() - t0) * 1000)
    try:
        os.makedirs(log_root, mode=0o700, exist_ok=True)
        with open(os.path.join(log_root, "live-hash.jsonl"), "a") as fh:
            fh.write(json.dumps({k: rec[k] for k in LIVE_HASH_KEYS}, sort_keys=True) + "\n")
    except OSError as e:
        # No log line means the run did not finish its own record: exit 2, never a traceback's 1.
        print(f"live-hash: log: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_INC
    return code


def subprocess_rev():
    code, out, _ = sh(["git", "-C", os.path.dirname(os.path.abspath(__file__)), "rev-parse", "HEAD"])
    return out.decode().strip() if code == 0 else "unknown"


# ---------------------------------------------------------------- repo-settings

RS_MERGE_FIELDS = (
    "allow_squash_merge", "allow_merge_commit", "allow_rebase_merge", "delete_branch_on_merge",
    "squash_merge_commit_title", "squash_merge_commit_message",
)
RS_SCANNING_FIELDS = ("secret_scanning", "secret_scanning_push_protection", "dependabot_security_updates")
RS_OTHER_FIELDS = (
    "private_vulnerability_reporting", "vulnerability_alerts", "security_policy",
    "main_required_checks", "main_allow_force_pushes", "main_allow_deletions", "labels", "forbidden_actions",
)
RS_ORDER = RS_MERGE_FIELDS + RS_SCANNING_FIELDS + RS_OTHER_FIELDS
RS_POLICY_QUERY = "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){isSecurityPolicyEnabled}}"


class RepoSettingsUnreadable(Exception):
    pass


def _rs_gh(args):
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True, env={**os.environ, "GH_CALLER": "main-audit-repo-settings"})
    except OSError as error:
        raise RepoSettingsUnreadable("gh could not start (%s)" % error.strerror)
    if result.returncode:
        raise RepoSettingsUnreadable((result.stderr or result.stdout).strip() or "gh exited %d" % result.returncode)
    return result.stdout


def _rs_gh_json(args):
    try:
        return json.loads(_rs_gh(args))
    except ValueError:
        raise RepoSettingsUnreadable("gh printed no JSON")


def _rs_field(data, *path):
    """data[path[0]][path[1]]...; RepoSettingsUnreadable when a step is missing: GitHub leaves out what the token may not see."""
    for step in path:
        if not isinstance(data, dict) or step not in data:
            raise RepoSettingsUnreadable("GitHub's answer has no %s" % ".".join(path))
        data = data[step]
    return data


def _rs_alerts_enabled(repo):
    """Dependabot alerts: GitHub answers 204 when on and 404 when off; any other failure is a value that could not be read."""
    try:
        _rs_gh(["api", "repos/%s/vulnerability-alerts" % repo])
        return True
    except RepoSettingsUnreadable as error:
        if "HTTP 404" in str(error):
            return False
        raise


def _rs_workflow_uses(repo, forbidden):
    try:
        listing = _rs_gh_json(["api", "repos/%s/contents/.github/workflows" % repo])
    except RepoSettingsUnreadable as error:
        if "HTTP 404" in str(error):
            return []
        raise
    found = []
    for entry in listing:
        if not entry["name"].endswith((".yml", ".yaml")):
            continue
        text = _rs_gh(["api", "-H", "Accept: application/vnd.github.raw", "repos/%s/contents/%s" % (repo, entry["path"])])
        for action in forbidden:
            if re.search(r"uses:\s*[\"']?%s(@|/|[\"'\s]|$)" % re.escape(action), text, re.M):
                found.append("%s in %s" % (action, entry["path"]))
    return sorted(found)


def _rs_readers(repo, forbidden):
    owner, name = repo.split("/")
    memo = {}

    def once(key, read):
        if key not in memo:
            try:
                memo[key] = (read(), None)
            except RepoSettingsUnreadable as error:
                memo[key] = (None, error)
        value, error = memo[key]
        if error:
            raise error
        return value

    settings = lambda: once("repo", lambda: _rs_gh_json(["api", "repos/" + repo]))
    protection = lambda: once("protection", lambda: _rs_gh_json(["api", "repos/%s/branches/main/protection" % repo]))
    reads = {key: (lambda key=key: _rs_field(settings(), key)) for key in RS_MERGE_FIELDS}
    reads.update({key: (lambda key=key: _rs_field(settings(), "security_and_analysis", key, "status")) for key in RS_SCANNING_FIELDS})
    reads["private_vulnerability_reporting"] = lambda: _rs_field(_rs_gh_json(["api", "repos/%s/private-vulnerability-reporting" % repo]), "enabled")
    reads["vulnerability_alerts"] = lambda: _rs_alerts_enabled(repo)
    reads["security_policy"] = lambda: _rs_field(
        _rs_gh_json(["api", "graphql", "-f", "query=" + RS_POLICY_QUERY, "-F", "owner=" + owner, "-F", "name=" + name]),
        "data", "repository", "isSecurityPolicyEnabled",
    )
    reads["main_required_checks"] = lambda: sorted(_rs_field(protection(), "required_status_checks", "contexts"))
    reads["main_allow_force_pushes"] = lambda: _rs_field(protection(), "allow_force_pushes", "enabled")
    reads["main_allow_deletions"] = lambda: _rs_field(protection(), "allow_deletions", "enabled")
    reads["labels"] = lambda: sorted(label["name"] for label in _rs_gh_json(["label", "list", "--repo", repo, "--limit", "200", "--json", "name"]))
    reads["forbidden_actions"] = lambda: _rs_workflow_uses(repo, forbidden)
    return settings, reads


def _rs_show(value):
    return value if isinstance(value, str) else json.dumps(value)


def _rs_compare(repo, entry):
    settings, reads = _rs_readers(repo, entry.get("forbidden_actions", []))
    try:
        if _rs_field(settings(), "archived") is True:
            return None
    except RepoSettingsUnreadable:
        # Keep checking independent settings. Readers reuse the cached result or error.
        pass
    lines = []
    for key in (k for k in RS_ORDER if k in entry):
        expected = sorted(entry[key]) if key in ("main_required_checks", "labels") else entry[key]
        if key == "forbidden_actions":
            expected_show, expected = "none of %s" % ", ".join(entry[key]), []
        else:
            expected_show = _rs_show(expected)
        try:
            read = reads[key]()
        except RepoSettingsUnreadable as error:
            lines.append(("unread", "could not read: %s: %s" % (key, error)))
            continue
        if read == expected:
            lines.append(("ok", "ok: %s = %s" % (key, expected_show)))
        else:
            lines.append(("differs", "differs: %s: expected %s, read %s" % (key, expected_show, _rs_show(read))))
    return lines


def _rs_write_log(log_root, record):
    path = os.path.join(log_root, "repo-settings.jsonl")
    try:
        os.makedirs(log_root, mode=0o700, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError as error:
        print("repo-settings: could not write %s: %s" % (path, error), file=sys.stderr)


def _rs_log_root(requested):
    return os.path.abspath(os.path.expanduser(
        requested or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "main-audit")
    ))


def _rs_record(repo_name=None):
    return {
        "action": "repo-settings",
        "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": repo_name, "differences": 0, "unreadable": 0, "detail": [], "error": None,
    }

def repo_settings(a):
    import tomllib
    expected_path = os.path.abspath(os.path.expanduser(a.expected or os.path.join("~", ".local", "share", "repo-settings-check", "expected.toml")))
    log_root = _rs_log_root(a.log_root)

    started = time.time()
    if a.repo is not None and not re.fullmatch(r"[\w.-]+/[\w.-]+", a.repo):
        err = "the repository is OWNER/REPO, not %r" % a.repo
        rec = _rs_record(a.repo)
        rec.update(error=err, exit=2, duration_ms=round((time.time() - started) * 1000))
        _rs_write_log(log_root, rec)
        print("repo-settings: %s\nusage: main-audit.py repo-settings [--expected FILE] [--log-root DIR] [OWNER/REPO]" % err, file=sys.stderr)
        return 2
    try:
        with open(expected_path, "rb") as handle:
            expected = tomllib.load(handle)
    except (OSError, ValueError) as error:
        err = "cannot read the expected file %s: %s" % (expected_path, error)
        rec = _rs_record(a.repo)
        rec.update(error=err, exit=2, duration_ms=round((time.time() - started) * 1000))
        _rs_write_log(log_root, rec)
        print("repo-settings: %s\nusage: main-audit.py repo-settings [--expected FILE] [--log-root DIR] [OWNER/REPO]" % err, file=sys.stderr)
        return 2

    if a.repo is not None:
        if a.repo not in expected:
            err = "%s has no table in %s" % (a.repo, expected_path)
            rec = _rs_record(a.repo)
            rec.update(error=err, exit=2, duration_ms=round((time.time() - started) * 1000))
            _rs_write_log(log_root, rec)
            print("repo-settings: %s\nusage: main-audit.py repo-settings [--expected FILE] [--log-root DIR] [OWNER/REPO]" % err, file=sys.stderr)
            return 2
        targets = [a.repo]
    else:
        targets = list(expected.keys())
        if not targets:
            err = "%s has no repository tables" % expected_path
            rec = _rs_record(None)
            rec.update(error=err, exit=2, duration_ms=round((time.time() - started) * 1000))
            _rs_write_log(log_root, rec)
            print("repo-settings: %s" % err, file=sys.stderr)
            return 2

    overall = 0
    for target in targets:
        t0 = time.time()
        rec = _rs_record(target)
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", target):
            err = "the repository is OWNER/REPO, not %r" % target
            rec.update(error=err, exit=2, duration_ms=round((time.time() - t0) * 1000))
            _rs_write_log(log_root, rec)
            print("repo-settings: %s" % err, file=sys.stderr)
            overall = 2
            continue
        unknown = sorted(set(expected[target]) - set(RS_ORDER))
        if unknown:
            err = "%s: unknown setting(s) %s" % (expected_path, ", ".join(unknown))
            rec.update(error=err, exit=2, duration_ms=round((time.time() - t0) * 1000))
            _rs_write_log(log_root, rec)
            print("repo-settings: %s" % err, file=sys.stderr)
            overall = 2
            continue
        lines = _rs_compare(target, expected[target])
        if lines is None:
            rec.update(skipped="archived", exit=0, duration_ms=round((time.time() - t0) * 1000))
            _rs_write_log(log_root, rec)
            continue
        if lines:
            print("\n".join(text for _, text in lines))
        rec["differences"] = sum(kind == "differs" for kind, _ in lines)
        rec["unreadable"] = sum(kind == "unread" for kind, _ in lines)
        rec["detail"] = [text for kind, text in lines if kind != "ok"]
        code = 1 if rec["differences"] or rec["unreadable"] else 0
        rec.update(exit=code, duration_ms=round((time.time() - t0) * 1000))
        _rs_write_log(log_root, rec)
        if code and overall == 0:
            overall = code
    return overall


def main(argv=None):
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            if argv[:1] == ["repo-settings"]:
                # Only retain the option name. Values and extra positional arguments can be private.
                option = next((word.split("=")[0] for word in message.split() if word.startswith("--")), "")
                reason = message.split(":", 1)[0] + (" " + option if option else "")
                record = _rs_record()
                record.update(error=reason, exit=2, duration_ms=round((time.monotonic() - started) * 1000))
                _rs_write_log(_rs_log_root(root.log_root), record)
            super().error(message)

    argv = sys.argv[1:] if argv is None else argv
    started = time.monotonic()
    if argv[:1] == ["repo-settings"]:
        roots = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
        roots.add_argument("--log-root")
        try:
            root, _ = roots.parse_known_args(argv[1:])
        except argparse.ArgumentError:
            root = argparse.Namespace(log_root=None)
    p = Parser(prog="main-audit.py", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="take a raw read-only snapshot")
    c.add_argument("--repo", required=True)
    c.add_argument("--base", required=True)
    c.add_argument("--tip", required=True)
    c.add_argument("--out", required=True)
    k = sub.add_parser("check", help="judge a snapshot offline")
    k.add_argument("--snapshot", required=True)
    k.add_argument("--producer-id", required=True)
    k.add_argument("--log-root")
    lh = sub.add_parser("live-hash", help="report files on this host that drift from origin/main (read only)")
    lh.add_argument("--ref", default="origin/main")
    lh.add_argument("--repo", default="~/.local/share/chezmoi")
    lh.add_argument("--home", default="~")
    lh.add_argument("--config")
    lh.add_argument("--no-fetch", action="store_true")
    lh.add_argument("--log-root")
    rs = sub.add_parser("repo-settings", help="compare live GitHub repository settings against expected.toml (read only)",
                        description="Accepted settings: " + ", ".join(RS_ORDER),
                        epilog="Skip archived repositories. Exit 0 when all checked settings agree, 1 for differences or unreadable values, 2 for bad arguments or expected files. Without OWNER/REPO check every table.")
    rs.add_argument("repo", nargs="?", metavar="OWNER/REPO")
    rs.add_argument("--expected", help="the expected-values TOML file (default ~/.local/share/repo-settings-check/expected.toml)")
    rs.add_argument("--log-root")
    try:
        a = p.parse_args(argv)
    except SystemExit as e:
        if argv[:1] == ["repo-settings"]:
            return e.code
        return EXIT_OK if e.code == 0 else EXIT_USAGE
    try:
        if a.cmd == "collect":
            return collect(a)
        if a.cmd == "live-hash":
            return live_hash(a)
        if a.cmd == "repo-settings":
            return repo_settings(a)
        return check(a)
    except Usage as e:
        print(f"usage: {e}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())

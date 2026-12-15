#!/usr/bin/env python3
"""Lock 3 on shartifacts: one shared rule for "this artifact is a sign-off document, so it must be vouched" (personal profile only).

Used by hooks/shartifact_vouch_gate.py (PreToolUse), by ~/.local/bin/shartifact-publish (the publisher) and by agent_check/adapters/vouch.py (the Stop rule `unvouched-artifact`).
No second copy of the rule exists anywhere: change.ts never classifies, it calls the publisher.

The rule
  - A title is sign-off class when it names a closeout, sign-off, audit, report, plan, intent, design doc or vouched document, anywhere in the title (case does not matter).
    Over-matching is accepted: a false block costs one `[DRAFT]` tag, and every denial is logged for the false-block review.
  - An artifact is a draft when its title carries `[DRAFT]` or starts with `Draft:`. Draft is the only bypass.
  - A sign-off-class, non-draft artifact must have, as its content, a first line `<!-- vouched-file: /abs/path -->` and then exactly the bytes of that file;
    and `vouch verify --json <path>` must exit 0 and report `sign_off` true (the one sign-off rule vouch states). A file let out at a lowered level, or with a failed check, is not signed off. The path is expanded (`~/`) before the
    call and before the comparison, because `vouch verify` echoes its argument verbatim.
  - A vouch record belongs to the file's bytes (vouch_disk.py hashes them), so the equality of content and file bytes is what binds the published text to the vouched one.

Environment (the tests use these): SHARTIFACT_VOUCH_BIN (the vouch command, default ~/.local/bin/vouch), SHARTIFACT_API_URL (default https://shartifacts.internal.cartwmic.com/api/artifacts),
SHARTIFACT_VOUCH_TIMEOUT (seconds for one vouch call or fetch, default 15). Kill switch: the file ~/.config/agent-harness/disable-shartifact-vouch turns the hook's vouch rule off.

The `state` command is this module's public interface for other components (the `unvouched-artifact` Stop rule runs it as a child process, so agent_check never imports this file):
  python3 shartifact_vouch.py state --path FILE [--budget S]
  python3 shartifact_vouch.py state --artifact ID [--budget S]
It prints one word, `passed`, `draft`, `unvouched` or `unreadable`, and exits 0. `unreadable` means the answer could not be established (no `vouch` binary, a timeout, a failed fetch): the caller decides whether to fail open.
"""
import argparse
import hashlib
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import json

DEFAULT_API = "https://shartifacts.internal.cartwmic.com/api/artifacts"
SIGN_OFF_CLASS = re.compile(r"\b(closeouts?|sign-?offs?|audits?|reports?|plans?|intents?|design docs?|design documents?|vouched)\b", re.IGNORECASE)
DRAFT = re.compile(r"\[draft\]|^\s*draft\s*:", re.IGNORECASE)
MARKER = re.compile(r"^<!-- vouched-file: (\S.*?) -->$")
# The sign-off answer is read from `vouch verify --json` (`sign_off`), never from its text.
KILL_SWITCH = ".config/agent-harness/disable-shartifact-vouch"
ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A shartifacts link in a reply: /view/<id>, /a/<id> and /preview/<id> are all the same artifact.
LINK = re.compile(r"/(?:view|a|preview)/([A-Za-z0-9_-]+)")


class Unreadable(Exception):
    """The vouch state could not be established (missing binary, unreadable file, timeout, failed fetch): the caller fails closed."""


def is_draft(title):
    return bool(DRAFT.search(title or ""))


def is_sign_off_class(title):
    return bool(SIGN_OFF_CLASS.search(title or ""))


def requires_vouch(title):
    """True for a sign-off-class title that is not a draft."""
    return is_sign_off_class(title) and not is_draft(title)


def draft_title(title):
    return title if is_draft(title) else "[DRAFT] " + title


def kill_switch_on():
    return os.path.exists(os.path.join(os.path.expanduser("~"), KILL_SWITCH))


def timeout_s():
    try:
        return float(os.environ.get("SHARTIFACT_VOUCH_TIMEOUT") or 15)
    except ValueError:
        return 15.0


def vouch_bin():
    return os.environ.get("SHARTIFACT_VOUCH_BIN") or os.path.expanduser("~/.local/bin/vouch")


def api_url():
    return (os.environ.get("SHARTIFACT_API_URL") or DEFAULT_API).rstrip("/")


def view_url(artifact_id):
    base = api_url()
    base = base[: -len("/api/artifacts")] if base.endswith("/api/artifacts") else base
    return "%s/view/%s" % (base, artifact_id)


def expand(path):
    return os.path.abspath(os.path.expanduser(path))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def split_marker(content):
    """(path, body) when the first line of `content` is the marker, else None. The body is everything after the first newline, byte for byte."""
    first, newline, body = content.partition("\n")
    if not newline:
        return None
    found = MARKER.match(first)
    return (found.group(1), body) if found else None


def with_marker(path, file_bytes):
    return "<!-- vouched-file: %s -->\n%s" % (path, file_bytes.decode("utf-8"))


def vouch_verify(path, budget=None):
    """True only for exit 0 and `sign_off` true in `vouch verify --json` for this path. Unreadable (never a pass) on a missing binary, a timeout or a crash."""
    binary = vouch_bin()
    if not os.access(binary, os.X_OK):
        raise Unreadable("vouch is not installed at %s, so the document cannot be checked" % binary)
    try:
        done = subprocess.run([binary, "verify", "--json", path], capture_output=True, text=True, timeout=budget or timeout_s(), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Unreadable("`vouch verify` did not answer in time")
    except OSError as exc:
        raise Unreadable("`vouch verify` could not be run (%s)" % type(exc).__name__)
    if done.returncode != 0:
        return False
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        return False
    return isinstance(answer, dict) and answer.get("sign_off") is True and answer.get("file") == path


def check_file(path, budget=None, raise_unreadable=False):
    """(ok, reason) for a file that is to be published as a sign-off document: it exists and `vouch verify` passes at sign-off.
    The publish gate fails closed on a verifier failure (ok False). The Stop rule's verifier passes `raise_unreadable` so a missing `vouch` or a timeout stays Unreadable and fails open."""
    path = expand(path)
    if not os.path.isfile(path):
        return False, "%s is not a readable file" % path
    try:
        passed = vouch_verify(path, budget)
    except Unreadable as exc:
        if raise_unreadable:
            raise
        return False, str(exc)
    if not passed:
        return False, "`vouch verify --json %s` does not report sign_off: run `vouch add %s --level sign-off` and the three checks first, or ask the owner to waive the findings (`vouch waive`)" % (path, path)
    return True, "vouched"


def check_content(content, budget=None, raise_unreadable=False):
    """(ok, reason): the content is the marker line plus exactly the bytes of a file that passes `vouch verify` at sign-off."""
    if not isinstance(content, str):
        return False, "the content is missing (an edit cannot be hash-checked: publish the full content)"
    found = split_marker(content)
    if not found:
        return False, "the first line must be `<!-- vouched-file: /abs/path -->` followed by the vouched file's exact text (use `shartifact-publish --sign-off FILE`)"
    raw_path, body = found
    path = expand(raw_path)
    if not os.path.isabs(os.path.expanduser(raw_path)):
        return False, "the vouched-file path must be absolute"
    try:
        with open(path, "rb") as handle:
            file_bytes = handle.read()
    except OSError:
        return False, "%s cannot be read, so the content cannot be tied to a vouched file" % path
    if sha(body.encode("utf-8")) != sha(file_bytes):
        return False, "the content is not the bytes of %s (it changed after it was vouched, or is another text)" % path
    return check_file(path, budget, raise_unreadable)


def fetch_artifact(artifact_id, budget=None):
    """{title, kind, content, version} of the latest revision. Unreadable on any failure."""
    if not ID.fullmatch(artifact_id or ""):
        raise Unreadable("%r is not an artifact id" % (artifact_id,))
    url = "%s/%s" % (api_url(), urllib.parse.quote(artifact_id, safe=""))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=budget or timeout_s()) as response:
            data = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        raise Unreadable("GET %s answered %d" % (url, exc.code))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unreadable("GET %s failed (%s)" % (url, type(exc).__name__))
    revisions = data.get("revisions") if isinstance(data, dict) else None
    if not isinstance(revisions, list) or not revisions or not isinstance(revisions[-1], dict):
        raise Unreadable("GET %s did not answer a revision" % url)
    last = revisions[-1]
    return {"title": str(last.get("title") or ""), "kind": str(last.get("kind") or ""), "content": last.get("content") if isinstance(last.get("content"), str) else None,
            "version": last.get("version")}


def artifact_state(artifact_id, budget=None):
    """'draft', 'vouched' or 'unvouched' for a published artifact. Unreadable when it cannot be fetched or the vouch check cannot run."""
    art = fetch_artifact(artifact_id, budget)
    if is_draft(art["title"]):
        return "draft", "the title is marked draft"
    if art["kind"] == "file":
        return "unvouched", "a file artifact carries no vouched marker"
    ok, reason = check_content(art["content"], budget)
    return ("vouched", reason) if ok else ("unvouched", reason)


def path_state(path, budget=None):
    """`passed`, `unvouched` or `unreadable` for a file a hand-off names. A missing file is unvouched; a missing `vouch` or a timeout is unreadable."""
    expanded = expand(path)
    if not os.path.isfile(expanded):
        return "unvouched"
    try:
        return "passed" if vouch_verify(expanded, budget) else "unvouched"
    except Unreadable:
        return "unreadable"


def published_state(artifact_id, budget=None):
    """`passed`, `draft`, `unvouched` or `unreadable` for a published artifact. The fetch and the check share one budget. Unlike `artifact_state`, a missing `vouch` or a timeout is `unreadable`, not `unvouched`."""
    budget = budget or timeout_s()
    started = time.monotonic()
    try:
        art = fetch_artifact(artifact_id, budget)
        if is_draft(art["title"]):
            return "draft"
        if art["kind"] == "file" or not (isinstance(art["content"], str) and split_marker(art["content"])):
            return "unvouched"
        left = budget - (time.monotonic() - started)
        if left <= 0.05:
            return "unreadable"
        ok, _reason = check_content(art["content"], left, raise_unreadable=True)
        return "passed" if ok else "unvouched"
    except Unreadable:
        return "unreadable"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="shartifact_vouch.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    state = sub.add_parser("state", help="print the vouch state of a file or a published artifact")
    which = state.add_mutually_exclusive_group(required=True)
    which.add_argument("--path")
    which.add_argument("--artifact")
    state.add_argument("--budget", type=float, default=None, help="seconds for the whole check (default SHARTIFACT_VOUCH_TIMEOUT)")
    args = parser.parse_args(argv)
    print(path_state(args.path, args.budget) if args.path is not None else published_state(args.artifact, args.budget))
    return 0


if __name__ == "__main__":
    sys.exit(main())

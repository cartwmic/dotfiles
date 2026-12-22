"""The `leak` check of t3_text_gate.py: no private detail and no key in text for a public repository.

It runs `public-text-check` (docs/public-text-check.md), the check behind the other doors, so there is one table of patterns, one list of private terms and one rule
for private repositories (not read). The text goes in private temporary files that are removed afterwards. PUBLIC_TEXT_SKIP is dropped: here T3_TEXT_LEAK_OFF is the
one way past.
"""
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

from t3_text_gate import CheckBroken

TIMEOUT_S = 25
# No GitHub owner can have a dot in its name, so this one is never found and the text is checked as public.
UNKNOWN_REPO = "unknown.invalid/unknown"
SLUG = r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+?)"
GITHUB_URL = re.compile(r"(?:https?://(?:[^@/]+@)?|ssh://(?:[^@/]+@)?|[^@/:]+@)?github\.com[:/]" + SLUG + r"(?:\.git)?(?:/.*)?")


# tool: the arguments of the tool that say where the text goes. Only these are read: T3 does not act on an argument the tool does not have.
PULL_REQUEST = ("repository", "environmentId")
LOCATION = {
    "pull_request_create": ("environmentId",),
    "pull_request_update": PULL_REQUEST,
    "pull_request_respond": PULL_REQUEST,
    "pull_request_review": PULL_REQUEST,
    "create_issue": ("scope", "projectId"),
    "comment_on_issue": ("url", "key", "projectId"),
}


def slug_of(address):
    """OWNER/REPO of a github.com address or a bare OWNER/REPO (with or without #N), else the unknown repository."""
    match = GITHUB_URL.fullmatch(address.strip()) or re.fullmatch(SLUG + r"(?:#\d+)?", address.strip())
    return match.group(1) if match else UNKNOWN_REPO


def repo_of(call):
    """Where the text is going: what the call names, else the git remote of the working folder. A call for another machine or project says nothing about this folder."""
    args = {key: call.args.get(key) for key in LOCATION[call.tool]}
    named = next((args[key] for key in ("repository", "url", "scope") if isinstance(args.get(key), str) and args[key].strip()), None)
    key = args.get("key")
    if named is None and isinstance(key, str) and not re.fullmatch(r"#?\d+", key.strip()):
        named = key
    if named is not None:
        return slug_of(named)
    if args.get("environmentId") or args.get("projectId"):
        return UNKNOWN_REPO
    cwd = call.cwd if isinstance(call.cwd, str) and os.path.isdir(call.cwd) else None
    try:
        done = subprocess.run(["git", "remote", "get-url", "origin"], cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return UNKNOWN_REPO
    # Only an address: a remote such as `../acme/app` is a folder, not a GitHub repository.
    return slug_of(done.stdout) if done.returncode == 0 and "github.com" in done.stdout else UNKNOWN_REPO


def run_checker(repo, files):
    """(exit status, stderr) of public-text-check. It has no time limit of its own and starts `gh`, so the whole process group is stopped at the limit."""
    script = os.path.join(os.path.expanduser("~"), ".local/bin/public-text-check")
    if not os.path.isfile(script):
        raise CheckBroken("public-text-check is missing (apply the dotfiles)")
    command = [sys.executable, "-I", script, "--repo", repo, "--caller", "t3-tools"]
    for surface, path in files:
        command += ["--file", "%s=%s" % (surface, path)]
    env = {key: value for key, value in os.environ.items() if key != "PUBLIC_TEXT_SKIP"}
    child = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        _, err = child.communicate(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.communicate()
        raise CheckBroken("public-text-check did not finish in %d s" % TIMEOUT_S)
    return child.returncode, err


def check(call):
    started = time.monotonic()
    repo = repo_of(call)
    # One file per surface. The checker names a hit by surface and line, so `origins` maps that back to the field and its own line.
    # A title is read as a commit message: a squash merge makes it one, and `--title` would put the text on a command line.
    origins, lines = {"commit": [], "comment": []}, {"commit": [], "comment": []}
    for field, text in call.texts:
        surface = "commit" if field == "title" else "comment"
        for number, line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
            origins[surface].append((field, number))
            lines[surface].append(line)
    with tempfile.TemporaryDirectory(prefix="t3-text-") as folder:  # mode 0700
        files = []
        for surface in (s for s in lines if lines[s]):
            path = os.path.join(folder, surface)
            with open(path, "wb") as handle:
                handle.write("\n".join(lines[surface]).encode("utf-8", "replace"))
            files.append((surface, path))
        status, err = run_checker(repo, files)
    details = {"repo": repo, "duration_s": round(time.monotonic() - started, 3)}
    if status == 0:
        return None, details
    if status != 1:
        raise CheckBroken("public-text-check could not check the text (exit %d; its log says why)" % status)
    hits = [origins[surface][int(number) - 1] + (name,) for surface, number, name in re.findall(r"^  (commit|comment):(\d+): (.+)$", err, re.M)]
    refusal = ("It would be public and holds a private detail or a key:\n%s\nfix: take the key out, or say it in plain words, and send it again. A false hit: post it with "
               "`pr-open`, `issue-open` or `gh` and PUBLIC_TEXT_SKIP=\"reason\", which is logged." % "\n".join("  %s line %d: %s" % hit for hit in hits))
    return refusal, {**details, "matched": [{"field": f, "line": n, "class": c} for f, n, c in hits]}

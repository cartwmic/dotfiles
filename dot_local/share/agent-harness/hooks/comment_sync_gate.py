#!/usr/bin/env python3
"""PreToolUse hook (personal profile only): refuses a write to a pull request or a page while comments on it are unread.

Registered on the `Bash` tool and on `mcp__shartifacts__update_artifact` (dot_claude/modify_settings.json.tmpl). Guarded:
  gh pr merge|comment|review|edit N            (the command is read with bash_rules.Walk and gh_command, so -R/--repo, wrappers and `&&` chains are seen)
  merge-pr.sh N                                (the coordinator and homelab merge scripts: the repo is the script's own checkout)
  pr-open --edit N                             (repo: --repo, else the origin of the folder it runs in)
  plane-page update --project P PAGE_ID        (a Plane page: "unread" means edited since the agent's last write, see comment-sync)
  mcp__shartifacts__update_artifact id=ID      (a shartifacts page; archiving several with `ids` writes no page and passes)
For each it runs `comment-sync check` on that target. Exit 0 lets the call run. Unread comments (exit 1), a target that cannot be read (3), a usage error (2), a missing
comment-sync or a crash deny it: exit 2 and the reason on stderr (the listing of what is unread, and the `comment-sync ack` to run once it is read). A guarded command
whose target cannot be named (`gh pr merge` with no number, or a branch name instead of a number) is denied with "name it". An origin that is not on GitHub is not a comment-sync
target, so it passes. A command that matches nothing above passes untouched, and a crash while reading a command that looks guarded denies; a crash on any other command allows.
Not covered: `gh api` writes, other hosts' pull requests, and the Antigravity, Codex and Cursor harnesses (Slice 2).

Every decision on a guarded command is one JSON line in ~/.local/state/agent-harness/guard.jsonl (AGENT_HARNESS_GUARD_LOG moves it): {ts, action allow|deny, rule comment-sync,
tool, cwd, matched (the guarded command's name), reason}. Never the command text or a comment.
Environment (the tests use these): COMMENT_SYNC_BIN (another comment-sync command; default ~/.local/bin/comment-sync).
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
LOOKS_GUARDED = re.compile(r"\bgh\b.*\bpr\b.*\b(merge|comment|review|edit)\b|\bpr-open\b.*--edit|\bplane-page\b.*\bupdate\b|\bmerge-pr(\.sh)?\b")
PR_VERBS = ("merge", "comment", "review", "edit")
GITHUB_ORIGIN = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
PR_URL = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)")
NAME_IT = "comment-sync gate: %s writes to a pull request or page, and the gate cannot tell which one (%s). Name it (a number, `-R OWNER/REPO`, a project and page id) so unread comments can be checked."


class Deny(Exception):
    """The call must not run: the text goes to stderr, exit 2."""


def github_repo(directory):
    """OWNER/REPO of the GitHub origin of `directory`, None when it has no origin or the origin is not on GitHub."""
    try:
        done = subprocess.run(["git", "-C", directory, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = GITHUB_ORIGIN.search(done.stdout.strip()) if done.returncode == 0 else None
    return "%s/%s" % found.groups() if found else None


def pr_target(repo_flag, operands, directory, what):
    """('--pr', OWNER/REPO#N) for a `gh pr` verb or a script, or None when the repo is not on GitHub. Deny when the number is missing."""
    if not operands:
        raise Deny(NAME_IT % (what, "no pull request number"))
    operand = operands[0]
    url = PR_URL.search(operand)
    if url:
        return "--pr", "%s/%s#%s" % url.groups()
    if not operand.isdigit():
        raise Deny(NAME_IT % (what, "%r is not a number" % operand))
    repo = repo_flag or github_repo(directory)
    if not repo:
        if repo_flag is None and not _has_origin(directory):
            raise Deny(NAME_IT % (what, "no git origin in %s" % directory))
        return None  # an origin that is not on GitHub is not a comment-sync target
    return "--pr", "%s#%s" % (repo, operand)


def _has_origin(directory):
    try:
        return subprocess.run(["git", "-C", directory, "remote", "get-url", "origin"], capture_output=True, timeout=3, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def flag_value(words, *names):
    """The value of the first of `names` (`--edit 5`, `--edit=5`) in `words`, else None."""
    for i, word in enumerate(words):
        for name in names:
            if word == name and i + 1 < len(words):
                return words[i + 1]
            if word.startswith(name + "="):
                return word[len(name) + 1:]
    return None


def plane_page_target(words):
    after = words[words.index("update") + 1:] if "update" in words else []
    positional, skip = [], False
    for word in after:
        if skip:
            skip = False
        elif word in ("--project", "--name", "--file"):
            skip = True
        elif not word.startswith("-"):
            positional.append(word)
    project = flag_value(words, "--project")
    if not project or not positional:
        raise Deny(NAME_IT % ("plane-page update", "a project and a page id are both needed"))
    return "--plane-page", "%s:%s" % (project, positional[0])


def bash_targets(command, cwd):
    """[(matched name, flag, ref)] for every guarded command in the text."""
    import bash_rules
    found = []
    walk = bash_rules.Walk(command, cwd=cwd)
    for cmd in walk.cmds:
        name = os.path.basename(cmd.words[0])
        directory = cmd.cwd or cwd
        if name == "gh":
            gh = bash_rules.gh_command(cmd.words[1:])
            if gh is not None and gh.group == "pr" and gh.verb in PR_VERBS:
                target = pr_target(gh.argv.value("repo"), gh.operands, directory, "gh pr " + gh.verb)
                if target:
                    found.append(("gh pr " + gh.verb,) + target)
        elif name == "merge-pr.sh":
            positional = [w for w in cmd.words[1:] if not w.startswith("-")]
            raw_script = os.path.expanduser(cmd.words[0])
            resolved_script = raw_script if os.path.isabs(raw_script) else os.path.join(directory, raw_script)
            script_dir = os.path.dirname(os.path.realpath(resolved_script))
            target = pr_target(None, positional[:1], script_dir, "merge-pr.sh")
            if target:
                found.append(("merge-pr.sh",) + target)
        elif name == "pr-open" and ("--edit" in cmd.words or any(w.startswith("--edit=") for w in cmd.words)):
            number = flag_value(cmd.words[1:], "--edit")
            target = pr_target(flag_value(cmd.words[1:], "--repo", "-R"), [number] if number else [], directory, "pr-open --edit")
            if target:
                found.append(("pr-open --edit",) + target)
        elif name == "plane-page" and cmd.words[1:2] == ["update"]:
            found.append(("plane-page update",) + plane_page_target(cmd.words[1:]))
    return found


def targets(data):
    tool, tool_input = data.get("tool_name"), data.get("tool_input") or {}
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else os.getcwd()
    if tool == "mcp__shartifacts__update_artifact":
        page = tool_input.get("id")
        return [("shartifacts update", "--shartifact", page)] if isinstance(page, str) and page else (
            [] if tool_input.get("ids") else [("shartifacts update", "--shartifact", "")])
    if tool != "Bash":
        return []
    command = tool_input.get("command")
    if not isinstance(command, str) or not command:
        return []
    try:
        sys.path.insert(0, HERE)
        return bash_targets(command, cwd)
    except Deny:
        raise
    except Exception as exc:
        if LOOKS_GUARDED.search(command):
            raise Deny("comment-sync gate: could not read a command that looks like a write to a pull request or page (%s). Run it in a simpler form (one command, the pull request named by number)." % type(exc).__name__)
        return []


def check(flag, ref):
    """(exit code, stdout, stderr) of `comment-sync check`."""
    binary = os.environ.get("COMMENT_SYNC_BIN") or os.path.expanduser("~/.local/bin/comment-sync")
    if not ref:
        return 2, "", "the page id is missing"
    if not os.access(binary, os.X_OK):
        return 3, "", "comment-sync is not installed at %s, so unread comments cannot be checked" % binary
    try:
        done = subprocess.run([binary, "check", flag, ref], capture_output=True, text=True, timeout=25, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 3, "", "comment-sync check did not answer within 25 seconds"
    except OSError as exc:
        return 3, "", "comment-sync could not be run (%s)" % type(exc).__name__
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def log(action, tool, cwd, matched, reason):
    path = Path(os.environ.get("AGENT_HARNESS_GUARD_LOG") or Path.home() / ".local/state/agent-harness/guard.jsonl")
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "action": action, "rule": "comment-sync", "tool": tool, "cwd": cwd, "matched": matched, "reason": reason}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def decide(data):
    """Returns the denial text, or None to allow. Logs each guarded decision."""
    tool = data.get("tool_name")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    try:
        found = targets(data)
    except Deny as exc:
        log("deny", tool, cwd, None, "target cannot be named or command cannot be read")
        return str(exc)
    for matched, flag, ref in found:
        code, out, err = check(flag, ref)
        if code == 0:
            log("allow", tool, cwd, matched, "no unread comments")
            continue
        if code == 1:
            log("deny", tool, cwd, matched, "unread comments")
            return "comment-sync gate: %s is refused while %s has comments you have not read.\n%s\nRead and answer them, then run `comment-sync ack %s %s` and run the command again." % (matched, ref, out, flag, ref)
        log("deny", tool, cwd, matched, "comment-sync exit %d" % code)
        return "comment-sync gate: %s is refused because comment-sync could not check %s (exit %d): %s" % (matched, ref or "the page", code, err or out or "no message")
    return None


def main():
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        return 0  # input this hook cannot read is not a guarded call it can name
    if not isinstance(data, dict):
        return 0
    try:
        denial = decide(data)
    except Exception as exc:  # a bug while deciding a guarded call must not let the write through
        denial = "comment-sync gate: failed while checking (%s); the call is refused." % type(exc).__name__
        if data.get("tool_name") == "Bash" and not LOOKS_GUARDED.search(str((data.get("tool_input") or {}).get("command", ""))):
            return 0
    if denial:
        print(denial, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

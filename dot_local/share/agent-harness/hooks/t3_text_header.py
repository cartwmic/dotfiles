"""The `header` check of t3_text_gate.py: a comment an agent sends with T3's own tools starts with the agent-written header (docs/gh-wrapper.md).

The gh wrapper refuses the same text on the way through `gh`. The form of the header, the words of the refusals and the switch are the wrapper's own, read from its
installed lib, so there is one copy of each. `off` in ~/.config/gh-wrapper/policy turns both routes off.
"""
import os
import re
import sys
from urllib.parse import urlsplit

from t3_text_gate import CheckBroken

LIB = ".local/share/gh-wrapper/lib"
JIRA_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")
AGAIN = {
    "pull_request_respond": "If the call had `resolved`, send it again without the text.",
    "pull_request_review": "Put it at the start of `body`, also when the review has only line comments.",
    "comment_on_issue": "Put it at the start of `body`.",
}


def wrapper():
    """The wrapper's modules (gh_agent_header, gh_comment_check, gh_policy)."""
    lib = os.path.join(os.path.expanduser("~"), LIB)
    if lib not in sys.path:
        sys.path.append(lib)
    try:
        import gh_agent_header
        import gh_comment_check
        import gh_policy
    except ImportError:
        raise CheckBroken("the gh wrapper is missing (apply the dotfiles)")
    return gh_agent_header, gh_comment_check, gh_policy


def tracker(args):
    """Where comment_on_issue writes: "github", "other", or None when the call does not say. The same tool writes to trackers whose comments a customer reads."""
    url, key = (args.get(name).strip() if isinstance(args.get(name), str) else "" for name in ("url", "key"))
    if url:
        try:
            host = urlsplit(url if "://" in url else "//" + url).hostname
        except ValueError:
            return None
        return None if not host else "github" if host in ("github.com", "www.github.com") else "other"
    return "other" if JIRA_KEY.fullmatch(key) else None


def check(call):
    agent_header, comment_check, policy = wrapper()
    if not policy.enabled():
        return None, {"reason": "switched-off"}
    if agent_header.starts_with_header(dict(call.texts).get("body", "")):
        return None, {"reason": "header"}
    if call.tool == "comment_on_issue":
        where = tracker(call.args)
        if where == "other":
            return None, {"reason": "other-tracker"}
        if where is None:
            return ("The call does not say which tracker the issue is on. Send it again with the issue's link in `url`. On GitHub the text also has to start with the "
                    "agent-written header. " + comment_check.BY_HAND + AGAIN[call.tool]), {"reason": "no-link"}
    how = comment_check.REPLY_TOOL + " " if call.tool == "pull_request_respond" else comment_check.BY_HAND
    return "%s%s. %s%s" % (comment_check.NO_HEADER[0].upper(), comment_check.NO_HEADER[1:], how, AGAIN[call.tool]), {"reason": "no-header"}

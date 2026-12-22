"""The comment layer of the gh wrapper: an agent's GitHub comment starts with the agent-written header. docs/gh-wrapper.md, The agent-written header.

This file is only the way in. The check is gh_comment_check.py, and it is loaded here, inside the call, so that nothing it does can reach the older rules in
gh_policy.py: they have already run. It acts only where ~/.config/gh-wrapper/policy says `on`, as they do.

A check that fails (an exception, a file that does not parse, a missing file) is one `failed` line in policy.jsonl and one warning line, and gh runs.
"""
import gh_policy
from gh_layers import Stop

RULE = "agent-header"


def before(call):
    if not gh_policy.enabled():
        return
    try:
        import gh_comment_check
        gh_comment_check.before(call, RULE)
    except Stop:
        raise
    except Exception as e:
        failed(e, call.klass)
        raise      # the seam prints the one warning line and lets the call go


def failed(error, klass=None):
    """The policy.jsonl line of a check that did not run. The reason is the exception's type: its message could hold a piece of the text."""
    try:
        from gh_agent_header import marked
        marker = marked()
    except Exception:
        marker = None      # the header file is what broke, so nothing says which names are markers
    gh_policy.log(RULE, "failed", klass, reason=type(error).__name__, marker=marker)

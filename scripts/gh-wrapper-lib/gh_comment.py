"""The comment layer of the gh wrapper: an agent's GitHub comment starts with the agent-written header. docs/gh-wrapper.md, The agent-written header.

This file is only the way in. The check is gh_comment_check.py, and it is loaded here, inside the call, so that nothing it does can reach the older rules in
gh_policy.py: they have already run. It acts only where ~/.config/gh-wrapper/policy says `on`, as they do.

A check that fails (an exception, a file that does not parse, a missing file) is one `failed` line in policy.jsonl and one warning line, and gh runs.
"""
# --- private-words: personal only (begin) ---
import shutil
# --- private-words: personal only (end) ---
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
        gh_policy.log_check_failed(RULE, e, call.klass)
        raise      # the seam prints the one warning line and lets the call go
# --- private-words: personal only (begin) ---


def after(call):
    folder = getattr(call, "_checked_dir", None)
    if folder:
        shutil.rmtree(folder, ignore_errors=True)
# --- private-words: personal only (end) ---

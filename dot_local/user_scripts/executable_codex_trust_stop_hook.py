#!/usr/bin/env python3
"""Trust the agent-check Stop hook in Codex. Personal profile only.

The same review codex_trust_hooks.py does for the pattern-kill guard, for the one other hook we install: the `stop` handler in ~/.codex/hooks.json whose
command EQUALS the agent-check Stop command (.chezmoitemplates/codex_agent_check_stop_command). It reuses that script's Codex discovery and app-server client,
which is unchanged and still the only thing the work profile gets. Codex skips a hook that is new or changed until it is trusted, silently.

    codex_trust_stop_hook.py --command STOP            trust it when untrusted or modified; exit 1 and a loud line when it is missing or still not trusted
    codex_trust_stop_hook.py --command STOP --check    only report; exit 1 when it is not trusted
    codex_trust_stop_hook.py --command CMD --event preToolUse --label "comment-sync gate"    the same for another hook of ours: the handler of Codex event
                                                       EVENT (as `hooks/list` names it: stop, preToolUse, userPromptSubmit) whose command equals CMD. The comment-sync
                                                       adapter's two hooks are trusted this way (run_after_90_codex_hook_trust.sh.tmpl); with no --event it is `stop`.

STOP is also read from $CODEX_AGENT_CHECK_STOP_COMMAND. With no codex binary it prints one INFO line and exits 0 (--check: 1). Every other hook is left alone.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import codex_trust_hooks as base  # noqa: E402  (the shared script, deployed beside this one)


def stop_hooks(server, command, event="stop"):
    """The `event` hooks (default `stop`) Codex lists in a hooks.json whose command equals `command` exactly."""
    result = server.call("hooks/list", {"cwds": [os.path.expanduser("~")]})
    return [h for entry in result.get("data", []) for h in entry.get("hooks", [])
            if h.get("command") == command and h.get("eventName") == event and str(h.get("sourcePath", "")).endswith("hooks.json")]


def connect(candidates, command, event="stop"):
    """The first candidate that starts and answers hooks/list, as (server, codex, hooks); the same fallback as the guard's script."""
    failures = []
    for codex in candidates:
        try:
            server = base.Server(codex)
        except Exception as error:
            failures.append("%s: %s" % (codex, error))
            print("[codex_trust_stop_hook] INFO: %s did not start (%s); trying the next codex" % (codex, error))
            continue
        try:
            return server, codex, stop_hooks(server, command, event)
        except Exception as error:
            server.close()
            failures.append("%s: %s" % (codex, error))
            print("[codex_trust_stop_hook] INFO: %s started but did not answer (%s); trying the next codex" % (codex, error))
    raise RuntimeError("no codex binary answered (%s)" % "; ".join(failures))


def main(argv):
    check = "--check" in argv
    event, label = "stop", "agent-check Stop"
    if "--event" in argv and argv.index("--event") + 1 < len(argv):
        event = argv[argv.index("--event") + 1]
        label = event
    if "--label" in argv and argv.index("--label") + 1 < len(argv):
        label = argv[argv.index("--label") + 1]
    command = os.environ.get("CODEX_AGENT_CHECK_STOP_COMMAND", "")
    if "--command" in argv and argv.index("--command") + 1 < len(argv):
        command = argv[argv.index("--command") + 1]
    if not command:
        print("[codex_trust_stop_hook] ERROR: no Stop command (pass --command CMD or set CODEX_AGENT_CHECK_STOP_COMMAND)")
        return 1
    candidates = base.codex_candidates()
    if not candidates:
        print("[codex_trust_stop_hook] INFO: no codex binary found; the Codex %s hook cannot be trusted here" % label)
        return 1 if check else 0
    try:
        server, codex, hooks = connect(candidates, command, event)
    except RuntimeError as error:
        print("[codex_trust_stop_hook] WARN: %s" % error)
        return 1
    try:
        if not hooks:
            print("[codex_trust_stop_hook] WARN: Codex lists no %s hook in a hooks.json (is ~/.codex/hooks.json valid JSON with the group?)" % label)
            return 1
        pending = [h for h in hooks if h.get("trustStatus") not in ("trusted", "managed")]
        if check:
            print("[codex_trust_stop_hook] %s: %s" % (codex, ", ".join("%s %s" % (h["key"], h.get("trustStatus")) for h in hooks)))
            return 1 if pending else 0
        for hook in pending:
            server.call("config/value/write", {"keyPath": "hooks.state", "mergeStrategy": "upsert",
                                                "value": {hook["key"]: {"trusted_hash": hook["currentHash"]}}})
        still = [h for h in stop_hooks(server, command, event) if h.get("trustStatus") not in ("trusted", "managed")]
        if still:
            print("[codex_trust_stop_hook] WARN: the Codex %s hook is still %s after trusting it" % (label, still[0].get("trustStatus")))
            return 1
        print("[codex_trust_stop_hook] Codex %s hook trusted: %d trusted now, %d already were (codex %s)" % (label, len(pending), len(hooks) - len(pending), codex))
        return 0
    except Exception as error:  # reported loudly; the caller decides whether it fails anything
        print("[codex_trust_stop_hook] WARN: %s" % error)
        return 1
    finally:
        server.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

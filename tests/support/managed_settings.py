"""Claude's rendered settings without what every render adds, for a suite that is about something else. Each entry has its own suite: tests/README.md."""
HOOKS = ("refuse_pattern_kill.py", "shartifact_vouch_gate.py", "browse_only_hook.py", "caller_limits.py", "lead_turn_end.py", "bin/agent-check", "stop_running_jobs.py")
ADVISOR = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"


def without_guard(settings):
    hooks = settings.get("hooks", {})
    for event, groups in list(hooks.items()):
        kept = [g for g in groups if not any(name in h.get("command", "") for h in g.get("hooks", []) for name in HOOKS)]
        if kept != groups:
            hooks[event] = kept
    settings["hooks"] = {event: groups for event, groups in hooks.items() if groups}
    settings["env"] = {name: value for name, value in settings.get("env", {}).items() if name != ADVISOR}
    if "Artifact" in settings.get("permissions", {}).get("deny", []):
        del settings["permissions"]
    for key in ("hooks", "env"):
        if not settings[key]:
            del settings[key]
    return settings

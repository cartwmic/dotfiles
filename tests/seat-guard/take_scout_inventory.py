#!/usr/bin/env python3
"""Take the tool names a real scout session offers, and write them sorted to scout_tools.json (names only).

Runs `claude -p --settings ~/.claude/fleet/seat-scout.json --mcp-config ~/.claude/fleet/mcp-scout.json --strict-mcp-config` with
(strict: without it, user-level MCP servers add 262 tools, which scout's mcp_scope "none" does not give it) with
`--output-format stream-json --verbose` and the prompt "reply ok", reads the `tools` list of the `system`/`init` event,
and writes it. Fails (exit 1) when the init event or the list is missing or empty: a missing inventory never passes.
Usage: python3 tests/seat-guard/take_scout_inventory.py [--out FILE]
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
SETTINGS = os.path.join(HOME, ".claude", "fleet", "seat-scout.json")
MCP = os.path.join(HOME, ".claude", "fleet", "mcp-scout.json")
DEFAULT_OUT = os.path.join(HERE, "scout_tools.json")


def init_tools(stream):
    """The `tools` list from the first system/init event in stream-json text, or None."""
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == "init":
            tools = event.get("tools")
            return tools if isinstance(tools, list) else None
    return None


def main(argv):
    out = DEFAULT_OUT
    if argv[:1] == ["--out"] and len(argv) == 2:
        out = argv[1]
    for path in (SETTINGS, MCP):
        if not os.path.isfile(path):
            print("take_scout_inventory: missing %s" % path, file=sys.stderr)
            return 1
    cmd = ["claude", "-p", "--settings", SETTINGS, "--mcp-config", MCP, "--strict-mcp-config", "--output-format", "stream-json", "--verbose", "reply ok"]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    tools = init_tools(result.stdout)
    if not tools or not all(isinstance(t, str) and t for t in tools):
        print("take_scout_inventory: no system/init tools list (exit %d): %s" % (result.returncode, result.stderr[-400:]), file=sys.stderr)
        return 1
    names = sorted(set(tools))
    with open(out, "w", encoding="utf-8") as f:
        json.dump(names, f, indent=2)
        f.write("\n")
    print("take_scout_inventory: %d tool names -> %s" % (len(names), out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

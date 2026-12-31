"""The official Plane MCP program (plane-mcp-server) with one rule of ours: it closes no item. `plane-item transition` does, because it checks what the owner now has, and that nothing of theirs is given up unseen.

Both ways the Plane tools are served use it: `plane-mcp` runs this file as a private copy on stdin, and the shared copy (../plane-shared/server.py) takes `plane_tools` from it.
"""
import asyncio
import fcntl
import os
from pathlib import Path

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from plane_mcp.__main__ import get_stdio_mcp
from plane_mcp.client import get_plane_client_context

WRITES = {"workitem", "create_work_item", "update_work_item"}  # the program still answers to the last two, its old names. No other tool takes a state for an item.
REFUSED = 'Nothing was written. An item is finished only with: plane-item transition <ITEM> --state Done --owner-has "<what the owner now has, checked against their words>", and cancelled only with --state Cancelled and --goes-on <ITEM where it goes on> or --signed-off "<their stop and its message>"'


def group_of(project, state):
    """The state's group. When Plane does not say, the error ends the call, so nothing is written unchecked."""
    client, workspace = get_plane_client_context()
    return client.states.retrieve(workspace, project, state).group


class DoneRule(Middleware):
    async def on_call_tool(self, context, call_next):
        given = context.message.arguments or {}
        if context.message.name in WRITES and given.get("state") and await asyncio.to_thread(group_of, given.get("project_id"), given["state"]) in ("completed", "cancelled"):
            raise ToolError(REFUSED)
        if (context.message.name == "manage_work_item_label" or
                context.message.name in WRITES and (given.get("action") == "manage_label" or given.get("labels") is not None)):
            root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
            lock = root / "agent-harness/plane-item.lock"
            lock.parent.mkdir(parents=True, exist_ok=True)
            with lock.open("a") as handle:
                await asyncio.to_thread(fcntl.flock, handle, fcntl.LOCK_EX)
                return await call_next(context)
        return await call_next(context)


def plane_tools():
    tools = get_stdio_mcp()
    tools.add_middleware(DoneRule())  # last, so it sees the arguments as the tool will get them
    return tools


if __name__ == "__main__":
    plane_tools().run()

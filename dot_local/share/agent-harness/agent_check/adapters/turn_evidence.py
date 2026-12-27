from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from agent_check.domain.promise_check import (
    LookupResult,
    NamedReference,
    OpenReference,
    TurnCreation,
    TurnToolEvent,
    extract_turn_creations,
    find_creation_command,
)


TAIL_BYTES = 2_000_000
LOOKUP_TIMEOUT_S = 5.0
CLOSED_PLANE_GROUPS = frozenset({"completed", "cancelled"})
CLOSED_PLANE_STATES = frozenset({"done", "cancelled", "canceled"})
_AGY_LINE_EXIT_RE = re.compile(r"(?:^|\n)\s*Command exited with code\s+([1-9]\d*)\b")
_AGY_TASK_ID_RE = re.compile(r"task id:\s*(\S+)", re.IGNORECASE)
_AGY_TASK_DONE_RE = re.compile(r'Task id\s+"([^"]+)"\s+finished with result:(.*)', re.DOTALL)
_HEX_RE = re.compile(r"^[0-9a-f]{8,32}$")
_CARD_OPEN_RUN_RE = re.compile(r"\bCard(?: open:\s*run\s+|:\s*)([0-9a-f]{8,32})\b", re.IGNORECASE)
_DECISION_NOT_CARD_RE = re.compile(r"The decision inbox is off|Not opened:", re.IGNORECASE)
_REPO_HINT_RE = re.compile(r"(?:github\.com/|-R\s+|--repo(?:=|\s+))([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")


def _read_tail_lines(path: Path) -> List[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - TAIL_BYTES))
        chunk = fh.read()
    lines = chunk.decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]
    return lines


def _path_in_git_repo(path_str: str, cwd: Optional[str] = None) -> bool:
    if not path_str or not path_str.strip():
        return False
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        base = Path(cwd).expanduser() if cwd else Path.cwd()
        p = base / p
    p = p.resolve(strict=False)
    cur = p if p.is_dir() else p.parent
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    if cur == cur.parent:
        return False
    check = cur
    while True:
        if (check / ".git").exists():
            return True
        if check == check.parent:
            return False
        check = check.parent


def _is_stop_feedback_text(content: object) -> bool:
    if isinstance(content, str):
        return content.lstrip().startswith("Stop hook feedback:")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                if block["text"].lstrip().startswith("Stop hook feedback:"):
                    return True
            elif isinstance(block, str) and block.lstrip().startswith("Stop hook feedback:"):
                return True
    return False


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def _compact_output(full_text: str) -> str:
    head = full_text[:400]
    extras = []
    for m in _CARD_OPEN_RUN_RE.finditer(full_text):
        marker = m.group(0)
        if marker not in head and marker not in extras:
            extras.append(marker)
    return f"{head} {' '.join(extras)}" if extras else head


def _unquote_arg(val: object) -> str:
    if not isinstance(val, str):
        return json.dumps(val, separators=(",", ":")) if isinstance(val, (dict, list)) else str(val or "")
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            parsed = json.loads(s)
            if isinstance(parsed, str):
                return parsed
        except ValueError:
            pass
    return val


def _fold_excerpt(raw: str, limit: int = 2400) -> str:
    folded = " ".join(raw.split())
    if len(folded) <= limit:
        return folded
    half = limit // 2
    return f"{folded[:half]} ... {folded[-half:]}"


def _edit_detail(inp: dict) -> str:
    for key in ("new_string", "Replacement", "content", "Content", "new_source", "newText", "contents"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return _fold_excerpt(_unquote_arg(val), 2400)
    for list_key in ("Edits", "edits"):
        edits = inp.get(list_key)
        if isinstance(edits, str) and edits.lstrip().startswith("["):
            try:
                edits = json.loads(edits)
            except ValueError:
                edits = None
        if isinstance(edits, list) and edits:
            parts = []
            for item in edits[:8]:
                if isinstance(item, dict):
                    for k in ("Replacement", "newText", "new_string"):
                        if isinstance(item.get(k), str) and item[k].strip():
                            parts.append(" ".join(item[k].split())[:400])
                            break
            if parts:
                return "; ".join(parts)
    return ""


def cursor_completed_tool(data: dict) -> Optional[dict]:
    from agent_check.usecases.engine import scrub_secrets

    if "file_path" in data:
        path = data["file_path"]
        if not isinstance(path, str) or not _path_in_git_repo(path):
            return None
        changes = []
        for edit in data.get("edits") or ():
            old, new = edit.get("old_string"), edit.get("new_string")
            if new == old or not isinstance(new, str):
                continue
            if old and not new.strip():
                changes.append(f"Removed: {old}")
            if new:
                changes.append(f"Added: {new}")
        if not changes:
            return None
        detail = _fold_excerpt(scrub_secrets(" ".join(changes)))
        return {"name": "edit", "input": {"path": path, "new_string": detail}}

    name, args, result = data.get("tool_name"), data.get("tool_input"), data.get("tool_output")
    if isinstance(result, str):
        result = json.loads(result)
    if not isinstance(args, dict) or not isinstance(result, dict) or not result:
        return None
    if any(result.get(k) for k in ("error", "rejected", "permissionDenied", "isError")):
        return None
    if name == "Shell":
        command = args.get("command")
        if not isinstance(command, str) or not command or result.get("exitCode") != 0:
            return None
        cwd = args.get("cwd") or data.get("cwd") or os.getcwd()
        output = ""
        if find_creation_command(command):
            output = _compact_output(scrub_secrets(str(result.get("output") or "")))
        elif not _path_in_git_repo(cwd):
            return None
        return {"name": "bash", "input": {"command": scrub_secrets(command), "cwd": cwd}, "output": output}
    if name == "CallDynamicTool":
        namespace = str(args.get("namespace")).replace("-", "_").removeprefix("mcp__")
        name = f"mcp__{namespace}__{args.get('toolName')}"
        args = args.get("arguments")
        if isinstance(args, str):
            args = json.loads(args)
    else:
        name = {"MCP:workitem": "mcp__plane__workitem", "MCP:t3_thread_launch": "mcp__t3_code__t3_thread_launch"}.get(name)
    if name == "mcp__t3_code_direct__t3_thread_launch":
        name = "mcp__t3_code__t3_thread_launch"
    if not isinstance(args, dict) or name not in ("mcp__plane__workitem", "mcp__t3_code__t3_thread_launch"):
        return None
    if name == "mcp__plane__workitem" and args.get("action") != "create":
        return None
    return {"name": name, "input": json.loads(scrub_secrets(json.dumps(args))),
            "output": _compact_output(scrub_secrets(json.dumps(result)))}


def _decision_open_failed_output(command: str, output: str) -> bool:
    return bool(command and "decision-open" in command and _DECISION_NOT_CARD_RE.search(output))


def _add_command(events: List[TurnToolEvent], args: str, output: str) -> None:
    try:
        parts = shlex.split(args)
    except ValueError:
        return
    command = parts[2] if len(parts) == 3 and parts[1] in ("-lc", "-c") else args
    if not _decision_open_failed_output(command, output):
        events.append(TurnToolEvent("command", "", command=command, output=_compact_output(output)))


def _events_from_claude_rows(rows: Sequence[dict]) -> Tuple[List[TurnToolEvent], Optional[str]]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, List[int]] = {}
    session_cwd: Optional[str] = None
    for row in rows:
        if isinstance(row.get("cwd"), str) and row["cwd"].strip():
            session_cwd = row["cwd"]
        rtype = row.get("type")
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        role = msg.get("role") or row.get("role")
        content = msg.get("content") if "content" in msg else row.get("content")
        if rtype == "user" or role == "user":
            if isinstance(content, list):
                saw_tool_result = False
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        saw_tool_result = True
                        cid = str(block.get("tool_use_id") or "")
                        if cid in by_call_id:
                            out_text = _result_text(block.get("content"))
                            is_err = bool(block.get("is_error"))
                            for idx in by_call_id[cid]:
                                ev = events[idx]
                                failed = is_err or _decision_open_failed_output(ev.command, out_text)
                                events[idx] = TurnToolEvent(
                                    ev.kind,
                                    ev.name,
                                    ev.command,
                                    ev.args_text,
                                    ev.path,
                                    ev.detail,
                                    _compact_output(out_text),
                                    failed,
                                    True,
                                    ev.in_repo,
                                )
                if saw_tool_result and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    continue
            if row.get("isMeta") is True or _is_stop_feedback_text(content):
                continue
            events.clear()
            by_call_id.clear()
            continue
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                cid = str(block.get("id") or "")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                if name == "Bash":
                    ev = TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or ""), confirmed=False)
                else:
                    path = str(inp.get("file_path") or inp.get("path") or inp.get("Path") or "")
                    in_repo = _path_in_git_repo(path, cwd=session_cwd) if path else False
                    ev = TurnToolEvent(
                        kind="tool",
                        name=name,
                        args_text=json.dumps(inp, separators=(",", ":"))[:1500],
                        path=path,
                        detail=_edit_detail(inp),
                        confirmed=False,
                        in_repo=in_repo,
                    )
                if cid:
                    by_call_id.setdefault(cid, []).append(len(events))
                events.append(ev)
    return events, session_cwd


def _events_from_antigravity_rows(rows: Sequence[dict]) -> Tuple[List[TurnToolEvent], Optional[str]]:
    steps = {}
    for row in rows:
        if isinstance(row.get("step_index"), int):
            steps[row["step_index"]] = row
    ordered = [steps[idx] for idx in sorted(steps)]

    last_user_pos = -1
    session_cwd: Optional[str] = None
    for pos, step in enumerate(ordered):
        if isinstance(step.get("cwd"), str) and step["cwd"].strip():
            session_cwd = step["cwd"]
        if step.get("source") == "USER_EXPLICIT":
            last_user_pos = pos

    turn_steps = ordered[last_user_pos + 1 :]
    finished_tasks: Dict[str, Tuple[bool, str]] = {}
    for step in turn_steps:
        content = str(step.get("content") or step.get("output") or "")
        m = _AGY_TASK_DONE_RE.search(content)
        if m:
            tid = m.group(1)
            body = m.group(2)
            failed = bool(_AGY_LINE_EXIT_RE.search(body))
            finished_tasks[tid] = (failed, _compact_output(body))

    events: List[TurnToolEvent] = []
    for pos, step in enumerate(turn_steps):
        tool_calls = step.get("tool_calls")
        if step.get("type") == "PLANNER_RESPONSE" and isinstance(tool_calls, list):
            next_steps = []
            for look in turn_steps[pos + 1 : pos + 1 + len(tool_calls)]:
                if look.get("source") == "USER_EXPLICIT" or look.get("type") == "PLANNER_RESPONSE":
                    break
                next_steps.append(look)
            for idx, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                args = {k: _unquote_arg(v) for k, v in raw_args.items()}
                confirmed = idx < len(next_steps)
                failed = False
                nxt_text = ""
                if confirmed:
                    nxt = next_steps[idx]
                    nxt_text = str(nxt.get("content") or nxt.get("output") or "")
                    exit_code = nxt.get("exit_code")
                    status = str(nxt.get("status") or "").upper()
                    if status in ("RUNNING", "PENDING") or "running as a background task" in nxt_text.lower():
                        tm = _AGY_TASK_ID_RE.search(nxt_text)
                        if tm and tm.group(1) in finished_tasks:
                            failed, done_body = finished_tasks[tm.group(1)]
                            nxt_text = done_body
                            confirmed = True
                        else:
                            confirmed = False
                    else:
                        failed = (
                            bool(_AGY_LINE_EXIT_RE.search(nxt_text))
                            or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
                            or status in ("ERROR", "CANCELLED", "CANCELED", "FAILED")
                        )
                compact = _compact_output(nxt_text)
                if name == "run_command":
                    cmd = args.get("CommandLine", "")
                    if _decision_open_failed_output(cmd, nxt_text):
                        failed = True
                    events.append(
                        TurnToolEvent(kind="command", name=name, command=cmd, output=compact, failed=failed, confirmed=confirmed)
                    )
                elif name in ("write_file", "edit_file"):
                    path = args.get("Path", "")
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            path=path,
                            detail=_edit_detail(args),
                            output=compact,
                            failed=failed,
                            confirmed=confirmed,
                            in_repo=_path_in_git_repo(path, cwd=session_cwd),
                        )
                    )
                elif name == "call_mcp_tool":
                    srv = args.get("ServerName", "")
                    tname = args.get("ToolName", "")
                    full = f"mcp__{srv}__{tname}" if srv and tname else name
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=full,
                            args_text=args.get("Arguments", "")[:1500],
                            output=compact,
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
                elif name == "mcp_t3-code_tool_call":
                    tname = args.get("name", "")
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=tname or name,
                            args_text=args.get("arguments", "")[:1500],
                            output=compact,
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
                else:
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            args_text=json.dumps(args, separators=(",", ":"))[:1500],
                            output=compact,
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
    return events, session_cwd


class LiveTurnEvidenceAdapter:
    def __init__(
        self,
        *,
        session: Optional[str] = None,
        completed_tools: Optional[list] = None,
        turn_id: Optional[str] = None,
        plane_bin: Optional[str] = None,
        gh_bin: Optional[str] = None,
        t3_db: Optional[Path] = None,
        deadline_at: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.session = session
        self.completed_tools = completed_tools
        self.turn_id = turn_id
        self.harness = os.environ.get("AGENT_CHECK_HARNESS") or ("codex" if os.environ.get("CODEX_THREAD_ID") else "")
        self.can_verify_turn = False
        self._turn_start: Optional[str] = None
        self._thread_id: Optional[str] = None
        self.plane_bin = plane_bin or os.environ.get("AGENT_CHECK_PLANE_BIN") or "plane-item"
        self.gh_bin = gh_bin or os.environ.get("AGENT_CHECK_GH_BIN") or "gh"
        env_db = os.environ.get("AGENT_CHECK_T3_DB")
        t3_home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
        self.t3_db = t3_db or (Path(env_db) if env_db else t3_home / "userdata/statev2.sqlite")
        self.deadline_at = deadline_at
        self._clock = clock
        self._cached_gh_owner: Optional[str] = os.environ.get("AGENT_CHECK_GH_OWNER") or None
        self._owner_checked = self._cached_gh_owner is not None
        self._session_cwd: Optional[str] = None
        self._turn_repos: List[str] = []

    def _lookup_timeout(self) -> Optional[float]:
        if self.deadline_at is None:
            return LOOKUP_TIMEOUT_S
        remaining = self.deadline_at - self._clock()
        if remaining <= 0.5:
            return None
        return min(LOOKUP_TIMEOUT_S, remaining)

    def _github_owner(self, timeout: float) -> Optional[str]:
        if self._owner_checked:
            return self._cached_gh_owner
        self._owner_checked = True
        try:
            proc = subprocess.run([self.gh_bin, "api", "user", "--jq", ".login"], capture_output=True, text=True, timeout=timeout)
            if proc.returncode == 0:
                login = proc.stdout.strip()
                if login and re.fullmatch(r"[A-Za-z0-9_.-]+", login):
                    self._cached_gh_owner = login
                    return login
        except (subprocess.TimeoutExpired, OSError):
            pass
        return None

    def _verified_creations(self, creations: Sequence[TurnCreation]) -> Tuple[TurnCreation, ...]:
        out: List[TurnCreation] = []
        for creation in creations:
            if creation.kind != "card-candidate":
                out.append(creation)
            elif self._turn_start:
                for rid in dict.fromkeys(_CARD_OPEN_RUN_RE.findall(creation.description)):
                    card, _ = self._lookup_card(rid.lower(), since=self._turn_start)
                    if card:
                        out.append(TurnCreation("card", f"Card decision ({card.ref}): {card.title}"))
        return tuple(out)

    def _completed_events(self) -> List[TurnToolEvent]:
        events = []
        for tool in self.completed_tools or ():
            if not isinstance(tool, dict) or not isinstance(tool.get("input"), dict):
                continue
            name, args = tool.get("name"), tool["input"]
            output = str(tool.get("output") or "")
            if name in ("write", "edit"):
                path = args.get("path")
                if isinstance(path, str) and _path_in_git_repo(path):
                    events.append(TurnToolEvent("file_change", "", path=path, detail=_edit_detail(args)))
            elif name == "bash":
                command = args.get("command")
                if isinstance(command, str) and not _decision_open_failed_output(command, output):
                    repo_shell = self.harness == "cursor" and _path_in_git_repo(args.get("cwd") or ".")
                    events.append(TurnToolEvent("command", "repo-shell" if repo_shell else "",
                                                command=command, output=_compact_output(output)))
            elif isinstance(name, str) and output:
                events.append(TurnToolEvent("tool", name, args_text=json.dumps(args), output=_compact_output(output)))
        return events

    def _codex_events(self) -> List[TurnToolEvent]:
        """Ask Codex for structured results only when T3 cannot supply them."""
        timeout = self._lookup_timeout()
        if not self.session or not self.turn_id or not timeout:
            return []
        try:
            with subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True) as server:
                timer = threading.Timer(timeout, server.kill)
                timer.start()
                try:
                    def request(number, method, params):
                        print(json.dumps(dict(id=number, method=method, params=params)), file=server.stdin, flush=True)
                        for line in server.stdout:
                            response = json.loads(line)
                            if response.get("id") == number:
                                return response.get("result")
                        return None

                    if not request(1, "initialize", {"clientInfo": {"name": "agent_check", "version": "1"}, "capabilities": {}}):
                        return []
                    print('{"method":"initialized"}', file=server.stdin)
                    response = request(2, "thread/turns/list", {"threadId": self.session, "itemsView": "full", "limit": 1})
                finally:
                    timer.cancel()
                    server.kill()
            turn = response["data"][0]
            if turn["id"] != self.turn_id or turn["itemsView"] != "full":
                return []
            events = []
            for item in turn["items"]:
                if item.get("status") != "completed":
                    continue
                if item["type"] == "fileChange":
                    for change in item["changes"]:
                        if _path_in_git_repo(change["path"]):
                            events.append(TurnToolEvent("file_change", "", path=change["path"], detail=change["diff"]))
                elif item["type"] == "commandExecution" and item.get("exitCode") == 0:
                    _add_command(events, item["command"], item.get("aggregatedOutput") or "")
                elif item["type"] == "mcpToolCall" and item.get("result") and not item.get("error"):
                    result = item["result"]
                    if not result.get("isError"):
                        events.append(TurnToolEvent("tool", f'{item["server"]}__{item["tool"]}',
                                                    args_text=json.dumps(item["arguments"]), output=_compact_output(json.dumps(result))))
            self.can_verify_turn = True
            return events
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            return []

    def _running_turn(self, conn):
        return conn.execute("""
            SELECT r.run_id, p.driver, json_extract(r.payload_json, '$.startedAt'), r.thread_id FROM orchestration_v2_projection_runs r
            JOIN orchestration_v2_projection_provider_threads p USING (provider_thread_id)
            WHERE r.status IN ('queued','preparing','starting','running','waiting')
              AND r.status = 'running'
              AND (r.thread_id = ? OR json_extract(p.payload_json, '$.nativeThreadRef.nativeId') = ?)
        """, (self.session, self.session)).fetchone()

    def cursor_reply(self) -> str:
        """The last item must itself be a finished answer. Never search back past a tool or another prompt."""
        if not self.session or not self.t3_db.is_file():
            return ""
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
                run = self._running_turn(conn)
                if not run or run[1] != "cursor":
                    return ""
                row = conn.execute("""
                    SELECT type, status, json_extract(payload_json, '$.text')
                    FROM orchestration_v2_projection_turn_items WHERE run_id = ?
                    ORDER BY ordinal DESC LIMIT 1
                """, (run[0],)).fetchone()
                if row and row[:2] == ("assistant_message", "completed") and isinstance(row[2], str):
                    return row[2]
        except sqlite3.Error:
            pass
        return ""

    def _current_events(self) -> List[TurnToolEvent]:
        if not self.session or not self.t3_db.is_file():
            return []
        events = []
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                run = self._running_turn(conn)
                if not run or (self.harness and self.harness != run[1]):
                    return []
                self._turn_start, self._thread_id = run[2:]
                rows = conn.execute("""
                    SELECT type, payload_json FROM orchestration_v2_projection_turn_items
                    WHERE run_id = ? AND status = 'completed'
                      AND type IN ('command_execution', 'dynamic_tool', 'file_change')
                    ORDER BY ordinal
                """, (run[0],))
                for kind, raw in rows:
                    item = json.loads(raw)
                    if kind == "file_change":
                        path = item.get("fileName")
                        if path and _path_in_git_repo(path):
                            events.append(TurnToolEvent(kind, "", path=path, detail=item.get("diffStr") or ""))
                        continue
                    args = item.get("input")
                    if kind == "dynamic_tool":
                        name = item.get("toolName")
                        output = item.get("output")
                        if not name or not output or not isinstance(args, (str, dict)):
                            continue
                        result = output if isinstance(output, str) else json.dumps(output)
                        if not re.search(r'"isError"\s*:\s*true', result):
                            events.append(TurnToolEvent("tool", name.replace(".", "__"),
                                                        args_text=args if isinstance(args, str) else json.dumps(args),
                                                        output=_compact_output(result)))
                        continue
                    if not isinstance(args, str):
                        continue
                    result = str(item.get("output") or "")
                    if kind == "command_execution" and item.get("exitCode") == 0:
                        _add_command(events, args, result)
                self.can_verify_turn = run[1] in ("codex", "pi", "cursor")
        except (sqlite3.Error, ValueError):
            return []
        return events

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
        if not self.harness and transcript_path:
            for harness in ("codex", "pi", "cursor"):
                if f"/.{harness}/" in transcript_path or (harness == "codex" and "/rollout-" in transcript_path):
                    self.harness = harness
                    break
        events = self._current_events()
        if self.harness in ("pi", "cursor") and isinstance(self.completed_tools, list):
            self.can_verify_turn = self.harness == "cursor" or os.environ.get("AGENT_CHECK_PI_INTERRUPTED") != "1"
            events.extend(self._completed_events())
        if self.harness == "codex" and not self.can_verify_turn:
            events.extend(self._codex_events())
        if self.harness not in ("codex", "pi", "cursor"):
            self.can_verify_turn = True
            events.extend(self._transcript_events(transcript_path))
        repos: List[str] = []
        for ev in events:
            for src in (ev.command, ev.args_text, ev.output):
                for m in _REPO_HINT_RE.finditer(src):
                    r = m.group(1).rstrip(".")
                    if r not in repos:
                        repos.append(r)
        self._turn_repos = repos
        return self._verified_creations(extract_turn_creations(events))

    def _transcript_events(self, transcript_path: Optional[str]) -> Sequence[TurnToolEvent]:
        if not transcript_path:
            return ()
        path = Path(transcript_path)
        if not path.is_file():
            return ()
        try:
            lines = _read_tail_lines(path)
        except OSError:
            return ()
        rows = []
        is_agy = False
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if isinstance(obj.get("step_index"), int):
                    is_agy = True
                rows.append(obj)
        if is_agy:
            events, cwd = _events_from_antigravity_rows(rows)
        else:
            events, cwd = _events_from_claude_rows(rows)
        if cwd:
            self._session_cwd = cwd
        return events

    def _lookup_plane(self, key: str, timeout: float) -> Tuple[Optional[OpenReference], Optional[str]]:
        try:
            proc = subprocess.run(
                [self.plane_bin, "show", key],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return None, f"plane lookup timed out for {key}"
        except OSError as exc:
            return None, f"plane lookup unavailable: {type(exc).__name__}"
        if proc.returncode == 3:
            return None, None
        if proc.returncode != 0:
            return None, f"plane lookup failed ({proc.returncode}) for {key}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return None, f"plane lookup returned invalid JSON for {key}"
        if not isinstance(data, dict):
            return None, None
        grp = str(data.get("group") or "").lower()
        st = str(data.get("state") or "").lower()
        if grp in CLOSED_PLANE_GROUPS or st in CLOSED_PLANE_STATES:
            return None, None
        title = str(data.get("title") or "").strip()
        if not title:
            return None, None
        body = data.get("text") or data.get("description") or ""
        comments = [f"Comment {c.get('created_at', '')}:\n{c['text']}"
                    for c in data.get("comments") or [] if isinstance(c, dict) and c.get("text")]
        return OpenReference("plane", key, "\n".join([title, str(body), *comments])), None

    def _run_gh_pr(self, num: str, repo_part: Optional[str], ref: str, timeout: float, is_bare: bool) -> Tuple[Optional[OpenReference], Optional[str]]:
        cmd = [self.gh_bin, "pr", "view", num]
        if repo_part:
            cmd.extend(["-R", repo_part])
        cmd.extend(["--json", "state,title,body"])
        run_cwd = self._session_cwd if (not repo_part and self._session_cwd and Path(self._session_cwd).is_dir()) else None
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=run_cwd)
        except subprocess.TimeoutExpired:
            return None, f"pr lookup timed out for {ref}"
        except OSError as exc:
            return None, f"pr lookup unavailable: {type(exc).__name__}"
        if proc.returncode != 0:
            err = (proc.stderr or "").lower()
            if "not a git repository" in err or "could not resolve to a pullrequest" in err or "no pull requests found" in err or "404" in err:
                return None, None
            return None, f"pr lookup failed ({proc.returncode}) for {ref}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return None, f"pr lookup returned invalid JSON for {ref}"
        if not isinstance(data, dict) or str(data.get("state") or "").upper() != "OPEN":
            return None, None
        title = str(data.get("title") or "").strip()
        body = str(data.get("body") or "").strip()
        return (OpenReference("pr", ref, f"{title}\n{body}".strip()), None) if title else (None, None)

    def _lookup_pr(self, ref: str, timeout: float, candidate_repos: Sequence[str] = ()) -> Tuple[Optional[OpenReference], Optional[str]]:
        is_bare = ref.startswith("#")
        if not is_bare and "#" in ref:
            repo_part, num = ref.split("#", 1)
            if "/" not in repo_part:
                owner = self._github_owner(timeout)
                if not owner:
                    return None, f"pr repo owner unresolved for {ref}"
                repo_part = f"{owner}/{repo_part}"
            return self._run_gh_pr(num, repo_part, ref, timeout, False)
        num = ref.lstrip("#")
        for repo in candidate_repos:
            found, err = self._run_gh_pr(num, repo, ref, timeout, True)
            if found is not None or err is not None:
                return found, err
        return self._run_gh_pr(num, None, ref, timeout, True)

    def _lookup_card(self, prefix: str, *, since: Optional[str] = None) -> Tuple[Optional[OpenReference], Optional[str]]:
        if not _HEX_RE.fullmatch(prefix) or not self.t3_db.is_file():
            return None, None
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT run_id, json_extract(input_json, '$.decision') "
                    "FROM workflow_runs "
                    "WHERE workflow = 'decision' AND status = 'waiting' AND run_id LIKE ? "
                    + ("AND julianday(started_at) >= julianday(?) "
                       "AND json_extract(input_json, '$.key') LIKE 'land-intent-%' "
                       "AND json_extract(input_json, '$.replyThreadId') = ? " if since else "") + "LIMIT 1",
                    (prefix + "%", since, self._thread_id) if since else (prefix + "%",),
                ).fetchone()
        except sqlite3.Error as exc:
            return None, f"card lookup failed: {type(exc).__name__}"
        if not row or not isinstance(row[1], str) or not row[1].strip():
            return None, None
        return OpenReference("card", str(row[0])[:12], row[1].strip()), None

    def list_waiting_cards(self) -> Sequence[OpenReference]:
        if not self.t3_db.is_file():
            return ()
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                rows = conn.execute(
                    "SELECT run_id, json_extract(input_json, '$.decision') "
                    "FROM workflow_runs "
                    "WHERE workflow = 'decision' AND status = 'waiting' "
                    "LIMIT 25"
                ).fetchall()
        except sqlite3.Error:
            return ()
        out = []
        for run_id, decision in rows:
            if isinstance(run_id, str) and isinstance(decision, str) and decision.strip():
                out.append(OpenReference("card", run_id[:12], decision.strip()))
        return tuple(out)

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        out: List[OpenReference] = []
        errors: List[str] = []
        candidate_repos = list(self._turn_repos)
        for r in refs:
            if r.kind == "pr" and "/" in r.ref and "#" in r.ref:
                repo = r.ref.split("#", 1)[0]
                if repo not in candidate_repos:
                    candidate_repos.append(repo)
        for ref in refs:
            timeout = self._lookup_timeout()
            if timeout is None:
                errors.append(f"lookup deadline exhausted before {ref.ref}")
                break
            found: Optional[OpenReference] = None
            err: Optional[str] = None
            if ref.kind == "plane":
                found, err = self._lookup_plane(ref.ref, timeout)
            elif ref.kind == "pr":
                found, err = self._lookup_pr(ref.ref, timeout, candidate_repos)
            elif ref.kind == "card":
                found, err = self._lookup_card(ref.ref)
            if found is not None:
                out.append(found)
            if err:
                errors.append(err)
        return LookupResult(open_refs=tuple(out), had_error=bool(errors), error_detail="; ".join(errors[:2]))

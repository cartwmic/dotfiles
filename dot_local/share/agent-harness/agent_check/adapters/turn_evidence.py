from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from agent_check.domain.empty_promise import (
    LookupResult,
    NamedReference,
    OpenReference,
    TurnCreation,
    TurnToolEvent,
    extract_turn_creations,
    is_note_path,
)


TAIL_BYTES = 2_000_000
LOOKUP_TIMEOUT_S = 5.0
CLOSED_PLANE_GROUPS = frozenset({"completed", "cancelled"})
CLOSED_PLANE_STATES = frozenset({"done", "cancelled", "canceled"})
_AGY_LEADING_EXIT_RE = re.compile(r"^\s*Command exited with code\s+([1-9]\d*)\b")
_HEX_RE = re.compile(r"^[0-9a-f]{8,32}$")
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$", re.MULTILINE)
_DECISION_NOT_CARD_RE = re.compile(r"The decision inbox is off|Not opened:", re.IGNORECASE)
_JS_SCRIPT_FAIL_RE = re.compile(r"(?:^|\n)\s*(?:Script failed|Script error:)")
_JS_PATH_ARG_RE = re.compile(r'''(?:path|file_path|Path)\s*:\s*["'`]([^"'`\n]+)["'`]''')


def _read_tail_lines(path: Path) -> List[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - TAIL_BYTES))
        chunk = fh.read()
    lines = chunk.decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]
    return lines


def _path_in_git_repo(path_str: str) -> bool:
    if not path_str or not path_str.strip():
        return False
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        return not path_str.startswith(("tmp/", "./tmp/"))
    cur = p if p.is_dir() else p.parent
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    if cur == cur.parent:
        return not path_str.startswith(("/tmp/", "/var/tmp/"))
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


def _edit_detail(inp: dict) -> str:
    for key in ("new_string", "Replacement", "content", "Content", "new_source", "newText"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(_unquote_arg(val).split())[:1200]
    edits = inp.get("Edits")
    if isinstance(edits, str) and edits.lstrip().startswith("["):
        try:
            edits = json.loads(edits)
        except ValueError:
            edits = None
    if isinstance(edits, list) and edits:
        parts = []
        for item in edits[:5]:
            if isinstance(item, dict) and isinstance(item.get("Replacement"), str):
                parts.append(" ".join(item["Replacement"].split())[:300])
        if parts:
            return "; ".join(parts)
    return ""


def _patch_path_and_repo(patch_text: str) -> Tuple[str, bool]:
    patched = [m.group(1).strip() for m in _PATCH_FILE_RE.finditer(patch_text)]
    if not patched:
        return "", True
    non_note = [p for p in patched if not is_note_path(p)]
    if not non_note:
        return patched[0], False
    for p in non_note:
        if _path_in_git_repo(p):
            return p, True
    return non_note[0], False


def _decision_open_failed_output(command: str, output: str) -> bool:
    return bool(command and "decision-open" in command and _DECISION_NOT_CARD_RE.search(output))


def _json_obj_indicates_failure(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    ec = obj.get("exit_code", obj.get("exitCode", meta.get("exit_code")))
    if isinstance(ec, int) and not isinstance(ec, bool) and ec != 0:
        return True
    if obj.get("ok") is False or obj.get("isError") is True:
        return True
    if obj.get("_tag") == "OrchestratorMcpFailure" or obj.get("status") == "error":
        return True
    return False


def _codex_output_failed(output: object) -> Tuple[bool, str]:
    text = _result_text(output)
    if _JS_SCRIPT_FAIL_RE.search(text):
        return True, text
    chunks: List[str] = []
    if isinstance(output, list):
        for block in output:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                chunks.append(block["text"])
            elif isinstance(block, str):
                chunks.append(block)
    elif isinstance(output, str):
        chunks.append(output)
    for chunk in chunks:
        stripped = chunk.strip()
        if stripped.startswith("{"):
            try:
                if _json_obj_indicates_failure(json.loads(stripped)):
                    return True, text
            except ValueError:
                pass
        for line in chunk.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    if _json_obj_indicates_failure(json.loads(s)):
                        return True, text
                except ValueError:
                    pass
    return False, text


def _events_from_script(script: str, *, confirmed: bool = False) -> List[TurnToolEvent]:
    out: List[TurnToolEvent] = []
    out.append(TurnToolEvent(kind="command", name="exec", command=script, confirmed=confirmed))
    if "apply_patch" in script:
        patch_path, in_repo = _patch_path_and_repo(script)
        out.append(
            TurnToolEvent(
                kind="tool",
                name="apply_patch",
                path=patch_path,
                detail=" ".join(script.split())[:1200],
                confirmed=confirmed,
                in_repo=in_repo,
            )
        )
    if "t3_thread_launch" in script:
        pos = script.find("t3_thread_launch")
        out.append(
            TurnToolEvent(
                kind="tool",
                name="t3_thread_launch",
                args_text=script[max(0, pos - 40) : pos + 1500],
                confirmed=confirmed,
            )
        )
    if ("plane__workitem" in script or "mcp__plane__workitem" in script) and "create" in script:
        pos = script.find("workitem")
        out.append(
            TurnToolEvent(
                kind="tool",
                name="mcp__plane__workitem",
                args_text=script[max(0, pos - 40) : pos + 1500],
                confirmed=confirmed,
            )
        )
    if re.search(r"\btools\.(?:write_file|edit_file|write|edit)\s*\(", script):
        pm = _JS_PATH_ARG_RE.search(script)
        path = pm.group(1) if pm else ""
        if path:
            out.append(
                TurnToolEvent(
                    kind="tool",
                    name="edit_file",
                    path=path,
                    detail=" ".join(script.split())[:1200],
                    confirmed=confirmed,
                    in_repo=_path_in_git_repo(path),
                )
            )
    return out


def _events_from_claude_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, List[int]] = {}
    for row in rows:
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
                                    out_text[:400],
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
                if name == "CallDynamicTool":
                    inner_name = str(inp.get("name") or inp.get("tool") or "")
                    inner_args = inp.get("arguments") or inp.get("input")
                    if isinstance(inner_args, str):
                        try:
                            parsed = json.loads(inner_args)
                            if isinstance(parsed, dict):
                                inner_args = parsed
                        except ValueError:
                            pass
                    if inner_name:
                        name = inner_name
                    if isinstance(inner_args, dict):
                        inp = inner_args
                if name in ("Bash", "Shell"):
                    ev = TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or ""), confirmed=False)
                else:
                    path = str(inp.get("file_path") or inp.get("path") or inp.get("Path") or "")
                    in_repo = _path_in_git_repo(path) if path else True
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
                else:
                    ev = TurnToolEvent(ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, ev.output, ev.failed, True, ev.in_repo)
                events.append(ev)
    return events


def _events_from_antigravity_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    steps = {}
    for row in rows:
        if isinstance(row.get("step_index"), int):
            steps[row["step_index"]] = row
    events: List[TurnToolEvent] = []
    ordered = [steps[idx] for idx in sorted(steps)]
    for pos, step in enumerate(ordered):
        if step.get("source") == "USER_EXPLICIT":
            events.clear()
            continue
        tool_calls = step.get("tool_calls")
        if step.get("type") == "PLANNER_RESPONSE" and isinstance(tool_calls, list):
            next_steps = []
            for look in ordered[pos + 1 : pos + 1 + len(tool_calls)]:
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
                    if status in ("RUNNING", "PENDING"):
                        confirmed = False
                    failed = (
                        bool(_AGY_LEADING_EXIT_RE.search(nxt_text))
                        or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
                        or status in ("ERROR", "CANCELLED", "CANCELED", "FAILED")
                    )
                if name == "run_command":
                    cmd = args.get("CommandLine", "")
                    if _decision_open_failed_output(cmd, nxt_text):
                        failed = True
                    events.append(
                        TurnToolEvent(kind="command", name=name, command=cmd, output=nxt_text[:400], failed=failed, confirmed=confirmed)
                    )
                elif name in ("write_file", "edit_file"):
                    path = args.get("Path", "")
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            path=path,
                            detail=_edit_detail(args),
                            output=nxt_text[:400],
                            failed=failed,
                            confirmed=confirmed,
                            in_repo=_path_in_git_repo(path),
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
                            output=nxt_text[:400],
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
                            output=nxt_text[:400],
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
                            output=nxt_text[:400],
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
    return events


def _events_from_codex_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, List[int]] = {}
    for row in rows:
        if row.get("type") != "response_item":
            continue
        pl = row.get("payload")
        if not isinstance(pl, dict):
            continue
        ptype = pl.get("type")
        if ptype == "message" and pl.get("role") == "user":
            if _is_stop_feedback_text(pl.get("content")):
                continue
            events.clear()
            by_call_id.clear()
            continue
        if ptype in ("function_call_output", "custom_tool_call_output"):
            cid = str(pl.get("call_id") or "")
            if cid in by_call_id:
                failed, out_text = _codex_output_failed(pl.get("output"))
                for idx in by_call_id[cid]:
                    ev = events[idx]
                    ev_failed = failed or _decision_open_failed_output(ev.command, out_text)
                    events[idx] = TurnToolEvent(
                        ev.kind,
                        ev.name,
                        ev.command,
                        ev.args_text,
                        ev.path,
                        ev.detail,
                        out_text[:400],
                        ev_failed,
                        True,
                        ev.in_repo,
                    )
            continue
        if ptype == "function_call":
            name = str(pl.get("name") or "")
            cid = str(pl.get("call_id") or "")
            raw_args = pl.get("arguments")
            parsed_args = {}
            if isinstance(raw_args, str):
                try:
                    maybe = json.loads(raw_args)
                    if isinstance(maybe, dict):
                        parsed_args = maybe
                except ValueError:
                    pass
            elif isinstance(raw_args, dict):
                parsed_args = raw_args
            if name in ("exec_command", "shell_command", "shell"):
                cmd = str(parsed_args.get("cmd") or parsed_args.get("command") or raw_args or "")
                ev = TurnToolEvent(kind="command", name=name, command=cmd, confirmed=False)
            else:
                path = str(parsed_args.get("file_path") or parsed_args.get("path") or "")
                in_repo = _path_in_git_repo(path) if path else True
                ev = TurnToolEvent(
                    kind="tool",
                    name=name,
                    args_text=str(raw_args or "")[:1500],
                    path=path,
                    detail=_edit_detail(parsed_args),
                    confirmed=False,
                    in_repo=in_repo,
                )
            if cid:
                by_call_id.setdefault(cid, []).append(len(events))
            events.append(ev)
        elif ptype == "custom_tool_call":
            name = str(pl.get("name") or "")
            cid = str(pl.get("call_id") or "")
            inp = str(pl.get("input") or "")
            if name == "exec":
                added = _events_from_script(inp, confirmed=False)
            elif name == "apply_patch":
                patch_path, in_repo = _patch_path_and_repo(inp)
                added = [
                    TurnToolEvent(
                        kind="tool",
                        name="apply_patch",
                        path=patch_path,
                        detail=" ".join(inp.split())[:1200],
                        confirmed=False,
                        in_repo=in_repo,
                    )
                ]
            else:
                added = [TurnToolEvent(kind="command", name=name, command=inp, confirmed=False)]
            for ev in added:
                if cid:
                    by_call_id.setdefault(cid, []).append(len(events))
                events.append(ev)
    return events


def _events_from_pi_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, List[int]] = {}
    codemode_code: Dict[str, str] = {}
    for row in rows:
        if row.get("type") != "message":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "user":
            if _is_stop_feedback_text(content):
                continue
            events.clear()
            by_call_id.clear()
            codemode_code.clear()
            continue
        if role == "toolResult":
            cid = str(msg.get("toolCallId") or "")
            out_text = _result_text(content)
            is_err = bool(msg.get("isError"))
            details = msg.get("details") if isinstance(msg.get("details"), dict) else {}
            calls = details.get("calls")
            if isinstance(calls, list) and calls:
                for call in calls:
                    if not isinstance(call, dict) or call.get("status") != "ok":
                        continue
                    cname = str(call.get("name") or "")
                    raw_args = call.get("args")
                    cargs = {}
                    if isinstance(raw_args, str):
                        try:
                            maybe = json.loads(raw_args)
                            if isinstance(maybe, dict):
                                cargs = maybe
                        except ValueError:
                            pass
                    elif isinstance(raw_args, dict):
                        cargs = raw_args
                    if cname in ("bash", "Bash", "exec_command"):
                        cmd = str(cargs.get("command") or cargs.get("cmd") or "")
                        failed = _decision_open_failed_output(cmd, out_text)
                        events.append(TurnToolEvent(kind="command", name=cname, command=cmd, output=out_text[:400], failed=failed, confirmed=True))
                    elif cname in ("write", "edit", "Write", "Edit", "write_file", "edit_file"):
                        path = str(cargs.get("path") or cargs.get("file_path") or "")
                        events.append(
                            TurnToolEvent(
                                kind="tool",
                                name=cname,
                                path=path,
                                detail=_edit_detail(cargs),
                                output=out_text[:400],
                                confirmed=True,
                                in_repo=_path_in_git_repo(path),
                            )
                        )
                    elif cname in ("t3_thread_launch", "mcp__t3-code__t3_thread_launch", "mcp__t3_code__t3_thread_launch", "mcp__plane__workitem", "plane__workitem"):
                        events.append(
                            TurnToolEvent(
                                kind="tool",
                                name=cname,
                                args_text=json.dumps(cargs, separators=(",", ":"))[:1500],
                                output=out_text[:400],
                                confirmed=True,
                            )
                        )
                codemode_code.pop(cid, None)
                continue
            if cid in codemode_code:
                script = codemode_code.pop(cid)
                if not is_err:
                    for ev in _events_from_script(script, confirmed=True):
                        failed = _decision_open_failed_output(ev.command, out_text)
                        events.append(
                            TurnToolEvent(ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, out_text[:400], failed, True, ev.in_repo)
                        )
                continue
            if cid in by_call_id:
                for idx in by_call_id[cid]:
                    ev = events[idx]
                    failed = is_err or _decision_open_failed_output(ev.command, out_text)
                    events[idx] = TurnToolEvent(
                        ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, out_text[:400], failed, True, ev.in_repo
                    )
            continue
        if role == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "toolCall":
                    continue
                name = str(block.get("name") or "")
                cid = str(block.get("id") or "")
                inp = block.get("arguments") if isinstance(block.get("arguments"), dict) else {}
                if name == "codemode":
                    if cid:
                        codemode_code[cid] = str(inp.get("code") or "")
                    continue
                if name in ("bash", "Bash"):
                    ev = TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or ""), confirmed=False)
                else:
                    norm = {"write": "Write", "edit": "Edit"}.get(name, name)
                    path = str(inp.get("path") or inp.get("file_path") or "")
                    in_repo = _path_in_git_repo(path) if path else True
                    ev = TurnToolEvent(
                        kind="tool",
                        name=norm,
                        args_text=json.dumps(inp, separators=(",", ":"))[:1500],
                        path=path,
                        detail=_edit_detail(inp),
                        confirmed=False,
                        in_repo=in_repo,
                    )
                if cid:
                    by_call_id.setdefault(cid, []).append(len(events))
                events.append(ev)
    return events


class LiveTurnEvidenceAdapter:
    def __init__(
        self,
        *,
        plane_bin: Optional[str] = None,
        gh_bin: Optional[str] = None,
        t3_db: Optional[Path] = None,
        deadline_at: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.plane_bin = plane_bin or os.environ.get("AGENT_CHECK_PLANE_BIN") or "plane-item"
        self.gh_bin = gh_bin or os.environ.get("AGENT_CHECK_GH_BIN") or "gh"
        env_db = os.environ.get("AGENT_CHECK_T3_DB")
        t3_home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
        self.t3_db = t3_db or (Path(env_db) if env_db else t3_home / "userdata/statev2.sqlite")
        self.deadline_at = deadline_at
        self._clock = clock
        self._cached_gh_owner: Optional[str] = os.environ.get("AGENT_CHECK_GH_OWNER") or None
        self._owner_checked = self._cached_gh_owner is not None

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

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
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
        is_codex = False
        is_pi = False
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if isinstance(obj.get("step_index"), int):
                    is_agy = True
                if obj.get("type") == "response_item":
                    is_codex = True
                if obj.get("type") == "session" or (obj.get("type") == "message" and isinstance(obj.get("message"), dict)):
                    is_pi = True
                rows.append(obj)
        if is_agy:
            events = _events_from_antigravity_rows(rows)
        elif is_codex:
            events = _events_from_codex_rows(rows)
        elif is_pi:
            events = _events_from_pi_rows(rows)
        else:
            events = _events_from_claude_rows(rows)
        return extract_turn_creations(events)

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
        body = " ".join(str(data.get("text") or data.get("description") or "").split())[:220]
        summary = f"{title} — {body}" if body else title
        return OpenReference("plane", key, summary), None

    def _lookup_pr(self, ref: str, timeout: float) -> Tuple[Optional[OpenReference], Optional[str]]:
        cmd = [self.gh_bin, "pr", "view"]
        if "#" in ref and not ref.startswith("#"):
            repo_part, num = ref.split("#", 1)
            if "/" not in repo_part:
                owner = self._github_owner(timeout)
                if not owner:
                    return None, f"pr repo owner unresolved for {ref}"
                repo_part = f"{owner}/{repo_part}"
            cmd.extend([num, "-R", repo_part])
        else:
            cmd.append(ref.lstrip("#"))
        cmd.extend(["--json", "state,title"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, f"pr lookup timed out for {ref}"
        except OSError as exc:
            return None, f"pr lookup unavailable: {type(exc).__name__}"
        if proc.returncode != 0:
            err = (proc.stderr or "").lower()
            if "not a git repository" in err:
                return None, f"bare pr lookup outside git repository for {ref}"
            if "could not resolve to a pullrequest" in err or "no pull requests found" in err or "404" in err:
                return None, None
            return None, f"pr lookup failed ({proc.returncode}) for {ref}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return None, f"pr lookup returned invalid JSON for {ref}"
        if not isinstance(data, dict) or str(data.get("state") or "").upper() != "OPEN":
            return None, None
        title = str(data.get("title") or "").strip()
        return (OpenReference("pr", ref, title), None) if title else (None, None)

    def _lookup_card(self, prefix: str) -> Tuple[Optional[OpenReference], Optional[str]]:
        if not _HEX_RE.fullmatch(prefix) or not self.t3_db.is_file():
            return None, None
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT run_id, json_extract(input_json, '$.decision') "
                    "FROM workflow_runs "
                    "WHERE workflow = 'decision' AND status = 'waiting' AND run_id LIKE ? "
                    "LIMIT 1",
                    (prefix + "%",),
                ).fetchone()
        except sqlite3.Error as exc:
            return None, f"card lookup failed: {type(exc).__name__}"
        if not row or not isinstance(row[1], str) or not row[1].strip():
            return None, None
        return OpenReference("card", str(row[0])[:12], row[1].strip()[:300]), None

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
                out.append(OpenReference("card", run_id[:12], " ".join(decision.split())[:240]))
        return tuple(out)

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        out: List[OpenReference] = []
        errors: List[str] = []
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
                found, err = self._lookup_pr(ref.ref, timeout)
            elif ref.kind == "card":
                found, err = self._lookup_card(ref.ref)
            if found is not None:
                out.append(found)
            if err:
                errors.append(err)
        return LookupResult(open_refs=tuple(out), had_error=bool(errors), error_detail="; ".join(errors[:2]))
